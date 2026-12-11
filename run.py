#!/usr/bin/env python3
"""开发 / 内网测试启动器（不是生产入口）。

生产环境由飞牛 FPK 的 cmd/main 用 unix socket 启动；本脚本用于本地或内网
直接跑 TCP 端口，配合 --reload 实现改代码自动重启。

用法:
    python run.py                 # 127.0.0.1:8858
    python run.py --reload        # 热加载（改代码自动重启）
    python run.py --port 9000
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def main() -> None:
    parser = argparse.ArgumentParser(description="启动视频整理工具（开发/内网测试）")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机；内网访问显式设为 0.0.0.0）")
    parser.add_argument("--port", type=int, default=8858, help="监听端口（默认 8858）")
    parser.add_argument("--uds", default=None, help="改为监听 Unix Socket（飞牛统一网关用）")
    parser.add_argument("--reload", action="store_true", help="代码改动自动重启（热加载）")
    args = parser.parse_args()

    import uvicorn

    common: dict = {"reload": args.reload, "app_dir": str(SRC_DIR)}
    if args.reload:
        common["reload_dirs"] = [str(SRC_DIR)]

    if args.uds:
        uvicorn.run("shizhen.api:app", uds=args.uds, **common)
    else:
        uvicorn.run("shizhen.api:app", host=args.host, port=args.port, **common)


if __name__ == "__main__":
    main()
