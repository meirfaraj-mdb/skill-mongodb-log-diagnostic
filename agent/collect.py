"""Collect several days before one report: download, extraction and observability overlap.

``python -m agent.collect --days 2026-12-22 ... 2026-12-29 --report-day 2026-12-29 --issues <file>``

Only what the report of ``--report-day`` reads is collected (see :func:`plan`); ``--collect-all`` (or
MONGODB_LOG_DIAG_COLLECT_ALL=true) collects every kind of data for every day. In both cases what is already stored is kept.

One unit is one cluster of one day. Each unit goes through :func:`resilient_run.run_stage`, so retries, reuse of
stored files and the issue list are the same as when the stages run one after the other. The process-wide limits
stay in the stages: logs downloaded at once, nodes calling the metrics APIs at once, extractor processes.
"""
from __future__ import annotations

import argparse
import os
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait

from . import resilient_run, skills
from .common import logger, shift

CLUSTERS = {"download": 8, "extract": 8, "observability": 4}  # units of each stage at once; the stages limit the rest
ALL = "all"


def plan(days: list[str], report_day: str, config: dict, everything: bool = False) -> list[dict]:
    """``{"day", "logs": bool, "observability": None | "all" | [kinds]}`` of the days to collect, report day first.

    The report compares the logs with the day before and the same day one week earlier, and the query statistics
    with the ``observability_history_days`` previous days. Metrics and index advice are read for its own day only, but
    the project status page (no cluster selected) shows the resources of the week before: metrics of these days too."""
    from .project_summary import HISTORY_DAYS
    from .report_stage import BASELINES
    days = sorted(set(days), reverse=True)
    if everything:
        return [{"day": d, "logs": True, "observability": ALL} for d in days]
    logs = {report_day, *(shift(report_day, offset) for _, offset, _ in BASELINES)}
    history = config.get("observability_history_days")
    history = 2 if history is None else int(history)
    stats = {shift(report_day, -n) for n in range(1, history + 1)}
    usage = set() if config.get("cluster_name") else {shift(report_day, -n) for n in range(1, HISTORY_DAYS)}
    kinds = lambda d: [k for k, wanted in (("metrics", usage), ("query_stats", stats)) if d in wanted] or None  # noqa: E731
    out = [{"day": d, "logs": d in logs, "observability": ALL if d == report_day else kinds(d)} for d in days]
    return [p for p in out if p["logs"] or p["observability"]]


def _targets(config: dict, retries: int, delay: float) -> tuple[list, list]:
    """([(cluster, config)] with at least one node, issues). Clusters and nodes of the project are read once."""
    from . import handler
    config = {**config, "target_hosts_cache": {}}
    found, errors = resilient_run.with_retries("list clusters", lambda: handler.cluster_targets(config, refresh=True),
                                                 retries, delay)
    if found is None:
        print(f"==> Nothing collected, Atlas did not list the clusters: {errors[-1]}\n"
              "    The reports use what is already stored.", flush=True)
        return [], [{"stage": "collect", "cluster": None, "item": None, "issue": f"cannot list clusters: {errors[-1]}"}]
    atlas = skills.atlas_logs()
    try:
        config["target_hosts_cache"][atlas.PROCESSES] = atlas.list_processes(atlas.AtlasClient(config), config["group_id"])
    except Exception as error:  # noqa: BLE001 - read again for each cluster
        logger.warning("Node list of the project not available yet (%s)", type(error).__name__)

    def has_nodes(target):
        try:
            atlas.target_hosts(target[1])
        except atlas.NoMatchingHosts:
            logger.warning("Cluster %s has no data-bearing process: skipped", target[0])
            return False
        except Exception as error:  # noqa: BLE001 - each stage tries again and records its own issue
            logger.warning("Cluster %s: node list not available yet (%s)", target[0], type(error).__name__)
        return True
    with ThreadPoolExecutor(4) as pool:
        return [t for t, keep in zip(found, pool.map(has_nodes, found)) if keep], []


class Run:
    def __init__(self, config: dict, issues_file: str | None = None, observability: bool = True):
        self.config, self.issues_file, self.observability = config, issues_file, observability
        self._lock, self._done, self._total = threading.Lock(), 0, 0
        self.seconds = dict.fromkeys(CLUSTERS, 0.0)
        self.issues: list[dict] = []
        self._units: dict[tuple, tuple] = {}  # (day, cluster, stage) -> (config, issues of its last run)

    def _unit(self, stage: str, day: str, cluster: str, config: dict):
        started = time.monotonic()
        _, issues = resilient_run.run_stage({"stage": stage, "log_date": day}, config=config)
        with self._lock:
            took = time.monotonic() - started
            self._done += 1
            self.seconds[stage] += took
            self._units[day, cluster, stage] = (config, issues)
            print(f"  [{self._done}/{self._total}] {day} {stage:<13} {cluster or 'cluster'}: "
                  f"{'done' if not issues else f'{len(issues)} issue(s)'} in {took:.0f} s", flush=True)

    def _second_pass(self) -> None:
        """What still fails once everything else is done is tried again: a network cut often lasts longer than the
        retries of one step. The download runs again before an extraction, to replace a damaged log."""
        failed = {(day, cluster, "observability" if stage == "observability" else "logs")
                  for (day, cluster, stage), (_, issues) in self._units.items() if issues}
        if not failed:
            return
        print(f"==> Second attempt for {len(failed)} unfinished item(s); what is already stored is kept", flush=True)
        self._done, self._total = 0, sum(1 if kind == "observability" else 2 for *_, kind in failed)

        def again(item):
            day, cluster, kind = item
            for stage in (("observability",) if kind == "observability" else ("download", "extract")):
                self._unit(stage, day, cluster, self._units[day, cluster, stage][0])
        with ThreadPoolExecutor(4, thread_name_prefix="second-pass") as pool:
            list(pool.map(again, sorted(failed)))

    def _record_issues(self) -> None:
        for (day, _, _), (_, issues) in sorted(self._units.items(), key=lambda u: tuple(map(str, u[0]))):
            self.issues += issues
            resilient_run.append_issues(self.issues_file, day, issues)

    def __call__(self, steps: list[dict]) -> list[dict]:
        delay = float(resilient_run._int_env("MONGODB_LOG_DIAG_STEP_RETRY_DELAY_SECONDS", 5))
        targets, issues = _targets(self.config, resilient_run._int_env("MONGODB_LOG_DIAG_STEP_RETRIES", 2), delay)
        self.issues += issues
        resilient_run.append_issues(self.issues_file, steps[0]["day"] if steps else None, issues)
        kinds = {s["day"]: s["observability"] for s in steps if s["observability"] and self.observability}
        self._total = len(targets) * (2 * sum(s["logs"] for s in steps) + len(kinds))
        started = time.monotonic()
        pools = {stage: ThreadPoolExecutor(size, thread_name_prefix=stage) for stage, size in CLUSTERS.items()}
        futures = []

        def logs(day, cluster, config):
            self._unit("download", day, cluster, config)
            # Also after a failed download: the nodes already stored can be extracted.
            return pools["extract"].submit(self._unit, "extract", day, cluster, config)

        try:
            for step in steps:
                day = step["day"]
                for cluster, config in targets:
                    if step["logs"]:
                        futures.append(pools["download"].submit(logs, day, cluster, config))
                    if day in kinds:
                        only = {} if kinds[day] == ALL else {"observability_kinds": kinds[day]}
                        futures.append(pools["observability"].submit(self._unit, "observability", day, cluster,
                                                                     {**config, **only}))
            wait(futures)
            second = [f.result() for f in futures]
            wait([f for f in second if f is not None])
            for future in second:
                if future is not None:
                    future.result()
            self._second_pass()
        except KeyboardInterrupt:
            self._record_issues()
            # Stop now, without waiting for the downloads in progress (they restart on the next run), and die from
            # the signal: a shell script then stops too instead of going on with the report.
            signal.signal(signal.SIGINT, signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGINT)
        for pool in pools.values():
            pool.shutdown()
        self._record_issues()
        print(f"==> Collection finished in {(time.monotonic() - started) / 60:.1f} min "
              f"({', '.join(f'{k} {v / 60:.1f}' for k, v in self.seconds.items())} min of work, overlapped)", flush=True)
        return self.issues


def _live_config(config: dict) -> dict:
    """Settings of the observability stage, checked before anything is downloaded."""
    source = config.get("query_shape_source") or "auto"
    if config.get("input_mode") != "atlas_api":
        raise ValueError("Live observability requires atlas_api mode")
    if (config.get("index_stats_enabled") or source == "mongodb") and not config.get("mongodb_uri_template"):
        raise ValueError("Direct MongoDB collection requires a URI template")
    return {**config, "observability_enabled": True, "deployment_type": "atlas"}


def main(argv=None) -> int:
    from .providers import load_config
    parser = argparse.ArgumentParser(description="Download, extract and observe several days, overlapped")
    parser.add_argument("--days", nargs="+", required=True)
    parser.add_argument("--report-day", help="default: the last day")
    parser.add_argument("--collect-all", action="store_true",
                        default=os.environ.get("MONGODB_LOG_DIAG_COLLECT_ALL", "").strip().lower() in {"1", "true", "yes", "on"},
                        help="every day with its logs and all observability data, not only what the report reads")
    parser.add_argument("--observability", action="store_true", help="also collect metrics, query shapes, advice")
    parser.add_argument("--issues", default=os.environ.get("MONGODB_LOG_DIAG_ISSUES_FILE"))
    parser.add_argument("--dry-run", action="store_true", help="print the plan and stop")
    args = parser.parse_args(argv)
    try:
        config = load_config()
    except Exception as error:  # noqa: BLE001 - listed with the other issues at the end of the run
        issue = resilient_run._error_text(error)
        print(f"Nothing collected: {issue}")
        resilient_run.append_issues(args.issues, args.report_day or max(args.days),
                                    [{"stage": "collect", "cluster": None, "item": None, "issue": issue}])
        return 0
    report_day = args.report_day or max(args.days)
    if args.observability:
        try:
            config = _live_config(config)
        except ValueError as error:  # the logs are still collected
            args.observability = False
            print(f"Observability skipped: {error}")
            resilient_run.append_issues(args.issues, report_day, [
                {"stage": "observability", "cluster": None, "item": None, "issue": str(error)}])
    steps = plan(args.days, report_day, config, args.collect_all)
    if not args.observability:
        steps = [s for s in steps if s["logs"]]
    print(f"==> {len(steps)} of {len(set(args.days))} day(s) to collect"
          + (" (everything)" if args.collect_all else f" for the report of {report_day} (--collect-all: every day)"))
    for step in steps:
        what = ["logs"] if step["logs"] else []
        if args.observability and step["observability"]:
            what += ["all observability data"] if step["observability"] == ALL else \
                [{"query_stats": "query statistics"}.get(k, k) for k in step["observability"]]
        print(f"  {step['day']}: {', '.join(what)}")
    if not args.dry_run:
        Run(config, args.issues, args.observability)(steps)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
