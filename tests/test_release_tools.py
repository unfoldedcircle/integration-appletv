"""Tests of tools/release.py and tools/licenses.py with copies of the scripts in a temporary git repository."""

import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parent.parent / "tools"
LICENSES = "THIRD_PARTY_LICENSES.md"
PULL = "https://github.com/unfoldedcircle/integration-appletv/pull"
CHANGELOG = f"""# Changelog

## Unreleased
_Changes in the next release_

### Added
- A new button,
  described in two lines ([#2]({PULL}/2)).

### Fixed
- Volume:
  - Nested entry.

---

## v0.9.0 - 2026-01-02
### Added
- First release.
"""

MAIN_METADATA = """License: MIT
Requires-Dist: test-child>=1
Requires-Dist: test-fast; extra == "fast"
Requires-Dist: test-slow; extra == "slow"
Requires-Dist: test-old; python_version < "3"
Project-URL: Homepage, https://example.com
Project-URL: Source, https://example.com/source"""


class ToolsTestCase(unittest.TestCase):
    """Base class with a project in a temporary directory, and packages which only exist there."""

    def setUp(self):
        """Create the project."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "project"
        self.site = Path(temp.name) / "site"
        (self.root / "tools").mkdir(parents=True)
        for name in ("release.py", "licenses.py"):
            shutil.copy(TOOLS / name, self.root / "tools")
        self.requirements = self.root / "requirements.txt"
        self.requirements.write_text("test-main==1.0  # comment\n", encoding="utf-8")
        self.package("test_main", "1.0", "License-Expression: MIT", {"LICENSE": "Main text"})

    def package(self, name, version, metadata, files):
        """Create an installed package with license files."""
        info = self.site / f"{name}-{version}.dist-info"
        (info / "licenses").mkdir(parents=True)
        header = f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\nSummary: About {name}\n"
        (info / "METADATA").write_text(f"{header}{metadata}\n", encoding="utf-8")
        for file, text in files.items():
            (info / "licenses" / file).write_text(text, encoding="utf-8")
        record = [str(file.relative_to(self.site)) for file in info.rglob("*") if file.is_file()]
        (info / "RECORD").write_text("".join(f"{file},,\n" for file in record), encoding="utf-8")

    def run_tool(self, *args, ok=True):
        """Run a script and return its output."""
        env = {**os.environ, "PYTHONPATH": str(self.site)}
        result = subprocess.run(
            [sys.executable, *args], cwd=self.root, env=env, capture_output=True, text=True, check=False
        )
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result.stdout + result.stderr


class LicensesTest(ToolsTestCase):
    """Tests of tools/licenses.py."""

    def licenses(self, *, ok=True):
        """Create the license file and return its text, or the error."""
        output = self.run_tool("tools/licenses.py", ok=ok)
        return (self.root / LICENSES).read_text(encoding="utf-8") if ok else output

    def test_lists_the_dependencies_of_the_requirements(self):
        """Dependencies are included with extras and markers, other installed packages are not."""
        self.requirements.write_text("# comment\ntest-main[fast]==1.0\n", encoding="utf-8")
        shutil.rmtree(self.site)
        self.package("test_main", "1.0", MAIN_METADATA, {"LICENSE": "Main text", "NOTICE": "Main notice"})
        classifier = "Classifier: License :: OSI Approved :: BSD License\nRequires-Dist: test-main"
        self.package("test_child", "2.0", classifier, {"COPYING": "```\nChild text\n```"})
        self.package("test_fast", "3.0", "License-Expression: MIT-0", {"LICENSE.txt": "Fast text"})
        self.package("test_other", "4.0", "License: MIT", {"LICENSE": "Other text"})

        text = self.licenses()

        self.assertIn(
            "#### test_child 2.0\nAbout test_child  \nLicense: BSD License  \n"
            "This software may be included in this product and a copy of the source code may be downloaded from: "
            "https://pypi.org/project/test_child/.\n\n````\n```\nChild text\n```\n````\n\n#### test_fast 3.0\n",
            text,
        )
        self.assertIn("https://example.com/source.\n\n```\nMain text\n```\n\n```\nMain notice\n```\n", text)
        self.assertEqual(text.count("#### "), 3)

    def test_fails_without_a_license_or_a_package(self):
        """A package without license, or which is not installed, is an error."""
        self.requirements.write_text("test-main\ntest-notice\ntest-unknown\ntest-missing\n", encoding="utf-8")
        self.package("test_notice", "1.0", "License: MIT", {"NOTICE": "Only a notice"})
        self.package("test_unknown", "1.0", "", {"LICENSE": "Text"})
        output = self.licenses(ok=False)
        self.assertIn("test-missing: not installed", output)
        self.assertIn("test_notice 1.0: no license text", output)
        self.assertIn("test_unknown 1.0: no license identifier", output)
        self.assertFalse((self.root / LICENSES).exists())


class ReleaseTest(ToolsTestCase):
    """Tests of tools/release.py."""

    def setUp(self):
        """Create a git repository with a release and changes."""
        super().setUp()
        self.changelog = self.root / "CHANGELOG.md"
        self.changelog.write_text(CHANGELOG, encoding="utf-8")
        self.write_driver({"driver_id": "test", "version": "0.9.0", "name": {"en": "Tést"}, "release_date": "2026"})
        self.git("init", "-q")
        self.commit("build: release v0.9.0")
        self.git("tag", "v0.9.0")
        for subject in ("feat: button (#2)", "fix: volume (#22)", "direct change"):
            self.commit(subject)

    def git(self, *args):
        """Run git without the configuration of the user."""
        config = ("user.name=t", "user.email=t@localhost", "commit.gpgsign=false", "tag.gpgsign=false")
        options = [option for value in config for option in ("-c", value)]
        subprocess.run(["git", *options, *args], cwd=self.root, check=True)

    def commit(self, subject):
        """Commit all files."""
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", subject)

    def write_driver(self, driver):
        """Write driver.json."""
        (self.root / "driver.json").write_text(json.dumps(driver), encoding="utf-8")

    def read_driver(self):
        """Read driver.json."""
        return json.loads((self.root / "driver.json").read_text(encoding="utf-8"))

    def release(self, *args, ok=True):
        """Run the release script."""
        return self.run_tool("tools/release.py", *args, ok=ok)

    def test_prepare_updates_all_files(self):
        """The version, changelog and licenses are updated."""
        self.release("check", "0.10.0", ok=False)
        self.release("prepare", "0.10.0")

        today = datetime.date.today().isoformat()
        driver = {"driver_id": "test", "version": "0.10.0", "name": {"en": "Tést"}, "release_date": today}
        self.assertEqual(self.read_driver(), driver)
        expected = CHANGELOG.replace("\n---\n\n## v0.9.0", "\n## v0.9.0").replace(
            "Unreleased\n_Changes in the next release_\n\n",
            f"Unreleased\n\n_Changes in the next release_\n\n---\n\n## v0.10.0 - {today}\n",
        )
        self.assertEqual(self.changelog.read_text(encoding="utf-8"), expected)
        self.assertIn("#### test_main 1.0", (self.root / LICENSES).read_text(encoding="utf-8"))

        self.release("check", "0.10.0")
        self.release("check", "0.11.0", ok=False)
        notes = self.release("notes", "0.10.0")
        self.assertTrue(notes.startswith("### Added\n- A new button,"), notes)
        self.assertTrue(notes.endswith("  - Nested entry.\n"), notes)
        self.assertEqual(self.release("notes", "0.9.0"), "### Added\n- First release.\n")

    def test_prepare_without_the_placeholder_text(self):
        """The text below the heading of the unreleased changes is optional."""
        self.changelog.write_text(CHANGELOG.replace("_Changes in the next release_\n", ""), encoding="utf-8")
        self.release("prepare", "0.10.0")
        self.release("check", "0.10.0")
        self.assertIn("Unreleased\n\n_Changes in the next release_\n\n---\n", self.changelog.read_text("utf-8"))

    def test_prepare_changes_nothing_after_an_error(self):
        """Wrong versions, an empty changelog and missing packages are errors."""
        for version in ("0.9.0", "0.8.9", "v0.10.0", "0.10"):
            self.release("prepare", version, ok=False)
        self.requirements.write_text("test-missing\n", encoding="utf-8")
        self.assertIn("not installed", self.release("prepare", "0.10.0", ok=False))
        self.assertEqual(self.changelog.read_text(encoding="utf-8"), CHANGELOG)
        self.assertEqual(self.read_driver()["version"], "0.9.0")

        self.requirements.write_text("test-main\n", encoding="utf-8")
        self.release("prepare", "0.10.0")
        self.assertIn("no unreleased entries", self.release("prepare", "0.11.0", ok=False))

    def test_check_finds_differences(self):
        """Another version, another date and late changelog entries are found."""
        self.release("prepare", "0.10.0")
        self.write_driver({"version": "0.9.0", "release_date": "2026-01-03"})
        text = self.changelog.read_text(encoding="utf-8")
        text = text.replace("next release_\n", "next release_\n\n### Fixed\n- Late.\n", 1)
        self.changelog.write_text(text, encoding="utf-8")
        output = self.release("check", "0.10.0", ok=False)
        self.assertIn("version is 0.9.0 instead of 0.10.0", output)
        self.assertIn("doesn't match the date in driver.json: 2026-01-03", output)
        self.assertIn("still unreleased", output)

    def test_prs_lists_missing_changes_before_and_after_prepare(self):
        """Pull requests which are not linked in the changelog are listed."""
        for section in ("Unreleased", "0.10.0"):
            output = self.release("prs")
            self.assertIn(f'section "{section}"', output)
            self.assertRegex(output, r"ok +\w+  feat: button \(#2\)")
            self.assertRegex(output, r"MISSING +\w+  fix: volume \(#22\)")
            self.assertRegex(output, r"no PR +\w+  direct change")
            self.assertTrue(output.endswith("link:\n\n- Volume:\n  - Nested entry.\n"), output)
            if section == "Unreleased":
                self.release("prepare", "0.10.0")

    def test_licenses_compares_the_package_names(self):
        """Another version of a package is accepted, another package is not."""
        file = self.root / LICENSES
        file.write_text("#### one 1.0\n#### two 2.0.dev0\n", encoding="utf-8")
        self.commit("build: licenses")
        file.write_text("#### one 1.1\n#### two 2.0\n", encoding="utf-8")
        self.release("licenses")
        file.write_text("#### one 1.0\n#### three 3.0\n", encoding="utf-8")
        self.assertTrue(self.release("licenses", ok=False).endswith("missing: three\nnot used: two\n"))
        file.write_text("", encoding="utf-8")
        self.release("licenses", ok=False)


if __name__ == "__main__":
    unittest.main()
