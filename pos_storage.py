"""Coordinate a business operation and its outbox on one SQLite transaction."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
import inspect
import sqlite3

_CURRENT = ContextVar("pos_transaction", default=None)


class OperationConnection(sqlite3.Connection):
    deferred = False
    failed = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        try:
            if exc_type is not None:
                self.rollback()
            else:
                self.commit()
        finally:
            self.close()
        return False

    def commit(self):
        if not self.deferred:
            super().commit()

    def rollback(self):
        self.failed = True
        super().rollback()

    def close(self):
        if not self.deferred:
            super().close()


def current_connection():
    state = _CURRENT.get()
    return state.get("connection") if state else None


def mark_failed():
    conn = current_connection()
    if conn is not None:
        conn.failed = True


def audit_event(conn, event_id, event_type, entity_type, entity_id, payload):
    conn.execute("""CREATE TABLE IF NOT EXISTS business_audit (
        event_id TEXT PRIMARY KEY, created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
        event_type TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id TEXT, payload TEXT NOT NULL
    )""")
    conn.execute("INSERT INTO business_audit(event_id,event_type,entity_type,entity_id,payload) VALUES (?,?,?,?,?)",
        (event_id, event_type, entity_type, str(entity_id), payload))


def connect(path, **kwargs):
    path = Path(path).resolve()
    if (path.parent / ".restore_pending.json").exists():
        raise RuntimeError("Database restoration is pending. Restart Mask POS before continuing.")
    state = _CURRENT.get()
    if state is None:
        return sqlite3.connect(str(path), factory=OperationConnection, **kwargs)
    if state.get("connection") is not None:
        if state["path"] != path:
            raise RuntimeError("A business transaction cannot span different databases")
        return state["connection"]
    conn = sqlite3.connect(str(path), factory=OperationConnection, **kwargs)
    conn.deferred = True
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("BEGIN IMMEDIATE")
    state.update(connection=conn, path=path)
    return conn


@contextmanager
def operation(name="business_operation"):
    if _CURRENT.get() is not None:
        yield
        return
    state = {}
    token = _CURRENT.set(state)
    try:
        yield
        conn = state.get("connection")
        if conn is not None:
            if conn.failed:
                raise RuntimeError("The operation could not be completed and was rolled back")
            conn.execute("""CREATE TABLE IF NOT EXISTS operation_audit (
                id INTEGER PRIMARY KEY, created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                operation TEXT NOT NULL
            )""")
            conn.execute("INSERT INTO operation_audit(operation) VALUES (?)", (name,))
            conn.deferred = False
            conn.commit()
    except BaseException:
        conn = state.get("connection")
        if conn is not None:
            sqlite3.Connection.rollback(conn)
        raise
    finally:
        conn = state.get("connection")
        if conn is not None:
            conn.deferred = False
            conn.close()
        _CURRENT.reset(token)


def atomic(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        with operation(function.__name__):
            return function(*args, **kwargs)
    wrapped.__signature__ = inspect.signature(function, eval_str=True)
    return wrapped
