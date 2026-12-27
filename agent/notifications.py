"""Per-environment P0 -> Jira and P1 -> Slack notifications built from the cluster reports.

Input (written by ``report_stage.run`` under ``<prefix>/<day>/cluster/reports/``):

* ``cluster-summary.md`` and/or ``cluster-summary.from-node-reports.md`` (primary source);
* ``manifest.json`` (report URIs, cluster summary source) and ``trend-alerts.json`` (linked);
* the per-node ``report.md`` files listed in the manifest, used only as a fallback when the
  cluster summary contains no P0/P1 item (``notify_source=auto``) or when ``notify_source=node_reports``.

Each channel has three modes, selected per deployment/environment:

==========  ===================================================================================
``off``     nothing is generated
``json``    write an importable file only: ``jira-issues.json`` (Jira REST bulk-create body,
            ``POST /rest/api/2/issue/bulk``) / ``slack-messages.json`` (Slack ``chat.postMessage``
            / incoming-webhook payloads)
``create``  (Jira, opt-in) create the issues through the Jira REST API
``send``    (Slack, opt-in) post the message through an incoming webhook or a bot token (``chat.postMessage``)
==========  ===================================================================================

Defaults: when ``JIRA_MODE`` / ``SLACK_MODE`` is not set, both channels use ``json`` (files only;
nothing is sent and no credential is needed; ``create``/``send`` are opt-in). A channel left
on its default that cannot run (a live mode without its base URL or credentials) is skipped and the reason is
written to ``notifications.json`` under ``not_configured``. ``JIRA_PROJECT_KEY`` is required only for ``create``:
in ``json`` mode the export is written without a ``project`` field when no key is set (add it at import time). A mode set explicitly is validated strictly and fails when its configuration is missing.

De-duplication: every finding gets a stable fingerprint (environment + cluster + issue identity). The
identity is the query shape hash for query findings, the error code/name for a repeating error, and
only then the model-written ``Key``. A Jira issue carries the label ``mldiag-<fingerprint>``; in
``create`` mode a JQL search on the agent's previous tickets (any status) runs before anything is created:
an open ticket gets a "still present" comment every ``JIRA_COMMENT_EVERY_DAYS`` days, a ticket closed as
Ignored is never re-created and is reduced to one sentence in the cluster summary. A ledger in the bucket
(``<prefix>/notifications/<env>/<cluster>/ledger.json``) prevents re-exporting the same issue in ``json``
mode and re-sending the same Slack item for a day. The ledger is deliberately outside the ``<day>/`` folders:
it is state carried from one day to the next (tickets already exported, Ignored resolutions, last comment and
last Slack date), so a per-day copy would start empty every day and de-duplication would stop working.

Credentials (Jira token/PAT, Slack webhook/bot token) never come from ``MONGODB_LOG_DIAG_*`` env vars:
they are read from a dedicated secret (``NOTIFICATION_SECRET_ID``) or a local JSON file
(``NOTIFICATION_CONFIG_FILE``), and only when a ``create``/``send`` mode needs them. Slack can point to its
own secret (``SLACK_SECRET_ID`` / ``SLACK_CONFIG_FILE``), e.g. ``{"token": "xoxb-...", "channel": "C0123"}``;
when set, Slack credentials come only from it and the Jira secret is not read for Slack.

Every Jira issue and Slack message names the Atlas project (group): ``MONGODB_LOG_DIAG_GROUP_NAME``, else
the name resolved from ``GROUP_ID`` through the Atlas API (best effort), else the group id.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from base64 import b64encode
from datetime import date, datetime, timedelta, timezone

from .redaction import redact_text
from .common import Layout, browser_links, browser_url, logger

JIRA_MODES = ("off", "json", "create")
SLACK_MODES = ("off", "json", "send")
DEFAULT_JIRA_MODE, DEFAULT_SLACK_MODE = "json", "json"  # used when the mode is not set
SOURCES = ("auto", "cluster_summary", "node_reports")
PRIORITIES = ("P0", "P1", "P2", "P3")
SECRET_FIELDS = frozenset({"jira_email", "jira_api_token", "jira_pat", "slack_webhook_url", "slack_bot_token"})
# Aliases so NOTIFICATION_SECRET_ID can reference an existing shared secret unchanged, e.g.
# {"site": ..., "email": ..., "api_token": ...} as consumed by jira.configure(site, email, api_token).
SECRET_ALIASES = {"email": "jira_email", "api_token": "jira_api_token"}
# Accepted but not used: the Jira base URL always comes from MONGODB_LOG_DIAG_JIRA_BASE_URL.
SECRET_IGNORED = frozenset({"site"})
# Dedicated Slack secret (SLACK_SECRET_ID / SLACK_CONFIG_FILE), same idea as the Jira aliases above: an
# existing Slack app secret such as {"token": "xoxb-...", "channel": "C0123"} is used unchanged.
SLACK_CREDENTIALS = ("slack_webhook_url", "slack_bot_token")
SLACK_SECRET_FIELDS = frozenset({*SLACK_CREDENTIALS, "slack_channel"})
SLACK_SECRET_ALIASES = {"token": "slack_bot_token", "bot_token": "slack_bot_token",
                        "webhook_url": "slack_webhook_url", "channel": "slack_channel"}
# Accepted but not used (other values a Slack app secret commonly holds).
SLACK_SECRET_IGNORED = frozenset({"workspace", "team_id", "app_id", "signing_secret", "app_token"})
# Actionable hints for the most common chat.postMessage errors.
SLACK_ERROR_HINTS = {
    "not_in_channel": "invite the Slack app to the channel (/invite @app) or add the chat:write.public scope",
    "channel_not_found": "check MONGODB_LOG_DIAG_SLACK_CHANNEL (use the channel ID, e.g. C0123ABC, for private channels)",
    "invalid_auth": "the bot token is invalid or revoked: update slack_bot_token / token in the secret",
    "not_authed": "no token was sent: check slack_bot_token / token in the secret",
    "token_revoked": "the bot token was revoked: reinstall the app and update the secret",
    "missing_scope": "add the chat:write scope to the Slack app and reinstall it",
}
# Keys that NOTIFY_ENV_OVERRIDES may override per environment (never credentials).
OVERRIDABLE = frozenset({
    "jira_mode", "jira_priorities", "jira_project_key", "jira_issue_type", "jira_assignee",
    "jira_assignee_field", "jira_labels", "jira_components", "jira_parent_key", "jira_epic_key",
    "jira_epic_link_field", "jira_priority_map", "jira_extra_fields", "jira_dedupe_scope",
    "jira_comment_on_existing", "jira_comment_every_days", "jira_ignored_resolutions", "jira_max_issues",
    "jira_summary_template", "jira_base_url",
    "jira_deployment", "slack_mode", "slack_priorities", "slack_channel", "slack_mentions",
    "slack_repeat_after_days", "slack_max_findings", "notify_source", "notify_preview_images",
})
SUMMARY_FILE = "cluster-summary.md"
NODE_REPORTS_SUMMARY_FILE = "cluster-summary.from-node-reports.md"
RESULT_FILE = "notifications.json"
JIRA_EXPORT_FILE = "jira-issues.json"
SLACK_EXPORT_FILE = "slack-messages.json"
LABEL_PREFIX = "mldiag-"
AGENT_LABEL = "mongodb-log-diagnostic"  # set on every ticket the agent creates
# Provenance label: tickets opened by the DBA agent. Jira labels cannot contain spaces, so "DBA agent" is
# written "DBA-agent". Not used by the dedupe search (AGENT_LABEL + fingerprint), so older tickets still match.
PROVENANCE_LABEL = "DBA-agent"
IGNORED_MARKER = "<!-- mldiag:jira-ignored -->"  # marks the one-sentence note in the cluster summary
# Keys written by index_health (redundant/unused indexes aggregated across nodes, P2/P3).
INDEX_KEY_PREFIXES = ("redundant-index-", "unused-index-")

# Part of the cluster-summary prompt (report_stage.CLUSTER_PROMPT): the findings table is the body of the
# cluster summary and makes P0/P1 items machine-readable. The parser also accepts headings and bullets.
TABLE_INSTRUCTIONS = (
    "FINDINGS TABLE: after the executive summary include the section `## Prioritized findings` with "
    "exactly one Markdown table with the columns | Priority | Key | Finding | Nodes | Query hash | Evidence | "
    "Impact | Recommended action | Confidence |. One row per independent issue across the cluster: the same issue on "
    "several nodes is one row whose Nodes lists every affected node (never one row per node). Priority is exactly P0, P1, P2 or "
    "P3. Finding is the issue in at most 12 words and Recommended action the proposed action in at most 15 "
    "words, imperative and concrete: what to change and where (index keys and namespace, query, setting, "
    "client application, user/role, driver or server version), never only 'Review', 'Monitor', 'Investigate' "
    "or 'See node report'; every P0, P1 and P2 row needs one. Query hash: for a query finding the log query hash(es) or Query Shape Insights "
    "queryShapeHash it is about, exactly as in the node reports, each in backticks (at most 3); `-` when the "
    "finding is not about a query; their redacted query shapes are appended by the pipeline in the last "
    "appendix, so never write a query shape in the table. Evidence keeps only the key numbers (do not repeat "
    "the query hash there), and for a slow-query finding always the "
    "'Query targeting: ...', 'Storage: ...' and 'CPU: ...' metrics (CPU time human readable) from "
    "priority_decisions evidence_metrics. Key is a short stable kebab-case identifier built only from the issue type and its identifiers "
    "(namespace, query hash, error code/name), for example `collscan-shop.orders-abcdef12` or "
    "`auth-failures-authenticationfailed`; reuse the same Key for the same issue on every day and never "
    "put counts, dates or percentages in it. Cells must not contain line breaks or pipes."
)

_P = re.compile(r"\bP([0-3])\b")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_HEX = re.compile(r"(?<![0-9a-fA-F])(?:[0-9a-fA-F]{64}|[0-9a-fA-F]{8})(?![0-9a-fA-F])")
_TICKED = re.compile(r"`([^`\n]{2,120})`")
_NAMESPACE = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_.$-]*[A-Za-z_$][A-Za-z0-9_.$-]*$")
_CODE = re.compile(r"\b(?:E\d{4,5}|[A-Z][a-z]+(?:[A-Z][a-z]+)+(?:Error|Failed|Key|Exceeded|Timeout|Mismatch))\b")
# Hash quoted in evidence text only counts when it is labelled as a hash (counts are often 8 digits).
_HASH_IN_TEXT = re.compile(r"(?i)hash\W{0,12}([0-9a-f]{64}|[0-9a-f]{8})(?![0-9a-f])")
# Error identity: MongoDB error codes (E11000) and names such as AuthenticationFailed, DuplicateKey,
# NetworkTimeout or WriteConflictError (_CODE, kept for the legacy fingerprint, needs two words + suffix).
_ERROR = re.compile(r"\b(?:E\d{4,5}|[A-Z][a-z]+(?:[A-Z][a-z]+)*(?:Error|Failed|Key|Exceeded|Timeout|Mismatch|Conflict))\b")
_ERROR_ALIASES = {"e11000": "DuplicateKey"}
_CATEGORIES = (
    ("collscan", r"collscan|collection scan|unindexed"), ("in-memory-sort", r"in-memory sort|blocking sort|hassortstage|sort stage"),
    ("scan-ratio", r"examined[- ]to[- ]returned|scan ratio|docs examined|poorly indexed"),
    ("duplicate-key", r"duplicate[- ]key|e11000"), ("auth", r"authenticat|authoriz|unauthori[sz]ed|scram|x\.509"),
    ("index-build", r"index build|createindexes"), ("replication", r"replication|repl lag|oplog|election|rollback|primary step"),
    ("connection", r"connection|pool|socket|network|timeout"), ("tls", r"\btls\b|\bssl\b|certificate"),
    ("cache", r"wiredtiger|cache|eviction|dirty"), ("disk", r"disk|iops|i/o|storage"),
    ("cpu", r"\bcpu\b|steal"), ("memory", r"memory|swap|page fault"), ("latency", r"latency|slow"),
)
_COLUMN_ALIASES = {
    "priority": ("priority", "prio", "severity"), "key": ("key", "issue key", "id"),
    "finding": ("finding", "issue", "title", "problem", "risk"), "nodes": ("nodes", "node", "scope", "hosts"),
    "query_hash": ("query hash", "query hashes", "query shape hash", "queryhash", "hash"),
    "evidence": ("evidence",), "impact": ("impact", "customer impact"),
    "action": ("recommended action", "recommended resolution", "resolution", "action", "owner/action",
               "recommendation", "next step"),
    "confidence": ("confidence",),
}


# --------------------------------------------------------------------------- configuration
def _csv(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    text = str(value).strip()
    if text.startswith("["):
        try:
            return _csv(json.loads(text))
        except ValueError:
            pass
    return [item.strip() for item in text.split(",") if item.strip()]


def _bool(value, default=False) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


DEFAULT_ENVIRONMENT = "production"


def environment_name(config: dict) -> str:
    """``MONGODB_LOG_DIAG_ENVIRONMENT`` (dev, staging, ...); ``production`` when it is not set."""
    env = str(config.get("environment") or os.environ.get("MONGODB_LOG_DIAG_ENVIRONMENT") or DEFAULT_ENVIRONMENT)
    env = env.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", env):
        raise ValueError("MONGODB_LOG_DIAG_ENVIRONMENT must be a short slug such as dev, staging or production")
    return env


def settings(config: dict) -> dict:
    """Resolve the notification settings for this run's environment (overrides applied, validated)."""
    env = environment_name(config)
    cfg = dict(config)
    overrides = config.get("notify_env_overrides") or {}
    if not isinstance(overrides, dict):
        raise ValueError("MONGODB_LOG_DIAG_NOTIFY_ENV_OVERRIDES must be a JSON object keyed by environment")
    for key, value in (overrides.get(env) or {}).items():
        if key not in OVERRIDABLE:
            raise ValueError(f"notify_env_overrides.{env}.{key} is not an overridable notification setting")
        cfg[key] = value
    s = {
        "environment": env,
        "cluster": str(config.get("cluster_name") or "MongoDB cluster"),
        # Atlas project (group): name for humans; resolved from the Atlas API in run() when not set.
        "group": str(config.get("group_name") or "").strip(),
        "group_id": str(config.get("group_id") or "").strip(),
        "source": str(cfg.get("notify_source") or "auto").strip().lower().replace("-", "_"),
        "jira_mode": str(cfg.get("jira_mode") or "").strip().lower() or DEFAULT_JIRA_MODE,
        "slack_mode": str(cfg.get("slack_mode") or "").strip().lower() or DEFAULT_SLACK_MODE,
        "defaulted": {"jira": not str(cfg.get("jira_mode") or "").strip(),
                      "slack": not str(cfg.get("slack_mode") or "").strip()},
        "not_configured": {},
        "jira_priorities": _csv(cfg.get("jira_priorities")) or ["P0"],
        "slack_priorities": _csv(cfg.get("slack_priorities")) or ["P1"],
        "jira": {
            "base_url": str(cfg.get("jira_base_url") or "").rstrip("/"),
            "deployment": str(cfg.get("jira_deployment") or "cloud").strip().lower(),
            "project_key": str(cfg.get("jira_project_key") or "").strip(),
            "issue_type": str(cfg.get("jira_issue_type") or "Bug").strip(),
            "assignee": str(cfg.get("jira_assignee") or "").strip(),
            "assignee_field": str(cfg.get("jira_assignee_field") or "").strip(),
            "labels": _csv(cfg.get("jira_labels")),
            "components": _csv(cfg.get("jira_components")),
            "parent_key": str(cfg.get("jira_parent_key") or "").strip(),
            "epic_key": str(cfg.get("jira_epic_key") or "").strip(),
            "epic_link_field": str(cfg.get("jira_epic_link_field") or "").strip(),
            "priority_map": cfg.get("jira_priority_map") or {"P0": "Highest", "P1": "High", "P2": "Medium", "P3": "Low"},
            "extra_fields": cfg.get("jira_extra_fields") or {},
            "dedupe_scope": str(cfg.get("jira_dedupe_scope") or "open").strip().lower(),
            "comment_on_existing": _bool(cfg.get("jira_comment_on_existing")),
            # Legacy JIRA_COMMENT_ON_EXISTING=true keeps its daily comment; otherwise every N days (0 = never).
            "comment_every_days": 1 if _bool(cfg.get("jira_comment_on_existing"))
            else _int(cfg.get("jira_comment_every_days"), 10),
            "ignored_resolutions": [r.lower() for r in _csv(cfg.get("jira_ignored_resolutions")) or ["Ignored"]],
            "max_issues": _int(cfg.get("jira_max_issues"), 10),
            "summary_template": str(cfg.get("jira_summary_template") or "[{environment}] {cluster}: {finding}"),
        },
        "slack": {
            "channel": str(cfg.get("slack_channel") or "").strip(),
            "mentions": _csv(cfg.get("slack_mentions")),
            "repeat_after_days": _int(cfg.get("slack_repeat_after_days"), 0),
            "max_findings": _int(cfg.get("slack_max_findings"), 10),
        },
        "timeout": _int(config.get("http_timeout_seconds"), 30),
        "preview_images": _bool(cfg.get("notify_preview_images"), True),
        "overridden": sorted((overrides.get(env) or {}).keys()),
    }
    _apply_defaults(s)
    _validate(s)
    return s


PROJECT_KEY_RE = r"[A-Z][A-Z0-9_]{0,19}"


def _notification_source() -> bool:
    return bool(os.environ.get("NOTIFICATION_CONFIG_FILE") or os.environ.get("NOTIFICATION_SECRET_ID"))


def _slack_source() -> bool:
    """A dedicated Slack secret is configured (SLACK_SECRET_ID / SLACK_CONFIG_FILE)."""
    return bool(os.environ.get("SLACK_CONFIG_FILE") or os.environ.get("SLACK_SECRET_ID"))


def _credential_source(channel: str | None = None) -> bool:
    """Jira reads NOTIFICATION_*; Slack reads SLACK_* when set, else NOTIFICATION_* (None: any)."""
    if channel == "jira":
        return _notification_source()
    if channel == "slack":
        return _slack_source() or _notification_source()
    return _notification_source() or _slack_source()


def _skip_default(s: dict, channel: str, reason: str) -> None:
    """Turn a channel that is only on by default off, recording why (never for an explicit mode)."""
    if s["defaulted"][channel] and s[f"{channel}_mode"] != "off":
        s[f"{channel}_mode"] = "off"
        s["not_configured"][channel] = reason


def _apply_defaults(s: dict) -> None:
    """Skip a defaulted channel that cannot run; only live modes need a base URL or credentials."""
    j = s["jira"]
    if s["jira_mode"] == "create":  # json mode needs neither a project key nor a base URL
        if not re.fullmatch(PROJECT_KEY_RE, j["project_key"]):
            _skip_default(s, "jira", "MONGODB_LOG_DIAG_JIRA_PROJECT_KEY is not set")
        elif not j["base_url"].startswith("https://"):
            _skip_default(s, "jira", "MONGODB_LOG_DIAG_JIRA_BASE_URL (https://...) is not set")
    if s["jira_mode"] == "create" and not _credential_source("jira"):
        _skip_default(s, "jira", "no notification secret (NOTIFICATION_SECRET_ID / NOTIFICATION_CONFIG_FILE)")
    if s["slack_mode"] == "send" and not _credential_source("slack"):
        _skip_default(s, "slack", "no Slack secret (SLACK_SECRET_ID / SLACK_CONFIG_FILE) and no notification "
                                  "secret (NOTIFICATION_SECRET_ID / NOTIFICATION_CONFIG_FILE)")


def _skip_without_credentials(s: dict, secrets: dict) -> None:
    """After loading the secret: a defaulted channel whose credential is absent is skipped, not failed."""
    has_jira = bool(secrets.get("jira_pat")) or (bool(secrets.get("jira_email")) and bool(secrets.get("jira_api_token")))
    has_slack = bool(secrets.get("slack_webhook_url")) or bool(secrets.get("slack_bot_token"))
    if s["jira_mode"] == "create" and not has_jira:
        _skip_default(s, "jira", "notification secret has no jira_pat or jira_email + jira_api_token")
    if s["slack_mode"] == "send" and not has_slack:
        where = "Slack secret" if _slack_source() else "notification secret"
        _skip_default(s, "slack", f"{where} has no slack_webhook_url or slack_bot_token (token)")


def _validate(s: dict) -> None:
    if s["jira_mode"] not in JIRA_MODES:
        raise ValueError(f"MONGODB_LOG_DIAG_JIRA_MODE must be one of {'|'.join(JIRA_MODES)}")
    if s["slack_mode"] not in SLACK_MODES:
        raise ValueError(f"MONGODB_LOG_DIAG_SLACK_MODE must be one of {'|'.join(SLACK_MODES)}")
    if s["source"] not in SOURCES:
        raise ValueError(f"MONGODB_LOG_DIAG_NOTIFY_SOURCE must be one of {'|'.join(SOURCES)}")
    for key in ("jira_priorities", "slack_priorities"):
        bad = [p for p in s[key] if p not in PRIORITIES]
        if bad:
            raise ValueError(f"{key} accepts only P0..P3, got {bad}")
    j = s["jira"]
    if s["jira_mode"] != "off":
        if s["jira_mode"] == "create" and not j["project_key"]:
            raise ValueError("MONGODB_LOG_DIAG_JIRA_PROJECT_KEY is required (e.g. OPS) when JIRA_MODE=create")
        if j["project_key"] and not re.fullmatch(PROJECT_KEY_RE, j["project_key"]):
            raise ValueError(f"MONGODB_LOG_DIAG_JIRA_PROJECT_KEY is not a valid Jira project key (e.g. OPS): "
                             f"{j['project_key'][:40]!r}")
        if j["deployment"] not in {"cloud", "datacenter"}:
            raise ValueError("MONGODB_LOG_DIAG_JIRA_DEPLOYMENT must be cloud or datacenter")
        if j["dedupe_scope"] not in {"open", "all"}:
            raise ValueError("MONGODB_LOG_DIAG_JIRA_DEDUPE_SCOPE must be open or all")
        if not isinstance(j["priority_map"], dict) or not isinstance(j["extra_fields"], dict):
            raise ValueError("JIRA_PRIORITY_MAP and JIRA_EXTRA_FIELDS must be JSON objects")
        if j["epic_key"] and not j["epic_link_field"]:
            raise ValueError("MONGODB_LOG_DIAG_JIRA_EPIC_KEY requires JIRA_EPIC_LINK_FIELD (e.g. customfield_10014); "
                             "for team-managed projects use JIRA_PARENT_KEY instead")
        if bad := [lb for lb in j["labels"] if re.search(r"\s", lb)]:
            raise ValueError(f"Jira labels cannot contain spaces: {bad}")
        j["assignee_field_explicit"] = bool(j["assignee_field"])
        j["assignee_field"] = j["assignee_field"] or ("accountId" if j["deployment"] == "cloud" else "name")
        if j["assignee_field"] not in {"accountId", "name"}:
            raise ValueError("MONGODB_LOG_DIAG_JIRA_ASSIGNEE_FIELD must be accountId (Cloud) or name (Data Center)")
    if s["jira_mode"] == "create" and not j["base_url"].startswith("https://"):
        raise ValueError("MONGODB_LOG_DIAG_JIRA_BASE_URL (https://...) is required when JIRA_MODE=create")


def enabled(config: dict) -> bool:
    try:
        s = settings(config)
    except ValueError:
        return True  # surface the configuration error in the notify step
    return s["jira_mode"] != "off" or s["slack_mode"] != "off"


def _apply_secret_aliases(raw: dict, aliases: dict | None = None, ignored: frozenset | None = None,
                          what: str = "Notification secret") -> dict:
    """Map alias keys (email/api_token, or token/channel for Slack) to canonical names; drop ignored keys."""
    aliases = SECRET_ALIASES if aliases is None else aliases
    ignored = SECRET_IGNORED if ignored is None else ignored
    out: dict = {}
    for key, value in raw.items():
        if key in ignored:
            continue
        canonical = aliases.get(key, key)
        if canonical in out and out[canonical] != value:
            raise ValueError(f"{what} sets {canonical} twice (canonical name and alias) "
                             "with different values")
        out[canonical] = value
    return out


def _read_secret(path_env: str, id_env: str, config: dict, cloud: str | None, what: str) -> dict | None:
    """JSON object from a local file (``path_env``) or a cloud secret (``id_env``); None when neither is set."""
    path = os.environ.get(path_env)
    secret_id = os.environ.get(id_env)
    if path:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    elif secret_id:
        from . import skills
        cloud = cloud or config.get("cloud")
        if cloud == "aws":
            raw = skills.aws_storage().load_secret(secret_id)
        elif cloud == "gcp":
            raw = skills.gcp_storage().load_secret(secret_id)
        else:
            raise RuntimeError(f"local cloud requires {path_env}")
    else:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"{what} must be a JSON object")
    return raw


def _clean(raw: dict) -> dict:
    return {k: v.strip() for k, v in raw.items() if isinstance(v, str) and v.strip()}


def load_slack_secret(config: dict, cloud: str | None = None) -> dict | None:
    """Slack-only secret (``SLACK_SECRET_ID`` / ``SLACK_CONFIG_FILE``); None when not configured.

    Accepted keys: ``slack_bot_token`` (alias ``token``/``bot_token``), ``slack_webhook_url`` (alias
    ``webhook_url``) and ``slack_channel`` (alias ``channel``, used only when ``MONGODB_LOG_DIAG_SLACK_CHANNEL``
    is not set)."""
    raw = _read_secret("SLACK_CONFIG_FILE", "SLACK_SECRET_ID", config, cloud, "Slack secret")
    if raw is None:
        return None
    raw = _apply_secret_aliases(raw, SLACK_SECRET_ALIASES, SLACK_SECRET_IGNORED, "Slack secret")
    if unexpected := set(raw) - SLACK_SECRET_FIELDS:
        raise ValueError("Slack secret may contain only " + ", ".join(sorted(SLACK_SECRET_FIELDS)) +
                         " (aliases: " + ", ".join(sorted(SLACK_SECRET_ALIASES)) + f"); unexpected: {sorted(unexpected)}")
    return _clean(raw)


def load_secrets(config: dict, cloud: str | None = None, jira: bool = True, slack: bool = True) -> dict:
    """Notification credentials only; separate from the Atlas secret (which holds Atlas keys only).

    Jira credentials always come from ``NOTIFICATION_SECRET_ID`` / ``NOTIFICATION_CONFIG_FILE``. Slack
    credentials come from ``SLACK_SECRET_ID`` / ``SLACK_CONFIG_FILE`` when one is set (the Slack keys of the
    notification secret are then ignored), else from the notification secret. ``jira`` / ``slack`` say
    which channels need credentials, so a Slack-only run never reads the Jira secret when Slack has its own."""
    dedicated = _slack_source()
    out: dict = {}
    if jira or (slack and not dedicated):
        raw = _read_secret("NOTIFICATION_CONFIG_FILE", "NOTIFICATION_SECRET_ID", config, cloud,
                           "Notification secret")
        if raw is not None:
            raw = _apply_secret_aliases(raw)
            if unexpected := set(raw) - SECRET_FIELDS:
                raise ValueError("Notification secret may contain only " + ", ".join(sorted(SECRET_FIELDS)) +
                                 f"; unexpected: {sorted(unexpected)}")
            out = {k: v for k, v in raw.items() if isinstance(v, str) and v.strip()}
    if slack and dedicated:
        shadowed = [k for k in SLACK_CREDENTIALS if k in out]
        if shadowed:
            logger.info("Slack credentials come from SLACK_SECRET_ID/SLACK_CONFIG_FILE; %s of the notification "
                        "secret ignored", ",".join(shadowed))
        for key in SLACK_CREDENTIALS:
            out.pop(key, None)
        out.update(load_slack_secret(config, cloud) or {})
    return out


# --------------------------------------------------------------------------- Atlas project (group)
_GROUP_NAMES: dict[str, str] = {}


def resolve_group(s: dict, config: dict) -> None:
    """Fill ``s["group"]`` (Atlas project name) when not configured: Atlas API ``GET /groups/{id}``.

    Best effort and cached per process; needs ``atlas_api`` mode credentials. On failure the messages
    show the group id instead, and nothing fails."""
    gid = s.get("group_id") or ""
    if s.get("group") or not gid:
        return
    if gid in _GROUP_NAMES:
        s["group"] = _GROUP_NAMES[gid]
        return
    if not (config.get("atlas_public_key") and config.get("atlas_private_key")):
        return
    try:
        from urllib.parse import quote
        from . import skills
        client = skills.atlas_logs().AtlasClient({"api_version": "2023-01-01", **config,
                                                  "max_retries": 1})
        name = (client.get_json(f"/groups/{quote(gid, safe='')}") or {}).get("name")
        if isinstance(name, str) and name.strip():
            _GROUP_NAMES[gid] = s["group"] = name.strip()
    except Exception as exc:  # the id is shown instead
        logger.warning("Atlas project name unavailable for the notifications error_type=%s", type(exc).__name__)


def group_label(s: dict, with_id: bool = False) -> str:
    """``name``, ``name (id)`` with ``with_id``, or the id alone when the name is unknown ("" when neither)."""
    name, gid = s.get("group") or "", s.get("group_id") or ""
    if name and gid and with_id and name != gid:
        return f"{name} ({gid})"
    return name or gid


# --------------------------------------------------------------------------- parsing
def _cells(line: str) -> list[str]:
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|"):
        text = text[:-1]
    return [c.strip() for c in re.split(r"(?<!\\)\|", text)]


def _column_map(header: list[str]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for idx, raw in enumerate(header):
        name = re.sub(r"[*_`]", "", raw).strip().lower()
        for field, aliases in _COLUMN_ALIASES.items():
            if field not in mapping and name in aliases:
                mapping[field] = idx
    return mapping


def _plain(text: str, limit: int = 1500) -> str:
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text or "")
    text = re.sub(r"\s?\[[⁰¹²³⁴⁵⁶⁷⁸⁹]+\]\([^)]*\)", "", text)  # node-report reference links (summary_links)
    text = re.sub(r"<br\s*/?>", "; ", text, flags=re.I)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def parse_findings(markdown: str, origin: str, node: str | None = None) -> list[dict]:
    """Extract prioritized findings from Markdown tables, ``P0``-headings, or ``P0`` bullets."""
    lines = (markdown or "").splitlines()
    findings: list[dict] = []
    seen_rows: set[int] = set()
    i = 0
    while i < len(lines) - 1:
        if "|" in lines[i] and _TABLE_SEP.match(lines[i + 1]):
            cols = _column_map(_cells(lines[i]))
            j = i + 2
            rows = []
            while j < len(lines) and "|" in lines[j] and lines[j].strip():
                if "priority" in cols and "finding" in cols:
                    cells = _cells(lines[j])
                    get = lambda f: cells[cols[f]] if f in cols and cols[f] < len(cells) else ""  # noqa: E731
                    m = _P.search(get("priority"))
                    if m and _plain(get("finding")):
                        rows.append(_finding(f"P{m.group(1)}", get("finding"), origin, node,
                                             key=get("key"), nodes=get("nodes"), evidence=get("evidence"),
                                             query_hash=get("query_hash"),
                                             impact=get("impact"), action=get("action"),
                                             confidence=get("confidence"), lines=(j, j + 1)))
                    seen_rows.add(j)
                j += 1
            for row in rows:
                row["table"] = (i, j)
            findings.extend(rows)
            i = j
            continue
        i += 1
    if findings:
        return findings
    # Fallback: "### P0 — Title" sections or "- **P0** Title: text" bullets.
    current = None
    for idx, line in enumerate(lines):
        h = _HEADING.match(line)
        if h:
            if current is not None:
                current["lines"] = (current["lines"][0], idx)
            m = _P.search(h.group(2))
            if m and len(h.group(1)) >= 2:
                title = _P.sub("", h.group(2), count=1).strip(" -—:·|*")
                current = _finding(f"P{m.group(1)}", title or h.group(2), origin, node, lines=(idx, len(lines)))
                findings.append(current)
            else:
                current = None
            continue
        bullet = re.match(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$", line)
        if bullet and current is None:
            m = re.match(r"^\W*P([0-3])\b\W*(.*)$", bullet.group(1))
            if m and m.group(2).strip():
                title, _, rest = m.group(2).partition(":")
                findings.append(_finding(f"P{m.group(1)}", title, origin, node, evidence=rest, lines=(idx, idx + 1)))
            continue
        if current is not None and line.strip():
            current["evidence"] = _plain((current["evidence"] + " " + line).strip())
    return findings


# Slow-query metrics appended by priority_rules.annotate_slow_metrics (rule slow_query_metrics).
def slow_query_metrics(evidence: str) -> dict[str, str]:
    """{'Query targeting': ..., 'Storage': ..., 'CPU': ..., 'Read preference': ...} found in an Evidence cell (first of each)."""
    found: dict[str, str] = {}
    for m in re.finditer(r"\b(Query targeting|Storage|CPU|Read preference):\s*", evidence or ""):
        label = m.group(1)
        if label in found:
            continue
        rest = evidence[m.end():]
        stop = re.search(r";\s*(?=(?:Query targeting|Storage|CPU|Read preference):)|\s*\[rule:|\s*\|", rest)
        value = (rest[:stop.start()] if stop else rest).strip(" ;")
        if value:
            found[label] = value
    return found


def _evidence(evidence: str, limit: int = 1500) -> str:
    """Plain evidence; when it is cut, the slow-query metrics are kept at the end."""
    text = _plain(evidence, 100_000)
    if len(text) <= limit:
        return text
    metrics = slow_query_metrics(text)
    if not metrics:
        return text[:limit]
    tail = "; ".join(f"{k}: {v}" for k, v in metrics.items())[:limit // 2]
    return text[:max(0, limit - len(tail) - 6)].rstrip() + " … " + tail


def _finding(priority, finding, origin, node, key="", nodes="", evidence="", impact="", action="", confidence="",
             lines=None, query_hash=""):
    item = {"priority": priority, "finding": _plain(finding, 300), "key": _plain(key, 120),
            "query_hash": ", ".join(_hashes(query_hash)).upper(),
            "nodes": _plain(nodes, 300) or (node or ""), "evidence": _evidence(evidence), "impact": _plain(impact),
            "action": _plain(action), "confidence": _plain(confidence, 40), "origin": origin}
    if lines is not None:
        item["lines"] = lines  # source line span [start, end), used to rewrite the cluster summary
    return item


def _hashes(text: str, labelled_only: bool = False) -> list[str]:
    if labelled_only:
        found = _HASH_IN_TEXT.findall(text or "")
    else:  # an 8-digit number is a count, not a hash, unless it is labelled as a hash
        found = [h for h in _HEX.findall(text or "") if not h.isdigit()] + _HASH_IN_TEXT.findall(text or "")
    return sorted({h.lower() for h in found})


def query_hashes(item: dict, limit: int = 3) -> list[str]:
    """Query hashes a finding is about, upper case, in column order (Query hash, Key, Finding, labelled Evidence).

    Empty for a finding that is not about a query (no hash) and for index-health rows.
    """
    if str(item.get("key", "")).lower().startswith(INDEX_KEY_PREFIXES):
        return []
    for text, labelled_only in ((item.get("query_hash", ""), False), (item.get("key", ""), False),
                                (item.get("finding", ""), False), (item.get("evidence", ""), True)):
        found = _HASH_IN_TEXT.findall(text or "") if labelled_only else \
            [h for h in _HEX.findall(text or "") if not h.isdigit()]
        if found:
            return list(dict.fromkeys(h.upper() for h in found))[:limit]
    return []


def issue_identity(item: dict) -> tuple[str, str]:
    """``(kind, value)`` used to recognise the same issue on another day.

    Query findings are identified by their query shape hash and repeating errors by the error itself, so a
    reworded ``Key`` or title does not create a second ticket. The ``Key`` (then anchors/text) is the
    fallback when neither is present. Index-health rows (``redundant-index-*`` / ``unused-index-*`` keys) keep
    their key, so a P3 -> P2 escalation of the same index stays on the same ticket.
    """
    if str(item.get("key", "")).lower().startswith(INDEX_KEY_PREFIXES):
        return "index", item["key"]
    # The Query hash column comes after the Key, so tickets keyed on a hash in their Key keep their identity.
    for text, labelled_only in ((item.get("key", ""), False), (item.get("query_hash", ""), False),
                                (item.get("finding", ""), False), (item.get("evidence", ""), True)):
        if hashes := _hashes(text, labelled_only):
            return "query shape", ",".join(hashes)
    for field in ("key", "finding", "evidence"):
        codes = {_ERROR_ALIASES.get(c.lower(), c) for c in _ERROR.findall(item.get(field, ""))}
        if codes:
            return "error", ",".join(sorted(codes))
    return "issue", item.get("key") or item.get("finding", "")[:120]


def fingerprint(item: dict, environment: str, cluster: str) -> str:
    """Stable identity of an issue for one environment/cluster (priority, counts and dates excluded)."""
    kind, value = issue_identity(item)
    if kind == "query shape":
        identity = "queryshape:" + value
    elif kind == "error":
        identity = "error:" + value.lower()
    else:  # same identity as before the hash/error rule, so existing tickets keep their label
        return legacy_fingerprint(item, environment, cluster)
    raw = f"{environment}|{cluster.lower()}|{identity}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def legacy_fingerprint(item: dict, environment: str, cluster: str) -> str:
    """Fingerprint used before query-hash/error identities; still searched so old tickets are found."""
    if item.get("key"):
        identity = "key:" + re.sub(r"[^a-z0-9.$_-]+", "-", item["key"].lower()).strip("-")
    else:
        text = " ".join(item.get(k, "") for k in ("finding", "evidence"))
        anchors = {h.lower() for h in _HEX.findall(text)}
        anchors |= {t for t in _TICKED.findall(text) if _NAMESPACE.match(t)}
        anchors |= set(_CODE.findall(text))
        low = item.get("finding", "").lower()
        category = next((name for name, rx in _CATEGORIES if re.search(rx, low)), "other")
        if anchors:
            identity = f"anchors:{category}:" + ",".join(sorted(anchors))
        else:
            words = re.sub(r"[^a-z ]+", " ", low)
            words = " ".join(w for w in words.split() if len(w) > 2)
            identity = f"text:{category}:{words}"
    raw = f"{environment}|{cluster.lower()}|{identity}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def collect_findings(store, layout: Layout, log_date: str, s: dict) -> tuple[list[dict], list[str]]:
    """Findings for this run and the files they came from (cluster summary first, node reports fallback)."""
    manifest = _read_json(store, layout.cluster_report(log_date, "manifest.json")) or {}
    summary_source = str(manifest.get("cluster_summary_source") or "extract")
    order = [NODE_REPORTS_SUMMARY_FILE, SUMMARY_FILE] if summary_source == "node_reports" else \
        [SUMMARY_FILE, NODE_REPORTS_SUMMARY_FILE]
    findings, used = [], []
    summary_text = ""
    if s["source"] in ("auto", "cluster_summary"):
        for name in order:
            key = layout.cluster_report(log_date, name)
            if store.exists(key):
                from . import notification_previews
                summary_text = notification_previews.strip(store.get_text(key))
                found = parse_findings(summary_text, name)
                if found:
                    findings, used = found, [name]
                    break
    # Rows added by index_health alone do not replace the node-report fallback of an empty summary.
    index_only = bool(findings) and all(f["key"].lower().startswith(INDEX_KEY_PREFIXES) for f in findings)
    if (not findings or index_only) and s["source"] in ("auto", "node_reports"):
        for report in manifest.get("reports") or []:
            node, log = report.get("node"), report.get("log_name")
            if not node or not log:
                continue
            key = layout.report(log_date, node, log, "report.md")
            if store.exists(key):
                found = parse_findings(store.get_text(key), f"{node}/{log}/report.md", node=node)
                if found:
                    findings.extend(found)
                    used.append(f"{node}/{log}/report.md")
    # Merge the same issue seen on several nodes; keep the highest priority.
    merged: dict[str, dict] = {}
    for item in findings:
        item["fingerprint"] = fingerprint(item, s["environment"], s["cluster"])
        item["legacy_fingerprint"] = legacy_fingerprint(item, s["environment"], s["cluster"])
        item["identity"] = "{} {}".format(*issue_identity(item))[:160]
        prev = merged.get(item["fingerprint"])
        if prev is None:
            merged[item["fingerprint"]] = item
            continue
        if PRIORITIES.index(item["priority"]) < PRIORITIES.index(prev["priority"]):
            item["nodes"] = ", ".join(x for x in (item["nodes"], prev["nodes"]) if x)
            merged[item["fingerprint"]] = item
        elif item["nodes"] and item["nodes"] not in prev["nodes"]:
            prev["nodes"] = ", ".join(x for x in (prev["nodes"], item["nodes"]) if x)
    items = list(merged.values())
    _attach_query_shapes(items, store, layout, log_date, manifest, summary_text)
    if used and not used[0].endswith("report.md"):  # P3 rows shown as a count in the cluster summary
        from . import summary_findings
        hidden = summary_findings.hidden_count(summary_text)
        if hidden:
            return Findings(items, {"P3": hidden}), used
    return items, used


class Findings(list):
    """Findings of a run, plus the findings counted but not listed in the cluster summary (``hidden``:
    priority -> count, e.g. the P3 count line). The Slack counts include them."""

    def __init__(self, items=(), hidden: dict | None = None):
        super().__init__(items)
        self.hidden = dict(hidden or {})


def _attach_query_shapes(items: list[dict], store, layout: Layout, log_date: str, manifest: dict,
                         summary_text: str) -> None:
    """``item["query_shapes"]``: redacted forms of the query hashes a finding cites (Jira description).

    From the ``Query shapes of the findings`` section of the cluster summary, completed by APPENDIX 3 of the
    node reports of the manifest (read only when a query finding still has no shape). Never raises."""
    from . import query_shapes
    try:
        wanted = [i for i in items if i.get("identity", "").startswith("query shape")]
        if not wanted:
            return
        shapes = query_shapes.parse(summary_text)
        if any(not query_shapes.for_item(i, shapes) for i in wanted):
            reports = []
            for report in manifest.get("reports") or []:
                node, log = report.get("node"), report.get("log_name")
                key = layout.report(log_date, node, log, "report.md") if node and log else None
                if key and store.exists(key):
                    reports.append({"node": node, "report_md": store.get_text(key)})
            shapes = {**query_shapes.collect(reports), **shapes}
        for item in wanted:
            item["query_shapes"] = query_shapes.for_item(item, shapes)
        logger.info("Notification query shapes: %d of %d query findings resolved",
                    sum(bool(i["query_shapes"]) for i in wanted), len(wanted))
    except Exception as exc:  # noqa: BLE001 - optional detail of the ticket
        logger.warning("Notification query shapes skipped error_type=%s", type(exc).__name__)


# --------------------------------------------------------------------------- storage helpers
def _read_json(store, key):
    if not store.exists(key):
        return None
    try:
        return json.loads(store.get_text(key))
    except ValueError:
        return None


def needs_run(config: dict, store, layout: Layout, log_date: str) -> str | None:
    """Why the stored ``notifications.json`` of the day is out of date (``None``: up to date).

    Re-run when it is missing, unreadable or failed, or when it was produced with other settings
    (e.g. Jira skipped by an older version for a missing ``JIRA_PROJECT_KEY``, now exported in json mode).
    """
    stored = _read_json(store, layout.cluster_report(log_date, RESULT_FILE))
    if not isinstance(stored, dict):
        return "missing"
    if stored.get("status") == "failed":
        return "failed"
    try:
        s = settings(config)
    except ValueError:
        return "configuration error"
    for key in ("environment", "jira_mode", "slack_mode"):
        if stored.get(key) != s[key]:
            return f"{key} changed ({stored.get(key)} -> {s[key]})"
    return None


def ledger_key(layout: Layout, s: dict) -> str:
    """Cross-day de-duplication state, intentionally NOT under ``<day>/cluster/reports/``.

    It must survive from one day to the next (exported/ignored tickets, last comment, last Slack date):
    a per-day ledger would be empty every morning and every issue would be re-exported/re-sent."""
    cluster = re.sub(r"[^a-z0-9_-]+", "-", s["cluster"].lower()).strip("-") or "cluster"
    return f"{layout.prefix}/notifications/{s['environment']}/{cluster}/ledger.json"


# --------------------------------------------------------------------------- HTTP
def _http(method: str, url: str, headers: dict, body=None, timeout: int = 30) -> tuple[int, dict | str]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Accept": "application/json", **headers,
                                          **({"Content-Type": "application/json"} if data else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - https enforced by config
            text = resp.read().decode("utf-8", "replace")
            status = resp.status
    except urllib.error.HTTPError as err:
        text, status = err.read().decode("utf-8", "replace"), err.code
    try:
        return status, json.loads(text) if text.strip().startswith(("{", "[")) else text
    except ValueError:
        return status, text


# --------------------------------------------------------------------------- Jira
def _jira_description(item: dict, s: dict, log_date: str, links: dict) -> str:
    rows = [("Priority", item["priority"]), ("Environment", s["environment"]),
            ("Atlas project (group)", group_label(s, with_id=True)), ("Cluster", s["cluster"]),
            ("Log day (UTC)", log_date), ("Nodes", item["nodes"] or "see report"),
            ("Query hash", item.get("query_hash", "")), ("Evidence", item["evidence"]), ("Impact", item["impact"]),
            ("Recommended action", item["action"]), ("Confidence", item["confidence"])]
    text = "\n".join(f"*{k}:* {v}" for k, v in rows if v)
    from . import query_shapes
    shape_text = query_shapes.jira_markup(item.get("query_shapes") or [])
    if shape_text:
        text += "\n\n" + shape_text
    # High resource usage: probable cause of every episode; Reports: the documents themselves (PDF when
    # generated, else Markdown), each opened at the section of the finding - never a directory.
    from . import jira_documents
    text += jira_documents.description_sections(item, links, _jira_ref)
    text += (f"\n\n----\nGenerated by the MongoDB log diagnostic pipeline from {item['origin']}. "
             "Index or configuration changes are candidates: validate with explain(\"executionStats\") and the "
             f"current index inventory before applying. Fingerprint: {item['fingerprint']}")
    return browser_links(text)[:30000]


def _is_web_url(value) -> bool:
    return isinstance(value, str) and value.startswith(("https://", "http://"))


def _jira_ref(label: str, uri: str) -> str:
    """Jira wiki link for a web URL (gs:// rewritten by ``browser_url``), monospace otherwise."""
    url = browser_url(uri)
    return f"[{label}|{url}]" if _is_web_url(url) else f"{label}: {{{{{url}}}}}"


def _slack_ref(label: str, uri: str) -> str:
    """Clickable Slack mrkdwn link for a web URL (gs:// rewritten by ``browser_url``), code otherwise."""
    url = browser_url(uri)
    return f"<{_esc(url)}|{_esc(label)}>" if _is_web_url(url) else f"{label}: `{_esc(url)}`"


def jira_fields(item: dict, s: dict, log_date: str, links: dict) -> dict:
    j = s["jira"]
    finding = item["finding"]
    try:
        summary = j["summary_template"].format(environment=s["environment"].upper(), cluster=s["cluster"],
                                               finding=finding, priority=item["priority"], date=log_date,
                                               group=group_label(s) or "-")
    except (KeyError, IndexError, ValueError):
        summary = f"[{s['environment'].upper()}] {s['cluster']}: {finding}"
    labels = list(dict.fromkeys([*j["labels"], AGENT_LABEL, PROVENANCE_LABEL, f"{LABEL_PREFIX}env-{s['environment']}",
                                 LABEL_PREFIX + item["fingerprint"]]))
    fields = {"issuetype": {"name": j["issue_type"]},
              "summary": re.sub(r"\s+", " ", summary)[:250],
              "description": _jira_description(item, s, log_date, links), "labels": labels}
    if j["project_key"]:  # optional in json mode: the importer chooses the project
        fields = {"project": {"key": j["project_key"]}, **fields}
    if name := (j["priority_map"] or {}).get(item["priority"]):
        fields["priority"] = {"name": str(name)}
    if assignee := jira_assignee(j):
        fields["assignee"] = assignee
    if j["components"]:
        fields["components"] = [{"name": c} for c in j["components"]]
    if j["parent_key"]:
        fields["parent"] = {"key": j["parent_key"]}
    if j["epic_key"]:
        fields[j["epic_link_field"]] = j["epic_key"]
    for key, value in j["extra_fields"].items():
        fields.setdefault(key, value)
    return fields


# --------------------------------------------------------------------------- Jira assignee
# Cloud accountId: legacy 24 hex, or "<number>:<uuid>" (e.g. 712020:1b2c...). Anything else in JIRA_ASSIGNEE
# (the name Jira shows, an email) is looked up with the Jira user search API.
_ACCOUNT_ID = re.compile(r"^(?:[0-9a-fA-F]{24}|\d+:[0-9a-fA-F-]{36})$")


def assignee_needs_lookup(j: dict) -> bool:
    """True when ``JIRA_ASSIGNEE`` is a display name / email to resolve (not an accountId / username)."""
    value = j.get("assignee") or ""
    if not value or j.get("assignee_field_explicit"):
        return False  # JIRA_ASSIGNEE_FIELD set: the value is used as is (previous behaviour)
    if j.get("deployment", "cloud") == "cloud":
        return not _ACCOUNT_ID.match(value)
    return bool(re.search(r"[\s@]", value))  # Data Center: a username has no space and no @


def jira_assignee(j: dict) -> dict | None:
    """``fields.assignee`` of the issues: the resolved user, or the configured id; None when unresolved."""
    if not j.get("assignee"):
        return None
    if resolved := j.get("assignee_resolved"):
        return {resolved["field"]: resolved["id"]}
    if assignee_needs_lookup(j):
        return None  # a display name is never sent as an id: Jira would reject the whole issue
    return {j["assignee_field"]: j["assignee"]}


def _pick_user(users: list, value: str, cloud: bool) -> tuple[dict | None, str]:
    """Exact (case-insensitive) display name / email / username match among active users, else the only one."""
    users = [u for u in users if isinstance(u, dict) and u.get("active", True)
             and (u.get("accountId") if cloud else u.get("name"))
             and u.get("accountType", "atlassian") in ("atlassian", None)]
    want = value.strip().casefold()
    exact = [u for u in users if want in {str(u.get(k) or "").strip().casefold()
                                          for k in ("displayName", "emailAddress", "name")} - {""}]
    if len(exact) == 1 or (len(exact) > 1 and len({u.get("accountId") or u.get("name") for u in exact}) == 1):
        return exact[0], "exact"
    if len(exact) > 1:
        names = ", ".join(sorted({f"{u.get('displayName')} <{u.get('emailAddress') or u.get('name') or '?'}>"
                                  for u in exact})[:5])
        return None, f"{len(exact)} users named {value!r}: {names}; use the email or the accountId"
    if len(users) == 1:
        return users[0], "only match"
    if users:
        names = ", ".join(sorted({str(u.get("displayName")) for u in users})[:5])
        return None, f"no exact match for {value!r} among {len(users)} users ({names}); use the exact name or email"
    return None, f"no active Jira user matches {value!r}"


_USER_CACHE: dict[tuple, dict] = {}


def resolve_assignee(s: dict, secrets: dict, http=None, ledger: dict | None = None) -> dict:
    """Resolve ``JIRA_ASSIGNEE`` given as the name shown in Jira (or an email) to the Cloud ``accountId`` /
    Data Center username; sets ``s["jira"]["assignee_resolved"]``. Returns the ``assignee`` block of the
    Jira result (``{"configured", "status", ...}``); never raises.

    Order: process cache, ledger (``ledger.jira_users``, so ``json`` runs reuse a lookup of an earlier run),
    then the user search API (needs the Jira credentials and ``JIRA_BASE_URL``). An unresolved name leaves the
    issues unassigned (logged), it never blocks their creation."""
    j = s["jira"]
    value = j.get("assignee") or ""
    if not assignee_needs_lookup(j):
        return {"configured": value, "status": "id" if value else "none"}
    key = (j.get("base_url") or "", j.get("deployment"), value.casefold())
    field = "accountId" if j.get("deployment", "cloud") == "cloud" else "name"
    users = ledger.setdefault("jira_users", {}) if ledger is not None else {}
    cached = _USER_CACHE.get(key) or users.get(value.casefold())
    if cached and cached.get("field") == field and cached.get("base_url", "") == (j.get("base_url") or ""):
        j["assignee_resolved"] = cached
        return {"configured": value, "status": "resolved", "display_name": cached.get("display_name"),
                "source": "cache"}
    has_creds = bool(secrets.get("jira_pat")) or bool(secrets.get("jira_email") and secrets.get("jira_api_token"))
    if not (has_creds and (j.get("base_url") or "").startswith("https://")):
        reason = ("JIRA_ASSIGNEE is a name: resolving it needs JIRA_BASE_URL and the Jira credentials of the "
                  "notification secret (or a previous create run); issues are left unassigned")
        logger.warning("Jira assignee not resolved assignee=%r reason=%s", value, reason)
        return {"configured": value, "status": "unresolved", "reason": reason}
    try:
        found, how = JiraClient(s, secrets, http).find_user(value, j.get("project_key") or "")
    except Exception as exc:  # noqa: BLE001 - assignee is optional
        found, how = None, f"user search failed: {str(exc)[:200]}"
    if not found:
        logger.warning("Jira assignee not resolved assignee=%r reason=%s", value, how)
        return {"configured": value, "status": "unresolved", "reason": how + "; issues are left unassigned"}
    resolved = {"field": field, "id": found.get("accountId") if field == "accountId" else found.get("name"),
                "display_name": str(found.get("displayName") or value), "base_url": j.get("base_url") or ""}
    _USER_CACHE[key] = resolved
    if ledger is not None:
        users[value.casefold()] = resolved
    j["assignee_resolved"] = resolved
    logger.info("Jira assignee resolved assignee=%r display_name=%r field=%s match=%s", value,
                resolved["display_name"], field, how)
    return {"configured": value, "status": "resolved", "display_name": resolved["display_name"], "source": "jira"}


def _preview_fields(fields: dict, j: dict) -> dict:
    """Issue fields for the preview image: the assignee shown by name (first value read by the renderer)."""
    resolved = j.get("assignee_resolved")
    if not (resolved and fields.get("assignee")):
        if j.get("assignee") and not fields.get("assignee"):
            return {**fields, "assignee": {"displayName": f"{j['assignee']} (not resolved)"}}
        return fields
    return {**fields, "assignee": {"displayName": resolved["display_name"], **fields["assignee"]}}


class JiraClient:
    def __init__(self, s: dict, secrets: dict, http=None):
        self.base = s["jira"]["base_url"]
        self.cloud = s["jira"]["deployment"] == "cloud"
        self.timeout = s["timeout"]
        self.http = http or _http
        if secrets.get("jira_pat"):
            self.headers = {"Authorization": "Bearer " + secrets["jira_pat"]}
        elif secrets.get("jira_email") and secrets.get("jira_api_token"):
            token = b64encode(f"{secrets['jira_email']}:{secrets['jira_api_token']}".encode()).decode()
            self.headers = {"Authorization": "Basic " + token}
        else:
            raise RuntimeError("JIRA_MODE=create needs jira_email+jira_api_token (Cloud) or jira_pat (Data Center) "
                               "in the notification secret")

    def _search(self, jql: str, max_results: int) -> list[dict]:
        query = urllib.parse.urlencode({"jql": jql, "maxResults": max_results,
                                        "fields": "status,resolution,created"})
        paths = (["/rest/api/3/search/jql", "/rest/api/2/search"] if self.cloud else ["/rest/api/2/search"])
        for path in paths:
            status, body = self.http("GET", f"{self.base}{path}?{query}", self.headers, None, self.timeout)
            if status in (404, 410) and path != paths[-1]:
                continue
            if status != 200 or not isinstance(body, dict):
                raise RuntimeError(f"Jira search failed status={status}")
            return [_issue_state(i) for i in body.get("issues") or [] if isinstance(i, dict) and i.get("key")]
        return []

    def find(self, project: str, fingerprints: list[str]) -> dict | None:
        """Most recent ticket the agent created for this issue, whatever its status (open, done, ignored)."""
        labels = ", ".join(f'"{LABEL_PREFIX}{fp}"' for fp in dict.fromkeys(f for f in fingerprints if f))
        jql = (f'project = "{project}" AND labels = "{AGENT_LABEL}" AND labels in ({labels}) '
               "ORDER BY created DESC")
        issues = self._search(jql, 1)
        return issues[0] if issues else None

    def states(self, keys: list[str]) -> dict[str, dict]:
        """Current status/resolution of known tickets (used to refresh the ledger before the summary)."""
        keys = [k for k in dict.fromkeys(keys) if re.fullmatch(r"[A-Z][A-Z0-9_]*-\d+", k or "")][:100]
        if not keys:
            return {}
        return {i["key"]: i for i in self._search(f"key in ({', '.join(keys)})", len(keys))}

    def find_user(self, value: str, project: str = "") -> tuple[dict | None, str]:
        """User whose display name / email (Data Center: also username) is ``value``; ``(user, how)``.

        Assignable users of the project first (only they can be assignees), then all users."""
        api = "/rest/api/3" if self.cloud else "/rest/api/2"
        term = {"query": value} if self.cloud else {"username": value}
        paths = ([f"{api}/user/assignable/search?" + urllib.parse.urlencode({"project": project, **term,
                                                                              "maxResults": 50})] if project else [])
        paths.append(f"{api}/user/search?" + urllib.parse.urlencode({**term, "maxResults": 50}))
        reason = f"no active Jira user matches {value!r}"
        for path in paths:
            status, body = self.http("GET", f"{self.base}{path}", self.headers, None, self.timeout)
            if status != 200 or not isinstance(body, list):
                reason = f"Jira user search failed status={status}"
                continue
            user, reason = _pick_user(body, value, self.cloud)
            if user or "users named" in reason:
                return user, reason
        return None, reason

    def create(self, fields: dict) -> str:
        status, body = self.http("POST", f"{self.base}/rest/api/2/issue", self.headers, {"fields": fields}, self.timeout)
        if status not in (200, 201) or not isinstance(body, dict) or not body.get("key"):
            detail = json.dumps(body)[:500] if isinstance(body, dict) else str(body)[:300]
            raise RuntimeError(f"Jira create failed status={status} detail={detail}")
        return body["key"]

    def comment(self, key: str, text: str) -> None:
        status, _ = self.http("POST", f"{self.base}/rest/api/2/issue/{key}/comment", self.headers,
                              {"body": text[:30000]}, self.timeout)
        if status not in (200, 201):
            raise RuntimeError(f"Jira comment failed status={status}")


def _issue_state(issue: dict) -> dict:
    fields = issue.get("fields") or {}
    status = fields.get("status") or {}
    return {"key": issue["key"], "status": str(status.get("name") or ""),
            "done": (status.get("statusCategory") or {}).get("key") == "done",
            "resolution": str((fields.get("resolution") or {}).get("name") or ""),
            "created": str(fields.get("created") or "")[:10]}


def _is_ignored(state: dict, ignored: list[str]) -> bool:
    """Closed with an "ignored" resolution (or moved to an "Ignored" status)."""
    names = {state.get("resolution", "").lower(), state.get("status", "").lower()} - {""}
    return bool(state.get("done") or state.get("resolution")) and bool(names & set(ignored))


def _age(since: str | None, day: str) -> int | None:
    try:
        return (date.fromisoformat(day) - date.fromisoformat(str(since)[:10])).days
    except (TypeError, ValueError):
        return None


def _jira(items, s, log_date, links, ledger, store, layout, secrets, http) -> dict:
    mode, j = s["jira_mode"], s["jira"]
    book = ledger.setdefault("jira", {})
    out = {"mode": mode, "priorities": s["jira_priorities"], "candidates": len(items), "created": [],
           "existing": [], "ignored": [], "commented": [], "exported": [], "skipped": [], "errors": []}
    if mode == "off":
        return out
    if j.get("assignee"):
        out["assignee"] = resolve_assignee(s, secrets, http, ledger)
    if len(items) > j["max_issues"]:
        out["skipped"] += [{"fingerprint": i["fingerprint"], "reason": "max_issues"} for i in items[j["max_issues"]:]]
        items = items[:j["max_issues"]]
    today = datetime.now(timezone.utc).date().isoformat()
    if mode == "json":
        updates = []
        for item in items:
            entry = _ledger_entry(book, item)
            if entry and entry.get("status") == "ignored":  # learnt from Jira in an earlier create run
                entry["last_seen"] = log_date
                out["ignored"].append(_ignored_out(item, entry, j["base_url"]))
                continue
            if entry:
                entry["last_seen"] = log_date
                out["existing"].append({"fingerprint": item["fingerprint"], "key": entry.get("key"),
                                        "first_seen": entry.get("first_seen"), "source": "ledger"})
                out.setdefault("_preview", []).append({"key": entry.get("key"), "fields": _preview_fields(jira_fields(
                    item, s, log_date, links), j), "status": "Open" if entry.get("key") else "Already exported"})
                continue
            updates.append({"fields": jira_fields(item, s, log_date, links)})
            out.setdefault("_preview", []).append({"key": None, "fields": _preview_fields(updates[-1]["fields"], j),
                                                   "status": "Not created yet (import file)"})
            book[item["fingerprint"]] = {"key": None, "first_seen": log_date, "last_seen": log_date,
                                         "exported_at": today, "finding": item["finding"][:200]}
            out["exported"].append(item["fingerprint"])
        if updates:
            out["file"] = store.put_text(layout.cluster_report(log_date, JIRA_EXPORT_FILE),
                                         json.dumps({"issueUpdates": updates}, indent=2), "application/json")
        _known_ignored(out, book, log_date, j["base_url"])
        return out
    client = JiraClient(s, secrets, http)
    for item in items:
        fp = item["fingerprint"]
        try:  # previous tickets of the agent for this issue (new and pre-hash fingerprints, any status)
            found = client.find(j["project_key"], [fp, item.get("legacy_fingerprint")])
        except Exception as exc:  # never create blindly when de-duplication is unavailable
            out["errors"].append({"fingerprint": fp, "error": str(exc)[:300]})
            continue
        if found:
            entry = _ledger_entry(book, item) or {"first_seen": log_date}
            book[fp] = entry
            entry.update({"key": found["key"], "last_seen": log_date, "finding": item["finding"][:200],
                          "identity": item.get("identity", ""), "resolution": found["resolution"]})
            if _is_ignored(found, j["ignored_resolutions"]):
                entry["status"] = "ignored"
                out["ignored"].append(_ignored_out(item, entry, j["base_url"]))
                continue
            entry["status"] = "done" if found["done"] else "open"
            if found["done"] and j["dedupe_scope"] == "open":
                pass  # fixed/closed (not ignored) and seen again: open a new ticket below
            else:
                out["existing"].append({"fingerprint": fp, "key": found["key"], "status": found["status"],
                                        "source": "jira", "url": f"{j['base_url']}/browse/{found['key']}",
                                        "finding": item["finding"]})
                out.setdefault("_preview", []).append({"key": found["key"], "status": found["status"] or "Open",
                                                       "fields": _preview_fields(jira_fields(item, s, log_date,
                                                                                             links), j)})
                if not found["done"]:
                    _still_present(client, item, entry, found, s, log_date, out)
                continue
        fields = jira_fields(item, s, log_date, links)
        try:
            key = client.create(fields)
        except Exception as exc:
            out["errors"].append({"fingerprint": fp, "error": str(exc)[:500]})
            continue
        out.setdefault("_preview", []).append({"key": key, "fields": _preview_fields(fields, j), "status": "To Do"})
        book[fp] = {"key": key, "first_seen": log_date, "last_seen": log_date, "created_at": today,
                    "status": "open", "finding": item["finding"][:200], "identity": item.get("identity", "")}
        out["created"].append({"fingerprint": fp, "key": key, "url": f"{j['base_url']}/browse/{key}",
                               "finding": item["finding"]})
    _known_ignored(out, book, log_date, j["base_url"])
    return out


def _ledger_entry(book: dict, item: dict) -> dict | None:
    """Ledger entry of an issue; an entry stored under the pre-hash fingerprint is moved to the new one."""
    fp, legacy = item["fingerprint"], item.get("legacy_fingerprint")
    if fp not in book and legacy and legacy != fp and legacy in book:
        book[fp] = book.pop(legacy)
    return book.get(fp)


def _known_ignored(out: dict, book: dict, log_date: str, base_url: str) -> None:
    """Ignored issues of the day already replaced by the summary sentence (re-runs no longer parse them)."""
    listed = {i["fingerprint"] for i in out["ignored"]}
    for fp, entry in book.items():
        if entry.get("status") == "ignored" and entry.get("last_seen") == log_date and fp not in listed:
            out["ignored"].append(_ignored_out({"fingerprint": fp, "finding": entry.get("finding", ""),
                                                "identity": entry.get("identity", "")}, entry, base_url))


def _ignored_out(item: dict, entry: dict, base_url: str = "") -> dict:
    out = {"fingerprint": item["fingerprint"], "key": entry.get("key"), "finding": item["finding"],
           "identity": item.get("identity", ""), "resolution": entry.get("resolution", "")}
    if base_url and entry.get("key"):
        out["url"] = f"{base_url}/browse/{entry['key']}"
    return out


def _still_present(client, item, entry, found, s, log_date, out) -> None:
    """Comment on an open ticket once every ``comment_every_days`` days while the issue is still observed."""
    every = s["jira"]["comment_every_days"]
    since = entry.get("last_comment") or entry.get("commented_for") or found.get("created") or entry.get("first_seen")
    age = _age(since, log_date)
    if every <= 0 or age is None or age < every:
        return
    try:
        client.comment(found["key"], f"Still present on {log_date} ({s['environment']}, {s['cluster']}), "
                                     f"{age} day(s) after {since}: {item['finding']}. "
                                     f"Evidence: {_evidence(item['evidence'])}")
    except Exception as exc:
        out["errors"].append({"fingerprint": item["fingerprint"], "error": "comment: " + str(exc)[:200]})
        return
    entry["last_comment"] = log_date
    out["commented"].append({"fingerprint": item["fingerprint"], "key": found["key"]})


# --------------------------------------------------------------------------- cluster summary (ignored in Jira)
def _ignored_sentence(entries: list[dict]) -> str:
    parts = []
    for e in entries:
        finding = e.get("finding") or e.get("identity") or "issue"
        finding = finding if len(finding) <= 90 else finding[:87].rstrip() + "..."
        parts.append(f"{finding} ({e.get('key')})")
    return f"{IGNORED_MARKER} _Skipped, closed as Ignored in Jira: {'; '.join(parts)}._"


def _section_anchor(lines: list[str]) -> int:
    """Line after the ``Prioritized findings`` table (end of document when there is none)."""
    for idx, line in enumerate(lines):
        h = _HEADING.match(line)
        if h and "prioritized findings" in h.group(2).lower():
            j = idx + 1
            while j < len(lines) and not ("|" in lines[j] or _HEADING.match(lines[j])):
                j += 1
            while j < len(lines) and "|" in lines[j] and lines[j].strip():
                j += 1
            return j
    return len(lines)


def rewrite_ignored(markdown: str, ignored_fps: set[str], sentence: str, s: dict) -> str:
    """Drop the rows/sections of issues ignored in Jira and leave one sentence in their place."""
    lines = [ln for ln in (markdown or "").splitlines() if not ln.lstrip().startswith(IGNORED_MARKER)]
    drop: set[int] = set()
    anchor, tables = None, {}
    for item in parse_findings("\n".join(lines), "cluster-summary"):
        if fingerprint(item, s["environment"], s["cluster"]) not in ignored_fps or "lines" not in item:
            continue
        drop.update(range(*item["lines"]))
        if "table" in item:
            tables[item["table"]] = True
            anchor = item["table"][1] if anchor is None else anchor
        elif anchor is None:
            anchor = item["lines"][0]
    for start, end in tables:  # a table left without rows loses its header too
        if all(r in drop for r in range(start + 2, end)):
            drop.update((start, start + 1))
    if anchor is None:
        anchor = _section_anchor(lines)
    out = []
    for idx, line in enumerate(lines + [""]):
        if idx == anchor:
            out += ["", sentence, ""]
        if idx < len(lines) and idx not in drop:
            out.append(line)
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip("\n")
    return text + ("\n" if (markdown or "").endswith("\n") else "")


def mark_ignored_in_summaries(store, layout: Layout, log_date: str, s: dict, ledger: dict) -> list[str]:
    """Rewrite the cluster summaries of the day for every issue seen today whose ticket was ignored."""
    book = ledger.get("jira") or {}
    ignored = {fp: e for fp, e in book.items() if e.get("status") == "ignored" and e.get("last_seen") == log_date}
    if not ignored:
        return []
    sentence = _ignored_sentence(sorted(ignored.values(), key=lambda e: str(e.get("key"))))
    updated = []
    for name in (SUMMARY_FILE, NODE_REPORTS_SUMMARY_FILE):
        key = layout.cluster_report(log_date, name)
        if not store.exists(key):
            continue
        text = store.get_text(key)
        new = browser_links(rewrite_ignored(text, set(ignored), sentence, s))
        if new != text:
            store.put_text(key, new, "text/markdown; charset=utf-8")
            updated.append(name)
    return updated


def ignored_instructions(config: dict, store, http=None, secrets: dict | None = None) -> str:
    """Prompt addition for the cluster summary: issues whose ticket was closed as Ignored stay one sentence.

    In ``create`` mode the status of the tickets in the ledger is refreshed from Jira first (best effort),
    so a ticket ignored since the last run is already known when the summary is generated.
    """
    try:
        s = settings(config)
        if s["jira_mode"] == "off":
            return ""
        layout = Layout.from_config(config)
        lkey = ledger_key(layout, s)
        ledger = _read_json(store, lkey) or {}
        book = ledger.get("jira") or {}
        recent = sorted((e for e in book.values() if e.get("key")), key=lambda e: str(e.get("last_seen")),
                        reverse=True)[:100]
        if s["jira_mode"] == "create" and recent:
            try:
                secrets = load_secrets(config) if secrets is None else secrets
                states = JiraClient(s, secrets, http).states([e["key"] for e in recent])
                for e in recent:
                    if st := states.get(e["key"]):
                        e["resolution"] = st["resolution"]
                        e["status"] = ("ignored" if _is_ignored(st, s["jira"]["ignored_resolutions"])
                                       else "done" if st["done"] else "open")
                if states:
                    store.put_text(lkey, json.dumps(ledger, indent=2, sort_keys=True), "application/json")
            except Exception as exc:  # the summary must never depend on Jira availability
                logger.warning("Jira status refresh skipped error_type=%s", type(exc).__name__)
        ignored = [e for e in recent if e.get("status") == "ignored"][:30]
        if not ignored:
            return ""
        listed = "; ".join(f"{e.get('identity') or e.get('finding', '')[:120]} ({e['key']})" for e in ignored)
        return (" JIRA IGNORED: the team closed these issues as Ignored in Jira: " + listed + ". If you observe "
                "one of them, do not analyse it anywhere (no executive-summary bullet, no dedicated section, no "
                "recommendation); keep only its single row in `## Prioritized findings` with its usual Key. That "
                "row is replaced after generation by one sentence saying the issue was skipped.")
    except Exception as exc:
        logger.warning("Ignored-ticket instructions skipped error_type=%s", type(exc).__name__)
        return ""


# --------------------------------------------------------------------------- Slack skip logging
SLACK_SKIP_TAG = "[SLACK_MESSAGE_SKIPPED]"
SLACK_SUPPRESSED_TAG = "[SLACK_FINDINGS_SUPPRESSED]"
COUNTS_ONLY_KEY = "_counts_only"  # ledger.slack entry of the daily "no P1 finding" counts message


def log_slack_skip(reason: str, message: str, *, environment: str | None = None, cluster: str | None = None,
                   log_date: str | None = None, level: str = "warning", **extra) -> dict:
    """One ``[SLACK_MESSAGE_SKIPPED] {json}`` log line saying why no Slack message is produced.

    It is the counterpart of ``[SLACK_MESSAGE] {payload}``: every run of the Slack step logs exactly one of
    the two, so a log-based alert can tell "nothing to send" from "the step did not run".
    Returns the ``{"reason", "message", ...}`` dict stored in ``notifications.json`` (``slack.skipped``).
    """
    info = {"reason": reason, "message": message,
            **{k: v for k, v in (("environment", environment), ("cluster", cluster), ("log_date", log_date)) if v},
            **extra}
    getattr(logger, level)("%s %s", SLACK_SKIP_TAG, json.dumps(info, ensure_ascii=False, default=str))
    return {"reason": reason, "message": message, **extra}


def log_slack_skip_for_config(config: dict, log_date: str | None, reason: str, message: str, **extra) -> dict:
    """``log_slack_skip`` when only the run configuration is known (settings may be invalid)."""
    try:
        env = environment_name(config)
    except ValueError:
        env = str(config.get("environment") or "") or None
    return log_slack_skip(reason, message, environment=env, cluster=str(config.get("cluster_name") or "") or None,
                          log_date=log_date, **extra)


def _skip(s: dict, log_date: str, reason: str, message: str, **extra) -> dict:
    return log_slack_skip(reason, message, environment=s["environment"], cluster=s["cluster"], log_date=log_date,
                          **extra)


def slack_off_reason(s: dict) -> tuple[str, str]:
    """(reason, message) for a Slack channel that is off for this run."""
    jira_off = s["jira_mode"] == "off"
    if s["not_configured"].get("slack"):
        return "slack_not_configured", (f"Slack skipped (mode not set, defaulted channel not configured): "
                                        f"{s['not_configured']['slack']}")
    where = (f"notify_env_overrides.{s['environment']}.slack_mode=off" if "slack_mode" in s.get("overridden", [])
             else "MONGODB_LOG_DIAG_SLACK_MODE=off")
    if jira_off:
        return "notifications_disabled", (f"Notifications are disabled ({where} and Jira mode off): the notification "
                                          f"step does nothing")
    return "slack_mode_off", f"Slack notifications are turned off ({where})"


def _next_allowed(last: str, days: int) -> str | None:
    try:
        return (date.fromisoformat(last) + timedelta(days=days)).isoformat()
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- Slack
def _esc(text: str) -> str:
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# Daily Slack message layout: header blocks are the large bold lines, context blocks the small gray lines.
# Slack cannot color text (no color in mrkdwn or rich text), so the P0 and P1 lines each sit in an attachment
# whose bar, along the whole line, is red / orange (hex colors: named colors are gray when blocks are used).
# Attachments render after the top-level blocks, so everything below the P0/P1 lines is in a last attachment.
SLACK_LEVELS = (  # priority, count label, marker, attachment bar color
    ("P0", "Highest: Critical(P0)", ":red_circle:", "#E01E1E"),
    ("P1", "High: Warning(P1)", ":large_orange_circle:", "#FF8C00"),
    ("P2", "Medium: Follow-up Required(P2)", "", None),
    ("P3", "Low: Required to examine & Prioritize (P3)", "", None),
)
SLACK_DETAIL_LABELS = {"P0": "Critical(P0)", "P1": "High: Warning(P1)"}  # findings listed by title under Details
STAGING_ENVIRONMENTS = ("staging", "stage", "stg")
STAGING_BLOCKER_MARK = "**"
STAGING_BLOCKER_NOTE = "** Blocker for Uploading Versions to prod"
SLACK_TITLE_CHARS = 180


def slack_blocks(payload: dict) -> list[dict]:
    """Every block of a Slack payload: top-level blocks, then the blocks of each attachment (display order)."""
    out = list(payload.get("blocks") or [])
    for attachment in payload.get("attachments") or []:
        out += attachment.get("blocks") or []
    return out


def _header(text: str) -> dict:
    return {"type": "header", "text": {"type": "plain_text", "text": text[:150]}}


def _gray(text: str) -> dict:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text[:2900]}]}


def _sections(lines: list[str]) -> list[dict]:
    """mrkdwn section blocks holding ``lines`` (split below Slack's 3000-character section limit)."""
    out, chunk = [], ""
    for line in lines:
        if chunk and len(chunk) + 1 + len(line) > 2900:
            out.append(chunk)
            chunk = ""
        chunk = f"{chunk}\n{line}" if chunk else line[:2900]
    if chunk:
        out.append(chunk)
    return [{"type": "section", "text": {"type": "mrkdwn", "text": browser_links(t)}} for t in out]


def _jira_ticket_link(entry: dict | None, base_url: str) -> str:
    key = (entry or {}).get("key")
    if not key:
        return "no Jira ticket"
    return f"<{_esc(base_url)}/browse/{_esc(key)}|{_esc(key)}>" if _is_web_url(base_url) else _esc(key)


def _slack_document(doc: dict) -> str:
    url = browser_url(doc["url"])
    if not _is_web_url(url):  # s3://, file://: not clickable, shown as code
        return f"{_esc(doc['label'])} `{_esc(url)}`" if doc.get("show_label") else f"`{_esc(url)}`"
    return f"{_slack_ref(doc['label'], url)} ({'PDF' if doc.get('pdf') else 'Markdown'})"


def _slack_hashes(finding: dict, title: str) -> str:
    """`` — query hash `ABCD1234` `` for a query finding whose title does not show its hash(es) already.

    Slack titles of query findings always carry the query hash, so the reader can find the query shape in
    the cluster summary appendix and in the node reports without opening the ticket."""
    hashes = [h for h in query_hashes(finding) if h.lower() not in title.lower()]
    if not hashes:
        return ""
    return f" — query hash{'es' if len(hashes) > 1 else ''} " + ", ".join(f"`{_esc(h)}`" for h in hashes)


def slack_message(s: dict, log_date: str, findings: list[dict] | None, links: dict | None = None,
                  jira_book: dict | None = None, docs: dict | None = None, mentions: bool = True) -> dict:
    """The daily Slack message of one environment/cluster.

    ``<cluster> — <day>`` and ``[<ENVIRONMENT>]:`` (large bold), the finding count of every priority (P0 line
    beside a red bar, P1 line beside an orange bar; in staging P0 is marked ``**`` = blocker for uploading
    versions to prod), ``Details :`` with the
    titles of the P0 (with their Jira ticket) and P1 findings, then the link to the cluster summary (PDF when
    exported, else Markdown) and, below, the per-node detailed analyses. ``docs`` comes from
    ``slack_documents``; without it the ``cluster summary`` entry of ``links`` is used."""
    counts = finding_counts(findings)  # before the copy: keeps the counted-but-not-listed findings
    findings = list(findings or [])
    env = s["environment"].upper()
    staging = s["environment"].lower() in STAGING_ENVIRONMENTS
    top = [_header(f"{s['cluster']} — {log_date}"), _header(f"[{env}]:")]
    if group_label(s):  # every Slack message names the Atlas project (group)
        top.append(_gray(f"Atlas project (group): *{_esc(group_label(s, with_id=True))}*"))
    if mentions and s["slack"]["mentions"]:  # top level: a mention inside an attachment may not notify
        top += _sections([" ".join(s["slack"]["mentions"])])
    attachments, lines = [], []
    for priority, label, marker, color in SLACK_LEVELS:
        line = f"*{_esc(label)} - {counts.get(priority, 0)}*"
        line = f"{marker} {line}" if marker else line
        if priority == "P0" and staging:
            line += " " + STAGING_BLOCKER_MARK
        if color:  # the whole line beside a red / orange bar
            attachments.append({"color": color, "blocks": _sections([line])})
        else:
            lines.append(line)
    blocks = _sections(["\n".join(lines)])
    if staging:
        blocks.append(_gray(STAGING_BLOCKER_NOTE))
    blocks.append(_header("Details :"))
    details = sorted([f for f in findings if f.get("priority") in SLACK_DETAIL_LABELS],
                     key=lambda f: (PRIORITIES.index(f["priority"]), f.get("finding", "")))
    shown = details[: s["slack"]["max_findings"]]
    base_url = ((s.get("jira") or {}).get("base_url") or "").rstrip("/")
    bullets = []
    for f in shown:
        title = re.sub(r"\s+", " ", str(f.get("finding") or "")).strip()
        if len(title) > SLACK_TITLE_CHARS:
            title = title[: SLACK_TITLE_CHARS - 3].rstrip() + "..."
        bullet = f"• {SLACK_DETAIL_LABELS[f['priority']]} - {_esc(title)}{_slack_hashes(f, title)}"
        if f["priority"] == "P0":
            bullet += " - " + _jira_ticket_link((jira_book or {}).get(f.get("fingerprint")), base_url)
        bullets.append(bullet)
    if len(details) > len(shown):
        bullets.append(f"• +{len(details) - len(shown)} more in the cluster summary")
    blocks += _sections(bullets or ["No Critical(P0) or Warning(P1) finding."])
    docs = docs or {}
    summary = docs.get("summary")
    if not summary and (links or {}).get("cluster summary"):
        summary = {"label": "cluster summary", "url": links["cluster summary"],
                   "pdf": str(links["cluster summary"]).endswith(".pdf")}
    if summary:
        blocks += _sections([f"*Cluster summary:* {_slack_document(summary)}"])
    nodes = docs.get("nodes") or []
    if nodes:  # its own block, spaced below the cluster summary
        blocks += _sections(["*Detailed analysis per node:*"] + [f"• {_slack_document(d)}" for d in nodes])
    attachments.append({"blocks": blocks[: 50 - len(top) - len(attachments)]})
    scope = f"{group_label(s)} / {s['cluster']}" if group_label(s) else s["cluster"]
    text = f"[{env}] {scope} — {log_date}: " + ", ".join(f"{p} {counts.get(p, 0)}" for p in PRIORITIES)
    payload = {"text": text, "blocks": top, "attachments": attachments, "unfurl_links": False}
    if s["slack"]["channel"]:
        payload["channel"] = s["slack"]["channel"]
    return payload


def slack_payload(items: list[dict], s: dict, log_date: str, links: dict, other_items: list[dict] | None = None,
                  all_findings: list[dict] | None = None, jira_book: dict | None = None,
                  docs: dict | None = None) -> dict:
    """Daily message when findings have a Slack priority (``slack_message``; counts of the day's findings)."""
    findings = all_findings if all_findings is not None else list(items) + list(other_items or [])
    return slack_message(s, log_date, findings, links, jira_book, docs)


def finding_counts(findings: list[dict] | None) -> dict[str, int]:
    hidden = getattr(findings, "hidden", None) or {}
    return {p: sum(1 for f in findings or [] if f.get("priority") == p) + int(hidden.get(p) or 0)
            for p in PRIORITIES}


def slack_counts_payload(s: dict, log_date: str, links: dict, findings: list[dict] | None,
                         sources: list[str] | None = None, jira_book: dict | None = None,
                         docs: dict | None = None) -> dict:
    """Daily message sent when no finding has a Slack priority: same layout (``slack_message``), once per day,
    without mention (nothing to act on in the channel)."""
    payload = slack_message(s, log_date, findings, links, jira_book, docs, mentions=False)
    if not sources and len(slack_blocks(payload)) < 50:
        payload["attachments"][-1]["blocks"].append(_gray(
            "No cluster summary or node report with a findings table was found for this day."))
    return payload


def slack_documents(config: dict, store, layout: Layout, log_date: str, used: list[str] | None) -> dict:
    """Links of the Slack message: the cluster summary and each node report, as PDF when the PDF export has
    written (or, enabled and available, will write in this run) that PDF, else as Markdown."""
    from . import report_pdf_export
    summary_name = used[0] if used and not used[0].endswith("report.md") else None
    manifest = _read_json(store, layout.cluster_report(log_date, "manifest.json")) or {}
    reports = [(r["node"], r["log_name"]) for r in manifest.get("reports") or [] if r.get("node") and r.get("log_name")]
    paths = ([f"cluster/reports/{summary_name}"] if summary_name else []) + \
        [f"{node}/reports/{log}/report.md" for node, log in reports]
    keys = report_pdf_export.link_keys(config, store, layout, log_date, paths)

    def doc(path: str, label: str) -> dict:
        key = keys.get(path) or f"{layout.day(log_date)}/{path}"
        return {"label": label, "url": browser_url(store.uri(key)), "pdf": key.endswith(".pdf")}

    out = {"nodes": [{**doc(f"{node}/reports/{log}/report.md", f"{node} · {log}"), "show_label": True}
                     for node, log in reports]}
    if summary_name:
        out["summary"] = doc(f"cluster/reports/{summary_name}", "cluster summary")
    return out


def _slack(items, s, log_date, links, ledger, store, layout, secrets, http, all_findings=None,
           sources=None, docs=None) -> dict:
    """Slack step: one ``[SLACK_MESSAGE] {payload}`` or one ``[SLACK_MESSAGE_SKIPPED] {reason}`` log line.

    - no finding at a Slack priority: a counts-only message (finding count of each priority), once per day;
    - findings already sent (same day / ``SLACK_REPEAT_AFTER_DAYS``): logged with their fingerprint, last
      sent date, next allowed date and the ledger to edit to send them again.
    """
    mode = s["slack_mode"]
    book = ledger.setdefault("slack", {})
    out = {"mode": mode, "priorities": s["slack_priorities"], "candidates": len(items), "sent": False,
           "suppressed": [], "errors": []}
    if mode == "off":
        reason, message = slack_off_reason(s)
        out["skipped"] = _skip(s, log_date, reason, message)
        return out
    ledger_uri = store.uri(ledger_key(layout, s))
    if not items:
        counts = finding_counts(all_findings)
        out["counts"] = counts
        last = (book.get(COUNTS_ONLY_KEY) or {}).get("last_sent")
        payload = slack_counts_payload(s, log_date, links, all_findings, sources, jira_book=ledger.get("jira"),
                                       docs=docs)
        if last == log_date:
            out["counts_only"] = True
            out["suppressed"].append({"fingerprint": COUNTS_ONLY_KEY, "reason": "already_sent_for_day",
                                      "last_sent": last})
            out["skipped"] = _skip(
                s, log_date, "counts_message_already_sent",
                f"No {'/'.join(s['slack_priorities'])} finding: the finding-count message for {log_date} was "
                f"already {'sent' if mode == 'send' else 'exported'} (ledger {ledger_uri}, slack.{COUNTS_ONLY_KEY}); "
                f"remove that entry to send it again", level="info", counts=counts, ledger=ledger_uri)
            out["_preview"], out["_preview_note"] = payload, (
                "already sent earlier" if mode == "send" else "already exported earlier")
            return out
        if not _deliver(payload, out, s, log_date, store, layout, secrets, http):
            return out
        out["counts_only"] = True
        book[COUNTS_ONLY_KEY] = {"last_sent": log_date, "mode": mode, "counts": counts}
        return out
    fresh = []
    repeat = s["slack"]["repeat_after_days"]
    for item in items:
        last = (book.get(item["fingerprint"]) or {}).get("last_sent")
        entry = {"fingerprint": item["fingerprint"], "priority": item["priority"], "finding": item["finding"][:200],
                 "last_sent": last}
        if last == log_date:
            out["suppressed"].append({**entry, "reason": "already_sent_for_day"})
        elif last and repeat > 0 and _days(last, log_date) < repeat:
            out["suppressed"].append({**entry, "reason": f"sent_within_{repeat}_days",
                                      "next_allowed": _next_allowed(last, repeat)})
        else:
            fresh.append(item)
    out["items"] = [i["fingerprint"] for i in fresh]
    other_items = [item for item in (all_findings or []) if item["priority"] not in s["slack_priorities"]]
    if out["suppressed"]:
        _log_suppressed(out["suppressed"], s, log_date, repeat, ledger_uri, nothing_sent=not fresh)
    if not fresh:  # already sent/exported earlier: still preview what the channel received
        out["skipped"] = _skip(s, log_date, "already_sent", _suppressed_message(out["suppressed"], s, log_date,
                                                                                repeat, ledger_uri),
                               level="info", suppressed=out["suppressed"], ledger=ledger_uri)
        out["_preview"] = slack_payload(items, s, log_date, links, other_items, all_findings=all_findings,
                                        jira_book=ledger.get("jira"), docs=docs)
        out["_preview_note"] = "already sent earlier" if mode == "send" else "already exported earlier"
        return out
    payload = slack_payload(fresh, s, log_date, links, other_items, all_findings=all_findings,
                            jira_book=ledger.get("jira"), docs=docs)
    if not _deliver(payload, out, s, log_date, store, layout, secrets, http):
        return out
    for item in fresh:
        book[item["fingerprint"]] = {"last_sent": log_date, "mode": mode, "finding": item["finding"][:200]}
    return out


def _suppressed_message(suppressed: list[dict], s: dict, log_date: str, repeat: int, ledger_uri: str) -> str:
    same_day = sum(1 for e in suppressed if e["reason"] == "already_sent_for_day")
    window = len(suppressed) - same_day
    parts = []
    if same_day:
        parts.append(f"{same_day} finding(s) already sent for {log_date}")
    if window:
        nxt = min((e.get("next_allowed") or "" for e in suppressed if e.get("next_allowed")), default="")
        parts.append(f"{window} finding(s) sent within the last {repeat} day(s) "
                     f"(MONGODB_LOG_DIAG_SLACK_REPEAT_AFTER_DAYS={repeat}" + (f", next on {nxt}" if nxt else "") + ")")
    return (f"Slack {'/'.join(s['slack_priorities'])} finding(s) not repeated: " + "; ".join(parts)
            + f". Remove their fingerprints from the slack section of {ledger_uri} to send them again")


def _log_suppressed(suppressed, s, log_date, repeat, ledger_uri, nothing_sent: bool) -> None:
    """Per-finding detail of the de-duplication (also when the other findings are sent)."""
    logger.info("%s %s", SLACK_SUPPRESSED_TAG, json.dumps({
        "environment": s["environment"], "cluster": s["cluster"], "log_date": log_date,
        "message_sent": not nothing_sent, "repeat_after_days": repeat, "ledger": ledger_uri,
        "findings": suppressed}, ensure_ascii=False, default=str))


def _deliver(payload, out, s, log_date, store, layout, secrets, http) -> bool:
    """Log ``[SLACK_MESSAGE]`` then export (json) or post (send) the payload; False when the post failed."""
    mode = s["slack_mode"]
    logger.info("[SLACK_MESSAGE] %s", json.dumps(payload, ensure_ascii=False))
    if mode == "json":
        out["file"] = store.put_text(layout.cluster_report(log_date, SLACK_EXPORT_FILE),
                                     json.dumps({"messages": [payload]}, indent=2), "application/json")
    else:
        http = http or _http
        if secrets.get("slack_webhook_url"):  # webhook first (unchanged precedence), then bot token
            url = secrets["slack_webhook_url"]
            if not url.startswith("https://hooks.slack.com/"):
                raise RuntimeError("slack_webhook_url must be an https://hooks.slack.com/ URL")
            body = {k: v for k, v in payload.items() if k != "channel"}  # webhooks are bound to a channel
            status, resp = http("POST", url, {}, body, s["timeout"])
            ok = status == 200
        elif secrets.get("slack_bot_token"):
            token = secrets["slack_bot_token"]
            if token.startswith(("http://", "https://")):
                raise RuntimeError("slack_bot_token looks like a URL: store a webhook as slack_webhook_url")
            body = dict(payload)  # sent only: never logged or stored (the channel may come from the secret)
            if not body.get("channel") and secrets.get("slack_channel"):
                body["channel"] = secrets["slack_channel"]  # MONGODB_LOG_DIAG_SLACK_CHANNEL wins when set
                out["channel_source"] = "Slack secret"
            if not body.get("channel"):
                raise RuntimeError("MONGODB_LOG_DIAG_SLACK_CHANNEL (or channel in the Slack secret) is required "
                                   "with slack_bot_token")
            status, resp = http("POST", "https://slack.com/api/chat.postMessage",
                                {"Authorization": "Bearer " + token}, body, s["timeout"])
            ok = status == 200 and isinstance(resp, dict) and resp.get("ok")
            out["auth"] = "bot_token"
        else:
            raise RuntimeError("SLACK_MODE=send needs slack_webhook_url or slack_bot_token (token) in the Slack "
                               "secret (SLACK_SECRET_ID) or the notification secret (NOTIFICATION_SECRET_ID)")
        out.setdefault("auth", "webhook")
        if not ok:
            detail = resp.get("error") if isinstance(resp, dict) else str(resp)[:200]
            detail = redact_text(detail) if isinstance(detail, str) else detail
            hint = SLACK_ERROR_HINTS.get(detail) if isinstance(detail, str) else None
            error = f"Slack post failed status={status} detail={detail}" + (f" ({hint})" if hint else "")
            out["errors"].append({"error": error})
            out["skipped"] = _skip(s, log_date, "send_failed", f"Slack message built but not delivered: {error}")
            return False
        out["sent"] = True
    out["_preview"] = payload
    return True


def _days(a: str, b: str) -> int:
    try:
        return abs((date.fromisoformat(b) - date.fromisoformat(a)).days)
    except ValueError:
        return 10**6


# --------------------------------------------------------------------------- entry point
def _related(store, layout: Layout, log_date: str, result: dict, config: dict) -> None:
    """Related documents section of the cluster summaries (cluster level only, always written)."""
    if store is None:
        from .providers import get_store
        store = get_store(config)
    from . import summary_links
    try:  # list today's tickets and notification files (or why there are none) at the end of the summary
        summary_links.update_related_documents(store, layout, log_date, result)
    except Exception as exc:
        logger.warning("Related documents section skipped error_type=%s", type(exc).__name__)


def run(config: dict, log_date: str, store=None, http=None, secrets: dict | None = None) -> dict:
    """Generate the configured notifications for one day; returns (and stores) ``notifications.json``."""
    s = settings(config)
    if secrets is None and ("create" == s["jira_mode"] or "send" == s["slack_mode"]):
        secrets = load_secrets(config, jira=s["jira_mode"] == "create", slack=s["slack_mode"] == "send")
    if secrets is None and s["jira_mode"] == "json" and assignee_needs_lookup(s["jira"]) \
            and _credential_source("jira") and s["jira"]["base_url"].startswith("https://"):
        try:  # json mode sends nothing: the Jira credentials are read only to resolve JIRA_ASSIGNEE (a name)
            secrets = load_secrets(config, jira=True, slack=False)
        except Exception as exc:  # noqa: BLE001 - the export works without an assignee
            logger.warning("Jira assignee lookup: notification secret unavailable error_type=%s", type(exc).__name__)
    secrets = secrets or {}
    _skip_without_credentials(s, secrets)
    # The channel of the Slack secret is read only in _deliver(), at POST time: copying it into the
    # settings would put a secret value in the logs, notifications.json and the printed results.
    if s["jira_mode"] != "off" or s["slack_mode"] != "off":
        resolve_group(s, config)
    result = {"environment": s["environment"], "cluster": s["cluster"], "log_date": log_date,
              **({"group": group_label(s, with_id=True)} if group_label(s) else {}),
              "jira_mode": s["jira_mode"], "slack_mode": s["slack_mode"],
              "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if s["not_configured"]:
        result["not_configured"] = dict(s["not_configured"])
        for channel, reason in s["not_configured"].items():
            logger.warning("Notification channel %s skipped (default mode, not configured): %s", channel, reason)
    if s["jira_mode"] == "off" and s["slack_mode"] == "off":
        result["status"] = "disabled"
        reason, message = slack_off_reason(s)
        result["slack"] = {"mode": "off", "skipped": _skip(s, log_date, reason, message)}
        _related(store, Layout.from_config(config), log_date, result, config)
        return result
    from .providers import get_store
    layout = Layout.from_config(config)
    store = store or get_store(config)
    findings, used = collect_findings(store, layout, log_date, s)
    links = {"cluster summary": store.uri(layout.cluster_report(log_date, used[0])) if used and
             not used[0].endswith("report.md") else None,
             "cluster reports": store.uri(layout.cluster_report(log_date, ""))}
    trend_key = layout.cluster_report(log_date, "trend-alerts.json")
    if store.exists(trend_key):
        links["trend alerts"] = store.uri(trend_key)
    links = {k: browser_url(v) for k, v in links.items()}  # gs:// -> https://storage.cloud.google.com/
    links.pop("cluster reports", None)  # a directory: tickets link the documents (jira_documents.attach)
    if s["jira_mode"] != "off":
        from . import jira_documents
        jira_documents.attach(config, store, layout, log_date,
                              [f for f in findings if f["priority"] in s["jira_priorities"]], used)
    lkey = ledger_key(layout, s)
    ledger = _read_json(store, lkey) or {"environment": s["environment"], "cluster": s["cluster"]}
    by = lambda prios: sorted([f for f in findings if f["priority"] in prios],  # noqa: E731
                              key=lambda f: (PRIORITIES.index(f["priority"]), f["finding"]))
    result.update({"sources": used, "findings": [{k: f[k] for k in ("priority", "fingerprint", "finding", "nodes")}
                                                 for f in findings if f["priority"] in
                                                 set(s["jira_priorities"]) | set(s["slack_priorities"])]})
    errors = []
    for name, func, prios in (("jira", _jira, s["jira_priorities"]), ("slack", _slack, s["slack_priorities"])):
        try:
            args = (by(prios), s, log_date, links, ledger, store, layout, secrets, http)
            if name == "slack":  # after Jira: the P0 titles link to the tickets just created/found
                try:
                    docs = slack_documents(config, store, layout, log_date, used)
                except Exception as exc:  # links only: never block the message
                    logger.warning("Slack document links unavailable error_type=%s", type(exc).__name__)
                    docs = None
                result[name] = func(*args, all_findings=findings, sources=used, docs=docs)
            else:
                result[name] = func(*args)
        except Exception as exc:
            logger.exception("Notification channel %s failed", name)
            result[name] = {"mode": s[f"{name}_mode"], "errors": [{"error": str(exc)[:500]}]}
            if name == "slack":
                result[name]["skipped"] = _skip(s, log_date, "error",
                                                f"Slack step failed before sending: {str(exc)[:300]}")
        errors += result[name].get("errors") or []
    payloads = {name: result[name].pop("_preview", None) for name in ("jira", "slack")}
    preview_notes = {name: result[name].pop("_preview_note", None) for name in ("jira", "slack")}
    if (result.get("jira") or {}).get("ignored"):
        try:
            result["summaries_marked_ignored"] = mark_ignored_in_summaries(store, layout, log_date, s, ledger)
        except Exception as exc:
            logger.exception("Marking ignored Jira issues in the cluster summary failed")
            errors.append({"error": "ignored summary: " + str(exc)[:300]})
    ledger["updated_at"] = result["generated_at"]
    store.put_text(lkey, json.dumps(ledger, indent=2, sort_keys=True), "application/json")
    result["ledger"] = store.uri(lkey)
    from . import notification_previews as previews
    if s["preview_images"]:
        try:  # images of the Slack message / Jira issues, embedded at the end of the cluster summary
            view = {k: {**(result.get(k) or {}), "_preview_note": preview_notes[k]} for k in ("jira", "slack")}
            result["previews"] = previews.render(store, layout, log_date, s, view, payloads)
        except Exception as exc:
            logger.warning("Notification previews skipped error_type=%s", type(exc).__name__)
            result["previews"] = {"error": type(exc).__name__}
    result["status"] = "partial" if errors else "ok"
    result["uri"] = store.put_text(layout.cluster_report(log_date, RESULT_FILE), json.dumps(result, indent=2),
                                   "application/json")
    _related(store, layout, log_date, result, config)
    if s["preview_images"]:
        try:  # last section of the summary (after Related documents, which keeps it in place)
            previews.apply(store, layout, log_date)
        except Exception as exc:
            logger.warning("Notification previews section skipped error_type=%s", type(exc).__name__)
    if config.get("_pdf_export_after_notify", True):  # stage=notify: the summaries changed, refresh the PDFs
        from . import report_pdf_export
        if report_pdf_export.enabled(config):
            result["pdf_export"] = report_pdf_export.run_safely(config, log_date, store=store)
    logger.info("Notifications env=%s jira=%s created=%d existing=%d ignored=%d exported=%d slack=%s sent=%s "
                "errors=%d", s["environment"], s["jira_mode"], len(result["jira"].get("created", [])),
                len(result["jira"].get("existing", [])), len(result["jira"].get("ignored", [])),
                len(result["jira"].get("exported", [])),
                s["slack_mode"], result["slack"].get("sent"), len(errors))
    return result
