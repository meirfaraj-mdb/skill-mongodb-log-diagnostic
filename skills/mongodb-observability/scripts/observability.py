"""Read-only MongoDB observability collectors.

Atlas Query Shape Insights uses the documented Atlas Admin API v2 endpoint:
GET /groups/{groupId}/clusters/{clusterName}/queryShapeInsights/summaries.
The endpoint is cluster-scoped; a per-node result is obtained with ``processIds``.
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode
from urllib.request import HTTPDigestAuthHandler, HTTPPasswordMgrWithDefaultRealm, Request, build_opener


def resolve_query_shape_source(config: dict) -> str:
    source = config.get("query_shape_source", "auto")
    if source == "auto":
        return "atlas_api" if config.get("deployment_type", "atlas") == "atlas" else "mongodb"
    if source not in {"atlas_api", "mongodb", "bucket", "disabled"}:
        raise ValueError("query_shape_source must be atlas_api, mongodb, bucket, disabled, or auto")
    return source


def _atlas_base(config: dict) -> str:
    return config.get("atlas_base_url", "https://cloud.mongodb.com/api/atlas/v2").rstrip("/")


def atlas_query_shape_url(config: dict) -> str:
    """Build the documented v2 summary endpoint; override remains optional."""
    override = config.get("atlas_query_stats_url")
    if override:
        return override.format(group_id=quote(config["group_id"], safe=""),
                               cluster_name=quote(config["cluster_name"], safe=""))
    return (
        f"{_atlas_base(config)}/groups/{quote(config['group_id'], safe='')}"
        f"/clusters/{quote(config['cluster_name'], safe='')}/queryShapeInsights/summaries"
    )


def _atlas_opener(config: dict):
    """This thread's keep-alive session (Digest auth). Both origins are registered because custom Atlas base URLs
    are supported for test/proxy environments."""
    from agent.atlas_http import session
    return session(("https://cloud.mongodb.com", _atlas_base(config)),
                   config["atlas_public_key"], config["atlas_private_key"])


def _process_id(host: str, port: int | str | None) -> str:
    # Atlas permits hostname:port. Preserve an already-qualified host:port.
    if host.rsplit(":", 1)[-1].isdigit() and host.count(":") == 1:
        return host
    return f"{host}:{port or 27017}"


QSI_EMPTY_REASONS = {
    "no_shapes_in_cluster": "Query Shape Insights returned no shape for the whole cluster in this window: no "
                            "sampled read (find/aggregate/distinct) was recorded. Possible causes: idle or low-traffic "
                            "cluster, write-only workload (writes are not collected before MongoDB 9.0), cluster below "
                            "M10 or MongoDB < 8.0, or a project-level opt-out of query statistics.",
    "collected_on_mongos_only": "Sharded cluster: Query Shape Insights collects $queryStats on mongos only, so a "
                                "shard or config-server mongod returns no shape. Cluster-wide shapes are stored once "
                                "under cluster/queryStats/.",
    "no_reads_on_this_process": "Other processes of the cluster have shapes but this one has none in the window: "
                                "typically a secondary when the application reads from the primary only.",
    "process_id_not_matched": "This process id returned nothing, but an alternative id of the same process "
                              "(hostname:port / alias:port) returned shapes.",
    "per_process_request_failed": "The per-process Query Shape Insights request failed (HTTP/API error) for every "
                                  "id of this process; the cluster-wide result was used instead.",
}
# Summaries carry no processId: a cluster-wide response cannot be divided by node. On fallback,
# every node file receives the same cluster-wide list, marked scope=cluster.
CLUSTER_COPY_NOTE = ("Cluster-wide Query Shape Insights copied to this node because the per-process request "
                     "returned no data. Summaries do not identify the process that ran them: do not attribute "
                     "these shapes to this node.")
_CLUSTER_WIDE_CACHE: dict = {}
_CLUSTER_WIDE_LOCK = threading.Lock()  # nodes are collected at the same time: one call per cluster/window


def _qsi_summaries(payload) -> list:
    if not isinstance(payload, dict):
        return []
    rows = payload.get("summaries") or payload.get("results") or []
    return rows if isinstance(rows, list) else []


def _qsi_get(config, params):
    url = atlas_query_shape_url(config) + "?" + urlencode(params, doseq=True)
    api_version = config.get("api_version", "2025-03-12")
    request = Request(url, headers={
        "Accept": f"application/vnd.atlas.{api_version}+json",
        "User-Agent": "mongodb-log-diagnostic-observability/1.0",
    })
    from agent.atlas_http import get_json
    return get_json(_atlas_opener(config), request, config)


def _alt_process_ids(process_id, process):
    """Other ids Atlas may use for the same process: hostname:port and userAlias:port."""
    port = None
    if process_id and process_id.rsplit(":", 1)[-1].isdigit():
        port = process_id.rsplit(":", 1)[-1]
    process = process or {}
    port = str(process.get("port") or port or 27017)
    out = []
    for host in (process.get("hostname"), process.get("userAlias"), process.get("user_alias")):
        if host:
            candidate = host if (host.rsplit(":", 1)[-1].isdigit() and host.count(":") == 1) else f"{host}:{port}"
            if candidate != process_id and candidate not in out:
                out.append(candidate)
    return out


def collect_query_shapes(config: dict, host: str | None = None, process_id: str | None = None,
                         log_date: str | None = None, now: datetime | None = None,
                         process: dict | None = None) -> dict:
    """Fetch Atlas query-shape summaries for exactly one log day.

    The window is [local midnight, next local midnight) of ``log_date`` in the configured
    timezone, bounded by the 7-day Query Shape Insights retention (see
    agent.observability_contract.query_shape_window). Days outside retention raise
    QueryShapeWindowUnavailable so the stage records ``out_of_retention`` instead of
    storing another day's data.

    ``process_id`` is normally derived from Atlas process discovery by the caller.
    Omit it only when a cluster-wide snapshot is explicitly wanted.

    Order: (1) per process, as before, then the other ids of the same process
    (hostname:port / userAlias:port); (2) when every per-process attempt failed (HTTP/API
    error) or returned no summary, ONE cluster-wide call per cluster/window (cached);
    (3) the cluster-wide result is copied to this node's file with ``scope: "cluster"`` and an
    ``attribution_note`` (``query_shape_split_to_nodes``, default true). Summaries carry no
    processId, so the cluster-wide list cannot be divided by node. ``diagnostics.reason``
    explains the fallback (see QSI_EMPTY_REASONS); ``cluster_wide`` is also returned so the
    stage stores it once under cluster/queryStats/.
    """
    if not log_date:
        raise ValueError("log_date is required for Atlas query-shape collection")
    if not config.get("group_id") or not config.get("cluster_name"):
        raise ValueError("group_id and cluster_name are required for Atlas query-shape collection")
    if not config.get("atlas_public_key") or not config.get("atlas_private_key"):
        raise ValueError("Atlas API credentials are required for Atlas query-shape collection")

    from agent.observability_contract import query_shape_window
    since, until, complete_day = query_shape_window(log_date, config.get("timezone") or "UTC", now)
    window_hours = round((until - since).total_seconds() / 3600, 2)
    base_params: list[tuple[str, str]] = [
        ("since", str(int(since.timestamp() * 1000))),
        ("until", str(int(until.timestamp() * 1000))),
        ("nSummaries", str(min(max(int(config.get("query_stats_max_summaries", 100)), 1), 100))),
    ]
    for command in config.get("query_shape_commands", []):
        base_params.append(("commands", str(command)))
    requested_process_id = process_id or config.get("atlas_process_ids", {}).get(host or "")
    diagnostics = {"process_type": (process or {}).get("typeName") or (process or {}).get("type")}
    if not requested_process_id:
        payload = _qsi_get(config, base_params)
        used_process_id, scope, cluster_wide = None, "cluster", None
        diagnostics["per_process_summaries"] = None
    else:
        # 1) Per process, as before; then the other ids of the same process.
        payload, used_process_id, errors, tried = None, requested_process_id, [], []
        candidates = [requested_process_id]
        if config.get("query_shape_empty_diagnostics", True):
            candidates += _alt_process_ids(requested_process_id, process)
        for candidate in candidates:
            tried.append(candidate)
            try:
                attempt = _qsi_get(config, base_params + [("processIds", candidate)])
            except Exception as exc:  # HTTP/API error: try the next id, then the cluster-wide call
                errors.append({"processId": candidate, "error_type": type(exc).__name__,
                               "status": getattr(exc, "code", None)})
                continue
            if payload is None or _qsi_summaries(attempt):
                payload, used_process_id = attempt, candidate
            if _qsi_summaries(attempt):
                if candidate != requested_process_id:
                    diagnostics["reason"] = "process_id_not_matched"
                break
        diagnostics.update(per_process_summaries=len(_qsi_summaries(payload)), process_ids_tried=tried)
        if errors:
            diagnostics["per_process_errors"] = errors
        scope, cluster_wide = "process", None
        fallback = config.get("query_shape_cluster_fallback", config.get("query_shape_empty_diagnostics", True))
        if not _qsi_summaries(payload) and (fallback or payload is None):
            # 2) Failed or empty per host: get all hosts once per cluster/window (cached).
            cache_key = (config.get("group_id"), config.get("cluster_name"), base_params[0][1], base_params[1][1])
            with _CLUSTER_WIDE_LOCK:
                if cache_key not in _CLUSTER_WIDE_CACHE:
                    _CLUSTER_WIDE_CACHE[cache_key] = _qsi_get(config, base_params)
                cluster_wide = _CLUSTER_WIDE_CACHE[cache_key]
            count = len(_qsi_summaries(cluster_wide))
            diagnostics["cluster_wide_summaries"] = count
            ptype = str(diagnostics.get("process_type") or "")
            if count == 0:
                diagnostics["reason"] = "no_shapes_in_cluster"
            elif payload is None:
                diagnostics["reason"] = "per_process_request_failed"
            elif ptype.startswith("SHARD_") and ptype != "SHARD_MONGOS":
                diagnostics["reason"] = "collected_on_mongos_only"
            else:
                diagnostics["reason"] = "no_reads_on_this_process"
            if payload is None or (count and config.get("query_shape_split_to_nodes", True)):
                # 3) Copy ("split") the cluster-wide file to this node, clearly marked.
                payload, scope, used_process_id = cluster_wide, "cluster", None
                if count:
                    diagnostics["fallback"] = "cluster_wide_copy"
    if diagnostics.get("reason"):
        diagnostics["explanation"] = QSI_EMPTY_REASONS[diagnostics["reason"]]
    collection = payload.get("queryStatsCollection") if isinstance(payload, dict) else None
    if isinstance(collection, dict):
        diagnostics["collection_mode"] = collection.get("mode")
    result = {
        "source": "atlas_query_shape_insights",
        "endpoint": atlas_query_shape_url(config),
        "host": host,
        "processId": used_process_id,
        "requestedProcessId": requested_process_id,
        "scope": scope,
        "window": {"since": since.isoformat(), "until": until.isoformat(), "hours": window_hours,
                   "log_date": log_date, "timezone": config.get("timezone") or "UTC",
                   "complete_day": complete_day},
        "retrievedAt": datetime.now(timezone.utc).isoformat(),
        "data": payload,
        "diagnostics": diagnostics,
    }
    if scope == "cluster" and requested_process_id:
        result["attribution_note"] = CLUSTER_COPY_NOTE
    if cluster_wide is not None and _qsi_summaries(cluster_wide):
        result["cluster_wide"] = {"source": "atlas_query_shape_insights", "scope": "cluster",
                                  "endpoint": atlas_query_shape_url(config), "window": result["window"],
                                  "retrievedAt": result["retrievedAt"], "data": cluster_wide}
    return result


# Collector v2: imports are from the bundled application, not external services.
from agent.observability_contract import sanitize, timestamp


def _envelope(source, host, basis, data, **extra):
    return sanitize({"schema_version": 2, "source": source, "host": host,
                     "retrievedAt": datetime.now(timezone.utc).isoformat(),
                     "temporal_basis": basis, "data": data, **extra})


def _bounded(cursor, limit):
    rows = []
    try:
        for row in cursor:
            if len(rows) >= limit:
                return rows, True
            rows.append(row)
        return rows, False
    finally:
        if hasattr(cursor, "close"):
            cursor.close()


def _mongo_client(config, host):
    template = config.get("mongodb_uri_template")
    if not template:
        raise ValueError("Set MONGODB_LOG_DIAG_MONGODB_URI_TEMPLATE for direct-node collection")
    uri = template.format(host=host)
    # Node-local counters require direct connections; do not silently read another node.
    if uri.startswith("mongodb+srv://"):
        raise ValueError("Node-local observability requires mongodb:// direct-node URI, not SRV")
    from pymongo import MongoClient
    return MongoClient(uri, directConnection=True,
                       serverSelectionTimeoutMS=int(config.get("mongodb_timeout_ms", 30000)),
                       connectTimeoutMS=int(config.get("mongodb_timeout_ms", 30000)),
                       socketTimeoutMS=int(config.get("mongodb_timeout_ms", 30000)),
                       appname="mongodb-log-diagnostic-observability")


def collect_query_stats_mongodb(config, host):
    with _mongo_client(config, host) as client:
        rows, truncated = _bounded(client.admin.aggregate(
            [{"$queryStats": {}}], maxTimeMS=int(config.get("mongodb_max_time_ms", 30000))),
            int(config.get("observability_max_rows", 1000)))
    return _envelope("mongodb_queryStats", host, "cumulative_since_entry_creation_or_reset", rows,
                     truncated=truncated,
                     limitations=["Not a rolling 24-hour series. Entries can reset or be evicted; use comparable snapshots for deltas."])


def collect_mongodb(config, host, kind):
    if kind == "query_stats":
        return collect_query_stats_mongodb(config, host)
    if kind == "query_plans":
        return collect_query_plans(config, host)
    limit = int(config.get("index_stats_max_collections", 1000))
    row_limit = int(config.get("observability_max_rows", 1000))
    max_time = int(config.get("mongodb_max_time_ms", 30000))
    collections, errors, truncated = [], [], False
    with _mongo_client(config, host) as client:
        for database in client.list_database_names():
            if database in {"admin", "config", "local"}:
                continue
            db = client[database]
            for name in db.list_collection_names():
                if name.startswith("system."):
                    continue
                if len(collections) >= limit:
                    truncated = True
                    break
                ns = f"{database}.{name}"
                try:
                    if kind == "index_definitions":
                        rows, capped = _bounded(db[name].list_indexes(), row_limit)
                        collections.append({"namespace": ns, "indexes": rows, "truncated": capped})
                    elif kind == "index_stats":
                        rows, capped = _bounded(db[name].aggregate([{"$indexStats": {}}], maxTimeMS=max_time), row_limit)
                        collections.append({"namespace": ns, "indexes": rows, "truncated": capped})
                    elif kind == "coll_stats":
                        rows, capped = _bounded(db[name].aggregate(
                            [{"$collStats": {"storageStats": {}, "latencyStats": {"histograms": False}, "count": {}}}],
                            maxTimeMS=max_time), row_limit)
                        collections.append({"namespace": ns, "stats": rows, "truncated": capped})
                    elif kind == "profiler":
                        # Never enable profiling or change its level. Read an existing profiler only.
                        continue
                    else:
                        raise ValueError("Unsupported MongoDB collector")
                except Exception as exc:
                    errors.append({"namespace": ns, "error_type": type(exc).__name__})
            if kind == "profiler":
                since = datetime.now(timezone.utc) - timedelta(hours=24)
                try:
                    rows, capped = _bounded(db["system.profile"].find({"ts": {"$gte": since}}).sort("ts", -1)
                                           .limit(row_limit + 1).max_time_ms(max_time), row_limit)
                    collections.append({"database": database, "records": rows, "truncated": capped})
                except Exception as exc:
                    errors.append({"database": database, "error_type": type(exc).__name__})
            if truncated:
                break
    basis = {"index_definitions": "current_snapshot", "index_stats": "since_index_counter_reset",
             "coll_stats": "current_storage_snapshot_and_cumulative_latency_counters",
             "profiler": "available_profiler_records_last_24h"}[kind]
    result = _envelope("mongodb_" + kind, host, basis, {}, collections=collections,
                       errors=errors, truncated=truncated)
    if kind == "profiler":
        result["limitations"] = ["Coverage depends on pre-existing profiler sampling, filtering and retention. Collection does not enable profiling."]
    return result


def collect_index_stats(config, host):
    return collect_mongodb(config, host, "index_stats")


def collect_query_plans(config, host):
    """Explain explicitly supplied find shapes, queryPlanner only; never execute arbitrary commands."""
    plans, errors = [], []
    with _mongo_client(config, host) as client:
        for item in config.get("query_plan_requests", [])[:int(config.get("observability_max_rows", 1000))]:
            try:
                namespace = item["namespace"]
                database, collection = namespace.split(".", 1)
                if database in {"admin", "local", "config"} or collection.startswith("system."):
                    raise ValueError("Internal collection explain is not permitted")
                command = {"find": collection, "filter": item.get("filter", {})}
                if "sort" in item:
                    command["sort"] = item["sort"]
                if "projection" in item:
                    command["projection"] = item["projection"]
                plan = client[database].command({"explain": command, "verbosity": "queryPlanner",
                                                "maxTimeMS": int(config.get("mongodb_max_time_ms", 30000))})
                plans.append({"namespace": namespace, "queryShapeHash": item.get("queryShapeHash"),
                              "queryHash": item.get("queryHash"), "plan": plan})
            except Exception as exc:
                errors.append({"error_type": type(exc).__name__})
    return _envelope("mongodb_explain", host, "current_plan_snapshot", plans, errors=errors,
                     limitations=["Only explicitly configured find requests; queryPlanner does not measure execution time."])


def _api_pages(config, url, source):
    """Bounded pagination, same-origin HTTPS only; never persist raw API errors or auth headers."""
    from urllib.parse import urljoin, urlsplit
    from agent.atlas_http import get_json
    origin = urlsplit(url)
    if origin.scheme != "https":
        raise ValueError("Observability API must use HTTPS")
    if source == "atlas_api":
        opener = _atlas_opener(config)
        accept = f"application/vnd.atlas.{config.get('api_version', '2025-03-12')}+json"
    else:
        pm = HTTPPasswordMgrWithDefaultRealm()
        pm.add_password(None, f"{origin.scheme}://{origin.netloc}",
                        config["ops_manager_public_key"], config["ops_manager_private_key"])
        opener = build_opener(HTTPDigestAuthHandler(pm))
        accept = "application/json"
    pages, next_url = [], url
    for _ in range(int(config.get("observability_api_max_pages", 10))):
        parsed = urlsplit(next_url)
        if (parsed.scheme, parsed.netloc) != (origin.scheme, origin.netloc):
            raise ValueError("Refusing cross-origin API pagination")
        payload = get_json(opener, Request(next_url, headers={"Accept": accept}), config)
        pages.append(payload)
        links = payload.get("links", []) if isinstance(payload, dict) else []
        next_link = next((x.get("href") for x in links if x.get("rel") == "next"), None)
        if not next_link:
            return pages, False
        next_url = urljoin(next_url, next_link)
    return pages, True


def _api_window(config, log_date, now):
    """Return (start, end, basis, extra_window) for metrics/advisor.

    With ``log_date`` the window is the log day in the configured timezone (same boundaries
    as the downloaded logs), clamped to ``now`` for the current day. Without it, the legacy
    rolling 24h window is used.
    """
    now = now or datetime.now(timezone.utc)
    if not log_date:
        return now - timedelta(hours=24), now, "requested_api_window", {}
    from agent.observability_contract import log_day_window
    start, end = log_day_window(log_date, config.get("timezone") or "UTC")
    if start >= now:
        raise ValueError(f"log day {log_date} has not started yet")
    complete_day = end <= now
    return start, min(end, now), "log_day_window", {
        "log_date": log_date, "timezone": config.get("timezone") or "UTC", "complete_day": complete_day}


def collect_api(config, host, process_id, kind, source, log_date=None, now=None, process=None):
    if kind == "query_stats":
        if source != "atlas_api":
            raise ValueError("Ops Manager query statistics API is unsupported")
        result = collect_query_shapes(config, host, process_id, log_date=log_date, now=now, process=process)
        result["schema_version"] = 2
        result["temporal_basis"] = "log_day_window" if log_date else "requested_api_window"
        result["limitations"] = ["Log-day window bounded by the 7-day Query Shape Insights retention; "
                                 "availability, sampling and summary limits depend on the API."]
        return sanitize(result)
    if kind not in {"metrics", "advisor"}:
        raise ValueError("Unsupported API kind")
    group = quote(config["group_id"], safe="")
    if source == "atlas_api":
        target = quote(process_id or _process_id(host, 27017), safe="")
        base = f"{_atlas_base(config)}/groups/{group}/processes/{target}"
    else:
        base_url = config.get("ops_manager_base_url", "").rstrip("/")
        target_id = config.get("ops_manager_host_ids", {}).get(host)
        if not base_url or not target_id:
            raise ValueError("Ops Manager base URL and explicit host-ID mapping are required")
        base = f"{base_url}/groups/{group}/hosts/{quote(target_id, safe='')}"
    start, end, basis, extra = _api_window(config, log_date, now)
    hours = round((end - start).total_seconds() / 3600, 2)
    if kind == "metrics":
        return _collect_measurements(config, host, base, source, start, end,
                                     basis=basis, extra_window=extra, now=now, process=process)
    else:
        params = {"since": int(start.timestamp() * 1000),
                  "duration": int((end - start).total_seconds() * 1000)}
        url = base + "/performanceAdvisor/suggestedIndexes?" + urlencode(params)
    pages, truncated = _api_pages(config, url, source)
    return _envelope(source + "_" + kind, host, basis, pages, truncated=truncated,
                     window={"since": start.isoformat(), "until": end.isoformat(), "hours": hours, **extra},
                     limitations=["API support, permissions and retention depend on deployment version/tier; unsupported responses are reported, not replaced with fabricated data."])


METRIC_GRANULARITIES = {"PT1M", "PT5M", "PT1H", "P1D"}
# Atlas keeps minute-level measurements for a limited time; older log days fall back to PT1H.
FINE_GRANULARITY_RETENTION = timedelta(hours=48)


# (project, cluster, process type) -> names Atlas returns neither with nor without ``m``.
_NOT_RETURNED: dict = {}


def _keep_measurements(pages, names):
    """(pages with only the measurements in ``names``, set of the names found)."""
    wanted, kept, found = set(names), [], set()
    for page in pages:
        if isinstance(page, dict):
            rows = [m for m in page.get("measurements") or [] if isinstance(m, dict) and m.get("name") in wanted]
            found.update(m["name"] for m in rows)
            if rows:
                kept.append({**page, "measurements": rows})
    return kept, found


def _iso_z(value):
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _collect_measurements(config, host, base, source, start, end, basis="requested_api_window",
                          extra_window=None, now=None, process=None):
    """Keep only the measurements needed by the configured per-node graph groups.

    More than 10 names: one request without ``m`` returns every measurement of the process, and the
    needed ones are kept by name.  Names missing from that answer are then requested explicitly; those
    Atlas does not return either are not asked again for the same cluster and process type.

    Explicit names: Atlas accepts at most 10 repeated ``m`` values per request and rejects the whole
    request when any value is invalid, so names are validated against the documented list and sent in
    batches.  A rejected batch (HTTP 400, or 404 INVALID_METRIC_NAME) is retried one metric at a
    time so one metric that is unavailable on this process/tier does not discard the others.
    """
    from urllib.error import HTTPError
    from agent.metrics_catalog import MAX_M_PER_REQUEST, plan_measurement_requests

    granularity = str(config.get("metrics_granularity") or "PT5M").upper()
    if granularity not in METRIC_GRANULARITIES:
        raise ValueError("metrics_granularity must be one of " + ", ".join(sorted(METRIC_GRANULARITIES)))
    requested_granularity, granularity_note = granularity, None
    now = now or datetime.now(timezone.utc)
    if granularity in {"PT1M", "PT5M"} and start < now - FINE_GRANULARITY_RETENTION:
        granularity = "PT1H"
        granularity_note = (f"{requested_granularity} data is not retained for a window starting "
                            f"{start.isoformat()}; used PT1H instead")
    window = [("start", _iso_z(start)), ("end", _iso_z(end)), ("granularity", granularity)]
    investigate = _investigation_enabled(config)
    extra = []
    if investigate:
        from agent.resource_investigation import INVESTIGATION_METRICS
        extra = INVESTIGATION_METRICS
    plan = plan_measurement_requests(config, extra=extra) if source == "atlas_api" else {
        "batches": [[]], "requested": [], "unsupported": [], "aliases": {}}
    pages, errors, truncated = [], [], False

    def fetch(names):
        url = base + "/measurements?" + urlencode(window + [("m", name) for name in names])
        return _api_pages(config, url, source)

    batches, asked, memo = plan["batches"], [], None
    if len(batches) > 1:
        try:
            got, truncated = fetch([])
        except (HTTPError, TimeoutError) as exc:
            if getattr(exc, "code", None) == 429:
                raise
        else:
            pages, found = _keep_measurements(got, plan["requested"])
            memo = (config.get("group_id"), config.get("cluster_name"), (process or {}).get("typeName"))
            asked = [n for n in plan["requested"] if n not in found and n not in _NOT_RETURNED.get(memo, ())]
            batches = [asked[i:i + MAX_M_PER_REQUEST] for i in range(0, len(asked), MAX_M_PER_REQUEST)]
    for batch in batches:
        try:
            got, cut = fetch(batch)
            pages.extend(got)
            truncated = truncated or cut
        except HTTPError as exc:
            if exc.code not in (400, 404) or len(batch) <= 1:
                errors.append({"metrics": batch, "status": exc.code, "error_type": type(exc).__name__})
                continue
            for name in batch:
                try:
                    got, cut = fetch([name])
                    pages.extend(got)
                    truncated = truncated or cut
                except HTTPError as single:
                    errors.append({"metrics": [name], "status": single.code, "error_type": type(single).__name__})
    if errors and not pages:
        raise RuntimeError("All measurement requests failed")
    if memo and found and asked and all(e["status"] in (400, 404) for e in errors):
        _NOT_RETURNED.setdefault(memo, set()).update(set(asked) - _keep_measurements(pages, asked)[1])
    window_meta = {"since": start.isoformat(), "until": end.isoformat(),
                   "hours": round((end - start).total_seconds() / 3600, 2),
                   "granularity": granularity, **(extra_window or {})}
    if granularity_note:
        window_meta["requested_granularity"] = requested_granularity
        window_meta["granularity_note"] = granularity_note
    disks, disk_errors, disk_names = [], [], []
    if source == "atlas_api":
        from agent.resource_investigation import DISK_METRICS
        disk_names = list(dict.fromkeys(plan.get("disk", []) + (DISK_METRICS if investigate else [])))
        if disk_names:
            disks, disk_errors = _collect_disk_measurements(config, base, window, source, disk_names)
    return _envelope(source + "_metrics", host, basis, pages, truncated=truncated,
                     window=window_meta, disk_measurements=disks, disk_errors=disk_errors,
                     # ``disk`` lets a rerun check the stored file covers the same disk measurements.
                     measurement_plan={**{k: plan[k] for k in ("requested", "unsupported", "aliases")},
                                       "disk": disk_names},
                     errors=errors,
                     limitations=["API support, permissions and retention depend on deployment version/tier; unsupported responses are reported, not replaced with fabricated data."])


def _investigation_enabled(config):
    value = config.get("resource_investigation_enabled", True)
    return value if isinstance(value, bool) else str(value).strip().lower() not in {"0", "false", "no", "off"}


def _collect_disk_measurements(config, base, window, source, names_wanted):
    """Per-partition disk measurements (avg + max DISK_QUEUE_DEPTH, IOPS, latency).

    ``GET .../processes/{processId}/disks`` lists the partitions, then
    ``GET .../disks/{partitionName}/measurements`` is called with the same window/granularity, without
    ``m`` (all measurements), and the wanted series are kept by name.  Documented names missing from that
    answer are then requested with ``m`` in batches of at most 10. ``MAX_DISK_QUEUE_DEPTH`` (Atlas UI
    "Max Disk Queue Depth") has no documented ``m`` value and Atlas answers 404 for it, so it is
    never sent as ``m``.  If Atlas does not return it, the error lists the names it returned.
    Failures are recorded, never raised: disk data is optional.
    """
    from agent.metrics_catalog import ATLAS_DISK_MEASUREMENTS, MAX_M_PER_REQUEST
    out, errors = [], []
    try:
        listing, _cut = _api_pages(config, base + "/disks", source)
    except Exception as exc:
        return out, [{"step": "list_disks", "error_type": type(exc).__name__,
                      "status": getattr(exc, "code", None)}]
    partitions = []
    for page in listing:
        for item in (page.get("results") or []) if isinstance(page, dict) else []:
            name = item.get("partitionName") if isinstance(item, dict) else None
            if isinstance(name, str) and name not in partitions:
                partitions.append(name)
    documented = [n for n in names_wanted if n in ATLAS_DISK_MEASUREMENTS]
    extra = [n for n in names_wanted if n not in ATLAS_DISK_MEASUREMENTS]

    def fetch(prefix, params):
        return _api_pages(config, prefix + urlencode(window + params), source)[0]

    for name in partitions[:4]:
        prefix = base + "/disks/" + quote(name, safe="") + "/measurements?"
        got, failed, missing = [], [], documented
        try:
            pages = fetch(prefix, [])  # no m -> every measurement of the partition
        except Exception as exc:
            if extra:
                failed.append({"step": "disk_measurements", "partitionName": name, "metrics": extra,
                               "error_type": type(exc).__name__, "status": getattr(exc, "code", None)})
        else:
            got, found = _keep_measurements(pages, names_wanted)
            missing = [n for n in documented if n not in found]
            returned = sorted({m.get("name") for pg in pages if isinstance(pg, dict)
                               for m in pg.get("measurements") or [] if isinstance(m, dict) and m.get("name")})
            failed.extend({"step": "disk_measurements", "partitionName": name, "metrics": [metric],
                           "error_type": "NotReturned", "status": None, "returned": returned}
                          for metric in extra if metric not in found)
        for batch in [missing[i:i + MAX_M_PER_REQUEST] for i in range(0, len(missing), MAX_M_PER_REQUEST)]:
            try:
                got.extend(fetch(prefix, [("m", m) for m in batch]))
            except Exception as exc:
                failed.append({"step": "disk_measurements", "partitionName": name, "metrics": batch,
                               "error_type": type(exc).__name__, "status": getattr(exc, "code", None)})
        if got:
            out.append({"partitionName": name, "data": got})
        errors.extend(failed)
    return out, errors


def collect(config, host, process_id, kind, source, log_date=None, now=None, process=None):
    """Dispatch one artifact kind. ``log_date`` aligns API windows to the log day.

    ``process`` (optional): Atlas process facts (typeName, hostname, userAlias, port) used to
    explain and retry empty Query Shape Insights results.
    """
    if source == "mongodb":
        return collect_mongodb(config, host, kind)
    return collect_api(config, host, process_id, kind, source, log_date=log_date, now=now, process=process)
