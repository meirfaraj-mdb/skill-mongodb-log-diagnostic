"""Build a config the way production does: settings in MONGODB_LOG_DIAG_* env vars, only credentials in the payload."""
import os
from unittest.mock import patch

from agent import providers


def make_config(settings: dict, cloud: str = "local") -> dict:
    creds = {k: v for k, v in settings.items() if k in providers._CREDENTIAL_FIELDS}
    env = {"MONGODB_LOG_DIAG_" + providers._ENV_FIELDS[k]: str(v)
           for k, v in settings.items() if k not in creds and k in providers._ENV_FIELDS}
    unknown = set(settings) - set(creds) - set(providers._ENV_FIELDS)
    with patch.dict(os.environ, env):
        cfg = providers.normalize_config(creds, cloud)
    cfg.update({k: settings[k] for k in unknown})  # test-only keys without an env variable
    return cfg
