#!/usr/bin/env python3
"""Check local Markdown link targets after documentation moves.

Checks paths, not heading fragments or external URLs.
"""
from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
LINK = re.compile(r"\]\(([^)]+)\)")


def markdown_files() -> list[Path]:
    return [ROOT / "README.md", ROOT / "packaging" / "README.md", *sorted((ROOT / "docs").rglob("*.md"))]


def main() -> int:
    missing: list[str] = []
    for document in markdown_files():
        for raw_target in LINK.findall(document.read_text(encoding="utf-8")):
            target = raw_target.split("#", 1)[0]
            if not target or "://" in target or target.startswith(("mailto:", "tel:")):
                continue
            local = document.parent / unquote(target)
            if not local.exists():
                missing.append(f"{document.relative_to(ROOT)} -> {raw_target}")
    if missing:
        print("\n".join(missing))
        print(f"{len(missing)} broken local Markdown link(s)")
        return 1
    print(f"Checked {len(markdown_files())} Markdown files: local link paths OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
