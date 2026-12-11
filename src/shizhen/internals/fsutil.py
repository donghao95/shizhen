"""Filesystem helpers shared across domain modules."""
from __future__ import annotations

import os
import shutil
import uuid
from collections.abc import Callable
from pathlib import Path

# 空间预检的安全余量：媒体文件搬移按源文件大小预留，余量给目录项/索引/临时文件
MOVE_MARGIN_BYTES = 64 * 1024 * 1024
SMALL_WRITE_MARGIN_BYTES = 32 * 1024 * 1024


def free_bytes(path: Path) -> int | None:
    """目标路径所在卷的剩余字节；拿不到（如挂载点异常）返回 None 表示未知。"""
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def ensure_free_space(target_dir: Path, needed_bytes: int, *, margin_bytes: int = MOVE_MARGIN_BYTES) -> int | None:
    """写入前检查剩余空间，不足时抛错。返回剩余字节数（未知时 None）。

    磁盘 99% 已用是这台 NAS 的常态，预检比写一半失败要好：
    半截文件没有索引记录，既不可恢复也不释放空间。
    """
    free = free_bytes(target_dir)
    if free is None:
        return None
    required = needed_bytes + margin_bytes
    if free < required:
        raise RuntimeError(
            f"insufficient disk space: need at least {required} bytes, only {free} free"
        )
    return free


def _tree_size(path: Path) -> int:
    """文件或目录的字节数（目录递归求和）。"""
    if path.is_dir():
        total = 0
        for child in path.rglob("*"):
            try:
                if child.is_file():
                    total += child.stat().st_size
            except OSError:
                continue
        return total
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _same_device(left: Path, right: Path) -> bool:
    """是否同一文件系统（测试可补丁此函数模拟跨卷）。"""
    try:
        return os.stat(left).st_dev == os.stat(right).st_dev
    except OSError:
        return False


def move_path_safely(source: Path, target: Path) -> None:
    """带空间预检的移动，文件与目录都支持。

    同卷用 os.replace（原子，只改目录项、不消耗新空间）；跨卷先复制到 `.part`
    临时名再原子改名，失败时清理残片——shutil.move 的跨卷路径会在目标卷留下
    无索引的半截文件，既不可恢复、也不计入已释放空间。
    """
    if _same_device(source, target.parent):
        # 同卷 rename 不需要目标卷空闲空间：99% 满的盘上给大文件做
        # 「源大小 + 64MB」预检会把合法删除/归档全部误杀
        os.replace(source, target)
        return
    needed = _tree_size(source)
    ensure_free_space(target.parent, needed)
    part = target.with_name(f"{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.part")
    try:
        if source.is_dir():
            shutil.copytree(source, part)
        else:
            shutil.copy2(source, part)
        os.replace(part, target)
        if source.is_dir():
            shutil.rmtree(source)
        else:
            source.unlink()
    except BaseException:
        # rmtree 对普通文件是静默 no-op（复制失败时 part 是文件），必须分开清理
        if part.is_dir():
            shutil.rmtree(part, ignore_errors=True)
        else:
            part.unlink(missing_ok=True)
        raise


def delete_path_if_safe(path: Path, root: Path) -> None:
    """Delete path only when it resolves inside root (prefix-safe check)."""
    try:
        resolved = path.resolve()
    except FileNotFoundError:
        return
    root_resolved = root.resolve()
    # 前缀字符串比较会把 /vol1/foo 误判为包含 /vol1/foobar
    if not resolved.is_relative_to(root_resolved):
        raise RuntimeError("refused to delete a path outside cache root")
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    elif path.exists():
        path.unlink()


def same_file(left: Path, right: Path) -> bool:
    """判断两个路径是否指向同一文件。

    覆盖两种情况：路径字面相同（归档目录配成了源目录），以及硬链接指向同一 inode。
    必须在任何 unlink 之前调用——否则「先删目标再搬源」会把唯一副本删掉。
    """
    try:
        if left.resolve() == right.resolve():
            return True
    except OSError:
        pass
    try:
        return left.exists() and right.exists() and left.samefile(right)
    except OSError:
        return False


def reserve_target(directory: Path, filename: str, *, is_dir: bool = False) -> Path:
    """原子占名：返回一个「已被自己占住」的避让目标路径。

    「先查 exists 再搬」在并发同名搬移时会双双选中同一个名字，
    os.replace 会静默覆盖——先到者的唯一副本被抹掉。这里用 O_EXCL / mkdir
    原子地占住名字，重名时换「name (n).ext」重试。
    """
    directory.mkdir(parents=True, exist_ok=True)
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    candidate = directory / filename
    index = 1
    while True:
        try:
            if is_dir:
                candidate.mkdir()
            else:
                fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                os.close(fd)
            return candidate
        except FileExistsError:
            candidate = directory / f"{stem} ({index}){suffix}"
            index += 1
            if index > 10000:
                raise RuntimeError(f"cannot find a free name for {filename} in {directory}") from None


def move_to_unique_target(source: Path, target: Path, *, on_reserved: Callable[[Path], None] | None = None) -> Path:
    """并发安全地把 source 搬到 target（重名自动避让），返回最终落点。"""
    reserved = reserve_target(target.parent, target.name, is_dir=source.is_dir())
    try:
        placeholder = reserved.stat()
    except OSError:
        placeholder = None
    try:
        if on_reserved is not None:
            on_reserved(reserved)
        move_path_safely(source, reserved)
    except BaseException:
        # 只在 reserved 仍是我们的占位时才回滚：replace 可能已完成、仅源清理
        # 失败——此时 reserved 是唯一成品，按名字删掉就是数据丢失
        if placeholder is not None:
            try:
                current = reserved.stat()
            except OSError:
                current = None
            still_placeholder = current is not None and (current.st_dev, current.st_ino) == (
                placeholder.st_dev,
                placeholder.st_ino,
            )
            if still_placeholder:
                if reserved.is_dir():
                    shutil.rmtree(reserved, ignore_errors=True)
                else:
                    reserved.unlink(missing_ok=True)
        raise
    return reserved
