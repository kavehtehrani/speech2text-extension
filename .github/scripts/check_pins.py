#!/usr/bin/env python3
"""Check the service dependency pins are identical everywhere they appear.

The pins live in three places: constraints.txt is authoritative, pyproject.toml
declares the same versions for a normal pip install, and install-service.sh
embeds a copy so it still works when downloaded on its own. Because the installer
installs the service package with --no-deps, its embedded copy is the one that
actually decides what lands in a user's virtualenv, so drift between them is
invisible until someone's install ends up with a different version.
"""

from __future__ import annotations

import pathlib
import re
import sys
import tomllib

ROOT = pathlib.Path(__file__).resolve().parents[2]
CONSTRAINTS = ROOT / "service" / "constraints.txt"
PYPROJECT = ROOT / "service" / "pyproject.toml"
INSTALLER = ROOT / "service" / "install-service.sh"

MARKED = re.compile(
    r"BEGIN speech2text-service-pins(.*?)END speech2text-service-pins", re.S
)


def marked_pins(text: str, source: str) -> dict[str, str]:
    match = MARKED.search(text)
    if not match:
        raise SystemExit(f"no pin block found in {source}")
    pins = {}
    for line in match.group(1).splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "==" not in line:
            raise SystemExit(f"{source}: dependency is not pinned exactly: {line}")
        name, version = line.split("==", 1)
        pins[name.strip().lower()] = version.strip()
    return pins


def pyproject_pins() -> dict[str, str]:
    data = tomllib.loads(PYPROJECT.read_text())
    pins = {}
    for spec in data["project"]["dependencies"]:
        if "==" not in spec:
            raise SystemExit(f"pyproject.toml: dependency is not pinned exactly: {spec}")
        name, version = spec.split("==", 1)
        pins[name.strip().lower()] = version.strip()
    return pins


def main() -> int:
    sources = {
        "constraints.txt": marked_pins(CONSTRAINTS.read_text(), "constraints.txt"),
        "install-service.sh": marked_pins(INSTALLER.read_text(), "install-service.sh"),
        "pyproject.toml": pyproject_pins(),
    }

    reference_name, reference = "constraints.txt", sources["constraints.txt"]
    problems = []

    for name, pins in sources.items():
        if name == reference_name:
            continue
        for package in sorted(set(reference) | set(pins)):
            expected = reference.get(package)
            actual = pins.get(package)
            if expected is None:
                problems.append(f"{name}: pins {package} but {reference_name} does not")
            elif actual is None:
                problems.append(f"{name}: missing {package}=={expected}")
            elif expected != actual:
                problems.append(
                    f"{name}: {package}=={actual} but {reference_name} says {expected}"
                )

    if problems:
        print("Dependency pins are out of sync:\n")
        for problem in problems:
            print(f"  - {problem}")
        return 1

    print(f"Dependency pins consistent across all sources ({len(reference)} packages)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
