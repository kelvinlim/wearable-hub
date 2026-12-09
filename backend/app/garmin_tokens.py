"""Garmin token use: OAuth1 passthrough, OAuth2 refresh with an immediate commit.

Oura's rule applies here. Garmin refresh tokens rotate, and a PUSH account does not
refresh as a side effect of consolidation. `fresh_access_token` commits the new pair
before the caller makes any other Garmin call. The scheduler sweep
(`refresh_expiring_accounts`) is what keeps an idle account's refresh token alive.
"""

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.crypto import decrypt, encrypt
from app.models import ProviderAccount
from app.providers import garmin

log = logging.getLogger(__name__)

# Copied forward across a refresh when the token response itself does not carry them.
_RETAINED_RAW_KEYS = (
    "permissions",
    "permissions_event",
    "oauth1_raw",
    "exchanged_from",
    "exchanged_at",
)


def _parse_iso(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def needs_refresh(account: ProviderAccount, *, now: datetime | None = None) -> bool:
    """True when an OAuth2 account's access token (or observed refresh token) is inside skew."""
    if not garmin.is_oauth2(account):
        return False
    now = now or datetime.utcnow()
    s = get_settings()
    skew = timedelta(seconds=max(0, int(s.garmin_refresh_skew_seconds)))
    if account.token_expires_at is None or account.token_expires_at <= now + skew:
        return True
    raw = account.raw_token_json if isinstance(account.raw_token_json, dict) else {}
    refresh_exp = _parse_iso(raw.get("refresh_token_expires_at"))
    if refresh_exp is not None:
        rt_skew = timedelta(seconds=max(0, int(s.garmin_refresh_token_skew_seconds)))
        if refresh_exp <= now + rt_skew:
            return True
    return False


def fresh_access_token(db: Session, account: ProviderAccount, *, force: bool = False) -> str:
    """Return a usable access token.

    OAuth1: the stored UAT (nothing to refresh). OAuth2: the stored access token when it
    is outside the skew window, otherwise refresh, persist the rotated pair, and commit
    before returning. `force=True` refreshes even if the access token is still fresh
    (the scheduler uses this after `needs_refresh` has already decided).
    """
    if not garmin.is_oauth2(account):
        token = decrypt(account.access_token)
        if not token:
            raise ValueError("Garmin account has no stored access token")
        return token
    if not force and not needs_refresh(account):
        token = decrypt(account.access_token)
        if token:
            return token
    if not account.refresh_token:
        raise garmin.GrantRevokedError("no refresh token on record")
    res = garmin.refresh(decrypt(account.refresh_token))
    account.access_token = encrypt(res.access_token)
    if res.refresh_token:
        account.refresh_token = encrypt(res.refresh_token)
    else:
        log.warning(
            "Garmin refresh for account %s omitted refresh_token; keeping the stored one "
            "(confirm live that every refresh rotates)",
            account.id,
        )
    account.token_expires_at = res.expires_at
    raw = dict(res.raw or {})
    prev = account.raw_token_json if isinstance(account.raw_token_json, dict) else {}
    for key in _RETAINED_RAW_KEYS:
        if key not in raw and key in prev:
            raw[key] = prev[key]
    # A new refresh token without a new lifetime must not keep the previous token's expiry.
    if res.refresh_token and "refresh_token_expires_at" not in raw:
        raw.pop("refresh_token_expires_at", None)
    elif not res.refresh_token and "refresh_token_expires_at" not in raw:
        if "refresh_token_expires_at" in prev:
            raw["refresh_token_expires_at"] = prev["refresh_token_expires_at"]
    raw["oauth_version"] = garmin.OAUTH_VERSION_2
    account.raw_token_json = raw
    db.commit()
    return res.access_token


def refresh_expiring_accounts(db: Session) -> dict:
    """Refresh registered OAuth2 Garmin rows that are inside the skew window.

    One failure does not stop the walk. `invalid_grant` / 401 marks the account revoked
    (the refresh token is dead). Other errors are logged and the OAuth2 tokens are left
    in place for the next sweep.
    """
    from app.accounts import mark_revoked

    rows = list(
        db.scalars(
            select(ProviderAccount).where(
                ProviderAccount.provider == garmin.NAME,
                ProviderAccount.registered.is_(True),
            )
        )
    )
    refreshed = skipped = revoked = errors = 0
    for acct in rows:
        if not needs_refresh(acct):
            skipped += 1
            continue
        try:
            fresh_access_token(db, acct, force=True)
            refreshed += 1
        except garmin.GrantRevokedError as exc:
            log.info("Garmin refresh revoked account %s: %s", acct.id, exc)
            mark_revoked(db, acct)
            db.commit()
            revoked += 1
        except Exception:  # noqa: BLE001 — one account must not abort the sweep
            log.exception("Garmin refresh failed for account %s", acct.id)
            db.rollback()
            errors += 1
    return {"refreshed": refreshed, "skipped": skipped, "revoked": revoked, "errors": errors}
