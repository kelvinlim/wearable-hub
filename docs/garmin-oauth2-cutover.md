# Garmin OAuth 2 cutover runbook

The OAuth 2.0 (PKCE) code ships **dark**. `GARMIN_AUTH_MODE` defaults to
`oauth1`, so enroll, push, backfill, and deregister keep using the current
3-legged flow until you change that one setting.

Garmin confirmed on **2026-12-09** that this Connect Developer app has been
converted to OAuth2:

- The new OAuth2 client secret is on the developer portal **Apps** tab.
- Existing OAuth1 tokens keep working.
- New users must use OAuth2.
- The User Access Token will no longer appear in PING/PUSH notifications
  (this app already matches pushes on Garmin `userId`).

Copy `client_id` and the new secret from the Apps tab into the host `.env`
when you are ready to cut over. Do not put those values in the repo. Leave
`GARMIN_AUTH_MODE` at `oauth1` until that env change, the image rebuild, and
the backend + scheduler restart are done together.

Background and open questions (token host, `expires_in`, token-exchange JSON,
permissions payload) are in
[garmin-oauth2-migration-plan.md](garmin-oauth2-migration-plan.md). Anything
still marked `TODO(garmin-oauth2)` in `backend/app/providers/garmin.py` needs a
live response before the parser is tightened.

## 1. Before flipping `GARMIN_AUTH_MODE`

These steps work on the default `oauth1` mode. Conversion is done, but
production should stay on `oauth1` until the env, rebuild, and restart in
section 2.

1. On the portal Apps tab, copy `client_id` and the new OAuth2 client secret.
   Note whether `client_id` is the existing consumer key or a new value.
   Confirm the portal OAuth callback and prod `GARMIN_OAUTH_REDIRECT_URI` are
   both exactly:

   `https://lnpitask.umn.edu/wearable/enroll/callback`

   The config default now matches that URI. Set the env var explicitly anyway
   so a default change is not load-bearing.
2. On prod MariaDB, inventory Garmin rows:

   ```sql
   SELECT registered,
          (provider_user_id IS NULL) AS missing_uid,
          (token_expires_at IS NULL) AS no_expiry,
          COUNT(*)
   FROM provider_accounts
   WHERE provider = 'garmin'
   GROUP BY 1, 2, 3;
   ```

3. Backfill any null `provider_user_id` while OAuth1 `GET /user/id` still works.
   Rebuild/restart the backend first if this code is not in the running image
   yet (`sudo -E podman build -t localhost/wearable-backend:latest ./backend`,
   then `sudo systemctl restart wearable-backend.service`). Then, inside the
   backend container:

   ```bash
   sudo podman exec wearable-backend python -m app.garmin_oauth_migrate user-ids --dry-run
   sudo podman exec wearable-backend python -m app.garmin_oauth_migrate user-ids
   ```

   A userId already stored on another Garmin row stops the batch and does not
   write that row. Fix the collision by hand, then re-run. A row with no tokens
   and no userId cannot be exchanged; mint a new entry code and have the
   subject re-consent after the mode switch.

   The same dry-run is `POST /admin/garmin/oauth2/user-ids` (superuser; dry-run
   is the default). `?dry_run=false` runs it.

## 2. Env to set for the OAuth2 cutover

Put these in the host `.env` that both Quadlets load
(`deploy/quadlet/wearable-backend.container` and `wearable-scheduler.container`
use `EnvironmentFile=.../.env`). Leave the consumer key and secret in place
through 2026-12-31 — token-exchange is signed with them.

```bash
GARMIN_AUTH_MODE=oauth2
GARMIN_CLIENT_ID=          # value shown on the portal Apps tab
GARMIN_CLIENT_SECRET=      # the new OAuth2 secret from the Apps tab
GARMIN_OAUTH_REDIRECT_URI=https://lnpitask.umn.edu/wearable/enroll/callback
```

If the portal's client id is the same string as `GARMIN_CONSUMER_KEY`, set
`GARMIN_CLIENT_ID` to that string (an empty `GARMIN_CLIENT_ID` also falls back
to the consumer key; set it explicitly once you have seen the tab).

Leave these at their defaults unless a live call 404s. They are overridable
without a code change:

| Env | Default |
|---|---|
| `GARMIN_OAUTH2_AUTHORIZE_URL` | `https://connect.garmin.com/oauth2Confirm` |
| `GARMIN_TOKEN_URL` | `https://diauth.garmin.com/di-oauth2-service/oauth/token` |
| `GARMIN_TOKEN_EXCHANGE_URL` | `https://apis.garmin.com/partner-gateway/rest/user/token-exchange` |
| `GARMIN_REFRESH_SKEW_SECONDS` | `600` |
| `GARMIN_REFRESH_INTERVAL_MINUTES` | `60` (scheduler sweep; `0` disables) |
| `GARMIN_TOKEN_EXCHANGE_MIN_INTERVAL_SECONDS` | `0.6` (clamped so it cannot exceed 200/min) |

`GARMIN_AUTHORIZE_URL` stays the OAuth1 `oauthConfirm` URL. Do not point it at
`oauth2Confirm`.

Code is baked into the image. After editing `.env`:

```bash
sudo -E podman build -t localhost/wearable-backend:latest ./backend
sudo systemctl restart wearable-backend.service wearable-scheduler.service
```

Restart the scheduler too. Idle PUSH accounts do not refresh during
consolidation; the scheduler job rotates OAuth2 tokens that are inside the
skew window. OAuth1 rows are skipped.

Switching the mode only changes **new** enrollments. An in-flight OAuth1
handshake (`oauth_token` + `oauth_verifier`) still completes. An in-flight
OAuth2 handshake (`code` + `state` on a garmin row) still completes if you
switch back. Outbound calls follow each row's own token version
(`raw_token_json.oauth_version`), so mixed rows work during the 30-day overlap.

New enrolls after conversion must use OAuth2. Leaving production on
`GARMIN_AUTH_MODE=oauth1` after this code is deployed will keep starting the
old handshake for new subjects.

## 3. Exchange existing subjects

Garmin's cap is 200 requests/minute. The tool stays at or under that (default
one call every 0.6s) and honors `Retry-After` on 429. Each success commits
immediately. A failure leaves that row on OAuth1. Re-running skips rows already
stamped `oauth_version` 2.

Do one dry-run, then one real subject if you can, then the rest:

```bash
sudo podman exec wearable-backend python -m app.garmin_oauth_migrate exchange --dry-run
sudo podman exec wearable-backend python -m app.garmin_oauth_migrate exchange
```

Rows with a null `provider_user_id` are skipped — finish step 1.3 first.
Superuser HTTP equivalents: `POST /admin/garmin/oauth2/exchange` (dry-run) and
`POST /admin/garmin/oauth2/exchange?dry_run=false`. Prefer the CLI when the
cohort is large enough that a proxy might time out; a timed-out CLI or HTTP
call is safe to re-run.

The original OAuth1 token stays valid for 30 days after a successful exchange.
The previous token material is nested on the row as `raw_token_json.oauth1_raw`
(the same secrets that column already held for OAuth1). Drop that blob after
the dual window; there is no automatic scrub yet.

The token-exchange request currently sends **no body** — only the OAuth1
signature. The response parser accepts a top-level `access_token` or exactly
one nested object that has one. If the live call fails or the logged
`top-level keys=` line is not `access_token` / `refresh_token` / `expires_in`,
stop and adjust `parse_token_exchange_body` / `exchange_oauth1_token` before
exchanging the rest. Do not guess extra field names.

## 4. Device test checklist

Use `https://lnpitask.umn.edu/wearable/enroll` and a staff-minted entry code
on a throwaway subject, after `GARMIN_AUTH_MODE=oauth2` is live.

| # | Check | Pass |
|---|---|---|
| 1 | New enroll | Consent page is `oauth2Confirm`. Callback has `code` and `state` only. Row is `registered`, `token_expires_at` is set, `refresh_token` is set, `provider_user_id` is set, `raw_token_json.oauth_version` is 2, and `expires_in` is in that JSON. Note the live `expires_in` and token host in the migration plan. |
| 2 | Bad entry code | Invalid, already-registered, and archived codes still show the existing enroll errors. |
| 3 | Refresh | Set `token_expires_at` inside the 600s skew (or wait). The next backfill, staff revoke, or scheduler tick stores a **new** refresh token and a later expiry. |
| 4 | Push | Sync the watch. `POST /webhooks/garmin/dailies` returns 200, `health_data` lands, `daily_health` updates, and the row matches on `userId`. Confirm the body has `userId` and no user-access-token field. |
| 5 | Disconnect inbound | Revoke in Garmin Connect. `deregistrations` sets `registered=0`, clears tokens, keeps `provider_user_id`. |
| 6 | Disconnect outbound | Staff revoke calls Bearer `DELETE /user/registration` and then clears the row. A second delete is 404. |
| 7 | Permissions | After enroll, `raw_token_json.permissions` holds the `GET /user/permissions` body. If you can toggle a permission, `userPermissionsChange` is stored on the row and does **not** revoke. Log the keys. |
| 8 | Backfill | `POST /admin/subjects/{id}/backfill` for a short range queues Bearer backfill; data arrives later on the push URLs. |
| 9 | Token exchange | Dry-run, exchange one leftover OAuth1 subject, confirm `userId` is unchanged and pushes still match. A second exchange of that row is a no-op. |
| 10 | Fitbit and Oura | One Fitbit and one Oura enroll (`code`+`state`) still complete. |
| 11 | Idle refresh | A near-expiry OAuth2 row with no backfill is refreshed by the scheduler within `GARMIN_REFRESH_INTERVAL_MINUTES`. |

There is no Garmin sandbox. Ingest fixtures do not exercise OAuth.

## 5. When something fails

| What happened | What to do |
|---|---|
| Token-exchange 4xx/5xx | The row stays OAuth1. Read the log line `top-level keys=`. Fix the parser if the shape is the surprise, then re-run. Do not revoke the subject. |
| Exchange works but backfill/deregister 401 | Confirm `oauth_version` is 2 and the scheduler or a manual backfill can refresh. `invalid_grant` on refresh marks the row revoked; mint a new entry code. |
| `GET /user/id` fails during enroll | The row can still be registered with a null `provider_user_id`. Re-run `user-ids` (Bearer for an OAuth2 row) before relying on push matching. More than one unlinked Garmin row makes the single-account fallback unsafe. |
| Subject will not re-consent | After 2026-12-31 an un-exchanged OAuth1 row cannot backfill or deregister outbound. Historical `daily_health` / `health_data` stay. |
| Token URL 404s | Set `GARMIN_TOKEN_URL` to the host Garmin's portal doc names and restart backend + scheduler. Do not change code first. |
