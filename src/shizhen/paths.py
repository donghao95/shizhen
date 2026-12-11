"""集中式路径解析。

所有"项目根 / 数据目录 / 日志目录 / 外部脚本 / 静态资源 / 本地解释器"的推导
都在这里，避免各模块散落 `Path(__file__).parents[...]` 和硬编码绝对路径。

可用环境变量覆盖（便于飞牛 FPK、容器、自定义部署）：
    SHIZHEN_PROJECT_ROOT   项目根
    SHIZHEN_DATA_DIR       运行时数据目录（settings.json 等）
    SHIZHEN_LOG_DIR        日志目录
    SHIZHEN_SCRIPTS_DIR    外部脚本目录（whisper 等）
    SHIZHEN_PYTHON         字幕脚本用的解释器
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

# src/shizhen/paths.py -> package -> src -> 项目根
PACKAGE_DIR = Path(__file__).resolve().parent
SRC_DIR = PACKAGE_DIR.parent
PROJECT_ROOT = SRC_DIR.parent


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def resolve_project_root(override: str | Path | None = None) -> Path:
    if override:
        return Path(override)
    env = _env("SHIZHEN_PROJECT_ROOT")
    if env:
        return Path(env)
    if (PROJECT_ROOT / "pyproject.toml").is_file():
        return PROJECT_ROOT
    # pip 安装后的包不应把运行数据写进 site-packages / Python 库目录。
    return Path(_env("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "shizhen"


def data_dir(root: Path) -> Path:
    """运行时数据目录：默认 <root>/.runtime。"""
    env = _env("SHIZHEN_DATA_DIR")
    return Path(env) if env else root / ".runtime"


def log_dir(root: Path) -> Path:
    """日志目录：默认 <data_dir>/logs。"""
    env = _env("SHIZHEN_LOG_DIR")
    return Path(env) if env else data_dir(root) / "logs"


def scripts_dir(root: Path | None = None) -> Path:
    """外部脚本目录：默认 <项目根>/scripts。"""
    env = _env("SHIZHEN_SCRIPTS_DIR")
    if env:
        return Path(env)
    project_scripts = (root or PROJECT_ROOT) / "scripts"
    return project_scripts if project_scripts.is_dir() else Path(sys.prefix) / "share" / "shizhen" / "scripts"


def static_dir() -> Path:
    """前端静态资源目录（随包分发）。"""
    return PACKAGE_DIR / "static"


def local_python_candidates(root: Path) -> list[Path]:
    """本地模型脚本解释器候选（按优先级）。"""
    env = _env("SHIZHEN_PYTHON")
    candidates: list[Path] = []
    if env:
        candidates.append(Path(env))
    candidates.extend(
        [
            root / ".venv" / "bin" / "python",
            root / ".venv" / "Scripts" / "python.exe",
            root / ".venv-linux" / "bin" / "python",
            root / ".venv311" / "Scripts" / "python.exe",
            root / ".venv311" / "bin" / "python",
        ]
    )
    candidates.append(Path(sys.executable))
    return candidates
