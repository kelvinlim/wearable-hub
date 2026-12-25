"""One-shot Garmin migration helpers. Safe to re-run.

1. `user-ids` — fill a null `provider_user_id` while OAuth1 `GET /user/id` still works
   (Bearer for a row that is already OAuth2). A userId owned by another Garmin row stops
   the batch; that row is not written.
2. `exchange` — `POST /partner-gateway/rest/user/token-exchange`, OAuth1-signed, paced
   under Garmin's 200/minute cap. Already-OAuth2 rows are no-ops. Rows with no userId
   are skipped (run user-ids first). A failed row keeps its OAuth1 tokens.

The request/response JSON for token-exchange is not public. Parsing lives in
`garmin.parse_token_exchange_body`. This module only stores what that parser returns.

    python -m app.garmin_oauth_migrate user-ids --dry-run
    python -m app.garmin_oauth_migrate user-ids
    python -m app.garmin_oauth_migrate exchange --dry-run
    python -m app.garmin_oauth_migrate exchange

Run inside the backend container after the image that contains this module is deployed.
See docs/garmin-oauth2-cutover.md.
"""

import argparse
import json
import logging
import sys
import time
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.crypto import decrypt, encrypt
from app.db import SessionLocal
from app.garmin_tokens import fresh_access_token
from app.models import ProviderAccount
from app.providers import garmin

log = logging.getLogger(__name__)

# Partner cap is 200 requests/minute. Never pace faster than that, even if env is lower.
_MIN_EXCHANGE_INTERVAL = 60.0 / 200.0


def exchange_interval(settings=None) -> float:
    s = settings or get_settings()
    configured = float(s.garmin_token_exchange_min_interval_seconds)
    return max(_MIN_EXCHANGE_INTERVAL, configured)


def _registered_garmin(db: Session) -> list[ProviderAccount]:
    return list(
        db.scalars(
            select(ProviderAccount).where(
                ProviderAccount.provider == garmin.NAME,
                ProviderAccount.registered.is_(True),
            )
        )
    )


def _other_with_user_id(db: Session, user_id: str, account_id: int) -> ProviderAccount | None:
    # Revoked rows keep provider_user_id for history. They are not a live collision:
    # a re-enrolled subject can reuse that Garmin userId on the registered row.
    return db.scalar(
        select(ProviderAccount).where(
            ProviderAccount.provider == garmin.NAME,
            ProviderAccount.provider_user_id == user_id,
            ProviderAccount.id != account_id,
            ProviderAccount.registered.is_(True),
        )
    )


def backfill_user_ids(db: Session, *, dry_run: bool = True) -> dict:
    """Fill null `provider_user_id` on registered Garmin rows.

    OAuth1 rows use the signed GET. OAuth2 rows use Bearer (refreshing first when the
    access token is inside the skew window). Dry-run does not call Garmin and does not write.
    """
    report: dict = {
        "dry_run": dry_run,
        "would_update": [],
        "updated": [],
        "skipped": [],
        "collisions": [],
        "failed": [],
        "stopped": False,
    }
    rows = [
        acct
        for acct in _registered_garmin(db)
        if not (acct.provider_user_id and str(acct.provider_user_id).strip())
    ]
    for acct in rows:
        method = "bearer" if garmin.is_oauth2(acct) else "oauth1"
        if not acct.access_token or (method == "oauth1" and not acct.refresh_token):
            report["skipped"].append({"account_id": acct.id, "reason": "no_tokens"})
            continue
        if dry_run:
            report["would_update"].append({"account_id": acct.id, "method": method})
            continue
        try:
            if method == "oauth1":
                uid = garmin.fetch_user_id(decrypt(acct.access_token), decrypt(acct.refresh_token))
            else:
                token = fresh_access_token(db, acct)
                uid = garmin.fetch_user_id_bearer(token)
        except Exception as exc:  # noqa: BLE001 — one row must not abort the rest
            log.exception("Garmin user-id backfill failed for account %s", acct.id)
            db.rollback()
            report["failed"].append({"account_id": acct.id, "error": str(exc)})
            continue
        if not uid:
            report["failed"].append({"account_id": acct.id, "error": "user id missing in response"})
            continue
        other = _other_with_user_id(db, uid, acct.id)
        if other is not None:
            report["collisions"].append(
                {"account_id": acct.id, "other_account_id": other.id, "user_id": uid}
            )
            report["stopped"] = True
            log.error(
                "Garmin userId %s already on account %s; not writing it onto %s. Stopping.",
                uid, other.id, acct.id,
            )
            break
        acct.provider_user_id = uid
        db.commit()
        report["updated"].append(
            {"account_id": acct.id, "method": method, "provider_user_id": uid}
        )
    return report


def _oauth1_snapshot(account: ProviderAccount, uat: str, secret: str) -> dict:
    """OAuth1 material to nest on the row for the 30-day dual-validity window.

    The access-token response is already in `raw_token_json` for rows this app enrolled.
    Legacy rows may only have the Fernet columns, so fill `oauth_token` /
    `oauth_token_secret` (the OAuth1 response field names we already store) when absent.

    TODO(garmin-oauth2): drop `oauth1_raw` after the 30-day window. It holds the same
    secrets the OAuth1 row already kept in this JSON column.
    """
    raw = account.raw_token_json if isinstance(account.raw_token_json, dict) else {}
    retained = {k: v for k, v in raw.items() if k != "oauth_version"}
    if uat and "oauth_token" not in retained:
        retained["oauth_token"] = uat
    if secret and "oauth_token_secret" not in retained:
        retained["oauth_token_secret"] = secret
    return retained


def _apply_exchanged(account: ProviderAccount, result, oauth1_raw: dict) -> None:
    if not result.refresh_token:
        raise ValueError(
            "token-exchange response omitted refresh_token; OAuth1 tokens were not replaced"
        )
    account.access_token = encrypt(result.access_token)
    account.refresh_token = encrypt(result.refresh_token)
    account.token_expires_at = result.expires_at
    if result.provider_user_id and not account.provider_user_id:
        account.provider_user_id = str(result.provider_user_id)
    raw = dict(result.raw or {})
    raw["oauth_version"] = garmin.OAUTH_VERSION_2
    raw["exchanged_from"] = "oauth1"
    raw["exchanged_at"] = datetime.utcnow().isoformat(timespec="seconds")
    raw["oauth1_raw"] = oauth1_raw
    account.raw_token_json = raw


def _exchange_candidates(rows: list[ProviderAccount]) -> tuple[list[ProviderAccount], list[dict]]:
    work: list[ProviderAccount] = []
    skipped: list[dict] = []
    for acct in rows:
        if garmin.is_oauth2(acct):
            skipped.append({"account_id": acct.id, "reason": "already_oauth2"})
            continue
        if not (acct.provider_user_id and str(acct.provider_user_id).strip()):
            skipped.append({"account_id": acct.id, "reason": "missing_user_id"})
            continue
        if not acct.access_token or not acct.refresh_token:
            skipped.append({"account_id": acct.id, "reason": "no_tokens"})
            continue
        work.append(acct)
    return work, skipped


def exchange_accounts(db: Session, *, dry_run: bool = True) -> dict:
    """Exchange registered OAuth1 Garmin rows for OAuth2 tokens.

    Dry-run counts only. Live run paces at `exchange_interval()` (never faster than
    200/min), commits each success immediately, and continues after a per-row error.
    Re-running skips rows already stamped oauth_version 2.
    """
    rows = _registered_garmin(db)
    work, skipped = _exchange_candidates(rows)
    report: dict = {
        "dry_run": dry_run,
        "would_exchange": [acct.id for acct in work] if dry_run else [],
        "exchanged": [],
        "skipped": skipped,
        "failed": [],
        "interval_seconds": exchange_interval(),
    }
    if dry_run:
        return report

    interval = report["interval_seconds"]
    for index, acct in enumerate(work):
        if index:
            time.sleep(interval)
        try:
            uat = decrypt(acct.access_token)
            secret = decrypt(acct.refresh_token)
            if not uat or not secret:
                report["skipped"].append({"account_id": acct.id, "reason": "no_tokens"})
                continue
            result = garmin.exchange_oauth1_token(uat, secret)
            snapshot = _oauth1_snapshot(acct, uat, secret)
            _apply_exchanged(acct, result, snapshot)
            db.commit()
            report["exchanged"].append(acct.id)
            log.info("Garmin account %s exchanged to OAuth2", acct.id)
        except Exception as exc:  # noqa: BLE001 — leave OAuth1 tokens; keep going
            log.exception("Garmin token-exchange failed for account %s", acct.id)
            db.rollback()
            report["failed"].append({"account_id": acct.id, "error": str(exc)})
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Garmin OAuth1 → OAuth2 migration. Dry-run makes no Garmin calls and no writes. "
            "A failed exchange leaves that row on OAuth1."
        )
    )
    sub = parser.add_subparsers(dest="command", required=True)
    uid = sub.add_parser("user-ids", help="Backfill null provider_user_id")
    uid.add_argument("--dry-run", action="store_true", help="Report only; no Garmin calls")
    ex = sub.add_parser("exchange", help="Batch OAuth1→OAuth2 token exchange (paced)")
    ex.add_argument("--dry-run", action="store_true", help="Count candidates; no Garmin calls")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    db = SessionLocal()
    try:
        if args.command == "user-ids":
            report = backfill_user_ids(db, dry_run=args.dry_run)
        else:
            report = exchange_accounts(db, dry_run=args.dry_run)
    finally:
        db.close()
    json.dump(report, sys.stdout, indent=2, default=str)
    sys.stdout.write("\n")
    if report.get("failed") or report.get("collisions"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
