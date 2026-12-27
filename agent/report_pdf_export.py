"""PDF copies of every Markdown report of one day (``report-pdf`` skill), on by default.

Output: ``<prefix>/<day>/cluster/reports/pdf/`` — ONE flat directory with

* ``cluster-summary.pdf``, ``cluster-summary.from-node-reports.pdf`` (``cluster/reports/*.md``);
* ``report-<node>-<log>.pdf`` for each ``<node>/reports/<log>/report.md``;
* ``manifest.json`` — PDF name, sha256, pages, links and images of each report.

Unlike the Markdown files (cluster summaries two levels above the node reports), every PDF sits in the
same directory, so links are rewritten for that location: ``../../<node>/reports/<log>/report.md#x`` in a
summary becomes a link to ``report-<node>-<log>.pdf`` at destination ``x``, and the node report's link
back to ``../../../cluster/reports/cluster-summary.md`` becomes ``cluster-summary.pdf``. Links to other
files of ``cluster/reports`` (``notifications.json``, ``slack-messages.json``) become ``../<file>``.

Runs last (after Related documents, notification previews), so the PDFs match the final Markdown. A PDF
is re-rendered only when its Markdown (or the set of exported reports) changed. Disable with
``MONGODB_LOG_DIAG_PDF_EXPORT=false``. Never fails the run: errors are logged and recorded in the
returned dict.
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

from .common import Layout, logger
from .redaction import redact_text

PDF_DIR = "pdf"
MANIFEST = "manifest.json"
CONTENT_TYPE = "application/pdf"


def enabled(config: dict) -> bool:
    value = config.get("pdf_export", True)
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off")
    return bool(value)


def _skill():
    from . import skills
    return skills.load_skill_module("report-pdf", "report_pdf")


def pdf_key(layout: Layout, log_date: str, filename: str) -> str:
    return layout.cluster_report(log_date, f"{PDF_DIR}/{filename}")


def link_keys(config: dict, store, layout: Layout, log_date: str, md_paths: list[str]) -> dict[str, str]:
    """Object key to link for each day-relative Markdown report path (e.g. in the Slack message).

    The PDF when it already exists or when this run writes it (export enabled, renderer available and an
    object store that supports the export: the PDFs are written last, after the notifications), else the
    Markdown file itself. Never raises."""
    day = layout.day(log_date)
    out = {path: f"{day}/{path}" for path in md_paths}
    if not md_paths or not enabled(config):
        return out
    try:
        skill = _skill()
        listable = callable(getattr(store, "list_keys", None))
        day_paths = _day_paths(store, layout, log_date, f"cluster/reports/{PDF_DIR}", skill) if listable else []
        names = skill.pdf_names(sorted(set(day_paths) | set(md_paths)))
        will_write = skill.available() and all(callable(getattr(store, m, None))
                                               for m in ("list_keys", "upload", "exists", "get_text"))
        for path in md_paths:
            key = pdf_key(layout, log_date, names[path]) if names.get(path) else None
            if key and (will_write or store.exists(key)):
                out[path] = key
    except Exception as exc:
        logger.warning("PDF link lookup failed, linking the Markdown reports error_type=%s", type(exc).__name__)
    return out


def _day_paths(store, layout: Layout, log_date: str, pdf_dir: str, skill) -> list[str]:
    day = layout.day(log_date) + "/"
    rel = [k[len(day):] for k in store.list_keys(day) if k.startswith(day)]
    return skill.report_paths(rel, pdf_dir)


def _failure(path: str, exc: Exception) -> dict:
    """``failed`` entry of one report: the error text (ReportLab's LayoutError names the Markdown block, its
    line and section since report-pdf 1.2) and, when known, that block alone under ``block``."""
    out = {"report": path, "error": redact_text(f"{type(exc).__name__}: {str(exc)[:900]}")}
    block = getattr(exc, "md_source", None)
    if block:
        out["block"] = str(block)[:300]
    if block and type(exc).__name__ == "LayoutError":
        out["hint"] = ("a single block is taller than an A4 page in every layout mode; shorten or split it in "
                       "the Markdown (see 'block'), or report it with the renderer version")
    return out


def run(config: dict, log_date: str, store=None, force: bool = False) -> dict:
    """Export the day's reports; returns ``{"status", "written", "skipped", "failed", "dir"}``."""
    if not enabled(config):
        return {"status": "disabled"}
    from .providers import get_store
    layout = Layout.from_config(config)
    store = store or get_store(config)
    if not all(callable(getattr(store, m, None)) for m in ("list_keys", "upload", "exists", "get_text")):
        return {"status": "unsupported_store", "reason": "the object store has no list_keys/upload"}
    try:
        skill = _skill()
    except Exception as exc:
        logger.warning("PDF export skipped: report-pdf skill not available (%s)", type(exc).__name__)
        return {"status": "unavailable", "reason": f"report-pdf skill not loadable: {type(exc).__name__}"}
    if not skill.available():
        logger.warning("PDF export skipped: %s", skill.unavailable_reason())
        return {"status": "unavailable", "reason": skill.unavailable_reason()}
    pdf_dir = f"cluster/reports/{PDF_DIR}"
    day = layout.day(log_date)
    paths = _day_paths(store, layout, log_date, pdf_dir, skill)
    out = {"status": "ok", "dir": store.uri(pdf_key(layout, log_date, "")), "written": [], "skipped": [],
           "failed": []}
    if not paths:
        return {**out, "status": "no_reports"}
    names = skill.pdf_names(paths)
    mkey = pdf_key(layout, log_date, MANIFEST)
    try:
        previous = json.loads(store.get_text(mkey)) if store.exists(mkey) else {}
    except (TypeError, ValueError):
        previous = {}
    files = {}
    with tempfile.TemporaryDirectory(prefix="report-pdf-") as tmp:
        for path in paths:
            key = f"{day}/{path}"
            target = pdf_key(layout, log_date, names[path])
            try:
                text = store.get_text(key)
            except Exception as exc:
                out["failed"].append({"report": path, "error": f"read: {type(exc).__name__}"})
                continue
            digest = skill.digest(text, names)
            prev = (previous.get("files") or {}).get(path) or {}
            if not force and prev.get("sha256") == digest and store.exists(target):
                files[path] = prev
                out["skipped"].append(names[path])
                continue
            local = Path(tmp) / names[path]
            try:
                info = skill.markdown_to_pdf(
                    text, local, subtitle=skill.subtitle_for(path, log_date, config.get("cluster_name")),
                    source_name=path, link_resolver=lambda href, p=path: skill.resolve_link(href, p, names, pdf_dir))
                store.upload(str(local), target, CONTENT_TYPE, {"source": path, "sha256": digest})
                files[path] = {"pdf": names[path], "sha256": digest, **info}
                out["written"].append(names[path])
            except Exception as exc:  # one bad report never blocks the others
                failure = _failure(path, exc)
                # Only the block description (type, line, section, first words) is logged; the full text
                # stays in manifest.json / the returned dict.
                logger.warning("PDF export failed report=%s error_type=%s block=%s", path, type(exc).__name__,
                               redact_text(failure.get("block", "-")))
                out["failed"].append(failure)
    manifest = {"renderer_version": skill.RENDERER_VERSION, "log_date": log_date, "files": files,
                "failed": out["failed"]}
    if out["written"] or out["failed"] or manifest.get("files") != previous.get("files"):
        store.put_text(mkey, json.dumps(manifest, indent=2), "application/json")
    out["manifest"] = store.uri(mkey)
    if out["failed"]:
        out["status"] = "partial"
    logger.info("PDF export %s: %d written, %d unchanged, %d failed -> %s", log_date, len(out["written"]),
                len(out["skipped"]), len(out["failed"]), out["dir"])
    return out


def run_safely(config: dict, log_date: str, store=None) -> dict | None:
    """``run`` for the end of a pipeline stage: never raises."""
    try:
        return run(config, log_date, store=store)
    except Exception as exc:
        logger.warning("PDF export skipped error_type=%s", type(exc).__name__)
        return {"status": "failed", "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
