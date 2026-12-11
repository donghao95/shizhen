"""Bulk cleanup: rule-based candidate preview, selection, background delete."""
from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable
from pathlib import Path

from ..models import (
    AppSettings,
    BulkCleanupCandidate,
    BulkCleanupExecuteResult,
    BulkCleanupPreviewPage,
    BulkCleanupProgress,
    BulkCleanupRule,
    VideoEntry,
)


class BulkCleaner:
    """按体积/时长规则批量清理。"""

    def __init__(
        self,
        *,
        lock: threading.RLock,
        settings_provider: Callable[[], AppSettings],
        index,
        ensure_duration: Callable[[VideoEntry], float],
        ensure_durations_batch: Callable[[list], None] | None = None,
        log,
        notify: Callable[[], None],
        dashboard_state: Callable[[], object],
        readable_paths: Callable[[list[Path]], list[Path]] | None = None,
    ) -> None:
        self._lock = lock
        self._settings = settings_provider
        self._index = index
        self._ensure_duration = ensure_duration
        self._ensure_durations_batch = ensure_durations_batch
        self._log = log
        self._notify = notify
        self._dashboard_state = dashboard_state
        self._readable_paths = readable_paths

        self.progress = BulkCleanupProgress()
        self._selection: set[str] = set()
        self._last_candidates: list[str] = []
        # 规则键控的候选缓存：翻页/全选/反选不再对整库逐个 ffprobe（P1-14）。
        # key 含索引版本号，扫描/删除/恢复导致列表变化时自动失效
        self._candidates_cache: dict[tuple[str, int], list] = {}

    # ---- state ----

    def reset_selection(self) -> None:
        self._selection.clear()
        self._last_candidates = []
        self._candidates_cache.clear()

    def update_progress(self, **changes: object) -> None:
        with self._lock:
            touched = False
            for key, value in changes.items():
                if not hasattr(self.progress, key):
                    continue
                if getattr(self.progress, key) != value:
                    setattr(self.progress, key, value)
                    touched = True
            if touched:
                self.progress.updated_at = time.time()
                self._notify()

    @staticmethod
    def validate_rule(rule: BulkCleanupRule) -> None:
        if not rule.enable_size and not rule.enable_duration:
            raise RuntimeError("at least one cleanup condition must be enabled")
        if rule.enable_size and not rule.max_size_bytes:
            raise RuntimeError("size threshold must be greater than zero")
        if rule.enable_duration and not rule.max_duration_seconds:
            raise RuntimeError("duration threshold must be greater than zero")

    def _collect_candidates(self, rule: BulkCleanupRule) -> list[tuple[VideoEntry, bool, bool, float]]:
        """候选收集，按 (规则, 索引版本) 缓存。

        带时长规则时首次收集要对整库 ffprobe（1293 条实测分钟级），
        之后翻页/选择/清除全部命中缓存，零探测。
        """
        self.validate_rule(rule)
        key = (rule.model_dump_json(), self._index.version)
        with self._lock:
            cached = self._candidates_cache.get(key)
        if cached is not None:
            return self._filter_readable(cached)
        candidates = self._collect_candidates_uncached(rule)
        with self._lock:
            # 只保留最新规则，避免缓存随规则数膨胀
            self._candidates_cache = {key: candidates}
        return candidates

    def _filter_readable(self, candidates: list[tuple[VideoEntry, bool, bool, float]]) -> list[tuple[VideoEntry, bool, bool, float]]:
        if self._readable_paths is None:
            return candidates
        readable = set(self._readable_paths([entry[0].path for entry in candidates]))
        return [entry for entry in candidates if entry[0].path in readable]

    def _collect_candidates_uncached(self, rule: BulkCleanupRule) -> list[tuple[VideoEntry, bool, bool, float]]:
        """时长探测（ffprobe）在锁外，避免批量预览时卡住 SSE/导航。"""
        snapshot = [video for video in self._index.snapshot() if video.status == "pending"]
        if rule.enable_duration:
            if self._ensure_durations_batch is not None:
                self._ensure_durations_batch(snapshot)
            else:
                for video in snapshot:
                    self._ensure_duration(video)
        candidates: list[tuple[VideoEntry, bool, bool, float]] = []
        for video in snapshot:
            # 已处理（归档/删除/原地整理）的条目源文件已不在源目录，批量清理
            # 只作用于待审查条目（与单条动作同一规则）
            if video.status != "pending":
                continue
            duration_seconds = video.duration_seconds
            # 0 是未探测/失败的占位值，不是实际的短视频；非有限值同样未知。
            valid_duration = math.isfinite(duration_seconds) and duration_seconds > 0
            if not valid_duration:
                duration_seconds = 0.0
            matched_size = bool(rule.enable_size and video.size_bytes < (rule.max_size_bytes or 0))
            matched_duration = bool(
                rule.enable_duration and valid_duration and duration_seconds < (rule.max_duration_seconds or 0)
            )
            if rule.enable_size and rule.enable_duration:
                is_candidate = (matched_size and matched_duration) if rule.match_mode == "all" else (matched_size or matched_duration)
            elif rule.enable_size:
                is_candidate = matched_size
            else:
                is_candidate = matched_duration
            if is_candidate:
                candidates.append((video, matched_size, matched_duration, duration_seconds))
        return self._filter_readable(candidates)

    def _preview_from_candidates(
        self,
        candidates: list,
        rule: BulkCleanupRule,
        page: int,
        page_size: int,
    ) -> BulkCleanupPreviewPage:
        candidate_ids = [video.video_id for video, _, _, _ in candidates]
        if candidate_ids != self._last_candidates:
            self._last_candidates = candidate_ids
            self._selection = set(candidate_ids)

        total_candidates = len(candidates)
        total_pages = (total_candidates + page_size - 1) // page_size if total_candidates else 0
        page = min(page, max(total_pages, 1))
        start = (page - 1) * page_size
        page_items = candidates[start:start + page_size]

        return BulkCleanupPreviewPage(
            rule=rule,
            total_candidates=total_candidates,
            selected_candidates=sum(1 for video, _, _, _ in candidates if video.video_id in self._selection),
            total_size_bytes=sum(video.size_bytes for video, _, _, _ in candidates),
            selected_size_bytes=sum(video.size_bytes for video, _, _, _ in candidates if video.video_id in self._selection),
            total_duration_seconds=sum(duration for _, _, _, duration in candidates),
            selected_duration_seconds=sum(
                duration for video, _, _, duration in candidates if video.video_id in self._selection
            ),
            page=page,
            page_size=page_size,
            total_pages=total_pages,
            items=[
                BulkCleanupCandidate(
                    video_id=video.video_id,
                    name=video.path.name,
                    source_path=str(video.path),
                    size_bytes=video.size_bytes,
                    duration_seconds=duration,
                    matched_size=matched_size,
                    matched_duration=matched_duration,
                    selected=video.video_id in self._selection,
                )
                for video, matched_size, matched_duration, duration in page_items
            ],
        )

    # ---- public operations ----

    def preview(self, rule: BulkCleanupRule, page: int, page_size: int) -> BulkCleanupPreviewPage:
        candidates = self._collect_candidates(rule)
        with self._lock:
            return self._preview_from_candidates(candidates, rule, page, page_size)

    def update_selection(
        self,
        rule: BulkCleanupRule,
        selected_video_ids: list[str],
        page: int,
        page_size: int,
    ) -> BulkCleanupPreviewPage:
        candidates = self._collect_candidates(rule)
        with self._lock:
            preview = self._preview_from_candidates(candidates, rule, page, page_size)
            page_ids = {item.video_id for item in preview.items}
            self._selection.difference_update(page_ids)
            self._selection.update(video_id for video_id in selected_video_ids if video_id in page_ids)
            return self._preview_from_candidates(candidates, rule, page, page_size)

    def select_all(self, rule: BulkCleanupRule, page: int, page_size: int) -> BulkCleanupPreviewPage:
        candidates = self._collect_candidates(rule)
        with self._lock:
            self._preview_from_candidates(candidates, rule, page, page_size)
            self._selection = set(self._last_candidates)
            return self._preview_from_candidates(candidates, rule, page, page_size)

    def clear_all(self, rule: BulkCleanupRule, page: int, page_size: int) -> BulkCleanupPreviewPage:
        candidates = self._collect_candidates(rule)
        with self._lock:
            self._preview_from_candidates(candidates, rule, page, page_size)
            self._selection.clear()
            return self._preview_from_candidates(candidates, rule, page, page_size)

    def execute(
        self,
        rule: BulkCleanupRule,
        selected_video_ids: list[str],
        *,
        wait: bool = False,
        delete_video: Callable[[VideoEntry], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> BulkCleanupExecuteResult:
        """批量删除。默认后台执行并立即返回，靠 SSE/轮询看进度；wait=True 同步等完（测试用）。

        should_stop 由调用方传入（如服务关闭事件），在每条删除之间检查，中断后按已完成部分收尾。
        """
        with self._lock:
            if self.progress.active:
                raise RuntimeError("批量清理正在进行，请稍后重试")
            candidate_ids = set(self._last_candidates)
            selected = set(self._selection)
            if selected_video_ids:
                requested_ids = list(dict.fromkeys(video_id for video_id in selected_video_ids if video_id in candidate_ids))
            else:
                requested_ids = [video_id for video_id in self._last_candidates if video_id in selected]
            # 在后台线程启动前占位，防止重复提交和目录设置变更穿过启动窗口。
            self.update_progress(
                active=True, total_count=len(requested_ids), processed_count=0,
                deleted_count=0, failed_count=0, current_video_name="",
            )

        result_box: dict = {}
        delete = delete_video or (lambda video: None)

        def _run() -> None:
            deleted_count = 0
            deleted_size_bytes = 0
            failed_items: list[str] = []
            for video_id in requested_ids:
                if should_stop is not None and should_stop():
                    self._log(logging.INFO, f"bulk cleanup aborted by shutdown: {deleted_count} deleted")
                    break
                video = self._index.find(video_id)
                if video is None:
                    failed_items.append(video_id)
                else:
                    try:
                        self.update_progress(current_video_name=video.path.name)
                        size = video.size_bytes
                        delete(video)
                        deleted_count += 1
                        deleted_size_bytes += size
                    except Exception as exc:
                        self._log(logging.WARNING, f"bulk delete failed id={video_id} name={getattr(video, 'path', '?')}: {exc}")
                        failed_items.append(video_id)
                self.update_progress(
                    processed_count=deleted_count + len(failed_items),
                    deleted_count=deleted_count,
                    failed_count=len(failed_items),
                )
            with self._lock:
                self.reset_selection()
            self.update_progress(
                active=False,
                processed_count=deleted_count + len(failed_items),
                total_count=len(requested_ids),
                deleted_count=deleted_count,
                failed_count=len(failed_items),
                current_video_name="",
            )
            with self._lock:
                self._notify()
            result_box["value"] = BulkCleanupExecuteResult(
                requested_count=len(requested_ids),
                deleted_count=deleted_count,
                failed_count=len(failed_items),
                deleted_size_bytes=deleted_size_bytes,
                failed_items=failed_items,
                state=self._dashboard_state(),
            )

        worker = threading.Thread(target=_run, name="bulk-cleanup", daemon=True)
        try:
            worker.start()
        except Exception:
            self.update_progress(active=False)
            raise
        if wait:
            worker.join(timeout=600)
            return result_box.get("value") or BulkCleanupExecuteResult(
                requested_count=len(requested_ids),
                deleted_count=0,
                failed_count=len(requested_ids),
                deleted_size_bytes=0,
                failed_items=list(requested_ids),
                state=self._dashboard_state(),
            )
        # 异步：先回「已提交」，前端靠 bulk_cleanup_progress + SSE 更新
        return BulkCleanupExecuteResult(
            requested_count=len(requested_ids),
            deleted_count=0,
            failed_count=0,
            deleted_size_bytes=0,
            failed_items=[],
            state=self._dashboard_state(),
        )
