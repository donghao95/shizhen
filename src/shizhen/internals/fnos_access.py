"""Read-only fnOS Open API calls used by the store edition's directory settings."""
from __future__ import annotations

import http.client
import json
import os
import socket
from pathlib import PurePosixPath
from uuid import uuid4

SOCKET = "/var/run/trim_open_gateway_apiscope.socket"
MAX_RESPONSE = 1024 * 1024


class AuthorizationUnavailable(RuntimeError):
    def __init__(self) -> None:
        super().__init__("飞牛目录授权暂不可用，请检查应用权限后重试")


class _GatewayConnection(http.client.HTTPConnection):
    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(SOCKET)


def _query(method: str, data: dict) -> object:
    token = os.environ.get("TRIM_API_TOKEN")
    app_name = os.environ.get("TRIM_APPNAME")
    if not token or not app_name:
        raise AuthorizationUnavailable()
    conn = _GatewayConnection("localhost", timeout=3)
    try:
        body = json.dumps({"reqId": uuid4().hex, "req": method, "appName": app_name, "data": data}).encode()
        conn.request("POST", "/api/v1/trimapp", body, {
            "Content-Type": "application/json", "Authorization": f"Bearer {token}",
        })
        response = conn.getresponse()
        if response.status != 200:
            raise AuthorizationUnavailable()
        raw = response.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            raise AuthorizationUnavailable()
        result = json.loads(raw)
        if not isinstance(result, dict) or type(result.get("code")) is not int or result["code"] != 0:
            raise AuthorizationUnavailable()
        return result.get("data")
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise AuthorizationUnavailable() from None
    finally:
        conn.close()


def shared_folders() -> list[str]:
    data = _query("trim.file.getSharedAccessibleFolders", {})
    if not isinstance(data, dict) or not isinstance(data.get("paths"), list):
        raise AuthorizationUnavailable()
    paths = data["paths"]
    for path in paths:
        if (not isinstance(path, str) or "\x00" in path or not PurePosixPath(path).is_absolute()
                or ".." in PurePosixPath(path).parts):
            raise AuthorizationUnavailable()
    return list(dict.fromkeys(paths))


def user_acl(uid: int, paths: list[str]) -> dict[str, dict[str, bool]]:
    paths = list(dict.fromkeys(paths))
    permissions = {}
    for index in range(0, len(paths), 64):
        batch = paths[index:index + 64]
        rows = _query("trim.file.checkUserACL", {"uid": uid, "path": batch})
        if not isinstance(rows, list):
            raise AuthorizationUnavailable()
        acl = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("path"), str) or row["path"] not in batch:
                raise AuthorizationUnavailable()
            if row["path"] in acl or any(type(row.get(k)) is not bool for k in ("readable", "writable", "deletable")):
                raise AuthorizationUnavailable()
            acl[row["path"]] = row
        if acl.keys() != set(batch):
            raise AuthorizationUnavailable()
        permissions.update(acl)
    return permissions


def readable_shared_folders(uid: int) -> list[dict]:
    """Only disclose shared roots this user may read. Query grants anew on every call."""
    paths = shared_folders()
    acl = user_acl(uid, paths)
    return [{"path": path, "writable": acl[path]["writable"], "deletable": acl[path]["deletable"]}
            for path in paths if acl[path]["readable"]]
