"""Start Uvicorn on a pre-bound Unix socket accessible only to the fnOS gateway."""
import os
import socket
import stat
import subprocess
import sys
from pathlib import Path

import uvicorn


def main(socket_path: Path) -> None:
    # The package user owns the socket; www-data receives a named ACL. Install a
    # complete access ACL before listen() so inherited ACLs never grant access.
    os.umask(0o077)
    parent = socket_path.parent.stat()
    if parent.st_uid not in (0, os.geteuid()):
        raise RuntimeError("网关 Socket 目录须归系统或拾帧包账号所有")
    if parent.st_mode & 0o022:
        if parent.st_uid != os.geteuid():
            raise RuntimeError("网关 Socket 目录允许其他账号写入，请检查应用安装权限")
        os.chmod(socket_path.parent, stat.S_IMODE(parent.st_mode) & ~0o022)
    child_env = {key: value for key, value in os.environ.items() if key != "TRIM_API_TOKEN"}
    if parent.st_uid == os.geteuid():
        subprocess.run(["setfacl", "-m", "u:www-data:--x", "--", str(socket_path.parent)],
                       check=True, timeout=5, env=child_env)
    try:
        old = socket_path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISSOCK(old.st_mode) or old.st_uid != os.geteuid():
            raise RuntimeError("Socket 路径已被其他文件占用")
        # The lifecycle lock and exact process check run before this entry point.
        socket_path.unlink()
    sys.path.insert(0, str(Path(__file__).resolve().parent / "server" / "src"))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(socket_path))
        bound = socket_path.lstat()
        try:
            subprocess.run(["setfacl", "--set", "u::rw,u:www-data:rw,g::---,m::rw,o::---", "--", str(socket_path)],
                           check=True, timeout=5, env=child_env)
            listener.listen()
            uvicorn.run("shizhen.api:app", fd=listener.fileno(), access_log=False, proxy_headers=False)
        finally:
            if socket_path.exists() and os.path.samestat(bound, socket_path.lstat()):
                socket_path.unlink()


if __name__ == "__main__":
    main(Path(sys.argv[1]))
