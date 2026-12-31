#!/usr/bin/env python3
"""
Release helper. See .claude/skills/release/SKILL.md for the release process.

  prs                 list the changes since the last release, and if the changelog links them
  prepare <x.y.z>     update version, release date, changelog and licenses
  check <x.y.z>       verify that driver.json and the changelog are ready for the release
  notes <x.y.z>       print the changelog section of the version
  licenses            after a build: verify that the committed license file has the packages of the build

This script doesn't commit, tag or push. Only "prepare" requires the packages of requirements.txt.

:copyright: (c) 2026 by Unfolded Circle ApS.
:license: MPL-2.0, see LICENSE for more details.
"""

import argparse
import datetime
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHANGELOG = ROOT / "CHANGELOG.md"
DRIVER = ROOT / "driver.json"
LICENSES = "THIRD_PARTY_LICENSES.md"
PULL = "https://github.com/unfoldedcircle/integration-appletv/pull/"
PLACEHOLDER = "_Changes in the next release_"


def fail(message):
    """Print an error and exit."""
    print(message, file=sys.stderr)
    sys.exit(1)


def git(*args):
    """Run git and return the output."""
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()


def last_tag():
    """Return the tag of the last release, or None."""
    tags = git("tag", "--merged", "HEAD", "--sort=-version:refname", "--list", "v[0-9]*").splitlines()
    return next((tag for tag in tags if re.fullmatch(r"v\d+\.\d+\.\d+", tag)), None)


def version_type(text):
    """Verify a version argument."""
    if not re.fullmatch(r"\d+\.\d+\.\d+", text):
        raise argparse.ArgumentTypeError(f"not a valid version (x.y.z): {text}")
    return text


def read_sections():
    """Return all changelog sections as {name: (heading, text)}: "Unreleased", or the version without v prefix."""
    result = {}
    for section in re.split(r"^(?=## )", CHANGELOG.read_text(encoding="utf-8"), flags=re.M)[1:]:
        heading, _, text = section.partition("\n")
        text = re.sub(r"\n---\s*$", "\n", "\n" + text.replace(PLACEHOLDER, "")).strip()
        name = heading[3:].split(" - ")[0].strip()
        result[re.sub(r"^v(?=\d)", "", name)] = (heading, text)
    return result


def list_changes():
    """List the changes since the last release."""
    # From the git log: GitHub doesn't list stacked pull requests by base
    tag = last_tag()
    log = git("log", "--first-parent", "--format=%h%x09%s", f"{tag}..HEAD" if tag else "HEAD")
    # The entries are in the section of the new version after "prepare"
    version = json.loads(DRIVER.read_text(encoding="utf-8"))["version"]
    sections = read_sections()
    name = version if f"v{version}" != tag and version in sections else "Unreleased"
    text = sections.get(name, ("", ""))[1]

    print(f'Changes since {tag or "the first commit"}, compared with the changelog section "{name}":\n')
    for line in log.splitlines():
        commit, subject = line.split("\t", 1)
        pr = re.search(r"\(#(\d+)\)$", subject) or re.match(r"Merge pull request #(\d+)", subject)
        state = "no PR" if not pr else "ok" if f"{PULL}{pr.group(1)})" in text else "MISSING"
        print(f"{state:<8} {commit}  {subject}")

    # An entry can have several lines and nested entries
    entries = [entry.strip() for entry in re.split(r"^(?=- |#)", text, flags=re.M) if entry.startswith("- ")]
    unlinked = [entry for entry in entries if PULL not in entry]
    if unlinked:
        print("\nChangelog entries without a pull request link:\n\n" + "\n".join(unlinked))


def prepare(version):
    """Update version, release date, changelog and licenses."""

    def number(text):
        return tuple(int(part) for part in text.split("."))

    tag = last_tag()
    if tag and number(version) <= number(tag[1:]):
        fail(f"Version {version} is not newer than the last release {tag}")
    sections = read_sections()
    if version in sections:
        fail(f"The changelog already has a section for version {version}")
    if not sections.get("Unreleased", ("", ""))[1]:
        fail("The changelog has no unreleased entries")

    # First, because it fails if the packages are not installed
    subprocess.run([sys.executable, ROOT / "tools" / "licenses.py"], check=True)

    today = datetime.date.today().isoformat()
    driver = json.loads(DRIVER.read_text(encoding="utf-8"))
    driver.update(version=version, release_date=today)
    DRIVER.write_text(json.dumps(driver, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # The separator line stays between the unreleased changes and the newest release
    before, after = re.split(r"^## Unreleased\n", CHANGELOG.read_text(encoding="utf-8"), maxsplit=1, flags=re.M)
    entries = re.sub(r"\n---\n+(?=## )", "\n", after.replace(PLACEHOLDER, "", 1).lstrip("\n"), count=1)
    CHANGELOG.write_text(
        f"{before}## Unreleased\n\n{PLACEHOLDER}\n\n---\n\n## v{version} - {today}\n{entries}", encoding="utf-8"
    )
    print(f"Prepared release {version}")


def check(version):
    """Verify that driver.json and the changelog are ready for the release."""
    errors = []
    driver = json.loads(DRIVER.read_text(encoding="utf-8"))
    if driver["version"] != version:
        errors.append(f"driver.json: version is {driver['version']} instead of {version}")
    sections = read_sections()
    heading, text = sections.get(version, ("", ""))
    if not text:
        errors.append(f"CHANGELOG.md: no entries for version {version}")
    elif heading != f"## v{version} - {driver['release_date']}":
        errors.append(f'CHANGELOG.md: "{heading}" doesn\'t match the date in driver.json: {driver["release_date"]}')
    if sections.get("Unreleased", ("", ""))[1]:
        errors.append("CHANGELOG.md: there are still unreleased entries")
    if errors:
        fail("\n".join(errors))
    print(f"Release {version} is consistent")


def notes(version):
    """Print the changelog section of the version."""
    text = read_sections().get(version, ("", ""))[1]
    if not text:
        fail(f"CHANGELOG.md: no entries for version {version}")
    print(text)


def check_licenses():
    """
    Compare the packages of the committed license file with the one created by the build.

    The versions are not compared: not all of them are pinned, there might be new ones since the pull request.
    """

    def packages(text):
        return set(re.findall(r"^#### (\S+) \d\S*$", text, flags=re.M))

    committed = packages(git("show", f"HEAD:{LICENSES}"))
    built = packages((ROOT / LICENSES).read_text(encoding="utf-8"))
    errors = [f"missing: {name}" for name in sorted(built - committed)]
    errors += [f"not used: {name}" for name in sorted(committed - built)]
    if errors or not built:
        fail("\n".join([f"{LICENSES} is not up to date, see docs/licenses.md", *errors]))
    print(f"{LICENSES} is up to date ({len(built)} packages)")


def main():
    """Run the command."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, function in {"prs": list_changes, "licenses": check_licenses}.items():
        commands.add_parser(name).set_defaults(run=lambda _, function=function: function())
    for name, function in {"prepare": prepare, "check": check, "notes": notes}.items():
        command = commands.add_parser(name)
        command.add_argument("version", type=version_type)
        command.set_defaults(run=lambda args, function=function: function(args.version))
    args = parser.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
