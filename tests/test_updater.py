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

PROJECT = Path(__file__).resolve().parents[1]
CSC = Path(os.environ.get("WINDIR", "C:/Windows")) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"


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
