"""Preview images of the Slack message and Jira issues, embedded at the end of the cluster summary.

Built by ``notifications.run`` from the exact JSON the channels used (the ``chat.postMessage`` /
webhook payload; the Jira REST ``fields``), whatever the mode: ``json`` (export file), ``create`` or
``send``. Issues/messages already created, exported or sent earlier for the same day (de-duplicated
re-runs) are previewed too. Rendering lives in the ``notification-preview`` skill (matplotlib, no network).

Outputs under ``<prefix>/<day>/cluster/reports/``:

* ``slack-preview.png`` / ``jira-preview.png`` — the images (linked below each embedded image, for
  viewers that block ``data:`` URIs, e.g. GitHub);
* ``notification-previews.json`` — base64 PNG + caption per channel, or the reason it is unavailable;
* section ``## Notification previews`` (between markers), after ``Related documents`` at the end of the cluster
  summaries (only the query-shape appendix follows it), written whenever Jira or Slack is active — with a one-line reason when an image cannot be
  drawn (no finding for the channel, matplotlib missing, skill missing, rendering error).
"""
from __future__ import annotations

import json
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .common import Layout, browser_links, logger

STORE_FILE = "notification-previews.json"
SUMMARY_FILES = ("cluster-summary.md", "cluster-summary.from-node-reports.md")
START = "<!-- mldiag:notification-previews -->"   # same markers as the skill
END = "<!-- /mldiag:notification-previews -->"
TITLES = {"slack": "Slack message", "jira": "Jira issues"}
PNG_FILES = {"slack": "slack-preview.png", "jira": "jira-preview.png"}


def _skill():
    from . import skills
    return skills.load_skill_module("notification-preview", "notification_preview")


def strip(markdown: str) -> str:
    pattern = re.compile(re.escape(START) + r".*?" + re.escape(END) + r"\n?", re.S)
    return pattern.sub("", markdown or "").rstrip() + "\n"


def _load(store, layout: Layout, log_date: str) -> dict:
    key = layout.cluster_report(log_date, STORE_FILE)
    if not store.exists(key):
        return {}
    try:
        data = json.loads(store.get_text(key))
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _fallback_section(previews: list[dict]) -> str:
    """Section without the skill (skill missing): reasons only."""
    lines = [START, "## Notification previews", ""]
    for p in previews:
        lines += [f"### {p['title']}", "", f"_Preview not available: {p.get('reason') or 'unknown'}._", ""]
    return "\n".join(lines + [END])


def section(store, layout: Layout, log_date: str) -> str:
    """Markdown section from the stored previews of the day ('' when no channel is active)."""
    data = _load(store, layout, log_date)
    previews = [{"title": TITLES[k], **data[k]} for k in ("slack", "jira") if isinstance(data.get(k), dict)]
    if not previews:
        return ""
    try:
        return _skill().section_markdown(previews)
    except Exception as exc:  # noqa: BLE001 - keep the reasons visible even without the skill
        logger.warning("Notification previews section without the skill (reasons only) error_type=%s error=%s",
                       type(exc).__name__, str(exc)[:200])
        return _fallback_section(previews)


def _store_png(store, layout, log_date, channel, png) -> str | None:
    """Store the PNG next to the summary; returns its relative name (None when the store cannot)."""
    if not hasattr(store, "upload"):
        return None
    try:
        store.upload(png, layout.cluster_report(log_date, PNG_FILES[channel]), "image/png")
        return PNG_FILES[channel]
    except Exception as exc:  # noqa: BLE001 - the embedded copy is enough
        logger.warning("Preview image upload skipped channel=%s error_type=%s", channel, type(exc).__name__)
        return None


def _unavailable(reason: str, now: datetime) -> dict:
    return {"image": None, "reason": reason, "generated_at": now.isoformat(timespec="seconds")}


def render(store, layout: Layout, log_date: str, s: dict, result: dict, payloads: dict) -> dict:
    """Render every active channel; returns {channel: rendered|unavailable: <reason>}."""
    data, status = _load(store, layout, log_date), {}
    active = {"slack": s["slack_mode"] != "off", "jira": s["jira_mode"] != "off"}
    if not any(active.values()):
        return {}
    now = datetime.now(timezone.utc)
    try:
        skill = _skill()
        missing = None if skill._matplotlib_ok() else "matplotlib is not installed in this runtime (pip install matplotlib)"
    except Exception as exc:  # noqa: BLE001
        skill, missing = None, f"notification-preview skill not found ({type(exc).__name__}); deploy skills/notification-preview"
        logger.warning("Notification previews: notification-preview skill not loadable error_type=%s error=%s",
                       type(exc).__name__, str(exc)[:200])
    if missing and skill is not None:
        logger.warning("Notification previews not rendered: %s", missing)
    with tempfile.TemporaryDirectory(prefix="mldiag-preview-") as tmp:
        for channel in ("slack", "jira"):
            if not active[channel]:
                data.pop(channel, None)
                continue
            payload = payloads.get(channel)
            out = result.get(channel) or {}
            if not payload:
                reason = "; ".join(e.get("error", "") for e in out.get("errors") or [])[:200] or \
                    f"no {'/'.join(s[channel + '_priorities'])} finding for this channel today"
                if not (isinstance(data.get(channel), dict) and data[channel].get("image")):
                    data[channel] = _unavailable(reason, now)  # keep an earlier image of the same day
                status[channel] = "unavailable: " + reason
                continue
            if missing:
                data[channel], status[channel] = _unavailable(missing, now), "unavailable: " + missing
                continue
            png = str(Path(tmp) / PNG_FILES[channel])
            try:
                ok, caption = _draw(skill, channel, payload, png, s, out)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Preview rendering failed channel=%s", channel)
                ok, caption = False, f"rendering error {type(exc).__name__}"
            if not ok:
                data[channel], status[channel] = _unavailable(caption, now), "unavailable: " + caption
                continue
            data[channel] = {"image": skill.data_uri(png), "caption": caption,
                             "file": _store_png(store, layout, log_date, channel, png),
                             "generated_at": now.isoformat(timespec="seconds")}
            status[channel] = "rendered"
    store.put_text(layout.cluster_report(log_date, STORE_FILE), json.dumps(data), "application/json")
    logger.info("Notification previews %s", ", ".join(f"{k}={v}" for k, v in status.items()) or "none")
    return status


def _draw(skill, channel, payload, png, s, out) -> tuple[bool, str]:
    if channel == "slack":
        mode, note = s["slack_mode"], out.get("_preview_note")
        badge = note or ("export file — not sent" if mode == "json" else "sent")
        ok = skill.render_slack_preview(payload, png, channel=s["slack"]["channel"] or None,
                                        timestamp=datetime.now(timezone.utc), mode_note=badge)
        from .notifications import SLACK_DETAIL_LABELS, slack_blocks
        n = sum(1 for b in slack_blocks(payload) if b.get("type") == "section"
                for line in str((b.get("text") or {}).get("text", "")).split("\n")
                if line.startswith(tuple(f"• {label} - " for label in SLACK_DETAIL_LABELS.values())))
        where = s["slack"]["channel"] or ("the channel of the Slack secret" if out.get("channel_source")
                                          else "the webhook channel")
        how = ("exported to [slack-messages.json](slack-messages.json), not sent" if mode == "json"
               else f"sent to {where}")
        what = (f"finding counts only (no {'/'.join(s['slack_priorities'])} finding)" if out.get("counts_only")
                else f"{n} finding(s)")
        return ok, f"{what}, {how}" + (f" ({note})." if note else ".") if ok else "nothing to render"
    mode = s["jira_mode"]
    ok = skill.render_jira_preview(payload, png, base_url=s["jira"]["base_url"] or None,
                                   mode_note="import file — not created" if mode == "json" else "Jira REST API")
    keys = [i["key"] for i in payload if i.get("key")]
    how = ("exported to [jira-issues.json](jira-issues.json), not created" if mode == "json" and not keys
           else "tickets: " + ", ".join(keys) if keys else "not created")
    shown = min(len(payload), skill.MAX_JIRA_ISSUES)
    return ok, (f"{len(payload)} issue(s) ({shown} drawn), {how}." if ok else "nothing to render")


def apply(store, layout: Layout, log_date: str) -> list[str]:
    """(Re)write the preview section at the end of the cluster summaries of the day (before the query-shape
    appendix, which stays last)."""
    text_section = section(store, layout, log_date)
    if not text_section:
        return []
    updated = []
    for name in SUMMARY_FILES:
        key = layout.cluster_report(log_date, name)
        if not store.exists(key):
            continue
        text = store.get_text(key)
        from . import query_shapes
        new = browser_links(query_shapes.move_last(strip(text).rstrip() + "\n\n" + text_section.strip() + "\n"))
        if new != text:
            store.put_text(key, new, "text/markdown; charset=utf-8")
            updated.append(name)
    if updated:
        logger.info("Notification previews written to %s", ", ".join(updated))
    return updated
