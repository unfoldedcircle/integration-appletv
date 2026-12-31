#!/usr/bin/env python3
"""
Create THIRD_PARTY_LICENSES.md: the license texts of all Python packages which are shipped with the integration.

The packages are the ones in requirements.txt with all their dependencies, as they are installed in the environment of
the Python interpreter which runs this script. Other installed packages are ignored.

The build creates the file for the release archive. The file in the repository is updated for each release, see
docs/licenses.md. It is shown in the user interface of the Remote: keep the format.

:copyright: (c) 2026 by Unfolded Circle ApS.
:license: MPL-2.0, see LICENSE for more details.
"""

import re
import sys
from importlib import metadata
from pathlib import Path

try:
    from packaging.requirements import Requirement
except ImportError:
    from pip._vendor.packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "THIRD_PARTY_LICENSES.md"

HEADER = """# Apple TV integration for Remote Two/3

The Unfolded Circle Apple TV integration for Remote Two/3 is part of the firmware.

## Licenses

These are the licenses for the libraries we use in the shipped product.

### Licenses for OSS used in Apple TV integration are reproduced below

THE FOLLOWING SETS FORTH ATTRIBUTION NOTICES FOR THIRD PARTY SOFTWARE THAT MAY BE CONTAINED IN PORTIONS OF THE PRODUCT.

---

"""

LICENSE_FILE = re.compile(r"(licen[cs]e|copying|unlicense|notice)", re.I)
SOURCE_LABELS = ("source", "source code", "code", "repository", "github", "homepage", "home")


def normalize(name):
    """Normalize a package name, see PEP 503."""
    return re.sub(r"[-_.]+", "-", name).lower()


def required_packages():
    """Return the installed distributions of requirements.txt and all their dependencies, and the missing names."""
    lines = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    lines = [re.sub(r"(^|\s+)#.*", "", line).strip() for line in lines]
    pending = [Requirement(line) for line in lines if line]
    found, missing, visited = {}, set(), set()
    while pending:
        requirement = pending.pop()
        key = (normalize(requirement.name), frozenset(requirement.extras))
        if key in visited:
            continue
        visited.add(key)
        try:
            package = metadata.distribution(requirement.name)
        except metadata.PackageNotFoundError:
            missing.add(requirement.name)
            continue
        found[key[0]] = package
        for dependency in map(Requirement, package.requires or []):
            extras = ["", *requirement.extras]
            if not dependency.marker or any(dependency.marker.evaluate({"extra": extra}) for extra in extras):
                pending.append(dependency)
    return found, missing


def license_name(package):
    """Return the license identifier: newer packages have an expression, older ones a classifier or free text."""
    info = package.metadata
    names = [info.get("License-Expression")]
    classifiers = [text.split("::")[-1].strip() for text in info.get_all("Classifier") or [] if "License ::" in text]
    names.append(" OR ".join(text for text in classifiers if text != "Other/Proprietary License"))
    # Some packages have the license text in this field
    names.append((info.get("License") or "").strip().split("\n")[0])
    return next((name for name in names if name), None)


def license_texts(package):
    """Return the text of all license and notice files."""
    files = [file for file in package.files or [] if ".dist-info" in file.parts[0] and LICENSE_FILE.match(file.name)]
    # The licenses first, then the notices
    files.sort(key=lambda file: (file.name.lower().startswith("notice"), str(file)))
    if all(file.name.lower().startswith("notice") for file in files):
        return []
    return [Path(file.locate()).read_text(encoding="utf-8", errors="replace").strip() for file in files]


def source_url(package):
    """Return the web address of the source code, or of the project."""
    urls = [url.split(",", 1) for url in package.metadata.get_all("Project-URL") or []]
    urls = {label.strip().lower(): url.strip() for label, url in urls}
    home_page = package.metadata.get("Home-page")
    if home_page:
        urls.setdefault("homepage", home_page)
    default = f"https://pypi.org/project/{package.metadata['Name']}/"
    return next((urls[label] for label in SOURCE_LABELS if label in urls), default)


def code_block(text):
    """Return a code block with a fence which is longer than any fence in the text."""
    fence = "`" * max(3, *(len(match) + 1 for match in re.findall(r"`{3,}", text)), 3)
    return f"{fence}\n{text}\n{fence}\n"


def main():
    """Create the license file."""
    packages, missing = required_packages()
    errors = [f"{name}: not installed. Run `pip install -r requirements.txt`." for name in sorted(missing)]
    sections = []
    for _, package in sorted(packages.items()):
        name = f"{package.metadata['Name']} {package.version}"
        identifier, texts = license_name(package), license_texts(package)
        if not identifier or not texts:
            errors.append(f"{name}: no license {'text' if identifier else 'identifier'} in the package.")
            continue
        sections.append(
            f"#### {name}\n{package.metadata['Summary']}  \nLicense: {identifier}  \n"
            "This software may be included in this product and a copy of the source code may be downloaded from: "
            f"{source_url(package)}.\n\n" + "\n".join(code_block(text) for text in texts)
        )
    if errors:
        print("\n".join(errors), file=sys.stderr)
        sys.exit(1)
    OUTPUT.write_text(HEADER + "\n".join(sections), encoding="utf-8")
    print(f"Created {OUTPUT.name} ({len(sections)} packages)")


if __name__ == "__main__":
    main()
