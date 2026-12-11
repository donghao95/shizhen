"""In-memory video list: ordering, cursor, review status, reinsertion."""
from __future__ import annotations

import hashlib
import threading
import time
from collections.abc import Callable
from pathlib import Path

from ..models import AppSettings, ManifestEntry, VideoEntry
from .constants import VIDEO_EXTENSIONS
from .media_meta import media_meta_from_entry


def stable_id(path: Path, *, size: int | None = None, rel: str | None = None, source_dir: str = "") -> str:
    """视频 ID 依赖相对源目录路径 + 大小。

    不含绝对路径与 mtime：库整体搬迁后 ID 不变。
    含相对路径：递归扫描时不同子目录的同名文件不会撞 ID。
    扫描循环可传入已知 size/rel，避免二次 resolve/stat。
    """
    if size is None:
        size = path.stat().st_size
    if rel is None:
        rel = path.name
        try:
            source = Path(source_dir) if source_dir else None
            if source is not None:
                rel = str(path.resolve().relative_to(source.resolve()))
        except (OSError, ValueError):
            rel = path.name
    payload = f"{rel}|{size}"
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


class VideoIndex:
    """Ordered video list + current cursor + per-entry review status.

    处理只改条目状态、不移除条目；审查导航只走 pending（见设计文档 §2）。
    """

    def __init__(
        self,
        *,
        lock: threading.RLock,
        settings_provider: Callable[[], AppSettings],
    ) -> None:
        self._lock = lock
        self._settings = settings_provider
        self.videos: list[VideoEntry] = []
        self._by_id: dict[str, VideoEntry] = {}
        self.cursor = 0
        # 列表内容版本号：任何增删替换都递增，供下游缓存（如批量清理候选）失效
        self.version = 0

    # ---- lookup ----

    def find(self, video_id: str) -> VideoEntry | None:
        with self._lock:
            return self._by_id.get(video_id)

    def snapshot(self) -> list[VideoEntry]:
        with self._lock:
            return list(self.videos)

    def __len__(self) -> int:
        # 调用方普遍已持锁；供 get_video_window 在锁内使用
        return len(self.videos)

    def current(self) -> VideoEntry | None:
        """当前待审查条目；游标落在已处理条目上时自愈到最近的待审查（先向后、再向前）。

        全部处理完（无 pending）返回 None——UI 据此显示"已全部处理"空态。
        current() 会写 cursor，必须持锁——此前无锁。
        """
        with self._lock:
            if not self.videos:
                return None
            self.cursor = max(0, min(self.cursor, len(self.videos) - 1))
            if self.videos[self.cursor].status == "pending":
                return self.videos[self.cursor]
            found = self._find_pending(self.cursor + 1, 1)
            if found is None:
                found = self._find_pending(self.cursor - 1, -1)
            if found is None:
                return None
            self.cursor = found
            return self.videos[found]

    def step(self, delta: int) -> None:
        """在待审查条目间移动 delta 步；已处理条目不参与审查导航。"""
        with self._lock:
            if not self.videos or delta == 0:
                return
            direction = 1 if delta > 0 else -1
            index = self.cursor
            for _ in range(abs(delta)):
                found = self._find_pending(index + direction, direction)
                if found is None:
                    break
                index = found
            self.cursor = index

    def _find_pending(self, start: int, direction: int) -> int | None:
        """从 start 起沿 direction 找第一个待审查条目；找不到返回 None。调用方需持锁。"""
        index = start
        while 0 <= index < len(self.videos):
            if self.videos[index].status == "pending":
                return index
            index += direction
        return None

    def set_status(
        self,
        video_id: str,
        status: str,
        *,
        operation_id: str | None = None,
        processed_at: float | None = None,
    ) -> bool:
        """更新条目审查状态（条目留在列表原位）。返回是否找到该条目。

        处理类状态顺带记下最后一次操作与时间；翻回 pending（撤回）时清空追踪。
        """
        with self._lock:
            video = self._by_id.get(video_id)
            if video is None:
                return False
            touched = False
            if video.status != status:
                video.status = status
                touched = True
            if status == "pending":
                if video.last_operation_id or video.processed_at:
                    video.last_operation_id = ""
                    video.processed_at = 0.0
                    touched = True
            else:
                if operation_id:
                    video.last_operation_id = operation_id
                video.processed_at = processed_at if processed_at is not None else time.time()
            if touched:
                self.version += 1
            return True

    def select_by_id(self, video_id: str) -> bool:
        with self._lock:
            for idx, video in enumerate(self.videos):
                if video.video_id == video_id:
                    self.cursor = idx
                    return True
            return False

    def advance_to_next_pending(self) -> None:
        """处理完当前条后：游标移到下一个待审查；没有则回退到上一个；都没有则原地不动。"""
        with self._lock:
            if not self.videos:
                return
            nxt = self._find_pending(self.cursor + 1, 1)
            if nxt is None:
                nxt = self._find_pending(self.cursor - 1, -1)
            if nxt is not None:
                self.cursor = nxt

    def reset_cursor_to_first_pending(self) -> None:
        with self._lock:
            found = self._find_pending(0, 1)
            self.cursor = found if found is not None else 0

    def restore_cursor(self, index: int) -> None:
        """恢复快照游标：落在待审查条目上才用它，否则退到第一个待审查。"""
        with self._lock:
            if 0 <= index < len(self.videos) and self.videos[index].status == "pending":
                self.cursor = index
                return
            found = self._find_pending(0, 1)
            self.cursor = found if found is not None else 0

    def pending_count(self) -> int:
        with self._lock:
            return sum(1 for video in self.videos if video.status == "pending")

    # ---- list mutation ----

    def replace(self, videos: list[VideoEntry]) -> None:
        with self._lock:
            self.version += 1
            self.videos = videos
            self.rebuild()
            self.cursor = min(self.cursor, max(len(self.videos) - 1, 0))

    def clear(self) -> None:
        with self._lock:
            self.version += 1
            self.videos = []
            self._by_id = {}
            self.cursor = 0

    def rebuild(self) -> None:
        self._by_id = {video.video_id: video for video in self.videos}

    def reinsert(
        self, path: Path, entry_for: Callable[[str], ManifestEntry | None], *, restored_from: str | None = None,
    ) -> bool:
        """把恢复回源目录的文件插回内存列表，并选中它。返回是否插入。"""
        settings = self._settings()
        if not settings.source_dir:
            return False
        try:
            resolved = path.resolve()
            source = Path(settings.source_dir).resolve()
            # 递归扫描时子目录视频也要能插回，不能只认源目录根
            if not resolved.is_relative_to(source):
                return False
            if not settings.include_subdirs and resolved.parent != source:
                return False
        except OSError:
            return False
        if not resolved.is_file() or resolved.suffix.lower() not in VIDEO_EXTENSIONS:
            return False

        video_id = stable_id(resolved, source_dir=settings.source_dir)
        with self._lock:
            self.version += 1
            for idx, video in enumerate(self.videos):
                if video.video_id == video_id:
                    if restored_from:
                        self.set_status(video_id, "pending")
                    self.cursor = idx
                    return False

            entry = entry_for(video_id)
            new_video = VideoEntry(
                video_id=video_id,
                path=resolved,
                size_bytes=resolved.stat().st_size,
                **media_meta_from_entry(entry),
            )
            # 重名避让改变 ID：替换原来的已处理槽位，不能把旧路径上的新文件
            # 翻回 pending。若旧槽位已被重扫替换成待审查文件，则保留它并另行插入。
            for idx, video in enumerate(self.videos):
                if video.video_id == restored_from and video.status != "pending":
                    self.videos[idx] = new_video
                    self.rebuild()
                    self.cursor = idx
                    return True
            # 与 _iter_video_candidates / os.walk 一致：
            # 先当前目录文件（按名），再子目录；用 (父相对路径, 文件名) 作为排序键
            insert_at = self._walk_order_insert_position(resolved, source)
            self.videos.insert(insert_at, new_video)
            self.rebuild()
            self.cursor = insert_at
        return True

    def _walk_order_insert_position(self, resolved: Path, source: Path) -> int:
        try:
            rel = resolved.relative_to(source)
        except ValueError:
            rel = Path(resolved.name)
        rel_parent = str(rel.parent).replace("\\", "/").lower() if rel.parent != Path(".") else ""
        rel_key = (rel_parent, rel.name.lower())

        def _walk_sort_key(video_path: Path) -> tuple[str, str]:
            try:
                item = video_path.resolve().relative_to(source)
            except (OSError, ValueError):
                return ("", video_path.name.lower())
            parent = str(item.parent).replace("\\", "/").lower() if item.parent != Path(".") else ""
            return (parent, item.name.lower())

        insert_at = len(self.videos)
        for idx, video in enumerate(self.videos):
            if _walk_sort_key(video.path) > rel_key:
                insert_at = idx
                break
        return insert_at
