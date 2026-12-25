"""Garmin OAuth2 (PKCE) + mode gate. No network: HTTP and OAuth1Session are faked.

    pytest tests/test_garmin_oauth2.py
"""

import base64
import hashlib
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import garmin_backfill
from app.accounts import revoke_account
from app.config import Settings, get_settings
from app.db import Base, get_db
from app.garmin_tokens import fresh_access_token, needs_refresh, refresh_expiring_accounts
from app.main import app
from app.models import HealthData, ProviderAccount, Study, Subject
from app.providers import garmin
from app.providers.base import TokenResult


def _http(status, *, json=None, text="", headers=None):
    """httpx.Response with a request attached so raise_for_status() works."""
    kwargs = {"headers": headers, "request": httpx.Request("POST", "https://garmin.test")}
    if json is not None:
        return httpx.Response(status, json=json, **kwargs)
    return httpx.Response(status, text=text, **kwargs)


def _settings(**overrides):
    base = {
        "garmin_auth_mode": "oauth1",
        "garmin_consumer_key": "ck",
        "garmin_consumer_secret": "cs",
        "garmin_client_id": "oauth2-id",
        "garmin_client_secret": "oauth2-secret",
        "garmin_oauth_redirect_uri": "https://lnpitask.umn.edu/wearable/enroll/callback",
        "garmin_authorize_url": "https://connect.garmin.com/oauthConfirm",
        "garmin_oauth2_authorize_url": "https://connect.garmin.com/oauth2Confirm",
        "garmin_token_url": "https://diauth.garmin.com/di-oauth2-service/oauth/token",
        "garmin_token_exchange_url": "https://apis.garmin.com/partner-gateway/rest/user/token-exchange",
        "garmin_request_token_url": "https://connectapi.garmin.com/oauth-service/oauth/request_token",
        "garmin_access_token_url": "https://connectapi.garmin.com/oauth-service/oauth/access_token",
        "garmin_api_base": "https://apis.garmin.com/wellness-api/rest",
        "garmin_refresh_skew_seconds": 600,
        "garmin_refresh_token_skew_seconds": 172800,
        "garmin_backfill_max_retries": 5,
        "public_path_prefix": "",
    }
    base.update(overrides)
    return get_settings().model_copy(update=base)


def _use(monkeypatch, **overrides):
    monkeypatch.setattr(garmin, "get_settings", lambda: _settings(**overrides))


# --- config + mode --------------------------------------------------------------

def test_redirect_and_mode_defaults():
    fields = Settings.model_fields
    assert fields["garmin_oauth_redirect_uri"].default == (
        "https://lnpitask.umn.edu/wearable/enroll/callback"
    )
    assert fields["garmin_auth_mode"].default == "oauth1"
    assert fields["garmin_authorize_url"].default == "https://connect.garmin.com/oauthConfirm"
    assert fields["garmin_oauth2_authorize_url"].default == "https://connect.garmin.com/oauth2Confirm"
    assert fields["garmin_token_url"].default == (
        "https://diauth.garmin.com/di-oauth2-service/oauth/token"
    )
    assert fields["garmin_refresh_skew_seconds"].default == 600


def test_unknown_auth_mode_stays_oauth1(monkeypatch):
    _use(monkeypatch, garmin_auth_mode="nope")
    assert garmin.auth_mode() == "oauth1"


def test_client_id_falls_back_to_consumer_key():
    s = _settings(garmin_client_id="", garmin_consumer_key="ck")
    assert garmin.oauth2_client_id(s) == "ck"
    assert garmin.oauth2_client_id(_settings(garmin_client_id="explicit")) == "explicit"


def test_oauth_version_stamp_wins_over_expiry():
    oauth1 = ProviderAccount(raw_token_json={"oauth_version": 1}, token_expires_at=datetime.utcnow())
    oauth2 = ProviderAccount(raw_token_json={"oauth_version": 2}, token_expires_at=None)
    legacy = ProviderAccount(raw_token_json=None, token_expires_at=None)
    inferred = ProviderAccount(raw_token_json={}, token_expires_at=datetime.utcnow())
    assert garmin.is_oauth2(oauth1) is False
    assert garmin.is_oauth2(oauth2) is True
    assert garmin.is_oauth2(legacy) is False
    assert garmin.is_oauth2(inferred) is True


# --- PKCE authorize -------------------------------------------------------------

def test_start_oauth2_is_s256_pkce(monkeypatch):
    _use(monkeypatch, garmin_auth_mode="oauth2")
    monkeypatch.setattr(
        garmin, "OAuth1Session", lambda *a, **k: (_ for _ in ()).throw(AssertionError("oauth1"))
    )
    url, state, verifier = garmin.start_auth()
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    q = parse_qs(urlparse(url).query)
    assert url.startswith("https://connect.garmin.com/oauth2Confirm?")
    assert q["response_type"] == ["code"]
    assert q["client_id"] == ["oauth2-id"]
    assert q["code_challenge_method"] == ["S256"]
    assert q["code_challenge"] == [challenge]
    assert q["state"] == [state]
    assert q["redirect_uri"] == ["https://lnpitask.umn.edu/wearable/enroll/callback"]
    assert "scope" not in q
    assert 43 <= len(verifier) <= 128


def test_start_oauth1_still_uses_request_token(monkeypatch):
    _use(monkeypatch, garmin_auth_mode="oauth1")
    seen = {}

    class Sess:
        def __init__(self, key, client_secret=None, callback_uri=None):
            seen["callback"] = callback_uri
            seen["key"] = key

        def fetch_request_token(self, url):
            seen["request_url"] = url
            return {"oauth_token": "req-tok", "oauth_token_secret": "req-sec"}

        def authorization_url(self, url):
            seen["authorize"] = url
            return url + "?oauth_token=req-tok"

    monkeypatch.setattr(garmin, "OAuth1Session", Sess)
    url, token, secret = garmin.start_auth()
    assert token == "req-tok" and secret == "req-sec"
    assert seen["authorize"] == "https://connect.garmin.com/oauthConfirm"
    assert seen["callback"] == "https://lnpitask.umn.edu/wearable/enroll/callback"
    assert "oauth2Confirm" not in url
    assert url.startswith("https://connect.garmin.com/oauthConfirm?")


def test_oauth1_exchange_stamps_version(monkeypatch):
    _use(monkeypatch)

    class Sess:
        def __init__(self, *a, **k):
            pass

        def fetch_access_token(self, url):
            return {"oauth_token": "uat", "oauth_token_secret": "sec"}

    monkeypatch.setattr(garmin, "OAuth1Session", Sess)
    monkeypatch.setattr(garmin, "fetch_user_id", lambda uat, secret: "user-9")
    result = garmin.exchange("req", "ver", "rsec")
    assert result.access_token == "uat"
    assert result.refresh_token == "sec"
    assert result.expires_at is None
    assert result.provider_user_id == "user-9"
    assert result.raw["oauth_version"] == 1


# --- token endpoint -------------------------------------------------------------

def _token_json(**extra):
    body = {
        "access_token": "at",
        "refresh_token": "rt",
        "expires_in": 86400,
        "refresh_token_expires_in": 7775998,
        "token_type": "bearer",
    }
    body.update(extra)
    return body


def test_exchange_code_posts_pkce_form_and_stores_permissions_verbatim(monkeypatch):
    _use(monkeypatch)
    posts = []

    def post(url, data=None, timeout=None):
        posts.append((url, dict(data)))
        return _http(200, json=_token_json())

    def get(url, headers=None, timeout=None, params=None):
        assert headers["Authorization"] == "Bearer at"
        if url.endswith("/user/id"):
            return _http(200, json={"userId": "g-1"})
        if url.endswith("/user/permissions"):
            # Shape is unconfirmed — whatever JSON comes back is stored as-is.
            return _http(200, json={"unparsed": True, "items": [1]})
        raise AssertionError(url)

    monkeypatch.setattr(garmin.httpx, "post", post)
    monkeypatch.setattr(garmin.httpx, "get", get)
    before = datetime.utcnow()
    result = garmin.exchange_code("auth-code", "verifier")
    assert posts[0][0].endswith("/oauth/token")
    form = posts[0][1]
    assert form["grant_type"] == "authorization_code"
    assert form["client_id"] == "oauth2-id"
    assert form["client_secret"] == "oauth2-secret"
    assert form["code"] == "auth-code"
    assert form["code_verifier"] == "verifier"
    assert form["redirect_uri"] == "https://lnpitask.umn.edu/wearable/enroll/callback"
    assert result.provider_user_id == "g-1"
    assert result.refresh_token == "rt"
    assert result.raw["oauth_version"] == 2
    assert result.raw["permissions"] == {"unparsed": True, "items": [1]}
    assert result.raw["refresh_token_expires_at"]
    assert before + timedelta(seconds=86390) <= result.expires_at <= datetime.utcnow() + timedelta(seconds=86400)


def test_refresh_rotates_and_invalid_grant_is_revoked(monkeypatch):
    _use(monkeypatch)
    seen = {}

    def post(url, data=None, timeout=None):
        seen["data"] = dict(data)
        return _http(200, json=_token_json(access_token="new-at", refresh_token="new-rt", expires_in=1000))

    monkeypatch.setattr(garmin.httpx, "post", post)
    result = garmin.refresh("old-rt")
    assert seen["data"]["grant_type"] == "refresh_token"
    assert seen["data"]["refresh_token"] == "old-rt"
    assert seen["data"]["client_id"] == "oauth2-id"
    assert seen["data"]["client_secret"] == "oauth2-secret"
    assert result.access_token == "new-at" and result.refresh_token == "new-rt"
    assert result.raw["oauth_version"] == 2

    monkeypatch.setattr(
        garmin.httpx, "post",
        lambda *a, **k: _http(400, text='{"error":"invalid_grant"}'),
    )
    with pytest.raises(garmin.GrantRevokedError):
        garmin.refresh("old-rt")

    monkeypatch.setattr(
        garmin.httpx, "post", lambda *a, **k: _http(401, text="nope")
    )
    with pytest.raises(garmin.GrantRevokedError):
        garmin.refresh("old-rt")


def test_bearer_user_calls_and_oauth1_deregister_still_signs(monkeypatch):
    _use(monkeypatch)
    seen = {}

    def get(url, headers=None, timeout=None, params=None):
        seen["get"] = (url, headers)
        return _http(200, json={"userId": 42})

    def delete(url, headers=None, timeout=None):
        seen["delete"] = (url, headers)
        return _http(204)

    monkeypatch.setattr(garmin.httpx, "get", get)
    monkeypatch.setattr(garmin.httpx, "delete", delete)
    assert garmin.fetch_user_id_bearer("tok") == "42"
    assert seen["get"][1]["Authorization"] == "Bearer tok"
    garmin.deregister("tok", bearer=True)
    assert seen["delete"][1]["Authorization"] == "Bearer tok"

    calls = []

    class Sess:
        def delete(self, url, timeout=None):
            calls.append(url)
            return type("R", (), {"status_code": 404, "raise_for_status": lambda self: None})()

    monkeypatch.setattr(garmin, "_user_session", lambda u, s: Sess())
    garmin.deregister("uat", "sec")
    assert calls[0].endswith("/user/registration")


def test_request_backfill_bearer_retries_429(monkeypatch):
    _use(monkeypatch)
    waits = []
    headers_seen = []
    monkeypatch.setattr(garmin.time, "sleep", lambda s: waits.append(s))

    def get(url, params=None, headers=None, timeout=None):
        headers_seen.append(headers)
        if not waits:
            return _http(429, headers={"Retry-After": "4"})
        return _http(202)

    monkeypatch.setattr(garmin.httpx, "get", get)
    assert garmin.request_backfill("at", None, "dailies", 1, 2, bearer=True) == 202
    assert waits == [4.0]
    assert headers_seen[0]["Authorization"] == "Bearer at"


def test_token_exchange_parser_does_not_leak_values():
    assert garmin.parse_token_exchange_body(
        {"access_token": "at", "refresh_token": "rt", "expires_in": 10}
    )["access_token"] == "at"
    nested = garmin.parse_token_exchange_body({"wrapper": {"access_token": "at", "refresh_token": "rt"}})
    assert nested["access_token"] == "at"
    with pytest.raises(ValueError) as missing:
        garmin.parse_token_exchange_body({"weird": "secret-value"})
    assert "weird" in str(missing.value)
    assert "secret-value" not in str(missing.value)
    with pytest.raises(ValueError) as many:
        garmin.parse_token_exchange_body({
            "a": {"access_token": "one"},
            "b": {"access_token": "two"},
        })
    assert "secret" not in str(many.value)
    assert "one" not in str(many.value) and "two" not in str(many.value)


def test_exchange_oauth1_token_parses_and_retries(monkeypatch):
    _use(monkeypatch)
    calls = {"n": 0}

    class Sess:
        def post(self, url, timeout=None):
            calls["n"] += 1
            calls["url"] = url
            if calls["n"] == 1:
                return _http(429, headers={"Retry-After": "2"})
            return _http(200, json={
                "data": {"access_token": "at2", "refresh_token": "rt2", "expires_in": 30},
            })

    monkeypatch.setattr(garmin, "_user_session", lambda u, s: Sess())
    monkeypatch.setattr(garmin.time, "sleep", lambda s: calls.setdefault("slept", s))
    result = garmin.exchange_oauth1_token("uat", "sec")
    assert calls["url"].endswith("/user/token-exchange")
    assert calls["slept"] == 2.0
    assert result.access_token == "at2" and result.refresh_token == "rt2"
    assert result.raw["oauth_version"] == 2
    assert result.raw["token_exchange"] is True
    assert "data" in result.raw["token_exchange_top_level_keys"]

    class Denied:
        def post(self, url, timeout=None):
            return _http(400, text='{"error":"invalid_grant"}')

    monkeypatch.setattr(garmin, "_user_session", lambda u, s: Denied())
    with pytest.raises(RuntimeError, match="HTTP 400"):
        garmin.exchange_oauth1_token("uat", "sec")


# --- refresh persistence --------------------------------------------------------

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
    fields = {"provider": "garmin", "registered": True}
    fields.update(kw)
    acct = ProviderAccount(subject_id=subj.id, **fields)
    db.add(acct)
    db.commit()
    return acct


def test_fresh_token_commits_rotated_refresh_and_keeps_bookkeeping(db, monkeypatch):
    acct = _acct(
        db,
        access_token="at",
        refresh_token="old-rt",
        token_expires_at=datetime.utcnow() - timedelta(minutes=1),
        raw_token_json={
            "oauth_version": 2,
            "oauth1_raw": {"oauth_token": "old-uat"},
            "permissions": {"keep": True},
        },
    )
    commits = []
    real = db.commit

    def commit():
        commits.append(acct.refresh_token)
        return real()

    db.commit = commit
    monkeypatch.setattr("app.garmin_tokens.decrypt", lambda v: v)
    monkeypatch.setattr("app.garmin_tokens.encrypt", lambda v: v)
    monkeypatch.setattr(
        "app.garmin_tokens.garmin.refresh",
        lambda rt: TokenResult(
            access_token="at2", refresh_token="rt2",
            expires_at=datetime.utcnow() + timedelta(hours=1),
            scope=None, provider_user_id=None,
            raw={"access_token": "at2", "refresh_token": "rt2", "expires_in": 3600, "oauth_version": 2},
        ),
    )
    assert fresh_access_token(db, acct) == "at2"
    assert acct.refresh_token == "rt2"
    assert commits[-1] == "rt2"
    assert acct.raw_token_json["oauth1_raw"]["oauth_token"] == "old-uat"
    assert acct.raw_token_json["permissions"] == {"keep": True}
    assert acct.raw_token_json["oauth_version"] == 2


def test_fresh_token_skips_refresh_outside_skew_and_keeps_token_if_omitted(db, monkeypatch):
    later = datetime.utcnow() + timedelta(hours=5)
    acct = _acct(
        db, access_token="at", refresh_token="rt", token_expires_at=later,
        raw_token_json={"oauth_version": 2},
    )
    monkeypatch.setattr("app.garmin_tokens.decrypt", lambda v: v)
    monkeypatch.setattr(
        "app.garmin_tokens.garmin.refresh",
        lambda rt: (_ for _ in ()).throw(AssertionError("should not refresh")),
    )
    assert fresh_access_token(db, acct) == "at"

    acct.token_expires_at = datetime.utcnow() - timedelta(seconds=1)
    db.commit()
    monkeypatch.setattr(
        "app.garmin_tokens.garmin.refresh",
        lambda rt: TokenResult(
            access_token="at3", refresh_token=None, expires_at=later,
            scope=None, provider_user_id=None, raw={"access_token": "at3", "oauth_version": 2},
        ),
    )
    monkeypatch.setattr("app.garmin_tokens.encrypt", lambda v: v)
    assert fresh_access_token(db, acct) == "at3"
    assert acct.refresh_token == "rt"  # omitted refresh token does not wipe the stored one

    acct.token_expires_at = datetime.utcnow() - timedelta(seconds=1)
    db.commit()
    monkeypatch.setattr(
        "app.garmin_tokens.garmin.refresh",
        lambda rt: TokenResult(
            access_token="at4", refresh_token="rt4", expires_at=None,
            scope=None, provider_user_id=None,
            raw={"access_token": "at4", "refresh_token": "rt4", "oauth_version": 2},
        ),
    )
    assert fresh_access_token(db, acct) == "at4"
    assert acct.token_expires_at is None
    monkeypatch.setattr(
        "app.garmin_tokens.garmin.refresh",
        lambda rt: (_ for _ in ()).throw(AssertionError("should not refresh again")),
    )
    assert fresh_access_token(db, acct) == "at4"

    still_valid = datetime.utcnow() + timedelta(hours=5)
    soon = (datetime.utcnow() + timedelta(hours=1)).isoformat(timespec="seconds")
    acct.access_token = "at5"
    acct.refresh_token = "rt5"
    acct.token_expires_at = still_valid
    acct.raw_token_json = {"oauth_version": 2, "refresh_token_expires_at": soon}
    db.commit()
    monkeypatch.setattr(
        "app.garmin_tokens.garmin.refresh",
        lambda rt: TokenResult(
            access_token="at6", refresh_token="rt6", expires_at=None,
            scope=None, provider_user_id=None,
            raw={"access_token": "at6", "refresh_token": "rt6", "oauth_version": 2},
        ),
    )
    assert fresh_access_token(db, acct) == "at6"
    assert acct.token_expires_at == still_valid


def test_reload_sees_tokens_rotated_by_another_session(db, monkeypatch):
    """A session that already loaded the row must re-read after another writer rotates."""
    acct = _acct(
        db, access_token="old-at", refresh_token="old-rt",
        token_expires_at=datetime.utcnow() - timedelta(minutes=1),
        raw_token_json={"oauth_version": 2},
    )
    Other = sessionmaker(bind=db.get_bind(), autoflush=False, expire_on_commit=False)
    other = Other()
    row = other.get(ProviderAccount, acct.id)
    row.access_token = "new-at"
    row.refresh_token = "new-rt"
    row.token_expires_at = datetime.utcnow() + timedelta(hours=5)
    other.commit()
    other.close()

    monkeypatch.setattr("app.garmin_tokens.decrypt", lambda v: v)
    monkeypatch.setattr(
        "app.garmin_tokens.garmin.refresh",
        lambda rt: (_ for _ in ()).throw(AssertionError(f"spent refresh {rt}")),
    )
    assert acct.refresh_token == "old-rt"
    assert fresh_access_token(db, acct) == "new-at"
    db.refresh(acct)
    assert acct.refresh_token == "new-rt"


def test_unexpired_access_token_used_when_refresh_token_missing(db, monkeypatch):
    acct = _acct(
        db, access_token="still-good", refresh_token=None,
        token_expires_at=datetime.utcnow() + timedelta(minutes=2),
        raw_token_json={"oauth_version": 2},
    )
    monkeypatch.setattr("app.garmin_tokens.decrypt", lambda v: v)
    monkeypatch.setattr(
        "app.garmin_tokens.garmin.refresh",
        lambda rt: (_ for _ in ()).throw(AssertionError("refresh")),
    )
    assert fresh_access_token(db, acct) == "still-good"
    assert acct.registered is True


def test_missing_refresh_token_does_not_revoke(db, monkeypatch):
    acct = _acct(
        db, access_token="still-here", refresh_token=None,
        token_expires_at=datetime.utcnow() - timedelta(minutes=1),
        raw_token_json={"oauth_version": 2}, provider_user_id="u-bare",
    )
    monkeypatch.setattr("app.garmin_tokens.decrypt", lambda v: v)
    monkeypatch.setattr(
        "app.garmin_tokens.garmin.refresh",
        lambda rt: (_ for _ in ()).throw(AssertionError("refresh")),
    )
    result = refresh_expiring_accounts(db)
    assert result["revoked"] == 0
    assert result["errors"] == 1
    assert acct.registered is True
    assert acct.access_token == "still-here"


def test_valid_token_does_not_undo_earlier_revokes(db, monkeypatch):
    """revoke_subject marks each device, then commits once. A still-valid Garmin token
    must not roll that back after the provider has already been told to disconnect."""
    earlier = _acct(db, provider="fitbit_gh", access_token="fit-at", refresh_token="fit-rt")
    garmin_acct = _acct(
        db, access_token="g-at", refresh_token="g-rt",
        token_expires_at=datetime.utcnow() + timedelta(hours=5),
        raw_token_json={"oauth_version": 2}, provider_user_id="g1",
    )
    earlier.registered = False
    earlier.access_token = None
    monkeypatch.setattr("app.garmin_tokens.decrypt", lambda v: v)
    assert fresh_access_token(db, garmin_acct) == "g-at"
    assert earlier.registered is False
    assert earlier.access_token is None


def test_invalid_grant_does_not_undo_earlier_revokes(db, monkeypatch):
    earlier = _acct(db, provider="fitbit_gh", access_token="fit-at", refresh_token="fit-rt")
    garmin_acct = _acct(
        db, access_token="g-at", refresh_token="g-rt",
        token_expires_at=datetime.utcnow() - timedelta(minutes=1),
        raw_token_json={"oauth_version": 2}, provider_user_id="g2",
    )
    earlier.registered = False
    earlier.access_token = None
    monkeypatch.setattr("app.garmin_tokens.decrypt", lambda v: v)
    monkeypatch.setattr(
        "app.garmin_tokens.garmin.refresh",
        lambda _rt: (_ for _ in ()).throw(garmin.GrantRevokedError("gone")),
    )
    with pytest.raises(garmin.GrantRevokedError):
        fresh_access_token(db, garmin_acct)
    assert earlier.registered is False
    assert earlier.access_token is None


def test_lost_refresh_race_uses_the_winning_token(monkeypatch):
    acct = ProviderAccount(
        id=5, provider="garmin", registered=True, access_token="old-at", refresh_token="old-rt",
        token_expires_at=datetime.utcnow() - timedelta(minutes=1),
        raw_token_json={"oauth_version": 2},
    )

    class DB:
        def get_bind(self):
            return type("B", (), {"dialect": type("D", (), {"name": "mysql"})()})()

        def scalar(self, _stmt):
            return acct

        def commit(self):
            # Ending our transaction is what makes the other writer's token visible.
            acct.refresh_token = "winner-rt"
            acct.access_token = "winner-at"

        def get(self, _model, pk):
            assert pk == 5
            return acct

        def rollback(self):
            raise AssertionError("must not roll back the caller's session")

    monkeypatch.setattr("app.garmin_tokens.decrypt", lambda v: v)

    def refresh(_rt):
        raise garmin.GrantRevokedError("spent by the other caller")

    monkeypatch.setattr("app.garmin_tokens.garmin.refresh", refresh)
    assert fresh_access_token(DB(), acct, force=True) == "winner-at"
    assert acct.registered is True


def test_exchange_code_refuses_missing_refresh_token(monkeypatch):
    _use(monkeypatch)

    def post(url, data=None, timeout=None):
        return _http(200, json={"access_token": "at", "expires_in": 60})

    monkeypatch.setattr(garmin.httpx, "post", post)
    with pytest.raises(ValueError, match="refresh_token"):
        garmin.exchange_code("auth-code", "verifier")


def test_token_exchange_refuses_missing_refresh_token(monkeypatch):
    _use(monkeypatch)

    class Sess:
        def post(self, url, timeout=None):
            return _http(200, json={"access_token": "at", "expires_in": 60})

    monkeypatch.setattr(garmin, "_user_session", lambda u, s: Sess())
    with pytest.raises(ValueError, match="refresh_token"):
        garmin.exchange_oauth1_token("uat", "sec")


def test_needs_refresh_honors_refresh_token_expiry_bookkeeping():
    soon = (datetime.utcnow() + timedelta(hours=1)).isoformat(timespec="seconds")
    acct = ProviderAccount(
        token_expires_at=datetime.utcnow() + timedelta(hours=5),
        raw_token_json={"oauth_version": 2, "refresh_token_expires_at": soon},
    )
    assert needs_refresh(acct) is True
    oauth1 = ProviderAccount(token_expires_at=None, raw_token_json={"oauth_version": 1})
    assert needs_refresh(oauth1) is False
    unknown_expiry = ProviderAccount(
        token_expires_at=None, raw_token_json={"oauth_version": 2},
    )
    assert needs_refresh(unknown_expiry) is False


def test_sweep_refreshes_due_oauth2_and_revokes_invalid_grant(db, monkeypatch):
    oauth1 = _acct(db, access_token="uat", refresh_token="sec", provider_user_id="u1")
    due = _acct(
        db, access_token="at", refresh_token="live",
        token_expires_at=datetime.utcnow() - timedelta(minutes=1),
        raw_token_json={"oauth_version": 2}, provider_user_id="u2",
    )
    fresh = _acct(
        db, access_token="at-fresh", refresh_token="fresh-rt",
        token_expires_at=datetime.utcnow() + timedelta(hours=5),
        raw_token_json={"oauth_version": 2}, provider_user_id="u3",
    )
    dead = _acct(
        db, access_token="at-dead", refresh_token="dead",
        token_expires_at=datetime.utcnow() - timedelta(minutes=1),
        raw_token_json={"oauth_version": 2}, provider_user_id="u4",
    )
    monkeypatch.setattr("app.garmin_tokens.decrypt", lambda v: v)
    monkeypatch.setattr("app.garmin_tokens.encrypt", lambda v: v)

    def refresh(rt):
        if rt == "dead":
            raise garmin.GrantRevokedError("gone")
        return TokenResult(
            access_token="new-" + rt, refresh_token="rot-" + rt,
            expires_at=datetime.utcnow() + timedelta(days=1),
            scope=None, provider_user_id=None,
            raw={"access_token": "new-" + rt, "refresh_token": "rot-" + rt, "oauth_version": 2},
        )

    monkeypatch.setattr("app.garmin_tokens.garmin.refresh", refresh)
    result = refresh_expiring_accounts(db)
    assert result["refreshed"] == 1
    assert result["revoked"] == 1
    assert result["errors"] == 0
    assert result["skipped"] == 2
    assert due.refresh_token == "rot-live"
    assert fresh.refresh_token == "fresh-rt"
    assert oauth1.refresh_token == "sec" and oauth1.registered is True
    assert dead.registered is False
    assert dead.access_token is None and dead.refresh_token is None
    assert dead.provider_user_id == "u4"


def test_backfill_oauth2_uses_bearer_and_oauth1_path_unchanged(monkeypatch):
    oauth2 = ProviderAccount(
        id=3, provider="garmin", registered=True, access_token="at", refresh_token="rt",
        raw_token_json={"oauth_version": 2},
        token_expires_at=datetime.utcnow() + timedelta(hours=2),
    )
    calls = []
    monkeypatch.setattr(garmin_backfill.time, "sleep", lambda *_: None)
    monkeypatch.setattr(
        "app.garmin_tokens.fresh_access_token", lambda db, account, force=False: "fresh-at"
    )

    def fake(uat, secret, summary_type, start, end, bearer=False):
        calls.append((uat, secret, bearer))
        return 202

    monkeypatch.setattr(garmin_backfill.garmin, "request_backfill", fake)
    garmin_backfill.backfill_account(None, oauth2, datetime.utcnow().date(), datetime.utcnow().date(), types=["dailies"])
    assert calls == [("fresh-at", None, True)]

    oauth1 = ProviderAccount(
        id=4, provider="garmin", registered=True, access_token="uat", refresh_token="sec",
    )
    calls.clear()
    monkeypatch.setattr(garmin_backfill, "decrypt", lambda v: v)
    garmin_backfill.backfill_account(None, oauth1, datetime.utcnow().date(), datetime.utcnow().date(), types=["dailies"])
    assert calls == [("uat", "sec", False)]


def test_revoke_dispatches_bearer_or_hmac(monkeypatch):
    oauth2 = ProviderAccount(
        provider="garmin", registered=True, access_token="at", refresh_token="rt",
        raw_token_json={"oauth_version": 2}, token_expires_at=datetime.utcnow(),
    )
    calls = []

    def dereg(token, secret=None, *, bearer=False):
        calls.append((token, secret, bearer))

    monkeypatch.setattr("app.garmin_tokens.fresh_access_token", lambda db, account, force=False: "bearer-tok")
    monkeypatch.setattr("app.accounts.garmin.deregister", dereg)
    monkeypatch.setattr("app.accounts.mark_revoked", lambda db, acct, **k: None)
    assert revoke_account(None, oauth2) is True
    assert calls == [("bearer-tok", None, True)]

    oauth1 = ProviderAccount(
        provider="garmin", registered=True, access_token="enc-uat", refresh_token="enc-sec",
    )
    calls.clear()
    monkeypatch.setattr("app.accounts.decrypt", lambda v: v.removeprefix("enc-"))
    assert revoke_account(None, oauth1) is True
    assert calls == [("uat", "sec", False)]


# --- enroll + webhooks ----------------------------------------------------------

@pytest.fixture()
def client(monkeypatch):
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

    app.dependency_overrides[get_db] = _db
    from app.db import get_webhook_db

    app.dependency_overrides[get_webhook_db] = _db
    monkeypatch.setattr("app.routers.enroll.encrypt", lambda v: v)
    yield TestClient(app), TestingSession
    app.dependency_overrides.clear()


def _seed(db, *, provider="garmin", **kw):
    study = Study(name="S", provider=provider)
    db.add(study)
    db.flush()
    subj = Subject(study_id=study.id, status="pending")
    db.add(subj)
    db.flush()
    fields = {"provider": provider, "registered": False}
    fields.update(kw)
    acct = ProviderAccount(subject_id=subj.id, **fields)
    db.add(acct)
    db.commit()
    return acct


def test_enroll_start_respects_auth_mode(client, monkeypatch):
    c, Session = client
    s = Session()
    _seed(s, entry_code="GARM01")
    s.close()

    class Sess:
        def __init__(self, *a, **k):
            pass

        def fetch_request_token(self, url):
            return {"oauth_token": "req-tok", "oauth_token_secret": "req-sec"}

        def authorization_url(self, url):
            return url + "?oauth_token=req-tok"

    monkeypatch.setattr(garmin, "OAuth1Session", Sess)
    _use(monkeypatch, garmin_auth_mode="oauth1")
    r = c.post("/enroll/start", data={"entry_code": "garm01"}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"].startswith("https://connect.garmin.com/oauthConfirm?")
    assert "oauth2Confirm" not in r.headers["location"]
    s = Session()
    acct = s.scalar(select(ProviderAccount).where(ProviderAccount.entry_code == "GARM01"))
    assert acct.state == "req-tok" and acct.code_verifier == "req-sec"
    acct.registered = False
    acct.state = None
    acct.code_verifier = None
    s.commit()
    s.close()

    monkeypatch.setattr(
        garmin, "OAuth1Session", lambda *a, **k: (_ for _ in ()).throw(AssertionError("oauth1 used"))
    )
    _use(monkeypatch, garmin_auth_mode="oauth2")
    r = c.post("/enroll/start", data={"entry_code": "GARM01"}, follow_redirects=False)
    assert r.status_code == 303
    loc = r.headers["location"]
    assert loc.startswith("https://connect.garmin.com/oauth2Confirm?")
    q = parse_qs(urlparse(loc).query)
    assert q["code_challenge_method"] == ["S256"]
    assert q["code_challenge"]
    s = Session()
    acct = s.scalar(select(ProviderAccount).where(ProviderAccount.entry_code == "GARM01"))
    assert acct.state == q["state"][0]
    assert acct.code_verifier
    s.close()


def test_callback_routes_garmin_code_state_and_keeps_oauth1(client, monkeypatch):
    c, Session = client
    s = Session()
    g = _seed(s, state="g-state", code_verifier="pkce-ver", provider_user_id="keep-me")
    fit = _seed(s, provider="fitbit_gh", state="google-state", code_verifier="cv")
    _seed(s, provider="oura", state="oura-state")
    g_id, fit_id = g.id, fit.id
    # OAuth1 in-flight row (separate subject/code).
    oauth1 = _seed(s, entry_code="OLD1", state="req-tok", code_verifier="req-sec")
    oauth1_id = oauth1.id
    s.close()

    import app.routers.enroll as enroll_module

    monkeypatch.setattr(
        garmin, "exchange_code",
        lambda code, verifier: TokenResult(
            access_token="gat", refresh_token="grt",
            expires_at=datetime.utcnow() + timedelta(hours=12),
            scope=None, provider_user_id=None,
            raw={"access_token": "gat", "refresh_token": "grt", "expires_in": 43200, "oauth_version": 2,
                 "permissions": {"unparsed": True}},
        ),
    )
    monkeypatch.setattr(
        enroll_module.fitbit_gh, "exchange",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("fitbit exchange")),
    )
    monkeypatch.setattr(
        enroll_module.oura, "exchange",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("oura exchange")),
    )

    r = c.get("/enroll/callback", params={"code": "abc", "state": "g-state"})
    assert r.status_code == 200 and "Garmin" in r.text
    s = Session()
    acct = s.get(ProviderAccount, g_id)
    assert acct.registered is True
    assert acct.access_token == "gat" and acct.refresh_token == "grt"
    assert acct.provider_user_id == "keep-me"
    assert acct.token_expires_at is not None
    assert acct.raw_token_json["oauth_version"] == 2
    assert acct.raw_token_json["permissions"] == {"unparsed": True}
    assert acct.state is None and acct.code_verifier is None
    assert s.get(Subject, acct.subject_id).status == "registered"
    s.close()

    # Fitbit code+state still hits Fitbit, not Garmin.
    called = {}

    def _fit_exchange(*a, **k):
        called["fitbit"] = True
        return TokenResult(
            access_token="fat", refresh_token="frt",
            expires_at=datetime.utcnow() + timedelta(hours=1),
            scope="s", provider_user_id="fsub", raw={"access_token": "fat"},
        )

    monkeypatch.setattr(enroll_module.fitbit_gh, "exchange", _fit_exchange)
    monkeypatch.setattr(
        garmin, "exchange_code",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("garmin exchange_code")),
    )
    r = c.get("/enroll/callback", params={"code": "gcode", "state": "google-state"})
    assert r.status_code == 200 and "Fitbit" in r.text
    assert called.get("fitbit") is True
    s = Session()
    assert s.get(ProviderAccount, fit_id).access_token == "fat"
    s.close()

    # Oura still dispatches on provider (exchange patched to a result below).
    monkeypatch.setattr(
        enroll_module.oura, "exchange",
        lambda code: TokenResult(
            access_token="oat", refresh_token="ort",
            expires_at=datetime.utcnow() + timedelta(hours=1),
            scope=None, provider_user_id="ou", raw={"access_token": "oat"},
        ),
    )
    r = c.get("/enroll/callback", params={"code": "ocode", "state": "oura-state"})
    assert r.status_code == 200 and "Oura" in r.text

    # OAuth1 callback still completes even if the mode is already oauth2.
    _use(monkeypatch, garmin_auth_mode="oauth2")
    monkeypatch.setattr(
        garmin, "exchange",
        lambda *a, **k: TokenResult(
            access_token="uat", refresh_token="sec", expires_at=None,
            scope=None, provider_user_id="gid-old",
            raw={"oauth_token": "uat", "oauth_token_secret": "sec", "oauth_version": 1},
        ),
    )
    r = c.get("/enroll/callback", params={"oauth_token": "req-tok", "oauth_verifier": "ver"})
    assert r.status_code == 200 and "Garmin" in r.text
    s = Session()
    old = s.get(ProviderAccount, oauth1_id)
    assert old.registered is True
    assert old.access_token == "uat" and old.refresh_token == "sec"
    assert old.token_expires_at is None
    assert old.raw_token_json["oauth_version"] == 1
    assert old.provider_user_id == "gid-old"
    s.close()


def test_permissions_webhook_stores_event_and_deregister_still_revokes(client):
    c, Session = client
    s = Session()
    acct = _seed(s, registered=True, provider_user_id="U9", access_token="at", refresh_token="rt")
    acct_id = acct.id
    s.close()

    body = {"userPermissionsChange": [{"userId": "U9", "unknown": {"keep": True}}]}
    r = c.post("/webhooks/garmin/userPermissionsChange", json=body)
    assert r.status_code == 200
    s = Session()
    row = s.get(ProviderAccount, acct_id)
    assert row.registered is True
    assert row.access_token == "at"
    assert row.raw_token_json["permissions_event"]["unknown"] == {"keep": True}
    landed = s.scalar(select(HealthData).where(HealthData.datatype == "userPermissionsChange"))
    assert landed is not None and landed.provider_account_id == acct_id
    s.close()

    # A refresh that committed after this session loaded the row must survive the
    # permissions write. Hold a stale instance, let another session store bookkeeping,
    # then persist the event.
    s = Session()
    stale = s.get(ProviderAccount, acct_id)
    stale.raw_token_json = {"oauth_version": 2, "permissions": {"old": True}}
    s.commit()
    other = Session()
    current = other.get(ProviderAccount, acct_id)
    current.raw_token_json = {
        "oauth_version": 2,
        "refresh_token_expires_at": "2026-12-31T00:00:00",
        "oauth1_raw": {"oauth_token": "keep"},
    }
    other.commit()
    other.close()
    from app.routers.webhooks import _garmin_store_permissions

    _garmin_store_permissions(
        s, "userPermissionsChange",
        {"userPermissionsChange": [{"userId": "U9", "later": True}]},
    )
    s.close()
    s = Session()
    row = s.get(ProviderAccount, acct_id)
    assert row.raw_token_json["permissions_event"]["later"] is True
    assert row.raw_token_json["refresh_token_expires_at"] == "2026-12-31T00:00:00"
    assert row.raw_token_json["oauth1_raw"] == {"oauth_token": "keep"}
    s.close()

    s = Session()
    unbound = _seed(s, entry_code="BIND1", registered=True, provider_user_id=None)
    unbound_id = unbound.id
    s.close()
    r = c.post(
        "/webhooks/garmin/userPermissionsChange",
        json={"userPermissionsChange": [{"userId": "U-BIND", "bound": True}]},
    )
    assert r.status_code == 200
    s = Session()
    row = s.get(ProviderAccount, unbound_id)
    assert row.provider_user_id == "U-BIND"
    assert row.raw_token_json["permissions_event"]["bound"] is True
    s.close()

    r = c.post("/webhooks/garmin/deregistrations", json={"deregistrations": [{"userId": "U9"}]})
    assert r.status_code == 200
    s = Session()
    row = s.get(ProviderAccount, acct_id)
    assert row.registered is False
    assert row.access_token is None
    assert row.provider_user_id == "U9"
    s.close()
