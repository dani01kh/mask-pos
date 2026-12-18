"""Exercise the real Windows installer using disposable fake applications."""
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import Mock, patch

import app_update

PROJECT = Path(__file__).resolve().parents[1]
CSC = Path(os.environ.get("WINDIR", "C:/Windows")) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"


class InstallerHandoffTests(unittest.TestCase):
    def test_waits_for_slow_installer_until_it_is_ready(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            installer = root / "installer.ps1"
            installer.touch()
            process = Mock()
            process.poll.return_value = None
            elapsed = 0

            def wait(seconds):
                nonlocal elapsed
                elapsed += seconds
                status = next(root.glob("job_*/powershell_output.log")).with_name("result.json")
                if elapsed >= 20:
                    status.write_text('{"state":"ready"}', encoding="utf-8-sig")
                elif elapsed >= 5 and not status.exists():
                    status.write_text('{"state":"starting"}', encoding="utf-8-sig")

            clock = SimpleNamespace(monotonic=lambda: elapsed, sleep=wait, strftime=lambda _: "test")
            with (
                patch.object(app_update, "time", clock),
                patch.object(app_update, "_update_root", return_value=root),
                patch.object(app_update, "_preflight_install"),
                patch.object(app_update, "_find_installer_script", return_value=installer),
                patch.object(app_update, "_powershell_executable", return_value="powershell.exe"),
                patch.object(app_update.subprocess, "Popen", return_value=process),
            ):
                result = app_update.launch_installer(root / "update.zip", str(root), expected_sha256="a" * 64)
            self.assertGreaterEqual(elapsed, 20)
            self.assertEqual(json.loads(Path(result["result_path"]).read_text(encoding="utf-8-sig"))["state"], "ready")
            process.terminate.assert_not_called()


@unittest.skipUnless(os.name == "nt" and CSC.exists(), "Windows C# compiler required")
class InstallerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory(prefix="maskpos-installer-tests-")
        cls.base = Path(cls.directory.name)
        for name, behavior in {
            "old": 'System.IO.File.WriteAllText("old_started.txt", "ok");',
            "good": '''var path = System.Environment.GetEnvironmentVariable("MASKPOS_UPDATE_ACK_PATH");
                var nonce = System.Environment.GetEnvironmentVariable("MASKPOS_UPDATE_NONCE");
                if (!string.IsNullOrEmpty(path)) System.IO.File.WriteAllText(path,
                    "{\\"nonce\\":\\"" + nonce + "\\",\\"pid\\":" + System.Diagnostics.Process.GetCurrentProcess().Id + ",\\"version\\":\\"3.16.9\\"}");
                System.Threading.Thread.Sleep(15000);''',
            "bad": "return;",
        }.items():
            source = cls.base / f"{name}.cs"
            source.write_text("class Program { static void Main() { " + behavior + " } }", encoding="utf-8")
            subprocess.run([str(CSC), "/nologo", "/target:winexe", "/out:" + str(cls.base / f"{name}.exe"), str(source)],
                check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def setUp(self):
        self.case = tempfile.TemporaryDirectory(prefix="maskpos-install-case-")
        self.root = Path(self.case.name)
        self.app = self.root / "installed"
        self.app.mkdir()
        (self.app / "MaskPOS.exe").write_bytes((self.base / "old.exe").read_bytes())
        (self.app / "_internal").mkdir()
        (self.app / "_internal/marker.txt").write_text("old", encoding="utf-8")
        (self.app / "pos.db").write_bytes(b"keep database")
        (self.app / "pos_config.json").write_bytes(b'{"keep":"settings"}')

    def tearDown(self):
        ack = self.root / "startup_ack.json"
        if ack.exists():
            try:
                os.kill(json.loads(ack.read_text())["pid"], signal.SIGTERM)
            except (OSError, ValueError):
                pass
        # A rolled-back fake app exits immediately after writing its marker.
        import time
        for _ in range(40):
            try:
                self.case.cleanup()
                break
            except PermissionError:
                time.sleep(.1)

    def install(self, executable="good", digest=None, traversal=False):
        archive = self.root / "update.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as package:
            package.writestr("MaskPOS/MaskPOS.exe", (self.base / f"{executable}.exe").read_bytes())
            package.writestr("MaskPOS/_internal/marker.txt", "new")
            package.writestr("MaskPOS/pos.db", "must never replace business data")
            if traversal:
                package.writestr("../escape.txt", "unsafe")
        digest = digest or hashlib.sha256(archive.read_bytes()).hexdigest()
        return subprocess.run([
            "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(PROJECT / "scripts/install_maskpos_update.ps1"),
            "-PackageZip", str(archive), "-AppDir", str(self.app), "-RestartExe", str(self.app / "MaskPOS.exe"),
            "-ParentPid", "2147483647", "-LogPath", str(self.root / "install.log"), "-ResultPath", str(self.root / "result.json"),
            "-ExpectedVersion", "3.16.9", "-ExpectedSha256", digest, "-NonInteractive",
        ], capture_output=True, text=True, timeout=110, creationflags=subprocess.CREATE_NO_WINDOW)

    def test_install_verifies_startup_and_preserves_data(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.root / "result.json").read_text(encoding="utf-8-sig"))["state"], "success")
        self.assertEqual((self.app / "_internal/marker.txt").read_text(), "new")
        self.assertEqual((self.app / "pos.db").read_bytes(), b"keep database")
        self.assertEqual((self.app / "pos_config.json").read_bytes(), b'{"keep":"settings"}')

    def test_crashed_update_restores_previous_files(self):
        result = self.install("bad")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.app / "MaskPOS.exe").read_bytes(), (self.base / "old.exe").read_bytes())
        self.assertEqual((self.app / "_internal/marker.txt").read_text(), "old")
        self.assertEqual((self.app / "pos.db").read_bytes(), b"keep database")

    def test_bad_hash_leaves_application_unchanged(self):
        self.assertNotEqual(self.install(digest="0" * 64).returncode, 0)
        self.assertEqual((self.app / "_internal/marker.txt").read_text(), "old")
        self.assertFalse((self.app / "update_backups").exists())

    def test_archive_traversal_is_rejected(self):
        self.assertNotEqual(self.install(traversal=True).returncode, 0)
        self.assertEqual((self.app / "_internal/marker.txt").read_text(), "old")
        self.assertFalse((self.root / "escape.txt").exists())
