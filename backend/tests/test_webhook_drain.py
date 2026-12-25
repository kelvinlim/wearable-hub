"""Webhook drain cap, coalescing, and pool-busy acknowledgement.

Webhook bursts used to start one BackgroundTasks drain per delivery. Each drain
holds a session plus a GET_LOCK connection, which exhausted the backend pool and
made Google Health callbacks return HTTP 500. No network and no subject data.
"""

from __future__ import annotations

import threading
import time

from fastapi.testclient import TestClient
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app import consolidation
from app import db as db_module
from app.db import get_webhook_db
from app.main import app


class _DummySession:
    def close(self):
        return None


def test_webhook_drain_respects_concurrency_cap(monkeypatch):
    consolidation.reset_webhook_drain_gate()
    monkeypatch.setattr(consolidation, "_webhook_drain_cap", lambda: 1)
    monkeypatch.setattr(consolidation, "SessionLocal", lambda: _DummySession())

    active = 0
    max_active = 0
    guard = threading.Lock()
    started = threading.Event()
    release = threading.Event()

    def slow_due(_db, limit=50):
        nonlocal active, max_active
        with guard:
            active += 1
            max_active = max(max_active, active)
        started.set()
        release.wait(timeout=5)
        with guard:
            active -= 1
        return {"done": 0, "errors": 0}

    monkeypatch.setattr(consolidation, "consolidate_due", slow_due)

    threads = [threading.Thread(target=consolidation.run_due_background) for _ in range(4)]
    threads[0].start()
    assert started.wait(timeout=5)
    for t in threads[1:]:
        t.start()
    time.sleep(0.2)
    with guard:
        assert max_active == 1
        assert active == 1
    release.set()
    for t in threads:
        t.join(timeout=5)
    consolidation.reset_webhook_drain_gate()


def test_webhook_drain_coalesces_while_busy(monkeypatch):
    consolidation.reset_webhook_drain_gate()
    monkeypatch.setattr(consolidation, "_webhook_drain_cap", lambda: 1)
    monkeypatch.setattr(consolidation, "SessionLocal", lambda: _DummySession())

    calls = {"n": 0}
    entered = threading.Event()
    release = threading.Event()

    def gated_due(_db, limit=50):
        calls["n"] += 1
        if calls["n"] == 1:
            entered.set()
            release.wait(timeout=5)
        return {"done": 0, "errors": 0}

    monkeypatch.setattr(consolidation, "consolidate_due", gated_due)

    first = threading.Thread(target=consolidation.run_due_background)
    first.start()
    assert entered.wait(timeout=5)
    consolidation.run_due_background()
    consolidation.run_due_background()
    assert calls["n"] == 1
    release.set()
    first.join(timeout=5)
    assert calls["n"] == 2
    consolidation.reset_webhook_drain_gate()


def test_webhook_db_closes_session_on_checkout_error(monkeypatch):
    closed = {"n": 0}

    class BoomSession:
        def connection(self):
            raise RuntimeError("database unavailable")

        def close(self):
            closed["n"] += 1

    monkeypatch.setattr(db_module, "SessionLocal", lambda: BoomSession())
    gen = get_webhook_db()
    try:
        next(gen)
        raise AssertionError("checkout error must propagate")
    except RuntimeError as exc:
        assert "database unavailable" in str(exc)
    assert closed["n"] == 1


def test_webhook_pool_timeout_returns_200(monkeypatch):
    def boom():
        raise PoolTimeoutError("QueuePool limit of size 5 overflow 10 reached")
        yield  # pragma: no cover — generator shape for Depends

    app.dependency_overrides[get_webhook_db] = boom
    try:
        client = TestClient(app, raise_server_exceptions=False)
        response = client.post("/webhooks/google-health", json={"type": "verification"})
        assert response.status_code == 200
        garmin = client.post("/webhooks/garmin/dailies", json={})
        assert garmin.status_code == 200
    finally:
        app.dependency_overrides.clear()
