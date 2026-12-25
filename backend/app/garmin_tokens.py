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
    # A missing access-token expiry is not itself a reason to rotate. Garmin refresh
    # tokens are single-use; treating null as due would refresh on every backfill,
    # revoke, user-id lookup, and scheduler sweep.
    if account.token_expires_at is not None and account.token_expires_at <= now + skew:
        return True
    raw = account.raw_token_json if isinstance(account.raw_token_json, dict) else {}
    refresh_exp = _parse_iso(raw.get("refresh_token_expires_at"))
    if refresh_exp is not None:
        rt_skew = timedelta(seconds=max(0, int(s.garmin_refresh_token_skew_seconds)))
        if refresh_exp <= now + rt_skew:
            return True
    return False


def _reload_locked(db: Session, account: ProviderAccount) -> ProviderAccount:
    """Re-read the row, locking it on MariaDB/MySQL so two refreshers cannot both rotate.

    SQLite (tests) has no row lock; the invalid_grant handler below still refuses to
    revoke when another writer has already stored a new refresh token.
    """
    if account.id is None:
        return account
    # populate_existing: FOR UPDATE alone does not refresh an instance already in
    # this session. Without it a concurrent rotation leaves the stale refresh
    # ciphertext in memory, the next call spends a spent token, and invalid_grant
    # can revoke a grant the other writer just stored.
    stmt = (
        select(ProviderAccount)
        .where(ProviderAccount.id == account.id)
        .execution_options(populate_existing=True)
    )
    bind = db.get_bind()
    if bind is not None and bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = db.scalar(stmt)
    return row or account


def _token_if_rotated(current: ProviderAccount | None, sent_ciphertext: str | None) -> str | None:
    """Access token stored by a refresh that won the race, if the row moved on."""
    if current is None or not current.registered or not current.refresh_token:
        return None
    if current.refresh_token == sent_ciphertext:
        return None
    return decrypt(current.access_token)


def fresh_access_token(db: Session, account: ProviderAccount, *, force: bool = False) -> str:
    """Return a usable access token.

    OAuth1: the stored UAT (nothing to refresh). OAuth2: the stored access token when it
    is outside the skew window, otherwise refresh, persist the rotated pair, and commit
    before returning. The row is locked on MySQL/MariaDB for the refresh so the scheduler
    and a backfill/revoke cannot both spend the same single-use refresh token. `force` is
    accepted for callers that already decided the row was due; after the lock we still
    skip when a concurrent refresh has already moved the expiry out of the window.

    Ending the lock uses `commit`, not `rollback`. `revoke_subject` marks every device
    in one session and commits only after the loop; a rollback here would undo provider
    revokes that already succeeded for the earlier devices.
    """
    account = _reload_locked(db, account)
    if not garmin.is_oauth2(account):
        token = decrypt(account.access_token)
        db.commit()  # release the row lock; keep the caller's other pending changes
        if not token:
            raise ValueError("Garmin account has no stored access token")
        return token
    if not needs_refresh(account):
        # Includes force=True: a concurrent refresh already moved this row out of the window.
        token = decrypt(account.access_token)
        if token:
            db.commit()
            return token
    if not account.refresh_token:
        # Inside the skew the access token can still be unexpired. Use it rather than
        # failing backfill or skipping the outbound Garmin revoke.
        token = decrypt(account.access_token)
        now = datetime.utcnow()
        still_valid = token and (
            account.token_expires_at is None or account.token_expires_at > now
        )
        db.commit()
        if still_valid:
            log.warning(
                "Garmin account %s has no refresh token; using the current access token",
                account.id,
            )
            return token
        raise garmin.MissingRefreshTokenError("no refresh token on record")
    sent_ciphertext = account.refresh_token
    try:
        res = garmin.refresh(decrypt(sent_ciphertext))
    except garmin.GrantRevokedError:
        account_id = account.id
        db.commit()
        current = None
        if account_id is not None:
            current = db.scalar(
                select(ProviderAccount)
                .where(ProviderAccount.id == account_id)
                .execution_options(populate_existing=True)
            )
        rotated = _token_if_rotated(current, sent_ciphertext)
        if rotated:
            log.info(
                "Garmin refresh for account %s lost a rotation race; using the stored token",
                account_id,
            )
            return rotated
        raise
    account.access_token = encrypt(res.access_token)
    if res.refresh_token:
        account.refresh_token = encrypt(res.refresh_token)
    else:
        log.warning(
            "Garmin refresh for account %s omitted refresh_token; keeping the stored one "
            "(confirm live that every refresh rotates)",
            account.id,
        )
    if res.expires_at is not None:
        account.token_expires_at = res.expires_at
    else:
        now = datetime.utcnow()
        skew = timedelta(seconds=max(0, int(get_settings().garmin_refresh_skew_seconds)))
        previous = account.token_expires_at
        if previous is not None and previous > now + skew:
            # Refresh ran because the refresh token is near expiry. The access token
            # is still outside its own skew, so keep that deadline rather than
            # forgetting when the new token should be treated as due.
            log.warning(
                "Garmin refresh for account %s omitted expires_in; keeping the still-valid expiry",
                account.id,
            )
        else:
            # An elapsed or in-skew timestamp would make the new access token look
            # due immediately and rotate the refresh token on every later use.
            account.token_expires_at = None
            log.warning(
                "Garmin refresh for account %s omitted expires_in; clearing token_expires_at",
                account.id,
            )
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
        except garmin.MissingRefreshTokenError as exc:
            # Not a dead grant. Leave the access token in place for a later backfill.
            log.error("Garmin account %s has no refresh token; not revoking: %s", acct.id, exc)
            errors += 1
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
