"""Resilient stage runner for the interactive sample scripts.

``python -m agent.resilient_run --stage <stage> --log-date <day> --issues <file>`` runs one stage
like ``python -m agent.handler`` but never aborts the caller:

* every attempt that raises (Atlas 429/5xx, network, LLM timeout, missing key in a result...) is
  retried ``MONGODB_LOG_DIAG_STEP_RETRIES`` times (default 2) with a growing delay
  (``MONGODB_LOG_DIAG_STEP_RETRY_DELAY_SECONDS``, default 5 s; the HTTP clients already wait and retry); later attempts reuse what earlier
  ones stored (downloads, extracts, metrics and reports are skipped when already present);
* in all-clusters mode a cluster that still fails is retried on its own, so one bad cluster
  never blocks the others;
* a report step that left partial node reports (fallback after a model error) or no cluster summary
  is re-run the same number of times; node reports are checked one by one, so only the partial or
  missing ones and then the summary are regenerated;
* partial results (failed hosts, extracts, node reports, observability errors, notifications)
  are recorded as issues, not raised;
* every issue is appended as one JSON line to ``--issues``; ``--summary`` prints them at the end.

The exit code is always 0 for ``--stage`` (issues are listed instead); ``--summary`` exits 0 as well.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from typing import Callable

from . import redaction, skills
from .common import logger

STAGE_KEYS = ("download", "extract", "observability", "report", "notify")
REPORT_STAGES = {"all": "report", "report": "report", "cluster-summary": "cluster-summary",
                 "cluster-summary-md": "cluster-summary-md"}


def _int_env(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def _error_text(error: BaseException) -> str:
    return f"{type(error).__name__}: {str(error)[:400]}"


def _stage_result(result: dict, stage: str) -> dict:
    """The stage result whether the run is single-cluster (out[stage]) or a cluster entry."""
    value = result.get(stage) if isinstance(result, dict) else None
    return value if isinstance(value, dict) else {}


def result_issues(result: dict, stage: str, cluster: str | None) -> list[dict]:
    """Partial failures inside a successful stage result (nothing raised, but something is missing)."""
    issues: list[dict] = []

    def add(detail: str, item: str | None = None):
        issues.append({"stage": stage, "cluster": cluster, "item": item, "issue": detail})

    keys = [stage] if stage != "all" else list(STAGE_KEYS)
    for key in keys:
        part = _stage_result(result, key)
        for item in part.get("failed") or []:
            if not isinstance(item, dict):
                add(str(item)[:400])
                continue
            where = "/".join(str(item[k]) for k in ("host", "node", "host_dir", "log_name") if item.get(k))
            add(str(item.get("error") or "failed")[:400], where or None)
        if key == "observability":
            for node in part.get("nodes") or []:
                for err in node.get("errors") or []:
                    add(f"observability {err.get('kind')} failed ({err.get('error_type')})", node.get("host"))
            if part.get("status") not in (None, "completed", "disabled", "reused_existing_bucket", "skipped_existing_bucket"):
                add(f"observability status {part.get('status')}")
        if key == "report":
            note = part.get("notifications")
            if isinstance(note, dict) and note.get("status") == "failed":
                add(f"notifications failed: {note.get('error')}")
            if stage in ("all", "report") and part and not (part.get("cluster_summary")
                                                            or part.get("cluster_summary_from_node_reports")):
                if len(part.get("reports") or []) > 1:
                    add("cluster summary not written")
        if key == "notify" and part.get("status") == "failed":
            add(f"notifications failed: {part.get('error')}")
    return issues


def with_retries(label: str, func: Callable[[], dict], retries: int, delay: float,
                 sleep: Callable[[float], None] = time.sleep) -> tuple[dict | None, list[str]]:
    """Run ``func`` up to ``retries + 1`` times; return (result or None, error texts of the attempts)."""
    errors: list[str] = []
    for attempt in range(1, retries + 2):
        try:
            return func(), errors
        except KeyboardInterrupt:
            raise
        except BaseException as error:  # SystemExit from a stage must not stop the sample run either
            errors.append(_error_text(error))
            logger.warning("%s failed attempt=%d/%d: %s", label, attempt, retries + 1, errors[-1])
            if skills.atlas_logs().is_refused(error):  # the same answer until the access is changed in Atlas
                break
            if attempt <= retries:
                sleep(delay * attempt)
    return None, errors


def _report_gaps(result: dict) -> list[str]:
    """Node reports still partial (fallback after a model error) and a cluster summary not written."""
    part = _stage_result(result, "report")
    gaps = [f"{f.get('node')}/{f.get('log_name')}" for f in part.get("failed") or [] if isinstance(f, dict)]
    if part and len(part.get("reports") or []) > 1 and not (part.get("cluster_summary")
                                                            or part.get("cluster_summary_from_node_reports")):
        gaps.append("cluster summary")
    return gaps


def retry_partial_reports(label: str, event: dict, config: dict, result: dict, retries: int, delay: float,
                          sleep: Callable[[float], None] = time.sleep) -> dict:
    """Re-run the report step while node reports are partial or the cluster summary is missing.

    Node reports are checked one by one, so a re-run regenerates only the partial/missing node
    reports and then the summary; complete reports are kept. Returns ``result`` with its latest report.
    """
    from . import handler
    stage = REPORT_STAGES.get(event.get("stage") or "all")
    if not stage or not isinstance(result, dict):
        return result
    for attempt in range(1, retries + 1):
        gaps = _report_gaps(result)
        if not gaps:
            break
        logger.warning("%s: incomplete report (%s), regenerating attempt=%d/%d", label, ", ".join(gaps),
                       attempt, retries)
        sleep(delay * attempt)
        try:
            again = handler.run_pipeline({**event, "stage": stage, "log_date": result.get("log_date")
                                          or event.get("log_date")}, config)
        except KeyboardInterrupt:
            raise
        except BaseException as error:
            logger.warning("%s: report retry failed: %s", label, _error_text(error))
            continue
        if isinstance(again.get("report"), dict):
            result = {**result, "report": again["report"]}
    return result


def run_stage(event: dict, config: dict | None = None, retries: int | None = None, delay: float | None = None,
              sleep: Callable[[float], None] = time.sleep) -> tuple[dict | None, list[dict]]:
    """Run one stage with retries; in all-clusters mode retry each failed cluster on its own."""
    from . import clusters, handler
    from .providers import load_config
    retries = _int_env("MONGODB_LOG_DIAG_STEP_RETRIES", 2) if retries is None else retries
    delay = float(_int_env("MONGODB_LOG_DIAG_STEP_RETRY_DELAY_SECONDS", 5)) if delay is None else delay
    stage = event.get("stage") or "all"
    config = config or load_config()
    issues: list[dict] = []
    all_clusters = handler._all_clusters_mode(config)
    if not all_clusters:
        result, errors = with_retries(f"stage {stage}", lambda: handler.run_pipeline(dict(event), config),
                                      retries, delay, sleep)
        if result is None:
            issues.append({"stage": stage, "cluster": config.get("cluster_name") or None, "item": None,
                           "issue": f"failed after {len(errors)} attempt(s): {errors[-1]}"})
            return None, issues
        result = retry_partial_reports(f"stage {stage}", event, config, result, retries, delay, sleep)
    else:
        # One pass over every cluster, then only the clusters that failed are retried (never the healthy ones).
        first, errors = with_retries(f"stage {stage}", lambda: handler.run_pipeline(dict(event), config), 0, 0, sleep)
        ran = first is not None or (errors and "All clusters failed" in errors[-1])
        if first is not None:
            result = first
        else:
            # Whole run raised: every cluster failed, or the cluster list itself failed (retried here).
            targets, list_errors = with_retries("list clusters", lambda: handler.cluster_targets(
                config, refresh=stage in clusters.ATLAS_STAGES), retries, delay, sleep)
            if targets is None:
                issues.append({"stage": stage, "cluster": None, "item": None,
                               "issue": f"cannot list clusters: {list_errors[-1]}; run error: {errors[-1]}"})
                return None, issues
            result = {"log_date": event.get("log_date"), "stage": stage, "clusters": {
                name: {"prefix": cfg["prefix"], "status": "failed", "error": errors[-1]} for name, cfg in targets}}
        failed_names = [n for n, c in result.get("clusters", {}).items() if c.get("status") == "failed"]
        targets = dict(handler.cluster_targets(config)) if failed_names else {}
        for name, entry in list(result.get("clusters", {}).items()):
            if entry.get("status") != "failed":
                if _report_gaps(entry):
                    cfg = targets.get(name) or handler.cluster_config(config, name)
                    entry = retry_partial_reports(f"stage {stage} cluster {name}", event, cfg, entry,
                                                  retries, delay, sleep)
                    result["clusters"][name] = entry
                issues.extend(result_issues(entry, stage, name))
                continue
            cfg = targets.get(name) or handler.cluster_config(config, name)
            cluster_event = {**event, "log_date": result.get("log_date") or event.get("log_date")}
            if event.get("logs"):
                cluster_event["logs"] = [e for e in event["logs"] if e.get("cluster") == name]
            # The first pass already counted as attempt 1 when the cluster actually ran.
            extra = retries if ran else retries + 1
            if ran and extra:
                sleep(delay)
            retried, cluster_errors = (with_retries(f"stage {stage} cluster {name}",
                                                    lambda: handler.run_pipeline(dict(cluster_event), cfg),
                                                    extra - 1, delay, sleep) if extra else (None, []))
            if retried is None:
                attempts = len(cluster_errors) + (1 if ran else 0)
                issues.append({"stage": stage, "cluster": name, "item": None,
                               "issue": f"failed after {attempts} attempt(s): "
                                        f"{(cluster_errors or [entry.get('error')])[-1]}"})
                continue
            retried = retry_partial_reports(f"stage {stage} cluster {name}", event, cfg, retried,
                                            retries, delay, sleep)
            result["clusters"][name] = {"prefix": cfg["prefix"], **retried}
            issues.extend(result_issues(retried, stage, name))
        result["failed_clusters"] = [n for n, c in result.get("clusters", {}).items() if c.get("status") == "failed"]
        if not result["failed_clusters"]:
            result.pop("failed_clusters")
        handler._by_stage(result, stage)
        if (failed_names or result.get("project_summary")) and not event.get("defer_cluster_summary"):
            # The retries above may have changed a cluster.
            from . import project_summary
            project_summary.add(config, result)
    if not all_clusters:
        issues.extend(result_issues(result, stage, config.get("cluster_name") or None))
    for name in (result.get("skipped_shared_clusters") or {}) if isinstance(result, dict) else ():
        logger.info("Cluster %s skipped: shared tier below M10", name)
    return result, issues


def append_issues(path: str | None, log_date: str | None, issues: list[dict]) -> None:
    if not path or not issues:
        return
    with open(path, "a", encoding="utf-8") as handle:
        for item in issues:
            handle.write(json.dumps({"log_date": log_date, **item}, default=str) + "\n")


def print_summary(path: str | None) -> int:
    rows = []
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            rows = [json.loads(line) for line in handle if line.strip()]
    if not rows:
        print("\n==> Run completed with no issue.")
        return 0
    print(f"\n==> Run completed with {len(rows)} issue(s):")
    for i, row in enumerate(rows, 1):
        where = " ".join(x for x in (row.get("log_date"), row.get("stage"),
                                     f"cluster={row['cluster']}" if row.get("cluster") else None,
                                     row.get("item")) if x)
        print(f"  {i}. [{where}] {row.get('issue')}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Run one pipeline stage with retries; never abort the caller")
    parser.add_argument("--stage")
    parser.add_argument("--log-date", default=None)
    parser.add_argument("--issues", default=os.environ.get("MONGODB_LOG_DIAG_ISSUES_FILE"))
    parser.add_argument("--summary", action="store_true", help="print the issues recorded in --issues")
    parser.add_argument("--force-report", action="store_true")
    parser.add_argument("--batch", dest="llm_batch", action="store_const", const=True, default=None)
    parser.add_argument("--print-result", action="store_true")
    args = parser.parse_args(argv)
    if args.summary:
        return print_summary(args.issues)
    if not args.stage:
        parser.error("--stage is required unless --summary is used")
    event = {"stage": args.stage, "log_date": args.log_date, "force_report": args.force_report,
             "llm_batch": args.llm_batch}
    try:
        result, issues = run_stage(event)
    except KeyboardInterrupt:
        raise
    except BaseException as error:  # configuration errors: still record and continue
        result, issues = None, [{"stage": args.stage, "cluster": None, "item": None, "issue": _error_text(error)}]
    append_issues(args.issues, args.log_date, issues)
    for item in issues:
        logger.warning("Issue stage=%s cluster=%s item=%s: %s", item["stage"], item.get("cluster"),
                       item.get("item"), item["issue"])
    if args.print_result and result is not None:
        print(redaction.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
