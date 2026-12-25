"""Garmin user-id backfill and paced OAuth1→OAuth2 token exchange. No network.

    pytest tests/test_garmin_oauth_migrate.py
"""

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import garmin_oauth_migrate as migrate
from app.config import get_settings
from app.db import Base, get_db
from app.main import app
from app.models import ProviderAccount, Study, Subject, User
from app.providers.base import TokenResult
from app.security import require_superuser


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    s = Session()
    try:
        yield s
    finally:
        s.close()


def _acct(db, **kw):
    study = Study(name="S", provider="garmin")
    db.add(study)
    db.flush()
    subj = Subject(study_id=study.id, status="registered")
    db.add(subj)
    db.flush()
    defaults = dict(provider="garmin", registered=True, access_token="uat", refresh_token="sec")
    defaults.update(kw)
    acct = ProviderAccount(subject_id=subj.id, **defaults)
    db.add(acct)
    db.commit()
    return acct


def _identity(monkeypatch):
    monkeypatch.setattr(migrate, "decrypt", lambda v: v)
    monkeypatch.setattr(migrate, "encrypt", lambda v: v)


def test_exchange_interval_never_exceeds_200_per_minute(monkeypatch):
    fast = get_settings().model_copy(update={"garmin_token_exchange_min_interval_seconds": 0.01})
    slow = get_settings().model_copy(update={"garmin_token_exchange_min_interval_seconds": 2.5})
    monkeypatch.setattr(migrate, "get_settings", lambda: fast)
    assert migrate.exchange_interval() == pytest.approx(60 / 200)
    monkeypatch.setattr(migrate, "get_settings", lambda: slow)
    assert migrate.exchange_interval() == pytest.approx(2.5)


def test_user_id_dry_run_makes_no_calls(db, monkeypatch):
    _acct(db, provider_user_id=None, raw_token_json={"oauth_version": 1})
    _acct(
        db, provider_user_id=None, access_token="at", refresh_token="rt",
        token_expires_at=datetime.utcnow() + timedelta(hours=1),
        raw_token_json={"oauth_version": 2},
    )
    _acct(db, provider_user_id="already")

    def boom(*a, **k):
        raise AssertionError("Garmin was called")

    monkeypatch.setattr(migrate.garmin, "fetch_user_id", boom)
    monkeypatch.setattr(migrate.garmin, "fetch_user_id_bearer", boom)
    monkeypatch.setattr(migrate, "fresh_access_token", boom)
    report = migrate.backfill_user_ids(db, dry_run=True)
    methods = {row["method"] for row in report["would_update"]}
    assert methods == {"oauth1", "bearer"}
    assert report["updated"] == []
    assert report["stopped"] is False


def test_user_id_backfill_ignores_revoked_row_holding_same_userid(db, monkeypatch):
    _identity(monkeypatch)
    revoked = _acct(db, provider_user_id="U1", registered=False, access_token=None, refresh_token=None)
    live = _acct(db, provider_user_id=None, access_token="b-uat", refresh_token="b-sec")
    monkeypatch.setattr(migrate.garmin, "fetch_user_id", lambda uat, secret: "U1")
    report = migrate.backfill_user_ids(db, dry_run=False)
    assert report["stopped"] is False
    assert report["collisions"] == []
    assert live.provider_user_id == "U1"
    assert revoked.provider_user_id == "U1"
    assert report["updated"][0]["account_id"] == live.id


def test_user_id_collision_stops_without_writing(db, monkeypatch):
    _identity(monkeypatch)
    owner = _acct(db, provider_user_id="U1", access_token="owner")
    first = _acct(db, provider_user_id=None, access_token="b-uat", refresh_token="b-sec")
    second = _acct(db, provider_user_id=None, access_token="c-uat", refresh_token="c-sec")
    calls = []

    def fetch(uat, secret):
        calls.append(uat)
        return "U1"

    monkeypatch.setattr(migrate.garmin, "fetch_user_id", fetch)
    report = migrate.backfill_user_ids(db, dry_run=False)
    assert report["stopped"] is True
    assert len(calls) == 1
    assert report["collisions"][0]["other_account_id"] == owner.id
    assert report["collisions"][0]["user_id"] == "U1"
    assert "U1" not in str(report["collisions"][0].get("error", ""))
    assert first.provider_user_id is None
    assert second.provider_user_id is None
    assert report["updated"] == []


def test_user_id_backfill_writes_and_bearer_for_oauth2(db, monkeypatch):
    _identity(monkeypatch)
    oauth1 = _acct(db, provider_user_id=None, access_token="uat-1", refresh_token="sec-1")
    oauth2 = _acct(
        db, provider_user_id=None, access_token="at", refresh_token="rt",
        token_expires_at=datetime.utcnow() + timedelta(hours=1),
        raw_token_json={"oauth_version": 2},
    )
    monkeypatch.setattr(migrate.garmin, "fetch_user_id", lambda uat, secret: "from-oauth1")
    monkeypatch.setattr(migrate.garmin, "fetch_user_id_bearer", lambda token: "from-bearer")
    monkeypatch.setattr(migrate, "fresh_access_token", lambda db, account: "bearer-tok")
    report = migrate.backfill_user_ids(db, dry_run=False)
    assert report["failed"] == []
    assert {row["provider_user_id"] for row in report["updated"]} == {"from-oauth1", "from-bearer"}
    assert oauth1.provider_user_id == "from-oauth1"
    assert oauth2.provider_user_id == "from-bearer"


def test_exchange_dry_run_does_not_call_garmin(db, monkeypatch):
    _acct(
        db, provider_user_id="u-oauth2", access_token="at", refresh_token="rt",
        token_expires_at=datetime.utcnow() + timedelta(hours=1),
        raw_token_json={"oauth_version": 2},
    )
    ready = _acct(db, provider_user_id="u-ready", access_token="uat", refresh_token="sec",
                  raw_token_json={"oauth_version": 1})
    _acct(db, provider_user_id=None, access_token="uat", refresh_token="sec")
    _acct(db, provider_user_id="u-empty", access_token=None, refresh_token=None)

    def boom(*a, **k):
        raise AssertionError("token-exchange was called")

    monkeypatch.setattr(migrate.garmin, "exchange_oauth1_token", boom)
    monkeypatch.setattr(migrate.time, "sleep", boom)
    report = migrate.exchange_accounts(db, dry_run=True)
    assert report["would_exchange"] == [ready.id]
    assert report["exchanged"] == []
    reasons = {row["reason"] for row in report["skipped"]}
    assert reasons == {"already_oauth2", "missing_user_id", "no_tokens"}
    assert ready.access_token == "uat"


def test_exchange_paces_and_isolates_failures(db, monkeypatch):
    _identity(monkeypatch)
    ok = _acct(
        db, provider_user_id="u-ok", access_token="uat-ok", refresh_token="sec-ok",
        raw_token_json={"oauth_version": 1},
    )
    bad = _acct(
        db, provider_user_id="u-bad", access_token="bad", refresh_token="sec-bad",
        raw_token_json={"oauth_version": 1},
    )
    sleeps = []
    calls = []

    def fake(uat, secret):
        calls.append(uat)
        if uat == "bad":
            raise RuntimeError("exchange rejected")
        return TokenResult(
            access_token="new-" + uat, refresh_token="nrt-" + uat,
            expires_at=datetime.utcnow() + timedelta(hours=1),
            scope=None, provider_user_id=None,
            raw={"access_token": "new-" + uat, "refresh_token": "nrt-" + uat,
                 "expires_in": 3600, "oauth_version": 2},
        )

    monkeypatch.setattr(migrate.garmin, "exchange_oauth1_token", fake)
    monkeypatch.setattr(migrate.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(
        migrate, "get_settings",
        lambda: get_settings().model_copy(update={"garmin_token_exchange_min_interval_seconds": 0.6}),
    )
    report = migrate.exchange_accounts(db, dry_run=False)
    assert sorted(calls) == ["bad", "uat-ok"]
    assert sleeps == [0.6]
    assert report["exchanged"] == [ok.id]
    assert report["failed"][0]["account_id"] == bad.id
    assert "exchange rejected" in report["failed"][0]["error"]
    assert ok.access_token == "new-uat-ok"
    assert ok.refresh_token == "nrt-uat-ok"
    assert ok.raw_token_json["oauth_version"] == 2
    assert ok.raw_token_json["oauth1_raw"]["oauth_token"] == "uat-ok"
    assert ok.raw_token_json["oauth1_raw"]["oauth_token_secret"] == "sec-ok"
    assert ok.raw_token_json["exchanged_from"] == "oauth1"
    assert ok.token_expires_at is not None
    assert bad.access_token == "bad" and bad.refresh_token == "sec-bad"
    assert migrate.garmin.is_oauth2(bad) is False

def test_exchange_without_refresh_token_leaves_oauth1(db, monkeypatch):
    _identity(monkeypatch)
    acct = _acct(
        db, provider_user_id="u-ok", access_token="uat-ok", refresh_token="sec-ok",
        raw_token_json={"oauth_version": 1},
    )
    monkeypatch.setattr(migrate.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        migrate.garmin, "exchange_oauth1_token",
        lambda uat, secret: TokenResult(
            access_token="new-at", refresh_token=None,
            expires_at=datetime.utcnow() + timedelta(hours=1),
            scope=None, provider_user_id=None,
            raw={"access_token": "new-at", "oauth_version": 2},
        ),
    )
    report = migrate.exchange_accounts(db, dry_run=False)
    assert report["exchanged"] == []
    assert report["failed"][0]["account_id"] == acct.id
    assert "refresh_token" in report["failed"][0]["error"]
    assert acct.access_token == "uat-ok" and acct.refresh_token == "sec-ok"
    assert migrate.garmin.is_oauth2(acct) is False


def test_exchange_rerun_skips_oauth2(db, monkeypatch):
    _identity(monkeypatch)
    ok = _acct(
        db, provider_user_id="u-ok", access_token="new-uat-ok", refresh_token="nrt-uat-ok",
        token_expires_at=datetime.utcnow() + timedelta(hours=1),
        raw_token_json={"oauth_version": 2},
    )
    bad = _acct(
        db, provider_user_id="u-bad", access_token="bad", refresh_token="sec-bad",
        raw_token_json={"oauth_version": 1},
    )
    monkeypatch.setattr(
        migrate.garmin, "exchange_oauth1_token",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("dry-run")),
    )
    report = migrate.exchange_accounts(db, dry_run=True)
    assert report["would_exchange"] == [bad.id]
    assert ok.raw_token_json["oauth_version"] == 2


def test_cli_exit_codes(monkeypatch, capsys):
    monkeypatch.setattr(migrate, "SessionLocal", lambda: type("S", (), {"close": lambda self: None})())
    monkeypatch.setattr(
        migrate, "backfill_user_ids", lambda db, dry_run: {"failed": [], "collisions": [], "dry_run": True}
    )
    assert migrate.main(["user-ids", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "dry_run" in out

    monkeypatch.setattr(
        migrate, "exchange_accounts",
        lambda db, dry_run: {"failed": [{"account_id": 1, "error": "x"}]},
    )
    assert migrate.main(["exchange", "--dry-run"]) == 1


@pytest.fixture()
def client():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def _db():
        s = TestingSession()
        try:
            yield s
        finally:
            s.close()

    seed = TestingSession()
    su = User(email="su@umn.edu", name="Su", is_superuser=True)
    seed.add(su)
    seed.commit()
    seed.refresh(su)
    seed.close()

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[require_superuser] = lambda: su
    yield TestClient(app), TestingSession
    app.dependency_overrides.clear()


def test_admin_endpoints_default_to_dry_run(client, monkeypatch):
    c, Session = client
    s = Session()
    ready = _acct(s, provider_user_id="u1", raw_token_json={"oauth_version": 1})
    missing = _acct(s, provider_user_id=None)
    ready_id, missing_id = ready.id, missing.id
    s.close()

    def boom(*a, **k):
        raise AssertionError("live Garmin call")

    monkeypatch.setattr(migrate.garmin, "exchange_oauth1_token", boom)
    monkeypatch.setattr(migrate.garmin, "fetch_user_id", boom)

    ex = c.post("/admin/garmin/oauth2/exchange")
    assert ex.status_code == 200
    body = ex.json()
    assert body["dry_run"] is True
    assert body["would_exchange"] == [ready_id]

    uid = c.post("/admin/garmin/oauth2/user-ids")
    assert uid.status_code == 200
    assert uid.json()["would_update"][0]["account_id"] == missing_id
    assert uid.json()["would_update"][0]["method"] == "oauth1"
