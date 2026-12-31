"""Entry points for the MongoDB log diagnostic pipeline."""
from __future__ import annotations

import argparse
import json
import os
from concurrent.futures import ThreadPoolExecutor

from . import (clusters as project_clusters, download_stage, extract_stage, observability_stage, project_summary, report_parallel, report_stage,
               skills)
from . import redaction
from .common import logger
from .llm import ModelConnectionLost
from .providers import load_config

_CONFIG = None


def _config() -> dict:
    global _CONFIG
    if _CONFIG is None:
        _CONFIG = load_config()
    return _CONFIG


def _all_clusters_mode(config: dict) -> bool:
    """Empty cluster_name in atlas_api mode = every cluster of the project, one folder each."""
    return config.get("input_mode", "atlas_api") == "atlas_api" and not str(config.get("cluster_name") or "").strip()


def cluster_config(config: dict, cluster_name: str) -> dict:
    """Config for one cluster of an all-clusters run: <prefix>/<cluster>/<day>/..."""
    folder = skills.atlas_logs().safe_filename(cluster_name)
    prefix = config["prefix"].strip("/")
    results_prefix = (config.get("results_prefix") or prefix).strip("/")
    return {**config, "cluster_name": cluster_name, "prefix": f"{prefix}/{folder}",
            "results_prefix": f"{results_prefix}/{folder}"}


STAGE_KEYS = ("extract", "observability", "report", "notify")


def cluster_targets(config: dict, refresh: bool = False) -> list[tuple[str, dict]]:
    """(cluster name, config) of every cluster the run covers: one entry when a cluster is selected,
    else one per dedicated (M10+) project cluster with its own ``<prefix>/<cluster>`` config.
    ``refresh`` asks Atlas instead of using the stored list (agent/clusters.py)."""
    if not _all_clusters_mode(config):
        return [(config.get("cluster_name") or "", config)]
    return [(name, cluster_config(config, name)) for name in project_clusters.names(config, refresh)]


def _by_stage(out: dict, stage: str) -> None:
    """Expose each stage result under its usual top-level key, keyed by cluster.

    A selected-cluster run returns ``out["report"]`` (the manifest), ``out["observability"]``...;
    in all-clusters mode callers (Step Functions ResultSelector, sample runners) read the same key and
    get ``{"status", "clusters": {<cluster>: <that cluster's stage result>}}``.
    """
    for key in STAGE_KEYS:
        if stage not in ("all", key) and not (key == "report" and stage in ("cluster-summary", "cluster-summary-md")):
            continue
        per = {name: c[key] for name, c in out["clusters"].items() if isinstance(c, dict) and key in c}
        failed = [name for name, c in out["clusters"].items() if c.get("status") == "failed"]
        if per or failed:
            out[key] = {"status": "partial" if failed else "completed", "clusters": per,
                        **({"failed_clusters": failed} if failed else {})}


def run_all_clusters(event: dict, config: dict) -> dict:
    """No cluster selected: list the project clusters and run the stages once per cluster.

    Shared tiers below M10 (M0/M2/M5, Flex) and paused clusters are not processed: Atlas exposes
    no logs or observability for them. Shared ones are listed in ``skipped_shared_clusters`` (name -> tier).

    Each cluster is isolated under ``<prefix>/<cluster>/...`` (only its own nodes), so
    extraction, observability, reports and notifications never mix clusters. A failing or
    empty cluster does not stop the others; the run fails only when every cluster failed.
    """
    atlas = skills.atlas_logs()
    # Paused clusters and shared tiers below M10 (M0/M2/M5, Flex) are skipped by list_clusters:
    # Atlas provides no log download or observability (metrics, Performance Advisor) for them.
    skipped: list[dict] = []
    clusters = event.get("clusters") or project_clusters.names(
        config, refresh=(event.get("stage") or "all") in project_clusters.ATLAS_STAGES, skipped=skipped)
    log_date = event.get("log_date") or os.environ.get("LOG_DATE")
    if not log_date or log_date == "auto":
        log_date = atlas.previous_day(config["timezone"])
    shared = [s["name"] for s in skipped if s.get("status") == "skipped_shared_tier"]
    if shared:
        logger.info("Shared-tier cluster(s) below M10 skipped (no Atlas logs/observability): %s", shared)
    if not clusters:
        detail = f"; shared-tier clusters below M10 skipped: {shared}" if shared else ""
        raise RuntimeError(f"No dedicated (M10+) cluster found in project {config.get('group_id')}{detail}")
    stage = event.get("stage") or "all"
    # Explicit log selections (AWS Step Functions extract map) carry their cluster.
    by_cluster: dict | None = None
    if event.get("logs"):
        by_cluster = {}
        for entry in event["logs"]:
            by_cluster.setdefault(entry.get("cluster"), []).append(entry)
        clusters = [c for c in clusters if c in by_cluster] or [c for c in by_cluster if c]
    logger.info("No cluster selected: %d cluster(s) in project: %s", len(clusters), clusters)
    out: dict = {"log_date": log_date, "stage": stage, "cloud": config.get("cloud"), "clusters": {}}
    if shared:
        # Not in out["clusters"]: those are the processed clusters, each with its own prefix.
        out["skipped_shared_clusters"] = {s["name"]: s.get("tier") for s in skipped
                                          if s.get("status") == "skipped_shared_tier"}
    all_logs, failures = [], []
    offsets = _shard_offsets(config, clusters, log_date, by_cluster) if stage == "extract" else {}

    def one(name) -> tuple[dict, bool, list]:
        """(entry of out["clusters"], failed, downloaded logs) of one cluster."""
        cfg = cluster_config(config, name)
        cluster_event = {**event, "log_date": log_date}
        if offsets.get(name):
            cluster_event["extract_shard_offset"] = offsets[name]
        if by_cluster is not None:
            cluster_event["logs"] = by_cluster.get(name, [])
        if stage not in ("all", "download", "observability") and not _has_day_data(cfg, log_date):
            logger.info("Cluster %s has no stored data for %s: skipped", name, log_date)
            return {"prefix": cfg["prefix"], "status": "skipped_no_data"}, False, []
        try:
            result = run_pipeline(cluster_event, cfg)
            return {"prefix": cfg["prefix"], **result}, False, [
                {**entry, "cluster": name} for entry in (result.get("download") or {}).get("logs") or []]
        except Exception as error:
            if isinstance(error, atlas.NoMatchingHosts):
                logger.warning("Cluster %s has no data-bearing process: skipped", name)
                return {"prefix": cfg["prefix"], "status": "skipped_no_hosts"}, False, []
            if isinstance(error, ModelConnectionLost):
                logger.warning("Cluster %s not finished: %s", name, error)
            else:
                logger.exception("Cluster %s failed", name)
            return {"prefix": cfg["prefix"], "status": "failed",
                    "error": f"{type(error).__name__}: {str(error)[:500]}"}, True, []

    for name, (entry, failed, logs) in zip(clusters, _each_cluster(one, clusters, config, stage)):
        out["clusters"][name] = entry
        all_logs += logs
        if failed:
            failures.append(name)
    if failures and len(failures) == len(clusters):
        raise RuntimeError(f"All clusters failed: {failures}")
    if failures:
        out["failed_clusters"] = failures
    _by_stage(out, stage)
    if not (stage == "report" and event.get("defer_cluster_summary")):  # else written by stage cluster-summary
        project_summary.add(config, out)
    if stage in ("all", "download"):
        # Flat list (each entry tagged with its cluster) for the per-log extract fan-out.
        out["download"] = {"log_date": log_date, "logs": all_logs}
    return out


def _each_cluster(one, clusters: list, config: dict, stage: str):
    """``one(name)`` of every cluster, in order. The report stages mostly wait for the model: their clusters
    overlap during those waits only (agent/report_parallel.py). Other stages run one cluster after the other."""
    parallel = min(report_parallel.calls(config), len(clusters))
    if parallel < 2 or stage not in ("report", "cluster-summary", "cluster-summary-md"):
        return map(one, clusters)

    def in_turn(name):
        with report_parallel.turn.hold():
            return one(name)
    with ThreadPoolExecutor(parallel, thread_name_prefix="report-cluster") as pool:
        return list(pool.map(in_turn, clusters))


def _shard_offsets(config: dict, clusters: list, log_date: str, by_cluster: dict | None) -> dict:
    """Nodes of all previous clusters, per cluster: spreads the nodes of the whole project over the Cloud Run
    tasks. Every task computes the same numbers from the same stored logs. A listing error fails the task
    (and is retried) because a wrong offset would leave nodes to no task."""
    if int(os.environ.get("CLOUD_RUN_TASK_COUNT", 1)) < 2:
        return {}
    offsets, total = {}, 0
    for name in sorted(clusters):  # whatever order Atlas lists them in
        offsets[name] = total
        total += extract_stage.node_count(cluster_config(config, name), log_date,
                                          None if by_cluster is None else by_cluster.get(name, []))
    logger.info("Extract sharding: %d node(s) of %d cluster(s) over %s tasks", total, len(clusters),
                os.environ["CLOUD_RUN_TASK_COUNT"])
    return offsets


def _has_day_data(config: dict, log_date: str) -> bool:
    from .common import Layout
    from .providers import get_store
    try:
        day = Layout.from_config(config).day(log_date) + "/"
        return any(True for _ in get_store(config).list_keys(day))
    except Exception:  # unknown: let the stage itself decide
        return True


def run_pipeline(event: dict, config: dict | None = None) -> dict:
    skills.log_inventory()  # once per process (CLI, workflow, Lambda); ADK logs it at worker start
    config = config or _config()
    if _all_clusters_mode(config):
        # Each cluster then re-enters here with its own non-empty cluster_name and prefix.
        return run_all_clusters(event, config)
    stage = event.get("stage") or "all"
    log_date = event.get("log_date") or os.environ.get("LOG_DATE")
    if not log_date or log_date == "auto":
        log_date = skills.atlas_logs().previous_day(config["timezone"])
    out: dict = {"log_date": log_date, "stage": stage, "cloud": config.get("cloud")}
    logs = event.get("logs")
    if stage in ("all", "download"):
        if config.get("input_mode") == "existing_bucket":
            out["download"] = {"status": "skipped_existing_bucket", "log_date": log_date,
                               "logs": logs or []}
        else:
            out["download"] = download_stage.run(
                config, log_date, skip_existing=event.get("skip_existing", True))
            logs = out["download"]["logs"]
    if stage in ("all", "extract"):
        out["extract"] = extract_stage.run(
            config, log_date, logs=logs,
            skip_existing=not event.get("force_reextract", False),
            **({"shard_offset": event["extract_shard_offset"]} if event.get("extract_shard_offset") else {}))
    if stage in ("all", "observability"):
        if config.get("input_mode") == "existing_bucket":
            out["observability"] = {"status": "skipped_existing_bucket", "log_date": log_date}
        else:
            # --refresh-observability ignores stored metrics/query-stats files and calls the APIs again.
            refresh = {"metrics_skip_existing": False, "query_stats_skip_existing": False}
            out["observability"] = observability_stage.run(
                {**config, **refresh} if event.get("refresh_observability") else config, log_date)
    if stage in ("all", "report", "cluster-summary", "cluster-summary-md"):
        if event.get("force_report"):
            # --force-report regenerates node reports and cluster summaries already stored.
            config = {**config, "report_skip_existing": False}
        if event.get("llm_batch") is not None:
            # --batch / --no-batch override MONGODB_LOG_DIAG_LLM_BATCH for this run.
            config = {**config, "llm_batch": bool(event["llm_batch"])}
        if stage == "report" and event.get("defer_cluster_summary"):
            # ADK stagewise: the cluster summary and the notifications run in the next request
            # (stage cluster-summary), so this request covers only the node reports.
            logger.info("Report stage: node reports only; cluster summary and notifications deferred to "
                        "stage cluster-summary (MONGODB_LOG_DIAG_ADK_SPLIT_CLUSTER_SUMMARY)")
            config = {**config, "cluster_summary": False, "notify_after_report": False,
                      "cluster_summary_deferred": True}
        if stage == "cluster-summary-md":
            # Only the alternative summary built from the stored node report.md files.
            config = {**config, "cluster_summary_source": "node_reports"}
        out["report"] = report_stage.run(
            config, log_date, summary_only=stage in ("cluster-summary", "cluster-summary-md"))
    if stage == "notify":
        # Re-run only the P0 Jira / P1 Slack step from the stored cluster reports (idempotent: ledger + JQL).
        from . import notifications
        out["notify"] = notifications.run(config, log_date)
    return out


def lambda_handler(event, context):
    event = event if isinstance(event, dict) else {}
    logger.info("Lambda invocation stage=%s log_date=%s", event.get("stage", "all"),
                event.get("log_date"))
    return run_pipeline(event)


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="MongoDB log diagnostic agent")
    parser.add_argument("--stage", default=os.environ.get("STAGE", "all"),
                        choices=["all", "download", "extract", "observability", "report", "cluster-summary",
                                 "cluster-summary-md", "notify"])
    parser.add_argument("--log-date", default=None)
    parser.add_argument("--no-skip-existing", action="store_true",
                        help="re-download logs even if already stored")
    parser.add_argument("--force-reextract", action="store_true",
                        help="re-run a node extraction even when it already exists in storage")
    parser.add_argument("--refresh-observability", action="store_true",
                        help="call the Atlas/Ops Manager APIs again even when metrics or query stats are stored")
    parser.add_argument("--force-report", action="store_true",
                        help="regenerate node reports and cluster summaries even when they are already stored")
    batch = parser.add_mutually_exclusive_group()
    batch.add_argument("--batch", dest="llm_batch", action="store_const", const=True, default=None,
                       help="generate reports with the provider Batch API (about 50%% cheaper, results "
                            "can take up to hours; Anthropic and Vertex only)")
    batch.add_argument("--no-batch", dest="llm_batch", action="store_const", const=False,
                       help="use on-demand model calls even when MONGODB_LOG_DIAG_LLM_BATCH=true")
    args = parser.parse_args(argv)
    result = run_pipeline({"stage": args.stage, "log_date": args.log_date,
                           "skip_existing": not args.no_skip_existing,
                           "force_reextract": args.force_reextract,
                           "refresh_observability": args.refresh_observability,
                           "force_report": args.force_report, "llm_batch": args.llm_batch})
    print(redaction.dumps(result, indent=2, default=str))


if __name__ == "__main__":
    main()
