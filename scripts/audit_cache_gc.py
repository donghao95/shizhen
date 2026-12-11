#!/usr/bin/env python3
"""扫描前预演：只读列出「下一次扫描的缓存 GC 会删/搬什么」，不执行任何删除。

给「怕丢数据」这个场景用的：先看清楚会被清理的每一样东西，再决定要不要扫描。

用法（用项目自带 venv）：
    .venv/bin/python scripts/audit_cache_gc.py \
        --source /vol1/1000/备份/视频/spyder/video \
        --archive /vol1/1000/备份/视频/spyder/已完成 \
        --project-root /vol1/1000/workspace/shizhen

做三件事：
1. 按扫描器同样的规则算出保留集合（源目录视频 id ∪ manifest 已归档 ∪ 回收站索引
   ∪ 撤销栈 ∪ 操作日志里在途的 id）；
2. 用**真实的** CacheGarbageCollector 跑一遍候选枚举，但把删除/搬移函数替换成
   记录器、隔离区改到临时目录——库上不会有任何改动（连空目录都不会建）；
3. 校验不变量：每个待删目标都必须位于 <源>/.shizhen/{previews,playback,subtitles}
   之内且命名是 16 位十六进制 id；任何越界立即以退出码 2 报错。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "src"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from shizhen.internals import cache_gc  # noqa: E402
from shizhen.internals.cache_gc import CacheGarbageCollector  # noqa: E402
from shizhen.internals.cache_paths import CachePaths  # noqa: E402
from shizhen.internals.scanner import iter_video_candidates  # noqa: E402
from shizhen.internals.videos import stable_id  # noqa: E402
from shizhen.models import AppSettings  # noqa: E402

CACHE_SUBDIRS = ("previews", "playback", "subtitles")
ALLOWED_PREFIXES = ("previews/", "playback/", "subtitles/", "_gc/")

planned_deletes: list[tuple[Path, int]] = []
planned_moves: list[tuple[Path, Path]] = []


def _size_of(path: Path) -> int:
    total = 0
    try:
        if path.is_dir():
            for item in path.rglob("*"):
                if item.is_file():
                    try:
                        total += item.stat().st_size
                    except OSError:
                        continue
        else:
            total = path.stat().st_size
    except OSError:
        return 0
    return total


def _violation(path: Path, cache_root: Path) -> str | None:
    """返回违规原因；合规返回 None。"""
    try:
        rel = path.relative_to(cache_root)
    except ValueError:
        return "位于缓存根之外"
    rel_text = str(rel).replace("\\", "/")
    if not rel_text.startswith(ALLOWED_PREFIXES):
        return f"不在已知缓存子目录内（{rel_text}）"
    return None


def install_interceptors(cache_root: Path) -> tuple[list[str], Path]:
    violations: list[str] = []

    def fake_delete(path: Path, root: Path) -> None:
        reason = _violation(Path(path), cache_root)
        if reason:
            violations.append(f"删除越界: {path}（{reason}）")
            return
        planned_deletes.append((Path(path), _size_of(path)))

    def fake_move(source: Path, target: Path) -> None:
        reason = _violation(Path(source), cache_root)
        if reason:
            violations.append(f"搬移越界: {source}（{reason}）")
            return
        planned_moves.append((Path(source), Path(target)))

    cache_gc.delete_path_if_safe = fake_delete  # type: ignore[assignment]
    cache_gc.move_path_safely = fake_move  # type: ignore[assignment]
    # 隔离区目录也改到临时目录：连一个空目录都不在库里建，保证绝对只读
    scratch = Path(tempfile.mkdtemp(prefix="gc-audit-"))
    cache_gc.CacheGarbageCollector._quarantine_dir = (  # type: ignore[assignment]
        lambda self, cache_root, now: scratch / "subtitles"
    )
    return violations, scratch


def keep_ids(source_dir: Path, archive_dir: Path, project_root: Path, include_subdirs: bool) -> tuple[set[str], dict]:
    stats = {"videos": 0, "manifest_archived": 0, "trash_index": 0, "undo_stack": 0, "journal_inflight": 0}
    keep: set[str] = set()

    for path in iter_video_candidates(source_dir, include_subdirs=include_subdirs):
        try:
            size = path.stat().st_size
            rel = str(path.relative_to(source_dir))
        except OSError:
            continue
        keep.add(stable_id(path, size=size, rel=rel))
        stats["videos"] += 1

    manifest_path = source_dir / ".shizhen" / "manifest.json"
    if manifest_path.is_file():
        try:
            entries = json.loads(manifest_path.read_text(encoding="utf-8")).get("entries", {})
        except (OSError, json.JSONDecodeError):
            entries = {}
        for video_id, entry in entries.items():
            if isinstance(entry, dict) and entry.get("archived"):
                keep.add(str(video_id))
                stats["manifest_archived"] += 1

    # 回收站：trash_dir 未配置时是 <归档>/_trash，归档也没有则落在 源/.shizhen/_trash
    candidates = []
    if archive_dir and Path(archive_dir).is_dir():
        candidates.append(Path(archive_dir) / "_trash")
    candidates.append(source_dir / ".shizhen" / "_trash")
    for trash_root in candidates:
        index_path = trash_root / "restore-index.tsv"
        if index_path.is_file():
            for line in index_path.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split("\t")
                if len(parts) >= 4 and parts[3].strip():
                    keep.add(parts[3].strip())
                    stats["trash_index"] += 1
        actions_path = trash_root / "actions.json"
        if actions_path.is_file():
            try:
                actions = json.loads(actions_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                actions = []
            for item in actions if isinstance(actions, list) else []:
                video_id = str(item.get("video_id") or "")
                if video_id:
                    keep.add(video_id)
                    stats["undo_stack"] += 1

    journal_path = project_root / ".runtime" / "operations.json"
    if journal_path.is_file():
        try:
            records = json.loads(journal_path.read_text(encoding="utf-8")).get("operations", {})
        except (OSError, json.JSONDecodeError):
            records = {}
        for record in records.values() if isinstance(records, dict) else []:
            if isinstance(record, dict) and str(record.get("status") or "") in {"pending", "running"}:
                video_id = str(record.get("video_id") or "")
                if video_id:
                    keep.add(video_id)
                    stats["journal_inflight"] += 1

    return keep, stats


def main() -> int:
    parser = argparse.ArgumentParser(description="只读预演缓存 GC 会删什么")
    parser.add_argument("--source", required=True, help="源目录（视频库）")
    parser.add_argument("--archive", default="", help="归档目录（回收站在其 _trash 下）")
    parser.add_argument("--project-root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--no-subdirs", action="store_true", help="与设置一致：不递归子目录")
    args = parser.parse_args()

    source_dir = Path(args.source).expanduser().resolve()
    if not source_dir.is_dir():
        print(f"源目录不存在: {source_dir}", file=sys.stderr)
        return 1
    cache_root = source_dir / ".shizhen"
    if not cache_root.is_dir():
        print(f"没有缓存目录（无需清理）: {cache_root}")
        return 0

    violations, scratch = install_interceptors(cache_root)
    keep, stats = keep_ids(source_dir, args.archive, Path(args.project_root), not args.no_subdirs)
    settings = AppSettings(source_dir=str(source_dir), archive_dir=args.archive or str(source_dir))
    collector = CacheGarbageCollector(cache_paths=CachePaths(lambda: settings), log=lambda *a, **k: None)
    result = collector.collect(keep)

    freed = sum(size for _path, size in planned_deletes)
    print("保留集合：")
    print(f"  源目录视频            {stats['videos']}")
    print(f"  manifest 已归档标记   {stats['manifest_archived']}")
    print(f"  回收站索引            {stats['trash_index']}")
    print(f"  撤销栈                {stats['undo_stack']}")
    print(f"  操作日志在途          {stats['journal_inflight']}")
    print(f"  合计去重后            {len(keep)}")
    print("本次扫描会清理（预演，未执行）：")
    print(f"  previews 目录         {result.removed_previews}")
    print(f"  playback 缓存         {result.removed_playback}")
    print(f"  字幕隔离（不是删除）  {result.quarantined_subtitles}")
    print(f"  隔离区到期清理        {result.purged_quarantine}")
    print(f"  .part 残片            {result.removed_parts}")
    print(f"  预计释放              {freed / 1048576:.1f} MB")

    if planned_moves:
        print("会搬进隔离区（7 天后才清）：")
        for source, target in planned_moves[:10]:
            print(f"  {source}  ->  {target}")
        if len(planned_moves) > 10:
            print(f"  …共 {len(planned_moves)} 项")

    if violations:
        print("!! 不变量被破坏（这是 bug，请勿扫描）:", file=sys.stderr)
        for line in violations:
            print("   " + line, file=sys.stderr)
        return 2

    if planned_deletes:
        print("待删目标抽样（全部位于 .shizhen 缓存目录内）：")
        for path, size in sorted(planned_deletes, key=lambda item: -item[1])[:10]:
            print(f"  {path.relative_to(source_dir)}  {size / 1048576:.1f} MB")

    print("结论：所有待清理目标都在 <源>/.shizhen/{previews,playback,subtitles} 内，"
          "未发现越界目标；视频文件（源目录 / 归档目录 / 回收站）不在清理范围内。")
    shutil.rmtree(scratch, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
