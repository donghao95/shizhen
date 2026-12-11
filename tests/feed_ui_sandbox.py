"""Foreground UI sandbox: generate media; never load production settings or media.

Build frontend into <directory>/build first; choose a fresh /tmp/shizhen-feed-* directory.
Stop with Ctrl-C. This is a test server, not an application lifecycle launcher.
"""
from __future__ import annotations

import argparse
import os
import socket
import subprocess
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--ts", action="store_true", help="generate long TS fixtures for compatibility checks")
    parser.add_argument("--long", action="store_true", help="generate a 75s first video for proxy/original transitions")
    args = parser.parse_args()
    base = args.directory.resolve()
    if base.parent != Path("/tmp") or not base.name.startswith("shizhen-feed-"):
        parser.error("directory must be a dedicated /tmp/shizhen-feed-* sandbox")
    root, source, archive, trash = (base / name for name in ("project", "source", "archive", "trash"))
    for directory in (root, source, archive, trash):
        directory.mkdir(exist_ok=True)
    os.environ["SHIZHEN_PROJECT_ROOT"] = str(root)
    os.environ["SHIZHEN_DATA_DIR"] = str(root / ".runtime")
    os.environ["SHIZHEN_LOG_DIR"] = str(root / ".runtime" / "logs")
    os.environ.pop("SHIZHEN_PROXY_TOKEN", None)
    os.environ.pop("SHIZHEN_REQUIRE_GATEWAY", None)

    import uvicorn
    from starlette.applications import Starlette
    from starlette.routing import Mount

    from shizhen import paths
    from shizhen.api import create_app
    from shizhen.models import SettingsUpdate

    for i in range(1, 8):
        suffix = (".ts" if i in (1, 3) else ".mp4") if args.ts else ".mkv" if i == 7 else ".mp4"
        dimensions = "360x640" if i % 2 == 0 else "640x360"
        target = source / f"{i:02d}-synthetic{suffix}"
        if not target.exists():
            duration = "4" if args.ts and i == 3 else "40" if args.ts else "8"
            if args.long and i == 1:
                duration = "75"
            subprocess.run([
                "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={dimensions}:rate=12",
                "-f", "lavfi", "-i", f"sine=frequency={300 + i * 100}:sample_rate=44100", "-t", duration,
                "-c:v", "libx264", "-threads", "1", "-preset", "medium" if args.ts else "ultrafast",
                "-bf", "2" if args.ts else "0", "-crf", "28", "-pix_fmt", "yuv420p",
                "-g", "24", "-c:a", "aac", "-output_ts_offset", "37" if suffix == ".ts" else "0",
                "-movflags", "+faststart", str(target),
            ], check=True, timeout=60, capture_output=True)
    index = base / "build" / "index.html"
    index.write_text(index.read_text().replace("./assets/", "static/assets/"))
    paths.static_dir = lambda: base / "build"
    api = create_app(root, enable_feed=True)
    service = api.state.service
    sock = socket.socket()
    try:
        service.update_settings(SettingsUpdate(
            source_dir=str(source), archive_dir=str(archive), trash_dir=str(trash), hardware_accel=False,
            auto_generate_previews=False, live_preview=False, auto_generate_subtitles=False,
            auto_translate_subtitles=False, overwrite_archive=False,
        ))
        service.scan_source_dir()
        for entry in service.list_video_views(0, 100):
            preview = service.cache_paths.preview_dir(entry.video_id)
            preview.mkdir(parents=True, exist_ok=True)
            subprocess.run([
                "ffmpeg", "-v", "error", "-y", "-ss", "1", "-i", str(source / entry.name), "-frames:v", "1",
                "-threads", "1", str(preview / "shot_01.jpg"),
            ], check=True, timeout=30, capture_output=True)
        service.previews.invalidate()
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        address = f"http://127.0.0.1:{sock.getsockname()[1]}/app/shizhen/"
        (base / "address.txt").write_text(address)
        print("ISOLATED TEST URL:", address, flush=True)
        app = Starlette(routes=[Mount("/app/shizhen", app=api)])
        uvicorn.Server(uvicorn.Config(app, log_level="warning")).run(sockets=[sock])
    except KeyboardInterrupt:
        pass
    finally:
        service.close()
        sock.close()


if __name__ == "__main__":
    main()
