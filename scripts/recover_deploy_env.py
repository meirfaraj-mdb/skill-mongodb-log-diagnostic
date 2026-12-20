#!/usr/bin/env python3
"""Recreate a missing deploy env file (ENV_FILE) for redeploy_agent.sh / redeploy_agent_no_gateway.sh.

Sources, in order:
1. the environment variables of the deployed engine (``spec.deploymentSpec.env`` of the reasoning engine
   GET response): what the previous deploy actually set;
2. the local copy saved by the last successful redeploy (``ENV_BACKUP``).

The file is written with mode 600 and never overwrites an existing file. Only the names of plain variables
are printed, never values. ``secretEnv`` entries (Secret Manager references) cannot be written to an env
file: only their COUNT is reported (no name, no reference) so they can be re-added from the engine's
configuration.

Usage: recover_deploy_env.py ENGINE_JSON ENV_FILE ENV_BACKUP
Exit code 0 when ENV_FILE was written, 1 otherwise.
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

# Set by Agent Engine / ADK at deploy or run time: never copied back into the env file.
RESERVED = {"GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION", "GOOGLE_CLOUD_QUOTA_PROJECT",
            "GOOGLE_CLOUD_AGENT_ENGINE_ID", "PORT", "K_SERVICE", "K_REVISION", "K_CONFIGURATION"}
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _quote(value: str) -> str:
    """dotenv value: single quotes (literal) when possible, else double quotes with escapes."""
    if "'" not in value and "\n" not in value:
        return f"'{value}'"
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def from_engine(engine_json: Path) -> tuple[list[tuple[str, str]], int]:
    """Plain env variables of the engine, and the number of Secret Manager-backed ones (never their names)."""
    try:
        engine = json.loads(engine_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], 0
    spec = (engine.get("spec") or {}).get("deploymentSpec") or {}
    env = [(str(e.get("name") or ""), str(e.get("value") if e.get("value") is not None else ""))
           for e in spec.get("env") or [] if isinstance(e, dict)]
    env = [(k, v) for k, v in env if _NAME.match(k) and k not in RESERVED]
    managed_refs = sum(1 for e in spec.get("secretEnv") or [] if isinstance(e, dict))
    return env, managed_refs


def write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__.strip().splitlines()[-2], file=sys.stderr)
        return 1
    engine_json, env_file, backup = map(Path, argv)
    if env_file.exists():
        print(f"ENV_FILE already exists: {env_file}; nothing recovered", file=sys.stderr)
        return 1
    if not env_file.parent.is_dir():
        print(f"ENV_FILE directory does not exist: {env_file.parent}", file=sys.stderr)
        return 1
    env, managed_refs = from_engine(engine_json)
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if env:
        lines = [f"# Recovered {stamp} from the deployed engine (spec.deploymentSpec.env) by redeploy.",
                 "# Comments and secret references of the original file are not recoverable; review before use."]
        lines += [f"{k}={_quote(v)}" for k, v in env]
        write_private(env_file, "\n".join(lines) + "\n")
        print(f"ENV_FILE {env_file} was missing: recovered {len(env)} variable(s) from the deployed engine: "
              + ", ".join(k for k, _ in env))
    elif str(backup) not in ("", ".") and backup.is_file():
        write_private(env_file, backup.read_text(encoding="utf-8"))
        print(f"ENV_FILE {env_file} was missing: restored the copy saved by the last redeploy ({backup})")
    else:
        print(f"ENV_FILE {env_file} not found, the deployed engine has no environment variables and there is "
              f"no saved copy ({backup}). Create it from env.example.", file=sys.stderr)
        return 1
    if managed_refs:
        print(f"Warning: the engine also has {managed_refs} Secret Manager variable(s) (spec.deploymentSpec.secretEnv) "
              "that an env file cannot hold; they are not in the recovered file. Re-add them from the engine's "
              "configuration.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
