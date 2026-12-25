"""Application settings, loaded from environment / .env via pydantic-settings."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- App ---
    app_name: str = "Wearable Hub"
    app_version: str = "0.9.13"  # keep in sync with backend/pyproject.toml + frontend/package.json
    environment: str = "dev"  # dev | prod

    # Public URL path prefix the app is served under on the host (e.g. "/wearable" on lnpitask,
    # where everything lives under https://host/wearable/ to avoid colliding with other apps).
    # Used only for building subject-facing enroll links/redirects so they stay inside the prefix;
    # the backend routes themselves are unprefixed (host nginx strips it). "" = served at root.
    public_path_prefix: str = ""

    # --- Database ---
    # External MariaDB; override per environment via .env.
    database_url: str = "mysql+pymysql://wearable:wearable@localhost:3306/wearable_hub"

    # --- Token encryption at rest (Fernet) ---
    # Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    fernet_key: str = ""

    # --- Google Health API / Fitbit OAuth (Milestone 1) ---
    google_client_id: str = ""
    google_client_secret: str = ""
    # Space-delimited; pull exact (Restricted) strings from the Cloud Console "Data Access" page.
    google_health_scopes: str = ""
    gh_project_id: str = ""
    # The subscriber API addresses the project by NUMBER, not ID (e.g. 569496656627).
    gh_project_number: str = ""
    # Client-chosen subscriber id (query param on the subscribers endpoint).
    gh_subscriber_id: str = "wearable-hub"
    # Space-separated dataTypes for the subscriber config (e.g. "steps sleep heart_rate").
    gh_subscription_data_types: str = ""
    # AUTOMATIC = Google auto-creates per-user subscriptions on consent; MANUAL = we create them.
    gh_subscription_create_policy: str = "AUTOMATIC"

    # --- Garmin Health API (OAuth 1.0a today; OAuth 2.0 PKCE behind GARMIN_AUTH_MODE) ---
    # Consumer key/secret from the Garmin Developer portal. Required for the OAuth1 enroll
    # path and for signing POST /user/token-exchange. Keep them until OAuth1 is retired
    # (2026-12-31) and every row has been exchanged. OAuth1a tokens don't expire.
    garmin_consumer_key: str = ""
    garmin_consumer_secret: str = ""
    # Which handshake NEW enrollments start. `oauth1` (default) is the live 3-legged flow.
    # `oauth2` starts PKCE against oauth2Confirm. In-flight callbacks of either kind are
    # accepted regardless of this switch, so changing it does not strand a handshake.
    # Per-account calls (deregister, backfill, refresh) follow the row's token version,
    # not this flag — mixed OAuth1/OAuth2 rows work during the 30-day overlap.
    garmin_auth_mode: str = "oauth1"  # oauth1 | oauth2
    # Subject OAuth callback (must match the redirect registered in the Garmin portal).
    # Host nginx strips /wearable and forwards /enroll/callback. This is NOT Google's
    # unprefixed /enroll/callback.
    garmin_oauth_redirect_uri: str = "https://lnpitask.umn.edu/wearable/enroll/callback"
    # OAuth1 base URLs.
    garmin_request_token_url: str = "https://connectapi.garmin.com/oauth-service/oauth/request_token"
    garmin_authorize_url: str = "https://connect.garmin.com/oauthConfirm"
    garmin_access_token_url: str = "https://connectapi.garmin.com/oauth-service/oauth/access_token"
    # OAuth2. Garmin converted the portal app on 2026-12-09; copy client_id and the
    # new secret from the Apps tab. client_id may be the consumer key or a new value.
    # Empty GARMIN_CLIENT_ID falls back to the consumer key (see providers/garmin.py).
    garmin_client_id: str = ""
    garmin_client_secret: str = ""
    garmin_oauth2_authorize_url: str = "https://connect.garmin.com/oauth2Confirm"
    # Jul 2025 PKCE PDF host. Override if the converted app answers on another host.
    garmin_token_url: str = "https://diauth.garmin.com/di-oauth2-service/oauth/token"
    garmin_token_exchange_url: str = (
        "https://apis.garmin.com/partner-gateway/rest/user/token-exchange"
    )
    # Refresh the access token this many seconds before token_expires_at.
    garmin_refresh_skew_seconds: int = 600
    # Once a refresh response includes refresh_token_expires_in, we store a local
    # refresh_token_expires_at and rotate this early so a missed daily run cannot
    # let the ~90-day refresh token lapse. Access-token skew stays at 600s.
    garmin_refresh_token_skew_seconds: int = 172800  # 2 days
    # Scheduler sweep for idle PUSH accounts (they never refresh via consolidation).
    # 0 disables the job.
    garmin_refresh_interval_minutes: int = 60
    # Minimum spacing between OAuth1→OAuth2 token-exchange calls. Garmin's cap is
    # 200/min; the provider clamps anything faster than that (see garmin_oauth_migrate).
    garmin_token_exchange_min_interval_seconds: float = 0.6
    # Garmin Health (wellness) REST base — user id, permissions, deregistration, backfill.
    garmin_api_base: str = "https://apis.garmin.com/wellness-api/rest"
    # Backfill (historical re-push) — Garmin caps each request at 90 days AND only serves ~30 days
    # before the user connected, so history is shallow. Only these summary types are **backfillable**;
    # `pulseox`/`bodyComps`/`skinTemp`/`epochs`/`healthSnapshot` are **webhook-only** (Garmin returns
    # 404/400 on their backfill path), so they're excluded — their data still arrives live going
    # forward, just not via backfill. Comma-separated; override per deployment.
    garmin_backfill_max_window_days: int = 90
    garmin_backfill_types: str = "dailies,sleeps,stressDetails,hrv,respiration,userMetrics"
    # Garmin throttles backfill hard (a burst gets one request through, then 429s). Space requests
    # out and retry each on 429 (honoring Retry-After). Spacing is seconds between requests; retries
    # are per request. The fan-out runs in the background, so minutes-long pacing is fine.
    garmin_backfill_request_spacing_seconds: float = 3.0
    garmin_backfill_max_retries: int = 5

    # --- Oura Ring API (OAuth2; third provider, pull model + app-level webhooks) ---
    # App credentials from cloud.ouraring.com/oauth/applications. Standard confidential
    # authorization-code flow (no PKCE). Refresh tokens are SINGLE-USE — every refresh
    # rotates the pair, so the rotated tokens must be committed immediately (see
    # oura_ingest._fresh_token).
    oura_client_id: str = ""
    oura_client_secret: str = ""
    # Space-delimited. `personal` is required for personal_info (our provider_user_id).
    oura_scopes: str = "personal daily heartrate spo2 workout session tag"
    # Subject OAuth callback (must be whitelisted on the Oura application).
    oura_oauth_redirect_uri: str = "https://lnpitask.umn.edu/wearable/enroll/callback"
    oura_authorize_url: str = "https://cloud.ouraring.com/oauth/authorize"
    oura_token_url: str = "https://api.ouraring.com/oauth/token"
    oura_api_base: str = "https://api.ouraring.com/v2"
    # Route usercollection reads to /v2/sandbox/... (deterministic sample data, no ring
    # needed) — for dev/staging only; webhook + OAuth endpoints are unaffected.
    oura_use_sandbox: bool = False
    # Webhooks are APP-level: one subscription per (data_type, event_type) pair for the
    # whole application; events carry no values (we mark the day dirty and pull). The
    # enum has NO heartrate — intraday HR is pull-only.
    oura_webhook_public_url: str = "https://lnpitask.umn.edu/wearable/webhooks/oura"
    # Echoed back by Oura's GET challenge on subscription create; must match to 200.
    oura_webhook_verification_token: str = ""
    # Space-delimited subscription targets, created idempotently by POST /admin/oura/webhooks.
    oura_webhook_data_types: str = (
        "daily_activity daily_sleep sleep daily_readiness daily_spo2 daily_stress "
        "workout session tag"
    )
    oura_webhook_event_types: str = "create update"
    # Scheduler renews any subscription whose expiration_time is within N days.
    oura_webhook_renew_days_before: int = 7

    # --- Researcher auth (Google login + RBAC) ---
    # Reuses GOOGLE_CLIENT_ID/SECRET. The researcher login callback (add this exact URI to the
    # Cloud Console OAuth client's authorized redirect URIs).
    researcher_oauth_redirect_uri: str = "http://localhost:8020/auth/callback"
    researcher_google_scopes: str = "openid email profile"
    # Bootstrap superadmins: these emails are auto-provisioned as superusers on first login.
    superadmin_emails: str = ""  # comma-separated
    # Signed+encrypted session cookie (Fernet, reuses FERNET_KEY) lifetime.
    session_ttl_seconds: int = 60 * 60 * 12  # 12h

    # --- Daily consolidation scheduler (the `scheduler` compose service) ---
    # Nightly safety-net: re-mark recent days dirty + drain, at this hour (container TZ, UTC).
    consolidation_nightly_hour: int = 4
    # Also drain the pending dirty-day queue every N minutes (catches missed real-time tasks);
    # set 0 to disable.
    consolidation_drain_interval_minutes: int = 5
    # Max concurrent webhook-triggered drains in this process. Each drain holds a
    # session plus a GET_LOCK connection; unbounded BackgroundTasks exhausted the
    # backend pool (size 5 + overflow 10). Extra webhook drains coalesce and run
    # after an in-flight drain finishes. Scheduler/nightly drains are separate
    # processes and are not gated by this cap.
    webhook_drain_concurrency: int = 1
    # Attempts for one claimed account-day after MariaDB deadlock (1213) or
    # lock-wait timeout (1205). Status stays `running` until retries are exhausted.
    consolidate_lock_retry_attempts: int = 3
    # Intraday heart-rate (opt-in per study) is downsampled to N-minute bucket averages before
    # storage (raw HR is 1000+ samples/day). Set 0 to store raw samples (heavy).
    hr_downsample_minutes: int = 5
    # Intraday steps/distance (opt-in per study via `ingest_intraday_activity`) are integrated into
    # N-minute SUM buckets (raw is 1-min, ~350/day each). Set 0 to store raw 1-min points.
    steps_bucket_minutes: int = 5
    # Intraday SpO2 (opt-in per study via `ingest_intraday_spo2`) is downsampled to N-minute
    # average buckets (bucket min preserved in payload). Set 0 to store raw samples (~390/day).
    spo2_downsample_minutes: int = 5
    # Intraday stress (opt-in per study via `ingest_intraday_stress`, Garmin) is downsampled to
    # N-minute average buckets (raw is ~3-min, ~480/day). Set 0 to store raw samples.
    stress_downsample_minutes: int = 5

    # --- Project-level credentials for Tier-1 subscriber registration ---
    # Subscriber registration is a project op, NOT a user op (a subject's token gets 403).
    # Path to a service-account key JSON mounted into the container; empty → fall back to
    # Application Default Credentials (google.auth.default).
    gh_sa_credentials_file: str = ""
    # Scopes for the service-account token used for project/subscriber management.
    gh_sa_scopes: str = "https://www.googleapis.com/auth/cloud-platform"

    # --- Public URLs (host: lnpitask.umn.edu, HTTPS) ---
    # Google requires HTTPS redirect URIs; must exactly match the Cloud Console authorized URI.
    oauth_redirect_uri: str = "https://lnpitask.umn.edu/enroll/callback"
    webhook_public_url: str = "https://lnpitask.umn.edu/webhooks/google-health"
    # Shared secret for verifying inbound webhook notifications (scheme TBD per Google docs).
    webhook_secret: str = ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
