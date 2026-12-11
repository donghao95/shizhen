"""Check each locked Python runtime version against PyPI's advisory data."""
from __future__ import annotations

import argparse
import json
import re
import urllib.request
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lock", type=Path, nargs="?", default=Path("requirements-release.txt"))
    args = parser.parse_args()
    packages = re.findall(r"^([\w.-]+)==([^\s\\]+)", args.lock.read_text(), re.MULTILINE)
    if not packages:
        raise RuntimeError("empty runtime lock")
    failed = False
    for name, version in packages:
        try:
            with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=20) as response:
                data = json.load(response)
            advisories = data.get("vulnerabilities", [])
            print(f"{name}=={version}: " + (", ".join(item["id"] for item in advisories) or "no published advisory"))
            failed |= bool(advisories)
        except (OSError, ValueError) as exc:
            print(f"{name}: check failed ({type(exc).__name__})")
            failed = True
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
