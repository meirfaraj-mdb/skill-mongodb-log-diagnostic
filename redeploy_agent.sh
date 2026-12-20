#!/bin/sh
# Run from the repository root. Update an EXISTING Agent Engine that is bound to an egress gateway.
# Packages the same source layout as redeploy_agent_no_gateway.sh (ADK entry point + bundled agent/
# and skills/ under _shared/).
set -eu
: "${PROJECT:?Set PROJECT}"
: "${REGION:?Set REGION}"
: "${ENGINE_ID:?Set ENGINE_ID to the gateway-bound engine}"
: "${GATEWAY:?Set GATEWAY to the bound egress gateway name}"
: "${DISPLAY_NAME:?Set DISPLAY_NAME}"
: "${ENV_FILE:=$PWD/mongodb_log_diagnostic_deploy.env}"
# Copy of the env file saved after each successful redeploy (outside the repository). When ENV_FILE is
# missing it is recreated from the deployed engine's variables, else from this copy.
# ENV_BACKUP_DIR= (empty) disables the copy.
: "${ENV_BACKUP_DIR=${XDG_CONFIG_HOME:-${HOME:-/tmp}/.config}/mongodb-log-diagnostic}"
ENV_BACKUP=${ENV_BACKUP_DIR:+$ENV_BACKUP_DIR/${PROJECT}-${REGION}-${ENGINE_ID}.env}
: "${AGENT_DIR:=google_adk_agent}"
: "${ADK_BIN:=adk}"
for tool in "$ADK_BIN" python3 gcloud curl; do
  command -v "$tool" >/dev/null 2>&1 || { echo "Missing command: $tool" >&2; exit 1; }
done
[ -f "$AGENT_DIR/agent.py" ] && [ -f "$AGENT_DIR/requirements.txt" ] && [ -d agent ] && [ -d skills ] \
  && [ -f scripts/recover_deploy_env.py ] || {
  echo 'Run from repository root with ADK package (agent.py, requirements.txt), agent/, skills/ and scripts/.' >&2
  exit 1
}
# google-cloud-aiplatform 2.x broke the gateway engine (the run stopped after "Trend alerts" and the
# container shut down without the cluster summary); 1.x works. Refuse to deploy with the 2.x SDK.
ADK_PY=$(sed -n '1s/^#![[:space:]]*//p' "$(command -v "$ADK_BIN")" 2>/dev/null | cut -d' ' -f1 || true)
case "$(basename "${ADK_PY:-x}")" in python*) [ -x "$ADK_PY" ] || ADK_PY=python3 ;; *) ADK_PY=python3 ;; esac
AIPLATFORM_VERSION=$("$ADK_PY" -c 'from importlib.metadata import version; print(version("google-cloud-aiplatform"))' 2>/dev/null || true)
case "$AIPLATFORM_VERSION" in
  1.*) echo "google-cloud-aiplatform $AIPLATFORM_VERSION (1.x) for $ADK_BIN" ;;
  "") echo "Warning: google-cloud-aiplatform not found for $ADK_PY; deploy with the 1.x SDK (see $AGENT_DIR/requirements.txt)" >&2 ;;
  *) echo "google-cloud-aiplatform $AIPLATFORM_VERSION found for $ADK_BIN; this agent needs 1.x:" >&2
     echo "  pip install 'google-cloud-aiplatform[agent_engines]>=1.148.1,<2'" >&2; exit 1 ;;
esac
TMP_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/mongodb-gateway.XXXXXXXX")
chmod 700 "$TMP_ROOT"
trap 'rm -rf "$TMP_ROOT"' 0
trap 'exit 130' INT
trap 'exit 143' HUP TERM

# Refuse to update an engine WITHOUT a gateway binding (use redeploy_agent_no_gateway.sh for that one).
curl -fsS -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  "https://${REGION}-aiplatform.googleapis.com/v1/projects/${PROJECT}/locations/${REGION}/reasoningEngines/${ENGINE_ID}" \
  > "$TMP_ROOT/engine.json"
python3 - "$TMP_ROOT/engine.json" <<'CHECK_ENGINE'
import json, sys
with open(sys.argv[1]) as f:
    engine = json.load(f)
if not engine.get('spec', {}).get('deploymentSpec', {}).get('agentGatewayConfig'):
    raise SystemExit('Target engine has no gateway binding. Use redeploy_agent_no_gateway.sh for this engine ID.')
CHECK_ENGINE

# Missing ENV_FILE: recover the previous one (deployed engine variables, else the last saved copy).
if [ ! -f "$ENV_FILE" ]; then
  python3 scripts/recover_deploy_env.py "$TMP_ROOT/engine.json" "$ENV_FILE" "$ENV_BACKUP" || exit 1
fi

# One source package for ADK 1.x; staging avoids the agent.py/agent-directory collision and bundles
# the shared pipeline (agent/) and skills/ that the tools import at run time.
STAGED_AGENT="$TMP_ROOT/$(basename "$AGENT_DIR")"
python3 - "$AGENT_DIR" "$STAGED_AGENT" <<'STAGE_SOURCE'
"""Stage shared dependencies inside ADK's single source package; no repo edits."""
import ast
from pathlib import Path
import shutil
import sys

source, target = map(Path, sys.argv[1:3])
repo = Path.cwd()
ignored = shutil.ignore_patterns('.git', '.venv*', '__pycache__', '*.pyc', '.adk', '.env*', '*.pem', '*.key', '*secret*', '*credentials*', '.gitignore', '.gcloudignore', '.ae_ignore')
shutil.copytree(source, target, ignore=ignored)
if (target / '_shared').exists():
    raise SystemExit(f'Staging conflict: {target / "_shared"}')
(target / '_shared').mkdir()
for name in ('agent', 'skills'):
    shutil.copytree(repo / name, target / '_shared' / name, ignore=ignored)
# Preserve the original entry point. Add import resolution before its imports,
# but after any module docstring and __future__ declarations.
entry = target / 'agent.py'
text = entry.read_text(encoding='utf-8')
tree = ast.parse(text)
line = 0
for i, node in enumerate(tree.body):
    if (i == 0 and isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)) or (isinstance(node, ast.ImportFrom) and node.module == '__future__'):
        line = node.end_lineno
    else:
        break
lines = text.splitlines(keepends=True)
bootstrap = '\n# Generated staging-only import path for bundled shared packages.\nimport sys as _stage_sys\nfrom pathlib import Path as _StagePath\n_stage_sys.path.insert(0, str(_StagePath(__file__).resolve().parent / "_shared"))\n'
lines.insert(line, bootstrap)
entry.write_text(''.join(lines), encoding='utf-8')
ast.parse(entry.read_text(encoding='utf-8'))
for required in ('__init__.py', 'agent.py', 'requirements.txt', '_shared/agent/handler.py',
                 '_shared/agent/skills.py'):
    if not (target / required).is_file():
        raise SystemExit(f'Missing staged file: {required}')
# Every file the pipeline reads from the bundled skills (agent/skills.py EXPECTED_SKILL_FILES).
import importlib.util as _ilu
_spec = _ilu.spec_from_file_location('_staged_skills', target / '_shared' / 'agent' / 'skills.py')
_skills = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(_skills)
_missing = _skills.inventory(target / '_shared' / 'skills')['missing']
if _missing:
    for _item in _missing:
        print(f"Missing staged skill file: {_item['file']} ({_item['effect']})", file=sys.stderr)
    raise SystemExit(f'{len(_missing)} skill file(s) missing from skills/: deployment cancelled')
print(f"Staged skills: {', '.join(_skills.EXPECTED_SKILL_FILES)}")
print('Staged ADK entry point, shared agent package, and skills.')
STAGE_SOURCE

"$ADK_BIN" deploy agent_engine \
  "--project=$PROJECT" "--region=$REGION" "--agent_engine_id=$ENGINE_ID" \
  "--display_name=$DISPLAY_NAME" \
  "--env_file=$ENV_FILE" \
  "--requirements_file=$STAGED_AGENT/requirements.txt" \
  "$STAGED_AGENT"
# Keep a private copy of the env file used, for the next redeploy if ENV_FILE goes missing.
if [ -n "$ENV_BACKUP_DIR" ] && (umask 077 && mkdir -p "$ENV_BACKUP_DIR" && cp "$ENV_FILE" "$ENV_BACKUP"); then
  echo "Saved a copy of the env file: $ENV_BACKUP"
else
  echo "Warning: could not save a copy of the env file to $ENV_BACKUP_DIR" >&2
fi
echo 'Redeployed the gateway engine. Invoke a minimal session and inspect runtime logs.'
