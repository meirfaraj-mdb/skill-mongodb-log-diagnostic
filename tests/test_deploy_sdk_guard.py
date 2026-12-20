"""Agent Engine deploy: google-cloud-aiplatform 1.x only, no leftover gateway TLS/certificate scaffolding.

With google-cloud-aiplatform 2.x the gateway-bound engine stopped after "Trend alerts" and the
container shut down without the cluster summary; rolling back to 1.x fixed it.
"""
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ("redeploy_agent.sh", "redeploy_agent_no_gateway.sh")


def _exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class AiplatformPin(unittest.TestCase):
    def test_requirements_pin_aiplatform_1x(self):
        lines = (ROOT / "google_adk_agent/requirements.txt").read_text().splitlines()
        pin = next(l for l in lines if l.startswith("google-cloud-aiplatform"))
        self.assertIn("<2", pin)
        self.assertFalse(any(l.lower().startswith("google-cloud-agentplatform") for l in lines))


class NoTlsScaffolding(unittest.TestCase):
    def test_removed_files(self):
        for name in ("google_adk_agent/tls_diagnostics.py", "google_adk_agent/tls_bootstrap.py",
                     "google_adk_agent/gateway-root.pem", "README-deploy.md", "prepare_gateway_ca.py"):
            self.assertFalse((ROOT / name).exists(), name)

    def test_no_references(self):
        pattern = re.compile(r"tls_diagnostics|log_gateway_tls_trust|GATEWAY_CA_SHA256|tls_bootstrap|"
                             r"Gateway TLS trust|README-deploy")
        for name in ("google_adk_agent/agent.py", *SCRIPTS, "env.example", "README.md",
                     "architecture_and_agent_spec.md", "samples/README.md"):
            self.assertIsNone(pattern.search((ROOT / name).read_text()), name)


class DeployScriptsRefuseAiplatform2(unittest.TestCase):
    def run_script(self, script: str, sdk_version: str):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            calls = tmp / "calls"
            # The adk CLI's own interpreter is the one asked for the SDK version.
            _exe(bin_dir / "python-adk", f"#!/bin/sh\necho {sdk_version}\n")
            _exe(bin_dir / "adk", f"#!{bin_dir / 'python-adk'}\n")
            for tool in ("gcloud", "curl"):
                _exe(bin_dir / tool, f"#!/bin/sh\necho {tool} >> {calls}\nexit 1\n")
            env_file = tmp / "deploy.env"
            env_file.write_text("MONGODB_LOG_DIAG_INPUT_MODE=existing_bucket\n")
            env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "PROJECT": "p", "REGION": "r",
                   "ENGINE_ID": "1", "GATEWAY": "g", "DISPLAY_NAME": "d", "ENV_FILE": str(env_file),
                   "ENV_BACKUP_DIR": str(tmp / "backup")}
            proc = subprocess.run(["sh", str(ROOT / script)], cwd=ROOT, env=env, capture_output=True, text=True,
                                  timeout=60)
            return proc, calls.read_text() if calls.exists() else ""

    def test_2x_is_refused_before_any_cloud_call(self):
        for script in SCRIPTS:
            with self.subTest(script=script):
                proc, calls = self.run_script(script, "2.3.0")
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn("google-cloud-aiplatform 2.3.0", proc.stderr)
                self.assertIn("<2", proc.stderr)
                self.assertEqual(calls, "")

    def test_1x_passes_the_guard(self):
        for script in SCRIPTS:
            with self.subTest(script=script):
                proc, calls = self.run_script(script, "1.148.1")
                self.assertIn("google-cloud-aiplatform 1.148.1 (1.x)", proc.stdout)
                self.assertNotEqual(calls, "")  # went on to the (fake, failing) cloud calls


if __name__ == "__main__":
    unittest.main()
