"""Check a frozen Cloud-mode startup against disposable business data."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import uuid


def verify(executable: Path, database: Path | None, expected_version: str) -> None:
    with tempfile.TemporaryDirectory(prefix="maskpos-packaged-cloud-") as directory:
        base = Path(directory)
        if database:
            with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as source:
                with closing(sqlite3.connect(base / "pos.db")) as destination:
                    source.backup(destination)
        (base / "pos_config.json").write_text(json.dumps({
            "mode": "cloud", "whatsapp_enabled": False,
            "daily_report_email_enabled": False,
        }), encoding="utf-8")
        ack_path = base / "startup_ack.json"
        nonce = uuid.uuid4().hex
        environment = os.environ.copy()
        environment.update(
            MASKPOS_DATA_DIR=str(base), MASKPOS_CLOUD_CONFIG="",
            MASKPOS_CLOUD_REST_URL="https://test.invalid/rest/v1",
            MASKPOS_CLOUD_API_TOKEN="test-only",
            MASKPOS_UPDATE_NONCE=nonce, MASKPOS_UPDATE_ACK_PATH=str(ack_path),
        )
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 0
        process = subprocess.Popen(
            [str(executable.resolve())], cwd=executable.resolve().parent,
            env=environment, startupinfo=startup,
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError(f"Packaged app exited before startup acknowledgment ({process.returncode})")
                if ack_path.exists():
                    ack = json.loads(ack_path.read_text(encoding="utf-8-sig"))
                    if ack.get("nonce") != nonce or ack.get("pid") != process.pid:
                        raise RuntimeError("Invalid startup acknowledgment")
                    if ack.get("version") != expected_version:
                        raise RuntimeError(f"Unexpected version: {ack.get('version')}")
                    print(f"Packaged Cloud-mode startup passed: {expected_version}")
                    return
                time.sleep(0.2)
            raise RuntimeError("Packaged app did not acknowledge startup within 45 seconds")
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("--database", type=Path)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    verify(args.executable, args.database, args.version)
