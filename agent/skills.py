"""Locate and import bundled skills.

Layout (container):  /opt/skills/<skill-name>/{SKILL.md,scripts/,references/}
Layout (repo/dev):   <project>/skills/<skill-name>/...
The diagnostic skill is vendored next to the other skills.
"""
from __future__ import annotations

import importlib.util
import logging
import os
import sys
import threading
from pathlib import Path

logger = logging.getLogger("mongodb_log_agent")  # same logger as agent.common (configured there)

_PROJECT_SKILLS = Path(__file__).resolve().parents[1] / "skills"

# Files the pipeline reads from each bundled skill, with what a missing one does.
# Single source of truth for the startup inventory log and the redeploy scripts' staging check
# (this module imports only the standard library so the scripts can load it by path).
EXPECTED_SKILL_FILES: dict[str, dict[str, str]] = {
    "gcp-storage": {"scripts/gcp_storage.py": "GCS storage and GCP secrets fail (every stage on GCP)"},
    "aws-storage": {"scripts/aws_storage.py": "S3 storage and AWS secrets fail (every stage on AWS)"},
    "mongodb-atlas-logs": {"scripts/atlas_logs.py": "atlas_api mode fails (config check, download, D-1 date)"},
    "mongodb-observability": {"scripts/observability.py": "observability stage fails when a node needs collecting"},
    "mongodb-log-diagnostic": {
        "SKILL.md": "extract stage fails for nodes to extract",
        "scripts/extract_mongodb_log.py": "extract stage fails for nodes to extract",
        "scripts/ftdc_decoder.py": "extract stage fails for nodes to extract",
        "scripts/driver_compatibility.py": "extract stage fails for nodes to extract",
        "references/analysis-prompt.md": "report stage fails before any node report",
        "references/extracted-signal-reference.md": "report stage fails before any node report",
        "references/analysis-prompt.offline-cve-overlay.md": "report stage fails before any node report",
        "references/priority-rules.json": "report stage fails before any node report",
        "references/offline-driver-cves.json": "node reports and the report stage fail",
        "references/offline-mongodb-server-cves.json": "server CVE review skipped in node reports (warning)",
        "references/resource-investigation-rules.md": "resource investigation rules left out of the prompt (warning)",
    },
    "notification-preview": {"scripts/notification_preview.py": "Slack/Jira preview images not rendered (warning)"},
    "report-pdf": {"scripts/report_pdf.py": "PDF export skipped (warning)"},
    "log-trend-graphs": {"scripts/trend_graphs.py": "node report APPENDIX 4 (hourly slow-operation and connection trends) skipped (warning)"},
    "mongodb-query-optimizer": {
        "references/core-indexing-principles.md": "query optimizer guidance left out of the node-report prompt (warning)",
        "references/antipattern-examples.md": "query optimizer guidance left out of the node-report prompt (warning)",
        "references/aggregation-optimization.md": "query optimizer guidance left out of the node-report prompt (warning)",
        "references/update-query-examples.md": "query optimizer guidance left out of the node-report prompt (warning)",
        "references/log-diagnostic-pipeline.md": "query optimizer guidance left out of the node-report prompt (warning)",
    },
}

_inventory_logged = False
_load_lock = threading.RLock()  # never hand a half-imported module to another thread


def skills_dir() -> Path:
    env = os.environ.get("SKILLS_DIR")
    if env:
        return Path(env)
    return Path("/opt/skills") if Path("/opt/skills").is_dir() else _PROJECT_SKILLS


def diagnostic_skill_dir() -> Path:
    env = os.environ.get("DIAG_SKILL_DIR") or os.environ.get("SKILL_DIR")
    return Path(env) if env else skills_dir() / "mongodb-log-diagnostic"


def load_skill_module(skill: str, module: str):
    """Import scripts/<module>.py from a skill without installing it."""
    with _load_lock:
        return _load_skill_module(skill, module)


def _load_skill_module(skill: str, module: str):
    name = f"skill_{skill.replace('-', '_')}_{module}"
    if name in sys.modules:
        return sys.modules[name]
    path = skills_dir() / skill / "scripts" / f"{module}.py"
    if not path.is_file():
        raise FileNotFoundError(f"Skill script not found: {path}")
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        # Do not keep a half-initialised module: the next call would get it back and fail with a
        # misleading AttributeError instead of the real import error.
        sys.modules.pop(name, None)
        raise
    return mod


def _skill_root(skill: str, root: Path | None = None) -> Path:
    if root is not None:
        return Path(root) / skill
    return diagnostic_skill_dir() if skill == "mongodb-log-diagnostic" else skills_dir() / skill


def inventory(root: Path | None = None) -> dict:
    """{"dir", "present": [skill], "missing": [{"file", "effect"}]} for EXPECTED_SKILL_FILES."""
    present, missing = [], []
    for skill, files in EXPECTED_SKILL_FILES.items():
        base = _skill_root(skill, root)
        gone = [{"file": str(base / rel), "effect": effect} for rel, effect in files.items()
                if not (base / rel).is_file()]
        missing += gone
        if not gone:
            present.append(skill)
    return {"dir": str(Path(root) if root is not None else skills_dir()), "present": present, "missing": missing}


def log_inventory(force: bool = False) -> dict | None:
    """Once per process: one info line with the skills found, one warning per missing file. Never raises."""
    global _inventory_logged
    if _inventory_logged and not force:
        return None
    _inventory_logged = True
    log = logger
    try:  # package import: use agent.common's configured logger (INFO level, handler)
        from .common import logger as log
    except Exception:  # noqa: BLE001 - loaded by path (redeploy scripts) or common unavailable
        pass
    try:
        inv = inventory()
    except Exception as exc:  # noqa: BLE001 - an inventory must never break the pipeline
        log.warning("Skills inventory failed error_type=%s error=%s", type(exc).__name__, str(exc)[:200])
        return None
    log.info("Skills present dir=%s skills=%s missing_files=%d", inv["dir"], inv["present"], len(inv["missing"]))
    for item in inv["missing"]:
        log.warning("Skill file missing: %s -> %s", item["file"], item["effect"])
    return inv


def atlas_logs():
    return load_skill_module("mongodb-atlas-logs", "atlas_logs")


def aws_storage():
    return load_skill_module("aws-storage", "aws_storage")


def gcp_storage():
    return load_skill_module("gcp-storage", "gcp_storage")


def observability():
    return load_skill_module("mongodb-observability", "observability")
