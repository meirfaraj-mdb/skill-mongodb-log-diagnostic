"""Guard against drift between the GCP requirement lists.

The Agent Engine (ADK) deployment installs google_adk_agent/requirements.txt,
not requirements-gcp.txt. Any package added to requirements-gcp.txt (e.g.
reportlab for the PDF export) must also be listed there, otherwise the
feature is silently skipped at runtime on Agent Engine.
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GCP_REQUIREMENTS = ROOT / "requirements-gcp.txt"
ADK_REQUIREMENTS = ROOT / "google_adk_agent" / "requirements.txt"
AWS_REQUIREMENTS = ROOT / "requirements-aws.txt"
SAMPLE_SCRIPT = ROOT / "samples" / "macos-local-atlas-folder-test.sh"
_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _package_names(path: Path) -> set[str]:
    names = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        match = _NAME.match(line)
        if match:
            names.add(re.sub(r"[-_.]+", "-", match.group(1)).lower())
    return names


class RequirementsSyncTest(unittest.TestCase):
    def test_adk_requirements_cover_gcp_requirements(self):
        missing = _package_names(GCP_REQUIREMENTS) - _package_names(ADK_REQUIREMENTS)
        self.assertFalse(
            missing,
            f"{ADK_REQUIREMENTS.relative_to(ROOT)} is missing packages from "
            f"{GCP_REQUIREMENTS.relative_to(ROOT)}: {sorted(missing)}",
        )

    def test_pdf_export_dependency_is_packaged_for_agent_engine(self):
        self.assertIn("reportlab", _package_names(ADK_REQUIREMENTS))

    def test_sample_script_installs_the_packages_every_report_provider_needs(self):
        # Packages in both cloud lists do not depend on the provider: the script must install them before choosing one.
        needed = _package_names(AWS_REQUIREMENTS) & _package_names(GCP_REQUIREMENTS)
        self.assertLessEqual({"matplotlib", "reportlab"}, needed)
        script = SAMPLE_SCRIPT.read_text(encoding="utf-8")
        common = script[script.index('note "Creating Python environment"'):script.index('case "$REPORT_PROVIDER" in\n  bedrock)\n    pip_install')]
        installed = {name.lower() for name in re.findall(r"^pip_install '([A-Za-z0-9._-]+)", common, re.M)}
        self.assertFalse(needed - installed, f"not installed by {SAMPLE_SCRIPT.name}: {sorted(needed - installed)}")


if __name__ == "__main__":
    unittest.main()
