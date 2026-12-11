"""Filesystem policy for the fnOS store package."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal

from .fnos_access import AuthorizationUnavailable, shared_folders, user_acl

_VOLUME = re.compile(r"vol[1-9][0-9]*\Z")
Access = Literal["readable", "writable", "deletable"]
_OS_ACCESS = {"readable": os.R_OK, "writable": os.W_OK, "deletable": os.W_OK | os.X_OK}


class DirectoryAccessDenied(PermissionError):
    """An expected denial. Messages identify the setting without leaking paths."""


def store_owner_uid() -> int:
    uid = os.environ.get("SHIZHEN_ALLOWED_USERID", "")
    if not uid.isascii() or not uid.isdigit() or len(uid) > 10 or int(uid) == 0:
        raise AuthorizationUnavailable()
    return int(uid)


def volume_path(value: str | Path) -> Path:
    path = Path(value)
    if (path.anchor != "/" or len(path.parts) < 3 or not _VOLUME.fullmatch(path.parts[1])
            or ".." in path.parts or "\0" in str(path)):
        raise DirectoryAccessDenied("请选择飞牛存储卷内已授权的目录")
    return path


class StoreAccess:
    """Combine explicit app grants, the bound user's ACLs, and process access."""

    def __init__(self) -> None:
        self.uid = store_owner_uid()
        roots = []
        for raw in shared_folders():
            try:
                root = volume_path(raw)
            except DirectoryAccessDenied:
                continue
            if root.is_dir() and root.resolve() == root:
                roots.append(root)
        self.roots = tuple(dict.fromkeys(roots))

    def contains(self, path: Path) -> bool:
        return any(path.is_relative_to(root) for root in self.roots)

    def checked(self, value: str | Path) -> Path:
        path = volume_path(value)
        # Check lexical containment before resolving anything from user input.
        if not self.contains(path):
            raise DirectoryAccessDenied("目录未授权给拾帧，或授权已撤销")
        if any(part.is_symlink() for part in (path, *path.parents)) or path.resolve() != path:
            raise DirectoryAccessDenied("拾帧仅访问授权目录中的实际路径，无法使用符号链接")
        return path

    def require(self, value: str | Path, permission: Access = "readable", *, create: bool = False) -> Path:
        path = self.checked(value)
        target = path
        if create:
            while not target.exists() and self.contains(target.parent):
                target = target.parent
        if not target.exists() or (target != path and not target.is_dir()):
            raise DirectoryAccessDenied("路径不存在，或应用账号无法访问")
        acl = user_acl(self.uid, [str(target)])
        if not acl[str(target)][permission]:
            raise DirectoryAccessDenied({
                "readable": "当前 NAS 账号没有读取权限",
                "writable": "当前 NAS 账号没有写入权限",
                "deletable": "当前 NAS 账号没有移走或删除文件的权限",
            }[permission])
        os_target = target.parent if permission == "deletable" else target
        mode = _OS_ACCESS[permission]
        if os_target.is_dir():
            mode |= os.X_OK
        if not os.access(os_target, mode):
            raise DirectoryAccessDenied("拾帧应用账号的目录权限不足，请在飞牛应用设置中检查授权")
        return path

    def require_many(self, paths: list[Path], permission: Access) -> None:
        candidates = [self.checked(path) for path in paths]
        acl = user_acl(self.uid, [str(path) for path in candidates])
        for path in candidates:
            if not acl[str(path)][permission]:
                raise DirectoryAccessDenied("当前 NAS 账号缺少回收站文件操作权限")

    def readable(self, paths: list[Path]) -> list[Path]:
        candidates = []
        for path in paths:
            try:
                self.checked(path)
            except (DirectoryAccessDenied, OSError):
                continue
            if os.access(path, os.R_OK | (os.X_OK if path.is_dir() else 0)):
                candidates.append(path)
        acl = user_acl(self.uid, [str(path) for path in candidates])
        return [path for path in candidates if acl[str(path)]["readable"]]


def check_folders(source_dir: str, archive_dir: str, trash_dir: str) -> dict:
    access = StoreAccess()
    issues = []

    def check(field: str, label: str, raw: str, *, required: bool = False, create: bool = False) -> None:
        try:
            if not raw:
                if required:
                    raise DirectoryAccessDenied("请选择一个已授权目录")
                return
            directory = access.require(raw, "writable", create=create)
            if directory.exists():
                if not directory.is_dir():
                    raise DirectoryAccessDenied("请选择文件夹")
                access.require(directory)
            if field == "source_dir":
                cache = access.require(directory / ".shizhen", "writable", create=True)
                if cache.exists() and not cache.is_dir():
                    raise DirectoryAccessDenied(".shizhen 必须是可写的目录")
        except DirectoryAccessDenied as exc:
            issues.append({"field": field, "message": f"{label}：{exc}"})

    check("source_dir", "源目录", source_dir, required=True)
    check("archive_dir", "归档目录", archive_dir)
    if trash_dir:
        trash = trash_dir
    elif archive_dir:
        trash = str(Path(archive_dir) / "_trash")
    elif source_dir:
        trash = str(Path(source_dir) / ".shizhen" / "_trash")
    else:
        trash = ""
    check("trash_dir", "应用回收站", trash, create=True)
    return {"ok": not issues, "issues": issues}
