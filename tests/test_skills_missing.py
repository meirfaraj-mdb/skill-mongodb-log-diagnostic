"""Missing or broken bundled skills: real errors, one inventory line, warnings, deploy staging check."""
import importlib
import importlib.util
import logging
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import skills  # noqa: E402

LOGGER = "mongodb_log_agent"


def _copy_skills(dst: Path) -> Path:
    shutil.copytree(ROOT / "skills", dst / "skills", ignore=shutil.ignore_patterns("__pycache__"))
    return dst / "skills"


class LoaderDoesNotCacheBrokenModules(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "report-pdf" / "scripts").mkdir(parents=True)
        self.script = self.tmp / "report-pdf" / "scripts" / "report_pdf.py"
        self.env = patch.dict(os.environ, {"SKILLS_DIR": str(self.tmp)})
        self.env.start()
        sys.modules.pop("skill_report_pdf_report_pdf", None)

    def tearDown(self):
        self.env.stop()
        sys.modules.pop("skill_report_pdf_report_pdf", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_import_error_is_raised_every_time_then_recovers(self):
        self.script.write_text("import not_installed_pkg_xyz\ndef available():\n    return True\n")
        for _ in range(2):
            with self.assertRaises(ModuleNotFoundError):
                skills.load_skill_module("report-pdf", "report_pdf")
            self.assertNotIn("skill_report_pdf_report_pdf", sys.modules)
        self.script.write_text("def available():\n    return True\n")
        self.assertTrue(skills.load_skill_module("report-pdf", "report_pdf").available())

    def test_missing_script(self):
        sys.modules.pop("skill_notification_preview_notification_preview", None)  # cached by other tests
        with self.assertRaisesRegex(FileNotFoundError, "Skill script not found"):
            skills.load_skill_module("notification-preview", "notification_preview")


class Inventory(unittest.TestCase):
    def test_repo_bundle_is_complete(self):
        inv = skills.inventory(ROOT / "skills")
        self.assertEqual(inv["missing"], [])
        self.assertEqual(sorted(inv["present"]), sorted(skills.EXPECTED_SKILL_FILES))
        self.assertEqual(len(skills.EXPECTED_SKILL_FILES), 9)

    def test_missing_files_are_listed_with_effect(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _copy_skills(Path(tmp))
            shutil.rmtree(root / "report-pdf")
            (root / "mongodb-log-diagnostic/references/offline-mongodb-server-cves.json").unlink()
            inv = skills.inventory(root)
            self.assertNotIn("report-pdf", inv["present"])
            self.assertNotIn("mongodb-log-diagnostic", inv["present"])
            files = {Path(m["file"]).name: m["effect"] for m in inv["missing"]}
            self.assertEqual(set(files), {"report_pdf.py", "offline-mongodb-server-cves.json"})
            self.assertIn("PDF export skipped", files["report_pdf.py"])

    def test_log_inventory_once_with_a_warning_per_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _copy_skills(Path(tmp))
            shutil.rmtree(root / "notification-preview")
            with patch.dict(os.environ, {"SKILLS_DIR": str(root)}), patch.object(skills, "_inventory_logged", False):
                with self.assertLogs(LOGGER, level="INFO") as logs:
                    skills.log_inventory()
                self.assertIsNone(skills.log_inventory())  # second call: nothing
            text = "\n".join(logs.output)
            self.assertIn("Skills present", text)
            self.assertIn("WARNING", text)
            self.assertIn("notification_preview.py -> Slack/Jira preview images not rendered", text)

    def test_log_inventory_never_raises(self):
        with patch.object(skills, "_inventory_logged", False), \
                patch.object(skills, "inventory", side_effect=RuntimeError("boom")), \
                self.assertLogs(LOGGER, level="WARNING") as logs:
            self.assertIsNone(skills.log_inventory())
        self.assertIn("Skills inventory failed", logs.output[0])


class QuietPathsNowWarn(unittest.TestCase):
    def test_server_cve_catalog_unavailable(self):
        # Load the real file: other tests replace sys.modules["agent.offline_cve"] with a stub.
        spec = importlib.util.spec_from_file_location("agent._offline_cve_real", ROOT / "agent/offline_cve.py")
        offline_cve = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(offline_cve)
        with patch.object(offline_cve, "load_server_catalog", side_effect=FileNotFoundError("gone")), \
                self.assertLogs(LOGGER, level="WARNING") as logs:
            out = offline_cve.check_server({})
        self.assertEqual(out["status"], "catalog_unavailable")
        self.assertIn("server CVE review skipped", logs.output[0])

    def test_optional_reference_missing(self):
        from agent import report_stage
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            self.assertEqual(report_stage._optional_skill_texts("references/does-not-exist.md"), [])
        self.assertIn("not added to the system prompt", logs.output[0])

    def _store(self):
        class Store:
            def __init__(self):
                self.data = {}
            def exists(self, key):
                return key in self.data
            def get_text(self, key):
                return self.data[key]
            def put_text(self, key, text, content_type=None):
                self.data[key] = text
                return key
        return Store()

    def test_preview_render_without_skill(self):
        from agent import notification_previews as np
        from agent.common import Layout
        layout = Layout.from_config({"prefix": "p", "results_prefix": "p", "cluster_name": "c"})
        settings = {"slack_mode": "post", "jira_mode": "off", "slack_priorities": ["P1"]}
        with patch.object(np, "_skill", side_effect=FileNotFoundError("Skill script not found")), \
                self.assertLogs(LOGGER, level="WARNING") as logs:
            status = np.render(self._store(), layout, "2026-11-30", settings, {}, {"slack": {"text": "x"}})
        self.assertTrue(status["slack"].startswith("unavailable: notification-preview skill not found"))
        self.assertIn("notification-preview skill not loadable", "\n".join(logs.output))

    def test_preview_section_without_skill(self):
        from agent import notification_previews as np
        from agent.common import Layout
        layout = Layout.from_config({"prefix": "p", "results_prefix": "p", "cluster_name": "c"})
        store = self._store()
        store.put_text(layout.cluster_report("2026-11-30", np.STORE_FILE),
                       '{"slack": {"image": null, "reason": "no skill"}}')
        with patch.object(np, "_skill", side_effect=FileNotFoundError("gone")), \
                self.assertLogs(LOGGER, level="WARNING") as logs:
            section = np.section(store, layout, "2026-11-30")
        self.assertIn("Preview not available: no skill", section)
        self.assertIn("reasons only", logs.output[0])


class DeployScriptsCheckEverySkill(unittest.TestCase):
    """Run each redeploy script on a repo copy with fake adk/gcloud/curl; stop at the staging check."""

    def run_script(self, script: str, remove: str | None):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            repo = tmp / "repo"
            ignore = shutil.ignore_patterns(".git", "__pycache__", "tests", "samples", "docs")
            shutil.copytree(ROOT, repo, ignore=ignore)
            if remove:
                target = repo / remove
                shutil.rmtree(target) if target.is_dir() else target.unlink()
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            deployed = tmp / "deployed"

            def exe(name, text):
                (bin_dir / name).write_text(text)
                (bin_dir / name).chmod((bin_dir / name).stat().st_mode | stat.S_IEXEC)
            exe("python-adk", f"#!/bin/sh\nexec {sys.executable} \"$@\"\n")
            exe("adk", f"#!{bin_dir / 'python-adk'}\nimport pathlib\npathlib.Path({str(deployed)!r}).write_text('x')\n")
            exe("gcloud", "#!/bin/sh\necho token\n")
            gateway = "agentGatewayConfig" if script == "redeploy_agent.sh" else "none"
            exe("curl", f"#!/bin/sh\necho '{{\"spec\": {{\"deploymentSpec\": {{\"{gateway}\": {{\"x\": 1}}}}}}}}'\n")
            env_file = tmp / "deploy.env"
            env_file.write_text("MONGODB_LOG_DIAG_INPUT_MODE=existing_bucket\n")
            env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "PROJECT": "p", "REGION": "r",
                   "ENGINE_ID": "1", "GATEWAY": "g", "DISPLAY_NAME": "d", "ENV_FILE": str(env_file),
                   "ENV_BACKUP_DIR": str(tmp / "backup")}
            proc = subprocess.run(["sh", script], cwd=repo, env=env, capture_output=True, text=True, timeout=120)
            return proc, deployed.exists()

    def test_missing_skill_cancels_deploy(self):
        for script in ("redeploy_agent.sh", "redeploy_agent_no_gateway.sh"):
            with self.subTest(script=script):
                proc, deployed = self.run_script(script, "skills/report-pdf")
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("Missing staged skill file:", proc.stderr)
                self.assertIn("report_pdf.py (PDF export skipped (warning))", proc.stderr)
                self.assertIn("deployment cancelled", proc.stderr)
                self.assertFalse(deployed)

    def test_complete_bundle_deploys(self):
        for script in ("redeploy_agent.sh", "redeploy_agent_no_gateway.sh"):
            with self.subTest(script=script):
                proc, deployed = self.run_script(script, None)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("Staged skills: gcp-storage, aws-storage", proc.stdout)
                self.assertTrue(deployed)


if __name__ == "__main__":
    unittest.main()
