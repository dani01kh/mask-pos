"""Stage verified restores and apply them before any POS services start."""
import json
import os
from pathlib import Path
import sqlite3
import uuid
import shutil


def validate_database(path):
    path = Path(path).resolve(strict=True)
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    try:
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("The backup did not pass the SQLite integrity check")
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"products", "sales", "sale_items", "cash_shifts"} <= tables:
            raise ValueError("This file is not a Mask POS database")
        if conn.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("The backup contains broken database references")
    finally:
        conn.close()


def stage_restore(base_dir, source):
    base = Path(base_dir).resolve()
    source = Path(source).resolve(strict=True)
    validate_database(source)
    directory = base / "backups" / "restore"
    directory.mkdir(parents=True, exist_ok=True)
    staged = directory / f"restore_{uuid.uuid4().hex}.db"
    src = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
    dst = sqlite3.connect(str(staged))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    validate_database(staged)
    marker = base / ".restore_pending.json"
    temporary = marker.with_suffix(".tmp")
    temporary.write_text(json.dumps({"source": str(staged)}), encoding="utf-8")
    os.replace(temporary, marker)
    return staged


def apply_pending_restore(base_dir):
    """Called with the register instance lock held, before importing backend."""
    base = Path(base_dir).resolve()
    marker = base / ".restore_pending.json"
    if not marker.exists():
        return False
    source = Path(json.loads(marker.read_text(encoding="utf-8"))["source"]).resolve(strict=True)
    if not source.is_relative_to(base / "backups" / "restore"):
        raise ValueError("Restore source is outside the staged backup directory")
    validate_database(source)
    destination = base / "pos.db"
    rollback = base / "backups" / f"before_restore_{uuid.uuid4().hex}.db"
    if destination.exists():
        current = sqlite3.connect(str(destination), timeout=10)
        backup = sqlite3.connect(str(rollback))
        try:
            current.backup(backup)
            result = current.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if result and result[0]:
                raise RuntimeError("The database is still in use. Close the Host server and restart Mask POS.")
        finally:
            backup.close()
            current.close()
    # On Windows replacement fails safely if another process still holds the DB.
    # Move sidecars with the old database, so stale WAL cannot replay into restore.
    moved = []
    replacement = destination.with_name(".pos_restore_replacement.db")
    shutil.copy2(source, replacement)
    try:
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(destination) + suffix)
            if sidecar.exists():
                saved = Path(str(rollback) + suffix)
                os.replace(sidecar, saved)
                moved.append((sidecar, saved))
        os.replace(replacement, destination)
    except BaseException:
        for original, saved in reversed(moved):
            os.replace(saved, original)
        raise
    marker.unlink()
    return True
