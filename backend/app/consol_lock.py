"""Cross-process lock for one provider account's consolidation.

`wearable-backend` and `wearable-scheduler` are separate processes, so an in-process
mutex cannot keep them from consolidating the same Fitbit/Oura account at once.
MariaDB `GET_LOCK` is connection-scoped and released automatically if a worker dies.
SQLite (the test suite) has no `GET_LOCK`; those runs use a process-local lock, which
is enough for the in-process concurrency tests.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import text
from sqlalchemy.orm import Session

# One subject-day pull can take minutes (Google pagination). Wait long enough that a
# queued drain or on-demand backfill sits behind the in-flight run instead of racing it.
LOCK_TIMEOUT_SECONDS = 600

_MYSQL_DIALECTS = frozenset({"mysql", "mariadb"})

_thread_locks: dict[int, threading.Lock] = {}
_thread_locks_guard = threading.Lock()


class ConsolidationLockTimeout(TimeoutError):
    """Raised when the per-account consolidation lock is not acquired in time."""


def lock_name(account_id: int) -> str:
    """MariaDB user-lock name. GET_LOCK names are capped at 64 characters."""
    return f"wearable_hub_consol_{int(account_id)}"


def _dialect_name(db: Session) -> str:
    bind = db.get_bind()
    if bind is None:
        return ""
    return bind.dialect.name


def uses_get_lock(db: Session) -> bool:
    return _dialect_name(db) in _MYSQL_DIALECTS


def _thread_lock(account_id: int) -> threading.Lock:
    with _thread_locks_guard:
        lock = _thread_locks.get(account_id)
        if lock is None:
            lock = threading.Lock()
            _thread_locks[account_id] = lock
        return lock


def _acquire_thread_lock(account_id: int, timeout: float) -> threading.Lock:
    lock = _thread_lock(account_id)
    if timeout <= 0:
        acquired = lock.acquire(blocking=False)
    else:
        acquired = lock.acquire(timeout=timeout)
    if not acquired:
        raise ConsolidationLockTimeout(
            f"consolidation lock timeout account_id={account_id}"
        )
    return lock


@contextmanager
def account_consolidation_lock(
    db: Session, account_id: int, timeout: float = LOCK_TIMEOUT_SECONDS
) -> Iterator[None]:
    """Serialize consolidation for `account_id` across processes (MariaDB) or threads (SQLite)."""
    if uses_get_lock(db):
        bind = db.get_bind()
        conn = bind.connect()
        name = lock_name(account_id)
        try:
            got = conn.execute(
                text("SELECT GET_LOCK(:name, :timeout)"),
                {"name": name, "timeout": max(0, int(timeout))},
            ).scalar()
            if got != 1:
                raise ConsolidationLockTimeout(
                    f"consolidation lock timeout account_id={account_id}"
                )
            try:
                yield
            finally:
                conn.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": name})
        finally:
            conn.close()
        return

    lock = _acquire_thread_lock(account_id, timeout)
    try:
        yield
    finally:
        lock.release()


@contextmanager
def try_account_consolidation_lock(db: Session, account_id: int) -> Iterator[bool]:
    """Non-blocking acquire. Yields True if this caller holds the lock, else False."""
    try:
        with account_consolidation_lock(db, account_id, timeout=0):
            yield True
    except ConsolidationLockTimeout:
        yield False
