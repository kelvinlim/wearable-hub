"""Researcher/admin API: studies, subjects, consolidation, project ops, user/member mgmt.

Every route requires a researcher session (`get_current_user`). Access model: superusers do
anything; other researchers are scoped to studies they're a member of ('admin' manages the
study's subjects + members, 'member' is read-only). Project-level ops are superuser-only.
"""

import json
import logging
import secrets
from datetime import date, datetime, timedelta
from typing import Annotated

import httpx
from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, Query, Response
from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from app import (
    consolidation,
    coverage,
    garmin_backfill,
    garmin_ingest,
    garmin_oauth_migrate,
    oura_ingest,
    pull_errors,
)
from app.accounts import revoke_account
from app.config import get_settings
from app.crypto import decrypt, encrypt
from app.db import get_db
from app.models import (
    ConsolidationState,
    DailyHealth,
    GoogleCredentialSet,
    HealthData,
    HealthDataPoint,
    PairedDevice,
    ProjectSubscriber,
    ProviderAccount,
    Study,
    StudyMembership,
    Subject,
    Subscription,
    User,
)
from app.providers import fitbit_gh, garmin, gh_creds, oura
from app.schemas import (
    CredentialSetIn,
    CredentialSetOut,
    MemberCreate,
    MemberOut,
    RegistrationCreate,
    RegistrationOut,
    StudyCreate,
    StudyCredentialSetAssign,
    StudyOut,
    StudyUpdate,
    SubjectCreate,
    SubjectDeleteConfirm,
    SubjectDeletionPreview,
    SubjectOut,
    SubjectStatusOut,
    SubjectUpdate,
    UserCreate,
    UserOut,
    UserUpdate,
)
from app.security import (
    assert_study_admin,
    assert_study_view,
    get_current_user,
    require_superuser,
    study_id_for_subject,
)

router = APIRouter(prefix="/admin", tags=["admin"])
log = logging.getLogger(__name__)

# Airline record-locator style: 6 chars, uppercase. Ambiguous glyphs (I, L, O, 0, 1) are
# excluded so subjects can't mis-key them. 31^6 ≈ 887M combinations (collisions retried below).
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
_CODE_LEN = 6

# Known providers (a device registration's provider must be one of these).
_PROVIDERS = frozenset({fitbit_gh.NAME, garmin.NAME, oura.NAME})
# Providers whose data is PULLED per-day via the consolidation queue (Garmin pushes instead).
_PULL_PROVIDERS = (fitbit_gh.NAME, oura.NAME)


def _generate_entry_code(db: Session) -> str:
    """Generate a unique per-device entry code. Retries on the (rare) collision."""
    for _ in range(10):
        code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LEN))
        if db.scalar(select(ProviderAccount).where(ProviderAccount.entry_code == code)) is None:
            return code
    raise HTTPException(status_code=500, detail="Could not allocate a unique entry code")


def _create_registration(db: Session, subject_id: int, provider: str) -> ProviderAccount:
    """Create a device registration (provider_account) with a fresh entry code. Refuses dups."""
    if provider not in _PROVIDERS:
        raise HTTPException(status_code=400, detail=f"Unknown provider: {provider}")
    existing = db.scalar(
        select(ProviderAccount).where(
            ProviderAccount.subject_id == subject_id,
            ProviderAccount.provider == provider,
        )
    )
    if existing is not None:
        raise HTTPException(
            status_code=409, detail=f"Subject already has a {provider} registration"
        )
    acct = ProviderAccount(
        subject_id=subject_id, provider=provider, entry_code=_generate_entry_code(db)
    )
    db.add(acct)
    return acct


@router.post("/studies", response_model=StudyOut, status_code=201)
def create_study(
    payload: StudyCreate, db: Session = Depends(get_db), user: User = Depends(require_superuser)
) -> Study:
    """Create a study. `provider` (the wearable for all its subjects) is set here and IMMUTABLE."""
    if payload.provider not in _PROVIDERS:
        raise HTTPException(status_code=400, detail=f"Unknown provider: {payload.provider}")
    study = Study(
        name=payload.name,
        description=payload.description,
        provider=payload.provider,
        created_by_user_id=user.id,
    )
    db.add(study)
    db.commit()
    db.refresh(study)
    return study


@router.get("/studies", response_model=list[StudyOut])
def list_studies(
    db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> list[Study]:
    if user.is_superuser:
        return list(db.scalars(select(Study).order_by(Study.id)))
    study_ids = list(
        db.scalars(select(StudyMembership.study_id).where(StudyMembership.user_id == user.id))
    )
    if not study_ids:
        return []
    return list(db.scalars(select(Study).where(Study.id.in_(study_ids)).order_by(Study.id)))


@router.patch("/studies/{study_id}", response_model=StudyOut)
def update_study(
    study_id: int,
    payload: StudyUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Study:
    """Update study settings (name, PI/IRB, intraday opt-ins). Study admin or superuser.
    `provider` is intentionally not updatable here — it's fixed at creation (StudyUpdate omits it)."""
    study = db.get(Study, study_id)
    if study is None:
        raise HTTPException(status_code=404, detail="Study not found")
    assert_study_admin(db, user, study_id)
    if payload.name is not None:
        name = payload.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="name must not be empty")
        study.name = name
    if payload.ingest_intraday_hr is not None:
        study.ingest_intraday_hr = payload.ingest_intraday_hr
    if payload.ingest_intraday_hrv is not None:
        study.ingest_intraday_hrv = payload.ingest_intraday_hrv
    if payload.ingest_intraday_spo2 is not None:
        study.ingest_intraday_spo2 = payload.ingest_intraday_spo2
    if payload.ingest_intraday_activity is not None:
        study.ingest_intraday_activity = payload.ingest_intraday_activity
    if payload.ingest_intraday_stress is not None:
        study.ingest_intraday_stress = payload.ingest_intraday_stress
    if payload.pi_name is not None:
        study.pi_name = payload.pi_name
    if payload.irb_approval_number is not None:
        study.irb_approval_number = payload.irb_approval_number
    db.commit()
    db.refresh(study)
    return study


# --- Google credential sets (superuser only) ------------------------------------
# Each set = one GCP project's credentials. Secrets are Fernet-encrypted and NEVER returned; the
# output only reports whether each is configured. See app/providers/gh_creds.py for resolution.

_CREDSET_PLAIN = (
    "oauth_client_id", "health_scopes", "gh_project_id", "gh_project_number", "gh_subscriber_id",
    "gh_subscription_create_policy", "gh_subscription_data_types", "console_url",
)


def _credset_out(db: Session, cs: GoogleCredentialSet) -> CredentialSetOut:
    n = db.scalar(
        select(func.count()).select_from(Study).where(Study.credential_set_id == cs.id)
    ) or 0
    return CredentialSetOut(
        id=cs.id, name=cs.name,
        oauth_client_id=cs.oauth_client_id, health_scopes=cs.health_scopes,
        gh_project_id=cs.gh_project_id, gh_project_number=cs.gh_project_number,
        gh_subscriber_id=cs.gh_subscriber_id,
        gh_subscription_create_policy=cs.gh_subscription_create_policy,
        gh_subscription_data_types=cs.gh_subscription_data_types, console_url=cs.console_url,
        has_client_secret=bool(cs.oauth_client_secret), has_sa_json=bool(cs.sa_json),
        has_webhook_secret=bool(cs.webhook_secret), study_count=n,
        created_at=cs.created_at, updated_at=cs.updated_at,
    )


def _apply_credset(cs: GoogleCredentialSet, p: CredentialSetIn) -> None:
    """Apply a payload. Non-secret fields set (blank clears); secrets set only when non-blank
    (blank/omitted keeps the stored value) — so edits don't require re-entering secrets."""
    if p.name is not None:
        cs.name = p.name
    for f in _CREDSET_PLAIN:
        v = getattr(p, f)
        if v is not None:
            setattr(cs, f, v or None)
    if p.oauth_client_secret:
        cs.oauth_client_secret = encrypt(p.oauth_client_secret)
    if p.webhook_secret:
        cs.webhook_secret = encrypt(p.webhook_secret)
    if p.sa_json:
        try:
            json.loads(p.sa_json)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="sa_json is not valid JSON") from exc
        cs.sa_json = encrypt(p.sa_json)


def _credset_name_conflict(db: Session, name: str, exclude_id: int | None = None) -> bool:
    q = select(GoogleCredentialSet).where(GoogleCredentialSet.name == name)
    if exclude_id is not None:
        q = q.where(GoogleCredentialSet.id != exclude_id)
    return db.scalar(q) is not None


@router.get("/credential-sets", response_model=list[CredentialSetOut])
def list_credential_sets(
    db: Session = Depends(get_db), _: User = Depends(require_superuser)
) -> list[CredentialSetOut]:
    sets = db.scalars(select(GoogleCredentialSet).order_by(GoogleCredentialSet.name))
    return [_credset_out(db, cs) for cs in sets]


@router.post("/credential-sets", response_model=CredentialSetOut, status_code=201)
def create_credential_set(
    payload: CredentialSetIn, db: Session = Depends(get_db), _: User = Depends(require_superuser)
) -> CredentialSetOut:
    if not payload.name:
        raise HTTPException(status_code=400, detail="name is required")
    if _credset_name_conflict(db, payload.name):
        raise HTTPException(status_code=409, detail="A credential set with that name already exists")
    cs = GoogleCredentialSet(name=payload.name)
    _apply_credset(cs, payload)
    db.add(cs)
    db.commit()
    db.refresh(cs)
    return _credset_out(db, cs)


@router.get("/credential-sets/{set_id}", response_model=CredentialSetOut)
def get_credential_set(
    set_id: int, db: Session = Depends(get_db), _: User = Depends(require_superuser)
) -> CredentialSetOut:
    cs = db.get(GoogleCredentialSet, set_id)
    if cs is None:
        raise HTTPException(status_code=404, detail="Credential set not found")
    return _credset_out(db, cs)


@router.put("/credential-sets/{set_id}", response_model=CredentialSetOut)
def update_credential_set(
    set_id: int, payload: CredentialSetIn, db: Session = Depends(get_db),
    _: User = Depends(require_superuser),
) -> CredentialSetOut:
    cs = db.get(GoogleCredentialSet, set_id)
    if cs is None:
        raise HTTPException(status_code=404, detail="Credential set not found")
    if payload.name and payload.name != cs.name and _credset_name_conflict(db, payload.name, set_id):
        raise HTTPException(status_code=409, detail="A credential set with that name already exists")
    _apply_credset(cs, payload)
    db.commit()
    db.refresh(cs)
    return _credset_out(db, cs)


@router.delete("/credential-sets/{set_id}", status_code=204)
def delete_credential_set(
    set_id: int, db: Session = Depends(get_db), _: User = Depends(require_superuser)
) -> Response:
    cs = db.get(GoogleCredentialSet, set_id)
    if cs is None:
        raise HTTPException(status_code=404, detail="Credential set not found")
    n_studies = db.scalar(
        select(func.count()).select_from(Study).where(Study.credential_set_id == set_id)
    ) or 0
    if n_studies:
        raise HTTPException(status_code=409, detail=f"In use by {n_studies} study(ies); reassign first")
    n_accts = db.scalar(
        select(func.count()).select_from(ProviderAccount)
        .where(ProviderAccount.credential_set_id == set_id)
    ) or 0
    if n_accts:
        raise HTTPException(
            status_code=409,
            detail=f"Pinned by {n_accts} enrolled account(s) (their tokens were issued by it); cannot delete",
        )
    db.delete(cs)
    db.commit()
    return Response(status_code=204)


@router.put("/studies/{study_id}/credential-set", response_model=StudyOut)
def assign_study_credential_set(
    study_id: int, payload: StudyCredentialSetAssign, db: Session = Depends(get_db),
    _: User = Depends(require_superuser),
) -> Study:
    """Point a study at a credential set (or null → global). Affects NEW enrollments only; existing
    accounts keep the set that issued their token."""
    study = db.get(Study, study_id)
    if study is None:
        raise HTTPException(status_code=404, detail="Study not found")
    if payload.credential_set_id is not None and db.get(GoogleCredentialSet, payload.credential_set_id) is None:
        raise HTTPException(status_code=404, detail="Credential set not found")
    study.credential_set_id = payload.credential_set_id
    db.commit()
    db.refresh(study)
    return study


@router.post("/studies/{study_id}/subjects", response_model=SubjectOut, status_code=201)
def create_subject(
    study_id: int,
    payload: SubjectCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Subject:
    study = db.get(Study, study_id)
    if study is None:
        raise HTTPException(status_code=404, detail="Study not found")
    assert_study_admin(db, user, study_id)
    if payload.collection_end and payload.collection_start and payload.collection_end < payload.collection_start:
        raise HTTPException(status_code=400, detail="collection_end must be >= collection_start")
    subject = Subject(
        study_id=study_id,
        subject_label=payload.subject_label,
        participant_id=payload.participant_id,
        status="pending",
        collection_start=payload.collection_start,
        collection_end=payload.collection_end,
    )
    db.add(subject)
    db.flush()  # need subject.id for the registration
    # The device is fixed by the study: auto-create the one registration + its entry code.
    _create_registration(db, subject.id, study.provider)
    db.commit()
    db.refresh(subject)
    return subject


@router.patch("/subjects/{subject_id}", response_model=SubjectOut)
def update_subject(
    subject_id: int,
    payload: SubjectUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Subject:
    """Edit a subject's label, Study ID, and optional data-collection window. Study admin only.
    Only fields present in the body are applied (a present null clears that field)."""
    subj = db.get(Subject, subject_id)
    if subj is None:
        raise HTTPException(status_code=404, detail="Subject not found")
    assert_study_admin(db, user, subj.study_id)

    fields = payload.model_dump(exclude_unset=True)
    for key, value in fields.items():
        setattr(subj, key, value)
    # Validate the resulting window (whichever bound was just changed).
    if subj.collection_start and subj.collection_end and subj.collection_end < subj.collection_start:
        raise HTTPException(status_code=400, detail="collection_end must be >= collection_start")

    db.commit()
    db.refresh(subj)
    return subj


def _subject_confirm_tokens(subj: Subject) -> set[str]:
    """IDs the DELETE body may send as confirm_participant_id.

    Always includes `su-{id}` (the Hide-PHI fallback) so a screenshare-safe confirm still
    uniquely identifies the row. Also accepts the exact Study ID when one is set.
    """
    tokens = {f"su-{subj.id}"}
    pid = (subj.participant_id or "").strip()
    if pid:
        tokens.add(pid)
    return tokens


def _is_archived(subj: Subject) -> bool:
    return subj.archived_at is not None


def _linked_accounts(accounts: list[ProviderAccount]) -> list[ProviderAccount]:
    return [a for a in accounts if a.registered]


def _refuse_if_linked(accounts: list[ProviderAccount], *, action: str) -> None:
    if _linked_accounts(accounts):
        raise HTTPException(
            status_code=409,
            detail=f"Subject is linked — revoke their access before {action}.",
        )


def _confirm_id_matches(subj: Subject, typed: str) -> bool:
    typed = (typed or "").strip()
    if not typed:
        return False
    if typed in _subject_confirm_tokens(subj):
        return True
    # `su-{id}` is accepted case-insensitively; Study IDs stay exact (they may be case-significant).
    return typed.lower() == f"su-{subj.id}"


def _subject_data_counts(
    db: Session, acct_ids: list[int]
) -> tuple[int, int, date | None, date | None]:
    """(daily_rows, intraday_points, first_local_date, last_local_date) for the subject's devices."""
    if not acct_ids:
        return 0, 0, None, None
    daily_n = db.scalar(
        select(func.count()).select_from(DailyHealth).where(DailyHealth.provider_account_id.in_(acct_ids))
    ) or 0
    point_n = db.scalar(
        select(func.count())
        .select_from(HealthDataPoint)
        .where(HealthDataPoint.provider_account_id.in_(acct_ids))
    ) or 0
    first = db.scalar(
        select(func.min(DailyHealth.local_date)).where(DailyHealth.provider_account_id.in_(acct_ids))
    )
    last = db.scalar(
        select(func.max(DailyHealth.local_date)).where(DailyHealth.provider_account_id.in_(acct_ids))
    )
    if first is None:
        first = db.scalar(
            select(func.min(HealthDataPoint.local_date)).where(
                HealthDataPoint.provider_account_id.in_(acct_ids)
            )
        )
        last = db.scalar(
            select(func.max(HealthDataPoint.local_date)).where(
                HealthDataPoint.provider_account_id.in_(acct_ids)
            )
        )
    return int(daily_n), int(point_n), first, last


def _deletion_preview(db: Session, subj: Subject) -> SubjectDeletionPreview:
    study = db.get(Study, subj.study_id)
    accounts = list(db.scalars(select(ProviderAccount).where(ProviderAccount.subject_id == subj.id)))
    daily_n, point_n, first, last = _subject_data_counts(db, [a.id for a in accounts])
    return SubjectDeletionPreview(
        id=subj.id,
        study_id=subj.study_id,
        study_name=study.name if study else "",
        participant_id=subj.participant_id,
        subject_label=subj.subject_label,
        fallback_id=f"su-{subj.id}",
        linked=any(a.registered for a in accounts),
        archived=_is_archived(subj),
        daily_row_count=daily_n,
        point_count=point_n,
        first_date=first,
        last_date=last,
    )


@router.get("/subjects/{subject_id}/deletion-preview", response_model=SubjectDeletionPreview)
def subject_deletion_preview(
    subject_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> SubjectDeletionPreview:
    """Identity + data counts for the delete-confirmation modal. Study admin only."""
    subj = db.get(Subject, subject_id)
    if subj is None:
        raise HTTPException(status_code=404, detail="Subject not found")
    assert_study_admin(db, user, subj.study_id)
    return _deletion_preview(db, subj)


@router.post("/subjects/{subject_id}/archive", response_model=SubjectOut)
def archive_subject(
    subject_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> Subject:
    """Hide a finished participant from the default Subjects list. Study admin.

    Reversible (POST …/unarchive). Refuses while any provider account is still linked —
    revoke first; we do not auto-revoke, because that would silently cut off a live
    Fitbit/Garmin/Oura connection. Already-archived is a no-op success.
    """
    subj = db.get(Subject, subject_id)
    if subj is None:
        raise HTTPException(status_code=404, detail="Subject not found")
    assert_study_admin(db, user, subj.study_id)
    accounts = list(db.scalars(select(ProviderAccount).where(ProviderAccount.subject_id == subject_id)))
    _refuse_if_linked(accounts, action="archiving")
    if not _is_archived(subj):
        subj.archived_at = datetime.utcnow()
        subj.archived_by = user.id
        study = db.get(Study, subj.study_id)
        log.info(
            "Archiving subject id=%s participant_id=%r fallback=su-%s study_id=%s study=%r "
            "by user_id=%s email=%s",
            subj.id,
            subj.participant_id,
            subj.id,
            subj.study_id,
            study.name if study else None,
            user.id,
            user.email,
        )
        db.commit()
        db.refresh(subj)
    return subj


@router.post("/subjects/{subject_id}/unarchive", response_model=SubjectOut)
def unarchive_subject(
    subject_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> Subject:
    """Restore an archived participant to the default Subjects list. Study admin.

    Clears ``archived_at`` / ``archived_by`` only — status, registrations, and health
    data are unchanged. Not-archived is a no-op success.
    """
    subj = db.get(Subject, subject_id)
    if subj is None:
        raise HTTPException(status_code=404, detail="Subject not found")
    assert_study_admin(db, user, subj.study_id)
    if _is_archived(subj):
        study = db.get(Study, subj.study_id)
        log.info(
            "Unarchiving subject id=%s participant_id=%r fallback=su-%s study_id=%s study=%r "
            "by user_id=%s email=%s",
            subj.id,
            subj.participant_id,
            subj.id,
            subj.study_id,
            study.name if study else None,
            user.id,
            user.email,
        )
        subj.archived_at = None
        subj.archived_by = None
        db.commit()
        db.refresh(subj)
    return subj


@router.delete("/subjects/{subject_id}", status_code=204)
def delete_subject(
    subject_id: int,
    payload: Annotated[SubjectDeleteConfirm | None, Body()] = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> None:
    """Permanently delete an *archived* subject and all of their stored health data.

    Superuser only (study admins archive; they cannot destroy rows). The subject must
    already be archived — refuse a live or merely-revoked row so trash is never the
    first action. Also refuses if any provider account is still linked (revoke, then
    archive, then delete). Requires an explicit JSON body so a stray DELETE or an old
    frontend cannot destroy data: ``{confirm: true, confirm_participant_id,
    confirm_exported: true}``. ``confirm_participant_id`` must match the Study ID or
    ``su-{id}``.
    """
    subj = db.get(Subject, subject_id)
    if subj is None:
        raise HTTPException(status_code=404, detail="Subject not found")
    assert_study_admin(db, user, subj.study_id)
    if not user.is_superuser:
        raise HTTPException(
            status_code=403,
            detail="Superuser only — study admins can archive a participant, not permanently delete.",
        )

    body = payload or SubjectDeleteConfirm()
    if not body.confirm or not body.confirm_exported or not (body.confirm_participant_id or "").strip():
        raise HTTPException(
            status_code=400,
            detail=(
                "Confirmation required. Send JSON "
                '{"confirm": true, "confirm_participant_id": "<Study ID or su-{id}>", '
                '"confirm_exported": true}.'
            ),
        )
    if not _confirm_id_matches(subj, body.confirm_participant_id):
        raise HTTPException(
            status_code=400,
            detail="confirm_participant_id does not match this subject.",
        )

    accounts = list(db.scalars(select(ProviderAccount).where(ProviderAccount.subject_id == subject_id)))
    _refuse_if_linked(accounts, action="deleting")
    if not _is_archived(subj):
        raise HTTPException(
            status_code=409,
            detail="Archive this subject before permanently deleting.",
        )
    acct_ids = [a.id for a in accounts]
    daily_n, point_n, first, last = _subject_data_counts(db, acct_ids)
    study = db.get(Study, subj.study_id)
    log.warning(
        "Deleting subject id=%s participant_id=%r fallback=su-%s study_id=%s study=%r "
        "by user_id=%s email=%s daily_rows=%s points=%s first_date=%s last_date=%s",
        subj.id,
        subj.participant_id,
        subj.id,
        subj.study_id,
        study.name if study else None,
        user.id,
        user.email,
        daily_n,
        point_n,
        first,
        last,
    )
    if acct_ids:
        for model in (Subscription, DailyHealth, HealthDataPoint, ConsolidationState, HealthData, PairedDevice):
            db.execute(delete(model).where(model.provider_account_id.in_(acct_ids)))
        db.execute(delete(ProviderAccount).where(ProviderAccount.id.in_(acct_ids)))
    db.delete(subj)
    db.commit()


@router.post("/subjects/{subject_id}/registrations", response_model=RegistrationOut, status_code=201)
def add_registration(
    subject_id: int,
    payload: RegistrationCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ProviderAccount:
    """(Re-)create a subject's device registration + entry code. Study admin.

    The device is fixed by the study, so the provider must match `study.provider`; a subject has
    exactly one registration. Normally created automatically at subject creation — this endpoint is
    for re-issuing a code if the registration was deleted."""
    subj = db.get(Subject, subject_id)
    if subj is None:
        raise HTTPException(status_code=404, detail="Subject not found")
    assert_study_admin(db, user, subj.study_id)
    if _is_archived(subj):
        raise HTTPException(
            status_code=409, detail="Subject is archived — unarchive before issuing a device code."
        )
    study = db.get(Study, subj.study_id)
    if study and payload.provider != study.provider:
        raise HTTPException(
            status_code=409,
            detail=f"This study uses {study.provider}; cannot register a {payload.provider} device.",
        )
    acct = _create_registration(db, subject_id, study.provider if study else payload.provider)
    db.commit()
    db.refresh(acct)
    return acct


@router.delete("/subjects/{subject_id}/registrations/{registration_id}", status_code=204)
def delete_registration(
    subject_id: int,
    registration_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> None:
    """Delete an unlinked device registration + its stray data. Revoke a linked one first."""
    acct = db.get(ProviderAccount, registration_id)
    if acct is None or acct.subject_id != subject_id:
        raise HTTPException(status_code=404, detail="Registration not found")
    subj = db.get(Subject, subject_id)
    assert_study_admin(db, user, subj.study_id)
    if acct.registered:
        raise HTTPException(
            status_code=409, detail="Device is linked — revoke its access before deleting."
        )
    for model in (Subscription, DailyHealth, HealthDataPoint, ConsolidationState, HealthData, PairedDevice):
        db.execute(delete(model).where(model.provider_account_id == acct.id))
    db.delete(acct)
    db.commit()


# --- Tier-1 subscriber registration (global project + per credential set) -------

def _subscriber_dict(row: ProjectSubscriber | None, project_id: str) -> dict:
    if row is None:
        return {"project_id": project_id, "registered": False}
    return {
        "project_id": row.project_id,
        "registered": bool(row.subscriber_id),
        "subscriber_id": row.subscriber_id,
        "subscriber_name": row.subscriber_name,
        "webhook_url": row.webhook_url,
        "credential_set_id": row.credential_set_id,
    }


def _register_and_store(db: Session, creds, credential_set_id: int | None) -> ProjectSubscriber:
    """Register (or reconcile) the subscriber for a resolved credential set, upsert the DB row."""
    raw: dict = {}
    try:
        raw = fitbit_gh.register_subscriber(creds)
    except (fitbit_gh.ProjectCredentialsError, fitbit_gh.InvalidDataTypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except httpx.HTTPStatusError as exc:
        # 409 ALREADY_EXISTS → idempotent: reconcile from the canonical resource below.
        if exc.response.status_code != 409:
            raise HTTPException(
                status_code=502,
                detail={"google_status": exc.response.status_code, "google_body": exc.response.text},
            ) from exc
    resource = fitbit_gh.get_subscriber(creds) or {}
    row = db.scalar(select(ProjectSubscriber).where(ProjectSubscriber.project_id == creds.project_id))
    if row is None:
        row = ProjectSubscriber(project_id=creds.project_id)
        db.add(row)
    row.credential_set_id = credential_set_id
    row.subscriber_id = creds.subscriber_id
    row.subscriber_name = resource.get("name")  # full path projects/{num}/subscribers/{id}
    row.webhook_url = get_settings().webhook_public_url
    row.raw_json = resource or raw
    db.commit()
    db.refresh(row)
    return row


def _require_set_subscriber_config(db: Session, cset: GoogleCredentialSet) -> None:
    """A per-set subscriber needs the set's OWN project id/number, SA JSON, and a webhook secret
    that is unique (distinct from the global secret and every other set — the webhook handler tells
    projects apart by which secret matches)."""
    missing = [
        label for val, label in (
            (cset.gh_project_id, "full project ID"),
            (cset.gh_project_number, "project number"),
            (cset.sa_json, "service-account JSON"),
            (cset.webhook_secret, "webhook secret"),
        ) if not val
    ]
    if missing:
        raise HTTPException(status_code=400, detail=f"Fill these on the credential set first: {', '.join(missing)}.")
    own = decrypt(cset.webhook_secret)
    others = [get_settings().webhook_secret]
    others += [
        decrypt(o.webhook_secret)
        for o in db.scalars(select(GoogleCredentialSet).where(GoogleCredentialSet.id != cset.id))
        if o.webhook_secret
    ]
    if own and own in [o for o in others if o]:
        raise HTTPException(
            status_code=400,
            detail="This credential set's webhook secret must be unique (not the global secret or another set's).",
        )


@router.post("/subscriber", status_code=201)
def ensure_project_subscriber(
    db: Session = Depends(get_db), _: User = Depends(require_superuser)
) -> dict:
    """Tier-1 (one-time): register the GLOBAL project's webhook subscriber. Idempotent upsert."""
    creds = gh_creds.resolve_set(db, None)  # global env creds
    row = _register_and_store(db, creds, None)
    return _subscriber_dict(row, creds.project_id)


@router.get("/subscriber")
def get_project_subscriber(
    db: Session = Depends(get_db), _: User = Depends(require_superuser)
) -> dict:
    """Show the GLOBAL project subscriber, if any."""
    creds = gh_creds.resolve_set(db, None)
    row = db.scalar(select(ProjectSubscriber).where(ProjectSubscriber.credential_set_id.is_(None)))
    return _subscriber_dict(row, creds.project_id)


@router.post("/credential-sets/{set_id}/subscriber", status_code=201)
def register_set_subscriber(
    set_id: int, db: Session = Depends(get_db), _: User = Depends(require_superuser)
) -> dict:
    """Register the Tier-1 webhook subscriber for one credential set's GCP project."""
    cset = db.get(GoogleCredentialSet, set_id)
    if cset is None:
        raise HTTPException(status_code=404, detail="Credential set not found")
    _require_set_subscriber_config(db, cset)
    creds = gh_creds.resolve_set(db, set_id)
    row = _register_and_store(db, creds, set_id)
    return _subscriber_dict(row, creds.project_id)


@router.get("/credential-sets/{set_id}/subscriber")
def get_set_subscriber(
    set_id: int, db: Session = Depends(get_db), _: User = Depends(require_superuser)
) -> dict:
    """Show the subscriber registered for one credential set, if any."""
    cset = db.get(GoogleCredentialSet, set_id)
    if cset is None:
        raise HTTPException(status_code=404, detail="Credential set not found")
    row = db.scalar(select(ProjectSubscriber).where(ProjectSubscriber.credential_set_id == set_id))
    return _subscriber_dict(row, cset.gh_project_id or "")


@router.get("/oura/webhooks")
def list_oura_webhooks(_: User = Depends(require_superuser)) -> list[dict]:
    """List the app-level Oura webhook subscriptions, live from Oura (no local table —
    Oura's list endpoint is the source of truth)."""
    try:
        return oura.list_webhook_subscriptions()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=502,
            detail={"oura_status": exc.response.status_code, "oura_body": exc.response.text},
        ) from exc


@router.post("/oura/webhooks", status_code=201)
def ensure_oura_webhooks(_: User = Depends(require_superuser)) -> dict:
    """Idempotently create the configured (data_type x event_type) Oura webhook subscriptions.

    App-level, one-time (then auto-renewed by the scheduler). Oura fires the GET challenge
    at OURA_WEBHOOK_PUBLIC_URL synchronously, so the webhook endpoint must already be
    publicly reachable and OURA_WEBHOOK_VERIFICATION_TOKEN set, or creation fails.
    """
    settings = get_settings()
    if not settings.oura_client_id or not settings.oura_client_secret:
        raise HTTPException(status_code=400, detail="OURA_CLIENT_ID/SECRET not configured")
    if not settings.oura_webhook_verification_token:
        raise HTTPException(status_code=400, detail="OURA_WEBHOOK_VERIFICATION_TOKEN not set")
    try:
        existing = {
            (s.get("data_type"), s.get("event_type")) for s in oura.list_webhook_subscriptions()
        }
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=502,
            detail={"oura_status": exc.response.status_code, "oura_body": exc.response.text},
        ) from exc
    results = []
    for data_type in settings.oura_webhook_data_types.split():
        for event_type in settings.oura_webhook_event_types.split():
            if (data_type, event_type) in existing:
                results.append({"data_type": data_type, "event_type": event_type,
                                "status": "exists"})
                continue
            try:
                sub = oura.create_webhook_subscription(data_type, event_type)
                results.append({"data_type": data_type, "event_type": event_type,
                                "status": "created", "id": sub.get("id"),
                                "expiration_time": sub.get("expiration_time")})
            except httpx.HTTPStatusError as exc:
                results.append({"data_type": data_type, "event_type": event_type,
                                "status": "error", "oura_status": exc.response.status_code,
                                "oura_body": exc.response.text[:300]})
    return {"subscriptions": results}


@router.delete("/oura/webhooks/{sub_id}", status_code=204)
def delete_oura_webhook(sub_id: str, _: User = Depends(require_superuser)) -> Response:
    try:
        oura.delete_webhook_subscription(sub_id)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=502,
            detail={"oura_status": exc.response.status_code, "oura_body": exc.response.text},
        ) from exc
    return Response(status_code=204)


@router.post("/garmin/oauth2/user-ids")
def garmin_backfill_user_ids(
    dry_run: bool = True,
    db: Session = Depends(get_db),
    _: User = Depends(require_superuser),
) -> dict:
    """Backfill null Garmin `provider_user_id` values. Dry-run (the default) does not call Garmin.

    OAuth1 rows use a signed GET /user/id. OAuth2 rows use Bearer. A userId already stored on
    another Garmin row is reported and stops the batch without writing that row.
    """
    return garmin_oauth_migrate.backfill_user_ids(db, dry_run=dry_run)


@router.post("/garmin/oauth2/exchange")
def garmin_oauth2_exchange(
    dry_run: bool = True,
    db: Session = Depends(get_db),
    _: User = Depends(require_superuser),
) -> dict:
    """Exchange registered OAuth1 Garmin tokens for OAuth2 tokens. Dry-run is the default.

    The live run is paced under Garmin's 200/min cap and commits per row. It is the same
    code as `python -m app.garmin_oauth_migrate exchange`. Prefer the CLI for a large cohort
    so a proxy timeout cannot cut the batch off (a cut-off is safe to re-run).
    """
    return garmin_oauth_migrate.exchange_accounts(db, dry_run=dry_run)


@router.post("/subscriptions/sync")
def sync_subscriptions(
    subject_id: int | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(require_superuser),
) -> dict:
    """Reconcile per-user (Tier-2) subscriptions from Google into the local DB.

    Under AUTOMATIC policy Google creates a subscription per subject on consent; its `user`
    field carries the public `healthUserId` (which we can't get from the subject's token).
    This LISTs those subscriptions, upserts `subscriptions` rows, and links each `healthUserId`
    to its `provider_account` so inbound webhook data resolves to the right subject.

    Linking is conservative — never guessed:
    - A subscription whose `healthUserId` already matches an account links directly.
    - `subject_id` (optional): bind the single still-unlinked subscription to that subject's
      registered account. Use this right after enrolling a specific subject.
    - Otherwise, only when exactly one registered account and one subscription are both still
      unlinked (the simple sequential-enrollment case) are they paired. Ambiguity is reported.
    """
    settings = get_settings()
    sub_row = db.scalar(
        select(ProjectSubscriber).where(ProjectSubscriber.project_id == settings.gh_project_id)
    )
    if sub_row is None or not sub_row.subscriber_id:
        raise HTTPException(
            status_code=400, detail="No project subscriber registered; POST /admin/subscriber first."
        )
    creds = gh_creds.resolve_set(db, sub_row.credential_set_id)
    try:
        google_subs = fitbit_gh.list_subscriptions(creds, sub_row.subscriber_id)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=502,
            detail={"google_status": exc.response.status_code, "google_body": exc.response.text},
        ) from exc

    # Upsert a row per Google subscription; link directly when the healthUserId is known.
    for gs in google_subs:
        name = gs.get("name")
        hid = fitbit_gh.parse_health_user_id(gs)
        row = db.scalar(
            select(Subscription).where(Subscription.provider_subscription_id == name)
        )
        if row is None:
            row = Subscription(provider_subscription_id=name)
            db.add(row)
        row.subscriber_id = sub_row.subscriber_id
        row.health_user_id = hid
        row.data_types = gs.get("dataTypes")
        row.status = "active"
        if hid and row.provider_account_id is None:
            acct = db.scalar(
                select(ProviderAccount).where(
                    ProviderAccount.provider == fitbit_gh.NAME,
                    ProviderAccount.health_user_id == hid,
                )
            )
            if acct:
                row.provider_account_id = acct.id
    db.flush()

    linked: list[dict] = []

    def _link(sub: Subscription, acct: ProviderAccount) -> None:
        acct.health_user_id = sub.health_user_id
        sub.provider_account_id = acct.id
        linked.append(
            {"provider_account_id": acct.id, "subject_id": acct.subject_id,
             "health_user_id": sub.health_user_id}
        )

    unlinked_subs = list(
        db.scalars(
            select(Subscription).where(
                Subscription.provider_account_id.is_(None),
                Subscription.health_user_id.is_not(None),
            )
        )
    )
    unlinked_accts = list(
        db.scalars(
            select(ProviderAccount).where(
                ProviderAccount.provider == fitbit_gh.NAME,
                ProviderAccount.registered.is_(True),
                ProviderAccount.health_user_id.is_(None),
            )
        )
    )

    if subject_id is not None:
        # Deterministic: bind the single unlinked subscription to this subject's account.
        target = db.scalar(
            select(ProviderAccount).where(
                ProviderAccount.subject_id == subject_id,
                ProviderAccount.provider == fitbit_gh.NAME,
            )
        )
        if target is None:
            raise HTTPException(status_code=404, detail="No fitbit account for that subject")
        if target.health_user_id is None:
            if len(unlinked_subs) != 1:
                raise HTTPException(
                    status_code=409,
                    detail=f"Expected exactly 1 unlinked subscription, found {len(unlinked_subs)}",
                )
            _link(unlinked_subs[0], target)
            unlinked_subs, unlinked_accts = [], []
    elif len(unlinked_subs) == 1 and len(unlinked_accts) == 1:
        # Sequential-enrollment case: the one new subscription belongs to the one new account.
        _link(unlinked_subs[0], unlinked_accts[0])
        unlinked_subs, unlinked_accts = [], []

    db.commit()
    return {
        "google_subscriptions": len(google_subs),
        "linked": linked,
        "unlinked_subscriptions": len(unlinked_subs),
        "unlinked_accounts": len(unlinked_accts),
    }


@router.post("/subjects/{subject_id}/revoke")
def revoke_subject(
    subject_id: int,
    provider: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Revoke a subject's wearable authorization: revoke the grant at the provider, then mark the
    account(s) unregistered and drop their tokens. Idempotent. Requires study-admin.

    With `provider` set, revokes just that device; otherwise revokes every linked device.
    """
    assert_study_admin(db, user, study_id_for_subject(db, subject_id))
    accounts = _subject_accounts(db, subject_id)
    if provider is not None:
        accounts = [a for a in accounts if a.provider == provider]
    targets = [a for a in accounts if a.registered] or accounts
    if not targets:
        raise HTTPException(status_code=404, detail="No provider account for that subject")
    results = []
    for acct in targets:
        was_registered = acct.registered
        revoked_at_provider = revoke_account(db, acct)
        results.append(
            {
                "provider_account_id": acct.id,
                "provider": acct.provider,
                "was_registered": was_registered,
                "revoked_at_provider": revoked_at_provider,
                "registered": acct.registered,
            }
        )
    db.commit()
    return {"subject_id": subject_id, "revoked": results}


def _subject_accounts(db: Session, subject_id: int) -> list[ProviderAccount]:
    """All of a subject's device registrations (404 if the subject doesn't exist)."""
    if db.get(Subject, subject_id) is None:
        raise HTTPException(status_code=404, detail="Subject not found")
    return list(
        db.scalars(
            select(ProviderAccount)
            .where(ProviderAccount.subject_id == subject_id)
            .order_by(ProviderAccount.id)
        )
    )


def _require_account(db: Session, subject_id: int, provider: str) -> ProviderAccount:
    """The subject's registration for a specific provider (404 if none)."""
    acct = db.scalar(
        select(ProviderAccount).where(
            ProviderAccount.subject_id == subject_id,
            ProviderAccount.provider == provider,
        )
    )
    if acct is None:
        if db.get(Subject, subject_id) is None:
            raise HTTPException(status_code=404, detail="Subject not found")
        raise HTTPException(status_code=404, detail=f"No {provider} account for that subject")
    return acct


@router.post("/subjects/{subject_id}/consolidate")
def consolidate_subject(
    subject_id: int,
    start: date,
    end: date,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """On-demand: (re)build daily_health for a subject over [start, end] by pulling from the
    provider. Used for backfilling history and verification. Idempotent per day. Study-admin.

    Unexpected exceptions abort the request with a structured `detail` (failed local date,
    already-saved days in this request, classified reason, guidance, `error_id`). The full
    traceback stays in server logs under that `error_id` — never tokens, upstream bodies, PHI,
    or stack traces in the response. Returned per-day `status=error` (e.g. revoked grant) is
    not an abort; those days are listed and the loop continues."""
    if end < start:
        raise HTTPException(status_code=400, detail="end must be >= start")
    if (end - start).days > 120:
        raise HTTPException(status_code=400, detail="range too large (max 120 days)")
    assert_study_admin(db, user, study_id_for_subject(db, subject_id))
    _refuse_if_archived_for_sync(db, subject_id)
    # Consolidation is a *pull* (Google or Oura); Garmin self-aggregates from pushes instead.
    acct = db.scalar(
        select(ProviderAccount).where(
            ProviderAccount.subject_id == subject_id,
            ProviderAccount.provider.in_(_PULL_PROVIDERS),
        )
    )
    if acct is None:
        if db.get(Subject, subject_id) is None:
            raise HTTPException(status_code=404, detail="Subject not found")
        raise HTTPException(
            status_code=404, detail="No pull-provider (fitbit_gh/oura) account for that subject"
        )
    consolidate = (
        oura_ingest.consolidate_day if acct.provider == oura.NAME else consolidation.consolidate_day
    )
    days = pull_errors.run_on_demand_range(
        db, acct, start, end, consolidate, subject_id=subject_id
    )
    return {"subject_id": subject_id, "provider_account_id": acct.id, "days": days}


@router.post("/subjects/{subject_id}/backfill")
def backfill_subject(
    subject_id: int,
    start: date,
    end: date,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """On-demand Garmin backfill: ask Garmin to re-push historical summaries over [start, end].

    Garmin-only — Fitbit/Google backfills via `/consolidate` (a pull); Garmin has no pull, so this
    fires `/backfill/{type}` requests instead. **Fully async**: the fan-out is spaced out + retries
    on Garmin's 429 throttle, so it runs in the **background** and this returns immediately with the
    queued shape. Data then arrives via the push webhooks (only for enabled webhook types). The
    range is chunked into <=90-day windows per Garmin's cap. Requires study-admin."""
    if end < start:
        raise HTTPException(status_code=400, detail="end must be >= start")
    if (end - start).days > 730:
        raise HTTPException(status_code=400, detail="range too large (max 2 years)")
    assert_study_admin(db, user, study_id_for_subject(db, subject_id))
    _refuse_if_archived_for_sync(db, subject_id)
    acct = _require_account(db, subject_id, garmin.NAME)
    background_tasks.add_task(garmin_backfill.run_backfill, acct.id, start, end)
    types = garmin_backfill.configured_types()
    windows = garmin_backfill.window_count(start, end)
    return {
        "subject_id": subject_id,
        "provider_account_id": acct.id,
        "queued": True,
        "types": types,
        "windows": windows,
        "requests": len(types) * windows,
    }


@router.post("/subjects/{subject_id}/reprocess")
def reprocess_subject(
    subject_id: int,
    start: date | None = None,
    end: date | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Re-derive Garmin `daily_health`/points from already-stored raw payloads — **no re-fetch**.

    Garmin-only. Use after enabling an intraday opt-in or a mapping change to populate metrics/points
    from data Garmin already delivered (Fitbit/Google re-derives via `/consolidate` instead).
    Idempotent. Synchronous (local DB work); returns per-datatype applied-item counts. Study-admin."""
    assert_study_admin(db, user, study_id_for_subject(db, subject_id))
    _refuse_if_archived_for_sync(db, subject_id)
    acct = _require_account(db, subject_id, garmin.NAME)
    counts = garmin_ingest.reprocess_account(db, acct, start=start, end=end)
    return {"subject_id": subject_id, "provider_account_id": acct.id, "counts": counts}


@router.post("/consolidate/run-due")
def consolidate_run_due(
    limit: int = 50, db: Session = Depends(get_db), _: User = Depends(require_superuser)
) -> dict:
    """Drain pending consolidation_state rows (the durable dirty-day queue). What cron calls."""
    return consolidation.consolidate_due(db, limit=limit)


@router.get("/subjects/{subject_id}/daily")
def list_daily(
    subject_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> list[dict]:
    """List a subject's consolidated daily rows (most recent first). Requires study view."""
    assert_study_view(db, user, study_id_for_subject(db, subject_id))
    provider_by_acct = {
        a.id: a.provider
        for a in db.scalars(
            select(ProviderAccount).where(ProviderAccount.subject_id == subject_id)
        )
    }
    rows = db.scalars(
        select(DailyHealth)
        .where(DailyHealth.subject_id == subject_id)
        .order_by(DailyHealth.local_date.desc())
    )
    return [
        {
            "date": r.local_date.isoformat(),
            "provider": provider_by_acct.get(r.provider_account_id),
            "steps": r.steps,
            "distance_m": r.distance_m,
            "calories": r.calories,
            "floors": r.floors,
            "sleep_minutes": r.sleep_minutes,
            "hr_avg": r.hr_avg,
            "resting_hr": r.resting_hr,
            "hrv_ms": r.hrv_ms,
            "spo2_avg": r.spo2_avg,
            "azm_total": r.azm_total,
            "mvpa_minutes": r.mvpa_minutes,
            "point_count": r.point_count,
            "metrics": r.metrics,
        }
        for r in rows
    ]


def _point_to_dict(r: HealthDataPoint) -> dict:
    """Serialize one intraday point; sleep includes its parsed stage architecture."""
    item = {
        "datatype": r.datatype,
        "start_time": r.start_time.isoformat() if r.start_time else None,
        "end_time": r.end_time.isoformat() if r.end_time else None,
        "value": r.value,
        "tz_offset_seconds": r.tz_offset_seconds,
    }
    if r.datatype == "sleep" and isinstance(r.payload, dict):
        stages = (r.payload.get("sleep") or {}).get("stages") or []
        item["stages"] = [
            {"type": s.get("type"), "start_time": s.get("startTime"), "end_time": s.get("endTime")}
            for s in stages
            if isinstance(s, dict)
        ]
    elif isinstance(r.payload, dict):
        # Downsampled buckets (steps/distance sum, SpO2 avg) carry aggregation metadata; surface
        # the sample count and, for SpO2, the bucket minimum (desaturation nadir) alongside `value`.
        for k in ("samples", "bucket_minutes", "spo2_min", "spo2_avg"):
            if k in r.payload:
                item[k] = r.payload[k]
    return item


@router.get("/subjects/{subject_id}/daily/{day}/points")
def list_day_points(
    subject_id: int,
    day: date,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[dict]:
    """Raw intraday data points for a subject on one local day (most granular). Study view.

    Note: floors/calories are rollup-only (no raw points); steps/distance/altitude/sleep/etc.
    have intraday points. `start_time`/`end_time` are UTC; `tz_offset_seconds` gives the local
    offset for display.
    """
    assert_study_view(db, user, study_id_for_subject(db, subject_id))
    accounts = _subject_accounts(db, subject_id)
    provider_by_acct = {a.id: a.provider for a in accounts}
    if not accounts:
        return []
    rows = db.scalars(
        select(HealthDataPoint)
        .where(
            HealthDataPoint.provider_account_id.in_(provider_by_acct.keys()),
            HealthDataPoint.local_date == day,
        )
        .order_by(HealthDataPoint.datatype, HealthDataPoint.start_time)
    )
    out = []
    for r in rows:
        item = _point_to_dict(r)
        item["provider"] = provider_by_acct.get(r.provider_account_id)
        out.append(item)
    return out


def _device_to_dict(r: PairedDevice) -> dict:
    return {
        "device_name": r.device_name,
        "device_type": r.device_type,
        "device_version": r.device_version,
        "battery_level": r.battery_level,
        "battery_status": r.battery_status,
        "last_sync_time": r.last_sync_time.isoformat() if r.last_sync_time else None,
        "mac_address": r.mac_address,
        "features": r.features,
        "updated_at": r.updated_at.isoformat() if r.updated_at else None,
    }


def _devices_for_account(db: Session, account_id: int) -> list[dict]:
    rows = db.scalars(
        select(PairedDevice)
        .where(PairedDevice.provider_account_id == account_id)
        .order_by(PairedDevice.device_type, PairedDevice.device_name)
    )
    return [_device_to_dict(r) for r in rows]


@router.get("/subjects/{subject_id}/devices")
def list_devices(
    subject_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> list[dict]:
    """A subject's currently paired devices (latest snapshot: battery, last sync, model).

    Snapshots are replaced during consolidation of a recent day with whatever Google currently
    reports as paired; battery/sync reflect the last such pull (`updated_at`). Empty if the
    subject's grant lacks the settings.readonly scope."""
    assert_study_view(db, user, study_id_for_subject(db, subject_id))
    accounts = _subject_accounts(db, subject_id)
    out: list[dict] = []
    for acct in accounts:
        for dev in _devices_for_account(db, acct.id):
            dev["provider"] = acct.provider
            out.append(dev)
    return out


@router.get("/subjects/{subject_id}/export")
def export_subject(
    subject_id: int,
    start: date | None = None,
    end: date | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Full JSON export for a subject: each local day's consolidated summary with its intraday
    points (incl. sleep stages) nested underneath. Optional [start, end] date filter. Study view."""
    assert_study_view(db, user, study_id_for_subject(db, subject_id))
    subj = db.get(Subject, subject_id)
    if subj is None:
        raise HTTPException(status_code=404, detail="Subject not found")
    payload = _subject_export_payload(db, subj, start, end)
    payload["range"] = {
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
    }
    return payload


def _subject_export_payload(
    db: Session, subj: Subject, start: date | None, end: date | None
) -> dict:
    """{subject, days[ summary + nested intraday points ]} for one subject across ALL its device
    registrations (each day/point tagged with its provider). Used by the subject and whole-study
    exports."""
    accounts = list(
        db.scalars(select(ProviderAccount).where(ProviderAccount.subject_id == subj.id))
    )
    study = db.get(Study, subj.study_id)
    subject = {
        "id": subj.id,
        "subject_label": subj.subject_label,
        "participant_id": subj.participant_id,
        "study_id": subj.study_id,
        "pi_name": study.pi_name if study else None,
        "irb_approval_number": study.irb_approval_number if study else None,
        "status": subj.status,
        "archived": _is_archived(subj),
        "archived_at": subj.archived_at.isoformat() if subj.archived_at else None,
        "registrations": [
            {
                "provider": a.provider,
                "entry_code": a.entry_code,
                "registered": a.registered,
                "health_user_id": a.health_user_id,
            }
            for a in accounts
        ],
        "devices": [],
    }
    for a in accounts:
        for dev in _devices_for_account(db, a.id):
            dev["provider"] = a.provider
            subject["devices"].append(dev)
    if not accounts:
        return {"subject": subject, "days": []}

    acct_ids = [a.id for a in accounts]
    provider_by_acct = {a.id: a.provider for a in accounts}
    dq = select(DailyHealth).where(DailyHealth.provider_account_id.in_(acct_ids))
    pq = select(HealthDataPoint).where(HealthDataPoint.provider_account_id.in_(acct_ids))
    if start:
        dq = dq.where(DailyHealth.local_date >= start)
        pq = pq.where(HealthDataPoint.local_date >= start)
    if end:
        dq = dq.where(DailyHealth.local_date <= end)
        pq = pq.where(HealthDataPoint.local_date <= end)

    by_day: dict = {}
    for r in db.scalars(
        pq.order_by(HealthDataPoint.local_date, HealthDataPoint.datatype, HealthDataPoint.start_time)
    ):
        item = _point_to_dict(r)
        item["provider"] = provider_by_acct.get(r.provider_account_id)
        by_day.setdefault((r.provider_account_id, r.local_date), []).append(item)

    days = [
        {
            "date": d.local_date.isoformat(),
            "provider": provider_by_acct.get(d.provider_account_id),
            "tz_offset_seconds": d.tz_offset_seconds,
            "steps": d.steps,
            "distance_m": d.distance_m,
            "calories": d.calories,
            "floors": d.floors,
            "sleep_minutes": d.sleep_minutes,
            "hr_avg": d.hr_avg,
            "resting_hr": d.resting_hr,
            "hrv_ms": d.hrv_ms,
            "spo2_avg": d.spo2_avg,
            "azm_total": d.azm_total,
            "mvpa_minutes": d.mvpa_minutes,
            "metrics": d.metrics,
            "point_count": d.point_count,
            "points": by_day.get((d.provider_account_id, d.local_date), []),
        }
        for d in db.scalars(dq.order_by(DailyHealth.local_date, DailyHealth.provider_account_id))
    ]
    return {"subject": subject, "days": days}


@router.get("/studies/{study_id}/export")
def export_study(
    study_id: int,
    start: date | None = None,
    end: date | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Whole-study JSON export: every subject with their daily + intraday data. Study view."""
    study = db.get(Study, study_id)
    if study is None:
        raise HTTPException(status_code=404, detail="Study not found")
    assert_study_view(db, user, study_id)
    subjects_out = []
    for subj in db.scalars(select(Subject).where(Subject.study_id == study_id).order_by(Subject.id)):
        subjects_out.append(_subject_export_payload(db, subj, start, end))
    return {
        "study": {
            "id": study.id,
            "name": study.name,
            "description": study.description,
            "pi_name": study.pi_name,
            "irb_approval_number": study.irb_approval_number,
        },
        "range": {
            "start": start.isoformat() if start else None,
            "end": end.isoformat() if end else None,
        },
        "subjects": subjects_out,
    }


def _refuse_if_archived_for_sync(db: Session, subject_id: int) -> None:
    subj = db.get(Subject, subject_id)
    if subj is not None and _is_archived(subj):
        raise HTTPException(
            status_code=409,
            detail="Subject is archived — unarchive before pulling or requesting a backfill.",
        )


@router.get("/studies/{study_id}/coverage")
def study_coverage(
    study_id: int,
    span: Annotated[str, Query(alias="range")] = "7d",
    start: date | None = None,
    end: date | None = None,
    include_archived: bool = False,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Monday–Sunday coverage calendar for every participant in a study.

    ``range`` is ``7d`` (default), ``all``, ``custom`` (requires ``start`` and
    ``end``), or ``full``. ``full`` is one sliceable calendar: every stored day
    plus the last-7 window, with ``all_start`` / ``all_end`` / ``enrolled_on`` so
    a client can derive last-7 and custom views (dimmed Monday–Sunday padding,
    on-screen totals) without another query. ``to_date`` does not depend on the
    slice.     Archived participants are omitted unless ``include_archived``. ``registered``
    is the same linked flag as the subjects list (any provider account linked).
    Heart rate, steps, and sleep are scored separately; ``on_screen`` / ``to_date``
    count sufficient days over expected days. Study view.
    """
    if db.get(Study, study_id) is None:
        raise HTTPException(status_code=404, detail="Study not found")
    assert_study_view(db, user, study_id)
    try:
        return coverage.build_study_coverage(
            db,
            study_id,
            span=span,
            custom_start=start,
            custom_end=end,
            include_archived=include_archived,
        )
    except coverage.CoverageQueryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/studies/{study_id}/subjects", response_model=list[SubjectStatusOut])
def list_subjects(
    study_id: int,
    include_archived: bool = False,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[SubjectStatusOut]:
    """List a study's subjects. Archived rows are hidden unless ``include_archived``."""
    if db.get(Study, study_id) is None:
        raise HTTPException(status_code=404, detail="Study not found")
    assert_study_view(db, user, study_id)
    q = select(Subject).where(Subject.study_id == study_id)
    if not include_archived:
        q = q.where(Subject.archived_at.is_(None))
    subjects = db.scalars(q.order_by(Subject.id))
    today = date.today()
    week_ago = today - timedelta(days=6)
    # A day "has data" if it carried any consolidated metric (a row alone isn't enough:
    # consolidate writes an empty row for out-of-range / no-data days too).
    has_data = or_(
        DailyHealth.point_count > 0,
        DailyHealth.steps.isnot(None),
        DailyHealth.calories.isnot(None),
        DailyHealth.sleep_minutes.isnot(None),
        DailyHealth.hr_avg.isnot(None),
    )
    out: list[SubjectStatusOut] = []
    for subj in subjects:
        accounts = list(
            db.scalars(
                select(ProviderAccount)
                .where(ProviderAccount.subject_id == subj.id)
                .order_by(ProviderAccount.id)
            )
        )
        item = SubjectStatusOut.model_validate(subj)
        item.registrations = [
            _registration_summary(db, subj, acct, today, week_ago, has_data) for acct in accounts
        ]
        item.registered = any(r.registered for r in item.registrations)
        _aggregate_registrations(item)
        out.append(item)
    return out


def _registration_summary(db, subj, acct, today, week_ago, has_data) -> RegistrationOut:
    """One device's battery + data-freshness summary for the list view."""
    reg = RegistrationOut(
        id=acct.id, provider=acct.provider, entry_code=acct.entry_code, registered=acct.registered
    )
    # Lowest-battery device (nulls last) — surfaces the most concerning one.
    dev = db.scalar(
        select(PairedDevice)
        .where(PairedDevice.provider_account_id == acct.id)
        .order_by(PairedDevice.battery_level.is_(None), PairedDevice.battery_level.asc())
    )
    if dev is not None:
        reg.battery_level = dev.battery_level
        reg.battery_status = dev.battery_status
        reg.battery_low = dev.battery_status in ("Low", "Empty") or (
            dev.battery_level is not None and dev.battery_level <= 20
        )

    reg.last_data_date = db.scalar(
        select(func.max(DailyHealth.local_date)).where(
            DailyHealth.provider_account_id == acct.id, has_data
        )
    )
    reg.days_with_data_7 = (
        db.scalar(
            select(func.count(func.distinct(DailyHealth.local_date))).where(
                DailyHealth.provider_account_id == acct.id,
                DailyHealth.local_date >= week_ago,
                DailyHealth.local_date <= today,
                has_data,
            )
        )
        or 0
    )

    # Stale only flags devices we'd *expect* fresh data from: linked and inside the subject's
    # collection window (a closed/not-yet-started window makes "no recent data" expected).
    in_window = not (
        (subj.collection_end and subj.collection_end < today)
        or (subj.collection_start and subj.collection_start > today)
    )
    reg.data_stale = bool(
        acct.registered
        and in_window
        and (reg.last_data_date is None or reg.last_data_date < today - timedelta(days=2))
    )
    return reg


def _aggregate_registrations(item: SubjectStatusOut) -> None:
    """Roll up the per-device summaries to the subject-level (most-concerning) fields."""
    regs = item.registrations
    if not regs:
        return
    # Lowest battery across devices (nulls last).
    batt = [r for r in regs if r.battery_level is not None]
    if batt:
        worst = min(batt, key=lambda r: r.battery_level)
        item.battery_level = worst.battery_level
        item.battery_status = worst.battery_status
    item.battery_low = any(r.battery_low for r in regs)
    dates = [r.last_data_date for r in regs if r.last_data_date is not None]
    item.last_data_date = max(dates) if dates else None
    item.days_with_data_7 = max((r.days_with_data_7 for r in regs), default=0)
    item.data_stale = any(r.data_stale for r in regs)


# --- Researcher (user) management — superuser only ------------------------------

@router.get("/users", response_model=list[UserOut])
def list_users(db: Session = Depends(get_db), _: User = Depends(require_superuser)) -> list[User]:
    return list(db.scalars(select(User).order_by(User.id)))


@router.post("/users", response_model=UserOut, status_code=201)
def create_user(
    payload: UserCreate, db: Session = Depends(get_db), _: User = Depends(require_superuser)
) -> User:
    """Allowlist a researcher by email (they can then sign in with that Google account)."""
    email = payload.email.strip().lower()
    if not email:
        raise HTTPException(status_code=400, detail="email required")
    if db.scalar(select(User).where(User.email == email)):
        raise HTTPException(status_code=409, detail=f"{email} is already a researcher")
    user = User(
        email=email,
        name=payload.name,
        first_name=(payload.first_name or "").strip() or None,
        last_name=(payload.last_name or "").strip() or None,
        is_superuser=payload.is_superuser,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


@router.patch("/users/{user_id}", response_model=UserOut)
def update_user(
    user_id: int,
    payload: UserUpdate,
    db: Session = Depends(get_db),
    me: User = Depends(require_superuser),
) -> User:
    """Edit a researcher's name, email, and superuser flag. Superuser only.

    Only fields present in the body are applied (a present null clears that field). `name` stays
    Google-owned; `first_name`/`last_name` are never touched by login, so edits here stick.
    """
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="user not found")

    fields = payload.model_dump(exclude_unset=True)

    if "email" in fields:
        email = (fields.pop("email") or "").strip().lower()
        if not email:
            raise HTTPException(status_code=400, detail="email required")
        if email != user.email:
            if db.scalar(select(User).where(User.email == email)):
                raise HTTPException(status_code=409, detail=f"{email} is already a researcher")
            # The stored subject belongs to the old Google identity; drop it so the new address
            # links cleanly on next login (google_sub is unique-indexed).
            user.google_sub = None
            user.email = email

    if fields.get("is_superuser") is False and user.id == me.id:
        raise HTTPException(status_code=400, detail="cannot remove your own superuser role")

    for key in ("first_name", "last_name"):
        if key in fields:
            fields[key] = (fields[key] or "").strip() or None

    for key, value in fields.items():
        setattr(user, key, value)
    db.commit()
    db.refresh(user)
    return user


@router.delete("/users/{user_id}", status_code=204)
def delete_user(
    user_id: int, db: Session = Depends(get_db), me: User = Depends(require_superuser)
) -> None:
    if user_id == me.id:
        raise HTTPException(status_code=400, detail="cannot delete yourself")
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="user not found")
    for m in db.scalars(select(StudyMembership).where(StudyMembership.user_id == user_id)):
        db.delete(m)
    db.delete(user)
    db.commit()


# --- Study membership — study admins (or superuser) -----------------------------

@router.get("/studies/{study_id}/members", response_model=list[MemberOut])
def list_members(
    study_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> list[MemberOut]:
    if db.get(Study, study_id) is None:
        raise HTTPException(status_code=404, detail="Study not found")
    assert_study_admin(db, user, study_id)
    rows = db.execute(
        select(User, StudyMembership.role)
        .join(StudyMembership, StudyMembership.user_id == User.id)
        .where(StudyMembership.study_id == study_id)
        .order_by(User.id)
    )
    return [MemberOut(user_id=u.id, email=u.email, name=u.name, role=role) for u, role in rows]


@router.get("/studies/{study_id}/assignable-users", response_model=list[UserOut])
def list_assignable_users(
    study_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> list[User]:
    """Researchers a study admin can add to this study — i.e. those not already members.

    Study-admin scoped (not a global directory): only this study's admins/superusers can read it.
    Feeds the 'add staff' pulldown in the console."""
    if db.get(Study, study_id) is None:
        raise HTTPException(status_code=404, detail="Study not found")
    assert_study_admin(db, user, study_id)
    member_ids = select(StudyMembership.user_id).where(StudyMembership.study_id == study_id)
    return list(
        db.scalars(select(User).where(User.id.not_in(member_ids)).order_by(User.email))
    )


@router.post("/studies/{study_id}/members", response_model=MemberOut, status_code=201)
def add_member(
    study_id: int,
    payload: MemberCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> MemberOut:
    if db.get(Study, study_id) is None:
        raise HTTPException(status_code=404, detail="Study not found")
    assert_study_admin(db, user, study_id)
    if payload.role not in ("admin", "member"):
        raise HTTPException(status_code=400, detail="role must be 'admin' or 'member'")
    email = payload.email.strip().lower()
    if not email:
        raise HTTPException(status_code=400, detail="email required")
    target = db.scalar(select(User).where(User.email == email))
    if target is None:
        # Onboard a brand-new researcher. Always a non-superuser — a study admin must never be able
        # to mint a superuser (that stays on the superuser-only POST /admin/users path).
        target = User(email=email, name=payload.name, is_superuser=False)
        db.add(target)
        db.flush()
    m = db.scalar(
        select(StudyMembership).where(
            StudyMembership.user_id == target.id, StudyMembership.study_id == study_id
        )
    )
    if m is None:
        m = StudyMembership(user_id=target.id, study_id=study_id, role=payload.role)
        db.add(m)
    else:
        m.role = payload.role
    db.commit()
    return MemberOut(user_id=target.id, email=target.email, name=target.name, role=payload.role)


@router.delete("/studies/{study_id}/members/{user_id}", status_code=204)
def remove_member(
    study_id: int,
    user_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> None:
    if db.get(Study, study_id) is None:
        raise HTTPException(status_code=404, detail="Study not found")
    assert_study_admin(db, user, study_id)
    m = db.scalar(
        select(StudyMembership).where(
            StudyMembership.user_id == user_id, StudyMembership.study_id == study_id
        )
    )
    if m:
        db.delete(m)
        db.commit()
