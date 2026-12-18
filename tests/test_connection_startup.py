"""Verify the connection chooser on normal desktop startup."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class ApplicationStartupTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows desktop startup check")
    def test_manual_launch_shows_connection_choices_with_saved_cloud_mode(self):
        project = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="maskpos-connection-test-") as directory:
            environment = os.environ.copy()
            environment.update(MASKPOS_DATA_DIR=directory,
                               MASKPOS_CLOUD_REST_URL="https://test.invalid/rest/v1",
                               MASKPOS_CLOUD_API_TOKEN="test-only")
            environment.pop("MASKPOS_UPDATE_NONCE", None)
            environment.pop("MASKPOS_UPDATE_ACK_PATH", None)
            program = '''
import os
from pathlib import Path
import runpy
import tkinter as tk
from tkinter import ttk
import pos_security
base = Path(os.environ["MASKPOS_DATA_DIR"])
pos_security.save_manager_password(base, "isolated-test-password")
pos_security.update_config(base, {"mode": "cloud"})
choices = set()
original = tk.Tk.__init__
def hidden(self, *args, **kwargs):
    original(self, *args, **kwargs)
    self.withdraw()
    def inspect(widget):
        if isinstance(widget, ttk.Radiobutton):
            choices.add(str(widget.cget("value")))
        for child in widget.winfo_children():
            inspect(child)
    def verify_and_close():
        inspect(self)
        self.tk.call(self.protocol("WM_DELETE_WINDOW"))
    self.after(0, verify_and_close)
tk.Tk.__init__ = hidden
try:
    runpy.run_path("app.py", run_name="__main__")
except SystemExit as error:
    assert error.code == 0
assert choices == {"standalone", "host", "connect", "cloud"}, choices
print("Connection choices: OK")
'''
            result = subprocess.run([sys.executable, "-B", "-c", program], cwd=project, env=environment,
                capture_output=True, text=True, timeout=45, creationflags=subprocess.CREATE_NO_WINDOW)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Connection choices: OK", result.stdout)

