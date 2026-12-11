"""ShizhenService: composition root + use-case orchestration facade.

Domain mechanics live in ``shizhen.internals``; this module wires them
together and implements the user-facing workflows (delete / archive / undo /
restore / settings) that cross domain boundaries.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import threading
import time
from collections import deque
from contextlib import nullcontext
from datetime import datetime
from functools import wraps
from pathlib import Path

from . import paths
from .config import SettingsStore, same_dir
from .internals.bulk_cleaner import BulkCleaner
from .internals.cache_gc import CacheGarbageCollector
from .internals.cache_paths import CachePaths
from .internals.constants import (  # noqa: F401  (re-export for tests/callers)
    DEFAULT_MAX_CONCURRENT_WORKERS,
    FFMPEG_ENCODE_TIMEOUT_SECONDS,
    FFPROBE_TIMEOUT_SECONDS,
    FOLDER_STATS_MAX_FILES,
    FOLDER_STATS_MAX_SECONDS,
    FOLDER_VIDEO_LIST_MAX,
    MEDIA_PROBE_MAX_CONCURRENT,
    MEDIA_PROBE_RETRY_COOLDOWN_SECONDS,
    SCAN_PROGRESS_EVERY_N,
    SCAN_PROGRESS_MIN_INTERVAL,
    SKIP_DIR_NAMES,
    TRASH_RETENTION_INTERVAL_SECONDS,
    VAAPI_RENDER_NODE,
    VIDEO_EXTENSIONS,
    VIDEO_WINDOW_MAX_COUNT,
    QueueStopRequested,
)
from .internals.events import StateBroadcaster
from .internals.feed_media import FeedMedia
from .internals.fnos_access import AuthorizationUnavailable
from .internals.fsutil import delete_path_if_safe, move_path_safely, move_to_unique_target, same_file
from .internals.journal import OperationJournal
from .internals.ledger import ManifestLedger
from .internals.media_meta import has_media_meta, media_meta_dict, media_meta_from_entry
from .internals.media_pipeline import MediaPipeline, live_path
from .internals.previews import PreviewCache
from .internals.probe import MediaProbe
from .internals.process_runner import ProcessRunner
from .internals.queue_engine import QueueEngine
from .internals.scanner import ScanCommit, Scanner
from .internals.session_store import SessionStore
from .internals.store_access import Access, DirectoryAccessDenied, StoreAccess, check_folders
from .internals.trash_bin import TrashBin
from .internals.videos import VideoIndex, stable_id
from .internals.views import VideoViewBuilder
from .logging_utils import configure_logging, get_logger, purge_debug_exports, release_logging
from .models import (
    DashboardState,
    DebugExportRequest,
    FeatureFlags,
    ManifestEntry,
    SettingsUpdate,
    VideoEntry,
    VideoView,
    VideoWindow,
)
from .providers import LanguageDetector


def _raise(exc: OSError) -> None:
    raise exc


def _track_file_operation(method):
    """Keep path settings fixed during IO, without holding the global lock."""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        purge = method.__name__ in {"purge_trash", "purge_expired_trash"}
        with self._lock:
            if self._purge_active:
                raise RuntimeError("回收站正在清理，请稍后重试")
            if not purge and (self._sync_scan_active or self.scanner.status.state in {"running", "stopping"}):
                raise RuntimeError("扫描正在进行，请等待扫描结束后再操作文件")
            if purge and (self._active_file_operations or self.bulk.progress.active):
                raise RuntimeError("文件操作正在进行，暂时不能清理回收站")
            self._active_file_operations += 1
            if purge:
                self._purge_active = True
        try:
            return method(self, *args, **kwargs)
        finally:
            with self._lock:
                self._active_file_operations -= 1
                if purge:
                    self._purge_active = False
    return wrapped


class ShizhenService:
    """Video sorting service — orchestrates the internal domain modules."""

    def __init__(self, project_root: Path, *, enable_feed: bool | None = None) -> None:
        self.fnos_store = os.environ.get("SHIZHEN_FNOS_STORE") == "1"
        feed_requested = enable_feed if enable_feed is not None else os.environ.get("SHIZHEN_ENABLE_FEED") == "1"
        self.feed_enabled = feed_requested and not self.fnos_store
        self.project_root = paths.resolve_project_root(project_root)
        self.data_dir = paths.data_dir(self.project_root)
        self.log_dir = paths.log_dir(self.project_root)
        configure_logging(self.log_dir)
        try:
            removed = purge_debug_exports(self.log_dir)
            if removed:
                get_logger("service").info("purged %s old client debug exports", removed)
        except Exception:
            pass
        self.logger = get_logger("service")
        self.settings_store = SettingsStore(self.data_dir / "settings.json")
        self.settings = self.settings_store.load()
        if self.fnos_store:
            self.settings.auto_generate_subtitles = False
            self.settings.auto_translate_subtitles = False
        self.language_detector = LanguageDetector()

        self._lock = threading.RLock()
        self._active_file_operations = 0
        self._purge_active = False
        self._sync_scan_active = False
        # Serialize archive commits that address the same target without
        # holding the service lock across a potentially cross-volume move.
        self._archive_target_locks = [threading.Lock() for _ in range(64)]
        self._trash_restore_lock = threading.Lock()
        self._recent_events: deque[str] = deque(maxlen=50)
        # 关闭信号：回收站周期清理、后台批量删除、媒体探测线程都会检查
        self._shutdown = threading.Event()
        self._media_probe_inflight: set[str] = set()
        # 探测失败负缓存：video_id -> 上次尝试的 monotonic 时间。
        # 坏文件/截断的 TS 每次 get_dashboard_state 都会重试 ffprobe 并新起线程，
        # 生产日志里同一 id 出现过 20 次；10 分钟冷却期内不再重试
        self._media_probe_failed_at: dict[str, float] = {}
        self._media_probe_active = 0

        # ---- wire the domain modules (composition root) ----
        settings_provider = lambda: self.settings  # noqa: E731

        self.events = StateBroadcaster(
            lock=self._lock,
            build_payload=lambda: self.get_dashboard_state().model_dump_json(),
        )
        self.cache_paths = CachePaths(settings_provider)
        self.ledger = ManifestLedger(
            lock=self._lock,
            cache_paths=self.cache_paths,
            notify=self._notify_state_changed,
        )
        self.index = VideoIndex(lock=self._lock, settings_provider=settings_provider)
        self.feed_media = FeedMedia(
            index=self.index, settings_provider=settings_provider, preview_dir_provider=self.cache_paths.preview_dir,
        ) if self.feed_enabled else None
        self.previews = PreviewCache(self.cache_paths)
        self.session = SessionStore(self.cache_paths)
        self.gc = CacheGarbageCollector(cache_paths=self.cache_paths, log=self._log)
        self.probe = MediaProbe(log=self._log)
        self.runner = ProcessRunner(lock=self._lock)
        self.media = MediaPipeline(
            settings_provider=settings_provider,
            cache_paths=self.cache_paths,
            previews=self.previews,
            index=self.index,
            runner=self.runner,
            log=self._log,
            ensure_duration=self.ensure_media_meta,
        )
        self.views = VideoViewBuilder(ledger=self.ledger, previews=self.previews, subtitles=not self.fnos_store)
        self.journal = OperationJournal(
            data_dir=self.data_dir,
            lock=self._lock,
            notify=self._notify_state_changed,
            logger=self.logger,
        )
        self.trash = TrashBin(
            lock=self._lock,
            settings_provider=settings_provider,
            cache_paths=self.cache_paths,
            ledger=self.ledger,
            log=self._log,
            before_restore=self._require_restore if self.fnos_store else None,
            before_purge=self._require_purge_tree if self.fnos_store else None,
            readable_paths=self._readable_paths if self.fnos_store else None,
        )
        self.scanner = Scanner(
            lock=self._lock,
            scan_lock=threading.Lock(),
            settings_provider=settings_provider,
            ledger=self.ledger,
            index=self.index,
            previews=self.previews,
            log=self._log,
            notify=self._notify_state_changed,
            on_workflow_reset=self._on_scan_workflow_reset,
            trash_root_provider=self._walk_skip_trash_root,
            on_list_committed=self._on_scan_committed,
            before_scan=(lambda: self._require_source(write_cache=True)) if self.fnos_store else None,
            readable_paths=self._readable_paths if self.fnos_store else None,
        )
        self.queue = QueueEngine(
            lock=self._lock,
            settings_provider=settings_provider,
            project_root=self.project_root,
            index=self.index,
            ledger=self.ledger,
            previews=self.previews,
            cache_paths=self.cache_paths,
            runner=self.runner,
            media=self.media,
            ensure_duration=self.ensure_media_meta,
            detect_language=self.language_detector.detect_from_srt,
            scan_state=lambda: self.scanner.status.state,
            before_preview=(lambda video: self._require_video(video.video_id, write_cache=True)) if self.fnos_store else None,
            log=self._log,
            notify=self._notify_state_changed,
        )
        # runner 在队列之前构建，停止判定等队列存在后补挂（消除构造期前向引用）
        self.runner.set_stop_check(self.queue.is_stopping)
        self.bulk = BulkCleaner(
            lock=self._lock,
            settings_provider=settings_provider,
            index=self.index,
            ensure_durations_batch=self.ensure_media_meta_batch,
            ensure_duration=self.ensure_media_meta,
            log=self._log,
            notify=self._notify_state_changed,
            dashboard_state=self.get_dashboard_state,
            readable_paths=self._readable_paths if self.fnos_store else None,
        )

        self._ensure_runtime()
        try:
            if self.fnos_store and self.settings.source_dir:
                self._require_source(write_cache=True)
            self.ledger.reload()
            self._restore_session()
            if self.fnos_store:
                self._require_trash(write=True)
            self.journal.recover(find_trash_target=self.trash.find_target_for_operation,
                                 can_inspect=self._can_inspect if self.fnos_store else None)
            self._reconcile_undo_reservations()
            self._reconcile_session_statuses()
        except (DirectoryAccessDenied, AuthorizationUnavailable):
            self.logger.info("awaiting fnOS directory access before loading the previous session")
        self.logger.info("service initialized: project_root=%s", self.project_root)
        try:
            self.purge_expired_trash()
        except Exception:  # noqa: BLE001 - 清理失败不应阻止服务启动
            self.logger.exception("trash purge on startup failed")
        # 启动清一次不够：长驻进程跑几周，超期回收站目录会一直躺着占空间
        threading.Thread(target=self._retention_loop, name="trash-retention", daemon=True).start()

    def _retention_loop(self) -> None:
        """每天清理一次超期回收站目录；close() 置位 _shutdown 后退出。"""
        while not self._shutdown.is_set():
            if self._shutdown.wait(TRASH_RETENTION_INTERVAL_SECONDS):
                return
            try:
                removed = self.purge_expired_trash()
            except Exception:  # noqa: BLE001 - 周期清理失败只记日志
                self.logger.exception("periodic trash purge failed")
            else:
                if removed:
                    self.logger.info("periodic trash purge removed %s date dirs", removed)

    # ================================================================
    # infrastructure helpers
    # ================================================================

    def _log(self, level: int, message: str, *, recent: bool = False, exc_info: bool = False) -> None:
        self.logger.log(level, message, exc_info=exc_info)
        if recent:
            with self._lock:
                self._recent_events.appendleft(message)

    def _readable_paths(self, paths: list[Path]) -> list[Path]:
        return StoreAccess().readable(paths) if self.fnos_store and paths else paths

    def _require_source(self, *, write_cache: bool = False) -> None:
        if not self.fnos_store or not self.settings.source_dir:
            return
        access = StoreAccess()
        source = access.require(self.settings.source_dir)
        if write_cache:
            cache = access.require(source / ".shizhen", "writable", create=True)
            for name in ("manifest.json", "session.json", "previews", "subtitles", "playback"):
                access.checked(cache / name)

    def _require_video(self, video_id: str, *, write_cache: bool = False) -> None:
        if not self.fnos_store:
            return
        video = self.index.find(video_id)
        if video is None or not video.path.is_file():
            raise FileNotFoundError("视频不存在")
        access = StoreAccess()
        access.require(video.path)
        if write_cache:
            cache = access.require(Path(self.settings.source_dir) / ".shizhen", "writable", create=True)
            access.checked(cache / "manifest.json")

    def _require_path(self, path: Path, permission: Access = "readable", *, create: bool = False) -> None:
        if self.fnos_store:
            StoreAccess().require(path, permission, create=create)

    def _require_trash(self, *, write: bool) -> None:
        if not self.fnos_store or not any((self.settings.source_dir, self.settings.archive_dir, self.settings.trash_dir)):
            return
        root = self.trash.root(check_marker=False)
        access = StoreAccess()
        access.require(root, "writable" if write else "readable", create=True)
        for name in ("actions.json", "restore-index.tsv", "_assets"):
            access.checked(root / name)

    def _require_purge_tree(self, root: Path) -> None:
        access = StoreAccess()
        access.require(root, "deletable")
        # The platform applies ACLs per path. Preflight the whole subtree
        # before the first removal, including entries hidden by ACLs.
        for directory, folders, files in os.walk(root, onerror=_raise):
            access.require(Path(directory), "writable")
            children = [access.checked(Path(directory) / name) for name in folders + files]
            access.require_many(children, "deletable")

    def _can_inspect(self, path: Path) -> bool:
        if not self.fnos_store:
            return True
        try:
            StoreAccess().require(path, create=True)
            return True
        except (OSError, AuthorizationUnavailable):
            return False

    def _require_restore(self, source: Path, target: Path) -> None:
        access = StoreAccess()
        access.require(source)
        access.require(source, "deletable")
        access.require(target.parent, "writable", create=True)
        access.checked(target)

    def _ensure_runtime(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def _notify_state_changed(self) -> None:
        self.events.notify()

    def _on_scan_workflow_reset(self, *, force_idle: bool = False) -> None:
        """Scan 完成或清空源目录后重置跨域工作流状态（批量清理 + 队列）。"""
        self.bulk.reset_selection()
        if force_idle or self.queue.status.state in {"idle", "stopped"}:
            self.queue.reset_status_for_rescan(force_idle=force_idle)

    def _on_scan_committed(self, commit: ScanCommit) -> None:
        """扫描提交后的收尾：快照落盘 + 缓存垃圾回收。"""
        self._save_session()
        # An ACL-filtered scan cannot use the collector's complete inventory assumption.
        if not self.fnos_store:
            self._run_scan_gc(commit)

    def _run_scan_gc(self, commit: ScanCommit) -> None:
        """扫描成功后清掉不在保留集合里的缓存产物（详见设计文档 §3）。

        触发条件必须全部满足：扫描完整跑完（回调只在提交路径触发）、源目录
        仍然存在且可读、遍历期间没有目录级读取错误。任一不满足只记日志跳过——
        「目录读不到」和「目录真的空了」必须区分，后者才允许清。
        """
        source_dir = Path(self.settings.source_dir) if self.settings.source_dir else commit.source_dir
        if commit.walk_errors:
            self._log(
                logging.WARNING,
                f"cache gc skipped: {commit.walk_errors} unreadable paths during scan",
                recent=True,
            )
            return
        if not source_dir.is_dir() or not os.access(source_dir, os.R_OK | os.X_OK):
            self._log(logging.WARNING, "cache gc skipped: source directory missing or unreadable", recent=True)
            return

        with self._lock:
            keep_ids = {video.video_id for video in self.index.videos if video.video_id}
            keep_ids |= {vid for vid, entry in self.ledger.entries.items() if entry.archived}
            keep_ids |= self.queue.active_ids()
            keep_ids |= self.trash.actions.keep_ids()
            # 在途操作（文件已搬走、缓存还没 park 完）的 id：此刻它既不在新列表里，
            # 也还没进撤销栈，漏掉就会把 park 中的缓存当垃圾删掉
            for record in self.journal.load().values():
                if str(record.get("status") or "") in {"pending", "running"}:
                    video_id = str(record.get("video_id") or "")
                    if video_id:
                        keep_ids.add(video_id)
        # 回收站索引里的 id：删除后缓存可能还没 park 完，恢复后还要用
        trash_index = self.trash.load_index()
        for date_entries in trash_index.values():
            for meta in date_entries.values():
                video_id = meta.get("video_id")
                if video_id:
                    keep_ids.add(str(video_id))

        try:
            result = self.gc.collect(keep_ids)
        except Exception as exc:  # noqa: BLE001 - GC 失败不能影响扫描结果
            self._log(logging.ERROR, f"cache gc failed: {exc}", recent=True, exc_info=True)
            return
        self._log(logging.INFO, result.summary(), recent=True)
        try:
            # 回收站 _assets 里没有索引记录的孤儿（缓存已 park 但索引已丢）
            self.trash.prune_orphan_assets(trash_index)
        except Exception as exc:  # noqa: BLE001
            self._log(logging.WARNING, f"prune orphan assets failed: {exc}")

    # ---- session snapshot (.shizhen/session.json) ----

    def _session_fingerprint(self) -> dict:
        settings = self.settings
        return {
            "source_dir": settings.source_dir,
            "include_subdirs": bool(settings.include_subdirs),
            "in_place": same_dir(settings.source_dir, settings.archive_dir),
        }

    def _save_session(self) -> None:
        """把当前会话列表（顺序 + 状态 + 追踪 + 游标）落盘。

        空列表不写：设置变更清空列表后若照写，会在从未扫描过的目录里凭空
        建出 `.shizhen/session.json`（拼错的路径也会被创建）。
        """
        with self._lock:
            source_dir = self.settings.source_dir
            videos = list(self.index.videos)
            if not source_dir or not videos:
                return
            source_root = Path(source_dir)
            if not source_root.is_dir():
                # 源目录不在（未挂载/已删除）时不写：否则会凭空建出 <路径>/.shizhen
                return
            entries: list[dict] = []
            for video in videos:
                try:
                    rel_path = str(video.path.relative_to(source_root))
                except ValueError:
                    continue  # 不在源目录下的条目（理论到不了）不写，避免恢复出错误路径
                entries.append(
                    {
                        "video_id": video.video_id,
                        "rel_path": rel_path,
                        "size_bytes": video.size_bytes,
                        "status": video.status,
                        "last_operation_id": video.last_operation_id,
                        "processed_at": video.processed_at,
                    }
                )
            if not entries:
                return
            fingerprint = self._session_fingerprint()
            cursor = self.index.cursor
            try:
                self._require_source(write_cache=True)
                self.session.save(cursor=cursor, entries=entries, **fingerprint)
            except (OSError, AuthorizationUnavailable) as exc:
                self._log(logging.WARNING, f"failed to save session snapshot: {exc}", recent=True)

    def _reconcile_session_statuses(self) -> None:
        """崩溃/断电落在搬移中途时，用操作日志 + 磁盘事实补齐快照状态。

        只处理「日志记录已完成、条目仍是 pending」这一种情况，且搬移类动作
        要求落点存在、源文件已不在——两者缺一（例如用户已从回收站恢复、
        或文件只是被外部删掉）就保持待审查不动，交给用户处理或下次扫描。
        """
        with self._lock:
            records = self.journal.load()
            if not records:
                return
            in_place = same_dir(self.settings.source_dir, self.settings.archive_dir)
            changed = False
            for record in records.values():
                if str(record.get("status") or "") != "completed":
                    continue
                video_id = str(record.get("video_id") or "")
                if not video_id:
                    continue
                video = self.index.find(video_id)
                if video is None or video.status != "pending":
                    continue
                action = str(record.get("action") or "")
                if action == "archive_in_place":
                    entry = self.ledger.entries.get(video_id)
                    if not (in_place and entry is not None and entry.archived):
                        continue
                    status = "done"
                else:
                    status = {"delete": "deleted", "archive": "archived"}.get(action)
                    if status is None:
                        continue
                    target_text = str(record.get("target_path") or "")
                    if (not target_text or not self._can_inspect(Path(target_text))
                            or not self._can_inspect(video.path) or not Path(target_text).is_file() or video.path.is_file()):
                        continue
                self.index.set_status(
                    video_id,
                    status,
                    operation_id=str(record.get("operation_id") or ""),
                    processed_at=float(record.get("updated_at") or 0.0) or None,
                )
                changed = True
                self._log(
                    logging.INFO,
                    f"session status reconciled: {video.path.name} -> {status}",
                    recent=True,
                )
        if changed:
            self._save_session()

    def _restore_session(self) -> None:
        """启动时按指纹恢复会话快照；不匹配/无快照则留空等待手动扫描。"""
        payload = self.session.load()
        if payload is None:
            return
        settings = self.settings
        if not settings.source_dir:
            return
        if not same_dir(payload["source_dir"], settings.source_dir):
            self.logger.info(
                "session snapshot ignored: source_dir differs (stored=%r, current=%r)",
                payload["source_dir"],
                settings.source_dir,
            )
            return
        if bool(payload["include_subdirs"]) != bool(settings.include_subdirs):
            self.logger.info("session snapshot ignored: include_subdirs differs")
            return
        if payload["in_place"] and not same_dir(settings.source_dir, settings.archive_dir):
            # 快照里的 done（原地标记）在新模式下没有依据，必须重扫
            self.logger.info("session snapshot ignored: left in-place archive mode")
            return

        source_root = Path(settings.source_dir)
        videos: list[VideoEntry] = []
        for item in payload["entries"]:
            item_path = source_root / item["rel_path"]
            if item_path.is_symlink() or not item_path.resolve().is_relative_to(source_root.resolve()):
                continue
            videos.append(
                VideoEntry(
                    video_id=item["video_id"],
                    path=item_path,
                    size_bytes=item["size_bytes"],
                    status=item["status"],
                    last_operation_id=item["last_operation_id"],
                    processed_at=item["processed_at"],
                    **media_meta_from_entry(self.ledger.entries.get(item["video_id"])),
                )
            )
        with self._lock:
            self.index.replace(videos)
            self.index.restore_cursor(payload["cursor"])
            self.previews.invalidate()
            pending = self.index.pending_count()
        self._log(
            logging.INFO,
            f"session snapshot restored: videos={len(videos)} pending={pending}",
            recent=True,
        )

    # ================================================================
    # state / navigation
    # ================================================================

    def subscribe_state(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue[str]) -> int:
        return self.events.subscribe(loop, queue)

    def unsubscribe_state(self, subscriber_id: int) -> None:
        self.events.unsubscribe(subscriber_id)

    def get_dashboard_state(self) -> DashboardState:
        with self._lock:
            current = self.index.current()
            index = self.index.cursor
            total = len(self.index.videos)
            pending = self.index.pending_count()
            queue = self.queue.status.model_copy(deep=True)
            scan = self.scanner.status.model_copy(deep=True)
            bulk = self.bulk.progress.model_copy(deep=True)
            events = list(self._recent_events)
            settings = self.settings
            last_operation = self.journal.last_operation
        if self.fnos_store and current is not None:
            try:
                self._require_video(current.video_id)
            except (AuthorizationUnavailable, DirectoryAccessDenied, FileNotFoundError):
                current = None
        # Backfill media meta for libraries that already have screenshots.
        if current is not None:
            self._schedule_media_probe_if_needed(current)
        return DashboardState(
            features=FeatureFlags(feed=self.feed_enabled, fnos_store=self.fnos_store),
            settings=settings,
            queue=queue,
            scan=scan,
            bulk_cleanup_progress=bulk,
            current_video=(
                self.views.build(current, index, total)
                if current is not None
                else None
            ),
            total_videos=total,
            pending_videos=pending,
            processed_videos=max(0, total - pending),
            # Keep the legacy API meaningful for clients that do not use the
            # browser's local cursor: the current item is included in the
            # remaining count.
            remaining_videos=max(0, total - index),
            recent_events=events,
            state_epoch=self.events.epoch,
            state_revision=self.events.revision,
            last_operation=(
                last_operation.model_copy(deep=True)
                if last_operation is not None
                else None
            ),
        )

    def update_settings(self, update: SettingsUpdate):
        with self._lock:
            path_change = any(
                value is not None and value != getattr(self.settings, key)
                for key, value in update.model_dump(exclude_unset=True).items()
                if key in {"source_dir", "archive_dir", "trash_dir", "include_subdirs"}
            )
            if path_change and (
                self._active_file_operations or self.bulk.progress.active or self._sync_scan_active
                or self.scanner.status.state in {"running", "stopping"}
                or self.queue.status.state in {"running", "stopping"}
            ):
                raise RuntimeError("文件操作正在进行，请结束处理后再修改目录")
            if self.fnos_store:
                # The store package never runs a configurable subtitle command.
                update = update.model_copy(update={"auto_generate_subtitles": False, "auto_translate_subtitles": False,
                                                    "subtitle_generator": None, "subtitle_translator": None})
                if path_change:
                    selected = [getattr(update, key) if getattr(update, key) is not None else getattr(self.settings, key)
                                for key in ("source_dir", "archive_dir", "trash_dir")]
                    if any(selected):
                        validation = check_folders(*selected)
                        if not validation["ok"]:
                            raise DirectoryAccessDenied("；".join(issue["message"] for issue in validation["issues"]))
            previous = self.settings
            previous_source_dir = self.settings.source_dir
            previous_archive_dir = self.settings.archive_dir
            previous_include_subdirs = self.settings.include_subdirs
            self.settings = self.settings_store.update(self.settings, update)
            if not previous.hardware_accel and self.settings.hardware_accel:
                self.media.reset_hwaccel_probe()
            self._log(
                logging.INFO,
                f"settings updated: source_dir={self.settings.source_dir!r}, archive_dir={self.settings.archive_dir!r}, "
                f"auto_previews={self.settings.auto_generate_previews}, auto_subtitles={self.settings.auto_generate_subtitles}, "
                f"subtitle_mode={self.settings.subtitle_generator.mode}, include_subdirs={self.settings.include_subdirs}, "
                f"in_place_archive={same_dir(self.settings.source_dir, self.settings.archive_dir)}",
                recent=True,
            )
            # Only directory/scan changes require reloading the manifest and reconciling the session.
            if all(getattr(previous, key) == getattr(self.settings, key)
                   for key in ("source_dir", "archive_dir", "trash_dir", "include_subdirs")):
                self._notify_state_changed()
                return self.settings
            source_dir_changed = self.settings.source_dir != previous_source_dir
            # 只有「离开原地归档模式」需要重扫：被标记隐藏的视频要靠重扫才会重新出现。
            # 反向（普通 → 原地）没有隐藏任何条目，无需重扫；归档目录换成另一个
            # 不同目录同样不重扫
            left_in_place = same_dir(previous_source_dir, previous_archive_dir) and not same_dir(
                self.settings.source_dir, self.settings.archive_dir
            )
            include_subdirs_changed = self.settings.include_subdirs != previous_include_subdirs
            self.ledger.reload()
            if not self.settings.source_dir:
                self.index.clear()
                self._on_scan_workflow_reset(force_idle=True)
                self._notify_state_changed()
            elif source_dir_changed or include_subdirs_changed or left_in_place:
                self.index.clear()
                self.bulk.reset_selection()
                self.queue.reset_status_for_rescan(force_idle=True)
                self.scanner.reset_for_settings_change()
                if source_dir_changed:
                    reason = "source directory changed"
                elif left_in_place:
                    reason = "left in-place archive mode"
                else:
                    reason = "include_subdirs changed"
                self._log(logging.INFO, f"{reason}: waiting for manual scan", recent=True)
                self._notify_state_changed()
            else:
                self._notify_state_changed()
            return self.settings

    def previous_video(self) -> DashboardState:
        with self._lock:
            self.index.step(-1)
            if self.index.videos:
                self.logger.debug(
                    "nav previous -> index=%s name=%s",
                    self.index.cursor + 1,
                    self.index.videos[self.index.cursor].path.name,
                )
            self._notify_state_changed()
            return self.get_dashboard_state()

    def next_video(self) -> DashboardState:
        with self._lock:
            self.index.step(1)
            if self.index.videos:
                self.logger.debug(
                    "nav next -> index=%s name=%s",
                    self.index.cursor + 1,
                    self.index.videos[self.index.cursor].path.name,
                )
            self._notify_state_changed()
            return self.get_dashboard_state()

    def list_video_views(self, start_index: int, count: int) -> list[VideoView]:
        if count <= 0:
            return []
        snapshot = self.index.snapshot()
        total = len(snapshot)
        if start_index < 0:
            start_index = 0
        if start_index >= total:
            return []
        end_index = min(total, start_index + count)
        window = snapshot[start_index:end_index]
        readable = set(self._readable_paths([video.path for video in window])) if self.fnos_store else None
        return [
            self.views.build(video, index, total)
            for index, video in enumerate(window, start=start_index)
            if readable is None or video.path in readable
        ]

    def get_video_window(self, start_index: int, count: int) -> VideoWindow:
        normalized_start = max(0, start_index)
        # count 不设上限时，一次恶意/失误的请求会序列化整个 1.6MB manifest
        normalized_count = min(max(0, count), VIDEO_WINDOW_MAX_COUNT)
        # 与 list_video_views 用同一把锁下的快照：避免 total 与 items 各读各的
        with self._lock:
            total = len(self.index.videos)
        return VideoWindow(
            start=normalized_start,
            count=normalized_count,
            total=total,
            items=self.list_video_views(normalized_start, normalized_count),
        )

    # ================================================================
    # media metadata probing
    # ================================================================

    def ensure_media_meta(self, video: VideoEntry) -> float:
        """Probe media metadata (duration + streams) once; cache on entry + manifest.

        Shared with screenshot generation so one ffprobe serves both.
        """
        if has_media_meta(video):
            self.logger.debug("ensure media meta: cache hit id=%s dur=%.2f", video.video_id, video.duration_seconds)
            return video.duration_seconds
        self._require_video(video.video_id, write_cache=True)
        self.logger.info("ensure media meta: probing id=%s path=%s", video.video_id, video.path.name)
        meta = self.probe.ffprobe_media(video.path)
        if meta:
            self.ledger.apply_media_meta(video, meta)
            self.logger.info(
                "ensure media meta: applied id=%s dur=%.2f %dx%d",
                video.video_id,
                video.duration_seconds,
                video.width,
                video.height,
            )
        else:
            self.logger.warning("ensure media meta: probe empty id=%s", video.video_id)
        return video.duration_seconds

    def ensure_media_meta_batch(self, videos: list[VideoEntry]) -> None:
        """批量补齐 media meta：内存逐条应用，manifest 只落盘一次（P1-14）。

        批量清理收集时长时逐条落盘会让 1293 条库重写 1293 次 manifest。
        """
        missing = [v for v in videos if not has_media_meta(v)]
        if self.fnos_store and missing:
            self._require_source(write_cache=True)
            allowed = set(self._readable_paths([video.path for video in missing]))
            missing = [video for video in missing if video.path in allowed]
        if not missing:
            return
        started = time.perf_counter()
        applied = 0
        for video in missing:
            meta = self.probe.ffprobe_media(video.path)
            if meta:
                self.ledger.apply_media_meta(video, meta, save=False)
                applied += 1
        if applied:
            self.ledger.save()
            self._notify_state_changed()
        self.logger.info(
            "ensure media meta batch: probed=%d applied=%d %.0fms",
            len(missing),
            applied,
            (time.perf_counter() - started) * 1000,
        )

    def probe_media_meta(self, video_id: str) -> dict | None:
        """Probe media metadata for one video synchronously and return the meta dict.

        Used when the browser displays an item whose cache is empty (old library).
        """
        video = self.index.find(video_id)
        if video is None:
            self.logger.warning("probe media meta: not found id=%s", video_id)
            return None
        self._require_video(video_id, write_cache=True)
        if has_media_meta(video):
            self.logger.debug("probe media meta: cache hit id=%s", video_id)
            return media_meta_dict(video)
        started = time.perf_counter()
        self.logger.info("probe media meta: probing id=%s path=%s", video_id, video.path.name)
        meta = self.probe.ffprobe_media(video.path)
        if meta:
            self.ledger.apply_media_meta(video, meta)
            self._notify_state_changed()
            self.logger.info(
                "probe media meta: done id=%s dur=%.2f %dx%d %sms",
                video_id,
                video.duration_seconds,
                video.width,
                video.height,
                int((time.perf_counter() - started) * 1000),
            )
        else:
            self.logger.warning("probe media meta: empty result id=%s", video_id)
        return meta or None

    def _schedule_media_probe_if_needed(self, video: VideoEntry) -> None:
        """Non-blocking probe for the current item when cache is empty.

        Existing libraries may have screenshots but no duration/resolution yet
        (probe used to run only on first screenshot gen and often cached 0).
        """
        if video is None or has_media_meta(video):
            return
        video_id = video.video_id
        now = time.monotonic()
        with self._lock:
            if video_id in self._media_probe_inflight:
                self.logger.debug("media probe already inflight id=%s", video_id)
                return
            failed_at = self._media_probe_failed_at.get(video_id)
            if failed_at is not None and now - failed_at < MEDIA_PROBE_RETRY_COOLDOWN_SECONDS:
                return
            if self._media_probe_active >= MEDIA_PROBE_MAX_CONCURRENT:
                return
            self._media_probe_inflight.add(video_id)
            self._media_probe_active += 1

        def _worker() -> None:
            started = time.perf_counter()
            try:
                if self._shutdown.is_set():
                    return
                self._require_video(video_id, write_cache=True)
                self.logger.info("media probe worker start id=%s path=%s", video_id, video.path.name)
                meta = self.probe.ffprobe_media(video.path)
                if self._shutdown.is_set():
                    # close() 只等 2s；慢探测（最长 15s）完成后不能再写 ledger/通知
                    return
                if meta:
                    self._require_video(video_id, write_cache=True)
                    self.ledger.apply_media_meta(video, meta)
                    self._notify_state_changed()
                    self.logger.info(
                        "media probe worker done id=%s dur=%.2f %dx%d %sms",
                        video_id,
                        video.duration_seconds,
                        video.width,
                        video.height,
                        int((time.perf_counter() - started) * 1000),
                    )
                else:
                    with self._lock:
                        self._media_probe_failed_at[video_id] = time.monotonic()
                    self.logger.warning("media probe worker empty id=%s", video_id)
            except (DirectoryAccessDenied, AuthorizationUnavailable, FileNotFoundError):
                with self._lock:
                    self._media_probe_failed_at[video_id] = time.monotonic()
            finally:
                with self._lock:
                    self._media_probe_inflight.discard(video_id)
                    self._media_probe_active = max(0, self._media_probe_active - 1)

        threading.Thread(target=_worker, name=f"media-probe-{video_id[:8]}", daemon=True).start()

    # ================================================================
    # scan / queue delegation
    # ================================================================

    def start_scan(self) -> None:
        self._require_source(write_cache=True)
        with self._lock:
            self._ensure_can_scan()
            self.scanner.start()

    def _ensure_can_scan(self) -> None:
        if self._active_file_operations or self.bulk.progress.active:
            raise RuntimeError("文件操作正在进行，请结束处理后再扫描")

    def _walk_skip_trash_root(self) -> Path | None:
        """扫描 / 目录统计要跳过的回收站根目录；未配置时返回 None。

        回收站可能就落在源目录里（原地归档模式下是 `<源目录>/_trash`），
        不跳过会把已删除的视频当新视频扫回待审查队列。
        """
        try:
            return self.trash.root()
        except RuntimeError:
            return None

    def request_scan_stop(self) -> None:
        self.scanner.request_stop()

    def scan_source_dir(self) -> None:
        with self._lock:
            self._ensure_can_scan()
            if self._sync_scan_active:
                raise RuntimeError("scan is still running, please wait for it to finish")
            self._sync_scan_active = True
        try:
            self.scanner.scan()
        finally:
            with self._lock:
                self._sync_scan_active = False

    def enqueue_missing_jobs(self) -> None:
        self._require_source(write_cache=True)
        self.queue.enqueue_missing()

    def request_stop(self) -> None:
        self.queue.request_stop()
        # 同时终止在途的 ffmpeg（含 live/playback 编码，P2-8）
        self.runner.request_stop_all()

    def wait_for_idle(self, timeout: float = 15.0) -> bool:
        return self.queue.wait_for_idle(timeout)

    # ================================================================
    # delete / archive workflows
    # ================================================================

    def _delete_video_files(self, video: VideoEntry, operation_id: str | None = None) -> Path:
        """仅做磁盘搬移动作，不持全局锁。"""
        if video.is_busy or self.queue.is_inflight(video.video_id):
            raise RuntimeError("current video is busy")
        if self.fnos_store:
            self._require_source(write_cache=True)
            self._require_trash(write=True)
            access = StoreAccess()
            access.require(video.path)
            access.require(video.path, "deletable")
            access.require(self.trash.root() / datetime.now().strftime("%Y-%m-%d"), "writable", create=True)
        try:
            trashed_to = self.trash.move_to_trash(video.path, video.video_id)
        except OSError as exc:
            self._log(
                logging.ERROR,
                f"failed to move video to trash: {video.path}: {exc}",
                recent=True,
            )
            raise
        # The video move is the durable user-visible action.  Cache parking is
        # best effort so a stale preview cache can never turn a successful
        # delete into a failed operation with a phantom source entry.
        try:
            self.trash.park_assets(video)
        except Exception as exc:  # pragma: no cover - storage specific
            self._log(logging.WARNING, f"failed to park delete assets: {video.video_id}: {exc}", recent=True)
        self.trash.actions.push({
            "ts": datetime.now().isoformat(),
            "action": "delete",
            "operation_id": operation_id,
            "video_id": video.video_id,
            "name": video.path.name,
            "source_path": str(video.path),
            "dest_path": str(trashed_to),
            "file_identity": self._file_identity(trashed_to),
            "subtitle_dest": None,
        })
        self._log(
            logging.INFO,
            f"deleted video to trash: {video.path.name} -> {trashed_to}",
            recent=True,
        )
        return trashed_to

    @_track_file_operation
    def delete_video_entry(self, video: VideoEntry) -> None:
        """Move one video to trash and mark it deleted (bulk cleanup path)."""
        with self._lock:
            if video.status != "pending":
                raise RuntimeError("该条目已处理，请先撤回再操作")
            if video.is_busy or self.queue.is_inflight(video.video_id):
                raise RuntimeError("current video is busy")
            snapshot = VideoEntry(video.video_id, video.path, video.size_bytes, video.duration_seconds)
            self.index.set_status(video.video_id, "deleted")
            self.index.advance_to_next_pending()
        try:
            self._delete_video_files(snapshot)
        except Exception:
            with self._lock:
                self.index.set_status(video.video_id, "pending")
                self.index.select_by_id(video.video_id)
            self._save_session()
            raise
        self._save_session()

    def _operation_target(self, video_id: str | None) -> VideoEntry | None:
        if video_id:
            return self.index.find(video_id)
        return self.index.current()

    @_track_file_operation
    def delete_current(self, video_id: str | None = None, operation_id: str | None = None) -> DashboardState:
        with self._lock:
            if self.journal.preflight(operation_id, "delete", video_id):
                return self.get_dashboard_state()
            video = self._operation_target(video_id)
            if video is None:
                raise RuntimeError("video not found")
            # 已处理条目（归档/删除/原地整理）只能先撤回再操作：重复处理会把
            # 回滚路径的「翻回 pending」用在已经没有源文件的条目上，凭空复活
            if video.status != "pending":
                raise RuntimeError("该条目已处理，请先撤回再操作")
            # is_inflight 覆盖两种 is_busy 看不到的竞态：worker 已出队还没置忙的
            # 窗口，以及扫描用新 VideoEntry 对象替换索引后 is_busy 标记丢失
            if video.is_busy or self.queue.is_inflight(video.video_id):
                raise RuntimeError("current video is busy")
            started = self.journal.start(operation_id, "delete", video, self.settings.archive_dir)
            if started is not None and started.status == "completed":
                return self.get_dashboard_state()
            # 先出列表再搬文件：move/park 期间 /api/videos、SSE 不得再看到该条
            # （否则会出现「仍在列表 + busy + 截图已挪走」→ 假「正在生成」）
            snapshot = VideoEntry(
                video_id=video.video_id,
                path=video.path,
                size_bytes=video.size_bytes,
                duration_seconds=video.duration_seconds,
                is_busy=False,
            )
            self.index.set_status(snapshot.video_id, "deleted", operation_id=operation_id)
            self.index.advance_to_next_pending()
            self._notify_state_changed()
        try:
            trashed_to = self._delete_video_files(snapshot, operation_id)
        except Exception as exc:
            # 文件搬失败：状态翻回待审查（文件仍在源目录），游标回到该条
            with self._lock:
                self.index.set_status(snapshot.video_id, "pending")
                self.index.select_by_id(snapshot.video_id)
                self._notify_state_changed()
            self._save_session()
            self.journal.finish(operation_id, status="failed", error=str(exc))
            raise
        self._save_session()
        self.journal.finish(operation_id, status="completed", target_path=trashed_to)
        return self.get_dashboard_state()

    @_track_file_operation
    def archive_current(
        self, video_id: str | None = None, operation_id: str | None = None, *, protect_existing: bool = False
    ) -> DashboardState:
        if self.fnos_store:
            self._require_source(write_cache=True)
            self._require_trash(write=True)
            if not self.settings.archive_dir:
                raise DirectoryAccessDenied("请先设置已授权的归档目录")
        with self._lock:
            # 归档是否原地，只看一条事实：归档目录与源目录是否同一个目录
            in_place = same_dir(self.settings.source_dir, self.settings.archive_dir)
            action = "archive_in_place" if in_place else "archive"
            if self.journal.preflight(operation_id, action, video_id):
                return self.get_dashboard_state()
            video = self._operation_target(video_id)
            if video is None:
                raise RuntimeError("video not found")
            # 同 delete_current：已处理条目必须先撤回，否则重复归档/原地标记
            if video.status != "pending":
                raise RuntimeError("该条目已处理，请先撤回再操作")
            if video.is_busy or self.queue.is_inflight(video.video_id):
                raise RuntimeError("current video is busy")

            if not in_place and not self.settings.archive_dir:
                raise RuntimeError("archive directory is not configured")

            started = self.journal.start(operation_id, action, video, self.settings.archive_dir)
            if started is not None and started.status == "completed":
                return self.get_dashboard_state()

            if in_place:
                self._require_video(video.video_id, write_cache=True)
                entry = self.ledger.entry_for(video)
                snapshot = VideoEntry(
                    video_id=video.video_id,
                    path=video.path,
                    size_bytes=video.size_bytes,
                    duration_seconds=video.duration_seconds,
                    is_busy=False,
                )
                try:
                    entry.archived = True
                    entry.last_error = None
                    self.ledger.save()
                    self._log(
                        logging.INFO,
                        f"archived in place: {video.path.name}",
                        recent=True,
                    )
                    self.index.set_status(video.video_id, "done", operation_id=operation_id)
                    self.index.advance_to_next_pending()
                    self._notify_state_changed()
                except Exception as exc:
                    # No source move happened, so the item is still safe to
                    # show.  Restore the manifest flag and make the operation
                    # retryable with the same operation_id.
                    entry.archived = False
                    self.index.set_status(video.video_id, "pending")
                    self.index.select_by_id(video.video_id)
                    self._save_session()
                    try:
                        self.ledger.save()
                    except Exception:
                        self.logger.exception("failed to roll back in-place archive manifest")
                    self.journal.finish(operation_id, status="failed", error=str(exc))
                    raise

                # 缓存资产处理与普通归档/删除完全一致：字幕挪到视频旁边（此处即源目录），
                # 截图/播放缓存 park 进回收站 _assets（撤销搬回、保留期到期随回收站清掉）。
                # 标记本身已完成，附属处理失败仅告警。
                subtitle_dest: Path | None = None
                try:
                    subtitle_dest = self._promote_subtitles_to_archive(snapshot)
                except Exception as exc:  # pragma: no cover - storage specific
                    self._log(
                        logging.WARNING,
                        f"failed to promote in-place subtitle: {snapshot.video_id}: {exc}",
                        recent=True,
                    )
                try:
                    self.trash.park_assets(snapshot)
                except Exception as exc:  # pragma: no cover - storage specific
                    self._log(
                        logging.WARNING,
                        f"failed to park in-place assets: {snapshot.video_id}: {exc}",
                        recent=True,
                    )
                self.trash.actions.push({
                    "ts": datetime.now().isoformat(),
                    "action": "archive_in_place",
                    "operation_id": operation_id,
                    "video_id": snapshot.video_id,
                    "name": snapshot.path.name,
                    "source_path": str(snapshot.path),
                    "dest_path": str(snapshot.path),
                    "file_identity": self._file_identity(snapshot.path),
                    "subtitle_dest": str(subtitle_dest) if subtitle_dest else None,
                })
                self.journal.finish(operation_id, status="completed", target_path=video.path)
                self._save_session()
                return self.get_dashboard_state()

            # 先出列表再 move/park，与 delete_current 相同，避免中间态被 SSE/videos 看到
            snapshot = VideoEntry(
                video_id=video.video_id,
                path=video.path,
                size_bytes=video.size_bytes,
                duration_seconds=video.duration_seconds,
                is_busy=False,
            )
            archive_dir = Path(self.settings.archive_dir)
            allow_overwrite = self.settings.overwrite_archive and not protect_existing
            self.index.set_status(snapshot.video_id, "archived", operation_id=operation_id)
            self.index.advance_to_next_pending()
            self._notify_state_changed()

        try:
            archived_to = archive_dir / snapshot.path.name
            if self.fnos_store:
                access = StoreAccess()
                access.require(snapshot.path)
                access.require(snapshot.path, "deletable")
                access.require(archive_dir, "writable")
                access.checked(archived_to)
                if archived_to.exists() and allow_overwrite:
                    access.require(archived_to, "deletable")
            archive_dir.mkdir(parents=True, exist_ok=True)
            self._replace_file(snapshot.path, archived_to, allow_overwrite=allow_overwrite)
        except Exception as exc:
            with self._lock:
                self.index.set_status(snapshot.video_id, "pending")
                self.index.select_by_id(snapshot.video_id)
                self._notify_state_changed()
            self._save_session()
            self.journal.finish(operation_id, status="failed", error=str(exc))
            raise

        # Once the source file has moved, ancillary cache work is best effort:
        # the archive itself is complete even if a sidecar or stale preview
        # cannot be promoted on this storage volume.
        subtitle_dest: Path | None = None
        try:
            subtitle_dest = self._promote_subtitles_to_archive(snapshot)
        except Exception as exc:  # pragma: no cover - storage specific
            self._log(logging.WARNING, f"failed to promote archive subtitles: {snapshot.video_id}: {exc}", recent=True)
        try:
            self.trash.park_assets(snapshot)
        except Exception as exc:  # pragma: no cover - storage specific
            self._log(logging.WARNING, f"failed to park archive assets: {snapshot.video_id}: {exc}", recent=True)
        self.trash.actions.push({
            "ts": datetime.now().isoformat(),
            "action": "archive",
            "operation_id": operation_id,
            "video_id": snapshot.video_id,
            "name": snapshot.path.name,
            "source_path": str(snapshot.path),
            "dest_path": str(archived_to),
            "file_identity": self._file_identity(archived_to),
            "subtitle_dest": str(subtitle_dest) if subtitle_dest else None,
        })
        self._log(logging.INFO, f"archived video: {snapshot.path.name} -> {archive_dir}", recent=True)
        self._save_session()
        self.journal.finish(operation_id, status="completed", target_path=archived_to)
        return self.get_dashboard_state()

    def get_operation(self, operation_id: str):
        return self.journal.get(operation_id)

    @staticmethod
    def _file_identity(path: Path) -> dict[str, int]:
        stat = path.stat()
        return {"dev": stat.st_dev, "ino": stat.st_ino, "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}

    def _restored_video_view(self, path: Path):
        restored_id = stable_id(path, source_dir=self.settings.source_dir)
        snapshot = self.index.snapshot()
        for index, video in enumerate(snapshot):
            if video.video_id == restored_id:
                return self.views.build(video, index, len(snapshot))
        return None

    def _restore_entry(self, path: Path, video_id: str | None = None) -> None:
        """恢复回源目录的条目：在会话列表里则翻回待审查并选中，否则插回列表。"""
        with self._lock:
            restored_id = stable_id(path, source_dir=self.settings.source_dir)
            # 改名恢复不能沿用原 ID 的路径/大小/截图；缓存由 unpark 按新 ID 放回。
            # 新 ID 不继承旧路径的探测结果（旧路径可能已被另一个视频占用）。
            entry = self.ledger.entries.setdefault(restored_id, ManifestEntry(video_path=str(path)))
            entry.video_path = str(path)
            entry.archived = False
            sub_dir = self.cache_paths.subtitle_dir(restored_id)
            for field, name in (("original_subtitle", "original.srt"), ("translated_subtitle", "translated_zh.srt")):
                subtitle = sub_dir / name
                if subtitle.is_file():
                    setattr(entry, field, str(subtitle))
            self.index.reinsert(
                path, entry_for=lambda vid: self.ledger.entries.get(vid), restored_from=video_id,
            )
            self.previews.invalidate()
            self._save_session()
            self.ledger.save()

    def _reinsert_video(self, path: Path) -> None:
        self.index.reinsert(path, entry_for=lambda vid: self.ledger.entries.get(vid))

    # ---- archive helpers ----

    def _replace_file(self, source: Path, target: Path, *, allow_overwrite: bool | None = None) -> None:
        # 归档目录 == 源目录时 target 就是 source 本身：先 unlink 再 move 会把唯一
        # 副本删掉。必须在任何删除动作之前拦下。
        if same_file(source, target):
            raise RuntimeError("archive target is the same file as the source")
        lock = self._archive_target_locks[hash(str(target.absolute())) % len(self._archive_target_locks)]
        with lock:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                if target.is_dir() or not (self.settings.overwrite_archive if allow_overwrite is None else allow_overwrite):
                    # 用户可见文案只给文件名，不泄露服务器绝对路径
                    raise RuntimeError(f"target already exists: {target.name}")
                # 保留旧目标直到新文件提交：同卷 replace / 跨卷 part 完成后 replace。
                # 提前 unlink 会让空间不足、复制或 rename 失败也损失旧归档。
            move_path_safely(source, target)

    def _promote_subtitles_to_archive(self, video: VideoEntry) -> Path | None:
        if self.fnos_store:
            return None
        entry = self.ledger.entry_for(video)
        archive_dir = Path(self.settings.archive_dir)
        stem = video.path.stem
        subtitle_dest: Path | None = None
        if entry.original_subtitle and Path(entry.original_subtitle).exists():
            subtitle_dest = archive_dir / f"{stem}.srt"
            self._replace_file(Path(entry.original_subtitle), subtitle_dest)
            entry.original_subtitle = None
        if entry.translated_subtitle and Path(entry.translated_subtitle).exists():
            entry.translated_subtitle = None
        self.ledger.save()
        return subtitle_dest

    # ================================================================
    # media / preview public API
    # ================================================================

    @_track_file_operation
    def generate_previews_for_video(self, video_id: str) -> None:
        video = self.index.find(video_id)
        if video is None:
            raise RuntimeError("video not found")
        self.queue.run_preview_generation(video)

    @_track_file_operation
    def generate_original_subtitle_for_video(self, video_id: str) -> None:
        if self.fnos_store:
            raise DirectoryAccessDenied("飞牛商店版暂未提供自动字幕")
        video = self.index.find(video_id)
        if video is None:
            raise RuntimeError("video not found")
        self.queue.run_original_subtitle(video)

    def preview_file(self, video_id: str, name: str) -> Path:
        self._require_video(video_id)
        preview = self.media.preview_file(video_id, name)
        self._require_path(preview)
        return preview

    def ensure_live_preview(self, video_id: str, shot_name: str, seconds: int | None = None,
                            width: int | None = None, crf: int | None = None):
        self._require_video(video_id, write_cache=True)
        return self.media.ensure_live_preview(video_id, shot_name, seconds, width, crf)

    def live_media_path(self, video_id: str, shot_name: str, seconds: int | None = None,
                            width: int | None = None, crf: int | None = None) -> Path:
        self._require_video(video_id)
        media = self.media.live_media_path(video_id, shot_name, seconds, width, crf)
        self._require_path(media)
        return media

    def live_path(self, video_id: str, shot_name: str) -> Path:
        return live_path(self.cache_paths, video_id, shot_name, self.settings.live_duration_seconds,
                         self.settings.live_width, self.settings.live_crf)

    def playback_file(self, video_id: str) -> Path:
        self._require_video(video_id, write_cache=True)
        media = self.media.playback_file(video_id)
        self._require_path(media)
        return media

    def feed_manifest(self, video_id: str) -> dict:
        return self._require_feed_media().manifest(video_id)

    def feed_source(self, video_id: str) -> tuple[Path, str]:
        return self._require_feed_media().source(video_id)

    async def feed_fragment(self, video_id: str, version: str, start: float, disconnected, *, lightweight: bool = False) -> bytes:
        return await self._require_feed_media().fragment(video_id, version, start, disconnected, lightweight=lightweight)

    def feed_warm_previews(self, video_ids: list[str]) -> list[dict]:
        return self._require_feed_media().warm_previews(video_ids)

    def feed_preview_file(self, video_id: str, version: str) -> Path:
        return self._require_feed_media().preview_file(video_id, version)

    def _require_feed_media(self) -> FeedMedia:
        if self.feed_media is None:
            raise RuntimeError("竖滑功能未启用")
        return self.feed_media

    def pick_folder(self, initial: str = "") -> dict:
        if not self.fnos_store:
            return self.scanner.pick_folder(initial)
        access = StoreAccess()
        roots = access.readable(list(access.roots))
        if not initial:
            return {"path": "", "parent": None,
                    "entries": [{"name": str(path), "path": str(path)} for path in roots]}
        current = access.require(initial)
        if not current.is_dir():
            raise DirectoryAccessDenied("请选择已授权的文件夹")
        children = [child for child in current.iterdir() if not child.name.startswith(".") and child.is_dir()]
        children = sorted(access.readable(children), key=lambda path: path.name.casefold())
        return {"path": str(current), "parent": str(current.parent) if access.contains(current.parent) else "",
                "entries": [{"name": child.name, "path": str(child)} for child in children],
                "subdir_count": len(children), "stats_truncated": True,
                "is_current_source": current == Path(self.settings.source_dir),
                "is_current_archive": current == Path(self.settings.archive_dir)}

    # ================================================================
    # trash workflows
    # ================================================================

    def get_trash_summary(self) -> dict:
        self._require_trash(write=False)
        return self.trash.summary()

    def get_trash_date(self, date: str) -> dict:
        self._require_trash(write=False)
        return self.trash.date_detail(date)

    @_track_file_operation
    def purge_trash(self, scope: str = "all") -> dict:
        self._require_trash(write=True)
        return self.trash.purge(scope, cleanup_assets=self._cleanup_assets_by_video_id)

    @_track_file_operation
    def purge_expired_trash(self) -> int:
        """启动时清理超过保留期的回收站日期目录，返回清理掉的目录数量。"""
        try:
            self._require_trash(write=True)
            result = self.trash.purge("expired", cleanup_assets=self._cleanup_assets_by_video_id)
        except RuntimeError:
            return 0
        return int(result.get("removed_dirs", 0))

    def export_client_debug_log(self, payload: DebugExportRequest, *, rid: str = "") -> dict:
        """客户端调试日志落盘 + 过期清理。服务端 shizhen.log 自行滚动，不拼进导出。"""
        export_dir = self.log_dir / "debug-exports"
        export_dir.mkdir(parents=True, exist_ok=True)
        purge_debug_exports(self.log_dir)

        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = export_dir / f"shizhen-client-{stamp}.log"

        client_text = (payload.client_text or "").strip() or "(empty)"
        # 防御：极端刷日志时截断，避免写爆磁盘
        max_chars = 512 * 1024
        if len(client_text) > max_chars:
            client_text = client_text[-max_chars:]
            client_text = "# (truncated to last 512KB)\n" + client_text

        content = "\n".join(
            [
                "# 拾帧 · 客户端调试日志",
                f"# 导出时间: {time.strftime('%Y-%m-%d %H:%M:%S')}",
                f"# 客户端条数: {payload.client_count}（仅今天）",
                f"# session: {payload.session_id or '-'}",
                f"# req_id: {rid or '-'}",
                f"# UA: {payload.user_agent or '-'}",
                f"# page: {payload.page_url or '-'}",
                f"# viewport: {payload.viewport or '-'}",
                f"# current: {payload.current_video_id or '-'} name={payload.current_name or '-'}",
                f"# position: {payload.position}/{payload.total_videos}",
                f"# cache: preloaded={payload.preloaded_images} blobs={payload.warm_blobs}",
                f"# 服务端日志见: {self.log_dir / 'shizhen.log'}",
                "",
                client_text,
                "",
            ]
        )
        try:
            target.write_text(content, encoding="utf-8")
        except OSError as exc:
            self.logger.exception("debug export write failed: %s", target)
            raise RuntimeError(f"写入失败: {exc}") from exc
        size = target.stat().st_size
        removed = purge_debug_exports(self.log_dir)
        self.logger.info(
            "client debug log exported: %s (%s bytes, purged=%s) session=%s rid=%s n=%s",
            target,
            size,
            removed,
            payload.session_id or "-",
            rid or "-",
            payload.client_count,
        )
        return {"ok": True, "path": str(target), "bytes": size}

    def _cleanup_assets_by_video_id(self, video_id: str) -> None:
        """按 video_id 清理截图/字幕/播放缓存（回收站永久清除时使用）。"""
        if not video_id:
            return
        cache_root = self.cache_paths.cache_root()
        if self.fnos_store:
            # Pruning parked assets is covered by the trash subtree preflight.
            # Cache directories may belong to a source whose grant was revoked.
            return
        if cache_root is not None:
            safe_root = cache_root.resolve()
            delete_path_if_safe(self.cache_paths.preview_dir(video_id), safe_root)
            delete_path_if_safe(self.cache_paths.subtitle_dir(video_id), safe_root)
            delete_path_if_safe(self.cache_paths.playback_file(video_id), safe_root)
        assets = self.trash.assets_dir(video_id)
        if assets.is_dir():
            shutil.rmtree(assets, ignore_errors=True)
        entry = self.ledger.entries.get(video_id)
        if entry is not None:
            entry.original_subtitle = None
            entry.translated_subtitle = None
            entry.detected_language = None
            self.ledger.save()

    @_track_file_operation
    def restore_trash(self, date: str, names: list[str] | None = None) -> dict:
        """把回收站文件搬回原路径（搬移细节在 TrashBin.restore，本层只做编排与日志）。"""
        self._require_trash(write=True)
        with self._trash_restore_lock:
            result = self.trash.restore(date, names, on_restored=self._restore_entry)
        restored = result["restored_files"]
        failed = result["failed_files"]
        if restored:
            self._log(
                logging.INFO,
                f"trash restored: date={date} restored={restored} failed={failed}",
                recent=True,
            )
        return result

    @_track_file_operation
    def undo_last_action(self, operation_id: str | None = None) -> dict:
        """撤销上一个动作（删除或归档）。

        优先走 actions.json；若栈空则退回「恢复最近删除」。
        跨卷搬移在全局锁外执行（P1-15）：撤销一个多 GB 文件时，
        SSE、导航与所有其他请求不得被阻塞。
        """
        self._require_trash(write=True)
        last = self.trash.actions.reserve_latest(operation_id)

        if last is None:
            result = self._restore_latest_trash()
            result.setdefault("action", "delete" if result.get("restored") else None)
            return result

        action = str(last.get("action") or "")
        operation_id = str(last.get("operation_id") or "")
        video_id = str(last.get("video_id") or "")
        name = str(last.get("name") or "")
        source = Path(str(last.get("source_path") or ""))
        dest = Path(str(last.get("dest_path") or ""))
        subtitle_dest = last.get("subtitle_dest")
        subtitle_dest = Path(str(subtitle_dest)) if subtitle_dest else None

        if not self._can_inspect(dest) or not self._can_inspect(source):
            self.trash.actions.release_latest(last)
            return {"restored": False, "action": action or None, "name": name or None, "restored_to": None,
                    "error": "文件或原目录授权已撤销，请重新授权后再恢复", "state": self.get_dashboard_state()}

        # An old archive may have been replaced by another operation or a
        # filesystem user. Never move a later file back under the old name.
        identity = last.get("file_identity")
        if identity is not None:
            try:
                matches = self._file_identity(dest) == identity
            except OSError:
                matches = False
            if not matches:
                self.trash.actions.release_latest(last)
                return {
                    "restored": False, "action": action or None, "name": name or None,
                    "restored_to": None, "error": "撤销目标已变化，请到文件管理器检查",
                    "state": self.get_dashboard_state(),
                }

        def fail(message: str) -> dict:
            self.trash.actions.release_latest(last)
            return {
                "restored": False,
                "action": action or None,
                "name": name or None,
                "restored_to": None,
                "error": message,
                "state": self.get_dashboard_state(),
            }

        if self.fnos_store:
            try:
                if action == "archive_in_place":
                    self._require_video(video_id, write_cache=True)
                else:
                    self._require_restore(dest, source)
            except (OSError, AuthorizationUnavailable) as exc:
                return fail(str(exc))

        if action == "archive_in_place":
            # 不搬视频文件：标记清除与列表回插持锁；缓存资产恢复在锁外
            with self._lock:
                if not source.is_file() and not dest.is_file():
                    return fail("待撤销的文件已不存在")
                target = source if source.is_file() else dest
                if video_id:
                    entry = self.ledger.entries.get(video_id)
                    if entry is None:
                        entry = ManifestEntry(video_path=str(target))
                        self.ledger.entries[video_id] = entry
                    entry.archived = False
                    entry.video_path = str(target)
                    self.ledger.save()
                self.index.set_status(video_id, "pending")
                self.index.select_by_id(video_id)
                self._save_session()
                if operation_id:
                    self.journal.finish(operation_id, status="undone", target_path=target)
            # 恢复归档时收走的缓存资产：先 unpark（整体换回缓存目录），
            # 再把 promote 出去的字幕放回——反序会让 unpark 的 rmtree 删掉刚恢复的字幕
            if video_id:
                self.trash.unpark_assets(video_id)
            if not self.fnos_store and video_id and subtitle_dest is not None and subtitle_dest.is_file():
                sub_dir = self.cache_paths.subtitle_dir(video_id)
                sub_dir.mkdir(parents=True, exist_ok=True)
                restored_sub = sub_dir / "original.srt"
                if restored_sub.exists():
                    restored_sub.unlink()
                move_path_safely(subtitle_dest, restored_sub)
                with self._lock:
                    entry = self.ledger.entries.get(video_id)
                    if entry is not None:
                        entry.original_subtitle = str(restored_sub)
                        self.ledger.save()
            self._log(
                logging.INFO,
                f"undo action: action={action} name={name} -> {target}",
                recent=True,
            )
            self._notify_state_changed()
            self.trash.actions.finish_latest(last)
            return {
                "restored": True,
                "operation_id": operation_id or last.get("operation_id"),
                "restored_video": self._restored_video_view(target),
                "action": action or None,
                "name": name or str(target.name),
                "restored_to": str(target),
                "error": None,
                "state": self.get_dashboard_state(),
            }

        # ---- 以下全程不持全局锁（搬移可能跨卷、秒级到分钟级）----

        if not dest.is_file():
            return fail("待撤销的文件已不存在")

        move_lock = (
            self._archive_target_locks[hash(str(dest.absolute())) % len(self._archive_target_locks)]
            if action == "archive" else self._trash_restore_lock if action == "delete" else nullcontext()
        )
        try:
            with move_lock:
                if identity is not None and self._file_identity(dest) != identity:
                    raise RuntimeError("撤销目标已变化，请到文件管理器检查")
                source.parent.mkdir(parents=True, exist_ok=True)
                target = move_to_unique_target(
                    dest, source, on_reserved=lambda reserved: self.trash.actions.set_undo_target(last, reserved),
                )
        except (OSError, RuntimeError) as exc:
            # 空间预检/占名失败抛 RuntimeError，与系统 IO 错误一样可重试。
            # 仅包主文件搬移，后续缓存异常不能把已完成的撤销再次入栈。
            return fail(str(exc))

        return self._complete_moved_undo(last, target)

    def _complete_moved_undo(self, last: dict, target: Path) -> dict:
        action = str(last.get("action") or "")
        operation_id = str(last.get("operation_id") or "")
        video_id = str(last.get("video_id") or "")
        name = str(last.get("name") or "")
        dest = Path(str(last.get("dest_path") or ""))
        subtitle_dest = last.get("subtitle_dest")
        subtitle_dest = Path(str(subtitle_dest)) if subtitle_dest else None
        if action == "delete":
            self.trash.remove_index_entry(dest)

        restored_id = stable_id(target, source_dir=self.settings.source_dir)
        # 先 unpark 再放回字幕：unpark 会整体替换缓存字幕目录（rmtree + 搬回），
        # 反序会把刚恢复的 original.srt 删掉——它 promote 时已不在 park 目录里
        if video_id:
            self.trash.unpark_assets(video_id, target_id=restored_id)
        if not self.fnos_store and action == "archive" and subtitle_dest is not None and subtitle_dest.is_file() and video_id:
            # 把归档时 promote 出去的字幕放回缓存（manifest 更新短促，持锁）
            sub_dir = self.cache_paths.subtitle_dir(restored_id)
            sub_dir.mkdir(parents=True, exist_ok=True)
            restored_sub = sub_dir / "original.srt"
            if restored_sub.exists():
                restored_sub.unlink()
            move_path_safely(subtitle_dest, restored_sub)
            with self._lock:
                entry = self.ledger.entries.get(restored_id)
                if entry is not None:
                    entry.original_subtitle = str(restored_sub)
                    self.ledger.save()
        self._restore_entry(target, video_id or None)
        with self._lock:
            if operation_id:
                self.journal.finish(operation_id, status="undone", target_path=target)
        self._log(
            logging.INFO,
            f"undo action: action={action} name={name} -> {target}",
            recent=True,
        )
        self._notify_state_changed()
        self.trash.actions.finish_latest(last)
        return {
            "restored": True,
            "operation_id": operation_id or last.get("operation_id"),
            "restored_video": self._restored_video_view(target),
            "action": action or None,
            "name": name or str(target.name),
            "restored_to": str(target),
            "error": None,
            "state": self.get_dashboard_state(),
        }

    def _reconcile_undo_reservations(self) -> None:
        """Recover only reservations whose file identity proves a safe outcome."""
        try:
            actions = self.trash.actions.load()
        except RuntimeError:
            return
        for action in actions:
            if action.get("undo_state") != "running":
                continue
            dest = Path(str(action.get("dest_path") or ""))
            target_text = action.get("undo_target")
            identity = action.get("file_identity")
            target = Path(str(target_text)) if target_text else None
            if not self._can_inspect(dest) or (target is not None and not self._can_inspect(target)):
                continue
            if not identity:
                self.logger.warning("undo reservation needs manual inspection: %s", action.get("operation_id"))
                continue
            try:
                dest_matches = self._file_identity(dest) == identity
            except OSError:
                dest_matches = False
            if dest_matches:
                if target is not None and target.exists():
                    stat = target.stat()
                    placeholder = action.get("undo_placeholder") or {}
                    if {"dev": stat.st_dev, "ino": stat.st_ino} != placeholder:
                        self.logger.warning("undo reservation has two files: %s", action.get("operation_id"))
                        continue
                    try:
                        self._require_path(target, "deletable")
                    except (OSError, AuthorizationUnavailable):
                        continue
                    target.unlink()
                self.trash.actions.release_latest(action)
                continue
            if target is not None and not dest.exists():
                try:
                    if self._file_identity(target) == identity:
                        try:
                            self._complete_moved_undo(action, target)
                        except Exception:
                            self.logger.exception("undo reservation finalization failed: %s", action.get("operation_id"))
                        continue
                except OSError:
                    pass
            self.logger.warning("undo reservation needs manual inspection: %s", action.get("operation_id"))

    def _restore_latest_trash(self) -> dict:
        """撤销最近一次删除（兼容旧数据：无动作栈时按回收站时间戳）。"""
        latest = self.trash.find_latest_trashed()
        if latest is None:
            return {
                "restored": False,
                "name": None,
                "restored_to": None,
                "error": "回收站为空",
                "state": self.get_dashboard_state(),
            }

        _date, rel = latest
        # restore_trash 自带锁纪律（索引逐条持锁、reinsert 自行加锁），
        # 且搬移可能跨卷，不能在全局锁内调用
        result = self.restore_trash(_date, [rel])
        with self._lock:
            item = result["items"][0] if result.get("items") else {}
            restored = bool(item.get("ok"))
            restored_to = item.get("restored_to")
            error = item.get("error")
            if restored and restored_to:
                # restore_trash 的 on_restored 回调已经恢复状态/选中，这里只需通知
                self._notify_state_changed()
            return {
                "restored": restored,
                "action": "delete" if restored else None,
                "name": rel,
                "restored_to": restored_to,
                "error": error if not restored else None,
                "state": self.get_dashboard_state(),
            }

    # ================================================================
    # bulk cleanup delegation
    # ================================================================

    def preview_bulk_cleanup(self, rule, page: int, page_size: int):
        return self.bulk.preview(rule, page, page_size)

    def update_bulk_cleanup_selection(self, rule, selected_video_ids: list[str], page: int, page_size: int):
        return self.bulk.update_selection(rule, selected_video_ids, page, page_size)

    def select_all_bulk_cleanup_selection(self, rule, page: int, page_size: int):
        return self.bulk.select_all(rule, page, page_size)

    def clear_all_bulk_cleanup_selection(self, rule, page: int, page_size: int):
        return self.bulk.clear_all(rule, page, page_size)

    def execute_bulk_cleanup(self, rule, selected_video_ids: list[str], *, wait: bool = False):
        return self.bulk.execute(
            rule,
            selected_video_ids,
            wait=wait,
            delete_video=self.delete_video_entry,
            should_stop=self._shutdown.is_set,
        )

    # ================================================================
    # shutdown
    # ================================================================

    def close(self) -> None:
        if self.feed_media is not None:
            self.feed_media.close()
        self._shutdown.set()
        self.request_scan_stop()
        self.request_stop()
        self.wait_for_idle(timeout=5.0)
        self._wait_for_probes(timeout=2.0)
        # 关停前把游标位置落盘（导航不逐次写盘，重启后从上次处理处继续）
        try:
            self._save_session()
        finally:
            self.events.close()
        release_logging(self.log_dir)

    def _wait_for_probes(self, timeout: float) -> None:
        """给在跑的 ffprobe 线程一个收尾窗口，避免 close 后还写 ledger/通知。"""
        deadline = time.monotonic() + timeout
        while self._media_probe_active > 0 and time.monotonic() < deadline:
            time.sleep(0.05)


def build_service(project_root: Path, *, enable_feed: bool | None = None) -> ShizhenService:
    return ShizhenService(project_root=project_root, enable_feed=enable_feed)
