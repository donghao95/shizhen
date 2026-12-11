"""Source directory scanning and folder browsing."""
from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from ..config import same_dir
from ..manifest import ManifestStore
from ..models import AppSettings, ManifestEntry, ScanStatusModel, VideoEntry
from .constants import (
    FOLDER_STATS_MAX_FILES,
    FOLDER_STATS_MAX_SECONDS,
    FOLDER_VIDEO_LIST_MAX,
    SCAN_PROGRESS_EVERY_N,
    SCAN_PROGRESS_MIN_INTERVAL,
    SKIP_DIR_NAMES,
    VIDEO_EXTENSIONS,
)
from .ledger import ManifestLedger
from .media_meta import media_meta_from_entry
from .previews import PreviewCache
from .videos import VideoIndex, stable_id


def should_skip_dir_name(name: str) -> bool:
    lowered = name.lower()
    if lowered in SKIP_DIR_NAMES:
        return True
    return lowered.startswith(".")


def skipped_walk_roots(
    walk_root: Path,
    *,
    archive_dir: Path | str | None = None,
    trash_root: Path | str | None = None,
) -> tuple[Path, ...]:
    """遍历 walk_root 时要跳过的「应用自有」目录，按解析后路径比对，不靠目录名。

    回收站与归档目录都可能落在被遍历的目录内部，不跳过就会把已删除 / 已归档的视频
    当新视频扫回待审查队列：

    - 原地归档（archive_dir == source_dir）时回收站是 `<源目录>/_trash`；
    - 归档目录嵌在源目录里（如 `<源目录>/已完成`）时同理。

    按路径而不是按目录名判断：用户自己叫 `_trash` 的目录属于他的素材，不该被跳过。
    walk_root 自身永不跳过——原地归档下归档目录就等于源目录，跳过它等于跳过一切。
    """
    try:
        root = Path(walk_root).resolve()
    except OSError:
        return ()
    roots: list[Path] = []
    for candidate in (trash_root, archive_dir):
        if not candidate:
            continue
        try:
            resolved = Path(candidate).resolve()
        except OSError:
            continue
        if resolved == root or resolved in roots:
            continue
        if resolved.is_relative_to(root):
            roots.append(resolved)
    return tuple(roots)


def _is_skipped_dir(path: Path, skip_roots: frozenset[Path]) -> bool:
    """该目录是否属于要跳过的应用自有目录。skip_roots 为空时不做任何 resolve。"""
    if not skip_roots:
        return False
    try:
        return path.resolve() in skip_roots
    except OSError:
        return False


def _prune_skip_roots(dirs: list[str], parent: Path, skip_roots: frozenset[Path]) -> list[str]:
    """从 os.walk 的 dirs 里摘掉应用自有目录（已解析路径集合，通常为空）。"""
    return [
        name
        for name in dirs
        if not should_skip_dir_name(name) and not _is_skipped_dir(parent / name, skip_roots)
    ]


def iter_video_candidates(
    source_dir: Path,
    *,
    include_subdirs: bool,
    skip_roots: Iterable[Path] = (),
    on_error: Callable[[OSError], None] | None = None,
    readable_paths: Callable[[list[Path]], list[Path]] | None = None,
) -> Iterable[Path]:
    """遍历候选视频。on_error 收集目录级读取错误（判断能否安全 GC）。

    skip_roots 是 `skipped_walk_roots()` 给出的应用自有目录（回收站 / 嵌套的归档目录）。
    """
    if not include_subdirs:
        videos = [path for path in sorted(source_dir.iterdir())
                  if not path.is_symlink() and path.suffix.lower() in VIDEO_EXTENSIONS and path.is_file()]
        yield from readable_paths(videos) if readable_paths else videos
        return

    skip_set = frozenset(skip_roots)
    for root, dirs, files in os.walk(source_dir, onerror=on_error):
        parent = Path(root)
        dirs[:] = sorted(_prune_skip_roots(dirs, parent, skip_set))
        if readable_paths:
            dirs[:] = [path.name for path in readable_paths([parent / name for name in dirs])]
        videos = [parent / name for name in sorted(files) if Path(name).suffix.lower() in VIDEO_EXTENSIONS]
        videos = [path for path in videos if not path.is_symlink() and path.is_file()]
        yield from readable_paths(videos) if readable_paths else videos


@dataclass(slots=True)
class ScanCommit:
    """一次跑完的扫描提交：快照落盘与扫描后 GC 都以此为输入。"""

    source_dir: Path
    videos: list[VideoEntry] = field(default_factory=list)
    candidates: int = 0
    # 遍历过程中的目录级读取错误（权限/挂载异常）；非 0 表示磁盘视图不完整，
    # 此时清缓存可能把「只是这次没读到」的条目当垃圾删掉
    walk_errors: int = 0


def dir_video_stats(base: Path, *, skip_roots: Iterable[Path] = ()) -> dict:
    """统计目录内视频数量/体积（含子目录），并返回可浏览的视频清单。

    skip_roots 见 `skipped_walk_roots()`：目录选择器不该把回收站里的文件算成视频。
    """
    video_count = 0
    video_size = 0
    subdir_count = 0
    samples: list[str] = []
    videos: list[dict] = []
    videos_truncated = False
    truncated = False
    files_seen = 0
    started = time.monotonic()
    skip_set = frozenset(skip_roots)

    try:
        for child in base.iterdir():
            try:
                if child.is_dir() and not should_skip_dir_name(child.name) and not _is_skipped_dir(child, skip_set):
                    subdir_count += 1
            except OSError:
                continue
    except OSError:
        subdir_count = 0

    for root, dirs, files in os.walk(base):
        parent = Path(root)
        dirs[:] = _prune_skip_roots(dirs, parent, skip_set)
        for name in sorted(files):
            files_seen += 1
            if files_seen > FOLDER_STATS_MAX_FILES or (time.monotonic() - started) > FOLDER_STATS_MAX_SECONDS:
                truncated = True
                videos_truncated = True
                break
            path = parent / name
            if path.suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            video_count += 1
            video_size += size
            if len(samples) < 5:
                samples.append(path.name)
            if len(videos) < FOLDER_VIDEO_LIST_MAX:
                try:
                    rel = str(path.relative_to(base))
                except ValueError:
                    rel = path.name
                videos.append(
                    {
                        "name": path.name,
                        "rel_path": rel,
                        "size_bytes": size,
                    }
                )
            else:
                videos_truncated = True
        if truncated:
            break

    return {
        "video_count": video_count,
        "video_size_bytes": video_size,
        "subdir_count": subdir_count,
        "sample_video_names": samples,
        "videos": videos,
        "videos_truncated": videos_truncated,
        "stats_truncated": truncated,
    }


class Scanner:
    """Background scan of the source directory into the video index."""

    def __init__(
        self,
        *,
        lock: threading.RLock,
        scan_lock: threading.Lock,
        settings_provider: Callable[[], AppSettings],
        ledger: ManifestLedger,
        index: VideoIndex,
        previews: PreviewCache,
        log,
        notify: Callable[[], None],
        on_workflow_reset: Callable[[], None],
        trash_root_provider: Callable[[], Path | None] | None = None,
        on_list_committed: Callable[[ScanCommit], None] | None = None,
        before_scan: Callable[[], None] | None = None,
        readable_paths: Callable[[list[Path]], list[Path]] | None = None,
    ) -> None:
        self._lock = lock
        self._scan_lock = scan_lock
        self._settings = settings_provider
        self._ledger = ledger
        self._index = index
        self._previews = previews
        self._log = log
        self._notify = notify
        self._on_workflow_reset = on_workflow_reset
        self._on_list_committed = on_list_committed
        self._before_scan = before_scan
        self._readable_paths = readable_paths
        self._trash_root = trash_root_provider or (lambda: None)
        self.status = ScanStatusModel()
        self._thread: threading.Thread | None = None
        self._stop_requested = False

    def _walk_skip_roots(self, walk_root: Path) -> tuple[Path, ...]:
        """遍历时要跳过的应用自有目录（回收站 / 嵌在源目录里的归档目录）。"""
        return skipped_walk_roots(
            walk_root,
            archive_dir=self._settings().archive_dir,
            trash_root=self._trash_root(),
        )

    # ---- status ----

    def update_status(self, **changes: object) -> None:
        with self._lock:
            touched = False
            for key, value in changes.items():
                if not hasattr(self.status, key):
                    continue
                if getattr(self.status, key) != value:
                    setattr(self.status, key, value)
                    touched = True
            if touched:
                self.status.updated_at = time.time()
                self._notify()

    # ---- lifecycle ----

    def start(self) -> None:
        with self._lock:
            if not self._settings().source_dir:
                raise RuntimeError("source directory is not configured")
            if self.status.state in {"running", "stopping"}:
                return
            self._stop_requested = False
            self.update_status(
                state="running",
                scanned_videos=0,
                total_videos=0,
                current_path="",
                last_error=None,
            )
            worker = threading.Thread(
                target=self._worker,
                name="scan-worker",
                daemon=True,
            )
            self._thread = worker
        worker.start()

    def request_stop(self) -> None:
        with self._lock:
            if self.status.state == "running":
                self._stop_requested = True
                self.update_status(state="stopping")
                self._log(logging.INFO, "scan stop requested", recent=True)

    def reset_for_settings_change(self) -> None:
        """源目录/扫描选项变更时清零扫描状态（等待手动重扫）。"""
        with self._lock:
            self._stop_requested = False
            self.update_status(
                state="idle",
                scanned_videos=0,
                total_videos=0,
                current_path="",
                last_error=None,
            )

    def is_stop_requested(self) -> bool:
        with self._lock:
            return self._stop_requested

    def _worker(self) -> None:
        try:
            self.scan()
        except Exception as exc:
            self.update_status(state="stopped", last_error=str(exc), current_path="")
            self._log(logging.ERROR, f"scan failed: {exc}", recent=True, exc_info=True)

    # ---- scan ----

    def scan(self) -> None:
        with self._scan_lock:
            with self._lock:
                source_dir_value = self._settings().source_dir

            if not source_dir_value:
                with self._lock:
                    if self._settings().source_dir:
                        return
                    self._index.clear()
                    self._on_workflow_reset(force_idle=True)
                    self.update_status(
                        state="idle",
                        scanned_videos=0,
                        total_videos=0,
                        current_path="",
                        last_error=None,
                    )
                    self._log(logging.INFO, "scan skipped: source_dir is empty", recent=True)
                    self._notify()
                return

            if self._before_scan:
                self._before_scan()
            source_dir = Path(source_dir_value)
            if not source_dir.is_dir():
                # 拼错的路径不该被静默创建成空目录再扫个寂寞；报错让用户改设置
                raise FileNotFoundError(f"source directory does not exist: {source_dir}")
            self._log(logging.INFO, f"scan started: source_dir={source_dir}", recent=True)
            cache_root = source_dir / ".shizhen"
            for cache_dir in (cache_root, cache_root / "previews", cache_root / "subtitles"):
                if cache_dir.is_symlink() or not cache_dir.resolve().is_relative_to(source_dir.resolve()):
                    raise RuntimeError("refused symbolic link cache root")
            (cache_root / "previews").mkdir(parents=True, exist_ok=True)
            (cache_root / "subtitles").mkdir(parents=True, exist_ok=True)
            if self._before_scan:
                self._before_scan()
            manifest_store = ManifestStore(cache_root / "manifest.json")
            scanned_entries = manifest_store.load()
            settings = self._settings()
            walk_errors: list[OSError] = []
            candidates = list(
                iter_video_candidates(
                    source_dir,
                    include_subdirs=settings.include_subdirs,
                    skip_roots=self._walk_skip_roots(source_dir),
                    on_error=walk_errors.append,
                    readable_paths=self._readable_paths,
                )
            )
            if self._before_scan:
                self._before_scan()
            total_candidates = len(candidates)
            self.update_status(
                state="running",
                scanned_videos=0,
                total_videos=total_candidates,
                current_path="",
                last_error=None,
            )

            videos: list[VideoEntry] = []
            archived_ids: set[str] = set()
            # 归档目录 == 源目录 即原地归档模式：已标记的条目重扫时跳过
            skip_in_place = same_dir(settings.source_dir, settings.archive_dir)
            last_progress_at = 0.0
            for position, path in enumerate(candidates, start=1):
                if self.is_stop_requested():
                    self.update_status(
                        state="stopped",
                        scanned_videos=position - 1,
                        total_videos=total_candidates,
                        current_path="",
                        last_error=None,
                    )
                    self._log(logging.INFO, "scan stopped by user", recent=True)
                    return
                try:
                    size_bytes = path.stat().st_size
                except OSError:
                    continue
                try:
                    rel_for_id = str(path.relative_to(source_dir))
                except ValueError:
                    rel_for_id = path.name
                video_id = stable_id(path, size=size_bytes, rel=rel_for_id)
                cached_entry = scanned_entries.get(video_id)
                if skip_in_place and cached_entry is not None and cached_entry.archived:
                    archived_ids.add(video_id)
                    entry = cached_entry
                    entry.video_path = str(path)
                    scanned_entries[video_id] = entry
                    # 已整理条目进列表（状态 done），只是审查导航不显示
                    videos.append(
                        VideoEntry(
                            video_id=video_id,
                            path=path,
                            size_bytes=size_bytes,
                            status="done",
                            **media_meta_from_entry(cached_entry),
                        )
                    )
                    last_progress_at = self._maybe_push_progress(
                        position, total_candidates, path, source_dir, last_progress_at
                    )
                    continue
                videos.append(
                    VideoEntry(
                        video_id=video_id,
                        path=path,
                        size_bytes=size_bytes,
                        **media_meta_from_entry(cached_entry),
                    )
                )
                entry = cached_entry or ManifestEntry(video_path=str(path))
                entry.video_path = str(path)
                scanned_entries[video_id] = entry
                last_progress_at = self._maybe_push_progress(
                    position, total_candidates, path, source_dir, last_progress_at
                )

            valid_ids = {video.video_id for video in videos} | archived_ids
            scanned_entries = {
                key: value
                for key, value in scanned_entries.items()
                if key in valid_ids
            }

            with self._lock:
                if self._settings().source_dir != source_dir_value:
                    self._log(
                        logging.INFO,
                        f"scan discarded: source_dir changed during scan (expected={source_dir_value!r}, current={self._settings().source_dir!r})",
                        recent=True,
                    )
                    return

                merged_entries: dict[str, ManifestEntry] = {}
                for video in videos:
                    entry = self._ledger.entries.get(video.video_id) or scanned_entries.get(video.video_id)
                    if entry is None:
                        entry = ManifestEntry(video_path=str(video.path))
                    else:
                        entry.video_path = str(video.path)
                    if entry.archived and not skip_in_place:
                        # 离开原地模式：旧标记作废。必须在这里清——合并优先取 ledger
                        # 的内存对象，候选循环里清 scanned_entries 会被它覆盖，
                        # 残留的标记会在再次进入原地模式时把条目重新藏起来
                        entry.archived = False
                    merged_entries[video.video_id] = entry
                for archived_id in archived_ids:
                    entry = self._ledger.entries.get(archived_id) or scanned_entries.get(archived_id)
                    if entry is not None:
                        entry.archived = True
                        merged_entries[archived_id] = entry

                self._ledger.rebind(manifest_store, merged_entries)
                self._index.replace(videos)
                self._index.reset_cursor_to_first_pending()
                self._previews.invalidate()
                self._on_workflow_reset()
                manifest_entries_snapshot = dict(self._ledger.entries)
                self._stop_requested = False
                self.update_status(
                    state="idle",
                    scanned_videos=total_candidates,
                    total_videos=total_candidates,
                    current_path="",
                    last_error=None,
                )
                self._log(
                    logging.INFO,
                    f"scan completed: source_dir={source_dir} videos={len(self._index.videos)}",
                    recent=True,
                )

            manifest_store.save(manifest_entries_snapshot)
            if self._on_list_committed is not None:
                commit = ScanCommit(
                    source_dir=source_dir,
                    videos=list(videos),
                    candidates=total_candidates,
                    walk_errors=len(walk_errors),
                )
                if walk_errors:
                    self._log(
                        logging.WARNING,
                        f"scan walk errors: {len(walk_errors)} (first: {walk_errors[0]})",
                    )
                try:
                    self._on_list_committed(commit)
                except Exception as exc:  # noqa: BLE001 - 快照落盘/GC 失败不影响本次扫描结果
                    self._log(logging.WARNING, f"scan commit hook failed: {exc}")
            self._notify()

    def _maybe_push_progress(
        self, position: int, total: int, path: Path, source_dir: Path, last_progress_at: float
    ) -> float:
        """按需推送扫描进度；返回新的 last_progress_at（推送时才刷新）。"""
        now = time.monotonic()
        should_push = (
            position == 1
            or position == total
            or position % SCAN_PROGRESS_EVERY_N == 0
            or (now - last_progress_at) >= SCAN_PROGRESS_MIN_INTERVAL
        )
        if should_push:
            try:
                rel = path.relative_to(source_dir)
            except ValueError:
                rel = path.name
            self.update_status(
                scanned_videos=position,
                total_videos=total,
                current_path=str(rel),
            )
            return now
        return last_progress_at

    # ---- folder browsing ----

    def pick_folder(self, initial: str = "") -> dict:
        """列出 initial 目录下的子目录，供浏览器端目录选择器使用。

        取代原先的 tkinter 原生弹窗：服务可能跑在无桌面环境（NAS）上，
        也可能和浏览器不在同一台机器上，原生对话框既弹不出来也看不见。
        改为服务端浏览：返回当前目录、父目录与子目录列表，由前端渲染。
        """
        import string

        current = (initial or "").strip()
        if not current:
            if os.name == "nt":
                drives = [
                    {"name": f"{letter}:", "path": f"{letter}:\\"}
                    for letter in string.ascii_uppercase
                    if Path(f"{letter}:\\").exists()
                ]
                return {
                    "path": "",
                    "parent": None,
                    "entries": drives,
                    "video_count": 0,
                    "video_size_bytes": 0,
                    "subdir_count": len(drives),
                    "sample_video_names": [],
                    "videos": [],
                    "videos_truncated": False,
                    "has_shizhen_cache": False,
                    "is_current_source": False,
                    "is_current_archive": False,
                    "stats_truncated": False,
                }
            current = "/"

        base = Path(current).expanduser()
        # 不存在的路径向上回退到最近存在的祖先目录
        probe = base
        while not probe.exists():
            parent = probe.parent
            if parent == probe:
                probe = Path("/")
                break
            probe = parent
        base = probe
        if base.is_file():
            base = base.parent

        entries: list[dict] = []
        try:
            children = sorted(base.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            children = []
        for child in children:
            try:
                if child.is_dir():
                    entries.append({"name": child.name, "path": str(child)})
            except OSError:
                continue

        parent: str | None = None
        if base.parent != base:
            parent = str(base.parent)

        stats = dir_video_stats(base, skip_roots=self._walk_skip_roots(base))
        self._log(
            logging.INFO,
            f"folder browse: base={base} entries={len(entries)} videos={stats['video_count']} truncated={stats['stats_truncated']}",
        )
        settings = self._settings()
        return {
            "path": str(base),
            "parent": parent,
            "entries": entries,
            **stats,
            "has_shizhen_cache": (base / ".shizhen").is_dir(),
            "is_current_source": bool(settings.source_dir) and Path(settings.source_dir) == base,
            "is_current_archive": bool(settings.archive_dir) and Path(settings.archive_dir) == base,
        }
