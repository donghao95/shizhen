"""Trash bin: date buckets, restore index, parked assets, undo action stack."""
from __future__ import annotations

import csv
import io
import json
import logging
import os
import shutil
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from ..config import atomic_write_text, trash_claim
from ..models import AppSettings, VideoEntry
from .cache_gc import is_video_id
from .cache_paths import CachePaths
from .fsutil import move_path_safely, move_to_unique_target
from .ledger import ManifestLedger
from .media_pipeline import delete_live_files
from .videos import stable_id


class ActionStack:
    """Durable undo records (actions.json) inside the trash root."""

    def __init__(self, *, lock: threading.RLock, trash_root: Callable[[], Path], log) -> None:
        self._lock = lock
        self._trash_root = trash_root
        self._log = log

    def _path(self) -> Path:
        return self._trash_root() / "actions.json"

    def load(self) -> list[dict]:
        path = self._path()
        if not path.is_file():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict)]

    def save(self, actions: list[dict]) -> None:
        try:
            path = self._path()
            atomic_write_text(path, json.dumps(actions[-200:], ensure_ascii=False, indent=2))
        except OSError as exc:
            self._log(logging.WARNING, f"failed to save action stack: {exc}", recent=True)

    def _save_required(self, actions: list[dict]) -> None:
        """Undo must not move a file unless its reservation is durable."""
        atomic_write_text(self._path(), json.dumps(actions[-200:], ensure_ascii=False, indent=2))

    def reserve_latest(self, operation_id: str | None = None) -> dict | None:
        with self._lock:
            actions = self.load()
            if not actions:
                if operation_id:
                    raise RuntimeError("operation is no longer the latest undoable action")
                return None
            last = actions[-1]
            if operation_id and last.get("operation_id") != operation_id:
                raise RuntimeError("operation is no longer the latest undoable action")
            if last.get("undo_state") == "running":
                raise RuntimeError("undo already in progress; inspect the file before retrying")
            actions[-1] = {**last, "undo_state": "running"}
            self._save_required(actions)
            return actions[-1]

    def release_latest(self, action: dict) -> None:
        with self._lock:
            actions = self.load()
            index = self._reserved_index(actions, action)
            actions[index] = {
                key: value for key, value in actions[index].items()
                if key not in {"undo_state", "undo_target", "undo_placeholder"}
            }
            self._save_required(actions)

    def finish_latest(self, action: dict) -> None:
        with self._lock:
            actions = self.load()
            index = self._reserved_index(actions, action)
            self._save_required(actions[:index] + actions[index + 1:])

    def set_undo_target(self, action: dict, target: Path) -> None:
        with self._lock:
            actions = self.load()
            index = self._reserved_index(actions, action)
            stat = target.stat()
            actions[index] = {
                **actions[index], "undo_target": str(target),
                "undo_placeholder": {"dev": stat.st_dev, "ino": stat.st_ino},
            }
            self._save_required(actions)

    @staticmethod
    def _reserved_index(actions: list[dict], action: dict) -> int:
        for index, item in enumerate(actions):
            if item.get("undo_state") == "running" and (
                item.get("operation_id") == action.get("operation_id")
                and item.get("dest_path") == action.get("dest_path")
                and item.get("ts") == action.get("ts")
            ):
                return index
        raise RuntimeError("undo reservation was changed")

    def push(self, payload: dict) -> None:
        # Delete/archive moves run outside the service lock, but the action
        # stack is shared durable state.  Serialize read/append/write so two
        # rapid clicks cannot overwrite each other's undo record.
        with self._lock:
            actions = self.load()
            actions.append(payload)
            self.save(actions)

    def pop(self) -> dict | None:
        with self._lock:
            actions = self.load()
            if not actions:
                return None
            last = actions.pop()
            self.save(actions)
            return last

    def repush(self, action: dict) -> None:
        """失败则把动作放回栈顶，便于重试。"""
        with self._lock:
            self.save(self.load() + [action])

    def clear(self) -> None:
        with self._lock:
            self.save([])

    def has_reservation(self) -> bool:
        with self._lock:
            return any(item.get("undo_state") == "running" for item in self.load())

    def prune_for_video(self, video_id: str | None, name: str | None = None) -> None:
        if not video_id and not name:
            return
        # 读-改-写整段持锁，与 push/pop/repush 一致（P1-2）
        with self._lock:
            actions = self.load()
            kept = [
                item
                for item in actions
                if item.get("undo_state") == "running" or not (
                    (video_id and item.get("video_id") == video_id)
                    or (name and item.get("name") == name)
                )
            ]
            if len(kept) != len(actions):
                self.save(kept)

    def keep_ids(self) -> set[str]:
        ids: set[str] = set()
        for item in self.load():
            vid = item.get("video_id")
            if vid:
                ids.add(str(vid))
        return ids


def normalize_trash_meta(value: object) -> dict:
    if isinstance(value, dict):
        return {
            "original": str(value.get("original") or ""),
            "ts": str(value.get("ts") or ""),
            "video_id": value.get("video_id") or None,
        }
    return {"original": str(value or ""), "ts": "", "video_id": None}


def is_date_dir(name: str) -> bool:
    try:
        datetime.strptime(name, "%Y-%m-%d")
        return True
    except ValueError:
        return False


class TrashBin:
    """Deterministic trash: date buckets + restore index + parked assets."""

    def __init__(
        self,
        *,
        lock: threading.RLock,
        settings_provider: Callable[[], AppSettings],
        cache_paths: CachePaths,
        ledger: ManifestLedger,
        log,
        before_restore: Callable[[Path, Path], None] | None = None,
        readable_paths: Callable[[list[Path]], list[Path]] | None = None,
        before_purge: Callable[[Path], None] | None = None,
    ) -> None:
        self._lock = lock
        self._settings = settings_provider
        self._paths = cache_paths
        self._ledger = ledger
        self._log = log
        self._before_restore = before_restore
        self._readable_paths = readable_paths
        self._before_purge = before_purge
        self.actions = ActionStack(lock=lock, trash_root=self.root, log=log)

    # ---- root / index ----

    def root(self, *, check_marker: bool = True) -> Path:
        """回收站根目录：优先显式配置，其次归档目录下的 _trash，最后源目录下的缓存目录。"""
        settings = self._settings()
        if settings.trash_dir:
            root = Path(settings.trash_dir)
            if any(path.is_symlink() for path in (root, *root.parents)):
                raise RuntimeError("回收站路径包含符号链接")
            if check_marker and settings._trash_claim and trash_claim(root) != settings._trash_claim:
                raise RuntimeError("回收站专用标志缺失或已改变，请核对挂载目录")
            return root
        if settings.archive_dir:
            return Path(settings.archive_dir) / "_trash"
        if settings.source_dir:
            return Path(settings.source_dir) / ".shizhen" / "_trash"
        raise RuntimeError("trash directory is not configured and cannot be derived")

    def index_path(self) -> Path:
        return self.root() / "restore-index.tsv"

    def load_index(self) -> dict[str, dict[str, dict]]:
        """读 restore-index.tsv，返回 {日期: {文件名: {original, ts, video_id}}}。

        索引只用于「能否恢复 / 撤销最近」，缺失不影响删除。
        历史上同一目标文件可能被记录多次，取最后一条。
        """
        index: dict[str, dict[str, dict]] = {}
        try:
            path = self.index_path()
        except RuntimeError:
            return index
        if path.is_symlink() or not path.is_file():
            return index
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return index
        for parts in csv.reader(io.StringIO(text), delimiter="\t"):
            if len(parts) not in {3, 4}:
                continue
            ts = parts[0].strip()
            original, target = parts[1], parts[2]
            video_id = parts[3].strip() if len(parts) > 3 else ""
            target_path = Path(target)
            # 现路径形如 <root>/<YYYY-MM-DD>/<name>
            if len(target_path.parts) < 2:
                continue
            date = target_path.parent.name
            index.setdefault(date, {})[target_path.name] = {
                "original": original,
                "ts": ts,
                "video_id": video_id or None,
            }
        return index

    def write_index(self, index: dict[str, dict[str, dict]]) -> None:
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer, delimiter="\t", lineterminator="\n")
        for date in sorted(index):
            for name in sorted(index[date]):
                meta = normalize_trash_meta(index[date][name])
                target = self.root() / date / name
                writer.writerow([meta["ts"], meta["original"], str(target), meta.get("video_id") or ""])
        try:
            atomic_write_text(
                self.index_path(),
                buffer.getvalue(),
            )
        except OSError as exc:
            self._log(logging.WARNING, f"failed to rewrite trash index: {exc}", recent=True)

    def remove_index_entry(self, trashed_path: Path) -> None:
        try:
            date = trashed_path.parent.name
            name = trashed_path.name
        except Exception:
            self._log(logging.DEBUG, "remove_index_entry: unparseable path, skip")
            return
        if not is_date_dir(date):
            return
        # 读-改-写必须整段持锁：与 move_to_trash 的追加并发时，
        # 「按旧快照整写」会把新追加的恢复记录抹掉（该项从此不可恢复）
        with self._lock:
            index = self.load_index()
            date_index = index.get(date, {})
            if name in date_index:
                date_index.pop(name, None)
                if date_index:
                    index[date] = date_index
                else:
                    index.pop(date, None)
                self.write_index(index)

    # ---- moving in/out ----

    def move_to_trash(self, path: Path, video_id: str | None = None) -> Path:
        """把文件搬进回收站目录，并在 restore-index.tsv 记录原路径以便恢复。

        不使用 send2trash：它依赖各平台的回收站约定，在 Linux / NAS 卷上
        行为不确定（可能抛异常或静默失败）。这里改成确定性的目录搬移，
        可追溯、可回滚，两个平台表现一致。
        """
        now = datetime.now()
        target_dir = self.root() / now.strftime("%Y-%m-%d")
        if target_dir.is_symlink():
            raise RuntimeError("回收站日期目录不能是符号链接")
        target_dir.mkdir(parents=True, exist_ok=True)
        # 原子占名：并发同名删除不会双双选中同一名字后互相覆盖
        target = move_to_unique_target(path, target_dir / path.name)

        try:
            index_path = self.root() / "restore-index.tsv"
            if index_path.is_symlink():
                raise OSError("回收站索引不能是符号链接")
            # 追加也要持锁：并发「整写」（restore/purge/remove_index_entry）
            # 基于旧快照，任何一处不加锁都会丢掉对方刚写的那行
            with self._lock:
                with index_path.open("a", encoding="utf-8", newline="") as handle:
                    # ts 用于「撤销最近删除」；video_id 用于清除时清理截图缓存
                    csv.writer(handle, delimiter="\t", lineterminator="\n").writerow(
                        [now.isoformat(), str(path), str(target), video_id or ""]
                    )
                    handle.flush()
                    os.fsync(handle.fileno())
        except OSError as exc:
            self._log(logging.WARNING, f"failed to append trash index: {exc}", recent=True)
        return target

    # ---- listing / stats ----

    def date_dirs(self) -> list[Path]:
        try:
            root = self.root()
        except RuntimeError:
            return []
        if not root.is_dir():
            return []
        paths = [entry for entry in root.iterdir()
                 if not entry.is_symlink() and is_date_dir(entry.name) and entry.is_dir()]
        if self._readable_paths:
            paths = self._readable_paths(paths)
        return sorted(paths, key=lambda p: p.name, reverse=True)

    def _dir_stats(self, directory: Path) -> tuple[int, int]:
        # 回收站按日目录是扁平的（只有文件），iterdir 即可，避免 rglob 大目录
        count = 0
        total = 0
        try:
            children = list(directory.iterdir())
            if self._readable_paths:
                children = self._readable_paths(children)
        except OSError:
            return 0, 0
        for item in children:
            try:
                if item.is_file():
                    count += 1
                    total += item.stat().st_size
            except OSError:
                continue
        return count, total

    def summary(self) -> dict:
        try:
            root = self.root()
        except RuntimeError:
            return {"root": "", "total_files": 0, "total_bytes": 0,
                    "retention_days": int(self._settings().trash_retention_days), "dates": []}
        dates = []
        total_files = 0
        total_bytes = 0
        for directory in self.date_dirs():
            count, size = self._dir_stats(directory)
            dates.append({"date": directory.name, "file_count": count, "total_bytes": size})
            total_files += count
            total_bytes += size
        return {
            "root": str(root),
            "total_files": total_files,
            "total_bytes": total_bytes,
            "retention_days": int(self._settings().trash_retention_days),
            "dates": dates,
        }

    def date_detail(self, date: str) -> dict:
        if not is_date_dir(date):
            raise RuntimeError("invalid date")
        directory = self.root() / date
        index = self.load_index().get(date, {})
        entries = []
        total_files = 0
        total_bytes = 0
        if self._readable_paths and directory.exists() and not self._readable_paths([directory]):
            raise PermissionError("当前账号无法读取回收站日期目录")
        if directory.is_dir() and not directory.is_symlink():
            paths = sorted(p for p in directory.iterdir() if not p.is_symlink() and p.is_file())
            if self._readable_paths:
                paths = self._readable_paths(paths)
            for item in paths:
                if not item.is_file():
                    continue
                try:
                    size = item.stat().st_size
                except OSError:
                    size = 0
                rel = str(item.relative_to(directory))
                meta = normalize_trash_meta(index.get(rel))
                original = meta["original"] or None
                entries.append({
                    "name": rel,
                    "size_bytes": size,
                    "trashed_path": str(item),
                    "original_path": original,
                    "trashed_at": meta["ts"] or None,
                    "restorable": bool(original),
                })
                total_files += 1
                total_bytes += size
        return {"date": date, "total_files": total_files, "total_bytes": total_bytes, "entries": entries}

    # ---- purge ----

    def purge(self, scope: str, cleanup_assets: Callable[[str], None]) -> dict:
        """永久清除回收站内容。

        scope: "all" 全部 | "expired" 仅超过保留期 | "YYYY-MM-DD" 指定日期
        cleanup_assets: 按 video_id 释放截图/字幕缓存（含 park 到 _assets 的归档截图）
        """
        if self.actions.has_reservation():
            raise RuntimeError("undo in progress; trash purge is temporarily unavailable")
        try:
            root = self.root()
        except RuntimeError:
            raise RuntimeError("trash directory is not configured") from None
        if not root.is_dir():
            return {"scope": scope, "removed_files": 0, "removed_dirs": 0, "freed_bytes": 0}

        if scope == "all":
            targets = self.date_dirs()
        elif scope == "expired":
            keep_days = max(1, int(self._settings().trash_retention_days))
            cutoff = (datetime.now() - timedelta(days=keep_days)).date()
            targets = [
                d for d in self.date_dirs()
                if datetime.strptime(d.name, "%Y-%m-%d").date() < cutoff
            ]
        elif is_date_dir(scope):
            target = root / scope
            if target.is_symlink() or not target.is_dir():
                raise RuntimeError(f"trash date not found: {scope}")
            targets = [target]
        else:
            raise RuntimeError(f"invalid scope: {scope}")

        removed_files = 0
        freed_bytes = 0
        removed_dirs = 0
        removed_dates: list[str] = []
        index = self.load_index()
        if self._before_purge:
            assets_root = self.assets_root()
            for directory in targets:
                self._before_purge(directory)
            if assets_root.exists() or assets_root.is_symlink():
                self._before_purge(assets_root)
        for directory in targets:
            date = directory.name
            # 清除时按 video_id 释放截图/字幕缓存（含 park 到 _assets 的归档截图）
            for meta in index.get(date, {}).values():
                video_id = normalize_trash_meta(meta).get("video_id")
                if video_id:
                    cleanup_assets(str(video_id))
            count, size = self._dir_stats(directory)
            try:
                shutil.rmtree(directory)
            except OSError as exc:
                self._log(logging.WARNING, f"failed to purge trash dir {directory}: {exc}", recent=True)
                continue
            removed_files += count
            freed_bytes += size
            removed_dirs += 1
            removed_dates.append(date)

        # 不能按purge开始时的快照整写索引：清除期间并发删除会追加新行，
        # 整写会把它们抹掉。改为在锁内按「当前文件」移除已清除的日期。
        if removed_dates:
            with self._lock:
                fresh = self.load_index()
                for date in removed_dates:
                    fresh.pop(date, None)
                self.write_index(fresh)

        # 清空回收站时：连同 _assets 与动作栈一并丢弃
        if scope == "all":
            assets_root = self.assets_root()
            if assets_root.is_dir():
                shutil.rmtree(assets_root, ignore_errors=True)
            self.actions.clear()
        else:
            # 过期/按日期清除后，丢掉对应 video_id 的 park 资源。
            # 重新读当前索引：purge 期间并发新增的条目不算孤儿
            self.prune_orphan_assets(self.load_index())
        if removed_files:
            self._log(
                logging.INFO,
                f"trash purged: scope={scope} files={removed_files} freed={freed_bytes}",
                recent=True,
            )
        return {
            "scope": scope,
            "removed_files": removed_files,
            "removed_dirs": removed_dirs,
            "freed_bytes": freed_bytes,
        }

    # ---- parked assets ----

    def assets_root(self) -> Path:
        return self.root() / "_assets"

    def assets_dir(self, video_id: str) -> Path:
        return self.assets_root() / video_id

    def park_assets(self, video: VideoEntry) -> None:
        """把截图/字幕/播放缓存挪到回收站 _assets/{video_id}，便于撤销与清除。"""
        if not video.video_id:
            return
        dest = self.assets_dir(video.video_id)
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        dest.mkdir(parents=True, exist_ok=True)

        cache_root = self._paths.cache_root()
        if cache_root is None:
            return

        preview = self._paths.preview_dir(video.video_id)
        if preview.is_dir():
            delete_live_files(preview)
            move_path_safely(preview, dest / "previews")
        subtitle = self._paths.subtitle_dir(video.video_id)
        if subtitle.is_dir():
            move_path_safely(subtitle, dest / "subtitles")
        playback = self._paths.playback_file(video.video_id)
        if playback.is_file():
            move_path_safely(playback, dest / "playback.mp4")

        entry = self._ledger.entries.get(video.video_id)
        if entry is not None:
            # 原字幕若已 promote 到归档则清空；否则随 park 移走
            if entry.original_subtitle and not Path(entry.original_subtitle).exists():
                entry.original_subtitle = None
            entry.translated_subtitle = None
            self._ledger.save()

    def unpark_assets(self, video_id: str, *, target_id: str | None = None) -> None:
        """把 _assets/{video_id} 挪回 .shizhen 缓存目录。"""
        if not video_id:
            return
        target_id = target_id or video_id
        src = self.assets_dir(video_id)
        if not src.is_dir():
            return
        cache_root = self._paths.cache_root()
        if cache_root is None:
            return
        (cache_root / "previews").mkdir(parents=True, exist_ok=True)
        (cache_root / "subtitles").mkdir(parents=True, exist_ok=True)
        (cache_root / "playback").mkdir(parents=True, exist_ok=True)

        prev = src / "previews"
        if prev.is_dir():
            target = self._paths.preview_dir(target_id)
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            move_path_safely(prev, target)
        sub = src / "subtitles"
        if sub.is_dir():
            target = self._paths.subtitle_dir(target_id)
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            move_path_safely(sub, target)
        play = src / "playback.mp4"
        if play.is_file():
            target = self._paths.playback_file(target_id)
            if target.exists():
                target.unlink()
            move_path_safely(play, target)

        try:
            if src.is_dir() and not any(src.iterdir()):
                src.rmdir()
        except OSError:
            pass

    def prune_orphan_assets(self, index: dict[str, dict[str, dict]]) -> None:
        keep_ids: set[str] = set()
        for date_entries in index.values():
            for meta in date_entries.values():
                vid = normalize_trash_meta(meta).get("video_id")
                if vid:
                    keep_ids.add(str(vid))
        keep_ids |= self.actions.keep_ids()
        assets_root = self.assets_root()
        if not assets_root.is_dir():
            return
        for child in assets_root.iterdir():
            # 只清形如 video_id 的目录：手动放进来的其他东西不碰
            if child.is_dir() and child.name not in keep_ids and is_video_id(child.name):
                shutil.rmtree(child, ignore_errors=True)

    # ---- find helpers ----

    def find_target_for_operation(self, video_id: str, source: Path | None) -> Path | None:
        """Locate the trashed file for a journal recovery lookup."""
        if not video_id:
            return None
        try:
            index = self.load_index()
            root = self.root()
        except Exception:
            return None
        for date, entries in index.items():
            for name, raw_meta in entries.items():
                meta = normalize_trash_meta(raw_meta)
                if meta.get("video_id") != video_id:
                    continue
                original = str(meta.get("original") or "")
                if source and original and Path(original) != source:
                    continue
                target = root / date / name
                if target.is_file():
                    return target
        return None

    # ---- restore ----

    def restore(
        self,
        date: str,
        names: list[str] | None = None,
        *,
        on_restored: Callable[[Path, str | None], None] | None = None,
    ) -> dict:
        """把回收站里的文件搬回原路径。

        names=None 恢复该日期下全部文件；names=[] 显式空选择什么都不恢复
        （此前 [] 会被当成「全部」，一次误调用就能把整个日期目录搬走）。原路径父目录不存在会自动创建；
        原位置已有同名文件用「文件名 (n).扩展名」避让，绝不覆盖。
        on_restored(target, video_id) 在每条成功搬移后回调（service 用它恢复条目状态）。
        """
        if not is_date_dir(date):
            raise RuntimeError("invalid date")
        directory = self.root() / date
        if directory.is_symlink() or not directory.is_dir():
            raise RuntimeError(f"trash date not found: {date}")
        if self._readable_paths and not self._readable_paths([directory]):
            raise PermissionError("当前账号无法读取回收站日期目录")

        index = self.load_index()
        date_index = index.get(date, {})
        wanted = set(names) if names is not None else None
        items: list[dict] = []
        restored = 0
        failed = 0

        candidates = sorted(directory.iterdir() if self._before_restore else directory.rglob("*"))
        for item in candidates:
            if item.is_symlink() or not item.is_file():
                continue
            rel = str(item.relative_to(directory))
            if wanted is not None and rel not in wanted:
                continue
            meta = normalize_trash_meta(date_index.get(rel))
            original = meta["original"]
            if not original:
                items.append({"name": rel, "ok": False, "restored_to": None,
                              "error": "无原始路径记录，无法恢复"})
                failed += 1
                continue
            try:
                if self._before_restore:
                    self._before_restore(item, Path(original))
                target = move_to_unique_target(item, Path(original))
                items.append({"name": rel, "ok": True, "restored_to": str(target), "error": None})
                restored += 1
                # 逐条在锁内移除索引行：restore 与并发删除（追加索引行）交错时，
                # 「开头读快照、结尾整写」会把并发追加的新恢复记录抹掉
                self.remove_index_entry(item)
                video_id = meta.get("video_id")
                if video_id:
                    restored_id = stable_id(target, source_dir=self._settings().source_dir)
                    self.unpark_assets(str(video_id), target_id=restored_id)
                    self.actions.prune_for_video(str(video_id), rel)
                else:
                    self.actions.prune_for_video(None, Path(rel).name)
                if on_restored is not None:
                    on_restored(target, str(meta.get("video_id") or "") or None)
            except OSError as exc:
                items.append({"name": rel, "ok": False, "restored_to": None, "error": str(exc)})
                failed += 1

        # 目录空了就清掉
        try:
            if not self._before_restore and not any(directory.iterdir()):
                directory.rmdir()
        except OSError:
            pass

        return {
            "date": date,
            "requested": len(names) if names else restored + failed,
            "restored_files": restored,
            "failed_files": failed,
            "items": items,
        }

    def find_latest_trashed(self) -> tuple[str, str] | None:
        """Return (date, rel_name) of the most recently trashed file."""
        index = self.load_index()
        latest: tuple[float, str, str] | None = None  # sort_key, date, rel

        for date, entries in index.items():
            directory = self.root() / date
            if not directory.is_dir():
                continue
            for name, raw_meta in entries.items():
                item = directory / name
                if not item.is_file():
                    continue
                meta = normalize_trash_meta(raw_meta)
                sort_key = 0.0
                if meta["ts"]:
                    try:
                        sort_key = datetime.fromisoformat(meta["ts"]).timestamp()
                    except ValueError:
                        sort_key = 0.0
                if sort_key <= 0:
                    try:
                        sort_key = item.stat().st_mtime
                    except OSError:
                        continue
                if latest is None or sort_key > latest[0]:
                    latest = (sort_key, date, name)

        # 索引缺失时退回：按回收站文件 mtime（弱保证）。
        # 只扫到「第一个非空的最新日期目录」为止——目录名即日期，最新的删除
        # 一定落在最新的非空目录里；全量 rglob 在大回收站上是分钟级。
        if latest is None:
            for directory in self.date_dirs():
                newest: tuple[float, str] | None = None  # mtime, rel
                for item in directory.rglob("*"):
                    if not item.is_file():
                        continue
                    try:
                        mtime = item.stat().st_mtime
                    except OSError:
                        continue
                    if newest is None or mtime > newest[0]:
                        newest = (mtime, str(item.relative_to(directory)))
                if newest is not None:
                    latest = (newest[0], directory.name, newest[1])
                    break
        if latest is None:
            return None
        return latest[1], latest[2]
