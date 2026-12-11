"""Read-only, bounded source-video delivery for the first feed stage."""
from __future__ import annotations

import asyncio
import json
import math
import subprocess
import threading
from pathlib import Path

from .constants import FFPROBE_TIMEOUT_SECONDS
from .feed_preview import FeedPreview
from .feed_remux import FeedRemux, codec_string
from .videos import VideoIndex


class FeedMedia:
    def __init__(self, *, index: VideoIndex, settings_provider, preview_dir_provider) -> None:
        self._index = index
        self._settings = settings_provider
        self._preview_dir = preview_dir_provider
        self._probe_slots = threading.BoundedSemaphore(2)
        self._cache_lock = threading.Lock()
        self._cache: dict[tuple[str, str], dict] = {}
        self._remux = FeedRemux()
        self._preview = FeedPreview(self.source, self.manifest, lambda: self._settings().source_dir)

    def close(self) -> None:
        self._remux.close()
        self._preview.close()

    def warm_previews(self, video_ids: list[str]) -> list[dict]:
        return self._preview.warm(video_ids)

    def preview_file(self, video_id: str, version: str) -> Path:
        return self._preview.file(video_id, version)

    async def fragment(self, video_id: str, version: str, start: float, disconnected, *, lightweight: bool = False) -> bytes:
        manifest = await asyncio.to_thread(self.manifest, video_id)
        path, actual_version = self.source(video_id)
        if version != actual_version or manifest["source_version"] != version:
            raise ValueError("video changed, please refresh")
        if lightweight and manifest["video_tracks"]:
            manifest = dict(manifest, remux_video_index=manifest["video_tracks"][0]["index"],
                            remux_audio_index=manifest["audio_tracks"][0]["index"] if manifest["audio_tracks"] else None)
        elif manifest["mode"] != "remux":
            raise RuntimeError("media cannot be remuxed")
        if not math.isfinite(start) or start < 0 or start >= manifest["duration_seconds"]:
            raise ValueError("invalid fragment start")
        result = await self._remux.fragment(path, manifest, start, disconnected, lightweight=lightweight)
        if self.source(video_id)[1] != version:
            raise ValueError("video changed, please refresh")
        return result

    def source(self, video_id: str) -> tuple[Path, str]:
        video = self._index.find(video_id)
        if video is None or video.status != "pending":
            raise FileNotFoundError("video not found")
        source_root = self._settings().source_dir
        if not source_root:
            raise FileNotFoundError("video not found")
        try:
            path = video.path.resolve(strict=True)
            root = Path(source_root).resolve(strict=True)
            if not path.is_relative_to(root) or not path.is_file():
                raise FileNotFoundError("video not found")
            stat = path.stat()
        except (OSError, RuntimeError) as exc:
            raise FileNotFoundError("video not found") from exc
        # The stable video_id uses relative path and size only. The feed also
        # needs a per-file revision to reject an in-place replacement.
        version = f"{stat.st_dev:x}-{stat.st_ino:x}-{stat.st_size:x}-{stat.st_mtime_ns:x}"
        return path, version

    def manifest(self, video_id: str) -> dict:
        path, version = self.source(video_id)
        key = (video_id, version)
        with self._cache_lock:
            cached = self._cache.get(key)
        if cached is not None:
            return self._with_preview_start(dict(cached), path, video_id)

        # File suffix is only a container hint. ffprobe must corroborate it.
        if not self._probe_slots.acquire(timeout=1):
            raise RuntimeError("feed media probe busy")
        try:
            completed = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries",
                 "format=duration,format_name:stream=index,codec_type,codec_name,profile,level,pix_fmt,width,height,sample_rate,channels,disposition,extradata",
                 "-show_data", "-of", "json", str(path)],
                capture_output=True, text=True, check=False, timeout=FFPROBE_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired):
            completed = None
        finally:
            self._probe_slots.release()

        info: dict = {}
        if completed is not None and completed.returncode == 0:
            try:
                info = json.loads(completed.stdout or "{}")
            except json.JSONDecodeError:
                pass
        fmt = info.get("format") or {}
        streams = info.get("streams") or []
        video_streams = [item for item in streams if item.get("codec_type") == "video"]
        audio_streams = [item for item in streams if item.get("codec_type") == "audio"]
        format_names = set(str(fmt.get("format_name") or "").split(","))
        suffix = path.suffix.lower()
        mime = ""
        if suffix in {".mp4", ".m4v", ".mov"} and format_names.intersection({"mov", "mp4", "m4a", "3gp", "3g2", "mj2"}):
            mime = "video/mp4"
        elif suffix == ".webm" and "matroska" in format_names and video_streams:
            mime = "video/webm"
        try:
            duration = float(fmt.get("duration") or 0)
        except (TypeError, ValueError):
            duration = 0.0
        if not math.isfinite(duration):
            duration = 0.0
        playable = bool(mime and video_streams)
        result = {
            "video_id": video_id,
            "source_version": version,
            "mode": "direct" if playable else "poster",
            "mime_type": mime if playable else "",
            "duration_seconds": max(0.0, duration),
            "video_tracks": video_streams,
            "audio_tracks": audio_streams,
            "reason": "" if playable else "当前文件尚无可直接播放的格式，可查看截图并继续分拣",
        }
        if "mpegts" in format_names and video_streams and duration > 0:
            video_codec = codec_string(video_streams[0])
            audio = next((s for s in audio_streams if s.get("codec_name") == "aac" and s.get("profile") == "LC"), None)
            if video_codec:
                codecs = video_codec + (", mp4a.40.2" if audio else "")
                result.update(mode="remux", mime_type=f'video/mp4; codecs="{codecs}"', reason="",
                              remux_video_index=video_streams[0]["index"],
                              remux_audio_index=audio["index"] if audio else None,
                              audio_notice="原音轨暂不兼容，当前仅播放画面" if audio_streams and not audio else "")
            else:
                result["reason"] = f"TS 的 {video_streams[0].get('codec_name', '未知')} 视频编码暂不兼容"
        for stream in video_streams + audio_streams:
            stream.pop("extradata", None)
        with self._cache_lock:
            # Bound cache growth; this data is only a playback hint.
            if len(self._cache) >= 128:
                self._cache.clear()
            self._cache[key] = result
        return self._with_preview_start(dict(result), path, video_id)

    def _with_preview_start(self, result: dict, path: Path, video_id: str) -> dict:
        # Screenshot generation may finish after the ffprobe result was cached.
        # Read its tiny timing sidecar separately on every manifest request.
        try:
            preview_dir = self._preview_dir(video_id)
            timing = json.loads((preview_dir / "preview-times.json").read_text(encoding="utf-8"))
            stat = path.stat()
            if (timing.get("size") == stat.st_size and timing.get("mtime_ns") == stat.st_mtime_ns
                    and any((preview_dir / f"shot_01{ext}").is_file() for ext in (".webp", ".jpg", ".jpeg", ".png"))):
                result["preview_start_seconds"] = max(0.0, float(timing.get("first_seconds") or 0))
        except (OSError, ValueError, TypeError, KeyError):
            pass
        return result
