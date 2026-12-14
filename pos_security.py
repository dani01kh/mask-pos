"""Shared credential handling. Never log passwords, PINs, or access tokens."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path
from contextlib import contextmanager

ROUNDS = 240_000
_LOCK = threading.RLock()
_FAILURES = {}


class ConfigSnapshot(dict):
    def __init__(self, values):
        super().__init__(values)
        self.original = json.loads(json.dumps(values))


@contextmanager
def _config_lock(base_dir):
    with _LOCK:
        path = Path(base_dir) / ".pos_config_write.lock"
        with path.open("a+b") as lock:
            if lock.tell() == 0:
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                lock.seek(0)
                if os.name == "nt":
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def hash_secret(value: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", value.encode(), bytes.fromhex(salt), ROUNDS).hex()
    return f"pbkdf2_sha256${ROUNDS}${salt}${digest}"


def verify_secret(value: str, encoded: str) -> bool:
    if not encoded.startswith("pbkdf2_sha256$"):
        return hmac.compare_digest(value, encoded)  # legacy PIN, upgraded after verification
    try:
        _, rounds, salt, expected = encoded.split("$")
        if not 100_000 <= int(rounds) <= 1_000_000:
            return False
        actual = hashlib.pbkdf2_hmac("sha256", value.encode(), bytes.fromhex(salt), int(rounds)).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def read_config(base_dir: Path) -> dict:
    path = Path(base_dir) / "pos_config.json"
    if not path.exists():
        return {}
    result = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(result, dict):
        raise ValueError("Invalid POS configuration")
    return result


def _write_config(base_dir, config):
    path = Path(base_dir) / "pos_config.json"
    temporary = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        temporary.write_text(json.dumps(config, indent=2), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def update_config(base_dir: Path, values) -> dict:
    with _config_lock(base_dir):
        config = read_config(base_dir)
        if callable(values):
            values = values(config)
        config.update(values)
        if "manager_password_hash" in values:
            config.pop("manager_password", None)
        _write_config(base_dir, config)
        return config


def save_snapshot(base_dir, snapshot):
    with _config_lock(base_dir):
        current = read_config(base_dir)
        original = getattr(snapshot, "original", {})
        for key in original.keys() - snapshot.keys():
            current.pop(key, None)
        current.update({key: value for key, value in snapshot.items() if key not in original or value != original[key]})
        _write_config(base_dir, current)
        return current


def device_token(base_dir: Path, *, create: bool = False) -> str:
    override = os.environ.get("MASKPOS_LAN_TOKEN", "").strip()
    if override:
        return override
    with _config_lock(base_dir):
        token = str(read_config(base_dir).get("lan_access_token") or "")
        if not token and create:
            token = secrets.token_urlsafe(32)
            config = read_config(base_dir)
            config["lan_access_token"] = token
            _write_config(base_dir, config)
        return token


def manager_material(base_dir: Path) -> tuple[str, str]:
    config = read_config(base_dir)
    return str(config.get("manager_password_salt") or ""), str(config.get("manager_password_hash") or "")


def save_manager_password(base_dir: Path, password: str) -> None:
    if len(password) < 4:
        raise ValueError("Use at least 4 characters for the manager password.")
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), ROUNDS).hex()
    update_config(base_dir, {"manager_password_salt": salt, "manager_password_hash": digest})


def attempt_allowed(key: str) -> bool:
    with _LOCK:
        cutoff = time.monotonic() - 300
        attempts = [t for t in _FAILURES.get(key, []) if t > cutoff]
        _FAILURES[key] = attempts
        return len(attempts) < 5


def record_attempt(key: str, success: bool) -> None:
    with _LOCK:
        if success:
            _FAILURES.pop(key, None)
        else:
            cutoff = time.monotonic() - 300
            _FAILURES[key] = [t for t in _FAILURES.get(key, []) if t > cutoff] + [time.monotonic()]


def verify_employee(conn, name: str, pin: str) -> bool:
    key = "employee:" + str(name).strip().casefold()
    if not attempt_allowed(key):
        return False
    row = conn.execute("SELECT id, pin FROM employees WHERE name = ? AND is_active = 1", (name.strip(),)).fetchone()
    stored = str(row[1] or "") if row else ""
    ok = bool(row) and (not stored or verify_secret(pin.strip(), stored))
    record_attempt(key, ok)
    if ok and stored and not stored.startswith("pbkdf2_sha256$"):
        conn.execute("UPDATE employees SET pin = ? WHERE id = ? AND pin = ?", (hash_secret(pin.strip()), row[0], stored))
        conn.commit()
    return ok
