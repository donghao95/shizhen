"""Validate a stable source tree or staged standalone FPK payload."""
from __future__ import annotations

import argparse
import re
from pathlib import Path


def validate(root: Path, *, require_license: bool = False) -> list[str]:
    errors: list[str] = []
    for name in ("src/shizhen/api.py", "requirements-release.txt", "scripts/faster_whisper_srt.py"):
        if not (root / name).is_file():
            errors.append(f"missing {name}")
    static = root / "src/shizhen/static"
    index = static / "index.html"
    if not index.is_file():
        errors.append("frontend is not built")
    else:
        for asset in re.findall(r'(?:src|href)="(static/assets/[^"?#]+)', index.read_text()):
            if not (static / asset.removeprefix("static/")).is_file():
                errors.append(f"missing frontend asset: {asset}")
    for path in static.rglob("*"):
        if path.name.startswith("FeedStage-") or path.name.startswith("feed-"):
            errors.append("experimental feed player/style chunk in stable build")
        if path.suffix == ".js" and any(marker in path.read_text() for marker in ("feed-manifest", "feed-fragment", "feed-previews")):
            errors.append("experimental feed networking in stable build")
    for path in root.rglob("*"):
        if any(part in {".runtime", ".venv", "__pycache__", "node_modules", ".git"} for part in path.relative_to(root).parts):
            errors.append(f"private/runtime directory in payload: {path.relative_to(root)}")
            break
    if require_license and not (root / "LICENSE").is_file():
        errors.append("LICENSE must be chosen before public distribution")
    if not (root / "THIRD_PARTY_NOTICES.md").is_file():
        errors.append("third-party license notices are missing")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--require-license", action="store_true")
    args = parser.parse_args()
    errors = validate(args.root, require_license=args.require_license)
    for error in errors:
        print(error)
    if not errors:
        print("stable release payload validated")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
