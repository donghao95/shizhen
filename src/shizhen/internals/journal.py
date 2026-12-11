"""Durable operation journal (operations.json): idempotent user actions."""
from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path

from ..config import atomic_write_text
from ..logging_utils import get_logger
from ..models import OperationRecord, VideoEntry

OPERATIONS_KEEP = 1000

_logger = get_logger("journal")


class OperationJournal:
    """Tracks delete/archive operations so retries are idempotent and
    crashes mid-move can be reconciled on restart.

    操作记录常驻内存、写透磁盘：此前每次 preflight/start/finish 都要
    read_text + json.loads 整个 673KB 文件（实测 ~12ms），一次用户动作
    读写共 5 遍；/api/operations/{id} 为查一条也要整文件重解析。
    """

    def __init__(
        self,
        *,
        data_dir: Path,
        lock: threading.RLock,
        notify: Callable[[], None],
        logger=None,
    ) -> None:
        self._path = data_dir / "operations.json"
        self._lock = lock
        self._notify = notify
        self._logger = logger or _logger
        self._operations: dict[str, dict] = self._load_from_disk()
        self.last_operation: OperationRecord | None = None
        if self._operations:
            try:
                latest = max(self._operations.values(), key=lambda item: float(item.get("updated_at") or 0.0))
                self.last_operation = OperationRecord.model_validate(latest)
            except Exception:  # pragma: no cover - tolerate a corrupt old entry
                self.last_operation = None

    def _load_from_disk(self) -> dict[str, dict]:
        """Load the journal, migrating the old ID-only format."""
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError):
            return {}
        if isinstance(payload, dict) and isinstance(payload.get("operations"), dict):
            return {
                str(key): value
                for key, value in payload["operations"].items()
                if isinstance(value, dict)
            }
        if isinstance(payload, list):
            return {
                str(operation_id): {
                    "operation_id": str(operation_id),
                    "action": "delete",
                    "video_id": "",
                    "status": "completed",
                    "attempts": 1,
                    "created_at": 0.0,
                    "updated_at": 0.0,
                }
                for operation_id in payload
                if operation_id
            }
        return {}

    def load(self) -> dict[str, dict]:
        """兼容旧接口：返回内存副本（浅拷贝，值在写入路径上不可变地替换）。"""
        with self._lock:
            return dict(self._operations)

    def save(self, operations: dict[str, dict]) -> None:
        """整体替换内存并写透（recover 用）。"""
        with self._lock:
            self._operations = dict(list(operations.items())[-OPERATIONS_KEEP:])
        self._persist()

    def _persist(self) -> None:
        # Keep the journal bounded while retaining the latest operations for undo/debugging.
        # 紧凑 JSON：indent=2 让文件与序列化耗时都翻倍，持久化格式不需要可读性
        try:
            atomic_write_text(
                self._path,
                json.dumps({"version": 1, "operations": self._operations}, ensure_ascii=False),
            )
        except OSError as exc:
            # 内存态已更新；落盘失败只记日志，下次操作时随下一次写盘重试
            self._logger.warning("failed to persist operation journal: %s", exc)

    def get(self, operation_id: str) -> OperationRecord | None:
        with self._lock:
            record = self._operations.get(operation_id)
            return OperationRecord.model_validate(record) if record else None

    def completed(self, operation_id: str | None) -> bool:
        if not operation_id:
            return False
        with self._lock:
            record = self._operations.get(operation_id)
            return bool(record and record.get("status") == "completed")

    def preflight(self, operation_id: str | None, action: str, video_id: str | None = None) -> bool:
        """Validate a retry before resolving the video from the live list.

        A running operation removes its video from the list before the
        filesystem move starts.  Looking up the video first would therefore
        turn a duplicate request into ``video not found`` instead of the
        correct idempotent ``operation already in progress`` response.
        """
        if not operation_id:
            return False
        operations = self.load()
        record = operations.get(operation_id)
        if record:
            self._validate_binding(record, action, video_id)
        if video_id and action in {"delete", "archive", "archive_in_place"}:
            for other_id, other in operations.items():
                if other_id == operation_id:
                    continue
                if (
                    other.get("video_id") == video_id
                    and other.get("status") in {"pending", "running"}
                ):
                    raise RuntimeError("video operation already in progress")
        if not record:
            return False
        status = record.get("status")
        if status == "completed":
            return True
        if status in {"pending", "running"}:
            raise RuntimeError("operation already in progress")
        return False

    @staticmethod
    def _validate_binding(record: dict, action: str, video_id: str | None) -> None:
        previous_action = record.get("action")
        archives = {"archive", "archive_in_place"}
        if previous_action not in {None, action} and not (previous_action in archives and action in archives):
            raise RuntimeError("operation id already belongs to another action")
        if video_id and record.get("video_id") not in {None, video_id}:
            raise RuntimeError("operation id already belongs to another video")

    def start(self, operation_id: str | None, action: str, video: VideoEntry, archive_dir: str) -> OperationRecord | None:
        if not operation_id:
            return None
        # 原地更新而不是 load()→改副本→save()：并发 finish() 落在这两步之间时，
        # 整字典替换会把它的 completed 记录回退成 running
        with self._lock:
            previous = self._operations.get(operation_id)
            if previous:
                self._validate_binding(previous, action, video.video_id)
            if previous and previous.get("status") == "completed":
                return OperationRecord.model_validate(previous)
            if previous and previous.get("status") in {"pending", "running"}:
                raise RuntimeError("operation already in progress")
            if previous and (
                previous.get("video_id") not in {None, "", video.video_id}
                or previous.get("action") not in {None, action}
            ):
                raise RuntimeError("operation id already belongs to another action")
            now = time.time()
            record = OperationRecord(
                operation_id=operation_id,
                action=action,  # type: ignore[arg-type]
                video_id=video.video_id,
                status="running",
                source_path=str(video.path),
                target_path=(
                    str(video.path)
                    if action == "archive_in_place"
                    else str(Path(archive_dir) / video.path.name)
                    if action == "archive" and archive_dir
                    else None
                ),
                attempts=int(previous.get("attempts", 0)) + 1 if previous else 1,
                created_at=float(previous.get("created_at", now)) if previous else now,
                updated_at=now,
            )
            self._operations[operation_id] = record.model_dump()
            if len(self._operations) > OPERATIONS_KEEP:
                self._operations = dict(list(self._operations.items())[-OPERATIONS_KEEP:])
            self._persist()
            self.last_operation = record
        self._notify()
        return record

    def finish(
        self,
        operation_id: str | None,
        *,
        status: str,
        error: str | None = None,
        target_path: Path | None = None,
    ) -> None:
        if not operation_id:
            return
        with self._lock:
            old = self._operations.get(operation_id)
            if old is None:
                return
            now = time.time()
            old.update(
                status=status,
                error=error,
                target_path=str(target_path) if target_path else old.get("target_path"),
                updated_at=now,
            )
            if len(self._operations) > OPERATIONS_KEEP:
                self._operations = dict(list(self._operations.items())[-OPERATIONS_KEEP:])
            self._persist()
            self.last_operation = OperationRecord.model_validate(old)
            self._notify()

    def recover(self, find_trash_target: Callable[[str, Path | None], Path | None], *,
                can_inspect: Callable[[Path], bool] | None = None) -> None:
        """Reconcile journal entries after an unclean process restart.

        A move can finish just before the process dies, leaving a ``running``
        record behind.  When the recorded target exists and the source no
        longer does, preserve that successful result; otherwise mark it failed
        so the same operation_id can be retried safely.
        """
        operations = self.load()
        changed = False
        now = time.time()
        for record in operations.values():
            if record.get("status") in {"pending", "running"}:
                source_text = str(record.get("source_path") or "").strip()
                source = Path(source_text) if source_text else None
                target_text = str(record.get("target_path") or "").strip()
                target = Path(target_text) if target_text else None
                if can_inspect and any(not can_inspect(path) for path in (source, target) if path is not None):
                    continue
                action = str(record.get("action") or "")
                if action == "delete" and target is None:
                    target = find_trash_target(str(record.get("video_id") or ""), source)
                if target is not None and can_inspect and not can_inspect(target):
                    continue
                reconciled = bool(
                    target is not None
                    and target.is_file()
                    and (source is None or not source.is_file())
                )
                record["status"] = "completed" if reconciled else "failed"
                record["error"] = None if reconciled else "service restarted before operation completed"
                if reconciled:
                    record["target_path"] = str(target)
                record["updated_at"] = now
                changed = True
        if changed:
            self.save(operations)
        if operations:
            latest = max(operations.values(), key=lambda item: float(item.get("updated_at") or 0.0))
            try:
                self.last_operation = OperationRecord.model_validate(latest)
            except Exception:  # pragma: no cover - tolerate a corrupt old entry
                self.last_operation = None
