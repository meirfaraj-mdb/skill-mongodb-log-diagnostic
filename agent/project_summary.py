"""One-page status of a project scan with more than one cluster (Markdown and PDF).

Output, next to the cluster folders:

* ``<prefix>/<day>/project/reports/project-summary.md``
* ``<prefix>/<day>/project/reports/project-summary.pdf`` (needs reportlab; ``MONGODB_LOG_DIAG_PDF_EXPORT=false`` skips it)

Written after the clusters of an all-clusters run, from the files each cluster already stored: no model call and
no Atlas call. Three statuses: **hardware** (CPU, memory, cache, disk against their limits), **workload** (P0 critical,
P1 warning) and **global** (hardware and P0 only: a P1 never changes it). The evolutions read the stored reports and
metrics of the last 8 days; a day without data is shown as missing, never as 0 or OK. CPU, memory, cache and disk come from ``resource-investigation.json`` of each node (or from its
``metrics.json`` when that file is missing or older than the cache check), P0 findings from the cluster summary.
A value that was not measured is shown as ``not measured``, never as OK. Never fails the run.
"""
from __future__ import annotations

import json
import posixpath
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .common import Layout, logger, shift

FOLDER, NAME = "project/reports", "project-summary"  # ".../reports/" is stored in the results bucket
STAGES = ("all", "report", "cluster-summary", "cluster-summary-md")
CRITICAL, WARNING, UNKNOWN, OK = "Critical", "Warning", "Unknown", "OK"
RESOURCES = ("cpu", "memory", "cache", "disk")
TITLES = {"cpu": "CPU", "memory": "Memory", "cache": "Cache", "disk": "Disk"}
LEVELS = {0: OK, 1: WARNING, 2: CRITICAL, None: UNKNOWN}
MAX_P0 = 3  # P0 titles shown per cluster
HISTORY_DAYS = 8  # of the evolution: the report day and the week before it
# Markdown signs (the PDF draws its own). The usual warning sign is yellow: the red triangle stands for Critical.
SIGNS = {CRITICAL: "\U0001F53A", WARNING: "\U0001F7E0", UNKNOWN: "\u26AA", OK: "\U0001F7E2"}
_RUN_STATUS = {"skipped_no_data": "no stored data for this day", "skipped_no_hosts": "no data-bearing node",
               "failed": "the run failed"}


# ----------------------------------------------------------------------------- evidence of one cluster
def _json(store, key):
    try:
        return json.loads(store.get_text(key)) if store.exists(key) else None
    except (TypeError, ValueError):
        return None


def _analyses(config, store, layout, day) -> dict:
    """``{node: resource analysis or None}`` of every node folder of the day."""
    from . import report_stage, resource_investigation as ri
    pairs = report_stage.discover_nodes(store, layout, day)
    out = {host: None for host in report_stage.hosts_without_extract(store, layout, day, pairs)}
    for host, log in pairs:
        found = _json(store, layout.report(day, host, log, "resource-investigation.json"))
        if isinstance(found, dict) and (out.get(host) is None or "cache" in found):
            out[host] = found
        out.setdefault(host, None)
    for host, found in out.items():
        if found is None or "cache" not in found:
            metrics = report_stage._load_metrics(store, layout, day, host)
            if metrics is not None:
                out[host] = ri.analyze(metrics, {}, config)
    return out


def _reading(resource: str, analysis: dict | None) -> dict | None:
    """``{"level": 0 ok | 1 near | 2 over, "rank", "text"}`` of one node; None when not measured."""
    sec = (analysis or {}).get(resource) or {}
    if sec.get("status", "no_data") == "no_data":
        return None
    if resource == "cache":
        limits = [e for e in sec["limits"].values() if e["status"] != "no_data"]
        top = max(limits, key=lambda e: ({"ok": 0, "near_limit": 1, "limit_reached": 2}[e["status"]],
                                         e.get("share_of_limit_percent") or 0))
        return {"level": {"ok": 0, "near_limit": 1, "limit_reached": 2}[top["status"]],
                "rank": top.get("share_of_limit_percent") or 0,
                "text": f"{top['label'].lower()} {top['max_percent']:.1f}% (limit {top['limit_percent']:g}%)",
                "missing": [sec["limits"][k]["label"].lower() for k in sec.get("limits_not_evaluated") or []]}
    if resource == "disk":
        part = max(sec["partitions"], key=lambda p: (bool(p["pressure"]), p["max_queue_depth"]))
        value, text = part["max_queue_depth"], f"queue {part['max_queue_depth']:.1f}"
    else:
        value, text = sec["max_percent"], f"{sec['max_percent']:.0f}%"
    return {"level": 2 if sec["status"] == "triggered" else 0, "rank": value, "text": text}


def _resource(resource: str, analyses: dict) -> dict:
    """Worst node of the cluster for one resource, with the number of nodes measured."""
    found = [(node, r) for node, a in analyses.items() if (r := _reading(resource, a))]
    if not found:
        return {"level": None, "text": "not measured", "node": None, "measured": 0, "missing": []}
    node, worst = max(found, key=lambda x: (x[1]["level"], x[1]["rank"]))
    missing = sorted({m for _, r in found for m in r.get("missing", [])})
    return {**worst, "node": node, "measured": len(found), "missing": missing}


def _p0(config, store, layout, day, name) -> dict:
    """Open P0 findings, and those already being worked on (kept out of the main findings by ``track``)."""
    from . import notifications as n, track
    manifest = _json(store, layout.cluster_report(day, "manifest.json")) or {}
    reported = [r for r in manifest.get("reports") or [] if r.get("node") and r.get("log_name")
                and store.exists(layout.report(day, r["node"], r["log_name"], "report.md"))]
    if not reported and not any(store.exists(layout.cluster_report(day, f))
                                for f in (n.SUMMARY_FILE, n.NODE_REPORTS_SUMMARY_FILE)):
        return {"known": False, "open": [], "in_progress": [], "p1": 0}
    items, _ = n.collect_findings(store, layout, day, {"source": "auto", "environment": "", "cluster": name})
    tracked = track.load_items(store, layout.cluster_report(day, track.FILE))
    if not tracked:
        for r in reported:
            tracked += track.load_items(store, layout.report(day, r["node"], r["log_name"], track.FILE))
    title = lambda i: track._LINK_TOKEN.sub("", str(i.get("finding") or "")).replace("|", "/").strip()  # noqa: E731
    going = [i for i in track.merge(tracked) if i.get("status") == track.IN_PROGRESS]
    return {"known": True, "open": [title(i) for i in items if i["priority"] == "P0"],
            "in_progress": [title(i) for i in going if i.get("priority") == "P0"],
            "p1": sum(i.get("priority") == "P1" for i in [*items, *going]), "partial": len(manifest.get("failed") or [])}


def hardware_status(row: dict) -> str:
    """Of the four resources of a cluster; OK only when all of them were measured."""
    levels = [row[r]["level"] for r in RESOURCES]
    return CRITICAL if 2 in levels else WARNING if 1 in levels else UNKNOWN if None in levels else OK


def cluster_status(name: str, config: dict, store, day: str, run_status: str | None = None) -> dict:
    layout = Layout.from_config(config)
    out = {"cluster": name, "status": UNKNOWN, "hardware": UNKNOWN, "workload": UNKNOWN, "nodes": 0, "note": _RUN_STATUS.get(run_status or "", ""),
           "p0": {"known": False, "open": [], "in_progress": []}, "p1": 0, "report": None, "report_pdf": None,
           **{r: _resource(r, {}) for r in RESOURCES}}
    if run_status in ("skipped_no_data", "skipped_no_hosts"):
        return out
    try:
        analyses = _analyses(config, store, layout, day)
        out.update({r: _resource(r, analyses) for r in RESOURCES}, nodes=len(analyses), hourly=_hourly(analyses))
        out["p0"] = _p0(config, store, layout, day, name)
        out["p1"] = out["p0"]["p1"]
        from . import notifications as n, report_pdf_export as pdf
        for filename in (n.SUMMARY_FILE, n.NODE_REPORTS_SUMMARY_FILE):
            key = layout.cluster_report(day, filename)
            if store.exists(key):
                copy = pdf.pdf_key(layout, day, filename[:-3] + ".pdf")
                out.update(report=key, report_pdf=copy if store.exists(copy) else None)
                break
    except Exception as exc:  # noqa: BLE001 - one unreadable cluster must not hide the others
        logger.warning("Project summary: cluster %s not readable error_type=%s", name, type(exc).__name__)
        out["note"] = out["note"] or "stored results could not be read"
    p0 = bool(out["p0"]["open"] or out["p0"]["in_progress"])
    complete = out["p0"]["known"] and not out["p0"].get("partial") and not out["note"]  # a P0 cannot be hidden
    out["hardware"] = hardware_status(out)
    out["workload"] = CRITICAL if p0 else WARNING if out["p1"] else OK if complete else UNKNOWN
    out["status"] = (CRITICAL if p0 else out["hardware"] if out["hardware"] in (CRITICAL, WARNING) or complete else UNKNOWN)
    if not out["note"]:
        if not out["p0"]["known"]:
            out["note"] = "no report for this day"
        elif out["p0"].get("partial"):
            out["note"] = f"{out['p0']['partial']} node report(s) incomplete"
    return out


def history(clusters: list[tuple], day: str, rows: list[dict], config: dict | None = None) -> tuple[dict | None, dict | None]:
    """(P0 per day, resources per day) of the last 8 days, oldest first; None with fewer than two days of data.
    ``clusters``: [(name, config, store)].

    P0: ``{"days", "clusters": {name: [count | None]}, "total", "complete"}``.
    Resources: ``{"days", "hourly", "clusters": {name: [{"status", "issues", "hourly"} | None]}, "limits", "peaks": {resource: [{"value",
    "level"} | None]}}``, a peak is the highest of all the clusters (cache: in % of its closest limit)."""
    days = [shift(day, -n) for n in range(HISTORY_DAYS - 1, 0, -1)]

    def past(cluster):  # each cluster has its own storage client
        (name, cfg, store), counts, used = cluster, [], []
        layout = Layout.from_config(cfg)
        for d in days:
            for out, read in ((counts, lambda: _p0_count(_p0(cfg, store, layout, d, name))),
                              (used, lambda: _resources(_analyses(cfg, store, layout, d)))):
                try:
                    out.append(read())
                except Exception as exc:  # noqa: BLE001 - shown as missing
                    logger.warning("Project summary: %s of %s not readable error_type=%s", d, name, type(exc).__name__)
                    out.append(None)
        return name, counts, used
    with ThreadPoolExecutor(8, thread_name_prefix="project-history") as pool:
        found = list(pool.map(past, clusters))
    today = {r["cluster"]: r for r in rows}
    p0 = {name: [*counts, _p0_count(today[name]["p0"])] for name, counts, _ in found}
    used = {name: [*past_days, _measured(today[name])] for name, _, past_days in found}
    return _p0_history([*days, day], p0), _resource_history([*days, day], used, config or {})


def _p0_count(p0: dict) -> int | None:
    return len(p0["open"]) + len(p0["in_progress"]) if p0["known"] else None


def _measured(row: dict) -> dict | None:
    return row if any(row[r]["level"] is not None for r in RESOURCES) else None


def _resources(analyses: dict) -> dict | None:
    return _measured({**{r: _resource(r, analyses) for r in RESOURCES}, "hourly": _hourly(analyses)})


def _hourly(analyses: dict) -> bool:
    """Atlas keeps the 5-minute metrics 48 hours: older days are judged on hourly data, on the highest value inside
    each hour. Their peaks cannot be compared with those of a recent day."""
    return any((a or {}).get("coarse_granularity") for a in analyses.values())


def _first_day(columns: list) -> int | None:
    """The days before the first one with data are not shown; None: nothing to compare."""
    return next(i for i, c in enumerate(columns) if c) if sum(map(bool, columns)) >= 2 else None


def _p0_history(days: list[str], counts: dict) -> dict | None:
    known = [[v for v in column if v is not None] for column in zip(*counts.values())]
    first = _first_day(known)
    if first is None:
        return None
    return {"days": days[first:], "clusters": {name: v[first:] for name, v in counts.items()},
            "total": [sum(column) if column else None for column in known[first:]],
            "complete": [len(column) == len(counts) for column in known[first:]]}


def _resource_history(days: list[str], used: dict, config: dict) -> dict | None:
    from .resource_investigation import DEFAULT_THRESHOLDS
    first = _first_day([[row for row in column if row] for column in zip(*used.values())])
    if first is None:
        return None
    limits = {**DEFAULT_THRESHOLDS, **(config.get("resource_thresholds") or {})}

    def highest(resource, column):
        found = [row[resource] for row in column if row and row[resource]["level"] is not None]
        worst = max(found, key=lambda x: (x["level"], x["rank"])) if found else None
        return {"value": worst["rank"], "level": worst["level"]} if worst else None
    return {"days": days[first:],
            "hourly": [any(row and row.get("hourly") for row in column) for column in zip(*used.values())][first:],
            "clusters": {name: [row and {"status": hardware_status(row), "hourly": bool(row.get("hourly")),
                                         "issues": [TITLES[r] for r in RESOURCES if row[r]["level"]]}
                                for row in line[first:]] for name, line in used.items()},
            "limits": {"cpu": limits["cpu_peak_percent"], "memory": limits["memory_percent"], "cache": 100.0,
                       "disk": limits["disk_queue_depth"]},
            "peaks": {r: [highest(r, column) for column in list(zip(*used.values()))[first:]] for r in RESOURCES}}


def resource_change(line: list) -> str | None:
    """``worse``, ``better`` or ``same`` than the day before; None when one of the two days is not fully measured, or
    when only one of them has hourly metrics."""
    if len(line) < 2 or any(d is None or d["status"] == UNKNOWN for d in line[-2:]) or line[-1]["hourly"] != line[-2]["hourly"]:
        return None
    before, now = (((OK, WARNING, CRITICAL).index(d["status"]), len(d["issues"])) for d in line[-2:])
    return "same" if now == before else "worse" if now > before else "better"


# ----------------------------------------------------------------------------- rendering
def _p0_cell(p0: dict) -> str:
    if not p0["known"]:
        return "not available"
    total = len(p0["open"]) + len(p0["in_progress"])
    more = f" ({len(p0['in_progress'])} in progress)" if p0["in_progress"] else ""
    return (f"**{total}**" if total else "0") + more


def global_status(rows: list[dict], key: str = "status") -> tuple[str, str]:
    """(worst, counts) of the clusters; ``key``: ``status`` (global), ``hardware`` or ``workload``."""
    counts = {s: sum(r[key] == s for r in rows) for s in (CRITICAL, WARNING, UNKNOWN, OK)}
    worst = next(s for s, c in counts.items() if c)
    return worst, ", ".join(f"{c} {s if s == OK else s.lower()}" for s, c in counts.items() if c)


def usage_labels(usage: dict, label) -> list[str]:
    """Days of the resource evolution, ``~`` before those with hourly metrics when the others have finer ones."""
    mixed = not all(usage["hourly"])
    return [("~" if hourly and mixed else "") + label(d) for d, hourly in zip(usage["days"], usage["hourly"])]


def limit_label(resource: str, limits: dict) -> str:
    return "% of the closest limit" if resource == "cache" else \
        f"limit {limits[resource]:g}" + ("" if resource == "disk" else "%")


def peak_label(resource: str, value: float) -> str:
    return f"{value:.0f}" + ("" if resource == "disk" else "%")


def _details(row: dict) -> list[str]:
    """P0 titles, then each resource problem with its node, then what is missing. P1 are only counted."""
    p0 = [*row["p0"]["open"], *(f"{t} (in progress)" for t in row["p0"]["in_progress"])]
    parts = []
    if p0:
        more = f"; and {len(p0) - MAX_P0} more" if len(p0) > MAX_P0 else ""
        parts.append("P0: " + "; ".join(p0[:MAX_P0]) + more)
    issues = [f"{TITLES[r]} {row[r]['text']} on `{row[r]['node']}`" for r in RESOURCES if row[r]["level"]]
    if issues:
        parts.append("Peaks: " + ", ".join(issues))
    if row["note"]:
        parts.append(row["note"][0].upper() + row["note"][1:])
    blind = [TITLES[r].lower() if r != "cpu" else "CPU" for r in RESOURCES if row[r]["level"] is None]
    if blind and not (row["note"] and len(blind) == len(RESOURCES)):
        parts.append("Not measured: " + ", ".join(blind))
    return [p.rstrip(".") + "." for p in parts]


def _sorted(rows: list[dict]) -> list[dict]:
    order = {CRITICAL: 0, WARNING: 1, UNKNOWN: 2, OK: 3}
    return sorted(rows, key=lambda r: (order[r["status"]], order[r["workload"]], r["cluster"]))


def _notes(rows: list[dict], skipped: dict | None, trend: dict | None, usage: dict | None) -> list[str]:
    out = ["**Global status**: critical with a resource over its limit or a P0, warning with the cache near a limit. P1 findings do not change it.",
           "**Hardware**: CPU, memory, cache and disk only. **Workload**: findings of the reports, critical with a P0, warning with a P1. "
           "**Unknown**: nothing found, but part of the data is missing.",
           "CPU, memory, cache and disk: highest peak of the day on the worst node. Cache is the closest of three limits "
           "(defaults: fill 95%, dirty 20%, updates 10%). Disk is the I/O queue depth, not free space."]
    if trend:
        out.append("P0 evolution: findings in the report of each day, the same issue on several nodes counts once; \"-\" means no report for that day, not zero."
                   + ("" if all(trend["complete"]) else " \\*: some clusters have no report for that day, the total is partial."))
    else:
        out.append("P0 evolution: shown once at least two of the last 8 days have reports.")
    out.append("Resource evolution: highest peak of all the clusters, then the hardware status of each cluster; \"-\" means no metrics for that day. "
               "Cache turns orange sooner for dirty fill and updates (by default from 75% of their limit) than for cache fill (95%)."
               + (" ~: day judged on hourly metrics (Atlas keeps finer ones for 48 hours), so its CPU, memory and disk peaks can look "
                  "higher than on recent days, and its cache peaks lower." if any(usage["hourly"]) and not all(usage["hourly"]) else "")
               if usage else "Resource evolution: shown once at least two of the last 8 days have metrics.")
    unseen = [r["cluster"] for r in rows if r["cache"]["missing"]]
    if unseen:  # clusters without any cache value already say "not measured"
        what = sorted({m for r in rows for m in r["cache"]["missing"]})
        out.append(f"Cache limits not measured ({', '.join(what)}): "
                   + ("all clusters" if len(unseen) == sum(bool(r["cache"]["measured"]) for r in rows) else ", ".join(unseen))
                   + ". The updates limit needs FTDC data.")
    part = [f"{r['cluster']} {TITLES[x]} {r[x]['measured']}/{r['nodes']}" for r in rows for x in RESOURCES
            if 0 < r[x]["measured"] < r["nodes"]]
    if part:
        out.append("Nodes measured, when not all of them: " + ", ".join(part) + ".")
    if skipped:
        out.append("Not scanned (shared tiers have no logs or metrics): " + ", ".join(sorted(skipped)) + ".")
    return out


def _links(rows: list[dict], base: str, pdf: bool = False) -> dict:
    """``{cluster: link relative to the page}`` of the cluster summaries that exist."""
    found = {r["cluster"]: (r["report_pdf"] if pdf else None) or r["report"] for r in rows}
    return {c: posixpath.relpath(target, base) for c, target in found.items() if target}


def render(rows: list[dict], day: str, project: str, base: str, skipped: dict | None = None,
           trend: dict | None = None, usage: dict | None = None) -> str:
    """Markdown of the page; ``base``: folder of the page, links are relative to it."""
    from .project_pdf import day_label, total_p0
    worst, counts = global_status(rows)
    rows, links = _sorted(rows), _links(rows, base)

    def name(row):
        return f"[{row['cluster']}]({links[row['cluster']]})" if row["cluster"] in links else row["cluster"]
    p1 = sum(r["p1"] for r in rows)
    out = [f"# Project status {day}", "", f"{SIGNS[worst]} **Global status: {worst}.** {len(rows)} clusters: {counts}.", ""]
    for title, key, more in (("Hardware", "hardware", ""), ("Workload", "workload", f" **{total_p0(rows)} P0**, **{p1} P1**.")):
        worst, counts = global_status(rows, key)
        out.append(f"- {SIGNS[worst]} **{title}: {worst}.** {counts}.{more}")
    out += ["", "| Cluster | Global status | Workload | P0 | P1 | CPU | Memory | Cache | Disk |", "|---" * 9 + "|"]
    for row in rows:
        out.append(f"| {name(row)} | {SIGNS[row['status']]} {row['status']} | {SIGNS[row['workload']]} {row['workload']} | "
                   f"{_p0_cell(row['p0'])} | "
                   f"{row['p1'] if row['p0']['known'] else 'not available'} | "
                   + " | ".join(f"{SIGNS[LEVELS[row[r]['level']]]} {row[r]['text']}" for r in RESOURCES) + " |")
    if trend:
        def line(title, values, marks=None):
            return f"| {title} | " + " | ".join("-" if v is None else f"{v}{'' if not marks or marks[i] else ' *'}"
                                                 for i, v in enumerate(values)) + " |"
        out += ["", "## P0 evolution", "", "| Cluster | " + " | ".join(map(day_label, trend["days"])) + " |",
                "|---" * (len(trend["days"]) + 1) + "|", line("**All clusters**", trend["total"], trend["complete"]),
                *(line(r["cluster"], trend["clusters"][r["cluster"]]) for r in rows)]
    if usage:
        head = "| " + " | ".join(usage_labels(usage, day_label)) + " |"
        moves = {r["cluster"]: resource_change(usage["clusters"][r["cluster"]]) for r in rows}
        last = any(moves.values())  # no column when no day can be compared with the one before
        out += ["", "## Resource evolution", "", "| Highest peak " + head, "|---" * (len(usage["days"]) + 1) + "|"]
        for r in RESOURCES:
            out.append(f"| {TITLES[r]} ({limit_label(r, usage['limits'])}) | " + " | ".join(
                "-" if p is None else f"{SIGNS[LEVELS[p['level']]]} {peak_label(r, p['value'])}" for p in usage["peaks"][r]) + " |")
        out += ["", "| Hardware status " + head + (" Since the day before |" if last else ""),
                "|---" * (len(usage["days"]) + 1 + last) + "|"]
        for r in rows:
            line = usage["clusters"][r["cluster"]]
            out.append(f"| {r['cluster']} | " + " | ".join(
                "-" if d is None else f"{SIGNS[d['status']]} {', '.join(d['issues']) or d['status']}" for d in line)
                + (f" | {moves[r['cluster']] or '-'} |" if last else " |"))
    todo = [(r, d) for r in rows if (d := _details(r))]
    if todo:
        out += ["", "## What needs attention", "",
                *(f"- {SIGNS[r['status']]} **{name(r)}**: {' '.join(d)}" for r, d in todo)]
    out += ["", "## How to read this page", "", *(f"- {t}" for t in _notes(rows, skipped, trend, usage))]
    if project:
        out.append(f"- Project: {project}.")
    return "\n".join(out) + "\n"


# ----------------------------------------------------------------------------- entry point
def _write_pdf(config, store, key: str, rows, day, project, base, skipped, trend, usage) -> dict:
    from . import project_pdf, report_pdf_export as export
    if not export.enabled(config):
        return {"pdf_status": "disabled"}
    skill = export._skill()
    if not skill.available():
        logger.warning("Project summary PDF skipped: %s", skill.unavailable_reason())
        return {"pdf_status": "unavailable", "pdf_error": skill.unavailable_reason()}
    rows = _sorted(rows)
    with tempfile.TemporaryDirectory(prefix="project-pdf-") as tmp:
        local = Path(tmp) / f"{NAME}.pdf"
        pages = project_pdf.build(local, rows=rows, day=day, project=project, links=_links(rows, base, pdf=True),
                                  trend=trend, usage=usage, details={r["cluster"]: _details(r) for r in rows},
                                  notes=_notes(rows, skipped, trend, usage), source_name=f"{NAME}.md")
        return {"pdf": store.upload(str(local), key, export.CONTENT_TYPE, {"source": f"{NAME}.md"}),
                "pdf_status": "ok", "pdf_pages": pages}


def run(config: dict, result: dict, store=None) -> dict | None:
    """Write both files for an all-clusters ``result``; None when it does not apply (one cluster, other stage)."""
    from . import handler
    from .providers import get_store
    clusters = result.get("clusters") or {}
    day = next((d for d in (result.get("log_date"), *((e or {}).get("log_date") for e in clusters.values()))
                if d and d != "auto"), None)
    if result.get("stage") not in STAGES or len(clusters) < 2 or not day:
        return None
    configs = {name: handler.cluster_config(config, name) for name in clusters}
    stores = [(name, cfg, store or get_store(cfg)) for name, cfg in configs.items()]
    rows = [cluster_status(name, cfg, own, day, (clusters[name] or {}).get("status")) for name, cfg, own in stores]
    trend, usage = history(stores, day, rows, config)
    base = f"{Layout.from_config(config).day(day)}/{FOLDER}"
    store = store or get_store(config)
    project = " \u00b7 ".join(filter(None, (str(config.get(k) or "") for k in ("group_name", "group_id"))))
    args = (rows, day, project, base, result.get("skipped_shared_clusters"), trend, usage)
    out = {**{k: global_status(rows, k)[0] for k in ("status", "hardware", "workload")}, "clusters": {r["cluster"]: r["status"] for r in rows},
           "p0": sum(len(r["p0"]["open"]) + len(r["p0"]["in_progress"]) for r in rows), "p1": sum(r["p1"] for r in rows),
           "markdown": store.put_text(f"{base}/{NAME}.md", render(*args), "text/markdown; charset=utf-8")}
    try:
        out.update(_write_pdf(config, store, f"{base}/{NAME}.pdf", *args))
    except Exception as exc:  # noqa: BLE001 - the Markdown page is already stored
        logger.warning("Project summary PDF failed error_type=%s", type(exc).__name__)
        out.update(pdf_status="failed", pdf_error=f"{type(exc).__name__}: {str(exc)[:300]}")
    logger.info("Project summary %s: %s clusters=%d pdf=%s -> %s", day, out["status"], len(rows),
                out["pdf_status"], out["markdown"])
    return out


def add(config: dict, result: dict) -> None:
    """``result["project_summary"]`` at the end of an all-clusters run (replaced after retries); never raises."""
    try:
        summary = run(config, result)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Project summary skipped error_type=%s", type(exc).__name__)
        summary = {"status": "failed", "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
    if summary:
        result["project_summary"] = summary


def main(argv=None) -> int:
    """Which clusters have a report, day by day (end of the samples script with ``--all-reports``)."""
    import argparse
    from .clusters import targets_or_exit
    from .providers import get_store, load_config
    parser = argparse.ArgumentParser(description="List the days and clusters with a stored report")
    parser.add_argument("--days", nargs="+", required=True)
    days = parser.parse_args(argv).days
    targets = [(name or "cluster", cfg, get_store(cfg)) for name, cfg in targets_or_exit(load_config())]
    for day in days:
        missing = [name for name, cfg, store in targets
                   if not _p0(cfg, store, Layout.from_config(cfg), day, name)["known"]]
        print(f"  {day}: {len(targets) - len(missing)} of {len(targets)} cluster(s) reported"
              + (f"; no report: {', '.join(missing)}" if missing else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
