"""扫描成功后的缓存垃圾回收：清掉「不在会话列表、也无人引用」的缓存产物。

安全优先（见 docs/会话列表与扫描清理设计.md §3.4）：
- 候选名必须匹配 16 位十六进制 id，不符合的一律不动（手动放进来的东西不碰）；
- 只处理 previews / subtitles / playback 三个已知子目录；
- 每次删除都过 `delete_path_if_safe`（解析后 is_relative_to，非前缀比较）；
- 字幕是 whisper 产物、重生成很贵 → 进 `.shizhen/_gc/<日期>/` 隔离 7 天再清；
- 逐条失败只记日志，不中断整轮回收。
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from .cache_paths import CachePaths
from .fsutil import delete_path_if_safe, move_path_safely

# 与 stable_id 的输出格式一致：sha1(...)[:16]
VIDEO_ID_PATTERN = re.compile(r"^[0-9a-f]{16}$")
# 字幕隔离天数；搬移失败的 .part 残片超过这个时长才算垃圾（避免删正在写的）
QUARANTINE_DAYS = 7
STALE_PART_SECONDS = 24 * 3600
# 递归找 .part 时跳过的目录：回收站（有自己的清理）与隔离区（只按日期清）
_PART_WALK_SKIP = {"_trash", "_gc"}


def is_video_id(name: str) -> bool:
    return bool(VIDEO_ID_PATTERN.match(name))


@dataclass(slots=True)
class GcResult:
    removed_previews: int = 0
    removed_playback: int = 0
    quarantined_subtitles: int = 0
    purged_quarantine: int = 0
    removed_parts: int = 0
    freed_bytes: int = 0
    skipped_reason: str = ""

    @property
    def removed_total(self) -> int:
        return (
            self.removed_previews
            + self.removed_playback
            + self.purged_quarantine
            + self.removed_parts
        )

    def summary(self) -> str:
        if self.skipped_reason:
            return f"cache gc skipped: {self.skipped_reason}"
        return (
            f"cache gc: previews={self.removed_previews} playback={self.removed_playback} "
            f"subtitles_quarantined={self.quarantined_subtitles} "
            f"quarantine_purged={self.purged_quarantine} parts={self.removed_parts} "
            f"freed={self.freed_bytes / 1048576:.1f}MB"
        )


def _tree_size(path: Path) -> int:
    """目录/文件的字节数；读不到算 0（只用于统计，不影响删除决策）。"""
    total = 0
    try:
        if path.is_dir():
            for root, _dirs, files in os.walk(path):
                for name in files:
                    try:
                        total += os.stat(os.path.join(root, name)).st_size
                    except OSError:
                        continue
        else:
            total = path.stat().st_size
    except OSError:
        return 0
    return total


class CacheGarbageCollector:
    """只按 id 清理三个已知缓存子目录；调用方负责判定「本次扫描可 GC」。"""

    def __init__(self, *, cache_paths: CachePaths, log) -> None:
        self._paths = cache_paths
        self._log = log

    # ---- entry point ----

    def collect(self, keep_ids: set[str], *, now: float | None = None) -> GcResult:
        """回收不在 keep_ids 里的缓存；keep_ids 由调用方按保留集合算好。"""
        result = GcResult()
        cache_root = self._paths.cache_root()
        if cache_root is None or not cache_root.is_dir():
            result.skipped_reason = "cache root unavailable"
            return result
        now = time.time() if now is None else now

        self._clean_previews(cache_root, keep_ids, result)
        self._clean_playback(cache_root, keep_ids, result)
        self._quarantine_subtitles(cache_root, keep_ids, result, now=now)
        self._purge_quarantine(cache_root, result, now=now)
        self._clean_stale_parts(cache_root, result, now=now)
        return result

    # ---- per-target passes ----

    def _clean_previews(self, cache_root: Path, keep_ids: set[str], result: GcResult) -> None:
        target_root = cache_root / "previews"
        for path in self._id_children(target_root):
            if path.name in keep_ids:
                continue
            size = _tree_size(path)
            if self._remove(path, cache_root, result):
                result.removed_previews += 1
                result.freed_bytes += size

    def _clean_playback(self, cache_root: Path, keep_ids: set[str], result: GcResult) -> None:
        target_root = cache_root / "playback"
        for path in self._id_children(target_root, suffix=".mp4"):
            if path.stem in keep_ids:
                continue
            size = _tree_size(path)
            if self._remove(path, cache_root, result):
                result.removed_playback += 1
                result.freed_bytes += size

    def _quarantine_subtitles(self, cache_root: Path, keep_ids: set[str], result: GcResult, *, now: float) -> None:
        target_root = cache_root / "subtitles"
        quarantine = self._quarantine_dir(cache_root, now)
        for path in self._id_children(target_root):
            if path.name in keep_ids:
                continue
            try:
                quarantine.mkdir(parents=True, exist_ok=True)
                dest = quarantine / path.name
                if dest.exists():
                    # 同一 id 只可能重复隔离（上一次隔离后又被重建）：留新弃旧
                    shutil.rmtree(dest, ignore_errors=True)
                move_path_safely(path, dest)
            except OSError as exc:
                self._log(logging.WARNING, f"cache gc: failed to quarantine subtitle {path.name}: {exc}")
                continue
            result.quarantined_subtitles += 1

    def _purge_quarantine(self, cache_root: Path, result: GcResult, *, now: float) -> None:
        gc_root = cache_root / "_gc"
        if not gc_root.is_dir():
            return
        cutoff = datetime.fromtimestamp(now) - timedelta(days=QUARANTINE_DAYS)
        for child in self._children(gc_root):
            if not child.is_dir():
                continue
            try:
                day = datetime.strptime(child.name, "%Y-%m-%d")
            except ValueError:
                continue  # 不是日期目录：不是本模块建的，不动
            if day > cutoff:
                continue
            size = _tree_size(child)
            if self._remove(child, cache_root, result):
                result.purged_quarantine += 1
                result.freed_bytes += size

    def _clean_stale_parts(self, cache_root: Path, result: GcResult, *, now: float) -> None:
        for path in self._iter_part_files(cache_root):
            try:
                if now - path.stat().st_mtime < STALE_PART_SECONDS:
                    continue
            except OSError:
                continue
            size = _tree_size(path)
            if self._remove(path, cache_root, result):
                result.removed_parts += 1
                result.freed_bytes += size

    # ---- helpers ----

    def _id_children(self, root: Path, *, suffix: str = "") -> list[Path]:
        """列出命名形如 <16位id><suffix> 的直接子项；其他名字一概不看。"""
        result: list[Path] = []
        for child in self._children(root):
            name = child.name
            if suffix:
                if not name.endswith(suffix):
                    continue
                name = name[: -len(suffix)]
            if is_video_id(name):
                result.append(child)
        return result

    def _children(self, root: Path) -> list[Path]:
        if not root.is_dir():
            return []
        try:
            return list(root.iterdir())
        except OSError as exc:
            self._log(logging.WARNING, f"cache gc: cannot list {root}: {exc}")
            return []

    def _quarantine_dir(self, cache_root: Path, now: float) -> Path:
        stamp = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
        return cache_root / "_gc" / stamp / "subtitles"

    def _remove(self, path: Path, cache_root: Path, result: GcResult) -> bool:
        try:
            delete_path_if_safe(path, cache_root)
        except (OSError, RuntimeError) as exc:
            self._log(logging.WARNING, f"cache gc: refused/failed to remove {path.name}: {exc}")
            return False
        return True

    def _iter_part_files(self, cache_root: Path) -> Iterable[Path]:
        for root, dirs, files in os.walk(cache_root):
            dirs[:] = [d for d in dirs if d not in _PART_WALK_SKIP]
            for name in files:
                if name.endswith(".part"):
                    yield Path(root) / name
