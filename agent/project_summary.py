"""One-page status of a project scan with more than one cluster (Markdown and PDF).

Output, next to the cluster folders:

* ``<prefix>/<day>/project/reports/project-summary.md``
* ``<prefix>/<day>/project/reports/project-summary.pdf`` (needs reportlab; ``MONGODB_LOG_DIAG_PDF_EXPORT=false`` skips it)

Written after the clusters of an all-clusters run, from the files each cluster already stored: no model call and
no Atlas call. CPU, memory, cache and disk come from ``resource-investigation.json`` of each node (or from its
``metrics.json`` when that file is missing or older than the cache check), P0 findings from the cluster summary.
A value that was not measured is shown as ``not measured``, never as OK. Never fails the run.
"""
from __future__ import annotations

import json
import posixpath
import tempfile
from pathlib import Path

from .common import Layout, logger

FOLDER, NAME = "project/reports", "project-summary"  # ".../reports/" is stored in the results bucket
STAGES = ("all", "report", "cluster-summary", "cluster-summary-md")
CRITICAL, WARNING, UNKNOWN, OK = "Critical", "Warning", "Unknown", "OK"
RESOURCES = ("cpu", "memory", "cache", "disk")
TITLES = {"cpu": "CPU", "memory": "Memory", "cache": "Cache", "disk": "Disk"}
MAX_P0 = 3  # P0 titles shown per cluster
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
                "text": f"{top['label'].lower()} {top['max_percent']:.1f}% of {top['limit_percent']:g}%",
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
        return {"known": False, "open": [], "in_progress": []}
    items, _ = n.collect_findings(store, layout, day, {"source": "auto", "environment": "", "cluster": name})
    tracked = track.load_items(store, layout.cluster_report(day, track.FILE))
    if not tracked:
        for r in reported:
            tracked += track.load_items(store, layout.report(day, r["node"], r["log_name"], track.FILE))
    title = lambda i: track._LINK_TOKEN.sub("", str(i.get("finding") or "")).replace("|", "/").strip()  # noqa: E731
    going = [i for i in track.merge(tracked) if i.get("priority") == "P0" and i.get("status") == track.IN_PROGRESS]
    return {"known": True, "open": [title(i) for i in items if i["priority"] == "P0"],
            "in_progress": [title(i) for i in going], "partial": len(manifest.get("failed") or [])}


def cluster_status(name: str, config: dict, store, day: str, run_status: str | None = None) -> dict:
    layout = Layout.from_config(config)
    out = {"cluster": name, "status": UNKNOWN, "nodes": 0, "note": _RUN_STATUS.get(run_status or "", ""),
           "p0": {"known": False, "open": [], "in_progress": []}, "report": None, "report_pdf": None,
           **{r: _resource(r, {}) for r in RESOURCES}}
    if run_status in ("skipped_no_data", "skipped_no_hosts"):
        return out
    try:
        analyses = _analyses(config, store, layout, day)
        out.update({r: _resource(r, analyses) for r in RESOURCES}, nodes=len(analyses))
        out["p0"] = _p0(config, store, layout, day, name)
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
    levels = [out[r]["level"] for r in RESOURCES]
    if out["p0"]["open"] or out["p0"]["in_progress"]:
        out["status"] = CRITICAL
    elif any(levels):
        out["status"] = WARNING
    elif run_status != "failed" and out["p0"]["known"] and None not in levels and not out["note"]:
        out["status"] = OK
    if not out["note"]:
        if not out["p0"]["known"]:
            out["note"] = "no report for this day"
        elif out["p0"].get("partial"):
            out["note"] = f"{out['p0']['partial']} node report(s) incomplete"
    return out


# ----------------------------------------------------------------------------- rendering
def _cell(resource: str, row: dict) -> str:
    r = row[resource]
    if r["level"] is None:
        return r["text"]
    word = ("OK", "Near limit", "Limit reached" if resource == "cache" else "High")[r["level"]]
    return (f"**{word}**" if r["level"] else word) + f" ({r['text']})"


def _p0_cell(p0: dict) -> str:
    if not p0["known"]:
        return "not available"
    total = len(p0["open"]) + len(p0["in_progress"])
    more = f" ({len(p0['in_progress'])} in progress)" if p0["in_progress"] else ""
    return (f"**{total}**" if total else "0") + more


def global_status(rows: list[dict]) -> tuple[str, str]:
    counts = {s: sum(r["status"] == s for r in rows) for s in (CRITICAL, WARNING, UNKNOWN, OK)}
    worst = next(s for s, c in counts.items() if c)
    return worst, ", ".join(f"{c} {s if s == OK else s.lower()}" for s, c in counts.items() if c)


def _attention(row: dict, link: str | None) -> str:
    """One bullet: P0 titles, then each resource problem with its node, then what is missing."""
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
    name = f"[{row['cluster']}]({link})" if link else row["cluster"]
    return f"- **{name}** ({row['status']}): " + ". ".join(p.rstrip(".") for p in parts) + "."


def render(rows: list[dict], day: str, project: str, base: str, skipped: dict | None = None,
           pdf: bool = False) -> str:
    """Markdown of the page; ``base``: folder of the page, links are relative to it."""
    worst, counts = global_status(rows)
    order = {CRITICAL: 0, WARNING: 1, UNKNOWN: 2, OK: 3}
    rows = sorted(rows, key=lambda r: (order[r["status"]], r["cluster"]))

    def link(row):
        target = (row["report_pdf"] if pdf else None) or row["report"]
        return posixpath.relpath(target, base) if target else None
    out = [f"# Project status {day}", "", f"**Global status: {worst}.** {len(rows)} clusters: {counts}.", "",
           "| Cluster | Status | P0 | CPU | Memory | Cache | Disk |", "|---|---|---|---|---|---|---|"]
    for row in rows:
        name = f"[{row['cluster']}]({link(row)})" if link(row) else row["cluster"]
        status = row["status"] if row["status"] == OK else f"**{row['status']}**"
        out.append(f"| {name} | {status} | {_p0_cell(row['p0'])} | "
                   + " | ".join(_cell(r, row) for r in RESOURCES) + " |")
    todo = [r for r in rows if r["status"] != OK or r["note"]]
    if todo:
        out += ["", "## What needs attention", "", *(_attention(r, link(r)) for r in todo)]
    out += ["", "## How to read this page", "",
            "- Values are the highest peak of the day on the worst node of the cluster.",
            "- **Critical**: at least one P0. **Warning**: no P0, but a resource is high or the cache is near a limit. "
            "**Unknown**: no P0 or high value found, but part of the data is missing.",
            "- Cache shows the closest of three limits (defaults: fill 95%, dirty 20%, updates 10%). Disk is the I/O "
            "queue depth, not free space."]
    unseen = [r["cluster"] for r in rows if r["cache"]["missing"]]
    if unseen:
        what = sorted({m for r in rows for m in r["cache"]["missing"]})
        out.append(f"- Cache limits not measured ({', '.join(what)}): "
                   + ("all clusters" if len(unseen) == len(rows) else ", ".join(unseen))
                   + ". The updates limit needs FTDC data.")
    part = [f"{r['cluster']} {TITLES[x]} {r[x]['measured']}/{r['nodes']}" for r in rows for x in RESOURCES
            if 0 < r[x]["measured"] < r["nodes"]]
    if part:
        out.append("- Nodes measured, when not all of them: " + ", ".join(part) + ".")
    if skipped:
        out.append("- Not scanned (shared tiers have no logs or metrics): " + ", ".join(sorted(skipped)) + ".")
    if project:
        out.append(f"- Project ID: `{project}`.")
    return "\n".join(out) + "\n"


# ----------------------------------------------------------------------------- entry point
def _write_pdf(config, store, key: str, markdown: str, day: str) -> dict:
    from . import report_pdf_export as export
    if not export.enabled(config):
        return {"pdf_status": "disabled"}
    skill = export._skill()
    if not skill.available():
        logger.warning("Project summary PDF skipped: %s", skill.unavailable_reason())
        return {"pdf_status": "unavailable", "pdf_error": skill.unavailable_reason()}
    with tempfile.TemporaryDirectory(prefix="project-pdf-") as tmp:
        local = Path(tmp) / f"{NAME}.pdf"
        skill.markdown_to_pdf(markdown, local, subtitle=f"All clusters · {day}", source_name=f"{NAME}.md",
                              link_resolver=lambda href: href, contents=False, landscape_tables=True)
        return {"pdf": store.upload(str(local), key, export.CONTENT_TYPE, {"source": f"{NAME}.md"}),
                "pdf_status": "ok"}


def run(config: dict, result: dict, store=None) -> dict | None:
    """Write both files for an all-clusters ``result``; None when it does not apply (one cluster, other stage)."""
    from . import handler
    from .providers import get_store
    clusters = result.get("clusters") or {}
    day = next((d for d in (result.get("log_date"), *((e or {}).get("log_date") for e in clusters.values()))
                if d and d != "auto"), None)
    if result.get("stage") not in STAGES or len(clusters) < 2 or not day:
        return None
    rows = []
    for name, entry in clusters.items():
        cfg = handler.cluster_config(config, name)
        rows.append(cluster_status(name, cfg, store or get_store(cfg), day, (entry or {}).get("status")))
    base = f"{Layout.from_config(config).day(day)}/{FOLDER}"
    store = store or get_store(config)
    args = (rows, day, str(config.get("group_id") or ""), base, result.get("skipped_shared_clusters"))
    out = {"status": global_status(rows)[0], "clusters": {r["cluster"]: r["status"] for r in rows},
           "markdown": store.put_text(f"{base}/{NAME}.md", render(*args), "text/markdown; charset=utf-8")}
    try:
        out.update(_write_pdf(config, store, f"{base}/{NAME}.pdf", render(*args, pdf=True), day))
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
