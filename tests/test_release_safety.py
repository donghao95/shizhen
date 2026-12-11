"""Release security boundaries, using only synthetic files."""
from __future__ import annotations

import getpass
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fastapi.testclient import TestClient

from shizhen.api import build_asgi_app, create_app
from shizhen.internals.constants import QueueStopRequested
from shizhen.internals.process_runner import ProcessRunner
from shizhen.internals.session_store import SessionStore
from shizhen.models import BulkCleanupRule, SettingsUpdate
from shizhen.providers.command import render_command


class ReleaseSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "sample.mp4").write_bytes(b"synthetic video")
        self.app = create_app(self.root)
        self.service = self.app.state.service
        self.addCleanup(self.service.close)
        self.service.update_settings(SettingsUpdate(
            source_dir=str(self.source), archive_dir=str(self.root / "archive"), auto_generate_previews=False,
        ))
        self.service.scan_source_dir()
        self.probes = patch.object(self.service, "_schedule_media_probe_if_needed")
        self.probes.start()
        self.addCleanup(self.probes.stop)
        self.client = TestClient(self.app)

    def test_cross_site_post_cannot_delete_media(self) -> None:
        for headers in ({"Origin": "https://attacker.example"}, {"Origin": "null"},
                        {"Sec-Fetch-Site": "cross-site"}, {"Origin": "http://testserver:invalid"}):
            with self.subTest(headers=headers):
                response = self.client.post("/api/action/delete", headers=headers)
                self.assertEqual(response.status_code, 403)
                self.assertTrue((self.source / "sample.mp4").is_file())

    def test_same_origin_and_command_line_posts_are_allowed(self) -> None:
        for headers in ({"Origin": "http://testserver"}, {"Origin": "http://testserver:80"}, {}):
            self.assertEqual(self.client.post("/api/nav/next", headers=headers).status_code, 200)
        # 网关终止 TLS 后向 Unix Socket 转发 HTTP，Host 仍为浏览器的 authority。
        self.assertEqual(self.client.post("/api/nav/next", headers={"Host": "nas.example", "Origin": "https://nas.example"}).status_code, 200)
        self.assertEqual(self.client.post("/api/nav/next", headers={"Host": "nas.example", "Origin": "https://nas.example:8443"}).status_code, 403)

    def test_gateway_operations_work_with_app_tunnel_and_stripped_host_port(self) -> None:
        with patch.dict(os.environ, {"SHIZHEN_PROXY_TOKEN": "", "SHIZHEN_REQUIRE_GATEWAY": "1",
                                     "SHIZHEN_ALLOWED_USERID": "1000", "SHIZHEN_GATEWAY_PREFIX": "/app/com.huiyuanwu.shizhen"}), \
             patch("shizhen.api.create_app", return_value=self.app):
            client = TestClient(build_asgi_app())
            for host, origin in (("192.0.2.44", "http://192.0.2.44:5666"),
                                 ("office.app.5ddd.com", "https://office.app.5ddd.com:43137"),
                                 ("nas.internal", "https://127.0.0.1:36613")):
                with self.subTest(host=host, origin=origin):
                    headers = {"Host": host, "Origin": origin, "Sec-Fetch-Site": "same-origin",
                               "X-Trim-Userid": "1000"}
                    for action in ("archive", "delete"):
                        response = client.post(f"/app/com.huiyuanwu.shizhen/api/action/{action}", headers=headers)
                        self.assertEqual(response.status_code, 200, response.text)
                        self.assertFalse((self.source / "sample.mp4").exists())
                        response = client.post("/app/com.huiyuanwu.shizhen/api/trash/undo-latest", headers=headers)
                        self.assertEqual(response.status_code, 200, response.text)
                        self.assertEqual((self.source / "sample.mp4").read_bytes(), b"synthetic video")

    def test_legacy_browser_custom_header_allows_proxy_rewritten_origin(self) -> None:
        headers = {"Host": "nas.internal", "Origin": "http://192.0.2.44:5666"}
        self.assertEqual(self.client.post("/api/action/delete", headers=headers).status_code, 403)
        headers["x-shizhen-request"] = "1"
        response = self.client.post("/api/action/delete", headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse((self.source / "sample.mp4").exists())

    def test_cross_origin_browser_cannot_override_fetch_metadata_with_custom_header(self) -> None:
        for site in ("cross-site", "same-site"):
            for origin in ("https://attacker.example", "http://testserver:8080"):
                with self.subTest(site=site, origin=origin):
                    headers = {"Origin": origin, "Sec-Fetch-Site": site, "x-shizhen-request": "1"}
                    response = self.client.post("/api/action/delete", headers=headers)
                    self.assertEqual(response.status_code, 403)
                    self.assertTrue((self.source / "sample.mp4").is_file())
        self.assertEqual(self.client.post("/api/action/delete", headers={"Sec-Fetch-Site": "same-site"}).status_code, 403)

    def test_browser_origin_still_requires_a_valid_non_opaque_origin(self) -> None:
        for origin in ("null", "http://testserver:invalid", "http://testserver:0", "http://user@testserver",
                       "http:///", "https://nas.example/path", "https://nas.example?query", "https://nas.example#hash"):
            for proof in ({"Sec-Fetch-Site": "same-origin"}, {"x-shizhen-request": "1"}):
                with self.subTest(origin=origin, proof=proof):
                    response = self.client.post("/api/action/delete", headers={"Origin": origin, **proof})
                    self.assertEqual(response.status_code, 403)
                    self.assertTrue((self.source / "sample.mp4").is_file())

    def test_cross_origin_preflight_and_html_form_cannot_delete_media(self) -> None:
        response = self.client.options("/api/action/delete", headers={
            "Origin": "https://attacker.example", "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "x-shizhen-request,content-type",
        })
        self.assertEqual(response.status_code, 405)
        self.assertNotIn("access-control-allow-origin", response.headers)
        for content_type in ("application/x-www-form-urlencoded", "text/plain", "multipart/form-data"):
            response = self.client.post("/api/action/delete", content="", headers={
                "Origin": "https://attacker.example", "Content-Type": content_type,
            })
            self.assertEqual(response.status_code, 403)
            self.assertTrue((self.source / "sample.mp4").is_file())

    def test_same_origin_proof_does_not_bypass_gateway_user_restriction(self) -> None:
        with patch.dict(os.environ, {"SHIZHEN_PROXY_TOKEN": "", "SHIZHEN_REQUIRE_GATEWAY": "1",
                                     "SHIZHEN_ALLOWED_USERID": "1000"}):
            for proof in ({"Sec-Fetch-Site": "same-origin"}, {"x-shizhen-request": "1"}):
                response = self.client.post("/api/action/delete", headers={
                    "Host": "nas.internal", "Origin": "https://office.app.5ddd.com:43137",
                    "X-Trim-Userid": "1001", **proof,
                })
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json()["detail"], "未授权：请求未经过飞牛统一网关")
                self.assertTrue((self.source / "sample.mp4").is_file())

    def test_gateway_rejects_other_nas_users(self) -> None:
        with patch.dict(os.environ, {"SHIZHEN_PROXY_TOKEN": "", "SHIZHEN_REQUIRE_GATEWAY": "1",
                                     "SHIZHEN_ALLOWED_USERID": "1000"}):
            self.assertEqual(self.client.get("/api/state").status_code, 403)
            self.assertEqual(self.client.get("/api/state", headers={"X-Trim-Userid": "1001"}).status_code, 403)
            self.assertEqual(self.client.get("/api/state", headers={"X-Trim-Userid": "1000"}).status_code, 200)

    def test_preview_cache_is_private(self) -> None:
        video_id = self.service.index.current().video_id
        folder = self.service.cache_paths.preview_dir(video_id)
        folder.mkdir(parents=True)
        (folder / "shot.jpg").write_bytes(b"synthetic preview")
        response = self.client.get(f"/api/previews/{video_id}/shot.jpg")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["cache-control"].startswith("private,"))

    def test_session_rejects_cache_path_in_video_id(self) -> None:
        for video_id in ("../outside", "../../elsewhere", "a" * 17, "0123456789abcdeg"):
            self.assertIsNone(SessionStore._clean_entry({"video_id": video_id, "rel_path": "sample.mp4"}))
        self.assertIsNotNone(SessionStore._clean_entry({"video_id": "0123456789abcdef", "rel_path": "sample.mp4"}))

    def test_shell_quote_context_cannot_execute_filename(self) -> None:
        for template in ('cat "prefix {input_video}"', "cat 'prefix {input_video}'", 'cat "\'{input_video}\'"'):
            with self.subTest(template=template), self.assertRaisesRegex(RuntimeError, "quoted text"):
                render_command(template, input_video="$(touch SHOULD_NOT_EXIST)")

    def test_stable_build_does_not_create_feed_workers_or_routes(self) -> None:
        self.assertFalse(self.service.feed_enabled)
        self.assertIsNone(self.service.feed_media)
        self.assertEqual(self.client.get("/api/state").json()["features"], {"feed": False, "fnos_store": False})
        for route in ("feed-manifest", "feed-media", "feed-fragment", "feed-preview"):
            self.assertEqual(self.client.get(f"/api/item/unknown/{route}").status_code, 404)
        self.assertEqual(self.client.post("/api/feed-previews", json={"video_ids": []}).status_code, 404)
        self.assertFalse(any("feed" in route for route in self.app.openapi()["paths"]))
        with self.assertRaisesRegex(RuntimeError, "未启用"):
            self.service.feed_warm_previews([])

    def test_experimental_feed_requires_explicit_opt_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(Path(tmp), enable_feed=True)
            self.addCleanup(app.state.service.close)
            self.assertTrue(app.state.service.feed_enabled)
            self.assertIn("/api/feed-previews", app.openapi()["paths"])

    def test_gateway_mount_shuts_down_inner_service(self) -> None:
        with patch.dict(os.environ, {"SHIZHEN_GATEWAY_PREFIX": "/app/com.huiyuanwu.shizhen"}), \
             patch("shizhen.api.create_app", return_value=self.app), \
             patch.object(self.service, "close", wraps=self.service.close) as close:
            gateway_app = build_asgi_app()
            with TestClient(gateway_app) as client:
                response = client.get("/app/com.huiyuanwu.shizhen", follow_redirects=False)
                self.assertEqual(response.status_code, 200)
                self.assertIn('<base href="/app/com.huiyuanwu.shizhen/">', response.text)
                self.assertEqual(client.post("/app/com.huiyuanwu.shizhen/api/nav/next", headers={"Origin": "http://testserver"}).status_code, 200)
                close.assert_not_called()
            close.assert_called_once()

    def test_trash_index_round_trips_control_characters_in_filenames(self) -> None:
        for name in ('video\tname.mp4', 'video\nname.mp4', 'video"name.mp4'):
            path = self.source / name
            path.write_bytes(b"synthetic media with unusual name")
            self.service.scan_source_dir()
            video = next(video for video in self.service.index.snapshot() if video.path == path)
            self.service.delete_current(video.video_id)
            index = self.service.trash.load_index()
            date = next(iter(index))
            self.assertEqual(index[date][name]["original"], str(path))
            self.service.trash.write_index(index)
            self.assertEqual(self.service.trash.load_index()[date][name]["original"], str(path))
            result = self.service.restore_trash(date, [name])
            self.assertEqual(result["restored_files"], 1)
            self.assertEqual(path.read_bytes(), b"synthetic media with unusual name")

    def test_directory_change_and_purge_rejected_while_delete_is_moving(self) -> None:
        entered, release = threading.Event(), threading.Event()
        original = self.service.trash.move_to_trash

        def moving(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("test move was not released")
            return original(*args, **kwargs)

        with patch.object(self.service.trash, "move_to_trash", side_effect=moving), ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.service.delete_current)
            try:
                self.assertTrue(entered.wait(2))
                for key in ("source_dir", "archive_dir", "trash_dir"):
                    with self.assertRaisesRegex(RuntimeError, "结束处理"):
                        self.service.update_settings(SettingsUpdate(**{key: str(self.root / "different")}))
                with self.assertRaisesRegex(RuntimeError, "暂时不能清理"):
                    self.service.purge_trash()
                self.assertEqual(self.client.post("/api/scan").status_code, 400)
                self.service.update_settings(SettingsUpdate(screenshot_count=6))
                self.assertEqual(self.client.post("/api/nav/next").status_code, 200)
            finally:
                release.set()
            future.result(timeout=3)
        self.assertEqual(self.service._active_file_operations, 0)

    def test_bulk_reserves_before_thread_start_and_deduplicates_ids(self) -> None:
        rule = BulkCleanupRule(enable_size=True, max_size_bytes=1000)
        candidates = self.service.preview_bulk_cleanup(rule, 1, 20).items
        video_id = candidates[0].video_id
        with patch("shizhen.internals.bulk_cleaner.threading.Thread.start"):
            result = self.service.execute_bulk_cleanup(rule, [video_id, video_id], wait=False)
            self.assertEqual(result.requested_count, 1)
            self.assertTrue(self.service.bulk.progress.active)
            with self.assertRaisesRegex(RuntimeError, "批量清理正在进行"):
                self.service.execute_bulk_cleanup(rule, [video_id], wait=False)
            with self.assertRaisesRegex(RuntimeError, "结束处理"):
                self.service.update_settings(SettingsUpdate(source_dir=str(self.root / "different")))
        self.service.bulk.update_progress(active=False)

    def test_preview_symlink_cannot_serve_files_outside_cache(self) -> None:
        video_id = self.service.index.current().video_id
        folder = self.service.cache_paths.preview_dir(video_id)
        folder.mkdir(parents=True)
        private = self.root / "private.txt"
        private.write_text("synthetic private content")
        (folder / "shot.jpg").symlink_to(private)
        response = self.client.get(f"/api/previews/{video_id}/shot.jpg")
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("synthetic private content", response.text)
        (folder / "shot.jpg").unlink()
        folder.rmdir()
        folder.symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "outside cache root"):
            self.service.cache_paths.preview_dir(video_id)

    def test_scanning_skips_linked_media_and_refuses_linked_cache(self) -> None:
        outside = self.root / "outside.mp4"
        outside.write_bytes(b"synthetic outside video")
        (self.source / "linked.mp4").symlink_to(outside)
        self.service.scan_source_dir()
        self.assertNotIn("linked.mp4", [v.path.name for v in self.service.index.snapshot()])
        cache = self.source / ".shizhen"
        shutil.rmtree(cache)
        cache.symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "symbolic link"):
            self.service.scan_source_dir()
        self.assertTrue(outside.is_file())

    def test_file_actions_do_not_race_active_scan(self) -> None:
        self.service.scanner.status.state = "running"
        with self.assertRaisesRegex(RuntimeError, "扫描正在进行"):
            self.service.delete_current()
        self.service.scanner.status.state = "idle"
        self.assertTrue((self.source / "sample.mp4").is_file())

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("bash") and shutil.which("pgrep"), "Linux lifecycle tools required")
    def test_launcher_does_not_stop_another_socket_instance_from_stale_pid(self) -> None:
        appdest = self.root / "appdest"
        appconf = self.root / "appconf"
        appdest.mkdir()
        appconf.mkdir()
        foreign = subprocess.Popen([
            sys.executable, "-c", "import time; time.sleep(20)",
            "shizhen.api:app", "--uds", str(self.root / "other.sock"),
        ])
        self.addCleanup(lambda: foreign.wait(timeout=5))
        self.addCleanup(foreign.terminate)
        pid = self.service.data_dir / "shizhen.pid"
        pid.write_text(str(foreign.pid))
        env = {**os.environ, "TRIM_APPDEST": str(appdest), "TRIM_PKGETC": str(appconf),
               "SHIZHEN_ROOT": str(self.root), "SHIZHEN_RUN_AS": getpass.getuser(),
               "SHIZHEN_DATA_DIR": str(self.service.data_dir)}
        main = Path(__file__).resolve().parents[1] / "packaging/cmd/main"
        result = subprocess.run(["bash", str(main), "stop"], env=env, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertIsNone(foreign.poll(), "a stale PID must not kill an instance using another socket")

    def test_completed_operation_id_cannot_be_rebound(self) -> None:
        first = self.service.index.current().video_id
        (self.source / "second.mp4").write_bytes(b"second synthetic video")
        self.service.scan_source_dir()
        second = next(v.video_id for v in self.service.index.snapshot() if v.path.name == "second.mp4")
        self.service.delete_current(first, "bound-delete")
        with self.assertRaisesRegex(RuntimeError, "another action"):
            self.service.archive_current(second, "bound-delete")
        with self.assertRaisesRegex(RuntimeError, "another video"):
            self.service.delete_current(second, "bound-delete")
        self.assertTrue((self.source / "second.mp4").is_file())
        self.assertEqual(self.service.delete_current(first, "bound-delete").last_operation.status, "completed")

    @unittest.skipUnless(sys.platform == "linux", "POSIX process groups required")
    def test_timeout_and_cancel_terminate_shell_children(self) -> None:
        for cancel in (False, True):
            runner = ProcessRunner(lock=threading.RLock())
            pidfile = self.root / f"child-{cancel}.pid"
            code = f"import os,time;open({str(pidfile)!r},'w').write(str(os.getpid()));time.sleep(20)"
            command = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}; wait"
            with ThreadPoolExecutor(1) as pool:
                future = pool.submit(runner.run, [command], shell=True, timeout=5 if cancel else 0.4)
                deadline = time.monotonic() + 3
                while not pidfile.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(pidfile.exists())
                child = int(pidfile.read_text())
                self.addCleanup(lambda pid=child: self._kill_test_child(pid))
                if cancel:
                    runner.request_stop_all()
                with self.assertRaises(QueueStopRequested if cancel else RuntimeError):
                    future.result(timeout=5)
            status = Path(f"/proc/{child}/status")
            self.assertTrue(not status.exists() or "State:\tZ" in status.read_text(), "shell child is still running")

    @staticmethod
    def _kill_test_child(pid: int) -> None:
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            pass
