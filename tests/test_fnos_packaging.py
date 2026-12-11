"""Store package smoke tests in fresh fnOS directories, without installing an FPK."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "packaging"
APPNAME = "com.huiyuanwu.shizhen"
GATEWAY_PREFIX = "/app/com-huiyuanwu-shizhen"


class PackageFilesTests(unittest.TestCase):
    def test_package_identity_and_scopes(self):
        manifest = dict(tuple(part.strip() for part in line.split("=", 1))
                        for line in (PACKAGE / "manifest").read_text().splitlines() if "=" in line)
        self.assertEqual((manifest["appname"], manifest["platform"], manifest["install_dep_apps"]),
                         (APPNAME, "x86", "python312"))
        privilege = json.loads((PACKAGE / "config/privilege").read_text())
        self.assertEqual(privilege["defaults"]["run-as"], "package")
        resource = json.loads((PACKAGE / "config/resource").read_text())
        self.assertEqual(set(resource["api-scope"]), {"trim.file.sharedAccess", "trim.file.userAcl"})
        ui = json.loads((PACKAGE / "app/ui/config").read_text())[".url"][manifest["desktop_applaunchname"]]
        self.assertEqual(ui["gatewayPrefix"], GATEWAY_PREFIX)
        self.assertEqual(ui["url"], GATEWAY_PREFIX)
        self.assertEqual(ui["gatewaySocket"], "app.sock")


@unittest.skipUnless(os.name == "posix" and sys.platform == "linux" and os.getuid() != 0, "Linux package-user test")
class PackageLifecycleTests(unittest.TestCase):
    def setUp(self):
        import pwd

        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.target, self.etc, self.var = (self.root / name for name in ("target", "etc", "var"))
        for directory in (self.target, self.etc, self.var):
            directory.mkdir()
        self.env = {
            "PATH": os.defpath + ":/usr/sbin:/usr/local/bin", "TRIM_APPNAME": APPNAME,
            "TRIM_USERNAME": pwd.getpwuid(os.getuid()).pw_name, "TRIM_API_TOKEN": "synthetic",
            "TRIM_APPDEST": str(self.target), "TRIM_PKGETC": str(self.etc), "TRIM_PKGVAR": str(self.var),
        }
        self.owner = next((p for p in pwd.getpwall() if 1000 <= p.pw_uid < 65534), None)
        if self.owner is None:
            self.skipTest("temporary fixture needs an existing NAS account")

    def invoke(self, script, *args, check=True, **updates):
        return subprocess.run(["bash", str(PACKAGE / "cmd" / script), *args], env={**self.env, **updates},
                              capture_output=True, timeout=45, text=True, check=check)

    @unittest.skipUnless(Path("/var/apps/python312/target/bin/python3").is_file(), "requires fnOS python312")
    def test_offline_install_and_upgrade_keeps_binding(self):
        (self.target / "server/wheels").mkdir(parents=True)
        (self.target / "server/requirements-release.txt").write_text("# Empty synthetic lock for lifecycle test\n")
        missing = self.invoke("install_callback", check=False, wizard_shizhen_user="not-an-account-fixture")
        self.assertNotEqual(missing.returncode, 0)
        self.assertFalse((self.etc / "owner.uid").exists())
        self.invoke("install_callback", wizard_shizhen_user=self.owner.pw_name)
        owner_file = self.etc / "owner.uid"
        self.assertEqual(owner_file.read_text().strip(), str(self.owner.pw_uid))
        self.assertEqual(owner_file.stat().st_mode & 0o077, 0)
        marker = self.var / "runtime/keep.txt"
        marker.write_text("fixture")
        self.invoke("upgrade_callback", wizard_shizhen_user="root")
        self.assertEqual(owner_file.read_text().strip(), str(self.owner.pw_uid))
        self.assertEqual(marker.read_text(), "fixture")

    @unittest.skipUnless(shutil.which("setfacl") and shutil.which("getfacl"), "requires POSIX ACL tools")
    def test_private_socket_and_lifecycle(self):
        self.addCleanup(self.invoke, "main", "stop")
        self.assertEqual(self.invoke("main", "status", check=False).returncode, 3)
        (self.var / "runtime").mkdir()
        (self.etc / "owner.uid").write_text(f"{self.owner.pw_uid}\n")
        (self.var / "venv").symlink_to(Path(sys.prefix), target_is_directory=True)
        shutil.copy(PACKAGE / "app/serve.py", self.target / "serve.py")
        app = self.target / "server/src/shizhen"
        app.mkdir(parents=True)
        (app / "__init__.py").write_text("")
        (app / "api.py").write_text(
            "import os\nfrom fastapi import FastAPI\napp=FastAPI()\n"
            "@app.get(os.environ['SHIZHEN_GATEWAY_PREFIX'] + '/')\n"
            "def index():\n    return [os.environ[k] for k in "
            "('TRIM_APPNAME','SHIZHEN_ALLOWED_USERID','SHIZHEN_REQUIRE_GATEWAY','SHIZHEN_FNOS_STORE')]\n"
        )
        self.assertNotEqual(self.invoke("main", "start", check=False, TRIM_API_TOKEN="").returncode, 0)
        start = self.invoke("main", "start", check=False)
        if start.returncode:
            log = self.var / "runtime/logs/launcher.log"
            self.fail(start.stderr + (log.read_text() if log.exists() else ""))
        self.invoke("main", "status")
        first_pid = (self.var / "runtime/shizhen.pid").read_text()
        self.invoke("main", "start")
        self.assertEqual((self.var / "runtime/shizhen.pid").read_text(), first_pid)
        sock = self.target / "app.sock"
        acl = subprocess.check_output(["getfacl", "-cp", str(sock)], text=True)
        for line in ("user:www-data:rw-", "group::---", "other::---"):
            self.assertIn(line, acl.splitlines())
        response = subprocess.check_output(["curl", "-fsS", "--max-time", "3", "--unix-socket", str(sock),
                                            f"http://localhost{GATEWAY_PREFIX}/"], text=True)
        self.assertEqual(json.loads(response), [APPNAME, str(self.owner.pw_uid), "1", "1"])
        self.invoke("main", "stop")
        self.assertEqual(self.invoke("main", "status", check=False).returncode, 3)
        self.assertFalse(sock.exists())
