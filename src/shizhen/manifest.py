from __future__ import annotations

import json
import threading
from dataclasses import asdict, fields
from json import JSONDecodeError
from pathlib import Path

from .config import atomic_write_text
from .models import ManifestEntry


class ManifestStore:
    def __init__(self, manifest_path: Path) -> None:
        self.manifest_path = manifest_path
        self._lock = threading.RLock()
        # 不在这里预建父目录：update_settings → ledger.reload() 会拿着拼错的
        # 源路径走到这，把不存在的源目录连带 .shizhen 一起静默创建。
        # 落盘时 atomic_write_text 会懒建父目录，够用。

    def load(self) -> dict[str, ManifestEntry]:
        with self._lock:
            if not self.manifest_path.exists():
                return {}
            try:
                payload = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            except (OSError, JSONDecodeError):
                return {}
            entries = payload.get("entries", {})
            result: dict[str, ManifestEntry] = {}
            known = {f.name for f in fields(ManifestEntry)}
            for key, value in entries.items():
                if not isinstance(value, dict):
                    continue
                try:
                    # 旧 manifest 可能带已删除的字段（如 preview_files），过滤而不是整条丢弃
                    result[key] = ManifestEntry(**{k: v for k, v in value.items() if k in known})
                except TypeError:
                    continue
            return result

    def save(self, entries: dict[str, ManifestEntry]) -> None:
        with self._lock:
            serializable = {key: asdict(value) for key, value in entries.items()}
            atomic_write_text(
                self.manifest_path,
                json.dumps({"entries": serializable}, ensure_ascii=False, indent=2),
            )
