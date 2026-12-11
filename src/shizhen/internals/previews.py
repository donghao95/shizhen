"""Preview image enumeration with a short TTL cache."""
from __future__ import annotations

import shutil
import tempfile
import time
from pathlib import Path

from .cache_paths import CachePaths

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
PREVIEW_LIST_CACHE_TTL = 0.5


def publish_preview_group(stage: Path, directory: Path) -> None:
    """Commit a completed group under the service lock. Undo a failed rename."""
    fresh = sorted(stage.iterdir(), key=lambda p: (p.name == "preview-times.json", p.name))
    names = {path.name for path in fresh}
    old = [p for p in directory.iterdir() if p.is_file() and not p.is_symlink() and (
        p.suffix.lower() in IMAGE_SUFFIXES or p.name == "preview-times.json"
    )]
    # Keep backups outside the auto-cleaned staging dir if rollback itself fails.
    backup = Path(tempfile.mkdtemp(dir=directory, prefix=".previous-"))
    retired, published = [], []
    try:
        # Existing URLs stay readable until their replacement is ready. A rename
        # to the live name is atomic, even when regenerating a WebP group.
        for path in old:
            if path.name in names:
                try:
                    (backup / path.name).hardlink_to(path)
                except OSError:
                    shutil.copy2(path, backup / path.name)
        for path in fresh:
            published.append(path.replace(directory / path.name))
        for path in old:
            if path.name not in names:
                retired.append(path.replace(backup / path.name))
    except OSError:
        try:
            for path in retired:
                path.replace(directory / path.name)
            for path in reversed(published):
                saved = backup / path.name
                if saved.exists():
                    saved.replace(path)
                else:
                    path.replace(stage / path.name)
        except OSError as recovery_error:
            raise RuntimeError(f"preview rollback failed; recover previous images from {backup}") from recovery_error
        shutil.rmtree(backup, ignore_errors=True)
        raise
    shutil.rmtree(backup, ignore_errors=True)


class PreviewCache:
    """按 ID 枚举预览图；短 TTL 缓存。

    不用目录 mtime：部分 NAS/网络盘创建子文件后目录 mtime 不变，
    会把「生成完成后」的列表一直缓存成空。
    """

    def __init__(self, cache_paths: CachePaths) -> None:
        self._paths = cache_paths
        # video_id -> (扫描时刻, 文件列表, 最大 mtime)；mtime 与列表一次扫描算好，
        # 调用方（views.build）不用再对每张图 stat 一遍
        self._cache: dict[str, tuple[float, list, float]] = {}

    def listing(self, video_id: str) -> tuple[list, float]:
        """(预览图列表, 最新 mtime)；mtime 与列表同一 TTL 缓存。"""
        preview_dir = self._paths.preview_dir(video_id)
        if not preview_dir.is_dir():
            self._cache.pop(video_id, None)
            return [], 0.0
        cached = self._cache.get(video_id)
        now = time.monotonic()
        if cached is not None and (now - cached[0]) < PREVIEW_LIST_CACHE_TTL:
            return list(cached[1]), cached[2]
        try:
            by_stem = {}
            for path in sorted(preview_dir.iterdir()):
                suffix = path.suffix.lower()
                if (suffix not in IMAGE_SUFFIXES or path.is_symlink() or not path.is_file()
                        or path.stat().st_size == 0):
                    continue
                if suffix == ".webp" or path.stem not in by_stem:
                    by_stem[path.stem] = path
            files = sorted(by_stem.values())
        except OSError:
            return (list(cached[1]), cached[2]) if cached else ([], 0.0)
        version = 0.0
        for path in files:
            try:
                version = max(version, path.stat().st_mtime)
            except OSError:
                continue
        self._cache[video_id] = (now, files, version)
        return list(files), version

    def files_for(self, video_id: str) -> list:
        return self.listing(video_id)[0]

    def invalidate(self, video_id: str | None = None) -> None:
        if video_id is None:
            self._cache.clear()
        else:
            self._cache.pop(video_id, None)
