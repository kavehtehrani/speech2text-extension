#!/usr/bin/env python3
"""Check the three copies of the D-Bus interface agree with each other.

The interface is described in three places that must stay identical:

  1. service/data/org.gnome.Shell.Extensions.Speech2Text.xml  (introspection)
  2. src/lib/dbusManager.js                                   (proxy XML)
  3. the dbus-fast decorators in service.py                   (implementation)

A mismatch does not fail a build or a test. It fails at runtime, on a user's
machine, with an UnknownMethod error or a silently absent signal. Comparing them
here is cheap.
"""

from __future__ import annotations

import pathlib
import re
import sys
import xml.etree.ElementTree as ET

ROOT = pathlib.Path(__file__).resolve().parents[2]
SERVICE_XML = ROOT / "service" / "data" / "org.gnome.Shell.Extensions.Speech2Text.xml"
JS_PROXY = ROOT / "src" / "lib" / "dbusManager.js"
SERVICE_PY = ROOT / "service" / "src" / "gnome_speech2text_service" / "service.py"


def members_from_xml(xml_text: str) -> dict[str, str]:
    """Map member name to a signature string, for methods and signals."""
    root = ET.fromstring(xml_text)
    interface = root.find("interface")
    if interface is None:
        raise SystemExit("no <interface> element found")

    members = {}
    for kind in ("method", "signal"):
        for node in interface.findall(kind):
            args = []
            for arg in node.findall("arg"):
                direction = arg.get("direction", "in" if kind == "method" else "out")
                args.append(f"{direction}:{arg.get('type')}")
            members[f"{kind} {node.get('name')}"] = ",".join(args)
    return members


def js_proxy_xml(js_text: str) -> str:
    match = re.search(r"`\s*(<node>.*?</node>)\s*`", js_text, re.S)
    if not match:
        raise SystemExit(f"could not find the interface XML in {JS_PROXY}")
    return match.group(1)


def python_members(py_text: str) -> set[str]:
    """Member names declared with @method() or @dbus_signal() decorators."""
    found = set()
    for decorator, kind in (("method", "method"), ("dbus_signal", "signal")):
        pattern = rf"@{decorator}\(\)\s*\n\s*(?:async\s+)?def\s+(\w+)"
        for name in re.findall(pattern, py_text):
            found.add(f"{kind} {name}")
    return found


def main() -> int:
    service_members = members_from_xml(SERVICE_XML.read_text())
    js_members = members_from_xml(js_proxy_xml(JS_PROXY.read_text()))
    py_members = python_members(SERVICE_PY.read_text())

    problems = []

    for name in sorted(set(service_members) | set(js_members)):
        in_service = service_members.get(name)
        in_js = js_members.get(name)
        if in_service is None:
            problems.append(f"{name}: in dbusManager.js but not in the service XML")
        elif in_js is None:
            problems.append(f"{name}: in the service XML but not in dbusManager.js")
        elif in_service != in_js:
            problems.append(
                f"{name}: signature differs, XML has ({in_service}) "
                f"and dbusManager.js has ({in_js})"
            )

    for name in sorted(service_members):
        if name not in py_members:
            problems.append(f"{name}: declared in the XML but not implemented in service.py")

    for name in sorted(py_members):
        if name not in service_members:
            problems.append(f"{name}: implemented in service.py but missing from the XML")

    if problems:
        print("D-Bus interface definitions disagree:\n")
        for problem in problems:
            print(f"  - {problem}")
        return 1

    print(f"D-Bus interface consistent across all three definitions ({len(service_members)} members)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
