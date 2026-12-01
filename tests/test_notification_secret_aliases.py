"""NOTIFICATION_SECRET_ID can reference an existing {site,email,api_token} Jira secret unchanged.

All identifiers below are placeholders (RFC 2606 example domains, fake project and secret names).
"""
import json
import os
import sys
import tempfile
import unittest
from base64 import b64decode
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import notifications as n  # noqa: E402

SITE = "https://jira.example.com"
EMAIL = "jira-bot@example.com"
API_TOKEN = "fake-api-token"
SHARED = {"site": SITE, "email": EMAIL, "api_token": API_TOKEN}
SECRET_ID = "projects/example-project/secrets/example-jira-secret/versions/latest"


def _settings():
    return {"jira": {"base_url": SITE, "deployment": "cloud"}, "timeout": 5}


class SecretAliasTests(unittest.TestCase):
    def _load_file(self, payload):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "notifications.json"
            path.write_text(json.dumps(payload))
            with patch.dict(os.environ, {"NOTIFICATION_CONFIG_FILE": str(path)}, clear=True):
                return n.load_secrets({})

    def test_shared_secret_shape_is_accepted_and_mapped(self):
        secrets = self._load_file(SHARED)
        self.assertEqual(secrets, {"jira_email": EMAIL, "jira_api_token": API_TOKEN})
        self.assertNotIn("site", secrets)

    def test_gcp_secret_reference_is_used_unchanged(self):
        storage = MagicMock()
        storage.load_secret.return_value = dict(SHARED)
        with patch.dict(os.environ, {"NOTIFICATION_SECRET_ID": SECRET_ID}, clear=True), \
                patch("agent.skills.gcp_storage", return_value=storage):
            secrets = n.load_secrets({}, cloud="gcp")
        storage.load_secret.assert_called_once_with(SECRET_ID)
        self.assertEqual(secrets["jira_email"], EMAIL)
        self.assertEqual(secrets["jira_api_token"], API_TOKEN)

    def test_jira_client_builds_basic_auth_from_aliases(self):
        client = n.JiraClient(_settings(), self._load_file(SHARED), http=lambda *a: (200, {}))
        scheme, token = client.headers["Authorization"].split(" ", 1)
        self.assertEqual(scheme, "Basic")
        self.assertEqual(b64decode(token).decode(), f"{EMAIL}:{API_TOKEN}")

    def test_canonical_keys_still_work(self):
        payload = {"jira_email": EMAIL, "jira_api_token": API_TOKEN, "jira_pat": "fake-pat"}
        self.assertEqual(self._load_file(payload), payload)

    def test_conflicting_alias_and_canonical_rejected(self):
        with self.assertRaises(ValueError):
            self._load_file({"email": EMAIL, "jira_email": "other@example.com", "api_token": API_TOKEN})

    def test_unknown_keys_still_rejected(self):
        with self.assertRaises(ValueError):
            self._load_file({"email": EMAIL, "api_token": API_TOKEN, "bucket": "not-allowed"})


if __name__ == "__main__":
    unittest.main()
