"""Preview images of the Slack message and Jira issues, embedded at the end of the cluster summary.

Built by ``notifications.run`` from the exact JSON the channels used (the ``chat.postMessage`` /
webhook payload; the Jira REST ``fields``), whatever the mode: ``json`` (export file), ``create`` or
``send``. Rendering lives in the ``notification-preview`` skill (matplotlib, no network).

The images of the day are kept per channel in ``<prefix>/<day>/cluster/reports/notification-previews.json``
(base64 PNG + caption), so a re-run that produces nothing new for one channel (de-duplicated tickets,
already-sent Slack items) keeps that channel's last preview. The Markdown section
``## Notification previews`` is written between markers as the LAST section of the cluster summaries
(after ``## Related documents``) and is rewritten idempotently.
"""
from __future__ import annotations

import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .common import Layout, logger

STORE_FILE = "notification-previews.json"
SUMMARY_FILES = ("cluster-summary.md", "cluster-summary.from-node-reports.md")
START = "<!-- mldiag:notification-previews -->"   # same markers as the skill
END = "<!-- /mldiag:notification-previews -->"
TITLES = {"slack": "Slack message", "jira": "Jira issues"}


def _skill():
    from . import skills
    return skills.load_skill_module("notification-preview", "notification_preview")


def strip(markdown: str) -> str:
    import re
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


def section(store, layout: Layout, log_date: str) -> str:
    """Markdown section from the stored previews of the day ('' when there is none)."""
    data = _load(store, layout, log_date)
    previews = [{"title": TITLES[k], **data[k]} for k in ("slack", "jira") if isinstance(data.get(k), dict)]
    return _skill().section_markdown(previews) if previews else ""


def render(store, layout: Layout, log_date: str, s: dict, result: dict, payloads: dict) -> dict:
    """Render the channels that produced a payload this run; returns {channel: status}."""
    skill = _skill()
    data = _load(store, layout, log_date)
    status = {}
    now = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory(prefix="mldiag-preview-") as tmp:
        slack = payloads.get("slack")
        if slack:
            mode = s["slack_mode"]
            png = str(Path(tmp) / "slack-preview.png")
            ok = skill.render_slack_preview(slack, png, channel=s["slack"]["channel"] or None, timestamp=now,
                                            mode_note="export file — not sent" if mode == "json" else "sent")
            if ok:
                n = len((result.get("slack") or {}).get("items") or [])
                where = s["slack"]["channel"] or "the webhook channel"
                how = "exported to [slack-messages.json](slack-messages.json), not sent" if mode == "json" \
                    else f"sent to {where}"
                data["slack"] = {"image": skill.data_uri(png), "generated_at": now.isoformat(timespec="seconds"),
                                 "caption": f"{n} finding(s), {how}."}
            status["slack"] = "rendered" if ok else "skipped"
        jira = payloads.get("jira")
        if jira:
            mode = s["jira_mode"]
            png = str(Path(tmp) / "jira-preview.png")
            ok = skill.render_jira_preview(jira, png, base_url=s["jira"]["base_url"] or None,
                                           mode_note="import file — not created" if mode == "json" else "created")
            if ok:
                keys = [i["key"] for i in jira if i.get("key")]
                how = ("exported to [jira-issues.json](jira-issues.json), not created" if mode == "json"
                       else "created: " + ", ".join(keys))
                shown = min(len(jira), skill.MAX_JIRA_ISSUES)
                data["jira"] = {"image": skill.data_uri(png), "generated_at": now.isoformat(timespec="seconds"),
                                "caption": f"{len(jira)} issue(s) ({shown} drawn), {how}."}
            status["jira"] = "rendered" if ok else "skipped"
        if any(v == "skipped" for v in status.values()) and not skill._matplotlib_ok():
            status["reason"] = "matplotlib is not installed in this runtime"
    if data:
        store.put_text(layout.cluster_report(log_date, STORE_FILE), json.dumps(data), "application/json")
    return status


def apply(store, layout: Layout, log_date: str) -> list[str]:
    """(Re)write the preview section as the last section of the cluster summaries of the day."""
    text_section = section(store, layout, log_date)
    if not text_section:
        return []
    updated = []
    for name in SUMMARY_FILES:
        key = layout.cluster_report(log_date, name)
        if not store.exists(key):
            continue
        text = store.get_text(key)
        new = strip(text).rstrip() + "\n\n" + text_section.strip() + "\n"
        if new != text:
            store.put_text(key, new, "text/markdown; charset=utf-8")
            updated.append(name)
    if updated:
        logger.info("Notification previews written to %s", ", ".join(updated))
    return updated
