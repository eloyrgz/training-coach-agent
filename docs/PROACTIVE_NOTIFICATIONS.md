# Proactive Training Notifications

This guide covers the Intervals.icu OAuth connection, activity webhook, durable notification queue, Telegram feedback, polling fallback, deployment, and troubleshooting.

## Architecture

```text
Intervals.icu ACTIVITY_ANALYZED webhook
  -> HTTPS NGINX host on Home Assistant
  -> intervals-webhook.service on the desktop (192.168.0.2:8010)
  -> activity_events in Supabase (unique activity_id)
  -> training-coach-api worker
  -> Telegram summary with RPE and note buttons
```

The webhook receiver is a separate FastAPI app. It does not expose the coach's chat or sync routes. NGINX proxies only the exact OAuth and webhook paths. The existing polling worker remains the backup path.

## Intervals.icu App Setup

1. Create or open the approved app under Intervals.icu Settings / Apps / Manage App.
2. Register this exact OAuth Redirect URL:

   `https://intervals-webhook.err-hass.duckdns.org/oauth/callback`

3. Configure the webhook to POST to:

   `https://intervals-webhook.err-hass.duckdns.org/webhooks/intervals/activity`

4. Select `ACTIVITY_ANALYZED` and grant the OAuth scope `ACTIVITY:READ`.
5. Set an app webhook secret and put the same value in `INTERVALS_WEBHOOK_SECRET` in `training-coach-agent/.env`.
6. Set the app's client ID and client secret in `INTERVALS_OAUTH_CLIENT_ID` and `INTERVALS_OAUTH_CLIENT_SECRET` in that file.
7. Visit `https://intervals-webhook.err-hass.duckdns.org/oauth/start`, approve `ACTIVITY:READ`, and copy the athlete ID shown by the success page into `INTERVALS_WEBHOOK_ATHLETE_ID`.
8. Restart the webhook receiver after changing its environment.

The proxy preserves `$http_host` and advertises `X-Forwarded-Port 443`.
If migrating from a nonstandard port, remove any old
`INTERVALS_OAUTH_REDIRECT_URI` override or set it to the exact callback above.
Both authorization and token exchange use this setting; when unset it defaults
to that callback. Update the app's registered callback and webhook destination
separately, restart the receiver, and start a fresh OAuth flow.
For a different external mapping, adjust the forwarded port and URLs together.

The callback validates a random, single-use `state` value that expires after five minutes. State is held in process memory, so run exactly one Uvicorn worker and restart the flow if the service restarts before the callback. It exchanges the authorization code server-side, validates the granted scope, displays only the athlete ID, and discards the returned access token. The OAuth callback is excluded from NGINX access logging, and the webhook service runs Uvicorn with access logging disabled so query codes and payload secrets are not logged.

The personal API-key identity (`INTERVALS_ATHLETE_ID`) can differ from the OAuth athlete ID in webhook payloads. The receiver prefers `INTERVALS_WEBHOOK_ATHLETE_ID` and falls back to `INTERVALS_ATHLETE_ID` only when the override is unset.

Activity webhook events are not delivered for Strava-imported activities. Intervals.icu may delay `ACTIVITY_ANALYZED` by about 60 seconds to consolidate events.

## Environment

Keep these values in `training-coach-agent/.env`; do not paste secrets into chat, logs, or this document:

| Variable | Purpose |
|---|---|
| `INTERVALS_WEBHOOK_SECRET` | Shared secret configured in Intervals.icu's app webhook settings; sent in the JSON body |
| `INTERVALS_OAUTH_CLIENT_ID` | Approved Intervals.icu OAuth app client ID |
| `INTERVALS_OAUTH_CLIENT_SECRET` | OAuth app secret used only for server-side code exchange |
| `INTERVALS_OAUTH_REDIRECT_URI` | Exact registered public callback, including any non-default external port; defaults to the callback above |
| `INTERVALS_WEBHOOK_ATHLETE_ID` | Athlete ID returned by OAuth; used to filter webhook events |
| `INTERVALS_ATHLETE_ID` | Personal API-key athlete ID used by the sync/polling client and webhook fallback |
| `INTERVALS_API_KEY` | Personal API key for the existing sync and activity writeback client |
| `SUPABASE_POOLER_DB_URI` or `SUPABASE_DB_URI` | Database connection used by the webhook receiver and coach |
| `TELEGRAM_BOT_TOKEN` | Bot token used by the notification worker |
| `TELEGRAM_ALLOWED_USER_IDS` | Must contain exactly one positive ID for the notification worker |
| `RESEND_API_KEY` | Resend API key used for weekly recap delivery |
| `WEEKLY_RECAP_EMAIL_FROM` | Verified Resend sender, for example `Training Coach <training@example.com>` |
| `WEEKLY_RECAP_EMAIL_TO` | Recipient address for the weekly recap |

The webhook body is an Intervals.icu envelope with a top-level `secret` and an `events` array. Do not send the secret in an Authorization header. The receiver accepts only `ACTIVITY_ANALYZED` events matching the configured webhook athlete and an activity ID.

## Database

The schema is in `sql/proactive_notifications.sql`. It creates:

- `activity_events`: unique event ledger, worker state, attempt count, summary, Telegram message metadata, and activity note.
- `pending_input`: one expiring note prompt per private Telegram chat.
- `weekly_recaps`: one idempotency and delivery-state row per Monday week start.

Apply the migration to a new Supabase database before enabling the worker, and rerun it on
existing databases to add the activity deletion flag and terminal `deleted` notification state.
The sync preserves deleted activity rows but excludes them from coach queries and aggregates;
only an activity-specific HTTP 404 after a usable bulk sync response confirms deletion. RPE
remains canonical in `training_metrics`; the event table is notification state, not a duplicate
activity metrics table.

## Deployment

The webhook-only receiver is `intervals-webhook.service`; it binds to `192.168.0.2:8010`. Its NGINX include is `deploy/intervals-webhook.conf`, deployed on Home Assistant at `/share/nginx_proxy/intervals-webhook.conf`. The existing NGINX add-on must have `customize.active: true` and include `nginx_proxy/*.conf`.

After updating the service unit or local configuration:

```bash
systemctl --user daemon-reload
systemctl --user restart intervals-webhook.service
systemctl --user is-active intervals-webhook.service
curl --fail http://192.168.0.2:8010/health
```

After changing the NGINX include, restart the Home Assistant NGINX add-on (`core_nginx_proxy`) and check the public host. The webhook virtual host returns 404 for all paths other than its exact webhook, OAuth start, and OAuth callback routes.

The coach API worker starts only when `TELEGRAM_BOT_TOKEN` and exactly one allowed Telegram user ID are configured. It shares the notification database schema but uses its own DB connection.

## Weekly Recap Email

Apply `sql/proactive_notifications.sql` and configure the three Resend environment variables.
Rerun the migration after deploying recap changes so its idempotent `ALTER TABLE` statements
add activity feel, average-HR, and sleep columns, plus the RLS-protected `daily_wellness` table.
The included `training-coach-weekly-recap.timer` calls the local API every Sunday at 21:00
Europe/Madrid. Enable it as a user unit with:

```bash
systemctl --user link "$PWD/training-coach-weekly-recap.service" "$PWD/training-coach-weekly-recap.timer"
systemctl --user daemon-reload
systemctl --user enable --now training-coach-weekly-recap.timer
```

The equivalent authenticated API request must contain that week's Monday as `week_start`,
for example:

```json
{"week_start":"2026-09-28"}
```

The API accepts the current week only on Sunday from 21:00 onward. It creates an HTML report
with an agent-written summary, per-type totals, a daily activity diary, recent load trends,
and next-week suggestions, plus a plain-text alternative. The sync fetches daily wellness
records from Intervals.icu (`id`, `weight`, `steps`, `restingHR`, `sleepSecs`, `sleepScore`,
`avgSleepingHR`, `sleepQuality`, `hrv`, `spO2`) into `daily_wellness`. Apply
`sql/suunto_wellness.sql` to existing installations before syncing the new fields.
The email shows sleep metrics per day and email-safe
daily charts; missing values display as unavailable. Run `python sync_pipeline.py --days 90`
to backfill recent activity and wellness records. The local embedding model is loaded only
when workout notes are waiting for embeddings. The week-start primary key
prevents concurrent or repeated sends; failed and abandoned claims can be retried. Resend
receives a stable idempotency key for the week to cover a crash after provider acceptance
but before the database records success.
The caller must be able to reach the coach API and send `Authorization: Bearer <COACH_API_KEY>`.
Schedule against `Europe/Madrid` or calculate the previous week using that timezone; do not
assume a fixed UTC offset across daylight-saving changes.

### Wellness sync diagnostics

The wellness sync logs the requested inclusive date range without payload values or credentials.
For each date it reports whether the API record is `missing`, `empty`, `partial`, or `populated`
and lists the mapped field names that were present. `weight_kg` is optional and does not make
an otherwise populated day empty. `synced_at` is updated on every valid upsert, while
`last_metric_change_at` is updated only when a non-null metric changes. Null API values preserve
existing database values.

## Event Lifecycle

1. The receiver validates the configured webhook secret with a constant-time comparison.
2. It ignores events for other athletes, unsupported event types, malformed activity IDs, and activities already marked deleted locally. IDs not yet synced can still be queued.
3. It inserts eligible activity IDs using `ON CONFLICT DO NOTHING` and commits before returning 200. A repeated ID is acknowledged as a duplicate.
4. The worker claims rows with `FOR UPDATE SKIP LOCKED`, preventing concurrent claims. It skips locally deleted activities. Rows left in `processing` for five minutes can be reclaimed after a crash only if fewer than eight claims have been made.
5. The worker reads activity metrics, sends a deterministic Telegram summary, and stores the message ID. It does not call an LLM for the automatic summary.
6. Workouts shorter than five minutes are marked done without a notification.
7. Delivery uses at-least-once semantics: if Telegram accepts a message but the database completion write fails, a retry can send a duplicate.

Failures retry with exponential delay capped at one hour, up to eight claims. A reported failure on the final attempt is `failed`; a crash during that attempt leaves it `processing`. Both need operator review rather than automatic reclaim; inspect `last_error` before manually requeueing.

## Telegram Feedback

- RPE buttons accept 1 through 10 and update the exact activity in Intervals.icu and `training_metrics`.
- After RPE is saved, the note button remains available.
- Choosing `Añadir nota` stores a pending activity for that private chat for 30 minutes. The next text message is saved to the activity event and posted to that exact Intervals.icu activity.
- Callback actions require the configured allowlisted Telegram ID and a private chat. Normal bot access retains its existing allowlist behavior.
- If local note storage succeeds but posting to Intervals.icu fails, the bot confirms local storage and reports the sync failure.

## Polling Fallback

Every 15 minutes, the API worker syncs the latest two days from Intervals.icu and discovers activities that are at least five minutes long, have no RPE, and have no event row. This does not require an Intervals.icu webhook or OAuth app. Webhook delivery is faster; polling protects against missed webhook delivery.

## Validation

Run the existing synthetic delivery and SQL lifecycle checks without any service:

```bash
python -m pytest -q test_activity_notification_delivery.py test_notification_lifecycle.py
```

### Opt-in isolated integration harness

The test-only `notification_test_harness.py` is not imported by the application.
It invokes the existing webhook app through an in-process ASGI client and the
existing worker against an owned ledger. Telegram is a fake bot; Resend uses an
HTTP mock transport, including the real sender's idempotency header. No listener
or test endpoint is added. Python socket connections, DNS and UDP sends are
blocked; psycopg2 connections inside the harness are restricted to its supplied
webhook ledger. Dotenv loading is disabled and provider settings are temporarily
replaced with synthetic values, then restored on exit.

Controls default **off** and belong only in the test command's environment,
never in `.env`, a deployed service or production configuration:

| Variable | Required value / purpose |
|---|---|
| `TRAINING_COACH_NOTIFICATION_TEST_MODE` | `1` explicitly enables isolated integration tests |
| `TRAINING_COACH_NOTIFICATION_TEST_DSN` | Optional disposable PostgreSQL DSN; without it only in-memory SQLite integration cases run |
| `TRAINING_COACH_NOTIFICATION_TEST_CONFIRMED` | `1` confirms that the supplied PostgreSQL database is disposable |

Live database, provider and service URL settings are rejected before test I/O.
Run in a clean environment without inherited Supabase/Intervals/Telegram/Resend/
coach connection URLs. Only `.invalid` fake provider/service hosts are permitted.
The PostgreSQL DSN must use `127.0.0.1`, `::1` or `localhost` (pinned to loopback)
and the exact database name `training_coach_notification_test`; service aliases,
connection options and non-loopback host addresses are rejected. A local
production database is **not** acceptable even if renamed to meet these checks.

In-memory validation:

```bash
TRAINING_COACH_NOTIFICATION_TEST_MODE=1 \
python -m pytest -q test_notification_integration.py
```

For PostgreSQL locking, concurrency, real commit/rollback, crash/restart and
cleanup checks, provision a new disposable local database/container first and
supply its DSN only to the test command:

```bash
TRAINING_COACH_NOTIFICATION_TEST_MODE=1 \
TRAINING_COACH_NOTIFICATION_TEST_CONFIRMED=1 \
TRAINING_COACH_NOTIFICATION_TEST_DSN='host=127.0.0.1 port=<isolated-port> dbname=training_coach_notification_test user=<test-user> password=<test-password>' \
python -m pytest -q test_notification_postgres.py test_notification_integration.py
```

Each PostgreSQL fixture creates a random private schema without `public` in its
search path, applies the existing notification migration there, and drops only
that owned schema in `finally`. Cleanup is checked after normal and interrupted
runs, including pending-input rows and connection closure. Stop and remove only
the disposable container you created after validation. SQLite uses an in-memory
database and a narrow SQL adapter; it is not evidence for PostgreSQL locking.

Coverage includes authenticated webhook ingestion and rollback, duplicate replay,
concurrent inserts and claims, persisted queued/processing/done/awaiting-feedback/
failed states, measured retry delays from 60 to 3600 seconds, eight-attempt
exhaustion, abandoned-connection recovery, deleted activity suppression,
startup discovery and one event per poll, and environment/network restoration.
Exhausted stale `processing` events remain for operator review, not automatic
requeue. Startup still discovers immediately and continues processing one event
on **every** poll; this is not a total backlog cap or a production reconciliation
policy.

The persistence-failure test deliberately demonstrates duplicate fake Telegram
sends after successful delivery followed by a failed completion write. Stable
Resend idempotency keys are verified, but real provider replay protection is not.
These tests do not establish public webhook routing, real email/Telegram receipt,
deployed source parity, or safe reconciliation of a live backlog. Those require
separate deployment/integration authorization and approved provider recipients;
never send synthetic events to production or restart deployed services to run
this harness.

## Troubleshooting

| Symptom | Check |
|---|---|
| OAuth start returns 503 | Confirm OAuth client ID is present in the service environment and restart the receiver |
| OAuth callback says state invalid | Start again from `/oauth/start`; state is single-use and expires after five minutes |
| OAuth callback returns 403 | Ensure the app grant includes `ACTIVITY:READ` |
| Webhook returns 401 | Compare the Intervals.icu app webhook secret with `INTERVALS_WEBHOOK_SECRET`; do not use a Bearer header |
| Webhook accepts but ignores all events | Compare the payload athlete ID with `INTERVALS_WEBHOOK_ATHLETE_ID`; check event type is `ACTIVITY_ANALYZED` |
| Webhook returns 503 on insert | Check Supabase connectivity and confirm the migration is applied |
| No Telegram notification | Check the API worker, Telegram allowlist, activity duration, existing RPE, queue status, and `last_error` |
| Webhook unavailable but polling works | Check HA NGINX DNS/TLS and the desktop listener at `192.168.0.2:8010` |

Useful local checks:

```bash
systemctl --user status intervals-webhook.service
systemctl --user status training-coach-api.service
systemctl --user status training-coach-telegram.service
curl --fail http://192.168.0.2:8010/health
```

Do not enable shell tracing (`set -x`) while handling credentials. Rotate any credential that has been exposed and update the corresponding local environment before restarting services.