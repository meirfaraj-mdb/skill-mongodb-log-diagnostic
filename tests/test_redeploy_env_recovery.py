"""redeploy_agent*.sh: a missing ENV_FILE is recovered from the deployed engine, else from the saved copy."""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ("redeploy_agent.sh", "redeploy_agent_no_gateway.sh")


def _exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class RedeployEnvRecovery(unittest.TestCase):
    def run_script(self, script, tmp, env_vars=None, ref_names=None, create_env=False, backup=None):
        repo = tmp / "repo"
        if not repo.exists():
            shutil.copytree(ROOT, repo, ignore=shutil.ignore_patterns(".git", "__pycache__", "tests", "samples",
                                                                      "docs"))
        bin_dir = tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        deployed = tmp / "deployed"
        if deployed.exists():
            deployed.unlink()
        _exe(bin_dir / "python-adk", f"#!/bin/sh\nexec {sys.executable} \"$@\"\n")
        # Fake adk: records the --env_file it received and that file's content.
        _exe(bin_dir / "adk", f"#!{bin_dir / 'python-adk'}\nimport pathlib, sys\n"
                              f"env = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--env_file='))\n"
                              f"pathlib.Path({str(deployed)!r}).write_text(pathlib.Path(env).read_text())\n")
        _exe(bin_dir / "gcloud", "#!/bin/sh\necho token\n")
        spec = {"deploymentSpec": {}}
        if script == "redeploy_agent.sh":
            spec["deploymentSpec"]["agentGatewayConfig"] = {"x": 1}
        if env_vars is not None:
            spec["deploymentSpec"]["env"] = [{"name": k, "value": v} for k, v in env_vars.items()]
        if ref_names:  # Secret Manager-backed variables: the script only counts the entries
            spec["deploymentSpec"]["secretEnv"] = [{"name": n} for n in ref_names]
        (tmp / "engine.json").write_text(json.dumps({"spec": spec}))
        _exe(bin_dir / "curl", f"#!/bin/sh\ncat {tmp / 'engine.json'}\n")
        env_file = tmp / "deploy.env"
        if create_env:
            env_file.write_text("MONGODB_LOG_DIAG_INPUT_MODE=existing_bucket\n")
        env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "PROJECT": "p", "REGION": "r",
               "ENGINE_ID": "1", "GATEWAY": "g", "DISPLAY_NAME": "d", "ENV_FILE": str(env_file),
               "ENV_BACKUP_DIR": str(backup if backup is not None else tmp / "backup")}
        proc = subprocess.run(["sh", script], cwd=repo, env=env, capture_output=True, text=True, timeout=120)
        return proc, env_file, deployed.read_text() if deployed.exists() else None

    def test_recovers_from_deployed_engine(self):
        for script in SCRIPTS:
            with self.subTest(script=script), tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)
                proc, env_file, deployed = self.run_script(
                    script, tmp, env_vars={"MONGODB_LOG_DIAG_INPUT_MODE": "existing_bucket",
                                           "MONGODB_LOG_DIAG_JIRA_ASSIGNEE": "Meir O'Faraj",
                                           "GOOGLE_CLOUD_PROJECT": "p"},
                    ref_names=["MONGODB_LOG_DIAG_VAULT_REF"])
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("recovered 2 variable(s) from the deployed engine", proc.stdout)
                self.assertNotIn("existing_bucket", proc.stdout + proc.stderr)  # names only, no values
                self.assertIn("1 Secret Manager variable(s)", proc.stderr)
                self.assertNotIn("MONGODB_LOG_DIAG_VAULT_REF", proc.stdout + proc.stderr)  # count only
                text = env_file.read_text()
                self.assertIn("MONGODB_LOG_DIAG_INPUT_MODE='existing_bucket'", text)
                self.assertIn('MONGODB_LOG_DIAG_JIRA_ASSIGNEE="Meir O\'Faraj"', text)
                self.assertNotIn("GOOGLE_CLOUD_PROJECT", text)
                self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
                self.assertEqual(deployed, text)
                # The successful deploy saved a private copy for the next time.
                self.assertEqual((tmp / "backup" / "p-r-1.env").read_text(), text)

    def test_falls_back_to_saved_copy(self):
        for script in SCRIPTS:
            with self.subTest(script=script), tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)
                proc, env_file, _ = self.run_script(script, tmp, create_env=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                saved = tmp / "backup" / "p-r-1.env"
                self.assertEqual(saved.read_text(), "MONGODB_LOG_DIAG_INPUT_MODE=existing_bucket\n")
                env_file.unlink()
                proc, env_file, deployed = self.run_script(script, tmp)  # engine has no env vars
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("restored the copy saved by the last redeploy", proc.stdout)
                self.assertEqual(deployed, "MONGODB_LOG_DIAG_INPUT_MODE=existing_bucket\n")

    def test_nothing_to_recover_cancels_deploy(self):
        for script in SCRIPTS:
            with self.subTest(script=script), tempfile.TemporaryDirectory() as tmp:
                proc, env_file, deployed = self.run_script(script, Path(tmp), backup="")
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("Create it from env.example", proc.stderr)
                self.assertFalse(env_file.exists())
                self.assertIsNone(deployed)

    def test_existing_env_file_is_used_unchanged(self):
        for script in SCRIPTS:
            with self.subTest(script=script), tempfile.TemporaryDirectory() as tmp:
                proc, env_file, deployed = self.run_script(
                    script, Path(tmp), env_vars={"MONGODB_LOG_DIAG_INPUT_MODE": "other"}, create_env=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertNotIn("recovered", proc.stdout)
                self.assertEqual(deployed, "MONGODB_LOG_DIAG_INPUT_MODE=existing_bucket\n")


if __name__ == "__main__":
    unittest.main()
