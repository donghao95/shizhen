"""会话快照落盘（`.shizhen/session.json`）：列表顺序 + 条目状态 + 追踪 + 游标。

扫描生成不变列表；本模块负责把它写下来，重启后按指纹校验直接重建，
不必重扫。指纹 = 源目录 + 是否含子目录 + 是否原地模式（判定见 service）。
"""
from __future__ import annotations

import json
import re
import threading
import time
from json import JSONDecodeError
from pathlib import Path

from ..config import atomic_write_text
from .cache_paths import CachePaths

SESSION_VERSION = 1

# 条目状态白名单：认不出的状态一律回落 pending（宁可让用户重看，不可静默藏条目）
VALID_STATUSES = frozenset({"pending", "archived", "deleted", "done"})


class SessionStore:
    """读写会话快照；路径跟随当前 source_dir（与 manifest 同目录）。"""

    def __init__(self, cache_paths: CachePaths) -> None:
        self._cache_paths = cache_paths
        self._lock = threading.RLock()

    def path(self) -> Path | None:
        root = self._cache_paths.cache_root()
        return None if root is None else root / "session.json"

    def load(self) -> dict | None:
        """读快照；缺失/损坏/版本不符返回 None（调用方按「无快照」处理）。"""
        with self._lock:
            path = self.path()
            if path is None or not path.exists():
                return None
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, JSONDecodeError):
                return None
            if not isinstance(payload, dict):
                return None
            try:
                version = int(payload.get("version") or 0)
            except (TypeError, ValueError):
                return None
            if version != SESSION_VERSION:
                return None
            raw_entries = payload.get("entries")
            if not isinstance(raw_entries, list):
                return None
            entries: list[dict] = []
            for item in raw_entries:
                entry = self._clean_entry(item)
                if entry is not None:
                    entries.append(entry)
            if not entries:
                return None
            try:
                cursor = int(payload.get("cursor") or 0)
            except (TypeError, ValueError):
                cursor = 0
            return {
                "version": version,
                "source_dir": str(payload.get("source_dir") or ""),
                "include_subdirs": bool(payload.get("include_subdirs")),
                "in_place": bool(payload.get("in_place")),
                "cursor": max(0, cursor),
                "entries": entries,
            }

    @staticmethod
    def _clean_entry(item: object) -> dict | None:
        if not isinstance(item, dict):
            return None
        video_id = item.get("video_id")
        rel_path = item.get("rel_path")
        if not isinstance(video_id, str) or not re.fullmatch(r"[0-9a-f]{16}", video_id):
            return None
        if not isinstance(rel_path, str) or not rel_path:
            return None
        # 只接受源目录内的相对路径：绝对路径与 .. 一律丢弃——恢复出的条目
        # 会被后续归档/删除直接搬走，越界路径等于把源目录外的文件交出去
        rel_parts = Path(rel_path).parts
        if Path(rel_path).is_absolute() or ".." in rel_parts:
            return None
        status = item.get("status")
        if status not in VALID_STATUSES:
            status = "pending"
        try:
            size_bytes = int(item.get("size_bytes") or 0)
        except (TypeError, ValueError):
            size_bytes = 0
        try:
            processed_at = float(item.get("processed_at") or 0.0)
        except (TypeError, ValueError):
            processed_at = 0.0
        last_operation_id = item.get("last_operation_id")
        if not isinstance(last_operation_id, str):
            last_operation_id = ""
        return {
            "video_id": video_id,
            "rel_path": rel_path,
            "size_bytes": size_bytes,
            "status": status,
            "last_operation_id": last_operation_id,
            "processed_at": processed_at,
        }

    def save(self, *, source_dir: str, include_subdirs: bool, in_place: bool, cursor: int, entries: list[dict]) -> None:
        """原子写入快照；entries 已由调用方按 VideoEntry 序列化。"""
        with self._lock:
            path = self.path()
            if path is None or not entries:
                return
            payload = {
                "version": SESSION_VERSION,
                "source_dir": source_dir,
                "include_subdirs": bool(include_subdirs),
                "in_place": bool(in_place),
                "cursor": max(0, int(cursor)),
                "updated_at": time.time(),
                "entries": entries,
            }
            atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))
