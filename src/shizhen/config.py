from __future__ import annotations

import json
import os
import re
from pathlib import Path
from uuid import uuid4

from .models import AppSettings, SettingsUpdate


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """先写临时文件再 os.replace，避免半截 JSON；fsync 后才替换，失败不留临时文件。

    临时名带 uuid：同目录多线程并发写同名 JSON 时不会互踩同一个 tmp。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, "w", encoding=encoding) as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        # replace 成功后 tmp 已不存在，missing_ok 兜住；失败时清掉半截文件
        tmp.unlink(missing_ok=True)


def _resolved_dir(value: str) -> Path | None:
    text = (value or "").strip()
    if not text:
        return None
    return Path(text).expanduser().resolve()


def same_dir(left: str, right: str) -> bool:
    """两个目录配置是否指向同一目录——归档是否走「原地归档」的唯一判定依据。

    解析后比较（展开 ~、解析软链与相对路径）；任一为空返回 False。
    """
    a = _resolved_dir(left)
    b = _resolved_dir(right)
    return bool(a and b and a == b)


def validate_directories(settings: AppSettings) -> None:
    """拒绝会让删除变成自我覆盖的目录配置。

    归档目录 == 源目录是**合法**配置：语义为原地归档（只标记、不移动），
    archive_current 据此走标记分支，永远不会执行「先删目标再 move」。
    回收站与源/归档目录重合才是危险配置（删除即自我覆盖），这里拦住；
    _replace_file 的同文件兜底保留作为纵深防御。
    """
    source = _resolved_dir(settings.source_dir)
    archive = _resolved_dir(settings.archive_dir)
    trash = _resolved_dir(settings.trash_dir)
    if source and trash and source == trash:
        raise RuntimeError("trash directory must differ from source directory")
    if archive and trash and archive == trash:
        raise RuntimeError("trash directory must differ from archive directory")


_TRASH_MARKER = ".shizhen-trash-v1"
_TRASH_SIGNATURE = "shizhen dedicated trash v1:"


def trash_claim(root: Path) -> str | None:
    marker = root / _TRASH_MARKER
    if not marker.is_symlink() and marker.is_file() and marker.stat().st_size <= 128:
        text = marker.read_text(encoding="utf-8").strip()
        if text.startswith(_TRASH_SIGNATURE) and re.fullmatch("[0-9a-f]{32}", text[len(_TRASH_SIGNATURE):]):
            return text
    return None


def claim_custom_trash(settings: AppSettings, *, new_root: bool) -> None:
    """Only adopt new/empty roots or a directory previously claimed by this app."""
    raw = Path(settings.trash_dir)
    if not raw.is_absolute() or ".." in raw.parts or any(p.is_symlink() for p in (raw, *raw.parents)):
        raise RuntimeError("回收站必须使用不含符号链接的绝对路径")
    root = raw.resolve()
    if root == Path(root.anchor) or any(
        location and _resolved_dir(location).is_relative_to(root)
        for location in (settings.source_dir, settings.archive_dir)
    ):
        raise RuntimeError("回收站不能是源目录或归档目录的上级目录")
    if not new_root:
        return
    try:
        root.mkdir(parents=True, exist_ok=True)
        marker = root / _TRASH_MARKER
        existing = trash_claim(root)
        if existing:
            settings._trash_claim = existing
            return
        if any(root.iterdir()):
            raise RuntimeError("请选择新的或空的专用回收站目录，已有内容的目录无法安全使用")
        claim = _TRASH_SIGNATURE + uuid4().hex
        with marker.open("x", encoding="utf-8") as handle:
            handle.write(claim + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        settings._trash_claim = claim
    except (OSError, UnicodeError) as exc:
        raise RuntimeError("无法安全设置专用回收站目录") from exc


class SettingsStore:
    def __init__(self, settings_path: Path) -> None:
        self.settings_path = settings_path
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)

    def load(self) -> AppSettings:
        if not self.settings_path.exists():
            settings = AppSettings()
            self.save(settings)
            return settings
        try:
            payload = json.loads(self.settings_path.read_text(encoding="utf-8"))
            loaded = AppSettings.model_validate(payload)
            loaded._trash_claim = payload.get("_trash_claim")
            return loaded
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            backup = self.settings_path.with_name(f"{self.settings_path.name}.bak")
            try:
                if self.settings_path.exists():
                    os.replace(self.settings_path, backup)
            except OSError:
                pass
            # 启动不能因配置损坏而挂掉；退回默认并保留坏文件备份
            import logging

            logging.getLogger("shizhen.config").error(
                "settings load failed (%s), reset to defaults; backup=%s", exc, backup
            )
            settings = AppSettings()
            self.save(settings)
            return settings

    def save(self, settings: AppSettings) -> AppSettings:
        payload = settings.model_dump()
        if settings._trash_claim:
            payload["_trash_claim"] = settings._trash_claim
        atomic_write_text(
            self.settings_path,
            json.dumps(payload, ensure_ascii=False, indent=2),
        )
        return settings

    def update(self, current: AppSettings, update: SettingsUpdate) -> AppSettings:
        payload = current.model_dump()
        # exclude_unset 递归作用于嵌套模型：只带上调用方显式给出的字段，
        # 与现有配置逐字段合并——否则部分更新 subtitle_generator 会把
        # 未提及的字段（如 command）清成默认值
        for key, value in update.model_dump(exclude_unset=True, exclude_none=True).items():
            current_value = payload.get(key)
            if isinstance(value, dict) and isinstance(current_value, dict):
                payload[key] = {**current_value, **value}
            else:
                payload[key] = value
        merged = AppSettings.model_validate(payload)
        validate_directories(merged)
        if current.trash_dir == merged.trash_dir:
            merged._trash_claim = current._trash_claim
        if merged.trash_dir and any(getattr(merged, key) != getattr(current, key)
                                    for key in ("source_dir", "archive_dir", "trash_dir")):
            claim_custom_trash(merged, new_root=merged.trash_dir != current.trash_dir)
        return self.save(merged)
