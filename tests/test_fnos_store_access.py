from __future__ import annotations

import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shizhen.api import create_app
from shizhen.internals import store_access
from shizhen.internals.fnos_access import AuthorizationUnavailable


class StoreAccessTests(unittest.TestCase):
    def setUp(self) -> None:
        workspace = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(workspace)
        self.source = self.root / "source"
        self.archive = self.root / "archive"
        self.outside = self.root / "outside"
        for path in (self.source, self.archive, self.outside):
            path.mkdir()
        self.grants = [str(self.source), str(self.archive)]
        self.acl: dict[str, set[str]] = {}
        self.enterContext(patch.object(store_access, "_VOLUME", re.compile(re.escape(self.root.parts[1]))))
        self.enterContext(patch.object(store_access, "shared_folders", side_effect=lambda: self.grants[:]))
        self.enterContext(patch.object(store_access, "user_acl", side_effect=self.get_acl))
        self.enterContext(patch.dict(os.environ, {"SHIZHEN_FNOS_STORE": "1", "SHIZHEN_REQUIRE_GATEWAY": "1",
                                                   "SHIZHEN_ALLOWED_USERID": "1000", "SHIZHEN_PROXY_TOKEN": ""}))
        self.app = create_app(self.root)
        self.service = self.app.state.service
        self.enterContext(patch.object(self.service, "_schedule_media_probe_if_needed"))
        self.addCleanup(self.service.close)
        self.client = TestClient(self.app, headers={"X-Trim-Userid": "1000"})
        self.payload = {"source_dir": str(self.source), "archive_dir": str(self.archive), "trash_dir": ""}

    def get_acl(self, uid, paths):
        self.assertEqual(uid, 1000)
        return {path: {flag: flag not in self.acl.get(path, set())
                       for flag in ("readable", "writable", "deletable")} for path in paths}

    def save(self) -> None:
        result = self.client.post("/api/settings", json={**self.payload, "auto_generate_previews": False})
        self.assertEqual(result.status_code, 200, result.text)

    def scan(self) -> str:
        self.save()
        (self.source / "example.mp4").write_bytes(b"sample")
        self.service.scan_source_dir()
        return self.service.index.current().video_id

    def test_store_mode_strictly_binds_gateway_owner(self) -> None:
        self.assertEqual(self.client.get("/api/state").json()["features"], {"feed": False, "fnos_store": True})
        with patch.dict(os.environ, {"SHIZHEN_PROXY_TOKEN": "fixture", "SHIZHEN_ALLOWED_USERID": ""}):
            self.assertEqual(self.client.get("/api/state", headers={"x-vs-proxy-token": "fixture"}).status_code, 403)

    def test_picker_and_settings_never_escape_grants(self) -> None:
        (self.source / "linked").symlink_to(self.outside, target_is_directory=True)
        (self.source / "private").mkdir()
        self.acl[str(self.source / "private")] = {"readable"}
        roots = self.client.post("/api/pick-folder", json={}).json()["entries"]
        self.assertCountEqual([item["path"] for item in roots], self.grants)
        actual = self.client.post("/api/pick-folder", json={"initial": str(self.source)}).json()
        self.assertEqual(actual["entries"], [])
        self.assertEqual(actual["parent"], "")
        for path in (self.outside, self.source / "linked", self.source / ".." / "outside"):
            self.assertEqual(self.client.post("/api/pick-folder", json={"initial": str(path)}).status_code, 403)
            response = self.client.post("/api/settings", json={**self.payload, "trash_dir": str(path)})
            self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_check_is_read_only_and_acl_errors_fail_closed(self) -> None:
        self.acl[str(self.source)] = {"writable"}
        result = self.client.post("/api/check-folder-permissions", json=self.payload).json()
        self.assertFalse(result["ok"])
        self.assertEqual(result["issues"][0]["field"], "source_dir")
        self.assertEqual(self.service.settings.source_dir, "")
        self.assertEqual(list(self.archive.iterdir()), [])
        with patch.object(store_access, "shared_folders", side_effect=AuthorizationUnavailable):
            self.assertEqual(self.client.post("/api/check-folder-permissions", json=self.payload).status_code, 503)

    def test_scan_and_preview_respect_file_acl_changes(self) -> None:
        hidden = self.source / "private.mp4"
        hidden.write_bytes(b"private")
        self.acl[str(hidden)] = {"readable"}
        video_id = self.scan()
        self.assertEqual(len(self.service.index.videos), 1)
        cache = self.service.cache_paths.preview_dir(video_id)
        cache.mkdir(parents=True)
        (cache / "shot.webp").write_bytes(b"preview")
        self.assertEqual(self.client.get(f"/api/previews/{video_id}/shot.webp").status_code, 200)
        self.acl[str(self.source / "example.mp4")] = {"readable"}
        self.assertEqual(self.client.get("/api/videos/all").json(), [])
        self.assertGreaterEqual(self.client.get(f"/api/previews/{video_id}/shot.webp").status_code, 400)
        self.assertIsNone(self.client.get("/api/state").json()["current_video"])

    def test_restore_after_revocation_preserves_file_and_index(self) -> None:
        video_id = self.scan()
        self.service.delete_current(video_id)
        index = self.service.trash.index_path()
        before = index.read_bytes()
        date = self.service.trash.date_dirs()[0].name
        stored = index.parent / date / "example.mp4"
        self.grants.remove(str(self.source))
        result = self.service.restore_trash(date, ["example.mp4"])
        self.assertEqual(result["failed_files"], 1)
        self.assertIn("授权", result["items"][0]["error"])
        self.assertEqual(index.read_bytes(), before)
        self.assertEqual(stored.read_bytes(), b"sample")
        self.grants.append(str(self.source))
        self.assertEqual(self.service.restore_trash(date, ["example.mp4"])["restored_files"], 1)
        self.assertEqual((self.source / "example.mp4").read_bytes(), b"sample")
        self.assertFalse(stored.exists())

    def test_archive_and_purge_check_affected_files(self) -> None:
        video_id = self.scan()
        source_path = self.source / "example.mp4"
        target = self.archive / "example.mp4"
        target.write_bytes(b"keep")
        self.acl[str(target)] = {"deletable"}
        result = self.client.post("/api/action/archive", json={"video_id": video_id})
        self.assertEqual(result.status_code, 403, result.text)
        self.assertEqual(target.read_bytes(), b"keep")
        self.assertTrue(source_path.exists())
        self.service.delete_current(video_id)
        date = self.service.trash.date_dirs()[0]
        item = date / source_path.name
        self.acl[str(item)] = {"deletable"}
        self.assertEqual(self.client.post("/api/trash/purge", json={"scope": date.name}).status_code, 403)
        self.assertEqual(item.read_bytes(), b"sample")
