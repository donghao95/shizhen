from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "src"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

# 前端 Vue 3 源码（构建产物在 src/shizhen/static/，由 FastAPI 直出；
# 语义断言针对源码文件而非压缩产物）。
PROJECT_DIR = Path(__file__).resolve().parents[1]
FRONTEND_DIR = PROJECT_DIR / "frontend" / "src"
STATIC_DIR = APP_DIR / "shizhen" / "static"

from fastapi.testclient import TestClient

from shizhen.api import create_app
from shizhen.models import ProviderConfig, SettingsUpdate
from tests.test_service import create_sample_video


class ApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.source_dir = Path(self.tmpdir.name) / "source"
        self.archive_dir = Path(self.tmpdir.name) / "archive"
        self.source_dir.mkdir()
        self.archive_dir.mkdir()
        create_sample_video(self.source_dir / "gamma.mp4")
        self.app = create_app(Path(self.tmpdir.name), enable_feed=True)
        self.service = self.app.state.service
        self.service.update_settings(
            SettingsUpdate(
                source_dir=str(self.source_dir),
                archive_dir=str(self.archive_dir),
                auto_generate_subtitles=False,
                auto_translate_subtitles=False,
                subtitle_generator=ProviderConfig(mode="stub"),
                subtitle_translator=ProviderConfig(mode="stub"),
            )
        )
        self.service.scan_source_dir()
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.app.state.service.close()
        self.tmpdir.cleanup()

    def test_state_endpoint(self) -> None:
        response = self.client.get("/api/state")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["total_videos"], 1)
        self.assertEqual(payload["current_video"]["name"], "gamma.mp4")
        self.assertNotIn("preload", payload)
        self.assertIn("current_video_name", payload["queue"])
        self.assertIn("current_detail", payload["queue"])
        self.assertIn("updated_at", payload["queue"])
        self.assertIn("active_workers", payload["queue"])
        self.assertIn("bulk_cleanup_progress", payload)

    def test_feed_media_range_and_source_version(self) -> None:
        current = self.client.get("/api/state").json()["current_video"]
        video_id = current["video_id"]
        manifest = self.client.get(f"/api/item/{video_id}/feed-manifest")
        self.assertEqual(manifest.status_code, 200)
        info = manifest.json()
        self.assertEqual(info["mode"], "direct")
        self.assertEqual(info["mime_type"], "video/mp4")
        media_url = f"/api/item/{video_id}/feed-media"
        response = self.client.get(media_url, params={"version": info["source_version"]}, headers={"Range": "bytes=0-1"})
        self.assertEqual(response.status_code, 206)
        self.assertEqual(len(response.content), 2)
        self.assertEqual(response.headers["content-type"], "video/mp4")
        self.assertTrue(response.headers["content-range"].startswith("bytes 0-1/"))
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        head = self.client.head(media_url, params={"version": info["source_version"]})
        self.assertEqual(head.status_code, 200)
        self.assertEqual(int(head.headers["content-length"]), int(response.headers["content-range"].split("/")[1]))
        self.assertEqual(head.content, b"")
        unsatisfiable = self.client.get(media_url, params={"version": info["source_version"]}, headers={"Range": "bytes=999999999-"})
        self.assertEqual(unsatisfiable.status_code, 416)
        self.assertEqual(self.client.get(media_url, params={"version": "old"}).status_code, 409)

    def test_feed_media_rejects_processed_item(self) -> None:
        video_id = self.client.get("/api/state").json()["current_video"]["video_id"]
        version = self.client.get(f"/api/item/{video_id}/feed-manifest").json()["source_version"]
        self.client.post("/api/action/delete", json={"video_id": video_id, "operation_id": "feed-test-delete"})
        self.assertEqual(self.client.get(f"/api/item/{video_id}/feed-manifest").status_code, 404)
        self.assertEqual(self.client.get(f"/api/item/{video_id}/feed-media", params={"version": version}).status_code, 404)

    def test_feed_manifest_picks_up_new_preview_timing_after_probe_cache(self) -> None:
        video_id = self.client.get("/api/state").json()["current_video"]["video_id"]
        url = f"/api/item/{video_id}/feed-manifest"
        self.assertNotIn("preview_start_seconds", self.client.get(url).json())
        preview_dir = self.service.cache_paths.preview_dir(video_id)
        preview_dir.mkdir(parents=True, exist_ok=True)
        (preview_dir / "shot_01.jpg").write_bytes(b"fake thumbnail")
        stat = (self.source_dir / "gamma.mp4").stat()
        (preview_dir / "preview-times.json").write_text(json.dumps({
            "size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "first_seconds": 0.8,
        }), encoding="utf-8")
        self.assertEqual(self.client.get(url).json()["preview_start_seconds"], 0.8)

    def test_feed_swipe_archive_keeps_both_files_on_name_collision(self) -> None:
        video_id = self.client.get("/api/state").json()["current_video"]["video_id"]
        source = self.source_dir / "gamma.mp4"
        archived = self.archive_dir / "gamma.mp4"
        original_bytes = source.read_bytes()
        archived.write_bytes(b"older archived video")
        response = self.client.post(
            "/api/action/archive",
            json={"video_id": video_id, "operation_id": "swipe-collision", "source": "feed_swipe"},
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(source.read_bytes(), original_bytes)
        self.assertEqual(archived.read_bytes(), b"older archived video")
        self.assertEqual(self.client.get("/api/state").json()["pending_videos"], 1)
        self.assertEqual(self.client.get("/api/operations/swipe-collision").json()["status"], "failed")

    def test_existing_button_archive_still_uses_saved_overwrite_setting(self) -> None:
        video_id = self.client.get("/api/state").json()["current_video"]["video_id"]
        original_bytes = (self.source_dir / "gamma.mp4").read_bytes()
        archived = self.archive_dir / "gamma.mp4"
        archived.write_bytes(b"older archived video")
        response = self.client.post(
            "/api/action/archive",
            json={"video_id": video_id, "operation_id": "button-overwrite"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(archived.read_bytes(), original_bytes)

    def test_targeted_undo_rejects_stale_operation_without_touching_latest(self) -> None:
        first_id = self.client.get("/api/state").json()["current_video"]["video_id"]
        self.assertEqual(self.client.post("/api/action/delete", json={
            "video_id": first_id, "operation_id": "first-delete",
        }).status_code, 200)
        create_sample_video(self.source_dir / "delta.mp4")
        self.service.scan_source_dir()
        second_id = next(v.video_id for v in self.service.index.snapshot() if v.path.name == "delta.mp4")
        self.assertEqual(self.client.post("/api/action/delete", json={
            "video_id": second_id, "operation_id": "second-delete",
        }).status_code, 200)
        conflict = self.client.post("/api/operations/first-delete/undo", json={})
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(self.client.get("/api/operations/second-delete").json()["status"], "completed")
        result = self.client.post("/api/operations/second-delete/undo", json={})
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.json()["restored"])
        self.assertEqual(result.json()["restored_video"]["name"], "delta.mp4")
        self.assertEqual(result.json()["operation_id"], "second-delete")
        self.assertEqual(self.client.get("/api/operations/second-delete").json()["status"], "undone")

    def test_undo_rejects_replaced_archive_target(self) -> None:
        video_id = self.client.get("/api/state").json()["current_video"]["video_id"]
        self.assertEqual(self.client.post("/api/action/archive", json={
            "video_id": video_id, "operation_id": "archive-identity",
        }).status_code, 200)
        target = self.archive_dir / "gamma.mp4"
        target.unlink()
        target.write_bytes(b"different archive")
        result = self.client.post("/api/operations/archive-identity/undo", json={})
        self.assertEqual(result.status_code, 200)
        self.assertFalse(result.json()["restored"])
        self.assertIn("变化", result.json()["error"])
        self.assertEqual(target.read_bytes(), b"different archive")
        self.assertFalse((self.source_dir / "gamma.mp4").exists())

    def test_video_window_endpoint_returns_full_video_views(self) -> None:
        create_sample_video(self.source_dir / "delta.mp4")
        create_sample_video(self.source_dir / "epsilon.mp4")
        self.service.scan_source_dir()
        current = self.client.get("/api/state").json()["current_video"]
        self.client.post(f"/api/item/{current['video_id']}/generate-preview")

        response = self.client.get("/api/videos", params={"start": 0, "count": 2})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["start"], 0)
        self.assertEqual(payload["count"], 2)
        self.assertEqual(payload["total"], 3)
        self.assertEqual(len(payload["items"]), 2)
        self.assertEqual(payload["items"][0]["name"], "delta.mp4")
        self.assertEqual(len(payload["items"][0]["preview_urls"]), 4)
        self.assertEqual(payload["items"][1]["name"], "epsilon.mp4")
        self.assertEqual(payload["items"][1]["preview_urls"], [])

    def test_generate_preview_endpoint(self) -> None:
        state = self.client.get("/api/state").json()
        video_id = state["current_video"]["video_id"]
        response = self.client.post(f"/api/item/{video_id}/generate-preview")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(len(payload["current_video"]["preview_urls"]), 4)
        self.assertGreaterEqual(payload["current_video"]["preview_version"], 0)

    def test_explicit_action_endpoint_is_idempotent_and_exposes_operation_status(self) -> None:
        create_sample_video(self.source_dir / "delta.mp4")
        self.service.scan_source_dir()
        items = self.client.get("/api/videos/all").json()
        target = next(item for item in items if item["name"] == "delta.mp4")

        response = self.client.post(
            "/api/action/delete",
            json={"video_id": target["video_id"], "operation_id": "api-delete"},
        )
        self.assertEqual(response.status_code, 200)
        # 会话列表保留已处理条目：总数不变，待审查减一
        self.assertEqual(response.json()["total_videos"], 2)
        self.assertEqual(response.json()["pending_videos"], 1)
        self.assertEqual(response.json()["last_operation"]["status"], "completed")
        self.assertEqual(response.json()["last_operation"]["video_id"], target["video_id"])
        # 条目留在快照里，状态改为 deleted
        after = self.client.get("/api/videos/all").json()
        statuses = {item["video_id"]: item["status"] for item in after}
        self.assertEqual(statuses[target["video_id"]], "deleted")

        duplicate = self.client.post(
            "/api/action/delete",
            json={"video_id": target["video_id"], "operation_id": "api-delete"},
        )
        self.assertEqual(duplicate.status_code, 200)
        operation = self.client.get("/api/operations/api-delete")
        self.assertEqual(operation.status_code, 200)
        self.assertEqual(operation.json()["status"], "completed")
        self.assertFalse((self.source_dir / "delta.mp4").exists())

        # 撤销后条目翻回待审查（撤回是恢复已处理条目的唯一入口）
        undo = self.client.post("/api/trash/undo-latest", json={})
        self.assertEqual(undo.status_code, 200)
        self.assertTrue(undo.json().get("restored"))
        self.assertEqual(undo.json()["state"]["pending_videos"], 2)
        after_undo = self.client.get("/api/videos/all").json()
        statuses = {item["video_id"]: item["status"] for item in after_undo}
        self.assertEqual(statuses[target["video_id"]], "pending")

    def test_network_info_endpoint(self) -> None:
        response = self.client.get("/api/network-info")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertIn("hostname", payload)
        self.assertIn("urls", payload)
        self.assertIn("primary_url", payload)
        self.assertIn("qr_svg", payload)

    def test_bulk_cleanup_preview_endpoint_returns_preview_shape(self) -> None:
        response = self.client.post(
            "/api/bulk-cleanup/preview",
            json={
                "rule": {
                    "enable_size": True,
                    "max_size_bytes": 10_000_000,
                    "enable_duration": False,
                    "max_duration_seconds": None,
                    "match_mode": "any",
                },
                "page": 1,
                "page_size": 10,
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertIn("total_candidates", payload)
        self.assertIn("selected_candidates", payload)
        self.assertIn("items", payload)

    def test_bulk_cleanup_selection_endpoint_updates_selected_counts(self) -> None:
        preview = self.client.post(
            "/api/bulk-cleanup/preview",
            json={
                "rule": {
                    "enable_size": True,
                    "max_size_bytes": 10_000_000,
                    "enable_duration": False,
                    "max_duration_seconds": None,
                    "match_mode": "any",
                },
                "page": 1,
                "page_size": 1,
            },
        ).json()

        response = self.client.post(
            "/api/bulk-cleanup/selection",
            json={
                "rule": preview["rule"],
                "selected_video_ids": [],
                "page": 1,
                "page_size": 1,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["selected_candidates"], 0)

    def test_bulk_cleanup_page_endpoint_navigates_without_changing_selection(self) -> None:
        create_sample_video(self.source_dir / "delta.mp4")
        self.service.scan_source_dir()
        rule = {
            "enable_size": True,
            "max_size_bytes": 10_000_000,
            "enable_duration": False,
            "max_duration_seconds": None,
            "match_mode": "any",
        }

        preview = self.client.post(
            "/api/bulk-cleanup/preview",
            json={"rule": rule, "page": 1, "page_size": 1},
        )
        self.assertEqual(preview.status_code, 200)

        cleared = self.client.post(
            "/api/bulk-cleanup/selection",
            json={"rule": rule, "selected_video_ids": [], "page": 2, "page_size": 1},
        )
        self.assertEqual(cleared.status_code, 200)
        cleared_payload = cleared.json()
        self.assertEqual(cleared_payload["page"], 2)
        self.assertFalse(cleared_payload["items"][0]["selected"])
        self.assertEqual(cleared_payload["selected_candidates"], 1)

        navigated = self.client.post(
            "/api/bulk-cleanup/page",
            json={"rule": rule, "page": 2, "page_size": 1},
        )
        self.assertEqual(navigated.status_code, 200)
        navigated_payload = navigated.json()
        self.assertEqual(navigated_payload["page"], 2)
        self.assertFalse(navigated_payload["items"][0]["selected"])
        self.assertEqual(navigated_payload["selected_candidates"], 1)

    def test_bulk_cleanup_delete_endpoint_returns_result_and_state(self) -> None:
        preview = self.client.post(
            "/api/bulk-cleanup/preview",
            json={
                "rule": {
                    "enable_size": True,
                    "max_size_bytes": 10_000_000,
                    "enable_duration": False,
                    "max_duration_seconds": None,
                    "match_mode": "any",
                },
                "page": 1,
                "page_size": 20,
            },
        ).json()
        selected_id = preview["items"][0]["video_id"]

        response = self.client.post(
            "/api/bulk-cleanup/delete",
            json={"rule": preview["rule"], "selected_video_ids": [selected_id]},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["deleted_count"], 1)
        self.assertIn("state", payload)

    def test_bulk_cleanup_select_all_and_clear_all_endpoints(self) -> None:
        preview = self.client.post(
            "/api/bulk-cleanup/preview",
            json={
                "rule": {
                    "enable_size": True,
                    "max_size_bytes": 10_000_000,
                    "enable_duration": False,
                    "max_duration_seconds": None,
                    "match_mode": "any",
                },
                "page": 1,
                "page_size": 1,
            },
        ).json()
        self.assertEqual(preview["selected_candidates"], 1)

        cleared = self.client.post(
            "/api/bulk-cleanup/clear-all",
            json={"rule": preview["rule"], "page": 1, "page_size": 1},
        )
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(cleared.json()["selected_candidates"], 0)

        selected = self.client.post(
            "/api/bulk-cleanup/select-all",
            json={"rule": preview["rule"], "page": 1, "page_size": 1},
        )
        self.assertEqual(selected.status_code, 200)
        self.assertEqual(selected.json()["selected_candidates"], 1)

    def test_index_contains_bulk_cleanup_page_jump_controls(self) -> None:
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        html = response.text
        # Vue 挂载根 + 构建产物以 static/assets 相对路径直出（配合网关 <base> 注入）
        self.assertIn('id="app"', html)
        self.assertIn("static/assets/", html)
        bulk_modal = (FRONTEND_DIR / "components" / "modals" / "BulkCleanupModal.vue").read_text(encoding="utf-8")
        self.assertIn('id="bulkCleanupPageInput"', bulk_modal)
        self.assertIn('id="bulkCleanupPageJumpBtn"', bulk_modal)

    def test_mobile_preview_uses_uniform_cell_grid(self) -> None:
        """移动端截图网格必须是「等格」，且**列数定死**：竖屏 3 列（6 张 = 3×2）、
        横屏 2 列（6 张 = 2×3），与桌面同一规则。

        曾经按「格子比例 + 可用宽度 + 高度预算」推算列数（utils/mobileGrid.js），
        结果矮屏手机上竖图变成 4×2、格子小到看不清——用户明确要求不允许 4 列。
        单张卡片也不得再按图片比例各占跨度（旧实现同屏参差、换视频就变尺寸）。
        """
        gallery = (FRONTEND_DIR / "components" / "GalleryStage.vue").read_text(encoding="utf-8")
        slot = (FRONTEND_DIR / "components" / "PreviewSlot.vue").read_text(encoding="utf-8")
        styles = (FRONTEND_DIR / "styles" / "gallery.css").read_text(encoding="utf-8")

        # 定死的列数规则：竖屏 3、横屏 2（手机与桌面共用同一表达式）
        self.assertIn(
            'const preferredColumns = shapeMode.value === "portrait" || hasPortrait ? 3 : 2;', gallery
        )
        self.assertIn('"--preview-grid-columns": String(columns)', gallery)
        # 按屏幕尺寸/高度预算推列数的实现必须彻底消失（会推出 4 列）
        self.assertNotIn("resolveMobileGrid", gallery)
        self.assertFalse(
            (FRONTEND_DIR / "utils" / "mobileGrid.js").exists(),
            "mobileGrid.js 会按屏幕推算列数（曾推出 4 列），已删除，不要加回来",
        )
        self.assertIn("preview-grid--mobile", styles)
        self.assertIn("--preview-grid-columns", styles)
        # 按图片比例分跨度的旧实现必须彻底消失
        self.assertNotIn("data-preview-span", slot)
        self.assertNotIn("mobileSpan", gallery)
        self.assertNotIn("data-preview-span", styles)

    def test_review_layout_contains_mobile_priority_and_desktop_compact_controls(self) -> None:
        app = (FRONTEND_DIR / "App.vue").read_text(encoding="utf-8")
        sidebar = (FRONTEND_DIR / "components" / "ReviewSidebar.vue").read_text(encoding="utf-8")
        gallery = (FRONTEND_DIR / "components" / "GalleryStage.vue").read_text(encoding="utf-8")
        dock = (FRONTEND_DIR / "components" / "MobileDock.vue").read_text(encoding="utf-8")
        styles = (FRONTEND_DIR / "styles" / "gallery.css").read_text(encoding="utf-8")
        layout = (FRONTEND_DIR / "styles" / "layout.css").read_text(encoding="utf-8")

        self.assertIn('class="review-main"', app)
        self.assertIn("panel review-sidebar", sidebar)
        self.assertIn("gallery-current-name", gallery)
        self.assertIn("gallery-empty-hint", gallery)
        self.assertIn('class="mobile-dock mobile-actions"', dock)
        self.assertIn("primaryLabel", dock)
        self.assertIn(".mobile-dock-primary", layout)
        self.assertIn("preview-grid--desktop", styles)

    def test_review_layout_surfaces_flow_status_and_grouped_actions(self) -> None:
        topbar = (FRONTEND_DIR / "components" / "TopBar.vue").read_text(encoding="utf-8")
        sidebar = (FRONTEND_DIR / "components" / "ReviewSidebar.vue").read_text(encoding="utf-8")
        activity = (FRONTEND_DIR / "components" / "ActivityBar.vue").read_text(encoding="utf-8")
        styles = (FRONTEND_DIR / "styles" / "layout.css").read_text(encoding="utf-8")

        # 状态区 = 一张「审阅」卡 + 两个指示灯（唯一的状态展示面）
        self.assertIn('class="sys-status"', topbar)
        self.assertIn('name="审阅"', topbar)
        self.assertIn('v-for="item in healthItems"', topbar)
        self.assertIn('class="health-item"', topbar)
        self.assertNotIn("topbar-flow", topbar)
        self.assertNotIn("topScanSummary", topbar)
        self.assertNotIn("topQueueBadge", topbar)
        self.assertIn('class="toolbar-group toolbar-group--primary"', topbar)
        self.assertIn("sidebar-section sidebar-section--decision", sidebar)
        self.assertIn("sidebar-section sidebar-section--nav", sidebar)
        self.assertIn("panel activity-bar", activity)
        self.assertIn(".sys-card", styles)
        self.assertIn(".health-item", styles)
        self.assertIn(".sidebar-section--decision", styles)
        self.assertIn(".activity-bar", styles)

    def test_bulk_cleanup_entry_lives_in_settings_not_topbar(self) -> None:
        """批量清理是低频维护动作，入口在设置页「截图与归档」页签里，
        顶栏只留高频（主按钮 + 回收站 + 设置）。"""
        topbar = (FRONTEND_DIR / "components" / "TopBar.vue").read_text(encoding="utf-8")
        settings = (FRONTEND_DIR / "components" / "SettingsPage.vue").read_text(encoding="utf-8")
        hotkeys = (FRONTEND_DIR / "stores" / "hotkeys.js").read_text(encoding="utf-8")

        self.assertNotIn("openBulkCleanup", topbar)
        self.assertNotIn("openBulkCleanupBtn", topbar)
        self.assertIn('id="openBulkCleanupBtn"', settings)
        self.assertIn('data-settings-panel="archive"', settings)
        self.assertIn("openBulkCleanup()", settings)
        # 弹窗叠在设置页之上：Esc 必须先关弹窗（否则一按 Esc 就把设置页连同弹窗一起关了）
        self.assertLess(hotkeys.index('Escape" && bulkState.open'), hotkeys.index('Escape" && settingsUi.open'))

    def test_topbar_keeps_one_card_and_silent_indicators(self) -> None:
        """顶栏去冗余（2026-09-18）：一个事实只出现一次、动作键各管各的生命周期。
        防止有人把「扫描/队列/连接/预载」四张卡加回来，或把两个动作键合成一个。"""
        topbar = (FRONTEND_DIR / "components" / "TopBar.vue").read_text(encoding="utf-8")
        model = (FRONTEND_DIR / "utils" / "statusModel.js").read_text(encoding="utf-8")

        # 只剩一张卡；扫描/队列卡与它们的推导函数都不得复活
        self.assertEqual(topbar.count("<SysCard"), 1)
        self.assertNotIn("resolveScanCard", topbar + model)
        self.assertNotIn("resolveQueueCard", topbar + model)
        self.assertNotIn("scanStateLabels", topbar + model)
        # 扫描键与队列键分开：合成一个"上下文主按钮"时，「扫描中」和「队列中」
        # 要抢同一个位置，用户没法判断点下去会发生什么（用户明确要求分开）
        self.assertNotIn("primaryActionBtn", topbar)
        self.assertEqual(topbar.count('id="scanBtn"'), 1)
        self.assertEqual(topbar.count('id="queueBtn"'), 1)
        self.assertIn("const scanAction = computed", topbar)
        self.assertIn("const queueAction = computed", topbar)
        # 两个键各自的文案：扫描键 扫描/重新扫描/停止扫描；队列键 开始处理/停止队列
        for label in ('v.snapshotTotal ? "重新扫描" : "扫描"',
                      'v.canStopScan ? "停止扫描" : "停止中"',
                      'label: "开始处理"',
                      'v.canStop ? "停止队列" : "停止中"'):
            self.assertIn(label, topbar)
        # 停止各打各的接口（不能共用一个停止动作）
        self.assertIn('trigger("api/scan/stop")', topbar)
        self.assertIn('trigger("api/jobs/stop")', topbar)
        # 扫描键常驻（只有 value 存在这一个前提）：有待审查时也能重扫
        scan_block = re.search(r'id="scanBtn"(.*?)</button>', topbar, re.S).group(1)
        self.assertNotIn("v-if=\"value.snapshotTotal\"", scan_block)

    def test_topbar_health_has_labels_not_bare_dots(self) -> None:
        """健康度（连接 / 预载）并进审阅卡第二行，且**常态也带文字**。

        中间版本把它们做成两个无标签的点（「常态不占位」）：桌面还能悬停看 tooltip，
        手机既没悬停、点又只有 7px，用户反馈「这两个点不知什么意思」。
        现在每项都是「小圆点 + 文字」，任何状态都有字。"""
        topbar = (FRONTEND_DIR / "components" / "TopBar.vue").read_text(encoding="utf-8")
        card = (FRONTEND_DIR / "components" / "SysCard.vue").read_text(encoding="utf-8")
        styles = (FRONTEND_DIR / "styles" / "layout.css").read_text(encoding="utf-8")

        # 独立的指示灯组件已删除，不得复活
        self.assertFalse((FRONTEND_DIR / "components" / "StatusLight.vue").exists())
        self.assertNotIn("StatusLight", topbar)
        self.assertNotIn(".status-light", styles)
        # 卡片的第二行支持插槽（条数 + 健康标签并排）
        self.assertIn('<slot name="detail">', card)
        self.assertIn('<template #detail>', topbar)
        # 每个健康项都渲染文字，而不是只有点
        self.assertIn('class="health-item"', topbar)
        self.assertIn('<span class="health-dot" aria-hidden="true"></span>{{ item.label }}', topbar)
        # 连接与预载的每种状态都有 label（含常态）
        for label in ('label: "在线"', 'label: "重连中"', 'label: "轮询"', 'label: "连接中"',
                      'label: "预热中"', 'label: "已预热"', 'label: "待命"'):
            self.assertIn(label, topbar)
        # 第二行可换行（窄屏宁可折行也不省略健康度）
        self.assertRegex(styles, r"\.sys-card-detail \{[^}]*flex-wrap: wrap;")
        self.assertRegex(styles, r"\.health-item \{[^}]*display: inline-flex;")

    def test_status_card_fills_wide_screens(self) -> None:
        """状态卡在桌面**铺满所在列/行**，内容一行铺开（左「审阅 待审查 N」、右「共 N 条 + 健康」）。

        只按内容宽会让卡片在大屏上变成一小块贴纸：实测 1920 下卡片 172px 而中列 1323px，
        卡片到按钮之间空出 1169px（旧的 5 卡设计是 1fr 铺满中列，单卡后漏了这条）。
        窄屏仍是两行（一行铺不开，且「待审查 N」靠右更醒目）。
        """
        styles = (FRONTEND_DIR / "styles" / "layout.css").read_text(encoding="utf-8")
        mobile = re.search(r"@media \(max-width: 760px\) \{(.*?)\n\}", styles, re.S).group(1)

        base_card = re.search(r"\n\.sys-card \{(.*?)\}", styles, re.S).group(1)
        self.assertIn("display: flex;", base_card)
        self.assertIn("flex: 1 1 auto;", base_card)
        base_detail = re.search(r"\n\.sys-card-detail \{(.*?)\}", styles, re.S).group(1)
        self.assertIn("margin-left: auto;", base_detail)
        self.assertNotIn("margin-top: 2px;", base_detail)
        # 窄屏覆盖回两行
        self.assertRegex(mobile, r"\.sys-card \{\s*display: block;")
        self.assertRegex(mobile, r"\.sys-card-detail \{\s*margin-left: 0;\s*margin-top: 2px;")

    def test_activity_bar_carries_scan_abort_state(self) -> None:
        """扫描卡删掉后，「扫描已中止（带错误）」由活动条常驻承载——
        这是唯一没有其他落点的过去时状态。用户自己点停的（无 last_error）不常驻。"""
        activity = (FRONTEND_DIR / "components" / "ActivityBar.vue").read_text(encoding="utf-8")
        styles = (FRONTEND_DIR / "styles" / "layout.css").read_text(encoding="utf-8")

        self.assertIn('data.scan?.state === "stopped" && lastError', activity)
        self.assertIn('label: "扫描已中止"', activity)
        self.assertIn('tone: "warn"', activity)
        self.assertIn('.activity-bar[data-tone="warn"] .activity-bar-label', styles)

    def test_top_flow_avoids_duplicate_queue_status_text(self) -> None:
        response = self.client.get("/")
        html = response.text
        topbar = (FRONTEND_DIR / "components" / "TopBar.vue").read_text(encoding="utf-8")

        self.assertNotIn('id="topQueueSummary"', html)
        self.assertNotIn("topQueueSummary", topbar)

    def test_desktop_preview_grid_switches_between_portrait_and_landscape_modes(self) -> None:
        """桌面列数只看形态：有竖图就 3 列，否则 2 列（与移动端同一表达式）。
        外框尺寸不再随形态变（不按图片比例定 aspect-ratio）——见下一条测试。"""
        gallery = (FRONTEND_DIR / "components" / "GalleryStage.vue").read_text(encoding="utf-8")
        styles = (FRONTEND_DIR / "styles" / "gallery.css").read_text(encoding="utf-8")

        self.assertIn('return portraitCount >= Math.ceil(imageItems.length / 2) ? "portrait" : "landscape";', gallery)
        self.assertIn('"--preview-grid-columns": String(columns)', gallery)
        self.assertIn('const preferredColumns = shapeMode.value === "portrait" || hasPortrait ? 3 : 2;', gallery)
        self.assertNotIn("--preview-grid-rows", gallery)
        # 桌面格子一律撑满框架，不再按形态给 aspect-ratio（那会让卡片高过框架、网格内滚动）
        self.assertNotIn("preview-grid--desktop-portrait", styles)
        self.assertNotIn("preview-grid--desktop-landscape", styles)

    def test_desktop_grid_frames_are_fixed_to_the_gallery_panel(self) -> None:
        """桌面卡片外框固定 = 画廊框架大小：行高均分框架（minmax(0,1fr) + stretch），
        卡片撑满格子、图片在格内 contain。网格不滚动、页面也不滚动。

        曾被改成按图片比例定格高（aspect-ratio）+ 网格内 overflow: auto，
        结果卡片高过框架、要滚动才能看全（用户：「桌面端固定为窗口大小，不能撑高和宽」）。
        """
        styles = (FRONTEND_DIR / "styles" / "gallery.css").read_text(encoding="utf-8")

        self.assertIn("grid-template-columns: repeat(var(--preview-grid-columns", styles)
        self.assertRegex(styles, r"\.gallery-stage \{[^}]*overflow: hidden;")
        desktop_block = re.search(r"\.preview-grid--desktop \{(.*?)\}", styles, re.S)
        self.assertIsNotNone(desktop_block)
        block = desktop_block.group(1)
        self.assertIn("grid-auto-rows: minmax(0, 1fr);", block)
        self.assertIn("align-content: stretch;", block)
        self.assertIn("height: 100%;", block)
        self.assertIn("overflow: hidden;", block)
        self.assertNotIn("overflow: auto;", block)
        self.assertNotIn("aspect-ratio", block)

    def test_mobile_layout_prioritizes_gallery_and_hides_desktop_action_panel(self) -> None:
        styles = (FRONTEND_DIR / "styles" / "layout.css").read_text(encoding="utf-8")

        self.assertIn(".gallery-stage {\n    order: 1;", styles)
        self.assertIn(".review-sidebar {\n    order: 2;", styles)
        self.assertIn(".desktop-actions {\n    display: none;", styles)
        # 状态区是一行 flex（审阅卡 + 指示灯），不再是 5 张卡的等宽网格
        self.assertRegex(styles, r"\.sys-status \{\s*display: flex;")
        self.assertNotIn("grid-template-columns: repeat(5, minmax(0, 1fr));", styles)

    def test_mobile_preview_cards_match_image_orientation(self) -> None:
        """形态只决定格子的长宽比（横 16:9 / 竖 9:16，与视频帧实际比例一致），
        不决定单张卡片大小——同一屏所有格子由同一套规则给出。"""
        styles = (FRONTEND_DIR / "styles" / "gallery.css").read_text(encoding="utf-8")

        self.assertIn(".preview-grid--mobile-landscape .preview-slot--grid {", styles)
        self.assertIn(".preview-grid--mobile-portrait .preview-slot--grid {", styles)
        self.assertIn("aspect-ratio: 16 / 9;", styles)
        self.assertIn("aspect-ratio: 9 / 16;", styles)

    def test_mobile_page_scrolls_and_only_the_dock_stays_fixed(self) -> None:
        """移动端：整页滚动，**只有底栏（与进度条）常驻**，头部栏跟随内容滚出视口。

        曾经把外框固定、只让内容列自己滚（d7ec0e1），结果头部栏常驻占掉一屏顶部；
        用户明确要求改回「头部栏跟随滚动，只有操作栏常驻」。
        """
        styles = (FRONTEND_DIR / "styles" / "layout.css").read_text(encoding="utf-8")

        # 整页滚动：body 可滚，外壳按内容高度、底部给固定底栏留位
        self.assertRegex(styles, r"body \{\s*overflow: auto;")
        self.assertRegex(styles, r"\.app-shell \{\s*height: auto;")
        self.assertIn("padding: 8px 8px calc(124px + env(safe-area-inset-bottom));", styles)
        # 内容列不再自己滚（头部栏才会跟着滚）
        self.assertNotIn("padding-bottom: calc(116px + env(safe-area-inset-bottom));", styles)
        # 底栏与进度条仍然固定悬浮
        self.assertRegex(styles, r"\.mobile-dock \{\s*position: fixed;")
        self.assertRegex(styles, r"\.activity-bar \{\s*position: fixed;")
        # 窄屏第一行是 4 个按钮（重新扫描 | 开始处理 | 回收站 | 设置，各 1/4）：
        # display: contents 让两组按钮排进同一行网格
        self.assertRegex(styles, r"\.toolbar-actions \{\s*grid-column: 1 / -1;\s*grid-row: 2;\s*display: grid;\s*grid-template-columns: repeat\(4, minmax\(0, 1fr\)\);")
        self.assertRegex(styles, r"\.toolbar-group \{\s*display: contents;")

    def test_mobile_never_overflows_horizontally(self) -> None:
        """窄屏不得出现横向溢出：卡片宽度必须由视口决定，不能由内容决定。

        栅格/弹性项默认 min-width: auto = min-content，会把子内容宽度一路顶到页宽：
        侧栏事件行的 nowrap 文本（实测 268px）经 .sidebar-section → .review-sidebar
        → .review-main 顶到 342px，Chrome 移动端据此把布局视口撑到 350px——
        200px 的屏幕上整页按 350px 渲染，用户必须缩放才看全
        （用户原话：「预览卡片的宽度是 200 多，导致要缩放才能展示完整」）。
        归零后各自在最外层限制内省略/裁切，页宽恒等于视口。
        """
        styles = (FRONTEND_DIR / "styles" / "layout.css").read_text(encoding="utf-8")
        mobile_block = re.search(r"@media \(max-width: 760px\) \{(.*?)\n\}", styles, re.S)
        self.assertIsNotNone(mobile_block, "移动端媒体查询块不见了")
        block = mobile_block.group(1)

        self.assertRegex(
            block,
            r"\.review-main,\s*\.review-sidebar,\s*\.sidebar-section,\s*\.panel \{\s*min-width: 0;",
        )
        # nowrap 文本本身也要归零，否则它仍是 min-content 的源头
        self.assertRegex(styles, r"\.event-row-text \{[^}]*min-width: 0;")

    def test_preload_window_accepts_configured_range(self) -> None:
        for index in range(42):
            (self.source_dir / f"sample_{index:02}.mp4").write_bytes(b"isolated fixture")
        self.service.scan_source_dir()
        saved = self.client.post("/api/settings", json={"image_warm_ahead": 30, "image_warm_behind": 10})
        self.assertEqual(saved.status_code, 200)
        count = 1 + saved.json()["settings"]["image_warm_ahead"] + saved.json()["settings"]["image_warm_behind"]
        window = self.client.get("/api/videos", params={"start": 1, "count": count}).json()
        self.assertEqual((window["start"], window["count"], len(window["items"])), (1, 41, 41))

    def test_debug_export_log_saves_client_only_to_nas(self) -> None:
        response = self.client.post(
            "/api/debug/export-log",
            json={
                "client_text": "12:00:00.000 | INFO  | [boot] session abc12345",
                "client_count": 1,
                "session_id": "abc12345",
                "user_agent": "TestUA/1.0",
                "current_video_id": "vid-1",
                "current_name": "demo.ts",
                "position": 3,
                "total_videos": 88,
                "preloaded_images": 12,
                "warm_blobs": 10,
                "viewport": "390x844",
            },
            headers={"x-req-id": "ridtest01"},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        saved = Path(payload["path"])
        self.assertTrue(saved.exists())
        self.assertTrue(saved.name.startswith("shizhen-client-"))
        self.assertTrue(saved.suffix == ".log", saved.name)
        text = saved.read_text(encoding="utf-8")
        self.assertIn("abc12345", text)
        self.assertIn("TestUA/1.0", text)
        self.assertIn("vid-1", text)
        self.assertIn("3/88", text)
        self.assertIn("preloaded=12", text)
        self.assertIn("blobs=10", text)
        self.assertIn("ridtest01", text)
        self.assertIn("390x844", text)
        self.assertNotIn("## 服务端 shizhen.log", text)

    def test_purge_debug_exports_removes_old_files(self) -> None:
        from shizhen.logging_utils import purge_debug_exports

        log_dir = Path(self.service.log_dir)
        export_dir = log_dir / "debug-exports"
        export_dir.mkdir(parents=True, exist_ok=True)
        old = export_dir / "shizhen-client-old.txt"
        old.write_text("old", encoding="utf-8")
        os.utime(old, (time.time() - 30 * 86400, time.time() - 30 * 86400))
        removed = purge_debug_exports(log_dir)
        self.assertGreaterEqual(removed, 1)
        self.assertFalse(old.exists())

    def test_about_panel_has_debug_log_export_and_clear(self) -> None:
        settings_page = (FRONTEND_DIR / "components" / "SettingsPage.vue").read_text(encoding="utf-8")

        self.assertIn("导出客户端日志", settings_page)
        self.assertIn("清除日志", settings_page)
        self.assertIn("调试日志", settings_page)
        self.assertIn("客户端日志", settings_page)
        self.assertIn("debugStatus", settings_page)

    def test_client_logger_keeps_today_only_and_exports(self) -> None:
        logger_src = (FRONTEND_DIR / "stores" / "logger.js").read_text(encoding="utf-8")
        client_src = (FRONTEND_DIR / "api" / "client.js").read_text(encoding="utf-8")
        debug_export = (FRONTEND_DIR / "stores" / "debugExport.js").read_text(encoding="utf-8")
        warm = (FRONTEND_DIR / "stores" / "imageWarm.js").read_text(encoding="utf-8")
        app = (FRONTEND_DIR / "stores" / "app.js").read_text(encoding="utf-8")
        gallery = (FRONTEND_DIR / "components" / "GalleryStage.vue").read_text(encoding="utf-8")
        settings_page = (FRONTEND_DIR / "components" / "SettingsPage.vue").read_text(encoding="utf-8")

        self.assertIn("shizhen_debug_log_v2", logger_src)
        self.assertIn("DEBUG_SESSION_ID", logger_src)
        self.assertIn("x-req-id", client_src)
        self.assertIn("async function exportDebugLogs", debug_export)
        self.assertIn("api/debug/export-log", debug_export)
        self.assertIn("export client log", debug_export)
        self.assertNotIn("server_lines", debug_export)
        # 导出不得再走浏览器本地下载
        self.assertNotIn("downloadTextFile", debug_export)
        # 预热用 blob 常驻，避免 Image() 用完即 GC
        self.assertIn("warmBlobBySrc", warm)
        self.assertIn("displayPreviewSrc", warm)
        self.assertIn("URL.createObjectURL", warm)
        # 审查流只显示待审查条目：本地工作集按 status 过滤，不再需要墓碑
        self.assertIn("inflightActionVideoIds", app)
        self.assertIn("pendingOnly", app)
        self.assertNotIn("recentlyRemovedIds", app)
        self.assertNotIn("recently_removed_ids", app)
        self.assertIn("[list-refresh]", app)
        self.assertIn("[warm-pump]", warm)
        self.assertIn("[nav]", app)
        self.assertIn("[probe-meta]", app)
        self.assertIn("[img load]", gallery)
        self.assertIn("只保留今天", settings_page)

    def test_live_preview_uses_network_key_not_blob_src(self) -> None:
        live = (FRONTEND_DIR / "stores" / "live.js").read_text(encoding="utf-8")
        # blob URL 不能当 shot name；必须优先 data-preview-key
        self.assertIn('startsWith("blob:")', live)
        self.assertIn("slot.dataset.previewKey || img", live)
        self.assertNotIn('img?.getAttribute("src") || slot.dataset.previewKey', live)
        # 网关前缀下不得用 location.href 拼绝对路径（会丢 /app/shizhen → 404）
        self.assertNotIn("absoluteApiUrl", live)
        self.assertIn("function liveMediaUrl", live)
        self.assertIn("api/item/", live)
        vid = self.service.index.current().video_id
        folder = self.service.cache_paths.preview_dir(vid)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "shot_01.jpg").write_bytes(b"fake shot")
        (folder / "shot_01.live.v2.mp4").write_bytes(b"cached clip")
        url = self.client.post(f"/api/item/{vid}/live-preview/shot_01.jpg").json()["url"]
        self.assertTrue(url.startswith(f"api/item/{vid}/live-media/shot_01.jpg"))
        self.assertEqual(self.client.get("/" + url).content, b"cached clip")
        # 撤回不得 await 全量列表刷新（会卡 1s+）
        app = (FRONTEND_DIR / "stores" / "app.js").read_text(encoding="utf-8")
        undo_fn = app.split("async function undoLatestDelete", 1)[1].split("\nasync function ", 1)[0]
        self.assertNotIn("await refreshLocalVideoList", undo_fn)
        self.assertIn("scheduleLocalListRefresh()", undo_fn)

    def test_player_releases_video_focus_so_escape_keeps_working(self) -> None:
        """F3：Chromium 原生播放控件被点/拖过之后会吞掉键盘事件——Escape 连 keyup 都
        不派发到页面（指针事件同样被吞，页面侧探测不到这次交互），弹窗于是关不掉。
        播放器必须在打开期间把焦点从 <video> 上拿回来；删掉这段轮询 = Esc 关闭失效。"""
        player = (FRONTEND_DIR / "components" / "modals" / "PlayerModal.vue").read_text(encoding="utf-8")

        self.assertIn("FOCUS_RELEASE_INTERVAL_MS", player)
        self.assertIn("document.activeElement === el && !el.seeking", player)
        self.assertIn("el.blur()", player)
        self.assertIn("() => playerState.open", player)
        self.assertIn("startFocusRelease", player)
        self.assertIn("stopFocusRelease", player)

    def test_delete_and_archive_do_not_show_success_toast(self) -> None:
        """归档 / 删除成功**刻意不弹 toast**（用户 2026-09-18 明确确认）。

        反馈来自条目位移、游标前进与待审查计数；连续分拣时逐个弹 toast 是噪声，
        手机端还会盖住底栏，撤销入口（撤回按钮 / Z）本来就固定可见。
        规范 §1.3 与 stores/app.js 的备注都写明这是有意为之——这条测试防止有人
        当成漏做「顺手补回」。真要改，先改规范、备注与这条测试。
        """
        app = (FRONTEND_DIR / "stores" / "app.js").read_text(encoding="utf-8")
        spec = (PROJECT_DIR / "docs" / "product" / "UX交互与文案规范.md").read_text(encoding="utf-8")

        # 成功 toast 白名单：扫描/开始处理已开始、撤销结果。归档/删除不在其中
        self.assertNotIn("移入应用回收站", app)
        for banned in ("已归档", "已删除"):
            self.assertNotIn(banned, app)
        self.assertIn("已开始扫描", app)
        self.assertIn("已撤销", app)
        # 代码备注与规范都必须写明「有意为之」，防止被当成漏做
        self.assertIn("归档 / 删除成功**刻意不弹 toast**", app)
        self.assertIn("归档 / 删除成功后刻意不弹 toast", spec)

    def test_unsaved_settings_can_never_reach_a_scan_action(self) -> None:
        """F4：「草稿脏」与「扫描 / 开始处理按钮在屏上」不可能同时成立。

        设置页是整页视图（替换整个 app-shell），而关闭设置页时脏草稿必然被丢弃或
        取消关闭——所以主界面上的操作永远用已保存配置。`requireSavedSettings` 的
        toast 是防御性代码，不是当前生效的机制。这条测试钉住三处前提 + 两处说明，
        任何一处被改动都会红；真要把设置页改成非阻塞弹窗，先改规范与这条测试。
        """
        app_vue = (FRONTEND_DIR / "App.vue").read_text(encoding="utf-8")
        actions = (FRONTEND_DIR / "stores" / "settingsActions.js").read_text(encoding="utf-8")
        app_js = (FRONTEND_DIR / "stores" / "app.js").read_text(encoding="utf-8")
        spec = (PROJECT_DIR / "docs" / "product" / "UX交互与文案规范.md").read_text(encoding="utf-8")

        # 1) 设置页整页替换主界面，移动端底栏同时消失
        self.assertIn('<SettingsPage v-if="settingsUi.open" />', app_vue)
        self.assertIn('<div v-else class="app-shell">', app_vue)
        self.assertIn('<MobileDock v-if="!settingsUi.open && !feedState.open" />', app_vue)
        # 2) 关闭设置页时脏草稿被丢弃（而不是留在草稿里）
        self.assertIn("syncSettingsFromServer(appState.data.settings)", actions)
        # 3) 守卫保留，且代码与规范都写明它是防御性代码
        self.assertIn("防御性守卫（F4", app_js)
        self.assertIn("防御性代码", spec)
