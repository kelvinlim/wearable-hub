"""Daily consolidation of Google Health data — one row per subject per local day.

Google Health **webhooks carry no values**; they only signal which (user, dataType, interval)
changed. So consolidation *pulls* the day's data from the dataPoints API and aggregates it.

Two read methods, verified live (2026-06-11):
  - **dailyRollUp** (`POST .../dataTypes/{read_id}/dataPoints:dailyRollUp`, body
    `{"range": {"start": CivilDateTime, "end": CivilDateTime}}`) returns Google-computed daily
    totals in the subject's local day. Used for the summable/summary metrics.
        steps        -> {"countSum": "2764"}
        total-calories -> {"kcalSum": 1601.96}     (NB: the read id for "calories" is total-calories)
        distance     -> {"millimetersSum": "1885800"}
        floors/altitude/weight/height -> rollup too (value keys vary — stored verbatim in metrics)
  - **list** (`GET .../dataTypes/{read_id}/dataPoints?filter=...`) returns raw intraday points.
    Used for the raw-point fidelity layer and for **sleep**, which is NOT rollup-able
    ("supported actions: list, get") and is aggregated from `sleep.stages[]`.

`floors` and `calories` are NOT listable (list 400s); they exist only via rollup, so they have
no raw points — only the daily summary.
"""

import logging
import random
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import httpx
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.consol_lock import (
    ConsolidationLockTimeout,
    account_consolidation_lock,
    try_account_consolidation_lock,
)
from app.crypto import decrypt, encrypt
from app.dailywrite import upsert_daily as _upsert_daily
from app.db import SessionLocal
from app.models import (
    ConsolidationState,
    HealthDataPoint,
    PairedDevice,
    ProviderAccount,
    Study,
    Subject,
)
from app.providers import fitbit_gh, gh_creds
from app.pull_errors import is_lock_wait_error, safe_exc_summary

log = logging.getLogger(__name__)
_TIMEOUT = 30.0
_BASE = fitbit_gh.HEALTH_API_BASE
_POINT_DELETE_CHUNK = 200
_LOCK_RETRY_BASE_SECONDS = 0.2

# Process-wide gate for webhook-triggered drains. Scheduler / nightly / admin
# drains call consolidate_due directly and are not counted here.
_webhook_drain_mu = threading.Lock()
_webhook_drain_inflight = 0
_webhook_drain_rerun = False


# --- per-dataType configuration -------------------------------------------------

@dataclass(frozen=True)
class Spec:
    read_id: str               # dataType id for the read/rollup API (differs from sub name!)
    rollup: bool               # supports dailyRollUp (daily summary)
    list_: bool                # supports dataPoints.list (raw points)
    typed_col: str | None = None   # daily_health column for the headline number
    headline_key: str | None = None  # key inside the rollup value object for the headline
    to_typed: object = None        # caster: raw headline -> typed column value
    page_size: int = 1000          # list page size (sleep/exercise cap at 25)
    filterable: bool = True        # civil_start_time filter works (False: sleep/sample types)


def _to_int(v):
    n = _num(v)
    return int(n) if n is not None else None


def _mm_to_m(v):
    n = _num(v)
    return n / 1000.0 if n is not None else None


# Keyed by subscription dataType name (what we subscribe to / see in webhooks).
DATATYPE_SPEC: dict[str, Spec] = {
    "steps":    Spec("steps", rollup=True, list_=True, typed_col="steps", headline_key="countSum", to_typed=_to_int),
    "distance": Spec("distance", rollup=True, list_=True, typed_col="distance_m", headline_key="millimetersSum", to_typed=_mm_to_m),
    "calories": Spec("total-calories", rollup=True, list_=False, typed_col="calories", headline_key="kcalSum", to_typed=lambda v: _num(v)),
    "floors":   Spec("floors", rollup=True, list_=False, typed_col="floors", headline_key="countSum", to_typed=_to_int),
    "altitude": Spec("altitude", rollup=True, list_=True),
    "weight":   Spec("weight", rollup=True, list_=False),
    # height/sleep aren't filterable (sample type / sleep filter members are non-comparable);
    # listed newest-first with an early-stop client filter instead. height isn't rollup-able.
    "height":   Spec("height", rollup=False, list_=True, page_size=100, filterable=False),
    "sleep":    Spec("sleep", rollup=False, list_=True, page_size=25, filterable=False),  # from stages
    "exercise": Spec("exercise", rollup=False, list_=True, page_size=25),
}


# --- small helpers --------------------------------------------------------------

def _num(v):
    """Coerce a number or numeric string to float; None otherwise."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, str):
        try:
            return float(v)
        except ValueError:
            return None
    return None


def _first_number(obj: dict | None):
    for v in (obj or {}).values():
        n = _num(v)
        if n is not None:
            return n
    return None


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _civil(d: date) -> dict:
    return {"date": {"year": d.year, "month": d.month, "day": d.day}}


def _parse_iso(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _offset_seconds(value) -> int | None:
    """Parse an offset like '28800s' -> 28800."""
    if isinstance(value, str) and value.endswith("s"):
        try:
            return int(value[:-1])
        except ValueError:
            return None
    return None


def _civil_date_of(interval: dict) -> date | None:
    """The LOCAL civil start date of a notification interval."""
    ci = interval.get("civilIso8601TimeInterval") or {}
    s = ci.get("startTime")
    if isinstance(s, str) and len(s) >= 10:
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            pass
    d = ((interval.get("civilDateTimeInterval") or {}).get("startDateTime") or {}).get("date")
    if isinstance(d, dict) and d.get("year"):
        return date(d["year"], d["month"], d["day"])
    return None


def affected_local_dates(item: dict) -> set[date]:
    """Local civil days touched by one webhook notification item."""
    data = item.get("data") if isinstance(item, dict) else None
    if not isinstance(data, dict):
        return set()
    out: set[date] = set()
    for iv in data.get("intervals") or []:
        if isinstance(iv, dict):
            d = _civil_date_of(iv)
            if d:
                out.add(d)
    return out


# --- Google reads ---------------------------------------------------------------

def pull_daily_rollup(token: str, read_id: str, d: date) -> dict | None:
    """The dailyRollUp value object for `read_id` on local day `d`, or None if no data."""
    body = {"range": {"start": _civil(d), "end": _civil(d + timedelta(days=1))}}
    url = f"{_BASE}/users/me/dataTypes/{read_id}/dataPoints:dailyRollUp"
    r = httpx.post(url, headers=_auth(token), json=body, timeout=_TIMEOUT)
    r.raise_for_status()
    pts = r.json().get("rollupDataPoints") or []
    if not pts:
        return None
    for k, v in pts[0].items():  # the value object is the one non-civil key
        if k not in ("civilStartTime", "civilEndTime") and isinstance(v, dict):
            return v
    return None


def _point_local_date(dp: dict, read_id: str) -> date | None:
    """Local civil start date of a dataPoint (UTC start + offset)."""
    vo = dp.get(read_id) or {}
    iv = vo.get("interval") or vo.get("sampleTime") or {}
    start = _parse_iso(iv.get("startTime") or iv.get("physicalTime"))
    if not start:
        return None
    off = _offset_seconds(iv.get("startUtcOffset")) or 0
    return (start + timedelta(seconds=off)).date()


def pull_daily_value(token: str, read_id: str, d: date, date_field: str) -> dict | None:
    """For 'daily' types (resting-HR, HRV) that aren't rollup-able: list the one point on day
    `d` (filtered by its `date` field) and return its value object, or None."""
    nxt = d + timedelta(days=1)
    flt = f'{date_field} >= "{d.isoformat()}" AND {date_field} < "{nxt.isoformat()}"'
    url = f"{_BASE}/users/me/dataTypes/{read_id}/dataPoints"
    r = httpx.get(url, params={"filter": flt, "pageSize": "5"}, headers=_auth(token), timeout=_TIMEOUT)
    r.raise_for_status()
    dps = r.json().get("dataPoints") or []
    if not dps:
        return None
    for k, v in dps[0].items():  # value object is the one non-meta key
        if k not in ("dataSource", "name") and isinstance(v, dict):
            return v
    return None


_EPOCH = datetime(1970, 1, 1)


def pull_intraday_hr(token: str, d: date, tz_off: int | None, bucket_min: int) -> list[dict]:
    """Pull the day's heart-rate samples (UTC window for the local day) and downsample to
    `bucket_min`-minute average-BPM buckets (bucket_min<=0 keeps raw samples). Returns
    [{start, end, avg, n}]."""
    offset = tz_off or 0
    start_utc = datetime(d.year, d.month, d.day) - timedelta(seconds=offset)
    end_utc = start_utc + timedelta(days=1)
    flt = (
        f'heart_rate.sample_time.physical_time >= "{start_utc.isoformat()}Z" '
        f'AND heart_rate.sample_time.physical_time < "{end_utc.isoformat()}Z"'
    )
    url = f"{_BASE}/users/me/dataTypes/heart-rate/dataPoints"
    samples: list[tuple[int, float]] = []
    page_token = None
    for _ in range(100):
        params = {"filter": flt, "pageSize": "1000"}
        if page_token:
            params["pageToken"] = page_token
        r = httpx.get(url, params=params, headers=_auth(token), timeout=_TIMEOUT)
        r.raise_for_status()
        j = r.json()
        for dp in j.get("dataPoints") or []:
            hr = dp.get("heartRate") or {}
            t = _parse_iso((hr.get("sampleTime") or {}).get("physicalTime"))
            bpm = _num(hr.get("beatsPerMinute"))
            if t is not None and bpm is not None:
                samples.append((int((t - _EPOCH).total_seconds()), bpm))
        page_token = j.get("nextPageToken")
        if not page_token:
            break

    def _utc(epoch: int) -> datetime:
        return datetime.fromtimestamp(epoch, timezone.utc).replace(tzinfo=None)

    if bucket_min <= 0:
        return [{"start": _utc(e), "end": _utc(e), "avg": round(b, 1), "n": 1} for e, b in samples]
    bsec = bucket_min * 60
    buckets: dict[int, tuple[float, int]] = {}
    for e, b in samples:
        k = e - (e % bsec)
        s, c = buckets.get(k, (0.0, 0))
        buckets[k] = (s + b, c + 1)
    return [
        {"start": _utc(k), "end": _utc(k + bsec), "avg": round(s / c, 1), "n": c}
        for k, (s, c) in sorted(buckets.items())
    ]


# Per-study opt-in intraday *sample* types (sleep-period, low-frequency — stored raw, no
# downsampling). Keyed by the datatype string we store on HealthDataPoint rows; values are
# (read_id, value-object key, scalar key inside it). Verified live 2026-06-18.
INTRADAY_SAMPLE_TYPES: dict[str, tuple[str, str, str]] = {
    "heart_rate_variability": (
        "heart-rate-variability", "heartRateVariability",
        "rootMeanSquareOfSuccessiveDifferencesMilliseconds",  # RMSSD ms
    ),
    "oxygen_saturation": ("oxygen-saturation", "oxygenSaturation", "percentage"),
}


def pull_intraday_samples(token: str, read_id: str, d: date, tz_off: int | None) -> list[dict]:
    """Raw instantaneous samples (HRV, SpO2) for local day `d`.

    These sample-time types aren't civil_start_time-filterable, so we filter on the
    `sample_time.physical_time` UTC window for the local day (same trick as intraday HR). They're
    sleep-period and low-frequency (tens of points/day), so the raw dataPoints are returned as-is."""
    offset = tz_off or 0
    start_utc = datetime(d.year, d.month, d.day) - timedelta(seconds=offset)
    end_utc = start_utc + timedelta(days=1)
    field = read_id.replace("-", "_")
    flt = (
        f'{field}.sample_time.physical_time >= "{start_utc.isoformat()}Z" '
        f'AND {field}.sample_time.physical_time < "{end_utc.isoformat()}Z"'
    )
    url = f"{_BASE}/users/me/dataTypes/{read_id}/dataPoints"
    out: list[dict] = []
    page_token = None
    for _ in range(50):  # safety bound
        params = {"filter": flt, "pageSize": "1000"}
        if page_token:
            params["pageToken"] = page_token
        r = httpx.get(url, params=params, headers=_auth(token), timeout=_TIMEOUT)
        r.raise_for_status()
        j = r.json()
        out.extend(j.get("dataPoints") or [])
        page_token = j.get("nextPageToken")
        if not page_token:
            break
    return out


def pull_points(
    token: str, read_id: str, d: date, page_size: int = 1000, filterable: bool = True
) -> list[dict]:
    """Raw intraday dataPoints for `read_id` on local day `d`.

    `filterable` types use the civil_start_time `filter`. Others (sleep, sample types) don't
    accept that filter, so we page the (newest-first) unfiltered list and stop once we pass `d`.
    """
    url = f"{_BASE}/users/me/dataTypes/{read_id}/dataPoints"
    out: list[dict] = []
    page_token = None

    if filterable:
        nxt = d + timedelta(days=1)
        flt = (
            f'{read_id}.interval.civil_start_time >= "{d.isoformat()}" '
            f'AND {read_id}.interval.civil_start_time < "{nxt.isoformat()}"'
        )
        for _ in range(100):  # safety bound on pagination
            params = {"filter": flt, "pageSize": str(page_size)}
            if page_token:
                params["pageToken"] = page_token
            r = httpx.get(url, params=params, headers=_auth(token), timeout=_TIMEOUT)
            r.raise_for_status()
            j = r.json()
            out.extend(j.get("dataPoints") or [])
            page_token = j.get("nextPageToken")
            if not page_token:
                break
        return out

    # Unfiltered, newest-first: collect day `d`, stop once points are older than it.
    for _ in range(50):
        params = {"pageSize": str(page_size)}
        if page_token:
            params["pageToken"] = page_token
        r = httpx.get(url, params=params, headers=_auth(token), timeout=_TIMEOUT)
        r.raise_for_status()
        j = r.json()
        stop = False
        for dp in j.get("dataPoints") or []:
            ld = _point_local_date(dp, read_id)
            if ld is None:
                continue
            if ld < d:
                stop = True
                break
            if ld == d:
                out.append(dp)
        page_token = j.get("nextPageToken")
        if stop or not page_token:
            break
    return out


def _probe_tz_offset(token: str, d: date) -> int | None:
    """One-request probe for the local UTC offset on day `d`, via a single `steps` point.

    Used to anchor intraday HR/HRV/SpO2 windows when no list points were stored that day (e.g.
    intraday activity is off, so steps/distance aren't pulled)."""
    nxt = d + timedelta(days=1)
    flt = (
        f'steps.interval.civil_start_time >= "{d.isoformat()}" '
        f'AND steps.interval.civil_start_time < "{nxt.isoformat()}"'
    )
    url = f"{_BASE}/users/me/dataTypes/steps/dataPoints"
    r = httpx.get(url, params={"filter": flt, "pageSize": "1"}, headers=_auth(token), timeout=_TIMEOUT)
    r.raise_for_status()
    for dp in r.json().get("dataPoints") or []:
        vo = dp.get("steps") or {}
        off = _offset_seconds((vo.get("interval") or {}).get("startUtcOffset"))
        if off is not None:
            return off
    return None


# --- aggregation ----------------------------------------------------------------

def _point_interval(dp: dict, value_obj: dict) -> tuple[datetime | None, datetime | None, int | None]:
    iv = value_obj.get("interval") or value_obj.get("sampleTime") or {}
    start = _parse_iso(iv.get("startTime") or iv.get("physicalTime"))
    end = _parse_iso(iv.get("endTime"))
    off = _offset_seconds(iv.get("startUtcOffset"))
    return start, end, off


def aggregate_sleep(points: list[dict]) -> dict:
    """Per-stage minutes from sleep `stages[]`; asleep = total minus AWAKE."""
    stages: dict[str, float] = {}
    segments = 0
    for p in points:
        sl = p.get("sleep") or {}
        for st in sl.get("stages") or []:
            start, end = _parse_iso(st.get("startTime")), _parse_iso(st.get("endTime"))
            if not (start and end):
                continue
            mins = (end - start).total_seconds() / 60.0
            stages[st.get("type", "UNKNOWN")] = stages.get(st.get("type", "UNKNOWN"), 0.0) + mins
        segments += 1
    total = sum(stages.values())
    asleep = total - stages.get("AWAKE", 0.0)
    return {
        "total_min": round(total),
        "asleep_min": round(asleep),
        "stages": {k: round(v) for k, v in stages.items()},
        "segments": segments,
    }


# --- consolidation --------------------------------------------------------------

# Skip Google refresh while the stored access token is still usable. Refreshing on every
# consolidate_day (the 0.9.4 behavior) issued an UPDATE of provider_accounts at the start of
# each local day and left that exclusive row lock in the caller's transaction for the whole
# Google pull — a lock-wait timeout on that flush aborts the request before any data is read.
_REFRESH_MARGIN = timedelta(minutes=5)
_TOKEN_LOCK_ATTEMPTS = 3
_TOKEN_LOCK_SLEEP_SECONDS = 0.4


def _access_token_still_fresh(account: ProviderAccount) -> bool:
    if not account.access_token or not account.token_expires_at:
        return False
    return account.token_expires_at > datetime.utcnow() + _REFRESH_MARGIN


def _persist_refreshed_tokens(
    db: Session,
    account_id: int,
    access_enc: str,
    refresh_enc: str | None,
    expires_at: datetime | None,
) -> None:
    """Commit token columns on a short-lived session bound to the same engine.

    A separate connection (MariaDB queue pool) keeps the caller's uncommitted
    consolidation rows out of this transaction, and releases the provider_accounts
    exclusive lock as soon as the UPDATE commits — before provider HTTP. Retries
    lock-wait / deadlock a few times. Logs class/errno only, never SQL params.
    """
    token_db = Session(bind=db.get_bind(), autoflush=False, expire_on_commit=True)
    try:
        last_exc: BaseException | None = None
        for attempt in range(1, _TOKEN_LOCK_ATTEMPTS + 1):
            try:
                row = token_db.get(ProviderAccount, account_id)
                if row is None:
                    raise RuntimeError("provider account disappeared during token persist")
                row.access_token = access_enc
                if refresh_enc is not None:
                    row.refresh_token = refresh_enc
                row.token_expires_at = expires_at
                token_db.commit()
                return
            except OperationalError as exc:
                last_exc = exc
                token_db.rollback()
                if not is_lock_wait_error(exc) or attempt == _TOKEN_LOCK_ATTEMPTS:
                    log.error(
                        "token persist failed account_id=%s attempt=%s summary=%s",
                        account_id,
                        attempt,
                        safe_exc_summary(exc),
                    )
                    raise
                log.warning(
                    "token persist lock wait account_id=%s attempt=%s/%s summary=%s",
                    account_id,
                    attempt,
                    _TOKEN_LOCK_ATTEMPTS,
                    safe_exc_summary(exc),
                )
                time.sleep(_TOKEN_LOCK_SLEEP_SECONDS * attempt)
        if last_exc is not None:
            raise last_exc
    finally:
        token_db.close()


def _fresh_token(db: Session, account: ProviderAccount) -> str:
    """Return a usable access token, refreshing only when expired / near expiry.

    Google refresh tokens are typically reusable (unlike Oura), but the persist must still
    *commit* on its own short session: a same-session `flush()` leaves an exclusive row lock
    on `provider_accounts` for the rest of consolidate_day (minutes of provider I/O).
    Refreshes against the credential set that ISSUED this token (pinned on the account).
    Raises GrantRevokedError if revoked."""
    if _access_token_still_fresh(account):
        return decrypt(account.access_token)
    if not account.refresh_token:
        raise fitbit_gh.GrantRevokedError("no refresh token on record")
    creds = gh_creds.resolve_for_account(db, account)
    log.debug("refresh acct %s using creds source=%s", account.id, creds.source)
    res = fitbit_gh.refresh(creds, decrypt(account.refresh_token))
    access_enc = encrypt(res.access_token)
    refresh_enc = encrypt(res.refresh_token) if res.refresh_token else None
    _persist_refreshed_tokens(db, account.id, access_enc, refresh_enc, res.expires_at)
    # Caller identity map may still hold old ciphertext. Expire token columns so a later
    # commit of this session cannot write stale values back over the short persist.
    db.expire(account, ["access_token", "refresh_token", "token_expires_at", "updated_at"])
    return res.access_token


def _upsert_point(db: Session, account_id: int, datatype: str, d: date, dp: dict) -> None:
    value_obj = dp.get(DATATYPE_SPEC[datatype].read_id) or dp.get(datatype) or {}
    if not isinstance(value_obj, dict):
        value_obj = {}
    start, end, off = _point_interval(dp, value_obj)
    point_key = dp.get("name") or f"{datatype}|{start.isoformat() if start else id(dp)}"
    scalar = _first_number({k: v for k, v in value_obj.items() if k not in ("interval", "sampleTime")})

    row = db.scalar(
        select(HealthDataPoint).where(
            HealthDataPoint.provider_account_id == account_id,
            HealthDataPoint.datatype == datatype,
            HealthDataPoint.point_key == point_key,
        )
    )
    if row is None:
        row = HealthDataPoint(provider_account_id=account_id, datatype=datatype, point_key=point_key)
        db.add(row)
        # Session is autoflush=False, so the SELECT above can't see rows added earlier in this
        # same run. Flush now so a later duplicate point_key in the same pull (Google can return
        # overlapping dataPoints across pages, or two name-less points sharing a start minute)
        # finds this row and updates it instead of adding a second, which would violate
        # uq_hdp_acct_dt_key at commit.
        db.flush()
    row.local_date = d
    row.start_time = start
    row.end_time = end
    row.tz_offset_seconds = off
    row.value = scalar
    row.payload = dp


def _upsert_hr_bucket(db: Session, account_id: int, d: date, bkt: dict, offset: int, bucket_min: int) -> None:
    point_key = f"heart_rate|{bkt['start'].isoformat()}"
    row = db.scalar(
        select(HealthDataPoint).where(
            HealthDataPoint.provider_account_id == account_id,
            HealthDataPoint.datatype == "heart_rate",
            HealthDataPoint.point_key == point_key,
        )
    )
    if row is None:
        row = HealthDataPoint(provider_account_id=account_id, datatype="heart_rate", point_key=point_key)
        db.add(row)
        db.flush()  # see _upsert_point: flush so same-run duplicate buckets update, not re-add
    row.local_date = d
    row.start_time = bkt["start"]
    row.end_time = bkt["end"]
    row.tz_offset_seconds = offset
    row.value = bkt["avg"]
    row.payload = {"bpm_avg": bkt["avg"], "samples": bkt["n"], "bucket_minutes": bucket_min}


def _upsert_sample_point(
    db: Session, account_id: int, datatype: str, value_key: str, scalar_key: str, d: date, dp: dict
) -> None:
    """Upsert one instantaneous sample (HRV/SpO2) as a HealthDataPoint, keyed by its sample time."""
    vo = dp.get(value_key) or {}
    st = vo.get("sampleTime") or {}
    t = _parse_iso(st.get("physicalTime"))
    off = _offset_seconds(st.get("utcOffset"))
    val = _num(vo.get(scalar_key))
    point_key = f"{datatype}|{t.isoformat() if t else id(dp)}"
    row = db.scalar(
        select(HealthDataPoint).where(
            HealthDataPoint.provider_account_id == account_id,
            HealthDataPoint.datatype == datatype,
            HealthDataPoint.point_key == point_key,
        )
    )
    if row is None:
        row = HealthDataPoint(provider_account_id=account_id, datatype=datatype, point_key=point_key)
        db.add(row)
        db.flush()  # see _upsert_point: flush so same-run duplicate samples update, not re-add
    row.local_date = d
    row.start_time = t
    row.end_time = t
    row.tz_offset_seconds = off
    row.value = val
    row.payload = dp


def bucket_sum_points(points: list[dict], read_id: str, bucket_min: int) -> list[dict]:
    """Integrate summable 1-min list points (steps/distance) into `bucket_min`-minute SUM buckets.

    Returns [{start, end, sum, n, off}] sorted by start. `bucket_min <= 0` keeps each point as its
    own 1-min bucket (passthrough). Mirrors the bucketing math in `pull_intraday_hr`."""
    parsed: list[tuple[datetime, float, int | None]] = []
    for dp in points:
        vo = dp.get(read_id) or {}
        if not isinstance(vo, dict):
            continue
        start, _end, off = _point_interval(dp, vo)
        val = _first_number({k: v for k, v in vo.items() if k not in ("interval", "sampleTime")})
        if start is None or val is None:
            continue
        parsed.append((start, val, off))

    if bucket_min <= 0:
        return [
            {"start": s, "end": s + timedelta(minutes=1), "sum": v, "n": 1, "off": o}
            for s, v, o in parsed
        ]

    bsec = bucket_min * 60
    buckets: dict[int, list] = {}  # epoch -> [sum, n, off]
    for s, v, o in parsed:
        epoch = int((s - _EPOCH).total_seconds())
        k = epoch - (epoch % bsec)
        b = buckets.get(k)
        if b is None:
            buckets[k] = [v, 1, o]
        else:
            b[0] += v
            b[1] += 1
            if b[2] is None:
                b[2] = o
    out = []
    for k in sorted(buckets):
        total, n, off = buckets[k]
        start = datetime.fromtimestamp(k, timezone.utc).replace(tzinfo=None)
        out.append(
            {"start": start, "end": start + timedelta(seconds=bsec),
             "sum": round(total, 2), "n": n, "off": off}
        )
    return out


def bucket_samples_avg_min(
    pts: list[dict], value_key: str, scalar_key: str, bucket_min: int
) -> list[dict]:
    """Downsample instantaneous samples (SpO2) into `bucket_min`-minute buckets, keeping both the
    average and the bucket minimum (desaturation nadir). Returns [{start, end, avg, min, n, off}]."""
    bsec = bucket_min * 60
    buckets: dict[int, list] = {}  # epoch -> [sum, min, n, off]
    for dp in pts:
        vo = dp.get(value_key) or {}
        st = vo.get("sampleTime") or {}
        t = _parse_iso(st.get("physicalTime"))
        val = _num(vo.get(scalar_key))
        if t is None or val is None:
            continue
        off = _offset_seconds(st.get("utcOffset"))
        epoch = int((t - _EPOCH).total_seconds())
        k = epoch - (epoch % bsec)
        b = buckets.get(k)
        if b is None:
            buckets[k] = [val, val, 1, off]
        else:
            b[0] += val
            b[1] = min(b[1], val)
            b[2] += 1
            if b[3] is None:
                b[3] = off
    out = []
    for k in sorted(buckets):
        total, mn, n, off = buckets[k]
        start = datetime.fromtimestamp(k, timezone.utc).replace(tzinfo=None)
        out.append(
            {"start": start, "end": start + timedelta(seconds=bsec),
             "avg": round(total / n, 1), "min": round(mn, 1), "n": n, "off": off}
        )
    return out


def _upsert_value_bucket(
    db: Session, account_id: int, datatype: str, d: date, bkt: dict, value, payload: dict
) -> None:
    """Upsert one aggregated bucket (steps/distance sum, SpO2 avg) as a HealthDataPoint."""
    point_key = f"{datatype}|{bkt['start'].isoformat()}"
    row = db.scalar(
        select(HealthDataPoint).where(
            HealthDataPoint.provider_account_id == account_id,
            HealthDataPoint.datatype == datatype,
            HealthDataPoint.point_key == point_key,
        )
    )
    if row is None:
        row = HealthDataPoint(provider_account_id=account_id, datatype=datatype, point_key=point_key)
        db.add(row)
        db.flush()  # see _upsert_point: flush so same-run duplicate buckets update, not re-add
    row.local_date = d
    row.start_time = bkt["start"]
    row.end_time = bkt["end"]
    row.tz_offset_seconds = bkt.get("off") or 0
    row.value = value
    row.payload = payload


def _sorted_data_points(points: list[dict], read_id: str) -> list[dict]:
    """Stable insert order so concurrent rewrites take unique-index locks in one direction."""

    def _key(dp: dict) -> tuple[str, str]:
        name = dp.get("name") if isinstance(dp.get("name"), str) else ""
        vo = dp.get(read_id) if isinstance(dp.get(read_id), dict) else {}
        start, _end, _off = _point_interval(dp, vo)
        return (name, start.isoformat() if start else "")

    return sorted(points, key=_key)


def _replace_points_for_day(db: Session, account_id: int, datatype: str, d: date) -> None:
    """Delete existing intraday points for (account, datatype, local day) before re-inserting.

    Makes consolidation self-cleaning across granularity changes (e.g. switching raw 1-min steps to
    5-min buckets, or disabling intraday) and keeps re-runs idempotent.

    Selects matching primary keys (account + datatype + day, id order) and deletes those
    ids in small chunks. A range DELETE on the secondary `local_date` / `datatype` indexes
    can gap-lock other accounts' rows under MariaDB REPEATABLE READ.
    """
    id_stmt = (
        select(HealthDataPoint.id)
        .where(
            HealthDataPoint.provider_account_id == account_id,
            HealthDataPoint.datatype == datatype,
            HealthDataPoint.local_date == d,
        )
        .order_by(HealthDataPoint.id)
    )
    bind = db.get_bind()
    if bind is not None and bind.dialect.name != "sqlite":
        id_stmt = id_stmt.with_for_update()
    ids = list(db.scalars(id_stmt))
    for i in range(0, len(ids), _POINT_DELETE_CHUNK):
        chunk = ids[i : i + _POINT_DELETE_CHUNK]
        db.execute(delete(HealthDataPoint).where(HealthDataPoint.id.in_(chunk)))
        db.flush()


def _upsert_paired_device(db: Session, account_id: int, dev: dict) -> None:
    """Upsert one PairedDevice snapshot row (keyed by the Google resource `name`)."""
    name = dev.get("name") or dev.get("macAddress")
    if not name:
        return
    row = db.scalar(
        select(PairedDevice).where(
            PairedDevice.provider_account_id == account_id,
            PairedDevice.device_name == name,
        )
    )
    if row is None:
        row = PairedDevice(provider_account_id=account_id, device_name=name)
        db.add(row)
        db.flush()  # see _upsert_point: same-run dedupe under autoflush=False
    row.device_type = dev.get("deviceType")
    row.device_version = dev.get("deviceVersion")
    row.battery_level = _to_int(dev.get("batteryLevel"))
    row.battery_status = dev.get("batteryStatus")
    row.last_sync_time = _parse_iso(dev.get("lastSyncTime"))
    row.mac_address = dev.get("macAddress")
    row.features = dev.get("features")
    row.raw_json = dev


def refresh_paired_devices(db: Session, account: ProviderAccount, token: str) -> int:
    """Replace the account's paired-device snapshots with what Google currently reports.

    Upserts every device from GET /users/me/pairedDevices, then deletes stored rows whose
    resource name is no longer in that response (unpaired / replaced trackers or scales).
    A tracker and a scale that are both currently paired both stay. Returns the count
    Google returned. Battery/sync are "now" values, so callers only refresh when
    consolidating a recent day. Fault-isolated by the caller; the settings.readonly
    scope must be on the grant. A failed list (raised by the Google call) must not
    prune — the caller catches HTTP errors before this returns."""
    devices = fitbit_gh.list_paired_devices(token)
    seen: set[str] = set()
    for dev in devices:
        if not isinstance(dev, dict):
            continue
        name = dev.get("name") or dev.get("macAddress")
        if name:
            seen.add(name)
        _upsert_paired_device(db, account.id, dev)
    stmt = delete(PairedDevice).where(PairedDevice.provider_account_id == account.id)
    if seen:
        stmt = stmt.where(PairedDevice.device_name.notin_(seen))
    db.execute(stmt)
    db.flush()
    return len(devices)


def _get_or_create_state(db: Session, account_id: int, d: date) -> ConsolidationState:
    row = db.scalar(
        select(ConsolidationState).where(
            ConsolidationState.provider_account_id == account_id,
            ConsolidationState.local_date == d,
        )
    )
    if row is None:
        row = ConsolidationState(provider_account_id=account_id, local_date=d, status="pending")
        db.add(row)
        db.flush()
    return row


def _subject_is_archived(subject) -> bool:
    return bool(subject is not None and subject.archived_at)


def _outside_collection_window(subject, d: date) -> bool:
    """True if `d` falls outside the subject's optional [collection_start, collection_end]
    (inclusive, subject-local days). Either bound may be None = unbounded on that side."""
    if subject is None:
        return False
    if subject.collection_start and d < subject.collection_start:
        return True
    if subject.collection_end and d > subject.collection_end:
        return True
    return False


def consolidate_day(db: Session, account: ProviderAccount, d: date) -> ConsolidationState:
    """Pull + aggregate one subject-day into `daily_health` (+ raw points). Idempotent.

    Days outside the subject's data-collection window are skipped (no API pull) so the window
    is enforced uniformly across every trigger that routes through here (real-time webhook,
    nightly safety-net, on-demand backfill). Archived subjects are skipped the same way —
    they must already be revoked, so this is belt-and-suspenders against a leftover dirty day.

    Serialized per provider account so overlapping webhook drains, the scheduler, the
    nightly job, and on-demand pulls cannot rewrite `health_data_points` at the same time.
    Deadlocks and lock-wait timeouts retry on a fresh session before the day is marked error."""
    with account_consolidation_lock(db, account.id):
        return run_with_lock_retry(db, account, d, _consolidate_day_locked)


def _consolidate_day_locked(db: Session, account: ProviderAccount, d: date) -> ConsolidationState:
    state = _get_or_create_state(db, account.id, d)
    if _subject_is_archived(account.subject):
        state.status, state.detail, state.completed_at = (
            "skipped", "subject archived", datetime.utcnow()
        )
        db.commit()
        return state
    if _outside_collection_window(account.subject, d):
        state.status, state.detail, state.completed_at = (
            "skipped", "outside collection window", datetime.utcnow()
        )
        db.commit()
        return state
    try:
        token = _fresh_token(db, account)
    except fitbit_gh.GrantRevokedError as exc:
        from app.accounts import mark_revoked
        mark_revoked(db, account)
        state.status, state.detail, state.completed_at = "error", f"grant revoked: {exc}", datetime.utcnow()
        db.commit()
        return state

    metrics: dict = {}
    typed: dict = {}
    errors: dict = {}
    tz_off: int | None = None
    point_count = 0

    settings = get_settings()
    subj = db.get(Subject, account.subject_id)
    study = db.get(Study, subj.study_id) if subj else None

    # Each metric is pulled independently and fault-isolated: the dataPoints API supports
    # different methods per dataType (e.g. height isn't rollup-able, floors/calories aren't
    # listable), so one type's 4xx must not fail the whole day. Failures are recorded but skipped.
    for name, spec in DATATYPE_SPEC.items():
        # Daily summary via rollup.
        if spec.rollup:
            try:
                value_obj = pull_daily_rollup(token, spec.read_id, d)
                if value_obj is not None:
                    metrics[name] = value_obj
                    if spec.typed_col:
                        raw = value_obj.get(spec.headline_key) if spec.headline_key else None
                        if raw is None:
                            raw = _first_number(value_obj)
                        typed[spec.typed_col] = (
                            spec.to_typed(raw) if (spec.to_typed and raw is not None) else _num(raw)
                        )
            except httpx.HTTPStatusError as exc:
                errors[f"{name}:rollup"] = exc.response.status_code
                log.warning("rollup %s failed: %s %s", name, exc.response.status_code, exc.response.text[:120])
        # Raw points (+ sleep aggregation) via list.
        if not spec.list_:
            continue
        # Steps/distance: intraday is OPT-IN per study (the daily totals come from the rollup
        # above regardless). When off, skip the pull and clear any previously stored points; when
        # on, integrate the 1-min points into N-minute SUM buckets before storing.
        if name in ("steps", "distance"):
            if not (study and study.ingest_intraday_activity):
                _replace_points_for_day(db, account.id, name, d)
                continue
            try:
                points = pull_points(
                    token, spec.read_id, d, page_size=spec.page_size, filterable=spec.filterable
                )
                bucket_min = settings.steps_bucket_minutes
                buckets = bucket_sum_points(points, spec.read_id, bucket_min)
                _replace_points_for_day(db, account.id, name, d)
                for bkt in buckets:
                    _upsert_value_bucket(
                        db, account.id, name, d, bkt, bkt["sum"],
                        {"sum": bkt["sum"], "samples": bkt["n"], "bucket_minutes": bucket_min},
                    )
                    if tz_off is None and bkt.get("off") is not None:
                        tz_off = bkt["off"]
                point_count += len(buckets)
            except httpx.HTTPStatusError as exc:
                errors[f"{name}:list"] = exc.response.status_code
                log.warning("list %s failed: %s %s", name, exc.response.status_code, exc.response.text[:120])
            continue
        try:
            points = pull_points(
                token, spec.read_id, d, page_size=spec.page_size, filterable=spec.filterable
            )
            points = _sorted_data_points(points, spec.read_id)
            point_count += len(points)
            for dp in points:
                _upsert_point(db, account.id, name, d, dp)
                if tz_off is None:
                    vo = dp.get(spec.read_id) or {}
                    tz_off = _offset_seconds((vo.get("interval") or {}).get("startUtcOffset"))
            if name == "sleep" and points:
                s = aggregate_sleep(points)
                metrics["sleep"] = s
                typed["sleep_minutes"] = s["asleep_min"]
            elif name == "exercise":
                metrics["exercise"] = {"count": len(points)}
        except httpx.HTTPStatusError as exc:
            errors[f"{name}:list"] = exc.response.status_code
            log.warning("list %s failed: %s %s", name, exc.response.status_code, exc.response.text[:120])

    # Heart rate + HRV — pull-only (NOT webhook-subscribable). heart-rate has a daily rollup
    # (avg/min/max BPM); resting-HR and HRV are day-keyed list types. Fault-isolated.
    try:
        hr = pull_daily_rollup(token, "heart-rate", d)
        if hr:
            metrics["heart_rate"] = hr
            avg = _num(hr.get("beatsPerMinuteAvg"))
            if avg is not None:
                typed["hr_avg"] = round(avg, 1)
    except httpx.HTTPStatusError as exc:
        errors["heart_rate:rollup"] = exc.response.status_code
    try:
        rhr = pull_daily_value(token, "daily-resting-heart-rate", d, "daily_resting_heart_rate.date")
        if rhr:
            metrics["resting_hr"] = rhr
            bpm = _num(rhr.get("beatsPerMinute"))
            if bpm is not None:
                typed["resting_hr"] = int(bpm)
    except httpx.HTTPStatusError as exc:
        errors["resting_hr:list"] = exc.response.status_code
    try:
        hrv = pull_daily_value(token, "daily-heart-rate-variability", d, "daily_heart_rate_variability.date")
        if hrv:
            metrics["hrv"] = hrv
            ms = _num(hrv.get("averageHeartRateVariabilityMilliseconds"))
            if ms is not None:
                typed["hrv_ms"] = round(ms, 1)
    except httpx.HTTPStatusError as exc:
        errors["hrv:list"] = exc.response.status_code

    # SpO2 (blood oxygen) — pull-only (NOT webhook-subscribable). The daily summary is a
    # day-keyed list type (typically computed during sleep): avg + lower/upper bound %.
    try:
        spo2 = pull_daily_value(token, "daily-oxygen-saturation", d, "daily_oxygen_saturation.date")
        if spo2:
            metrics["spo2"] = spo2
            avg = _num(spo2.get("averagePercentage"))
            if avg is not None:
                typed["spo2_avg"] = round(avg, 1)
    except httpx.HTTPStatusError as exc:
        errors["spo2:list"] = exc.response.status_code

    # Active Zone Minutes — pull-only daily rollup (NOT listable/subscribable). Per-zone minutes;
    # Fitbit weights fat-burn x1 and cardio/peak x2 for the headline total. Fault-isolated.
    try:
        azm = pull_daily_rollup(token, "active-zone-minutes", d)
        if azm:
            cardio = _to_int(azm.get("sumInCardioHeartZone")) or 0
            peak = _to_int(azm.get("sumInPeakHeartZone")) or 0
            fat_burn = _to_int(azm.get("sumInFatBurnHeartZone")) or 0
            total = fat_burn + 2 * (cardio + peak)
            metrics["active_zone_minutes"] = {
                "cardio": cardio, "peak": peak, "fat_burn": fat_burn, "total": total,
            }
            typed["azm_total"] = total
    except httpx.HTTPStatusError as exc:
        errors["active_zone_minutes:rollup"] = exc.response.status_code

    # Active minutes by activity level — pull-only daily rollup. Headline is MVPA
    # (moderate + vigorous, the public-health standard); per-level minutes kept in metrics.
    try:
        am = pull_daily_rollup(token, "active-minutes", d)
        if am:
            levels: dict[str, int] = {}
            for it in am.get("activeMinutesRollupByActivityLevel") or []:
                lvl = (it.get("activityLevel") or "").lower()
                mins = _to_int(it.get("activeMinutesSum"))
                if lvl and mins is not None:
                    levels[lvl] = mins
            if levels:
                mvpa = levels.get("moderate", 0) + levels.get("vigorous", 0)
                metrics["active_minutes"] = {**levels, "mvpa": mvpa}
                typed["mvpa_minutes"] = mvpa
    except httpx.HTTPStatusError as exc:
        errors["active_minutes:rollup"] = exc.response.status_code

    # Intraday HR/HRV/SpO2 windows are anchored on local-day midnight, so they need the day's UTC
    # offset. It's normally captured from the list points above, but when intraday activity is off
    # (steps/distance not pulled) fall back to a one-point probe so the window stays correct.
    if tz_off is None and study and (
        study.ingest_intraday_hr or study.ingest_intraday_hrv or study.ingest_intraday_spo2
    ):
        try:
            tz_off = _probe_tz_offset(token, d)
        except httpx.HTTPStatusError:
            pass

    # Intraday heart rate — OPT-IN per study, downsampled to N-minute buckets (raw HR is
    # 1000+ samples/day). Stored as `heart_rate` points so they show in the day expansion + export.
    if study and study.ingest_intraday_hr:
        try:
            bucket_min = settings.hr_downsample_minutes
            buckets = pull_intraday_hr(token, d, tz_off, bucket_min)
            for bkt in buckets:
                _upsert_hr_bucket(db, account.id, d, bkt, tz_off or 0, bucket_min)
            point_count += len(buckets)
            hr_meta = metrics.get("heart_rate")
            if isinstance(hr_meta, dict):
                hr_meta["intraday_buckets"] = len(buckets)
                hr_meta["bucket_minutes"] = bucket_min
        except httpx.HTTPStatusError as exc:
            errors["heart_rate:intraday"] = exc.response.status_code

    # Intraday HRV / SpO2 — OPT-IN per study. HRV is ~5-min already → stored raw; SpO2 is ~1-min
    # → downsampled to N-min avg buckets (with bucket min). Each lands as
    # `heart_rate_variability` / `oxygen_saturation` points (day expansion + export).
    if study:
        spo2_bucket_min = settings.spo2_downsample_minutes
        for dt, enabled in (
            ("heart_rate_variability", study.ingest_intraday_hrv),
            ("oxygen_saturation", study.ingest_intraday_spo2),
        ):
            if not enabled:
                continue
            read_id, value_key, scalar_key = INTRADAY_SAMPLE_TYPES[dt]
            try:
                pts = pull_intraday_samples(token, read_id, d, tz_off)
                # SpO2 is ~1-min during sleep (~390/day): downsample to N-min avg buckets, keeping
                # the bucket minimum (desaturation nadir). HRV is already ~5-min — stored raw.
                if dt == "oxygen_saturation" and spo2_bucket_min > 0:
                    buckets = bucket_samples_avg_min(pts, value_key, scalar_key, spo2_bucket_min)
                    _replace_points_for_day(db, account.id, dt, d)
                    for bkt in buckets:
                        _upsert_value_bucket(
                            db, account.id, dt, d, bkt, bkt["avg"],
                            {"spo2_avg": bkt["avg"], "spo2_min": bkt["min"],
                             "samples": bkt["n"], "bucket_minutes": spo2_bucket_min},
                        )
                    point_count += len(buckets)
                    metrics.setdefault("intraday", {})[dt] = len(buckets)
                else:
                    pts = _sorted_data_points(pts, read_id)
                    for dp in pts:
                        _upsert_sample_point(db, account.id, dt, value_key, scalar_key, d, dp)
                    point_count += len(pts)
                    metrics.setdefault("intraday", {})[dt] = len(pts)
            except httpx.HTTPStatusError as exc:
                errors[f"{dt}:intraday"] = exc.response.status_code

    # Paired-device snapshot (battery, last sync, model) — profile data, not per-day. Battery is
    # a "now" value, so only refresh when consolidating a recent day to avoid hitting the
    # HealthProfile endpoint once per day on long backfills. Fault-isolated.
    if d >= date.today() - timedelta(days=2):
        try:
            n = refresh_paired_devices(db, account, token)
            metrics["paired_devices"] = {"count": n}
        except httpx.HTTPStatusError as exc:
            errors["paired_devices"] = exc.response.status_code

    if errors:
        metrics["_errors"] = errors
    _upsert_daily(db, account, d, typed, metrics, point_count, tz_off)
    state.status, state.detail, state.completed_at = "done", None, datetime.utcnow()
    db.commit()
    return state


def _fresh_state_row(db: Session, state_id: int) -> ConsolidationState | None:
    """Re-read a queue row from the database, ignoring any stale identity-map copy."""
    db.expire_all()
    return db.scalar(
        select(ConsolidationState)
        .where(ConsolidationState.id == state_id)
        .execution_options(populate_existing=True)
    )


def _next_requested_at(previous: datetime | None) -> datetime:
    """Advance requested_at so a finisher can see a re-dirty even at 1-second DATETIME precision."""
    now = datetime.utcnow()
    if previous is not None and now <= previous:
        return previous + timedelta(seconds=1)
    return now


def mark_dirty(db: Session, account_id: int, dates) -> int:
    """Mark (account, day) rows `pending` for (re)consolidation. Returns count marked.

    A day already `running` stays running: flipping it to `pending` would let a second
    drain claim it while the first pull is still writing points. The in-flight run
    re-queues the day afterwards if `requested_at` moved. Status changes use a
    conditional UPDATE so a concurrent claim cannot be overwritten from a stale read.
    """
    n = 0
    for d in dates:
        for _attempt in range(4):
            # End the current snapshot before each read. MariaDB REPEATABLE READ
            # would otherwise keep showing the status from the first SELECT, so a
            # failed conditional UPDATE could retry against a stale `done`/`error`.
            db.commit()
            row = db.scalar(
                select(ConsolidationState)
                .where(
                    ConsolidationState.provider_account_id == account_id,
                    ConsolidationState.local_date == d,
                )
                .execution_options(populate_existing=True)
            )
            if row is None:
                try:
                    db.add(
                        ConsolidationState(
                            provider_account_id=account_id,
                            local_date=d,
                            status="pending",
                        )
                    )
                    db.commit()
                    break
                except IntegrityError:
                    db.rollback()
                    continue
            if row.status == "pending":
                break
            bumped = _next_requested_at(row.requested_at)
            if row.status == "running":
                result = db.execute(
                    update(ConsolidationState)
                    .where(
                        ConsolidationState.id == row.id,
                        ConsolidationState.status == "running",
                    )
                    .values(requested_at=bumped)
                )
            else:
                result = db.execute(
                    update(ConsolidationState)
                    .where(
                        ConsolidationState.id == row.id,
                        ConsolidationState.status == row.status,
                    )
                    .values(status="pending", completed_at=None, requested_at=bumped)
                )
            db.commit()
            if result.rowcount == 1:
                break
        n += 1
    return n


def _claim_pending_row(db: Session, state_id: int) -> bool:
    """Atomically take a pending queue row. True if this drain owns it."""
    result = db.execute(
        update(ConsolidationState)
        .where(
            ConsolidationState.id == state_id,
            ConsolidationState.status == "pending",
        )
        .values(status="running")
    )
    db.commit()
    return result.rowcount == 1


def reclaim_orphaned_running(db: Session) -> int:
    """Return `running` rows to `pending` when no live worker holds the account lock.

    A crashed drain leaves `running` behind. GET_LOCK / the SQLite thread lock is
    released when that worker's connection or process dies, so a free lock means
    the row is orphaned. A still-running worker holds the lock and is left alone.
    """
    rows = list(
        db.execute(
            select(ConsolidationState.id, ConsolidationState.provider_account_id).where(
                ConsolidationState.status == "running"
            )
        )
    )
    # End the snapshot from the listing query. MariaDB REPEATABLE READ would otherwise
    # hide a concurrent `done` commit when we re-read after taking the account lock.
    db.commit()
    reclaimed = 0
    for state_id, account_id in rows:
        with try_account_consolidation_lock(db, account_id) as acquired:
            if not acquired:
                continue
            db.commit()
            result = db.execute(
                update(ConsolidationState)
                .where(
                    ConsolidationState.id == state_id,
                    ConsolidationState.status == "running",
                )
                .values(status="pending", detail=None)
            )
            db.commit()
            if result.rowcount == 1:
                reclaimed += 1
    return reclaimed


def _requeue_if_rerun_requested(
    db: Session, state_id: int, claimed_requested_at: datetime | None
) -> None:
    """If a webhook dirtied this day while it was running, put it back on the queue."""
    db.commit()
    fresh = _fresh_state_row(db, state_id)
    if fresh is None or fresh.status not in ("done", "skipped", "error"):
        return
    if claimed_requested_at is None or fresh.requested_at is None:
        return
    if fresh.requested_at > claimed_requested_at:
        db.execute(
            update(ConsolidationState)
            .where(
                ConsolidationState.id == state_id,
                ConsolidationState.status == fresh.status,
            )
            .values(status="pending", completed_at=None, detail=None)
        )
        db.commit()


def _record_drain_failure(
    db: Session,
    state_id: int,
    account_id: int,
    local_date: date,
    exc: BaseException,
    claimed_requested_at: datetime | None = None,
) -> str:
    """Persist a drain failure without clobbering a concurrent winner's `done`/`skipped`.

    Only a row this drain still owns (`running`) is rewritten. A webhook that dirtied
    the day during the failed pull re-queues it as `pending` instead of `error`.
    Returns the status left on the row (`done`, `skipped`, `pending`, `error`, or `missing`).
    """
    db.rollback()
    log.exception("consolidate_day failed for acct %s %s", account_id, local_date)
    for _attempt in range(4):
        db.commit()
        fresh = _fresh_state_row(db, state_id)
        if fresh is None:
            return "missing"
        if fresh.status in ("done", "skipped"):
            log.warning(
                "consolidate_day failed after concurrent success acct %s %s; keeping status=%s",
                account_id,
                local_date,
                fresh.status,
            )
            return fresh.status
        if fresh.status == "pending":
            return "pending"
        if fresh.status != "running":
            return fresh.status
        redirty = (
            claimed_requested_at is not None
            and fresh.requested_at is not None
            and fresh.requested_at > claimed_requested_at
        )
        if isinstance(exc, ConsolidationLockTimeout) or redirty:
            result = db.execute(
                update(ConsolidationState)
                .where(
                    ConsolidationState.id == state_id,
                    ConsolidationState.status == "running",
                )
                .values(status="pending", detail=None, completed_at=None)
            )
            db.commit()
            if result.rowcount == 1:
                return "pending"
            continue
        # Match the requested_at we just read so a webhook bump between the read
        # and this write cannot be stored as `error`.
        error_where = [
            ConsolidationState.id == state_id,
            ConsolidationState.status == "running",
        ]
        if fresh.requested_at is None:
            error_where.append(ConsolidationState.requested_at.is_(None))
        else:
            error_where.append(ConsolidationState.requested_at == fresh.requested_at)
        result = db.execute(
            update(ConsolidationState)
            .where(*error_where)
            .values(status="error", detail=str(exc)[:500])
        )
        db.commit()
        if result.rowcount == 1:
            return "error"
    fresh = _fresh_state_row(db, state_id)
    return fresh.status if fresh is not None else "missing"


def _lock_retry_attempts() -> int:
    try:
        n = int(get_settings().consolidate_lock_retry_attempts)
    except (TypeError, ValueError):
        n = 3
    return max(1, n)


def _lock_retry_sleep(attempt: int) -> None:
    """Jittered backoff after a failed attempt (`attempt` is 1-based)."""
    delay = _LOCK_RETRY_BASE_SECONDS * attempt + random.uniform(0, _LOCK_RETRY_BASE_SECONDS)
    time.sleep(delay)


def _session_like(db: Session) -> Session:
    """Fresh session on the same engine as `db` (tests do not use SessionLocal)."""
    return Session(bind=db.get_bind(), autoflush=False, expire_on_commit=True)


def run_with_lock_retry(db: Session, account: ProviderAccount, d: date, locked_fn) -> ConsolidationState:
    """Run a locked consolidate body; retry MariaDB 1213/1205 on a fresh session.

    The caller holds the per-account lock and, on the drain path, has already claimed
    the queue row (`running`). Retries keep that claim. Status is marked `error` only
    after the caller sees the last failure.
    """
    account_id = account.id
    attempts = _lock_retry_attempts()
    session = db
    extra: Session | None = None
    try:
        for attempt in range(1, attempts + 1):
            try:
                acct = account if session is db else session.get(ProviderAccount, account_id)
                if acct is None:
                    raise RuntimeError("provider account disappeared during consolidation retry")
                result = locked_fn(session, acct, d)
                if extra is None:
                    return result
                state_id = result.id
                extra.close()
                extra = None
                db.expire_all()
                row = db.get(ConsolidationState, state_id)
                if row is None:
                    raise RuntimeError("consolidation state disappeared after retry")
                return row
            except Exception as exc:
                try:
                    session.rollback()
                except Exception:  # noqa: BLE001 — connection may already be invalid
                    pass
                if extra is not None:
                    extra.close()
                    extra = None
                    session = db
                if not is_lock_wait_error(exc) or attempt == attempts:
                    raise
                log.warning(
                    "consolidate lock retry account_id=%s date=%s attempt=%s/%s summary=%s",
                    account_id,
                    d.isoformat(),
                    attempt,
                    attempts,
                    safe_exc_summary(exc),
                )
                _lock_retry_sleep(attempt)
                extra = _session_like(db)
                session = extra
        raise RuntimeError("consolidation retry loop exited without a result")
    finally:
        if extra is not None:
            extra.close()


def _run_claimed_day(db: Session, account: ProviderAccount, local_date: date) -> ConsolidationState:
    if account.provider == "oura":
        from app import oura_ingest  # local import: oura_ingest imports this module

        locked_fn = oura_ingest._consolidate_day_locked
    else:
        locked_fn = _consolidate_day_locked
    return run_with_lock_retry(db, account, local_date, locked_fn)


def consolidate_due(db: Session, limit: int = 50) -> dict:
    """Drain pending consolidation_state rows. Returns {done, errors}.

    Each row is claimed (`pending` → `running`) before the pull so overlapping webhook
    BackgroundTasks, the 5-minute scheduler drain, and the nightly job cannot consolidate
    the same (account, day) at once. Claiming is a conditional UPDATE, so it works on
    MariaDB and on the SQLite test database.
    """
    reclaim_orphaned_running(db)
    done = errors = 0
    considered = 0
    busy_accounts: set[int] = set()
    while considered < limit:
        pending = (
            select(
                ConsolidationState.id,
                ConsolidationState.provider_account_id,
                ConsolidationState.local_date,
                ConsolidationState.requested_at,
            )
            .where(ConsolidationState.status == "pending")
            .order_by(ConsolidationState.requested_at)
            .limit(1)
        )
        if busy_accounts:
            pending = pending.where(
                ConsolidationState.provider_account_id.notin_(busy_accounts)
            )
        candidate = db.execute(pending).first()
        if candidate is None:
            break
        considered += 1
        state_id, account_id, local_date, claimed_requested_at = candidate
        account = db.get(ProviderAccount, account_id)
        if account is None:
            if _claim_pending_row(db, state_id):
                row = db.get(ConsolidationState, state_id)
                if row is not None:
                    row.status, row.detail = "error", "no provider account"
                    db.commit()
                errors += 1
            continue
        # Hold the account lock across claim + pull + failure recording so a
        # concurrent reclaim cannot treat this `running` row as orphaned.
        # Call the unlocked bodies: the public consolidate_day helpers take the same
        # lock, and MariaDB GET_LOCK on a second connection would wait on ourselves.
        # timeout=0: if another worker already owns this account, skip it and keep
        # draining other accounts instead of parking a pool connection on GET_LOCK.
        try:
            with account_consolidation_lock(db, account.id, timeout=0):
                db.commit()
                fresh = _fresh_state_row(db, state_id)
                if fresh is None or fresh.status != "pending":
                    continue
                claimed_requested_at = fresh.requested_at
                if not _claim_pending_row(db, state_id):
                    continue
                try:
                    result = _run_claimed_day(db, account, local_date)
                    _requeue_if_rerun_requested(db, state_id, claimed_requested_at)
                    done += result.status == "done"
                    errors += result.status == "error"
                except Exception as exc:  # noqa: BLE001 — one bad day shouldn't stop the drain
                    left = _record_drain_failure(
                        db,
                        state_id,
                        account.id,
                        local_date,
                        exc,
                        claimed_requested_at=claimed_requested_at,
                    )
                    if left in ("done", "skipped"):
                        done += left == "done"
                    else:
                        errors += 1
                    if isinstance(exc, ConsolidationLockTimeout):
                        busy_accounts.add(account.id)
        except ConsolidationLockTimeout:
            busy_accounts.add(account.id)
            continue
    return {"done": done, "errors": errors}


def _webhook_drain_cap() -> int:
    try:
        n = int(get_settings().webhook_drain_concurrency)
    except (TypeError, ValueError):
        n = 1
    return max(1, n)


def reset_webhook_drain_gate() -> None:
    """Clear process-wide webhook drain counters. Tests only."""
    global _webhook_drain_inflight, _webhook_drain_rerun
    with _webhook_drain_mu:
        _webhook_drain_inflight = 0
        _webhook_drain_rerun = False


def _drain_once() -> None:
    db = SessionLocal()
    try:
        consolidate_due(db)
    finally:
        db.close()


def run_due_background() -> None:
    """Drain pending days in a fresh session — safe to schedule from a request BackgroundTask.

    Caps concurrent webhook drains in this process (`WEBHOOK_DRAIN_CONCURRENCY`, default 1).
    A webhook that arrives while the cap is full sets a rerun flag and returns without
    taking a pool connection; the in-flight drain runs another pass afterwards.
    """
    global _webhook_drain_inflight, _webhook_drain_rerun
    cap = _webhook_drain_cap()
    with _webhook_drain_mu:
        if _webhook_drain_inflight >= cap:
            _webhook_drain_rerun = True
            return
        _webhook_drain_inflight += 1
    try:
        while True:
            with _webhook_drain_mu:
                _webhook_drain_rerun = False
            _drain_once()
            with _webhook_drain_mu:
                if not _webhook_drain_rerun:
                    break
    finally:
        restart = False
        with _webhook_drain_mu:
            _webhook_drain_inflight -= 1
            if _webhook_drain_rerun and _webhook_drain_inflight < cap:
                _webhook_drain_rerun = False
                restart = True
        if restart:
            run_due_background()
