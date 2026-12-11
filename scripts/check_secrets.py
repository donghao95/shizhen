"""Scan a payload or Git blobs without printing credential values.

Known local credentials can be checked using an external --secrets-file.
Pattern checks are a release guard, not a proof that all possible secrets are absent.
"""
from __future__ import annotations

import argparse
import re
import shlex
import subprocess
from pathlib import Path

PATTERNS = {
    "private key": rb"-----BEGIN (?:OPENSSH |RSA |EC )?PRIVATE KEY-----",
    "GitHub token": rb"gh[pousr]_[A-Za-z0-9]{30,}",
    "OpenAI key": rb"sk-(?:proj-)?[A-Za-z0-9_-]{40,}",
    "AWS access key": rb"AKIA[0-9A-Z]{16}",
    "literal sudo password": r'''echo\s+['"](?!(?:<[^>]+>|\*+|\.+|YOUR_PASSWORD|your_password|密码)['"])[^'"\n]{4,}['"]\s*\|\s*sudo\s+-S'''.encode(),
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, nargs="?", default=Path("."))
    parser.add_argument("--history", action="store_true")
    parser.add_argument("--secrets-file", type=Path)
    args = parser.parse_args()
    patterns = dict(PATTERNS)
    if args.secrets_file:
        for line in args.secrets_file.read_text().splitlines():
            line = line.strip().removeprefix("export ")
            if not re.match(r"[A-Z_][A-Z0-9_]*=", line):
                continue
            key, value = line.split("=", 1)
            tokens = shlex.split(value, comments=True)
            if tokens and len(tokens[0]) >= 4:
                patterns[key] = re.escape(tokens[0].encode())
    checked = 0
    found = 0

    def check(data: bytes, label: str) -> None:
        nonlocal checked, found
        checked += 1
        hits = [name for name, pattern in patterns.items() if re.search(pattern, data)]
        if hits:
            found += 1
            print(label + ": " + ", ".join(hits))

    if args.history:
        objects = subprocess.check_output(["git", "rev-list", "--objects", "--all"], cwd=args.root, text=True).splitlines()
        with subprocess.Popen(["git", "cat-file", "--batch"], cwd=args.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
            for row in objects:
                oid, _, name = row.partition(" ")
                process.stdin.write((oid + "\n").encode())
                process.stdin.flush()
                header = process.stdout.readline().split()
                data = process.stdout.read(int(header[2]))
                process.stdout.read(1)
                if header[1] == b"blob":
                    check(data, oid[:12] + " " + name)
            process.stdin.close()
            process.wait()
    else:
        for path in sorted(args.root.rglob("*")):
            if path.is_file() and not path.is_symlink():
                check(path.read_bytes(), str(path.relative_to(args.root)))
    print(f"scanned {checked} files/blobs; {found} matches (values are never printed)")
    return int(bool(found))


if __name__ == "__main__":
    raise SystemExit(main())
