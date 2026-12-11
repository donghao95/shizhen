"""会话快照持久化：session.json 落盘 + 启动恢复 + 指纹校验。"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "src"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from shizhen.models import SettingsUpdate
from shizhen.service import ShizhenService


class SessionPersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.source = self.root / "source"
        self.archive = self.root / "archive"
        self.source.mkdir()
        self.archive.mkdir()
        for name in ("a.mp4", "b.mp4", "c.mp4"):
            (self.source / name).write_bytes(b"fake-video")
        self.session_path = self.source / ".shizhen" / "session.json"
        self._services: list[ShizhenService] = []

    def tearDown(self) -> None:
        for service in self._services:
            service.close()
        self.tmpdir.cleanup()

    def _service(self, **settings: object) -> ShizhenService:
        service = ShizhenService(self.root)
        payload = {"source_dir": str(self.source), "archive_dir": str(self.archive)}
        payload.update(settings)
        service.update_settings(SettingsUpdate(**payload))
        self._services.append(service)
        return service

    def _read_session(self) -> dict:
        return json.loads(self.session_path.read_text(encoding="utf-8"))

    def test_scan_writes_snapshot_and_restart_restores_it(self) -> None:
        service = self._service()
        service.scan_source_dir()
        self.assertTrue(self.session_path.is_file(), "扫描后应落盘 session.json")

        payload = self._read_session()
        self.assertEqual([e["rel_path"] for e in payload["entries"]], ["a.mp4", "b.mp4", "c.mp4"])
        self.assertTrue(all(e["status"] == "pending" for e in payload["entries"]))
        self.assertEqual(payload["cursor"], 0)
        self.assertFalse(payload["in_place"])
        service.close()

        restored = self._service()
        state = restored.get_dashboard_state()
        self.assertEqual((state.total_videos, state.pending_videos), (3, 3))
        self.assertEqual(state.current_video.name, "a.mp4", "重启不重扫，直接恢复列表")

    def test_processed_status_survives_restart(self) -> None:
        service = self._service()
        service.scan_source_dir()
        service.delete_current()  # a → deleted
        service.archive_current()  # b → archived
        service.close()

        payload = self._read_session()
        statuses = {e["rel_path"]: e["status"] for e in payload["entries"]}
        self.assertEqual(statuses, {"a.mp4": "deleted", "b.mp4": "archived", "c.mp4": "pending"})
        self.assertEqual(payload["cursor"], 2, "游标停在下一个待审查条目")
        deleted_entry = next(e for e in payload["entries"] if e["rel_path"] == "a.mp4")
        self.assertGreater(deleted_entry["processed_at"], 0)

        restored = self._service()
        state = restored.get_dashboard_state()
        self.assertEqual(state.total_videos, 3)
        self.assertEqual(state.pending_videos, 1)
        self.assertEqual(state.current_video.name, "c.mp4", "恢复后继续审查剩下的条目")
        self.assertEqual(
            {v.path.name: v.status for v in restored.index.videos},
            {"a.mp4": "deleted", "b.mp4": "archived", "c.mp4": "pending"},
        )

    def test_undo_clears_tracking_and_restores_pending(self) -> None:
        service = self._service()
        service.scan_source_dir()
        service.delete_current()
        service.undo_last_action()
        service.close()

        payload = self._read_session()
        entry = next(e for e in payload["entries"] if e["rel_path"] == "a.mp4")
        self.assertEqual(entry["status"], "pending")
        self.assertEqual(entry["last_operation_id"], "")
        self.assertEqual(entry["processed_at"], 0.0)
        self.assertEqual(payload["cursor"], 0, "撤销后游标回到该条目")

    def test_fingerprint_mismatch_ignores_snapshot(self) -> None:
        service = self._service()
        service.scan_source_dir()
        service.close()

        # include_subdirs 与快照不一致 → 不恢复，等待手动扫描
        restored = self._service(include_subdirs=False)
        state = restored.get_dashboard_state()
        self.assertEqual(state.total_videos, 0)
        self.assertIsNone(state.current_video)

    def test_in_place_snapshot_rules(self) -> None:
        service = self._service()
        service.scan_source_dir()
        service.archive_current()  # 普通归档
        service.close()

        # 普通快照 + 现在进入原地模式：可以恢复（原地模式不新增隐藏条目）
        in_place = self._service(archive_dir=str(self.source))
        self.assertEqual(in_place.get_dashboard_state().total_videos, 3)

        in_place.scan_source_dir()
        name = in_place.get_dashboard_state().current_video.name
        in_place.archive_current()  # 原地标记 → done
        in_place.close()
        payload = self._read_session()
        self.assertTrue(payload["in_place"])
        self.assertEqual(
            {e["rel_path"]: e["status"] for e in payload["entries"]}[name],
            "done",
        )

        # 原地快照 + 现在离开原地模式：done 失去依据，不恢复
        left = self._service(archive_dir=str(self.archive))
        self.assertEqual(left.get_dashboard_state().total_videos, 0)

    def test_corrupt_or_missing_snapshot_is_safe(self) -> None:
        service = self._service()
        service.scan_source_dir()
        service.close()

        self.session_path.write_text("{ not json", encoding="utf-8")
        restored = self._service()
        self.assertEqual(restored.get_dashboard_state().total_videos, 0)

        restored.scan_source_dir()
        restored.close()
        self.session_path.unlink()
        again = self._service()
        self.assertEqual(again.get_dashboard_state().total_videos, 0)

    def test_snapshot_rejects_paths_outside_source_dir(self) -> None:
        service = self._service()
        service.scan_source_dir()
        service.close()
        payload = self._read_session()
        payload["entries"].append(
            {"video_id": "0123456789abcdef", "rel_path": "../../etc/passwd", "size_bytes": 1, "status": "pending"}
        )
        payload["entries"].append(
            {"video_id": "fedcba9876543210", "rel_path": "/etc/hosts", "size_bytes": 1, "status": "pending"}
        )
        self.session_path.write_text(json.dumps(payload), encoding="utf-8")

        restored = self._service()
        names = [v.path.name for v in restored.index.videos]
        self.assertNotIn("passwd", names)
        self.assertNotIn("hosts", names)
        self.assertEqual(len(names), 3, "越界条目被丢弃，正常条目照常恢复")

    def test_all_processed_snapshot_restores_empty_cursor(self) -> None:
        service = self._service()
        service.scan_source_dir()
        service.delete_current()
        service.delete_current()
        service.delete_current()
        service.close()

        restored = self._service()
        state = restored.get_dashboard_state()
        self.assertEqual(state.total_videos, 3)
        self.assertEqual(state.pending_videos, 0)
        self.assertIsNone(state.current_video)

    def test_crash_mid_move_reconciles_status_on_startup(self) -> None:
        service = self._service()
        service.scan_source_dir()
        video = service.index.current()
        # 手工构造「文件已搬走、日志已记完成、快照状态还没落盘」的崩溃现场
        trashed = service.trash.move_to_trash(video.path, video.video_id)
        service.journal.start("crash-op", "delete", video, service.settings.archive_dir)
        service.journal.finish("crash-op", status="completed", target_path=trashed)
        service.close()  # 落盘的仍是 pending

        payload = self._read_session()
        self.assertEqual({e["rel_path"]: e["status"] for e in payload["entries"]}[video.path.name], "pending")

        restored = self._service()
        self.assertEqual(
            {v.path.name: v.status for v in restored.index.videos}[video.path.name],
            "deleted",
            "启动对账：日志说搬移完成、源文件确实不在 → 补状态",
        )

    def test_reconcile_keeps_pending_when_source_file_is_back(self) -> None:
        service = self._service()
        service.scan_source_dir()
        video = service.index.current()
        name = video.path.name
        trashed = service.trash.move_to_trash(video.path, video.video_id)
        service.journal.start("crash-op", "delete", video, service.settings.archive_dir)
        service.journal.finish("crash-op", status="completed", target_path=trashed)
        # 用户已从回收站恢复（或文件又在源目录里）→ 不该翻成已删除
        shutil.copy2(trashed, self.source / name)
        service.close()

        restored = self._service()
        self.assertEqual({v.path.name: v.status for v in restored.index.videos}[name], "pending")

    def test_reconcile_skips_when_target_is_gone(self) -> None:
        service = self._service()
        service.scan_source_dir()
        video = service.index.current()
        name = video.path.name
        target = self.root / "elsewhere" / name
        target.parent.mkdir()
        video.path.replace(target)  # 外部搬走，不是我们删的
        service.journal.start("crash-op", "delete", video, service.settings.archive_dir)
        service.journal.finish("crash-op", status="completed", target_path=str(self.root / "trash" / name))
        service.close()

        restored = self._service()
        self.assertEqual(
            {v.path.name: v.status for v in restored.index.videos}[name],
            "pending",
            "落点不存在（不是本应用的删除）→ 保持待审查，交给用户/下次扫描",
        )

    def test_save_session_skips_missing_source_dir(self) -> None:
        service = self._service()
        service.scan_source_dir()
        missing = self.root / "gone"
        with mock.patch.object(service, "settings", service.settings.model_copy(update={"source_dir": str(missing)})):
            service._save_session()
        self.assertFalse((missing / ".shizhen").exists(), "源目录不在时不得凭空建出 .shizhen")

    def test_corrupt_snapshot_entries_are_sanitized(self) -> None:
        """手改/损坏的 session.json：能救的条目消毒后恢复，救不了的丢弃，绝不抛错。"""
        service = self._service()
        service.scan_source_dir()
        service.close()
        payload = self._read_session()
        good = payload["entries"][0]
        payload["entries"] = [
            good,
            "not-a-dict",
            {"rel_path": "no-id.mp4"},
            {"video_id": "0123456789abcdef"},  # 缺 rel_path
            {"video_id": "1111111111111111", "rel_path": "b.mp4", "status": "weird", "size_bytes": "x", "processed_at": "y", "last_operation_id": 7},
            {"video_id": "2222222222222222", "rel_path": "c.mp4", "status": "deleted", "size_bytes": None, "processed_at": None},
        ]
        payload["cursor"] = "3"
        self.session_path.write_text(json.dumps(payload), encoding="utf-8")

        restored = self._service()
        by_name = {v.path.name: v for v in restored.index.videos}
        self.assertEqual(sorted(by_name), ["a.mp4", "b.mp4", "c.mp4"], "坏的丢弃、能救的留下")
        self.assertEqual(by_name["b.mp4"].status, "pending", "认不出的状态回落待审查")
        self.assertEqual(by_name["b.mp4"].size_bytes, 0)
        self.assertEqual(by_name["b.mp4"].last_operation_id, "")
        self.assertEqual(by_name["c.mp4"].status, "deleted")
        state = restored.get_dashboard_state()
        self.assertEqual((state.total_videos, state.pending_videos), (3, 2), "损坏条目不影响其余条目")

    def test_settings_change_does_not_create_snapshot_in_unscanned_dir(self) -> None:
        other = self.root / "other"
        other.mkdir()
        service = self._service()
        service.scan_source_dir()
        service.update_settings(SettingsUpdate(source_dir=str(other)))
        self.assertFalse(
            (other / ".shizhen" / "session.json").exists(),
            "切到从未扫描的目录不应凭空写出快照",
        )
        self.assertEqual(service.get_dashboard_state().total_videos, 0)


if __name__ == "__main__":
    unittest.main()
