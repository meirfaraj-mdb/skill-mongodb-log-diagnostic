"""Redaction of credentials in anything printed or stored by the pipeline (CodeQL py/clear-text-*).

Secrets (Jira PAT / API token, Slack bot token / webhook URL / channel of the Slack secret, Atlas keys)
are only used to authenticate requests; results, logs and files must never contain them."""
from __future__ import annotations

import json
import re

_SECRET_KEY = re.compile(r"token|secret|password|passwd|private_key|api_key|webhook|authorization|credential|"
                         r"jira_pat|^pat$", re.I)
_SECRET_VALUE = re.compile(r"xox[abposr]-[0-9A-Za-z-]+|https://hooks\.slack\.com/\S+|"
                           r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}|\bBasic\s+[A-Za-z0-9+/]{16,}={0,2}")
REDACTED = "[REDACTED]"


def redact_text(text: str) -> str:
    """Mask Slack tokens, webhook URLs and Authorization header values in free text."""
    return _SECRET_VALUE.sub(REDACTED, text)


def redact(value):
    """Copy of ``value`` without credentials: string values of secret-named keys are masked (counts such as
    ``input_tokens`` are kept) and token-like strings are redacted anywhere.

    Used for every result that is printed (handler / resilient_run ``--print-result``)."""
    if isinstance(value, dict):
        return {k: (REDACTED if isinstance(k, str) and _SECRET_KEY.search(k) and isinstance(v, str) and v
                    else redact(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def dumps(value, **kwargs) -> str:
    """``json.dumps`` of the redacted value (for printed results)."""
    return json.dumps(redact(value), **kwargs)
