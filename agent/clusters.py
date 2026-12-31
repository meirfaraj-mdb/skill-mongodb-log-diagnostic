"""The clusters of a project: asked to Atlas once per collection, then read from the bucket.

``<prefix>/project-clusters.json`` is written each time Atlas answers. Only the stages that call Atlas anyway ask for a
new list; the extraction, the reports, the notifications and the listings of the samples script use the stored one, so
they also work when Atlas cannot be reached. Without a stored list Atlas is asked, and if it does not answer, the
clusters are the folders ``<prefix>/<cluster>/<day>/`` that already hold data."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from . import skills
from .common import logger

FILE = "project-clusters.json"
ATLAS_STAGES = frozenset({"all", "download", "observability"})
_CLUSTER_DAY = re.compile(r"([^/]+)/\d{4}-\d{2}-\d{2}/")


def _key(config: dict) -> str:
    return f"{config['prefix'].strip('/')}/{FILE}"


def _store(config: dict):
    from .providers import get_store
    return get_store(config)


def _save(config: dict, names: list[str], skipped: list[dict], source: str) -> None:
    try:
        _store(config).put_text(_key(config), json.dumps({
            "group_id": config.get("group_id"), "clusters": names, "skipped": skipped, "source": source,
            "listed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}, indent=2), "application/json")
    except Exception as exc:  # noqa: BLE001 - the next step then asks Atlas again
        logger.warning("Cluster list not stored error_type=%s", type(exc).__name__)


def _stored(config: dict) -> dict:
    try:
        store = _store(config)
        data = json.loads(store.get_text(_key(config))) if store.exists(_key(config)) else {}
        return data if isinstance(data, dict) else {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("Stored cluster list not readable error_type=%s", type(exc).__name__)
        return {}


def _folders(config: dict) -> list[str]:
    base = config["prefix"].strip("/") + "/"
    try:
        found = (_CLUSTER_DAY.match(key[len(base):]) for key in _store(config).list_keys(base))
        return sorted({match.group(1) for match in found if match})
    except Exception as exc:  # noqa: BLE001
        logger.warning("Stored clusters not listed error_type=%s", type(exc).__name__)
        return []


def names(config: dict, refresh: bool = False, skipped: list | None = None) -> list[str]:
    """Clusters to process; the paused and shared-tier ones are appended to ``skipped``. ``refresh`` asks Atlas."""
    skipped = [] if skipped is None else skipped
    stored = {} if refresh else _stored(config)
    if stored.get("clusters") and stored.get("group_id") == config.get("group_id"):
        skipped += stored.get("skipped") or []
        return list(stored["clusters"])
    atlas = skills.atlas_logs()
    left_out: list[dict] = []
    try:
        found = atlas.list_clusters(atlas.AtlasClient(config), config["group_id"], skipped=left_out,
                                    details=config.get("target_hosts_cache"))
    except Exception as error:
        # Folders do not say which project they belong to: not used when the stored list is of another one.
        folders = [] if refresh or stored.get("group_id") else _folders(config)
        if not folders:
            raise
        logger.warning("Atlas did not list the clusters (%s). Using the %d cluster(s) with stored data: %s",
                       error, len(folders), folders)
        _save(config, folders, [], "folders")
        return folders
    skipped += left_out
    if found:
        _save(config, found, left_out, "atlas")
    return found


def targets_or_exit(config: dict) -> list[tuple[str, dict]]:
    """``handler.cluster_targets`` for the small listings of the samples script: one line instead of a traceback."""
    from .handler import cluster_targets
    try:
        return cluster_targets(config)
    except Exception as error:  # noqa: BLE001
        raise SystemExit(f"Cluster list not available: {type(error).__name__}: {str(error)[:600]}") from None
