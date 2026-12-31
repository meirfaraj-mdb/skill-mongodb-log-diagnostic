#!/usr/bin/env python3
"""MongoDB Atlas log downloader (cloud-agnostic skill script).

Derived from lambda-downloading-logs/lambda_function.py: same Atlas API
calls, host selection and day window, without any cloud SDK.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import ssl
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from http.client import HTTPException, IncompleteRead
from urllib.parse import quote, urlencode
from urllib.request import HTTPDigestAuthHandler, HTTPPasswordMgrWithDefaultRealm, Request, build_opener
from zoneinfo import ZoneInfo

logger = logging.getLogger("atlas_logs")

# ``cluster_name`` is optional: empty means "every dedicated (M10+) cluster of the project" (see list_clusters).
REQUIRED_KEYS = ["atlas_public_key", "atlas_private_key", "group_id", "timezone", "api_version"]
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}
# A connection cut at any moment: refused, reset, timed out, closed before the answer or in the middle of the body.
INTERRUPTED = (HTTPException, ConnectionError, TimeoutError, ssl.SSLError, URLError)
# Label of an Atlas node host name after the cluster prefix: shard-00-00, config-00-01,
# legacy shard-00-00-ab1cd, private-endpoint variants ... (never another cluster's name).
_NODE_LABEL_SUFFIX = re.compile(r"^(?:shard|config)-\d+-\d+(?:-[a-z0-9]+)*$")
_HOST_LABEL_PREFIX = re.compile(r"^(.+?)-(?:shard|config)-\d+-\d+(?:-[a-z0-9]+)*$")
_RS_PREFIX = re.compile(r"^(.+?)-(?:shard|config)-\d+$")


class NoMatchingHosts(RuntimeError):
    """No data-bearing process of the project belongs to the requested cluster."""


def safe_filename(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", value)


def validate_config(config: dict) -> None:
    missing = [k for k in REQUIRED_KEYS if not config.get(k)]
    if missing:
        raise ValueError(f"Missing Atlas config values: {', '.join(missing)}")


def previous_day(timezone_name: str, now: datetime | None = None) -> str:
    now = now or datetime.now(ZoneInfo(timezone_name))
    return (now.date() - timedelta(days=1)).isoformat()


def day_window(log_date: str, timezone_name: str) -> tuple[int, int]:
    zone = ZoneInfo(timezone_name)
    d = date.fromisoformat(log_date)
    start = datetime(d.year, d.month, d.day, tzinfo=zone)
    nxt = d + timedelta(days=1)
    end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=zone)
    return int(start.timestamp()), int(end.timestamp())


def is_interrupted(error: BaseException) -> bool:
    """Worth a new attempt. HTTPError is a URLError, but it is an answer: ``_request`` already retried 429 and 5xx."""
    return isinstance(error, INTERRUPTED) and not isinstance(error, HTTPError)


def is_refused(error: BaseException) -> bool:
    """Atlas answered that this key, or this address, may not do it: a new attempt gets the same answer."""
    return isinstance(error, HTTPError) and error.code in (401, 403)


def explain(error: HTTPError) -> HTTPError:
    """Put the reason Atlas gives in the body (errorCode, detail) in the message, with what to check."""
    try:
        body = json.loads(error.read(20000) or b"{}")
    except Exception:  # noqa: BLE001 - not JSON, or already closed: the status alone is left
        body = {}
    body = body if isinstance(body, dict) else {}
    code, detail = str(body.get("errorCode") or ""), str(body.get("detail") or "")
    reason = ": ".join(x for x in (code, detail[:300].rstrip(". ")) if x)
    hint = ""
    if error.code == 401:
        hint = "Check the Atlas public and private key."
    elif "ACCESS_LIST" in code or "WHITELIST" in code:
        hint = ("Add this address to the access list of the API key (not the network access list of the project), "
                "or use the usual network or VPN.")
    elif error.code == 403:
        hint = "Check the access list of the API key and its role in this project."
    error.msg = " - ".join(x for x in (str(error.msg), reason, hint) if x)
    return error


class NotALog(HTTPException):
    """Atlas (or a proxy) answered 200 with something else than a gzip file."""


class CheckedBody:
    """Body of a log download that raises when it ends too early, with its ``size`` and ``sha256``.

    http.client detects a cut chunked answer, but returns the short body of a cut Content-Length answer as if it
    was complete."""

    def __init__(self, response):
        self.response, self.size, self._sha = response, 0, hashlib.sha256()
        headers = getattr(response, "headers", None)
        length = headers.get("Content-Length") if headers is not None else None
        self.expected = int(length) if str(length or "").isdigit() else None

    def __getattr__(self, name):  # headers, status
        return getattr(self.response, name)

    @property
    def sha256(self) -> str:
        return self._sha.hexdigest()

    def read(self, size=-1):
        data = self.response.read(size)
        if not self.size and data and not b"\x1f\x8b".startswith(data[:2]):
            raise NotALog("the answer is not a gzip file")
        self.size += len(data)
        self._sha.update(data)
        if self.expected is not None and self.size < self.expected and (not data or size is None or size < 0):
            raise IncompleteRead(b"", self.expected - self.size)
        return data


class AtlasClient:
    def __init__(self, config: dict):
        self.base_url = config.get("atlas_base_url", "https://cloud.mongodb.com/api/atlas/v2").rstrip("/")
        self.api_version = config["api_version"]
        self.timeout = int(config.get("http_timeout_seconds", 120))
        self.max_retries = int(config.get("max_retries", 5))
        self._password = HTTPPasswordMgrWithDefaultRealm()
        self._password.add_password(None, "https://cloud.mongodb.com", config["atlas_public_key"],
                                    config["atlas_private_key"])
        self._local = threading.local()

    @property
    def opener(self):
        """One opener per thread: the Digest handler counts the 401 answers in progress and fails above five."""
        if not hasattr(self._local, "opener"):
            self._local.opener = build_opener(HTTPDigestAuthHandler(self._password))
        return self._local.opener

    @staticmethod
    def _retry_delay(attempt, retry_after=None):
        try:
            return max(0, int(retry_after))
        except (TypeError, ValueError):
            return min(2 ** (attempt - 1), 30)

    def _request(self, url, accept):
        last_error = None
        for attempt in range(1, self.max_retries + 1):
            req = Request(url, headers={"Accept": accept, "User-Agent": "mongodb-atlas-logs-skill/1.0"}, method="GET")
            started = time.perf_counter()
            try:
                resp = self.opener.open(req, timeout=self.timeout)
                logger.info("Atlas GET ok attempt=%d status=%s elapsed=%.3fs", attempt,
                            getattr(resp, "status", "?"), time.perf_counter() - started)
                return resp
            except HTTPError as error:
                last_error = error
                retryable = error.code in RETRYABLE_HTTP_CODES
                if not retryable or attempt >= self.max_retries:
                    explain(error)
                    logger.warning("Atlas HTTP %s attempt=%d: %s", error.code, attempt, error.msg)
                    raise
                logger.warning("Atlas HTTP %s attempt=%d: trying again", error.code, attempt)
                delay = self._retry_delay(attempt, error.headers.get("Retry-After"))
                error.close()
                time.sleep(delay)
            except INTERRUPTED as error:
                last_error = error
                logger.warning("Atlas network error attempt=%d: %s", attempt, error)
                if attempt >= self.max_retries:
                    raise
                time.sleep(self._retry_delay(attempt))
        raise last_error or RuntimeError("Atlas request failed")

    def get_json(self, path, query=None):
        url = f"{self.base_url}{path}" + ("?" + urlencode(query) if query else "")
        for attempt in range(1, self.max_retries + 1):
            resp = self._request(url, f"application/vnd.atlas.{self.api_version}+json")  # with its own retries
            try:
                with resp:
                    return json.load(resp)
            except INTERRUPTED as error:  # cut while the body was read
                if attempt >= self.max_retries:
                    raise
                logger.warning("Atlas answer interrupted attempt=%d/%d: %s", attempt, self.max_retries, error)
                time.sleep(self._retry_delay(attempt))

    def download_log(self, group_id, host_name, log_name, start_date, end_date):
        path = (f"/groups/{quote(group_id, safe='')}/clusters/{quote(host_name, safe='')}"
                f"/logs/{quote(log_name, safe='')}.gz")
        url = f"{self.base_url}{path}?{urlencode({'startDate': start_date, 'endDate': end_date})}"
        return self._request(url, f"application/vnd.atlas.{self.api_version}+gzip")


def list_processes(client, group_id: str) -> list[dict]:
    processes, page, size = [], 1, 500
    while True:
        payload = client.get_json(f"/groups/{quote(group_id, safe='')}/processes",
                                  {"itemsPerPage": size, "pageNum": page, "includeCount": "true", "pretty": "false"})
        batch = payload.get("results", [])
        processes.extend(batch)
        if not batch or len(batch) < size:
            return processes
        page += 1


# Shared / multi-tenant tiers (M0 free, M2, M5, Flex, Serverless): Atlas exposes no log download,
# metrics or Performance Advisor for them, so an all-clusters run must skip them.
_SHARED_PROVIDERS = {"TENANT", "FLEX", "SERVERLESS"}
_SHARED_SIZES = {"M0", "M2", "M5", "FLEX", "SERVERLESS"}
_TIER_NUMBER = re.compile(r"^[MR](\d+)")
MIN_DEDICATED_TIER = 10


def _cluster_sizes(cluster: dict) -> tuple[set[str], set[str]]:
    """(provider names, instance sizes) of a /clusters item, for both API schemas.

    2024-08-05+: replicationSpecs[].regionConfigs[].{providerName, *Specs.instanceSize, effectiveInstanceSize};
    2023-01-01: providerSettings.{providerName, instanceSizeName, effectiveInstanceSizeName}.
    """
    providers, sizes = set(), set()

    def add(value, bucket):
        if isinstance(value, str) and value.strip():
            bucket.add(value.strip().upper())

    settings = cluster.get("providerSettings")
    if isinstance(settings, dict):
        add(settings.get("providerName"), providers)
        add(settings.get("instanceSizeName"), sizes)
        add(settings.get("effectiveInstanceSizeName"), sizes)
    for spec in cluster.get("replicationSpecs") or []:
        for region in (spec.get("regionConfigs") or []) if isinstance(spec, dict) else []:
            if not isinstance(region, dict):
                continue
            add(region.get("providerName"), providers)
            for key in ("electableSpecs", "readOnlySpecs", "analyticsSpecs"):
                hw = region.get(key)
                if isinstance(hw, dict) and (hw.get("nodeCount") is None or hw.get("nodeCount")):
                    add(hw.get("instanceSize"), sizes)
                    add(hw.get("effectiveInstanceSize"), sizes)
    return providers, sizes


def shared_tier(cluster: dict) -> str | None:
    """Tier label when ``cluster`` is shared (< M10: M0/M2/M5, Flex, Serverless), else None.

    Unknown or missing sizes are treated as dedicated (never skip a cluster on missing data).
    """
    providers, sizes = _cluster_sizes(cluster)
    shared = sorted(sizes & _SHARED_SIZES)
    for size in sizes:
        match = _TIER_NUMBER.match(size)
        if match and int(match.group(1)) < MIN_DEDICATED_TIER and size not in shared:
            shared.append(size)
    if shared:
        return "/".join(shared)
    if providers & _SHARED_PROVIDERS:
        return "/".join(sorted(providers & _SHARED_PROVIDERS))
    return None


def list_clusters(client, group_id: str, include_paused: bool = False, include_shared: bool = False,
                  skipped: list | None = None, details: dict | None = None) -> list[str]:
    """Names of the project's clusters usable for log diagnostics.

    Skipped (they produce no downloadable logs or observability data):
    - paused clusters;
    - shared tiers below M10 (M0/M2/M5, Flex, Serverless): Atlas log download, metrics and
      Performance Advisor are not available for them.
    When ``skipped`` is a list, one ``{"name", "status", "tier"}`` dict is appended per skipped cluster.
    When ``details`` is a dict (``target_hosts_cache``), the description of each cluster is kept in it.
    """
    names, page, size = [], 1, 500
    while True:
        payload = client.get_json(f"/groups/{quote(group_id, safe='')}/clusters",
                                  {"itemsPerPage": size, "pageNum": page, "includeCount": "true"})
        batch = payload.get("results", []) if isinstance(payload, dict) else []
        for item in batch:
            name = item.get("name") if isinstance(item, dict) else None
            if not name:
                continue
            if item.get("paused") and not include_paused:
                logger.info("Cluster %s is paused: skipped", name)
                if skipped is not None:
                    skipped.append({"name": name, "status": "skipped_paused", "tier": None})
                continue
            tier = shared_tier(item)
            if tier and not include_shared:
                logger.info("Cluster %s is a shared tier (%s, below M10): skipped, Atlas provides no "
                            "logs or observability for it", name, tier)
                if skipped is not None:
                    skipped.append({"name": name, "status": "skipped_shared_tier", "tier": tier})
                continue
            names.append(name)
            if details is not None:
                details[CLUSTER, name] = item
        if not batch or len(batch) < size:
            return names
        page += 1


def _strip_port(host: str) -> str:
    host = (host or "").strip().lower()
    return host.rsplit(":", 1)[0] if host.rsplit(":", 1)[-1].isdigit() else host


def _hosts_from_uri(uri: str) -> tuple[list[str], str | None]:
    """Hosts and replicaSet of a non-SRV ``mongodb://`` connection string."""
    if not isinstance(uri, str) or not uri.startswith("mongodb://"):
        return [], None
    rest = uri[len("mongodb://"):]
    hosts_part, _, tail = rest.partition("/")
    hosts_part = hosts_part.rsplit("@", 1)[-1]
    replica_set = None
    match = re.search(r"(?:^|[?&])replicaSet=([^&]+)", tail)
    if match:
        replica_set = match.group(1)
    return [_strip_port(h) for h in hosts_part.split(",") if h.strip()], replica_set


PROCESSES, CLUSTER = "/processes", "/clusters"  # keys of target_hosts_cache, next to the cluster names


def cluster_identity(client, group_id: str, cluster_name: str, details: dict | None = None) -> dict:
    """What identifies the processes of ``cluster_name`` in the project's /processes list.

    Atlas processes carry no cluster name. They are matched through (1) the host names of
    the cluster connection strings, (2) host-label prefixes (``<prefix>-shard-NN-NN`` /
    ``<prefix>-config-NN-NN``) derived from those hosts, from the replica-set names and
    from the cluster name itself, and (3) replica-set name prefixes.
    """
    hosts, replica_sets = set(), set()
    try:
        details = details or client.get_json(
            f"/groups/{quote(group_id, safe='')}/clusters/{quote(cluster_name, safe='')}")
    except HTTPError as error:
        if error.code == 404:
            raise ValueError(f"Cluster {cluster_name!r} was not found in project {group_id}") from error
        logger.warning("Cluster details unavailable for %s (HTTP %s): matching by cluster name only",
                       cluster_name, error.code)
        details = {}
    except Exception as error:  # network/parse: the name-based rule still applies
        logger.warning("Cluster details unavailable for %s (%s): matching by cluster name only",
                       cluster_name, type(error).__name__)
        details = {}
    if not isinstance(details, dict):
        details = {}
    strings = details.get("connectionStrings") if isinstance(details.get("connectionStrings"), dict) else {}
    for uri in [details.get("mongoURI"), strings.get("standard"), strings.get("private")]:
        found, replica_set = _hosts_from_uri(uri)
        hosts.update(found)
        if replica_set:
            replica_sets.add(replica_set.lower())
    name = cluster_name.lower()
    # Atlas host names start with the (lower-case) cluster name, truncated for long names.
    prefixes = {name, name[:23]}
    for host in hosts:
        match = _HOST_LABEL_PREFIX.match(host.split(".", 1)[0])
        if match:
            prefixes.add(match.group(1))
    for replica_set in replica_sets:
        match = _RS_PREFIX.match(replica_set)
        if match:
            prefixes.add(match.group(1))
    return {"cluster_name": cluster_name, "hosts": hosts, "prefixes": {p for p in prefixes if p},
            "replica_sets": replica_sets}


def process_in_cluster(process: dict, identity: dict) -> bool:
    names = [_strip_port(process.get(k) or "") for k in ("hostname", "userAlias")]
    names = [n for n in names if n]
    if any(n in identity["hosts"] for n in names):
        return True
    for host in names:
        label = host.split(".", 1)[0]
        for prefix in identity["prefixes"]:
            # Exact suffix rule: "prod" never matches "prod-eu-shard-00-00".
            if label.startswith(prefix + "-") and _NODE_LABEL_SUFFIX.match(label[len(prefix) + 1:]):
                return True
    replica_set = str(process.get("replicaSetName") or "").lower()
    if replica_set:
        if replica_set in identity["replica_sets"]:
            return True
        match = _RS_PREFIX.match(replica_set)
        if match and match.group(1) in identity["prefixes"]:
            return True
    return False


def _strong_match(process: dict, identity: dict) -> bool:
    names = {_strip_port(process.get(k) or "") for k in ("hostname", "userAlias")} - {""}
    replica_set = str(process.get("replicaSetName") or "").lower()
    return bool(names & identity["hosts"]) or bool(replica_set and replica_set in identity["replica_sets"])


def expand_identity(identity: dict, processes: list[dict]) -> dict:
    """Learn the internal prefixes of the cluster from the processes that matched it exactly.

    Atlas lists processes under internal names (``atlas-<id>-shard-00-00`` / replica set
    ``atlas-<id>-shard-0``) while ``userAlias`` keeps the cluster-name form. A process matched
    through an exact connection-string host or replica-set name gives the internal prefix that
    the cluster's other shards / config servers share.
    """
    prefixes = set(identity["prefixes"])
    for process in processes:
        if not _strong_match(process, identity):
            continue
        for key in ("hostname", "userAlias"):
            match = _HOST_LABEL_PREFIX.match(_strip_port(process.get(key) or "").split(".", 1)[0])
            if match:
                prefixes.add(match.group(1))
        match = _RS_PREFIX.match(str(process.get("replicaSetName") or "").lower())
        if match:
            prefixes.add(match.group(1))
    return {**identity, "prefixes": prefixes}


def process_matches_cluster(process: dict, config: dict, identity: dict | None = None) -> bool:
    """Is this project process one of the target nodes?

    ``hostnames`` (exact list) is an explicit override. Otherwise, when ``cluster_name`` is
    set, the process must belong to that cluster; ``host_selector`` only narrows further.
    """
    hostname, alias = process.get("hostname", ""), process.get("userAlias", "")
    if config.get("hostnames"):
        return hostname in set(config["hostnames"]) or alias in set(config["hostnames"])
    if identity is not None and not process_in_cluster(process, identity):
        return False
    if config.get("host_selector"):
        return bool(re.search(config["host_selector"], f"{hostname} {alias}", re.I))
    return True


def log_names_for_process(process: dict, config: dict) -> list[str]:
    configured = config.get("log_names", ["auto"])
    if isinstance(configured, str):
        configured = [configured]
    is_mongos = process.get("typeName") == "SHARD_MONGOS"
    if "auto" in configured:
        return ["mongos" if is_mongos else "mongodb"]
    return [n for n in configured
            if not (is_mongos and n.startswith("mongodb")) and not (not is_mongos and n.startswith("mongos"))]


def target_hosts(config: dict, client=None) -> list[dict]:
    """Data-bearing processes of ``cluster_name`` only (never the other clusters of the project).

    An empty ``cluster_name`` keeps the project-wide selection; the agent instead iterates
    list_clusters() and calls this once per cluster.
    """
    validate_config(config)
    cluster = (config.get("cluster_name") or "").strip()
    cache = config.get("target_hosts_cache")  # optional dict of a caller that runs several stages and days
    if cache is not None and cluster in cache:
        return cache[cluster]
    client = client or AtlasClient(config)
    identity = None
    if cluster and not config.get("hostnames"):
        identity = cluster_identity(client, config["group_id"], cluster, (cache or {}).get((CLUSTER, cluster)))
    processes = (cache or {}).get(PROCESSES) or list_processes(client, config["group_id"])
    if identity is not None:
        identity = expand_identity(identity, processes)
    targets = [p for p in processes
               if p.get("typeName") != "NO_DATA" and process_matches_cluster(p, config, identity)]
    if not targets:
        raise NoMatchingHosts(f"No hosts matched cluster {cluster or '(all)'!r} among {len(processes)} "
                              "project processes. Check cluster_name, host_selector or hostnames.")
    logger.info("Cluster %s: %d of %d project processes selected", cluster or "(all)", len(targets), len(processes))
    if cache is not None:
        cache[cluster] = targets
    return targets


DOWNLOADS = 8  # logs downloaded at the same time in this process
_slots: dict[int, threading.BoundedSemaphore] = {}
_slots_lock = threading.Lock()


def _download_slots(limit: int) -> threading.BoundedSemaphore:
    """Shared by every archive_logs call of the process, so clusters in parallel do not multiply the limit."""
    with _slots_lock:
        return _slots.setdefault(limit, threading.BoundedSemaphore(limit))


def archive_logs(config: dict, log_date: str | None = None, sink=None, exists=None, client=None) -> dict:
    """Download each target host log for `log_date` and hand it to `sink(entry, fileobj, metadata)`.

    `exists(entry) -> bool` (optional) lets the caller skip logs already archived. Up to
    ``download_concurrency`` logs (default 8) are downloaded at once: `sink` and `exists` run in threads.
    """
    if sink is None:
        raise ValueError("sink is required (use local_dir_sink() for local output)")
    validate_config(config)
    client = client or AtlasClient(config)
    log_date = log_date or previous_day(config["timezone"])
    start, end = day_window(log_date, config["timezone"])
    group_id, cluster = config["group_id"], config.get("cluster_name") or ""

    limit = max(1, int(config.get("download_concurrency") or DOWNLOADS))
    slots = _download_slots(limit)

    def one(job):
        """(log entry or None, skipped path or None, failure or None)"""
        process, host, log_name = job
        with slots:
            host_dir = safe_filename(host)
            entry = {"host": host, "host_dir": host_dir, "log_name": log_name, "log_date": log_date,
                     "process_type": process.get("typeName"),
                     "relative_path": f"{log_date}/{host_dir}/mongodb/{log_name}.gz"}
            if exists is not None and exists(entry):
                logger.info("Already archived, skipping %s", entry["relative_path"])
                return {**entry, "status": "skipped_existing"}, entry["relative_path"], None
            metadata = {"cluster": cluster, "host": host, "log-name": log_name,
                        "start-date": str(start), "end-date": str(end)}
            response = body = None
            started = time.perf_counter()
            try:
                # An Atlas HTTP response can reset halfway through a long read.
                # Restart from a fresh response; the sink must not publish a
                # partially read object (the S3 sink stages before uploading).
                for transfer_attempt in range(1, getattr(client, "max_retries", 3) + 1):
                    try:
                        response = client.download_log(group_id, host, log_name, start, end)
                        with response:
                            body = CheckedBody(response)
                            location = sink(entry, body, metadata)
                        break
                    except INTERRUPTED as interrupted:
                        if not is_interrupted(interrupted) or transfer_attempt >= getattr(client, "max_retries", 3):
                            raise
                        logger.warning("Atlas log download cut host=%s log=%s attempt=%d/%d received_mib=%.1f (%s: %s): "
                                       "starting again", host, log_name, transfer_attempt,
                                       getattr(client, "max_retries", 3), (body.size if body else 0) / 1024 ** 2,
                                       type(interrupted).__name__, interrupted)
                        time.sleep(client._retry_delay(transfer_attempt) if hasattr(client, "_retry_delay") else min(2 ** (transfer_attempt - 1), 30))
                    finally:
                        if response is not None:
                            response.close()
                            response = None
                    body = None
                return {**entry, "status": "downloaded", "location": location,
                        "elapsed_seconds": round(time.perf_counter() - started, 3)}, None, None
            except Exception as error:
                # A network failure is explained by its message; the traceback is kept for anything else.
                logger.error("Download failed host=%s log=%s error=%s: %s", host, log_name, type(error).__name__,
                             str(error)[:300], exc_info=not is_interrupted(error))
                return None, None, {"host": host, "log_name": log_name, "error": f"{type(error).__name__}: {error}"[:500]}
            finally:
                if response is not None:
                    response.close()

    jobs = [(process, process["hostname"], log_name) for process in target_hosts(config, client)
            if process.get("hostname") for log_name in log_names_for_process(process, config)]
    if min(limit, len(jobs)) > 1:
        with ThreadPoolExecutor(min(limit, len(jobs)), thread_name_prefix="atlas-log") as pool:
            results = list(pool.map(one, jobs))  # keeps the node order
    else:
        results = [one(job) for job in jobs]
    logs, skipped, failed = ([r[i] for r in results if r[i] is not None] for i in range(3))
    if not logs:
        raise RuntimeError(json.dumps({"log_date": log_date, "failed": failed}))
    return {"log_date": log_date, "cluster": cluster, "logs": logs, "skipped_existing": skipped, "failed": failed}


def local_dir_sink(output_dir: str | Path):
    root = Path(output_dir)

    def sink(entry, fileobj, metadata):
        path = root / entry["relative_path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".partial")  # a cut download must not look like an archived log
        try:
            with partial.open("wb") as out:
                shutil.copyfileobj(fileobj, out, 8 * 1024 * 1024)
            os.replace(partial, path)
        finally:
            partial.unlink(missing_ok=True)
        path.with_suffix(".gz.meta.json").write_text(json.dumps(metadata, indent=2))
        return str(path)
    return sink


def _load_cli_config(path: str | None) -> dict:
    if path:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    if os.environ.get("ATLAS_CONFIG_JSON"):
        return json.loads(os.environ["ATLAS_CONFIG_JSON"])
    raise SystemExit("Provide --config FILE or ATLAS_CONFIG_JSON")


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", help="JSON file with Atlas config (see references/config-schema.md)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list-clusters")
    sub.add_parser("list-hosts")
    d = sub.add_parser("download")
    d.add_argument("--output-dir", required=True)
    d.add_argument("--log-date")
    d.add_argument("--overwrite", action="store_true")
    args = p.parse_args(argv)
    config = _load_cli_config(args.config)
    validate_config(config)
    if args.cmd == "list-clusters":
        print(json.dumps(list_clusters(AtlasClient(config), config["group_id"]), indent=2))
        return 0
    # Empty cluster_name: every dedicated (M10+) cluster of the project, each under its own <cluster>/
    # folder. Shared tiers (M0/M2/M5, Flex) are skipped: Atlas exposes no logs for them.
    clusters = [config["cluster_name"]] if config.get("cluster_name") else \
        list_clusters(AtlasClient(config), config["group_id"])
    multi = not config.get("cluster_name")
    if args.cmd == "list-hosts":
        out = {}
        for name in clusters:
            try:
                hosts = target_hosts({**config, "cluster_name": name})
            except NoMatchingHosts:
                if not multi:
                    raise
                hosts = []
            out[name] = [{"hostname": h.get("hostname"), "typeName": h.get("typeName"),
                          "logs": log_names_for_process(h, config)} for h in hosts]
        print(json.dumps(out if multi else out[clusters[0]], indent=2))
        return 0
    results, errors = {}, 0
    for name in clusters:
        root = Path(args.output_dir) / safe_filename(name) if multi else Path(args.output_dir)
        exists = None if args.overwrite else (lambda e, root=root: (root / e["relative_path"]).is_file())
        try:
            results[name] = archive_logs({**config, "cluster_name": name}, args.log_date,
                                         sink=local_dir_sink(root), exists=exists)
        except Exception as error:  # one cluster never blocks the others
            if not multi:
                raise
            errors += 1
            logger.exception("Cluster %s download failed", name)
            results[name] = {"cluster": name, "error": str(error)[:500]}
    print(json.dumps(results if multi else results[clusters[0]], indent=2))
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
