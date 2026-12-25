"""Consolidation queue claiming, per-account locking, and status preservation.

Overlapping webhook drains, the scheduler, and the nightly job used to pull the same
Fitbit subject-day at once. One run deleted/reinserted `health_data_points` while
another updated a row that was already gone (`StaleDataError`), and the loser's
error handler could overwrite a winning `done` with `error`.

Uses a file-backed SQLite engine so two sessions are two connections (in-memory
StaticPool shares one). No network and no real subject identifiers.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pymysql
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app import consolidation
from app.consol_lock import (
    ConsolidationLockTimeout,
    account_consolidation_lock,
    lock_name,
    try_account_consolidation_lock,
)
from app.db import Base
from app.models import ConsolidationState, HealthDataPoint, ProviderAccount, Study, Subject

D = date(2026, 11, 18)


@pytest.fixture()
def file_db(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'consol.db'}",
        connect_args={"check_same_thread": False, "timeout": 5},
    )
    Base.metadata.create_all(engine)
    Factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = Factory()
    study = Study(name="Demo study", provider="fitbit_gh", ingest_intraday_activity=True)
    db.add(study)
    db.flush()
    subj = Subject(study_id=study.id, status="registered")
    db.add(subj)
    db.flush()
    acct = ProviderAccount(
        subject_id=subj.id,
        provider="fitbit_gh",
        registered=True,
        access_token="at",
        refresh_token="rt",
        token_expires_at=datetime.utcnow() + timedelta(hours=1),
    )
    db.add(acct)
    db.commit()
    db.refresh(acct)
    try:
        yield db, Factory, acct.id
    finally:
        db.close()
        engine.dispose()


def _state(db, account_id, d=D):
    return db.scalar(
        select(ConsolidationState).where(
            ConsolidationState.provider_account_id == account_id,
            ConsolidationState.local_date == d,
        )
    )


def _stub_google_pulls(monkeypatch, *, delay=0.0, points=None):
    """Skip Google HTTP. Optional delay widens the overlap window in race tests."""

    def _sleep():
        if delay:
            time.sleep(delay)

    def rollup(*_a, **_k):
        _sleep()
        return None

    def list_points(*_a, **_k):
        _sleep()
        return list(points or [])

    monkeypatch.setattr(consolidation, "_fresh_token", lambda db, acct: "tok")
    monkeypatch.setattr(consolidation, "pull_daily_rollup", rollup)
    monkeypatch.setattr(consolidation, "pull_points", list_points)
    monkeypatch.setattr(consolidation, "pull_daily_value", lambda *a, **k: None)
    monkeypatch.setattr(consolidation, "pull_intraday_hr", lambda *a, **k: [])
    monkeypatch.setattr(consolidation, "pull_intraday_samples", lambda *a, **k: [])
    monkeypatch.setattr(consolidation, "refresh_paired_devices", lambda *a, **k: 0)
    monkeypatch.setattr(consolidation, "_probe_tz_offset", lambda *a, **k: 0)


def test_lock_name_fits_mariadb_limit():
    assert lock_name(1) == "wearable_hub_consol_1"
    assert len(lock_name(2**31 - 1)) <= 64


def test_mariadb_get_lock_acquire_and_release():
    calls = []

    class Result:
        def __init__(self, value):
            self._value = value

        def scalar(self):
            return self._value

    class Conn:
        def execute(self, stmt, params=None):
            sql = str(stmt)
            calls.append((sql, params))
            if "GET_LOCK" in sql:
                return Result(1)
            return Result(1)

        def close(self):
            calls.append(("close", None))

    class Bind:
        dialect = SimpleNamespace(name="mysql")

        def connect(self):
            return Conn()

    class FakeSession:
        def get_bind(self):
            return Bind()

    with account_consolidation_lock(FakeSession(), 42, timeout=3):
        held = list(calls)
    assert any("GET_LOCK" in sql for sql, _ in held)
    assert calls[0][1] == {"name": "wearable_hub_consol_42", "timeout": 3}
    assert any("RELEASE_LOCK" in sql for sql, _ in calls)
    assert calls[-1][0] == "close"


def test_mariadb_get_lock_timeout_raises():
    class Result:
        def scalar(self):
            return 0

    class Conn:
        def execute(self, stmt, params=None):
            return Result()

        def close(self):
            pass

    class Bind:
        dialect = SimpleNamespace(name="mariadb")

        def connect(self):
            return Conn()

    class FakeSession:
        def get_bind(self):
            return Bind()

    with pytest.raises(ConsolidationLockTimeout):
        with account_consolidation_lock(FakeSession(), 7, timeout=0):
            raise AssertionError("lock body must not run")


def test_sqlite_account_lock_serializes_threads(file_db):
    _db, Factory, account_id = file_db
    active = 0
    max_active = 0
    guard = threading.Lock()
    errors = []

    def worker():
        nonlocal active, max_active
        s = Factory()
        try:
            with account_consolidation_lock(s, account_id, timeout=5):
                with guard:
                    active += 1
                    max_active = max(max_active, active)
                time.sleep(0.15)
                with guard:
                    active -= 1
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            s.close()

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert errors == []
    assert max_active == 1


def test_sqlite_try_lock_fails_while_held(file_db):
    db, Factory, account_id = file_db
    held = threading.Event()
    release = threading.Event()

    def holder():
        s = Factory()
        try:
            with account_consolidation_lock(s, account_id, timeout=5):
                held.set()
                release.wait(timeout=5)
        finally:
            s.close()

    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(timeout=5)
    try:
        with try_account_consolidation_lock(db, account_id) as acquired:
            assert acquired is False
    finally:
        release.set()
        t.join(timeout=5)
    with try_account_consolidation_lock(db, account_id) as acquired:
        assert acquired is True


def test_claim_is_exclusive(file_db):
    db, Factory, account_id = file_db
    consolidation.mark_dirty(db, account_id, [D])
    row = _state(db, account_id)
    other = Factory()
    try:
        assert consolidation._claim_pending_row(db, row.id) is True
        assert consolidation._claim_pending_row(other, row.id) is False
        db.expire_all()
        assert _state(db, account_id).status == "running"
    finally:
        other.close()


def test_overlapping_drains_consolidate_once(file_db, monkeypatch):
    db, Factory, account_id = file_db
    consolidation.mark_dirty(db, account_id, [D])
    calls = []
    started = threading.Event()
    release = threading.Event()

    def slow(db_, acct, d):
        calls.append(threading.get_ident())
        started.set()
        release.wait(timeout=5)
        row = db_.scalar(
            select(ConsolidationState).where(
                ConsolidationState.provider_account_id == acct.id,
                ConsolidationState.local_date == d,
            )
        )
        row.status = "done"
        db_.commit()
        return row

    monkeypatch.setattr(consolidation, "_consolidate_day_locked", slow)

    results = []

    def drain():
        s = Factory()
        try:
            results.append(consolidation.consolidate_due(s))
        finally:
            s.close()

    t1 = threading.Thread(target=drain)
    t1.start()
    assert started.wait(timeout=5)
    t2 = threading.Thread(target=drain)
    t2.start()
    time.sleep(0.2)
    release.set()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert len(calls) == 1
    db.expire_all()
    assert _state(db, account_id).status == "done"
    assert sum(r["done"] for r in results) == 1
    assert sum(r["errors"] for r in results) == 0


def test_error_handler_does_not_overwrite_done(file_db, monkeypatch):
    db, Factory, account_id = file_db
    consolidation.mark_dirty(db, account_id, [D])

    def boom(db_, acct, d):
        other = Factory()
        try:
            row = other.scalar(
                select(ConsolidationState).where(
                    ConsolidationState.provider_account_id == acct.id,
                    ConsolidationState.local_date == d,
                )
            )
            row.status, row.detail, row.completed_at = "done", None, datetime.utcnow()
            other.commit()
        finally:
            other.close()
        raise RuntimeError("UPDATE statement on table 'health_data_points' expected to update 1 row(s); 0 were matched")

    monkeypatch.setattr(consolidation, "_consolidate_day_locked", boom)
    result = consolidation.consolidate_due(db)
    db.expire_all()
    row = _state(db, account_id)
    assert row.status == "done"
    assert row.detail is None
    assert result["errors"] == 0
    assert result["done"] == 1


def test_mark_dirty_during_running_requeues_after_success(file_db, monkeypatch):
    db, Factory, account_id = file_db
    consolidation.mark_dirty(db, account_id, [D])
    started = threading.Event()
    release = threading.Event()
    runs = {"n": 0}

    def slow(db_, acct, d):
        runs["n"] += 1
        if runs["n"] == 1:
            started.set()
            release.wait(timeout=5)
        row = db_.scalar(
            select(ConsolidationState).where(
                ConsolidationState.provider_account_id == acct.id,
                ConsolidationState.local_date == d,
            )
        )
        row.status = "done"
        db_.commit()
        return row

    monkeypatch.setattr(consolidation, "_consolidate_day_locked", slow)

    def drain():
        s = Factory()
        try:
            consolidation.consolidate_due(s)
        finally:
            s.close()

    t = threading.Thread(target=drain)
    t.start()
    assert started.wait(timeout=5)
    other = Factory()
    try:
        consolidation.mark_dirty(other, account_id, [D])
        row = _state(other, account_id)
        assert row.status == "running"
    finally:
        other.close()
    release.set()
    t.join(timeout=5)

    # The same drain re-queues the day after the in-flight pull, then processes it.
    db.expire_all()
    assert _state(db, account_id).status == "done"
    assert runs["n"] == 2


def test_orphaned_running_is_reclaimed(file_db, monkeypatch):
    db, _Factory, account_id = file_db
    db.add(
        ConsolidationState(
            provider_account_id=account_id, local_date=D, status="running"
        )
    )
    db.commit()

    def finish(db_, acct, d):
        row = db_.scalar(
            select(ConsolidationState).where(
                ConsolidationState.provider_account_id == acct.id,
                ConsolidationState.local_date == d,
            )
        )
        row.status = "done"
        db_.commit()
        return row

    monkeypatch.setattr(consolidation, "_consolidate_day_locked", finish)
    result = consolidation.consolidate_due(db)
    db.expire_all()
    assert _state(db, account_id).status == "done"
    assert result == {"done": 1, "errors": 0}


def test_running_row_not_reclaimed_while_lock_held(file_db):
    db, Factory, account_id = file_db
    db.add(
        ConsolidationState(
            provider_account_id=account_id, local_date=D, status="running"
        )
    )
    db.commit()
    held = threading.Event()
    release = threading.Event()

    def holder():
        s = Factory()
        try:
            with account_consolidation_lock(s, account_id, timeout=5):
                held.set()
                release.wait(timeout=5)
        finally:
            s.close()

    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(timeout=5)
    try:
        assert consolidation.reclaim_orphaned_running(db) == 0
        db.expire_all()
        assert _state(db, account_id).status == "running"
    finally:
        release.set()
        t.join(timeout=5)


def test_concurrent_consolidate_day_does_not_stale(file_db, monkeypatch):
    """Two overlapping pulls of the same day must serialize and leave status done."""
    db, Factory, account_id = file_db
    db.add(
        HealthDataPoint(
            provider_account_id=account_id,
            datatype="steps",
            local_date=D,
            start_time=datetime(2026, 11, 18, 12, 0, 0),
            point_key="steps|2026-11-18T12:00:00",
            value=10,
            payload={"sum": 10},
        )
    )
    db.commit()
    point = {
        "name": "users/me/dataTypes/steps/dataPoints/1",
        "steps": {
            "interval": {
                "startTime": "2026-11-18T12:00:00Z",
                "endTime": "2026-11-18T12:01:00Z",
                "startUtcOffset": "0s",
            },
            "count": "12",
        },
    }
    _stub_google_pulls(monkeypatch, delay=0.05, points=[point])

    errors = []

    def worker():
        s = Factory()
        try:
            acct = s.get(ProviderAccount, account_id)
            consolidation.consolidate_day(s, acct, D)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            s.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert errors == []
    db.expire_all()
    row = _state(db, account_id)
    assert row is not None
    assert row.status == "done"
    points = list(
        db.scalars(
            select(HealthDataPoint).where(
                HealthDataPoint.provider_account_id == account_id,
                HealthDataPoint.datatype == "steps",
            )
        )
    )
    assert len(points) >= 1


def test_lock_timeout_returns_row_to_pending(file_db, monkeypatch):
    db, _Factory, account_id = file_db
    consolidation.mark_dirty(db, account_id, [D])

    def timeout(*_a, **_k):
        raise ConsolidationLockTimeout("busy")

    monkeypatch.setattr(consolidation, "_consolidate_day_locked", timeout)
    result = consolidation.consolidate_due(db, limit=5)
    db.expire_all()
    assert _state(db, account_id).status == "pending"
    assert result["errors"] == 1
    assert result["done"] == 0


def test_mark_dirty_does_not_clear_running_after_stale_done_read(file_db):
    """A mark that observed `done` must not write `pending` over a later claim."""
    db, Factory, account_id = file_db
    db.add(ConsolidationState(provider_account_id=account_id, local_date=D, status="done"))
    db.commit()
    other = Factory()
    try:
        row = _state(other, account_id)
        row.status = "running"
        other.commit()
    finally:
        other.close()
    # Force the stale path: the row is running now, so mark_dirty must keep it running.
    consolidation.mark_dirty(db, account_id, [D])
    db.expire_all()
    row = _state(db, account_id)
    assert row.status == "running"


def test_late_mark_dirty_after_done_sets_pending(file_db):
    db, _Factory, account_id = file_db
    db.add(ConsolidationState(provider_account_id=account_id, local_date=D, status="done"))
    db.commit()
    consolidation.mark_dirty(db, account_id, [D])
    db.expire_all()
    assert _state(db, account_id).status == "pending"


def test_reclaim_does_not_clobber_done_after_stale_list(file_db, monkeypatch):
    db, Factory, account_id = file_db
    db.add(ConsolidationState(provider_account_id=account_id, local_date=D, status="running"))
    db.commit()

    real = consolidation.try_account_consolidation_lock

    @contextmanager
    def finish_then_lock(db_, acct_id):
        other = Factory()
        try:
            row = _state(other, acct_id)
            row.status = "done"
            other.commit()
        finally:
            other.close()
        with real(db_, acct_id) as acquired:
            yield acquired

    monkeypatch.setattr(consolidation, "try_account_consolidation_lock", finish_then_lock)
    assert consolidation.reclaim_orphaned_running(db) == 0
    db.expire_all()
    assert _state(db, account_id).status == "done"


def test_failed_pull_requeues_concurrent_redirty(file_db, monkeypatch):
    db, Factory, account_id = file_db
    consolidation.mark_dirty(db, account_id, [D])
    started = threading.Event()
    release = threading.Event()
    runs = {"n": 0}

    def boom(db_, acct, d):
        runs["n"] += 1
        if runs["n"] == 1:
            started.set()
            release.wait(timeout=5)
            raise RuntimeError("pull failed")
        row = db_.scalar(
            select(ConsolidationState).where(
                ConsolidationState.provider_account_id == acct.id,
                ConsolidationState.local_date == d,
            )
        )
        row.status = "done"
        db_.commit()
        return row

    monkeypatch.setattr(consolidation, "_consolidate_day_locked", boom)

    def drain():
        s = Factory()
        try:
            consolidation.consolidate_due(s)
        finally:
            s.close()

    t = threading.Thread(target=drain)
    t.start()
    assert started.wait(timeout=5)
    other = Factory()
    try:
        consolidation.mark_dirty(other, account_id, [D])
        assert _state(other, account_id).status == "running"
    finally:
        other.close()
    release.set()
    t.join(timeout=5)
    db.expire_all()
    # The failed pull re-queued the newer request; the same drain retried it.
    assert runs["n"] == 2
    assert _state(db, account_id).status == "done"


def test_busy_account_does_not_block_other_accounts(file_db, monkeypatch):
    db, Factory, account_id = file_db
    study_id = db.get(Subject, db.get(ProviderAccount, account_id).subject_id).study_id
    subj = Subject(study_id=study_id, status="registered")
    db.add(subj)
    db.flush()
    other_acct = ProviderAccount(
        subject_id=subj.id, provider="fitbit_gh", registered=True, access_token="at"
    )
    db.add(other_acct)
    db.commit()
    consolidation.mark_dirty(db, account_id, [D])
    consolidation.mark_dirty(db, other_acct.id, [D])

    held = threading.Event()
    release = threading.Event()

    def holder():
        s = Factory()
        try:
            with account_consolidation_lock(s, account_id, timeout=5):
                held.set()
                release.wait(timeout=5)
        finally:
            s.close()

    def finish(db_, acct, d):
        row = db_.scalar(
            select(ConsolidationState).where(
                ConsolidationState.provider_account_id == acct.id,
                ConsolidationState.local_date == d,
            )
        )
        row.status = "done"
        db_.commit()
        return row

    monkeypatch.setattr(consolidation, "_consolidate_day_locked", finish)
    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(timeout=5)
    try:
        result = consolidation.consolidate_due(db, limit=5)
        db.expire_all()
        assert _state(db, account_id).status == "pending"
        assert _state(db, other_acct.id).status == "done"
        assert result["done"] == 1
    finally:
        release.set()
        t.join(timeout=5)


def test_failure_handler_requeues_when_requested_at_moved(file_db):
    db, _Factory, account_id = file_db
    claimed = datetime(2026, 11, 18, 12, 0, 0)
    db.add(
        ConsolidationState(
            provider_account_id=account_id,
            local_date=D,
            status="running",
            requested_at=claimed + timedelta(seconds=2),
        )
    )
    db.commit()
    row = _state(db, account_id)
    left = consolidation._record_drain_failure(
        db,
        row.id,
        account_id,
        D,
        RuntimeError("pull failed"),
        claimed_requested_at=claimed,
    )
    db.expire_all()
    assert left == "pending"
    assert _state(db, account_id).status == "pending"


def test_failure_handler_does_not_overwrite_done(file_db):
    db, Factory, account_id = file_db
    db.add(ConsolidationState(provider_account_id=account_id, local_date=D, status="done"))
    db.commit()
    row = _state(db, account_id)
    left = consolidation._record_drain_failure(
        db, row.id, account_id, D, RuntimeError("late failure")
    )
    db.expire_all()
    assert left == "done"
    assert _state(db, account_id).status == "done"


def _mysql_lock_error(errno: int, message: str) -> OperationalError:
    orig = pymysql.err.OperationalError(errno, message)
    return OperationalError("DELETE FROM health_data_points WHERE id IN (?)", {}, orig)


def test_drain_retries_deadlock_then_succeeds(file_db, monkeypatch):
    db, _Factory, account_id = file_db
    consolidation.mark_dirty(db, account_id, [D])
    calls = {"n": 0}

    def flaky(db_, acct, d):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _mysql_lock_error(1213, "Deadlock found when trying to get lock")
        row = db_.scalar(
            select(ConsolidationState).where(
                ConsolidationState.provider_account_id == acct.id,
                ConsolidationState.local_date == d,
            )
        )
        row.status = "done"
        db_.commit()
        return row

    monkeypatch.setattr(consolidation, "_consolidate_day_locked", flaky)
    monkeypatch.setattr(consolidation, "_lock_retry_sleep", lambda _attempt: None)
    result = consolidation.consolidate_due(db)
    db.expire_all()
    assert calls["n"] == 2
    assert _state(db, account_id).status == "done"
    assert result == {"done": 1, "errors": 0}


def test_drain_retries_lock_wait_then_succeeds(file_db, monkeypatch):
    db, _Factory, account_id = file_db
    consolidation.mark_dirty(db, account_id, [D])
    calls = {"n": 0}

    def flaky(db_, acct, d):
        calls["n"] += 1
        if calls["n"] < 3:
            raise _mysql_lock_error(1205, "Lock wait timeout exceeded")
        row = db_.scalar(
            select(ConsolidationState).where(
                ConsolidationState.provider_account_id == acct.id,
                ConsolidationState.local_date == d,
            )
        )
        row.status = "done"
        db_.commit()
        return row

    monkeypatch.setattr(consolidation, "_consolidate_day_locked", flaky)
    monkeypatch.setattr(consolidation, "_lock_retry_sleep", lambda _attempt: None)
    result = consolidation.consolidate_due(db)
    db.expire_all()
    assert calls["n"] == 3
    assert _state(db, account_id).status == "done"
    assert result["done"] == 1
    assert result["errors"] == 0


def _stamp_requested_at(db, account_id):
    """SQLite stores CURRENT_TIMESTAMP without microseconds; bind params add .000000.

    Stamp a Python datetime so the failure handler's requested_at match works in tests.
    """
    row = _state(db, account_id)
    row.requested_at = datetime(2026, 11, 18, 8, 0, 0)
    db.commit()


def test_drain_marks_error_only_after_lock_retries_exhausted(file_db, monkeypatch):
    db, _Factory, account_id = file_db
    consolidation.mark_dirty(db, account_id, [D])
    _stamp_requested_at(db, account_id)
    calls = {"n": 0}

    def always_deadlock(*_a, **_k):
        calls["n"] += 1
        raise _mysql_lock_error(1213, "Deadlock found when trying to get lock")

    monkeypatch.setattr(consolidation, "_consolidate_day_locked", always_deadlock)
    monkeypatch.setattr(consolidation, "_lock_retry_sleep", lambda _attempt: None)
    result = consolidation.consolidate_due(db)
    db.expire_all()
    row = _state(db, account_id)
    assert calls["n"] == 3
    assert row.status == "error"
    assert result["errors"] == 1
    assert result["done"] == 0


def test_drain_does_not_retry_non_lock_errors(file_db, monkeypatch):
    db, _Factory, account_id = file_db
    consolidation.mark_dirty(db, account_id, [D])
    _stamp_requested_at(db, account_id)
    calls = {"n": 0}

    def boom(*_a, **_k):
        calls["n"] += 1
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(consolidation, "_consolidate_day_locked", boom)
    monkeypatch.setattr(consolidation, "_lock_retry_sleep", lambda _attempt: None)
    result = consolidation.consolidate_due(db)
    db.expire_all()
    assert calls["n"] == 1
    assert _state(db, account_id).status == "error"
    assert result["errors"] == 1


def test_replace_points_deletes_only_matching_account_day(file_db):
    db, _Factory, account_id = file_db
    other_day = date(2026, 11, 19)
    db.add_all(
        [
            HealthDataPoint(
                provider_account_id=account_id,
                datatype="heart_rate",
                local_date=D,
                point_key="heart_rate|keep-other-type",
                value=1,
            ),
            HealthDataPoint(
                provider_account_id=account_id,
                datatype="distance",
                local_date=D,
                point_key="distance|keep-other-type",
                value=2,
            ),
            HealthDataPoint(
                provider_account_id=account_id,
                datatype="steps",
                local_date=other_day,
                point_key="steps|keep-other-date",
                value=3,
            ),
            HealthDataPoint(
                provider_account_id=account_id,
                datatype="steps",
                local_date=D,
                point_key="steps|delete-me",
                value=4,
            ),
        ]
    )
    db.commit()
    consolidation._replace_points_for_day(db, account_id, "steps", D)
    db.commit()
    keys = set(db.scalars(select(HealthDataPoint.point_key)))
    assert keys == {
        "heart_rate|keep-other-type",
        "distance|keep-other-type",
        "steps|keep-other-date",
    }
