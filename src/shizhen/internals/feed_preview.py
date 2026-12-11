"""Bounded, versioned first-minute proxies; never rewrite source media."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path

from .feed_encoding import AUDIO_ARGS, ENCODING_VERSION, video_args

PREVIEW_SECONDS = 60
MAX_PREVIEW_BYTES = 12 * 1024 * 1024
MAX_CACHE_BYTES = 256 * 1024 * 1024
MAX_CACHE_FILES = 24
ENCODE_TIMEOUT = 90
CACHE_NAME = re.compile(r"^[0-9a-f]{16}-[0-9a-f]{16}-v[12]\.mp4$")


class FeedPreview:
    def __init__(self, source: Callable[[str], tuple[Path, str]], manifest: Callable[[str], dict],
                 source_root: Callable[[], str | Path]) -> None:
        self._source = source
        self._manifest = manifest
        self._source_root = source_root
        self._condition = threading.Condition()
        self._queue = deque()
        self._states: dict[tuple[str, str], tuple[str, float]] = {}
        self._active: tuple[str, str] | None = None
        self._wanted: set[tuple[str, str]] = set()
        self._process: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._closed = False

    def _target(self, video_id: str, version: str, path: Path) -> Path:
        if not re.fullmatch(r"[0-9a-f]{16}", video_id):
            raise FileNotFoundError("video not found")
        root = Path(self._source_root()).resolve(strict=True)
        cache = root / ".shizhen"
        folder = cache / "feed-proxies"
        if cache.is_symlink() or folder.is_symlink() or not path.is_relative_to(root):
            raise FileNotFoundError("video not found")
        if not folder.resolve().is_relative_to(root):
            raise FileNotFoundError("video not found")
        digest = hashlib.sha256(version.encode()).hexdigest()[:16]
        return folder / f"{video_id}-{digest}-v{ENCODING_VERSION}.mp4"

    def _spec(self, video_id: str) -> dict:
        path, version = self._source(video_id)
        manifest = self._manifest(video_id)
        if manifest["source_version"] != version:
            raise ValueError("video changed, please refresh")
        if not manifest["video_tracks"] or manifest["duration_seconds"] <= 0:
            raise RuntimeError("feed preview unavailable")
        return {"video_id": video_id, "version": version, "path": path,
                "target": self._target(video_id, version, path), "manifest": manifest}

    def _ready(self, target: Path) -> bool:
        try:
            return not target.is_symlink() and target.is_file() and 100 < target.stat().st_size <= MAX_PREVIEW_BYTES
        except OSError:
            return False

    def warm(self, video_ids: list[str]) -> list[dict]:
        if len(video_ids) > 4:
            raise ValueError("too many feed preview candidates")
        specs, result = [], []
        for video_id in dict.fromkeys(video_ids):
            try:
                spec = self._spec(video_id)
                key = (video_id, spec["version"])
                with self._condition:
                    previous, when = self._states.get(key, ("queued", 0))
                    ready = self._ready(spec["target"])
                    state = "ready" if ready else "working" if self._active == key else "failed" if previous == "failed" and time.monotonic() - when < 60 else "queued"
                    if ready:
                        spec["target"].touch()
                    elif state == "queued":
                        specs.append(spec)
                    result.append({"video_id": video_id, "source_version": spec["version"], "state": state,
                                   "encoding_version": ENCODING_VERSION,
                                   "preview_seconds": min(PREVIEW_SECONDS, spec["manifest"]["duration_seconds"])})
            except (OSError, ValueError, RuntimeError):
                result.append({"video_id": video_id, "state": "unavailable"})
        with self._condition:
            if self._closed:
                return []
            # The most recent window replaces waiting work, keeping active work
            # finite. No library-wide encoding queue is created.
            self._queue = deque(specs)
            self._wanted = {(item["video_id"], item["source_version"]) for item in result if "source_version" in item}
            if specs and self._thread is None:
                self._thread = threading.Thread(target=self._work, name="feed-preview", daemon=True)
                self._thread.start()
            self._condition.notify_all()
        return result

    def file(self, video_id: str, version: str) -> Path:
        path, actual = self._source(video_id)
        if version != actual:
            raise ValueError("video changed, please refresh")
        target = self._target(video_id, version, path)
        if not self._ready(target):
            raise FileNotFoundError("feed preview not ready")
        target.touch()
        return target

    def _work(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or self._queue)
                if self._closed:
                    return
                spec = self._queue.popleft()
                key = (spec["video_id"], spec["version"])
                self._active = key
            ok = False
            try:
                if self._source(spec["video_id"])[1] == spec["version"]:
                    ok = self._encode(spec)
            except (OSError, ValueError, RuntimeError):
                pass
            finally:
                with self._condition:
                    self._active = None
                    self._process = None
                    state = "ready" if ok else "failed" if key in self._wanted else "queued"
                    self._states[key] = (state, time.monotonic())
                    if len(self._states) > 64:
                        self._states = {key: self._states[key]}

    def _encode(self, spec: dict) -> bool:
        target = spec["target"]
        if self._ready(target):
            return True
        if self._target(spec["video_id"], spec["version"], spec["path"]) != target:
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        self._prune(target.parent, reserve=MAX_PREVIEW_BYTES)
        if shutil.disk_usage(target.parent).free < 1024 * 1024 * 1024:
            return False
        part = target.with_suffix(".part")
        if part.is_symlink() or target.is_symlink():
            return False
        manifest = spec["manifest"]
        video_index = manifest["video_tracks"][0]["index"]
        audio = manifest["audio_tracks"]
        maps = ["-map", f"0:{video_index}"]
        if audio:
            maps += ["-map", f"0:{audio[0]['index']}"]
        args = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(spec["path"]),
                "-t", str(min(PREVIEW_SECONDS, manifest["duration_seconds"])), *maps,
                *video_args(), *AUDIO_ARGS, "-af", "aresample=async=1:first_pts=0",
                "-movflags", "+faststart", "-f", "mp4", str(part)]
        process = None
        try:
            with self._condition:
                if self._closed:
                    return False
                process = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self._process = process
            deadline = time.monotonic() + ENCODE_TIMEOUT
            while process.poll() is None:
                with self._condition:
                    closed = self._closed
                    outdated = self._active is not None and self._active not in self._wanted
                if closed or outdated or time.monotonic() > deadline or (part.exists() and part.stat().st_size > MAX_PREVIEW_BYTES):
                    process.kill()
                    return False
                try:
                    process.wait(timeout=.2)
                except subprocess.TimeoutExpired:
                    pass
            if process.returncode != 0 or not 100 < part.stat().st_size <= MAX_PREVIEW_BYTES:
                return False
            result = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(part)],
                                    capture_output=True, check=True, timeout=10)
            duration = float(json.loads(result.stdout)["format"]["duration"])
            expected = min(PREVIEW_SECONDS, manifest["duration_seconds"])
            if not .01 < duration <= expected + .5:
                return False
            if self._source(spec["video_id"])[1] != spec["version"]:
                return False
            if self._target(spec["video_id"], spec["version"], spec["path"]) != target:
                return False
            with self._condition:
                if self._closed:
                    return False
                os.replace(part, target)
            self._prune(target.parent, pinned=target)
            return True
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            return False
        finally:
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass

    def _prune(self, folder: Path, reserve: int = 0, pinned: Path | None = None) -> None:
        if folder.is_symlink() or folder.parent.is_symlink():
            return
        # Only this serial worker calls prune, before/after its own encoding.
        # Other precisely named parts therefore belong to interrupted runs.
        for part in folder.glob("*.part"):
            if CACHE_NAME.fullmatch(part.with_suffix(".mp4").name) and not part.is_symlink() and part.is_file():
                part.unlink()
        files = [p for p in folder.iterdir() if CACHE_NAME.fullmatch(p.name) and not p.is_symlink() and p.is_file()]
        files.sort(key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in files)
        count = len(files)
        for path in files:
            if total + reserve <= MAX_CACHE_BYTES and count + bool(reserve) <= MAX_CACHE_FILES:
                break
            if path == pinned:
                continue
            size = path.stat().st_size
            path.unlink()
            total -= size
            count -= 1

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._queue.clear()
            if self._process is not None and self._process.poll() is None:
                self._process.kill()
            self._condition.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=10)
