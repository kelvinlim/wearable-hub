# wearable-hub

Register research subjects' wearables and ingest their data through provider APIs.
Milestone 1 targets **Fitbit via the new Google Health API**. Garmin and Oura are in the tree.
This replaces prior work built on the legacy Fitbit Web API, which Google sunsets in
**September 2026**.

## Why this exists

The legacy Fitbit Web API (OAuth2/PKCE against `fitbit.com`, pull-based polling) is being
turned down. Its successor, the **Google Health API**, changes two things fundamentally:

- **Auth** moves to **Google OAuth 2.0** (a Google Cloud Console client), not Fitbit auth.
- **Data delivery** moves to a **two-tier webhook subscription** model instead of polling.

This project is a fresh full-stack app that handles registration, token storage, and data
subscriptions for research subjects, with a researcher-facing UI for managing studies and
reviewing collected data.

## Target stack

- **Backend:** FastAPI (Python), one app with **per-provider OAuth modules**.
- **Frontend:** React (Vite).
- **Database:** MariaDB, a fresh normalized schema (users, studies, subjects,
  provider_accounts, subscriptions, health_data; RBAC tables to follow).
- **Deploy:** Docker Compose.

## Providers

| Provider | Auth | Data delivery |
|----------|------|---------------|
| **Fitbit** (via Google Health API) | Google OAuth 2.0 + PKCE, refresh tokens | Subscriber endpoint + per-user subscriptions → webhooks |
| **Garmin** | OAuth **1.0a** by default (`GARMIN_AUTH_MODE=oauth1`). OAuth **2.0 + PKCE** and rotating refresh when set to `oauth2`. Garmin converted the portal app on 2026-12-09; production stays on `oauth1` until that setting is flipped | Push webhooks (~16 POST endpoints) |

Garmin and Fitbit use genuinely different OAuth protocols, so each gets its own provider
module — but they share one study/subject model, one webhook ingestion path, one DB, and
one researcher UI.

## Roadmap

This is built in milestones (see [the implementation plan](#implementation-plan)):

1. **Milestone 1: Fitbit / Google Health OAuth end-to-end — ✅ done.** Subject enrollment by
   code → Google OAuth2 token storage → two-tier subscriptions → webhook ingestion → **daily
   consolidation** (pull `dailyRollUp` + sleep stages into one row per subject per local day;
   raw intraday points kept) with real-time, scheduled, and on-demand triggers; **heart rate +
   HRV** (pull-only; intraday HR is a per-study opt-in, downsampled); revocation handling.
   Verified against the live Google Health API.
2. **Foundation / auth — ✅ done.** Google login for researchers with a DB allowlist;
   RBAC (superuser → study-admin → member), study-scoped access.
3. **Data review + download — ✅ in console.** Daily + expandable intraday views, sleep stage
   detail, per-subject and whole-study JSON/CSV export. UMN-branded UI (maroon/gold, sidebar
   nav, dark mode) modeled on the chan_cras CRMS app.
4. **Garmin provider — shipped (OAuth 1.0a + push).** OAuth 2.0 PKCE is behind `GARMIN_AUTH_MODE` (default `oauth1`) until the portal app is converted. Cutover: [docs/garmin-oauth2-cutover.md](docs/garmin-oauth2-cutover.md).

## Key endpoints (Google Health API)

- Authorize: `https://accounts.google.com/o/oauth2/v2/auth`
- Token: `https://oauth2.googleapis.com/token`
- Read data: `GET https://health.googleapis.com/v4/users/*/dataTypes/*/dataPoints`
- Register subscriber: `POST /v4/projects/{project}/subscribers`
- Create subscription: `POST /v4/projects/{project}/subscribers/{subscriber}/subscriptions`

> Google Health scopes are **Restricted** — production access needs a Google security
> review. In dev, the OAuth client runs in testing mode (max 100 manually-added test users).

## Getting started

```bash
cp .env.sample .env        # Google client id/secret, scopes, DB creds (external MariaDB at
                           # cnc3.med.umn.edu), FERNET_KEY, SUPERADMIN_EMAILS,
                           # RESEARCHER_OAUTH_REDIRECT_URI
# put the project service-account key at secrets/health-sa.json (Tier-1 subscriber)
podman-compose up -d       # backend (:8010) + scheduler + frontend (:8020)
# migrations run automatically from the backend entrypoint against the external DB
```

**Production (lnpitask.umn.edu)** runs the same images under Podman **Quadlets** (native
systemd integration, auto-restart on boot) — not compose. After checking out the commit/tag to
ship, deploy from the host with the helper (rebuilds images, restarts services — the backend's
startup runs `alembic upgrade head` — and health-checks):

```bash
scripts/deploy.sh            # all (backend + scheduler + frontend)
scripts/deploy.sh backend    # backend + scheduler only
```

It wraps the underlying steps (`sudo -E podman build …` for each image + `sudo systemctl restart
wearable-*.service`); run those by hand if you prefer. Quadlet sources:
[deploy/quadlet/](deploy/quadlet/) (installed to `/etc/containers/systemd/`).
Logs: `sudo journalctl -u wearable-backend.service -f`. The `docker-compose.yml` is kept for
local development only.

Then:

- **Researcher console:** `http://localhost:8020` (prod: `https://lnpitask.umn.edu/wearable/`).
  Sign in with a Google account listed in `SUPERADMIN_EMAILS`; add other researchers + study
  members from the console. Add the redirect URI to the Google OAuth client first. A header
  **Hide PHI** checkbox blanks Study IDs and account labels at display time (screenshare /
  shoulder-surf only — see [HIDE_PHI.md](HIDE_PHI.md)). Finished participants are **archived**
  (soft-delete) so they leave the default Subjects list without losing data; turn on
  **Show archived** to restore or export them. Permanent delete is superuser-only, only
  after archive, and still requires the three-step confirmation (warning + type the Study
  ID or `su-{id}` + export acknowledgement).
- **Subject enrollment:** `http://localhost:8010/enroll` (prod: `…/enroll`) — subjects enter
  their entry code and authorize via Google.

> Note: this repo runs under **podman-compose**. After editing backend code, rebuild and do a
> full `down`/`up` (see CLAUDE.md dev-loop notes).

Required config: `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_HEALTH_SCOPES`,
`GH_PROJECT_ID`, `OAUTH_REDIRECT_URI`, `WEBHOOK_PUBLIC_URL`, `FERNET_KEY`, and DB creds.

In Google Cloud Console: enable the Google Health API, create a **Web** OAuth client, add
your callback as an authorized redirect URI, add test users, and select the Health scopes.

## Versioning & releasing

The app version lives in three files that must stay in sync —
`backend/pyproject.toml`, `backend/app/config.py` (`app_version`, which feeds
`FastAPI(version=)` and `GET /health`), and `frontend/package.json` (injected into the UI via a
Vite define, shown in the sidebar brand and next to Hide PHI in the main header). Use the
helper rather than editing them by hand:

```bash
scripts/bump-version.sh 0.3.0     # set all three
scripts/bump-version.sh --check   # verify they match (exit 1 on drift)
```

**Cut a release:**

```bash
scripts/bump-version.sh 0.3.0                 # 1. bump the three files
$EDITOR CHANGELOG.md                          # 2. move [Unreleased] -> [0.3.0]
git commit -am "Release v0.3.0"               # 3. commit (via PR to main)
git tag -a v0.3.0 -m "v0.3.0"                 # 4. tag the merge commit on main
git push --follow-tags                        # 5. push commit + tag
scripts/deploy.sh                             # 6. on lnpitask: build images + restart
```

**CI** ([.github/workflows/](.github/workflows/)):

- `ci.yml` — on every PR / push to `main`: `bump-version.sh --check` (version drift), backend
  `py_compile`, and a frontend build.
- `release.yml` — on a pushed `vX.Y.Z` tag: verifies the tag matches the in-repo version, then
  cuts a GitHub Release with auto-generated notes. (Image build + restart stays host-local via
  `scripts/deploy.sh` — GitHub-hosted runners can't reach lnpitask.)

## Prior art (reference, symlinked)

- `fitbitreg/` — legacy Fitbit OAuth2 + PKCE (Flask). Pattern source for the OAuth flow.
- `garminrec/` — Garmin OAuth1a + push-webhook ingestion (Flask). Pattern source for
  webhooks and entry-code enrollment.
- `garmin_django/` — Django admin + shared `accounts`/`garmindata` schema and token-refresh
  logic. Reference only; the new schema is fresh, not this one.

## Implementation plan

The detailed, current implementation plan lives at [PLAN.md](PLAN.md). See also
[CLAUDE.md](CLAUDE.md) for working notes and conventions.
