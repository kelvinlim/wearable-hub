# CLAUDE.md

Working notes for Claude Code in this repo. See [README.md](README.md) for the product
overview and [PLAN.md](PLAN.md) for the current implementation plan.

## What this project is

A full-stack app to register research subjects' wearables against the **new Google Health
API** (Fitbit's successor; legacy Fitbit Web API sunsets Sept 2026) and ingest their data.
Stack: **FastAPI + React (Vite) + MariaDB**, Docker Compose. One backend app with
**per-provider OAuth modules** (Fitbit-via-Google-Health now; Garmin later).

## Architecture decisions (locked)

- **One app, per-provider modules** — not separate Fitbit/Garmin apps. The researcher UI,
  study/subject model, webhook ingestion, and DB are unified; only the OAuth layer differs
  per provider (`app/providers/fitbit_gh.py`, later `app/providers/garmin.py`).
- **Fresh normalized schema** — do **not** reuse the legacy flat `accounts`/`garmindata`
  tables from `garmin_django`. New tables: `users, studies, subjects, provider_accounts,
  subscriptions, health_data` (+ `roles`/`study_memberships` when auth lands).
- **Tokens encrypted at rest** (Fernet, key in env) — an improvement over the prior
  plaintext storage.

## Provider differences that matter

- **Fitbit (Google Health API):** Google OAuth 2.0 + PKCE, **refresh tokens** (use
  `access_type=offline` + `prompt=consent`). Data via **two-tier subscriptions**: register
  a project subscriber once, then per-user subscriptions; data arrives by webhook.
- **Garmin (later):** OAuth **1.0a** — 3-legged, HMAC-signed, **no refresh tokens**, tokens
  don't expire. Data arrives via push webhooks (~16 POST endpoints). No subscription API;
  Garmin pushes once authorized.

## Conventions

- **Webhook handlers must always return 200 quickly**, even on internal error, so the
  provider doesn't disable the subscription. Do the work, swallow/log exceptions, return
  200. (Pattern from `garminrec/app_usercode.py`.) Land raw payloads in `health_data` and
  process async/later rather than inline.
- **Entry-code enrollment:** staff pre-create a `subjects` row with a unique `entry_code`;
  the subject registers by entering that code, which kicks off the provider OAuth flow.
  (Pattern from `garminrec` / `fitbitreg`.)
- **OAuth state** is persisted on the `provider_accounts` row (keyed by `state`), not in
  process globals — `garminrec` used module globals, which are not request-safe. Don't copy
  that.
- Store the full raw token response (`raw_token_json`) alongside the denormalized
  `access_token`/`refresh_token`/`token_expires_at` columns.
- Always refresh Fitbit tokens before a data read if near expiry.
- **Point upserts must `db.flush()` after `db.add()`.** `SessionLocal` is `autoflush=False`, so
  a find-or-create `SELECT` can't see rows added earlier in the same run. Consolidation pulls can
  yield two dataPoints with the same `(provider_account_id, datatype, point_key)` (name-less
  points sharing a start minute; overlapping pages) — without an immediate flush both get added
  and `uq_hdp_acct_dt_key` fails at `commit()` (a 500 on the consolidate path). See
  `_upsert_point` / `_upsert_hr_bucket` in `consolidation.py`.
- **Consolidate one account at a time, and claim the queue row first.** Webhook bursts,
  the scheduler drain, and the nightly job can overlap across the backend and scheduler
  processes. `consolidate_due` claims `pending` → `running` and holds a per-account lock
  (MariaDB `GET_LOCK`; SQLite tests use a process lock) for the pull. A drain failure must
  not overwrite a `done`/`skipped` status written by the winner. `mark_dirty` on a
  `running` day bumps `requested_at` and leaves it running so the finisher can re-queue.
  MariaDB deadlock (1213) and lock-wait timeout (1205) retry the claimed day on a fresh
  session (default 3 attempts, jittered backoff); mark `error` only after retries are
  exhausted. Day rewrites of `health_data_points` select ids for
  `(account, datatype, local_date)` and delete by primary key in chunks — do not range-delete
  on the secondary date/datatype indexes.
- **Cap webhook-triggered drains.** Each drain holds a session plus a `GET_LOCK` connection.
  Unbounded `BackgroundTasks` drains exhausted the backend pool. Webhook handlers record the
  notification, `mark_dirty`, close the request session, then call `run_due_background`,
  which admits at most `WEBHOOK_DRAIN_CONCURRENCY` drains (default 1) and coalesces the rest.
  `/webhooks/*` returns 200 on pool timeout so Google does not disable the subscription.

## Google Health API reference

- Authorize: `https://accounts.google.com/o/oauth2/v2/auth`
- Token: `https://oauth2.googleapis.com/token`
- Data: `GET https://health.googleapis.com/v4/users/*/dataTypes/*/dataPoints`
- Subscriber: `POST /v4/projects/{project}/subscribers`
- Subscription: `POST /v4/projects/{project}/subscribers/{subscriber}/subscriptions`
  (PATCH/DELETE/LIST for lifecycle)
- Scopes are **Restricted** (prod needs Google security review); dev = testing mode, ≤100
  test users added manually in Cloud Console. Pull exact scope strings from the Cloud
  Console "Data Access" page into `GOOGLE_HEALTH_SCOPES`.

## Current status

Milestone 1 (Fitbit / Google Health OAuth end-to-end) is functionally complete, plus the
researcher auth/RBAC foundation. Built and verified against the live API:

- Subject enrollment (OAuth2 + PKCE, refresh tokens), Tier-1 project subscriber (service
  account, `secrets/health-sa.json`), Tier-2 **AUTOMATIC** subscriptions, webhook ingestion +
  `healthUserId` linking, revocation handling (outbound / reactive / inbound).
- **Daily consolidation** — webhooks carry no values, so each touched subject-day is *pulled*
  from Google: summable metrics via `dailyRollUp`, sleep via `list` + stage aggregation → one
  `daily_health` row per subject per **local** day; raw intraday points kept in
  `health_data_points`. Triggers: real-time (webhook → `BackgroundTasks`), scheduled
  (`scheduler` compose service), on-demand admin endpoint.
- **Heart rate + HRV + SpO2** — NOT webhook-subscribable, so pulled during consolidation: daily
  avg/min/max HR (`dailyRollUp`), resting HR + HRV + SpO2 (day-filtered `list`) → typed
  `hr_avg`/`resting_hr`/`hrv_ms`/`spo2_avg`. SpO2 uses `daily-oxygen-saturation`
  (`daily_oxygen_saturation.date`); bounds kept in `daily_health.metrics.spo2`. Raw intraday HR is
  a per-study opt-in (`studies.ingest_intraday_hr`), downsampled to N-minute average buckets.
- **Intraday HRV + SpO2** — per-study opt-ins (`studies.ingest_intraday_hrv` / `ingest_intraday_spo2`,
  migration `0010`). Sample-time dataTypes (`heart-rate-variability` → RMSSD ms; `oxygen-saturation`
  → %), pulled via a `sample_time.physical_time` UTC-window filter (`pull_intraday_samples`); stored
  **raw** (sleep-period, low-frequency) as `heart_rate_variability` / `oxygen_saturation` points.
  The API exposes only time-domain HRV (RMSSD) — **no LF/HF** frequency-domain power.
- **Paired devices (battery / model / last sync)** — profile data, NOT a dataType: pulled from the
  HealthProfile endpoint `GET /users/me/pairedDevices` (subject token, scope
  `…/googlehealth.settings.readonly`) into `paired_devices`, refreshed only when consolidating a
  *recent* day (battery is a "now" value). `GET /admin/subjects/{id}/devices` + console panel.
  **Both SpO2 and paired devices need their scopes added to `GOOGLE_HEALTH_SCOPES` (SpO2 →
  `…/health_metrics_and_measurements.readonly`) and subjects re-enrolled.**
- **Researcher console** (`frontend/`, Vite/React, **Tailwind v4 + lucide**, UMN maroon/gold +
  dark mode) — collapsible sidebar nav (Studies / Subjects / Researchers / About); Google login +
  RBAC (superuser / study-admin / member); studies/subjects/members management; daily + expandable
  intraday views; sleep stage detail; per-subject and whole-study JSON/CSV export. The
  server-rendered subject `/enroll` page is UMN-branded with participant info. Research staff rows
  are editable (`PATCH /admin/users/{id}`): staff-managed `users.first_name`/`last_name` are kept
  **separate from `users.name`**, which `_provision_user` overwrites from the Google ID token on
  every login — never store an editable name there. The Subjects table
  is sortable (Label / Status / Linked, linked-first by default) and shows per-subject health
  indicators from `list_subjects` — battery, last-7-days data coverage, latest-data date, and a
  "stale" badge (computed fields on `SubjectStatusOut`). Finished participants are **archived**
  (`archived_at` / `archived_by`, migration `0020`) — hidden from the default Subjects list,
  still openable/exportable, restore via unarchive. Archive is study-admin, refused while
  linked (no auto-revoke). Permanent delete is **superuser-only** and only after archive,
  still the 3-step console modal plus a required DELETE body (`confirm`,
  `confirm_participant_id` matching the Study ID or `su-{id}`, `confirm_exported`); a
  stray/old DELETE is 400; a non-archived DELETE is 409. Revoke still keeps the data.
- **Subject data-collection window** — each subject has an editable `participant_id` ("Study ID",
  distinct from the `study_id` FK) and an optional inclusive `collection_start`/`collection_end`
  (subject-local days, either bound nullable). When set, pulls are **hard-clamped** to it — enforced
  once in `consolidate_day()` so all triggers (webhook / nightly / on-demand) skip out-of-window
  days before any Google call. Edit via the console Subjects-table pencil button (`PATCH
  /admin/subjects/{id}`).

**Runtime:** `backend` (host :8010), `scheduler`, `frontend` (host :8020). DB is an external
MariaDB at `cnc3.med.umn.edu`. Public via the lnpitask.umn.edu host nginx. **Live Google routes
stay at root** (`…/enroll` subjects, `…/webhooks/google-health` callbacks) because the verified
Cloud Console redirect URI + registered subscriber point there. **New/Garmin routes are namespaced
under `…/wearable/`** to avoid root collisions: `…/wearable/enroll`, `…/wearable/enroll/callback`,
`…/wearable/webhooks/garmin/{datatype}` — host nginx strips `/wearable` straight to the backend
(more-specific than the `…/wearable/` console block → :8020). `PUBLIC_PATH_PREFIX=/wearable` makes
the enroll page emit prefixed links (privacy stays at root as a Google-verification asset). See
[deploy/nginx/wearable-hub.conf](deploy/nginx/wearable-hub.conf), and
[docs/garmin-portal-registration.md](docs/garmin-portal-registration.md) for the full list of
portal-registration URLs (callback / privacy / brand image / data endpoints + deregistration) and
their implementation status. See [CHANGELOG.md](frontend/CHANGELOG.md)
for the feature log + verified API
findings. Remaining: live Garmin verification once portal webhooks are registered; production
Restricted-scope review.

- **Garmin provider (push model).** Second provider. **Default auth is still OAuth 1.0a**
  (`GARMIN_AUTH_MODE=oauth1`, `app/providers/garmin.py`, `requests-oauthlib`) — no refresh,
  no subscription API. **OAuth 2.0 PKCE is implemented beside it.** Garmin converted the
  portal app on 2026-12-09 (OAuth2 secret on the Apps tab; existing OAuth1 tokens keep
  working; new users must use OAuth2; UAT no longer appears in PING/PUSH). Production
  stays on `oauth1` until `GARMIN_AUTH_MODE=oauth2` is set (client id/secret, diauth
  token URL). OAuth2 refresh tokens rotate and are committed before the next call
  (`app/garmin_tokens.py`); a scheduler sweep refreshes idle PUSH accounts. Per-row
  `raw_token_json.oauth_version` picks Bearer vs HMAC so mixed rows work during the
  30-day overlap. **OAuth 1 retires 2026-12-31.** Cutover:
  [docs/garmin-oauth2-cutover.md](docs/garmin-oauth2-cutover.md). Plan:
  [docs/garmin-oauth2-migration-plan.md](docs/garmin-oauth2-migration-plan.md).
  Garmin **pushes the values**,
  so there's no pull/consolidation: `app/garmin_ingest.py` lands each push raw in `health_data`,
  resolves the account by Garmin `userId` (stored in `provider_user_id`), and **merges** the mapped
  metrics into `daily_health`/`health_data_points` per-datatype + idempotently (re-pushes
  self-heal). Intraday HR comes from `dailies.timeOffsetHeartRateSamples` (not `epochs`). Webhook
  `POST /webhooks/garmin/{datatype}` (always 200; `deregistrations` → revoke). Shared daily/point
  writers live in `app/dailywrite.py`.
- **Oura provider (hybrid pull model).** Third provider via plain OAuth2 (`app/providers/oura.py`,
  confidential client, **no PKCE**). **Refresh tokens are single-use** (rotated every refresh) —
  `oura_ingest._fresh_token` refreshes only near expiry and **commits the rotated pair
  immediately**, before any data call; don't copy Google's flush-only refresh-every-pull pattern.
  Webhooks are **app-level** (one sub per `(data_type, event_type)` pair for the whole app,
  managed with `x-client-id`/`x-client-secret`; enum has **no heartrate**) and events carry **no
  values and no date** → `POST /webhooks/oura` (HMAC `x-oura-signature`; GET = challenge echo)
  marks local today+yesterday dirty and the shared `consolidation_state` drain dispatches by
  provider to `oura_ingest.consolidate_day`. Docs are keyed by Oura's local `day` field; `hr_avg`
  is computed from the always-pulled intraday heartrate samples (stored as points only under the
  `ingest_intraday_hr` opt-in; sleep-period HRV series under `ingest_intraday_hrv`). Bootstrap
  webhook subs via `POST /admin/oura/webhooks` (idempotent); a scheduler job renews them before
  `expiration_time`. `OURA_USE_SANDBOX=true` → `/v2/sandbox/usercollection/*` (no ring needed).
  The enroll callback disambiguates Google-vs-Oura (both send `code`+`state`) by looking up the
  account by `state` and branching on its provider.
- **Per-device enrollment.** `entry_code` lives on `provider_accounts` (one per device), not
  `subjects` — a subject can register any mix of Fitbit, Garmin, and Oura. Staff create registrations
  (`POST /admin/subjects/{id}/registrations`); `/enroll` looks up the code → provider → OAuth, and
  one `/enroll/callback` dispatches `oauth_token`+`oauth_verifier` to Garmin OAuth1, and
  `code`+`state` by the account's provider (Fitbit, Oura, or Garmin OAuth2).
  Migration `0014` moved existing codes onto each subject's fitbit account. Garmin OAuth1
  column meanings: `state`=request token, `code_verifier`=request secret, `access_token`=UAT,
  `refresh_token`=token secret, `token_expires_at` null, `provider_user_id`=`userId`,
  `raw_token_json.oauth_version`=1. Garmin OAuth2 uses the Fitbit meanings (state, PKCE
  verifier, access + rotating refresh, `token_expires_at` from `expires_in`,
  `oauth_version`=2). Legacy rows with no stamp and a null expiry are OAuth1.
- **Which provider next?** See
  [docs/wearable-provider-landscape.md](docs/wearable-provider-landscape.md) — validation +
  API survey. Short version: Whoop/Withings/Polar are drop-in (OAuth2 + webhooks, shaped like
  the Oura module); **Apple and Samsung cannot be provider modules at all** (no server-side API
  — both need a participant-facing mobile app). Re-check vendor terms before promising one.

**Prod on lnpitask runs under Podman Quadlets**, not compose. Sources are checked in at
[deploy/quadlet/](deploy/quadlet/) and installed to `/etc/containers/systemd/`
(`wearable.network`, `wearable-backend.container`, `wearable-scheduler.container`,
`wearable-frontend.container`). The three containers share `wearable.network`; the backend
takes `NetworkAlias=backend` so the frontend's internal nginx (`proxy_pass http://backend:8000`)
resolves unchanged. Local dev still uses `docker-compose.yml`.

**Dev-loop gotchas (podman):** code is baked into the image — after backend changes run
`podman build -t localhost/wearable-backend:latest ./backend` then
`sudo systemctl restart wearable-backend.service` (prod) or a full `down`/`up` (compose).
On lnpitask, `sudo` strips proxy env vars; use `sudo -E podman build` to inherit
`http_proxy`/`https_proxy` for the base-image pull. The frontend container re-resolves
`backend` per request (resolver IP templated from `/etc/resolv.conf` at start by
`frontend/30-set-resolver.sh`), so a backend restart auto-recovers without bouncing the
frontend. The frontend Dockerfile uses `npm ci`
against a committed `package-lock.json` so image builds are reproducible — a flaky
`npm install` once dropped `scheduler` (react-dom's runtime dep) and Rollup silently shipped a
bare `import "scheduler"`, which fails to resolve in the browser. If you see that error, rebuild
the frontend image with `--no-cache`.

## Prior art (symlinked, reference only — do not edit)

- `fitbitreg/` — legacy Fitbit OAuth2/PKCE (Flask); OAuth flow at `fitbit_flask.py:74-189`.
- `garminrec/` — Garmin OAuth1a + webhooks; canonical app is `app_usercode.py` + `db_code2.py`.
- `garmin_django/` — Django admin + token-refresh logic + legacy schema.
