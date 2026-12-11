"""Export the current tracked tree into a fresh public-source snapshot.

Local documentation, Git history and runtime data are never copied.
The private repository is retained; initialise the exported tree as a new public repository.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import tomllib
import zipfile
from pathlib import Path

from check_release import validate

ROOT_FILES = {"pyproject.toml", "requirements-release.txt", "LICENSE", "THIRD_PARTY_NOTICES.md",
              ".gitignore", ".gitattributes", "run.py", "一键启动.bat"}
SCRIPTS = {"faster_whisper_srt.py", "audit_cache_gc.py", "check_docs.py", "check_release.py", "check_secrets.py",
           "check_dependencies.py", "lock_runtime.py", "export_public.py"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path(".release/public"))
    parser.add_argument("--allow-dirty", action="store_true", help="review candidate only")
    parser.add_argument("--candidate", action="store_true", help="allow a review snapshot without a selected LICENSE")
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    output = args.output.resolve()
    if output.exists():
        raise RuntimeError("output exists; choose a fresh directory")
    if not args.allow_dirty and subprocess.check_output(["git", "status", "--porcelain"], cwd=repo).strip():
        raise RuntimeError("commit changes before exporting a public version")
    tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=repo).decode().split("\0")
    for name in filter(None, tracked):
        path = Path(name)
        if not (name in ROOT_FILES or path.parts[0] in {"src", "frontend", "tests", "packaging", ".github"}
                or (path.parts[0] == "scripts" and path.name in SCRIPTS)):
            continue
        if path.name == "README.md" and path.parts[0] == "packaging":
            continue
        source = repo / path
        if source.is_symlink():
            raise RuntimeError(f"symbolic link cannot be exported: {path}")
        target = output / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    # Public documentation is maintained separately from this NAS's operation records.
    public_docs = repo / "docs" / "public"
    for source in public_docs.glob("*.md"):
        relative = Path("README.md") if source.name == "README.md" else Path("docs") / source.name
        target = output / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        text = source.read_text()
        if source.name == "README.md":
            text = text.replace("](./", "](docs/")
        target.write_text(text, encoding="utf-8")
    # Retain the export recipe in the public snapshot so subsequent exports remain reproducible.
    shutil.copytree(public_docs, output / "docs" / "public")
    (output / "packaging/README.md").write_text(
        "# FPK 打包\n\n默认构建完整 FPK：`bash packaging/build.sh`。\n\n"
        "本机调试使用 `bash packaging/build.sh --nosign`。\n\n"
        "安装、构建和发布说明见[开发与发布](../docs/开发与发布.md)。\n", encoding="utf-8",
    )
    # Existing behaviour tests also check the shared UX baseline. This document
    # describes product rules; its private specification links point to the
    # public development guide in the exported tree.
    ux_target = output / "docs/product/UX交互与文案规范.md"
    ux_target.parent.mkdir(parents=True, exist_ok=True)
    ux_text = (repo / "docs/product/UX交互与文案规范.md").read_text()
    ux_text = ux_text.replace("](../specs/README.md)", "](../开发与发布.md)").replace(
        "](../specs/feed-mode/需求与验收.md)", "](../开发与发布.md)",
    )
    ux_notice = "> 公开版默认关闭实验性竖滑；文中竖滑规则只描述保留源码的实验实现。\n\n"
    ux_target.write_text(ux_text if ux_text.startswith(ux_notice) else ux_notice + ux_text, encoding="utf-8")
    errors = validate(output, require_license=not args.candidate)
    if errors:
        raise RuntimeError("; ".join(errors))
    subprocess.run(["python3", str(repo / "scripts/check_secrets.py"), str(output)], check=True)
    version = tomllib.loads((repo / "pyproject.toml").read_text())["project"]["version"]
    suffix = "-candidate" if args.candidate else ""
    archive = repo / "dist" / f"shizhen-{version}-source{suffix}.zip"
    archive.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        for path in sorted(output.rglob("*")):
            if path.is_file():
                bundle.write(path, str(Path(f"shizhen-{version}") / path.relative_to(output)))
    print(f"public source: {output}\narchive: {archive}")


if __name__ == "__main__":
    main()
