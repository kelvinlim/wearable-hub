"""Garmin Health provider: OAuth 1.0a (default) and OAuth 2.0 PKCE, plus user API calls.

Push ingest does not use these tokens. Garmin POSTs values to `/webhooks/garmin/{datatype}`
and `app/garmin_ingest.py` matches `userId`. This module is enrollment, refresh, identity,
deregistration, backfill, and the OAuth1→OAuth2 token exchange.

Two handshakes, selected by `GARMIN_AUTH_MODE` (`oauth1` default, `oauth2`):

  - **OAuth 1.0a** — 3-legged HMAC-SHA1 (`requests-oauthlib`). No refresh, no expiry.
    `state` / `code_verifier` hold the request token / secret during the handshake.
    `access_token` is the user access token (UAT); `refresh_token` is the token secret.
  - **OAuth 2.0** — authorization code + PKCE S256 + `client_secret` on the token POST.
    Same columns as Fitbit/Oura: `state` + PKCE verifier, then access + rotating refresh
    and `token_expires_at` from `expires_in`. Refresh tokens rotate; callers commit the
    new pair before any further Garmin call (`app/garmin_tokens.py`).

Which *stored* token a row holds is per account, not the mode flag, so OAuth1 and OAuth2
rows both work during the 30-day overlap after token-exchange. The discriminator is
`raw_token_json["oauth_version"]` (1 or 2). Legacy rows have no stamp and a null
`token_expires_at`; those are OAuth1. Do not sniff token string shape.

Outbound user calls (`/user/id`, `/user/permissions`, `/user/registration`, `/backfill`)
use `Authorization: Bearer` when the account is OAuth2, and OAuth1 HMAC otherwise.
`_user_session` stays for HMAC (token-exchange and the OAuth1 user calls).

Unknowns (token-exchange body, permissions JSON, which token host answers) are marked
`TODO(garmin-oauth2)` and are not filled in with guessed field names.
"""

import logging
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx
from requests_oauthlib import OAuth1Session

from app.config import get_settings
from app.providers.base import TokenResult
from app.providers.fitbit_gh import generate_pkce, generate_state

log = logging.getLogger(__name__)

NAME = "garmin"

AUTH_OAUTH1 = "oauth1"
AUTH_OAUTH2 = "oauth2"
OAUTH_VERSION_1 = 1
OAUTH_VERSION_2 = 2

_TIMEOUT = 30.0
# 429 backoff for backfill and token-exchange: exponential from this base, capped, unless
# the response carries a Retry-After (which we honor instead).
_BACKOFF_BASE = 5.0
_BACKOFF_CAP = 60.0


class GrantRevokedError(RuntimeError):
    """The user's OAuth grant is no longer valid (revoked, or refresh returned invalid_grant)."""


class MissingRefreshTokenError(RuntimeError):
    """An OAuth2 row has no refresh token stored.

    This is not proof the grant is dead. Callers must not `mark_revoked` — that would
    delete a still-usable access token. Enroll and token-exchange refuse to stamp
    `oauth_version` 2 unless a refresh token was returned.
    """


# --- mode + version -------------------------------------------------------------

def auth_mode() -> str:
    """`oauth1` or `oauth2`. Unknown values log and behave as oauth1 so a typo cannot
    send subjects at an unconverted Garmin app."""
    mode = (get_settings().garmin_auth_mode or AUTH_OAUTH1).strip().lower()
    if mode not in (AUTH_OAUTH1, AUTH_OAUTH2):
        log.warning("Unknown GARMIN_AUTH_MODE %r; using oauth1", mode)
        return AUTH_OAUTH1
    return mode


def oauth2_client_id(settings=None) -> str:
    """OAuth2 client_id.

    TODO(garmin-oauth2): confirm on the portal Apps tab whether this is a new value
    or the existing consumer key. An empty GARMIN_CLIENT_ID falls back to
    GARMIN_CONSUMER_KEY so a same-value portal does not need a duplicate env var.
    """
    s = settings or get_settings()
    explicit = (s.garmin_client_id or "").strip()
    if explicit:
        return explicit
    return (s.garmin_consumer_key or "").strip()


def oauth_version(account) -> int:
    """1 = OAuth1 UAT+secret, 2 = OAuth2 access+refresh. Stamp wins over expiry."""
    raw = account.raw_token_json if isinstance(getattr(account, "raw_token_json", None), dict) else {}
    ver = raw.get("oauth_version")
    if ver in (OAUTH_VERSION_1, OAUTH_VERSION_2, str(OAUTH_VERSION_1), str(OAUTH_VERSION_2)):
        try:
            return int(ver)
        except (TypeError, ValueError):
            pass
    # Legacy rows written before the stamp: OAuth1 tokens have a null expiry.
    if getattr(account, "token_expires_at", None) is not None:
        return OAUTH_VERSION_2
    return OAUTH_VERSION_1


def is_oauth2(account) -> bool:
    return oauth_version(account) == OAUTH_VERSION_2


# --- OAuth 1.0a -----------------------------------------------------------------

def _start_auth_oauth1() -> tuple[str, str, str]:
    """Fetch a request token. Returns (authorize_url, request_token, request_secret)."""
    s = get_settings()
    oauth = OAuth1Session(
        s.garmin_consumer_key,
        client_secret=s.garmin_consumer_secret,
        callback_uri=s.garmin_oauth_redirect_uri,
    )
    fetched = oauth.fetch_request_token(s.garmin_request_token_url)
    request_token = fetched.get("oauth_token")
    request_secret = fetched.get("oauth_token_secret")
    authorize_url = oauth.authorization_url(s.garmin_authorize_url)
    return authorize_url, request_token, request_secret


def exchange(oauth_token: str, oauth_verifier: str, request_secret: str) -> TokenResult:
    """Exchange an authorized OAuth1 request token for a user access token (UAT).

    The token secret is carried in `TokenResult.refresh_token` (the router encrypts it).
    `raw["oauth_version"]` is 1 so later calls do not treat the secret as a refresh token.
    """
    s = get_settings()
    oauth = OAuth1Session(
        s.garmin_consumer_key,
        client_secret=s.garmin_consumer_secret,
        resource_owner_key=oauth_token,
        resource_owner_secret=request_secret,
        verifier=oauth_verifier,
    )
    tokens = oauth.fetch_access_token(s.garmin_access_token_url)
    uat = tokens.get("oauth_token")
    token_secret = tokens.get("oauth_token_secret")

    user_id: str | None = None
    try:
        user_id = fetch_user_id(uat, token_secret)
    except Exception:  # noqa: BLE001 — enrollment still succeeds; userId can be backfilled later
        log.exception("Garmin user-id lookup failed during exchange; provider_user_id left unset")

    raw = dict(tokens)
    raw["oauth_version"] = OAUTH_VERSION_1
    return TokenResult(
        access_token=uat,
        refresh_token=token_secret,
        expires_at=None,  # OAuth1 tokens don't expire
        scope=None,
        provider_user_id=user_id,
        raw=raw,
    )


# --- OAuth 2.0 (PKCE) -----------------------------------------------------------

def build_authorization_url(state: str, code_challenge: str) -> str:
    """Garmin OAuth2 consent URL. Scopes are not a query param; the user ticks them."""
    s = get_settings()
    params = {
        "response_type": "code",
        "client_id": oauth2_client_id(s),
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "redirect_uri": s.garmin_oauth_redirect_uri,
        "state": state,
    }
    return f"{s.garmin_oauth2_authorize_url}?{urlencode(params)}"


def start_oauth2() -> tuple[str, str, str]:
    """Begin an OAuth2 enroll. Returns (authorize_url, state, code_verifier)."""
    verifier, challenge = generate_pkce()
    state = generate_state()
    return build_authorization_url(state, challenge), state, verifier


def start_auth() -> tuple[str, str, str]:
    """Start enrollment in the configured mode.

    Both modes return `(redirect_url, state_column, code_verifier_column)` so the enroll
    router can persist the pair the same way. OAuth1's "state" is the request token.
    """
    if auth_mode() == AUTH_OAUTH2:
        return start_oauth2()
    return _start_auth_oauth1()


def _expires_at(token: dict) -> datetime | None:
    """Naive UTC expiry from `expires_in`. The 600s skew is applied at refresh time, not here."""
    expires_in = token.get("expires_in")
    if expires_in is None or expires_in == "":
        return None
    try:
        seconds = int(expires_in)
    except (TypeError, ValueError):
        return None
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).replace(tzinfo=None)


def _stamp_refresh_expiry(raw: dict, token: dict) -> None:
    """Record our own `refresh_token_expires_at` when Garmin sends `refresh_token_expires_in`.

    That field is in the PKCE PDF examples (~7775998 s). The absolute timestamp is ours,
    so the scheduler can rotate before the refresh token lapses. Absent on a response
    means we do not invent a lifetime.
    """
    refresh_in = token.get("refresh_token_expires_in")
    if refresh_in is None or refresh_in == "":
        return
    try:
        seconds = int(refresh_in)
    except (TypeError, ValueError):
        return
    expires = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).replace(tzinfo=None)
    raw["refresh_token_expires_at"] = expires.isoformat(timespec="seconds")


def _oauth2_result(token: dict, provider_user_id: str | None = None) -> TokenResult:
    if not token.get("access_token"):
        raise ValueError("Garmin token response missing access_token")
    if not token.get("refresh_token"):
        log.warning(
            "Garmin token response omitted refresh_token "
            "(confirm live that refresh tokens are always returned)"
        )
    raw = dict(token)
    raw["oauth_version"] = OAUTH_VERSION_2
    _stamp_refresh_expiry(raw, token)
    scope = token.get("scope") if isinstance(token.get("scope"), str) else None
    return TokenResult(
        access_token=token["access_token"],
        refresh_token=token.get("refresh_token"),
        expires_at=_expires_at(token),
        scope=scope,
        provider_user_id=provider_user_id,
        raw=raw,
    )


def _post_token(data: dict, *, refresh: bool = False) -> dict:
    s = get_settings()
    resp = httpx.post(s.garmin_token_url, data=data, timeout=_TIMEOUT)
    # Exact error bodies are unconfirmed. Treat 401 and OAuth `invalid_grant` like Oura
    # on the refresh path only — a bad auth code must not look like a revoked account.
    if refresh and (
        resp.status_code == 401 or (resp.status_code == 400 and "invalid_grant" in resp.text)
    ):
        raise GrantRevokedError("refresh_token rejected: grant revoked or rotation lost")
    resp.raise_for_status()
    body = resp.json()
    if not isinstance(body, dict):
        raise ValueError("Garmin token response was not a JSON object")
    return body


def exchange_code(code: str, code_verifier: str) -> TokenResult:
    """Exchange an OAuth2 authorization code (PKCE + client_secret) for tokens.

    User id and permissions are best-effort: enrollment still succeeds if those GETs fail.
    Permissions JSON is stored under `raw["permissions"]` unchanged.
    TODO(garmin-oauth2): map /user/permissions once a live body is logged.
    """
    s = get_settings()
    token = _post_token(
        {
            "grant_type": "authorization_code",
            "client_id": oauth2_client_id(s),
            "client_secret": s.garmin_client_secret,
            "code": code,
            "code_verifier": code_verifier,
            "redirect_uri": s.garmin_oauth_redirect_uri,
        }
    )
    # A first issue without a refresh token must not become an OAuth2 row: the next
    # refresh would have nothing to rotate and callers would treat that as revocation.
    if not token.get("refresh_token"):
        raise ValueError("Garmin authorization response omitted refresh_token")
    result = _oauth2_result(token)
    try:
        result.provider_user_id = fetch_user_id_bearer(result.access_token)
    except Exception:  # noqa: BLE001 — same best-effort behavior as the OAuth1 exchange
        log.exception("Garmin user-id lookup failed during OAuth2 exchange; provider_user_id left unset")
    try:
        perms = fetch_permissions(result.access_token)
        if perms is not None:
            result.raw = dict(result.raw)
            result.raw["permissions"] = perms
    except Exception:  # noqa: BLE001
        log.exception("Garmin permissions lookup failed during OAuth2 exchange")
    return result


def refresh(refresh_token: str) -> TokenResult:
    """Refresh an OAuth2 access token. The refresh token rotates — keep only the latest.

    OAuth1 rows must not call this (their `refresh_token` column is an HMAC secret).
    A 401 or `invalid_grant` raises `GrantRevokedError`. Any other status is raised as-is
    and logged by the caller; do not guess further error codes.
    """
    s = get_settings()
    token = _post_token(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": oauth2_client_id(s),
            "client_secret": s.garmin_client_secret,
        },
        refresh=True,
    )
    return _oauth2_result(token)


# --- token exchange (OAuth1-signed → OAuth2 tokens) -----------------------------

def parse_token_exchange_body(body: object) -> dict:
    """Pull the OAuth2 token object out of an unconfirmed token-exchange response.

    Accepts a top-level object that contains `access_token`, or exactly one nested
    object that does. Does not guess other key names. The error text lists keys only,
    never values.

    TODO(garmin-oauth2): lock this to the live JSON once Garmin converts the app.
    """
    if not isinstance(body, dict):
        raise ValueError(
            f"token-exchange response was {type(body).__name__}, expected a JSON object"
        )
    if body.get("access_token"):
        return body
    nested = [v for v in body.values() if isinstance(v, dict) and v.get("access_token")]
    keys = ", ".join(sorted(str(k) for k in body.keys()))
    if len(nested) == 1:
        return nested[0]
    if len(nested) > 1:
        raise ValueError(
            "token-exchange response has multiple nested access_token objects; "
            f"top-level keys: {keys}"
        )
    raise ValueError(f"token-exchange response has no access_token; top-level keys: {keys}")


def _response_keys(resp) -> list[str]:
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001
        return []
    if isinstance(body, dict):
        return sorted(str(k) for k in body.keys())
    return []


def exchange_oauth1_token(uat: str, token_secret: str) -> TokenResult:
    """POST the partner token-exchange URL, signed with this user's OAuth1 credentials.

    TODO(garmin-oauth2): the partner email gives the URL, the 200/min cap, and that the
    call is signed with OAuth 1 credentials and returns an OAuth2 access + refresh.
    It does not document a request body. This POST sends no form/JSON fields — the
    user token is the OAuth1 signature. If the portal doc requires a body, change only
    this request. 409 is NOT treated as success (it might mean "already exchanged";
    that is unconfirmed). A failure leaves the caller's OAuth1 tokens untouched.
    """
    s = get_settings()
    session = _user_session(uat, token_secret)
    max_retries = max(0, s.garmin_backfill_max_retries)
    resp = None
    for attempt in range(max_retries + 1):
        resp = session.post(s.garmin_token_exchange_url, timeout=_TIMEOUT)
        if resp.status_code != 429 or attempt == max_retries:
            break
        backoff = min(_BACKOFF_CAP, _BACKOFF_BASE * (2 ** attempt))
        wait = _retry_after_seconds(resp, backoff)
        log.info(
            "Garmin token-exchange rate-limited (429); retry %d/%d in %.0fs",
            attempt + 1, max_retries, wait,
        )
        time.sleep(wait)
    assert resp is not None
    if resp.status_code != 200:
        # TODO(garmin-oauth2): confirm whether 409 means already exchanged.
        log.warning(
            "Garmin token-exchange HTTP %s; top-level keys=%s",
            resp.status_code, _response_keys(resp),
        )
        raise RuntimeError(f"token-exchange failed: HTTP {resp.status_code}")
    try:
        body = resp.json()
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("token-exchange response was not JSON") from exc
    log.info("Garmin token-exchange HTTP 200; top-level keys=%s", _response_keys(resp))
    parsed = parse_token_exchange_body(body)
    # Do not replace the OAuth1 UAT/secret unless we received an OAuth2 refresh token.
    # Stamping oauth_version 2 while leaving the HMAC secret in refresh_token makes the
    # next refresh send that secret and then revoke the row on invalid_grant.
    if not parsed.get("refresh_token"):
        raise ValueError(
            "token-exchange response omitted refresh_token; OAuth1 tokens were not replaced"
        )
    result = _oauth2_result(parsed)
    result.raw = dict(result.raw)
    result.raw["token_exchange"] = True
    if parsed is not body and isinstance(body, dict):
        result.raw["token_exchange_top_level_keys"] = sorted(str(k) for k in body.keys())
    return result


# --- Identity + lifecycle -------------------------------------------------------

def _user_session(uat: str, secret: str) -> OAuth1Session:
    """OAuth1-signed session. Used for OAuth1 user calls and token-exchange only."""
    s = get_settings()
    return OAuth1Session(
        s.garmin_consumer_key,
        client_secret=s.garmin_consumer_secret,
        resource_owner_key=uat,
        resource_owner_secret=secret,
    )


def _bearer_headers(access_token: str) -> dict:
    return {"Authorization": f"Bearer {access_token}"}


def _retry_after_seconds(resp, default: float) -> float:
    """Seconds to wait from a 429's `Retry-After` header (delta-seconds form), else `default`."""
    raw = resp.headers.get("Retry-After")
    if raw:
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            pass
    return default


def _user_id_from_body(body: object) -> str | None:
    if not isinstance(body, dict):
        return None
    uid = body.get("userId")
    if uid is None or uid == "":
        return None
    return str(uid)


def fetch_user_id(uat: str, secret: str) -> str | None:
    """OAuth1-signed GET {garmin_api_base}/user/id -> {"userId": "..."}."""
    s = get_settings()
    resp = _user_session(uat, secret).get(f"{s.garmin_api_base}/user/id", timeout=_TIMEOUT)
    resp.raise_for_status()
    return _user_id_from_body(resp.json())


def fetch_user_id_bearer(access_token: str) -> str | None:
    """Bearer GET {garmin_api_base}/user/id. Same `userId` field as the OAuth1 call."""
    s = get_settings()
    resp = httpx.get(
        f"{s.garmin_api_base}/user/id",
        headers=_bearer_headers(access_token),
        timeout=_TIMEOUT,
    )
    if resp.status_code == 401:
        raise GrantRevokedError("Garmin /user/id returned 401")
    resp.raise_for_status()
    return _user_id_from_body(resp.json())


def fetch_permissions(access_token: str):
    """Bearer GET {garmin_api_base}/user/permissions.

    The JSON shape is not in the sources we have. The parsed body is returned as-is
    (object, list, or other JSON). Callers persist it without interpreting fields.
    TODO(garmin-oauth2): map this once a live body is logged during device test.
    """
    s = get_settings()
    resp = httpx.get(
        f"{s.garmin_api_base}/user/permissions",
        headers=_bearer_headers(access_token),
        timeout=_TIMEOUT,
    )
    if resp.status_code == 401:
        raise GrantRevokedError("Garmin /user/permissions returned 401")
    resp.raise_for_status()
    if not resp.content:
        return None
    return resp.json()


def request_backfill(
    uat: str,
    secret: str | None,
    summary_type: str,
    start_epoch: int,
    end_epoch: int,
    *,
    bearer: bool = False,
) -> int:
    """Ask Garmin to re-push historical `summary_type` summaries over [start, end] (UTC epoch secs).

    GET {garmin_api_base}/backfill/{summary_type}?summaryStartTimeInSeconds=..&summaryEndTimeInSeconds=..
    OAuth1-signed unless `bearer=True` (OAuth2 account). **Asynchronous**: Garmin returns 202,
    then re-pushes to the registered webhooks. The window must be <= 90 days. 409 (duplicate)
    is already-queued, not an error. 429 is retried with capped exponential backoff, honoring
    `Retry-After`, up to `garmin_backfill_max_retries`.
    """
    s = get_settings()
    url = f"{s.garmin_api_base}/backfill/{summary_type}"
    params = {"summaryStartTimeInSeconds": start_epoch, "summaryEndTimeInSeconds": end_epoch}
    max_retries = max(0, s.garmin_backfill_max_retries)
    if bearer:
        def do_get():
            return httpx.get(url, params=params, headers=_bearer_headers(uat), timeout=_TIMEOUT)
    else:
        session = _user_session(uat, secret)
        def do_get():
            return session.get(url, params=params, timeout=_TIMEOUT)
    resp = None
    for attempt in range(max_retries + 1):
        resp = do_get()
        if resp.status_code != 429 or attempt == max_retries:
            break
        backoff = min(_BACKOFF_CAP, _BACKOFF_BASE * (2 ** attempt))
        wait = _retry_after_seconds(resp, backoff)
        log.info(
            "Garmin backfill %s rate-limited (429); retry %d/%d in %.0fs",
            summary_type, attempt + 1, max_retries, wait,
        )
        time.sleep(wait)
    if resp.status_code not in (200, 202, 409):
        resp.raise_for_status()
    return resp.status_code


def deregister(uat: str, secret: str | None = None, *, bearer: bool = False) -> None:
    """Best-effort: revoke the user's Garmin registration. Idempotent.

    DELETE {garmin_api_base}/user/registration. OAuth1-signed unless `bearer=True`.
    A 404 means the registration is already gone. Bearer 401 raises GrantRevokedError
    (the grant is already dead). OAuth1 errors keep the previous raise_for_status behavior.
    """
    s = get_settings()
    url = f"{s.garmin_api_base}/user/registration"
    if bearer:
        resp = httpx.delete(url, headers=_bearer_headers(uat), timeout=_TIMEOUT)
        if resp.status_code == 401:
            raise GrantRevokedError("Garmin deregister returned 401")
    else:
        resp = _user_session(uat, secret).delete(url, timeout=_TIMEOUT)
    if resp.status_code not in (200, 204, 404):
        resp.raise_for_status()
