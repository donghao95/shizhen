"""Read-model assembly: VideoView construction for the dashboard/API."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from ..models import ManifestEntry, VideoEntry, VideoView
from .ledger import ManifestLedger
from .media_meta import merged_media_meta
from .previews import PreviewCache

# 字幕预览只取前 16KB：只需 8 行对白，没必要整读一个可能 100KB+ 的文件
_SUBTITLE_PREVIEW_BYTES = 16 * 1024
# 缓存上限：超过后按插入序淘汰（工作集 ≈ 当前条 + 单页列表，很小）
_CACHE_MAX_ENTRIES = 512


class _SidecarIndex:
    """按目录缓存的 .srt 旁挂文件清单。

    此前每个 VideoView 构建都做一次 exists() + glob()：1293 条的 /videos/all
    实测 2.07 秒，几乎全花在这上面（FUSE 上更糟）。改为每目录一次 readdir，
    按 (目录 mtime, TTL) 失效；同批多视频共享一次扫描结果。
    """

    def __init__(self, ttl_seconds: float = 0.5) -> None:
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        # dir -> (captured_monotonic, dir_mtime, sorted srt names)
        self._cache: dict[str, tuple[float, float, list[str]]] = {}

    def srt_names(self, directory: Path) -> list[str]:
        try:
            dir_mtime = directory.stat().st_mtime
        except OSError:
            return []
        now = time.monotonic()
        key = str(directory)
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and now - hit[0] <= self._ttl and hit[1] == dir_mtime:
                return hit[2]
        names: list[str] = []
        try:
            with os.scandir(directory) as scan:
                for entry in scan:
                    name = entry.name
                    if name.lower().endswith(".srt") and entry.is_file():
                        names.append(name)
        except OSError:
            # 目录被搬走/并发 park：按无旁挂处理
            return []
        names.sort()
        with self._lock:
            self._cache[key] = (now, dir_mtime, names)
        return names


class _SubtitlePreviewCache:
    """(路径, mtime) 键控的字幕预览文本；文件重写会换 key，自动失效。"""

    def __init__(self, max_entries: int = _CACHE_MAX_ENTRIES) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, float], str] = {}
        self._max = max_entries

    def get(self, path: Path) -> str:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return ""
        key = (str(path), mtime)
        with self._lock:
            hit = self._entries.get(key)
        if hit is not None:
            return hit
        text = self._read_preview(path)
        with self._lock:
            if len(self._entries) >= self._max:
                # dict 保插入序：弹掉最早写入的一半，避免反复抖动
                for stale in list(self._entries)[: self._max // 2]:
                    self._entries.pop(stale, None)
            self._entries[key] = text
        return text

    @staticmethod
    def _read_preview(path: Path) -> str:
        try:
            with path.open("rb") as handle:
                raw = handle.read(_SUBTITLE_PREVIEW_BYTES).decode("utf-8", errors="ignore")
        except OSError:
            # Delete/archive can park a sidecar between the existence check
            # and the read.  A transient missing preview must not make the
            # state endpoint fail while an operation is in flight.
            return ""
        lines: list[str] = []
        for line in raw.splitlines():
            clean = line.strip()
            if not clean or clean.isdigit() or "-->" in clean:
                continue
            lines.append(clean)
            if len(lines) >= 8:
                break
        return "\n".join(lines)


class VideoViewBuilder:
    """Builds API-facing VideoView objects (preview URLs, subtitle preview)."""

    def __init__(self, *, ledger: ManifestLedger, previews: PreviewCache, subtitles: bool = True) -> None:
        self._ledger = ledger
        self._previews = previews
        self._subtitles = subtitles
        self._sidecars = _SidecarIndex()
        self._subtitle_previews = _SubtitlePreviewCache()

    def build(self, video: VideoEntry, index: int, total: int) -> VideoView:
        entry = self._ledger.entry_for(video)
        # Prefer in-memory values; fall back to manifest for items not yet hydrated.
        duration = video.duration_seconds or float(entry.cached_duration_seconds or 0.0)
        media = merged_media_meta(video, entry)
        # mtime 已在 PreviewCache.listing 里随目录扫描算好，这里不再逐图 stat
        preview_paths, preview_version = self._previews.listing(video.video_id)
        preview_files = [f"api/previews/{video.video_id}/{path.name}" for path in preview_paths]

        subtitle_path, subtitle_source = self._pick_display_subtitle(video, entry) if self._subtitles else (None, "")
        subtitle_preview = (
            self._subtitle_previews.get(subtitle_path) if subtitle_path is not None else ""
        )
        try:
            subtitle_version = subtitle_path.stat().st_mtime if subtitle_path and subtitle_path.exists() else 0.0
        except OSError:
            subtitle_version = 0.0

        return VideoView(
            video_id=video.video_id,
            name=video.path.name,
            source_path=str(video.path),
            size_bytes=video.size_bytes,
            duration_seconds=duration,
            index=index + 1,
            total=total,
            preview_urls=preview_files,
            preview_version=preview_version,
            subtitle_preview=subtitle_preview,
            subtitle_version=subtitle_version,
            subtitle_source=subtitle_source,
            detected_language=entry.detected_language,
            has_previews=bool(preview_files),
            has_original_subtitle=bool(self._subtitles and entry.original_subtitle and Path(entry.original_subtitle).exists()),
            has_translated_subtitle=bool(self._subtitles and entry.translated_subtitle and Path(entry.translated_subtitle).exists()),
            is_busy=video.is_busy,
            status=video.status,
            **media,
        )

    def _pick_display_subtitle(self, video: VideoEntry, entry: ManifestEntry) -> tuple[Path | None, str]:
        if entry.original_subtitle:
            path = Path(entry.original_subtitle)
            if path.exists():
                return path, "temporary original subtitle"
        stem = video.path.stem
        prefix = f"{stem}_"
        for name in self._sidecars.srt_names(video.path.parent):
            if name == f"{stem}.srt" or name.startswith(prefix):
                path = video.path.parent / name
                if path.exists():
                    return path, "source sidecar subtitle"
        return None, ""
