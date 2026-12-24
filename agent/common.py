"""Shared configuration, S3/GCS layout and date helpers (cloud-neutral)."""
from __future__ import annotations

import logging
import os
import re
import urllib.parse
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

logger = logging.getLogger("mongodb_log_agent")
if not logging.getLogger().handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger.setLevel(logging.INFO)

WORK_DIR = Path(os.environ.get("WORK_DIR", "/tmp"))
EXTRACT_FILES = ("extractionOccurence.json", "extractionshort.json", "handoff.md")

# A gs:// URI does not open from a markdown viewer, Slack or Jira: links written to the reports and the
# notifications use the Cloud Storage browser URL of the same object (bucket/object path unchanged).
GCS_BROWSER_URL = "https://storage.cloud.google.com/"
_GS_URI = re.compile(r"(?<![\w.+-])gs:/{1,2}(?=[^\s/])")


def browser_url(uri):
    """``gs://bucket/key`` (or ``gs:/bucket/key``) -> ``https://storage.cloud.google.com/bucket/key``.

    Any other value (``s3://``, ``file://``, ``https://``, ``None``...) is returned unchanged."""
    if not isinstance(uri, str) or not uri.startswith("gs:/"):
        return uri
    path = uri[len("gs:/"):].lstrip("/")
    return GCS_BROWSER_URL + urllib.parse.quote(path, safe="/:@!$&'()*+,;=-._~%")


def browser_links(text):
    """Rewrite every ``gs://`` (or ``gs:/``) URI of a markdown, Slack or Jira text as a
    ``https://storage.cloud.google.com/`` URL; text without such a URI is returned unchanged."""
    if not isinstance(text, str) or "gs:/" not in text:
        return text
    return _GS_URI.sub(GCS_BROWSER_URL, text)


@dataclass(frozen=True)
class Layout:
    """Object key layout, identical on S3/GCS.

    Every node owns its raw logs, extracts and per-log reports:
    <prefix>/<day>/<node>/mongodb/<log>.gz
    <prefix>/<day>/<node>/extracts/<log>/...
    <prefix>/<day>/<node>/reports/<log>/...
    Cluster-level artifacts are separate under <prefix>/<day>/cluster/reports/.
    When no cluster is selected, the handler runs each project cluster with
    prefix = <prefix>/<cluster>, so the same layout applies per cluster.
    """
    prefix: str

    @classmethod
    def from_config(cls, config: dict) -> "Layout":
        return cls(config["prefix"].strip("/"))

    def day(self, log_date: str) -> str:
        return f"{self.prefix}/{log_date}"

    def raw_log(self, log_date: str, host_dir: str, log_name: str) -> str:          # stage 1
        return f"{self.day(log_date)}/{host_dir}/mongodb/{log_name}.gz"

    def extract(self, log_date: str, host_dir: str, log_name: str, filename: str) -> str:  # stage 2
        return f"{self.day(log_date)}/{host_dir}/extracts/{log_name}/{filename}"

    def report(self, log_date: str, host_dir: str, log_name: str, filename: str) -> str:  # stage 3 per node/log
        return f"{self.day(log_date)}/{host_dir}/reports/{log_name}/{filename}"

    def cluster_report(self, log_date: str, filename: str) -> str:
        return f"{self.day(log_date)}/cluster/reports/{filename}"

    def observability(self, log_date: str, host_dir: str, kind: str) -> str:
        from .observability_contract import artifact_key
        return artifact_key(self, log_date, host_dir, kind)

    def index_stats(self, log_date: str, host_dir: str) -> str:
        return f"{self.day(log_date)}/{host_dir}/indexStats/index-stats.json"

    def query_stats(self, log_date: str, host_dir: str) -> str:
        return f"{self.day(log_date)}/{host_dir}/queryStats/query-stats.json"

    def cluster_query_stats(self, log_date: str) -> str:
        """Cluster-wide Query Shape Insights (e.g. mongos-collected shapes of a sharded cluster)."""
        return f"{self.day(log_date)}/cluster/queryStats/query-stats.json"


def shift(log_date: str, days: int) -> str:
    return (date.fromisoformat(log_date) + timedelta(days=days)).isoformat()


# 1.13: extracts are stored gzip-compressed by default (<name>.gz); plain extracts are still read.
_EXTRACT_COMPRESS_OFF = {"0", "false", "no", "off"}


def extract_compression_enabled() -> bool:
    """MONGODB_LOG_DIAG_EXTRACT_COMPRESS (default true): store extractionOccurence/short as ``.json.gz``."""
    return os.environ.get("MONGODB_LOG_DIAG_EXTRACT_COMPRESS", "1").strip().lower() not in _EXTRACT_COMPRESS_OFF


def extract_key(store, key: str) -> str:
    """Stored key of an extract file: its gzip copy (``<key>.gz``) when present, else ``key`` itself."""
    if key.endswith(".gz"):
        return key
    try:
        if store.exists(key + ".gz"):
            return key + ".gz"
    except Exception:  # noqa: BLE001 - fall back to the plain key
        pass
    return key


def _read_bytes(store, key: str) -> bytes:
    opener = getattr(store, "open_read", None)
    if callable(opener):
        try:
            handle = opener(key)
        except (AttributeError, NotImplementedError):
            handle = None
        if handle is not None:
            try:
                return handle.read()
            finally:
                handle.close()
    import tempfile
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="extract-read-", dir=WORK_DIR) as tmp:
        local = Path(tmp) / "extract"
        store.download(key, local)
        return local.read_bytes()


def read_extract_text(store, key: str) -> str:
    """Text of a stored extract, compressed (``.gz``, decompressed by content) or plain."""
    if not key.endswith(".gz"):
        return store.get_text(key)
    import gzip
    data = _read_bytes(store, key)
    return (gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data).decode("utf-8")
