from __future__ import annotations

import json
import os
import socketserver
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from shizhen.internals import fnos_access
from shizhen.routes.system import router


class FolderAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "SHIZHEN_REQUIRE_GATEWAY": "1", "SHIZHEN_ALLOWED_USERID": "1000", "SHIZHEN_PROXY_TOKEN": "",
            "TRIM_API_TOKEN": "fixture-only", "TRIM_APPNAME": "com.huiyuanwu.shizhen",
        }))
        app = FastAPI()
        app.include_router(router)
        self.client = self.enterContext(TestClient(app))

    def get(self, uid="1000"):
        return self.client.get("/api/authorized-folders", headers={"x-trim-userid": uid})

    def test_owner_and_gateway_required_before_query(self):
        with patch.object(fnos_access, "_query") as query:
            for uid in ("", "1001", "invalid"):
                self.assertEqual(self.get(uid).status_code, 403)
            with patch.dict(os.environ, {"SHIZHEN_ALLOWED_USERID": ""}):
                self.assertEqual(self.get().status_code, 403)
            for env in ({"SHIZHEN_REQUIRE_GATEWAY": ""}, {"SHIZHEN_PROXY_TOKEN": "fixture"}):
                with patch.dict(os.environ, env):
                    self.assertEqual(self.get().status_code, 404)
            query.assert_not_called()

    def test_incomplete_or_unexpected_acl_is_unavailable(self):
        for rows in ([], [{"path": "/outside"}], [{"path": "/a", "readable": "false"}]):
            with self.subTest(rows=rows), patch.object(fnos_access, "_query", side_effect=[{"paths": ["/a"]}, rows]):
                self.assertEqual(self.get().status_code, 503)

    def test_missing_token_stops_before_connecting(self):
        with patch.dict(os.environ, {"TRIM_API_TOKEN": ""}), patch.object(fnos_access, "_GatewayConnection") as conn:
            self.assertEqual(self.get().status_code, 503)
            conn.assert_not_called()

    def test_unix_socket_filters_acl_and_observes_revocation(self):
        calls = []
        grants = ["/videos", "/private"]

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append((self.path, self.headers.get("Authorization"), request))
                if request["req"] == "trim.file.getSharedAccessibleFolders":
                    data = {"paths": grants}
                else:
                    data = [{"path": p, "readable": p == "/videos", "writable": False, "deletable": False}
                            for p in reversed(request["data"]["path"])]
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"code": 0, "data": data}).encode())

            def log_message(self, *_args):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            sock = str(Path(tmp) / "fake.sock")
            with socketserver.UnixStreamServer(sock, Handler) as server, patch.object(fnos_access, "SOCKET", sock):
                thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
                thread.start()
                try:
                    response = self.get()
                    self.assertEqual(response.json(), {"folders": [{"path": "/videos", "writable": False, "deletable": False}]})
                    self.assertEqual(response.headers["cache-control"], "no-store")
                    endpoint, auth, request = calls[1]
                    self.assertRegex(request.pop("reqId"), r"^[0-9a-f]{32}$")
                    self.assertEqual((endpoint, auth, request), ("/api/v1/trimapp", "Bearer fixture-only", {
                        "req": "trim.file.checkUserACL", "appName": "com.huiyuanwu.shizhen", "data": {"uid": 1000, "path": grants},
                    }))
                    grants.clear()
                    self.assertEqual(self.get().json(), {"folders": []})
                    self.assertEqual(len(calls), 3)
                finally:
                    server.shutdown()
                    thread.join()
