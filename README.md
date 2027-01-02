# 🤖 Training Coach & Injury Prevention Agent

This project is an **Intelligent Endurance Training Agent** built using graph architectures (`LangGraph`) and vector databases (`Supabase + pgvector`). The system automatically synchronizes physiological metrics and training logs from **Intervals.icu**, computes text embeddings locally, generates personalized training plans, and lets you query your training data conversationally via a Telegram bot powered by OpenAI.

---

## 🏗️ System Architecture

```
Intervals.icu API
      │
      ▼
intervals-icu-client  ◄── shared package (github.com/eloyrgz/intervals-icu-client)
      │
      ├──► sync_pipeline.py  ──► Supabase (training_metrics + injury_logs + pgvector embeddings)
      │                                │
      │                                ▼
      │               agent_memory.py (DB access layer)
      │                                │
      │                      ┌─────────┴─────────┐
      │                      ▼                   ▼
      │               chat_agent.py        injury_agent.py
      │            (conversational Q&A)   (LangGraph risk eval)
      │                      │
      │          ┌───────────┼───────────┬───────────┐
      │          ▼           ▼           ▼           ▼
      │    coach_tools.py  plan_tools.py       ntc_tools.py
      │    (14 tools)      (5 tools)           (4 tools)
      │                      │                   │
      │                      ▼                   ▼
      │              plan_generator/       ntc_catalog/  (git submodule)
      │              (git submodule)       └── NTC workout catalog
      │              └── plan_engine, workout_library, etc.
      │
      └──► telegram_bot.py (Telegram interface)
```

---

## 📁 File Reference

| File | Purpose |
|---|---|
| `sync_pipeline.py` | ETL script — fetches activities from Intervals.icu, upserts metrics to Supabase, and computes embeddings for workout notes that need them |
| `agent_memory.py` | Supabase DB access layer — all SQL queries used by the agent (activities, metrics, summaries, vector search) |
| `coach_tools.py` | LangChain tool definitions exposed to the LLM — wraps `agent_memory.py` methods as callable tools |
| `chat_agent.py` | Conversational agent — orchestrates the LLM + tool call loop; also runnable as a CLI (`python chat_agent.py`) |
| `api.py` | FastAPI HTTP interface for the coach agent (`/health`, `/chat`, `/chat/reset`, `/sync`) with optional Bearer auth |
| `injury_agent.py` | LangGraph 3-node pipeline for structured injury risk evaluation (DataRetriever → RiskEvaluator → PrescriptionGenerator) |
| `telegram_bot.py` | Telegram bot interface — wraps `chat_agent.py` with per-user conversation history and commands `/injury`, `/sync`, `/reset` |
| `plan_tools.py` | Plan generation tools exposed to the LLM — wraps `plan_generator` submodule as callable agent tools |
| `plan_generator/` | Git submodule — [eighty-twenty-plan-generator](https://github.com/eloyrgz/eighty-twenty-plan-generator) for training plan creation, workout library management, and Intervals.icu plan export |
| `ntc_tools.py` | Nike Training Club workout tools exposed to the LLM — search, schedule, and suggest NTC workouts from the catalog |
| `ntc_catalog/` | Git submodule — [ntc-catalog](https://github.com/eloyrgz/ntc-catalog) Nike Training Club workout catalog extractor/data |
| `custom_components/` | Optional Home Assistant custom integration — see [docs/HA_INTEGRATION.md](docs/HA_INTEGRATION.md) |
| *(external)* | [intervals-icu-client](https://github.com/eloyrgz/intervals-icu-client) — shared Intervals.icu API client used by sync_pipeline, coach_tools, and plan_tools |


---

## 📋 Prerequisites

* **OS:** Linux (Ubuntu/Debian/Fedora) with IPv4 network capabilities (or a configured connection pooler to bypass IPv6 translations).
* **Database:** A **Supabase** instance with the `pgvector` extension enabled.
* **Python:** Version 3.10 or higher (virtual environment recommended).

---

## ⚙️ Installation

```bash
git clone --recurse-submodules <repo-url>
cd training-coach-agent
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

> **Note:** The `plan_generator/` and `ntc_catalog/` directories are git submodules pointing to
> [eighty-twenty-plan-generator](https://github.com/eloyrgz/eighty-twenty-plan-generator) and
> [ntc-catalog](https://github.com/eloyrgz/ntc-catalog) respectively.
> If you cloned without `--recurse-submodules`, run:
> ```bash
> git submodule update --init --recursive
> ```

---

## ⚙️ Environment Variables Config (`.env`)

Create a `.env` file in the root directory of your project using the following layout (ensure it is clean of duplicate physical quotation marks or trailing spaces):

```env
# --- INTERVALS.ICU CONFIG ---
# Athlete ID (Include the 'i' prefix if required by your API_KEY authorization type)
INTERVALS_ATHLETE_ID=i87571
INTERVALS_API_KEY=your_25_character_api_key
# Optional: webhook/OAuth athlete ID if it differs from the personal API-key ID
INTERVALS_WEBHOOK_ATHLETE_ID=2049151
INTERVALS_OAUTH_CLIENT_ID=your_approved_app_client_id
INTERVALS_OAUTH_CLIENT_SECRET=your_approved_app_client_secret

# --- SUPABASE DATABASE CONFIG ---
# Use the Pooler host (IPv4) if your local ISP network has strict IPv6 routing constraints
SUPABASE_DB_URI=postgresql://postgres.xxxx:password@aws-0-eu-west-1.pooler.supabase.com:6543/postgres
SUPABASE_POOLER_DB_URI=postgresql://postgres.xxxx:password@aws-0-eu-west-1.pooler.supabase.com:6543/postgres

# --- OPENAI API CONFIG ---
OPENAI_API_KEY=sk-proj-your_openai_api_key
OPENAI_MODEL=gpt-4o-mini

# --- FASTAPI CONFIG ---
# Optional shared secret for Authorization: Bearer <COACH_API_KEY>
COACH_API_KEY=your_long_random_secret
# Secret shown/configured for the Intervals.icu app webhook (not a locally generated value)
INTERVALS_WEBHOOK_SECRET=your_intervals_app_webhook_secret

# --- WEEKLY RECAP AND ACTIVITY EMAIL CONFIG ---
RESEND_API_KEY=re_your_resend_api_key
WEEKLY_RECAP_EMAIL_FROM=Training Coach <training@example.com>
WEEKLY_RECAP_EMAIL_TO=you@example.com

# Optional: baseline medical history used by injury_agent.py CLI
# (previous injuries, surgeries, relevant conditions)
ATHLETE_MEDICAL_HISTORY="Neuroma pie derecho en 2024, recaídas con aumento brusco de carga"

# --- TELEGRAM BOT CONFIG ---
TELEGRAM_BOT_TOKEN=your_bot_token_from_botfather
# Comma-separated Telegram user IDs allowed to use the bot and approve schedule proposals
# Schedule approval is disabled when unset; empty still allows ordinary bot chat
TELEGRAM_ALLOWED_USER_IDS=123456789

# --- OPTIONAL OPERATIONAL DIAGNOSTICS THRESHOLDS ---
# These are read-only freshness thresholds for /diagnostics and the MCP tool.
# They do not make live Intervals.icu account calls.
OPERATIONAL_ACTIVITY_DELAY_HOURS=36
OPERATIONAL_WELLNESS_DELAY_HOURS=36
OPERATIONAL_NOTIFICATION_FAILED_THRESHOLD=2
OPERATIONAL_STALE_PROCESSING_MINUTES=10

# --- PLAN GENERATOR CONFIG ---
# SQL schema for plan generator tables (default: plan_gen)
PLAN_GEN_SCHEMA=plan_gen

# Intervals.icu library folder: used for imports and required for individual running workouts
INTERVALS_WORKOUT_FOLDER_ID=897374

# Optional private embedding endpoint; leave unset to use literal note search
NOTE_EMBEDDING_URL=https://your-private-fedora-host/embed
# Same immutable model revision must be served to both search and the worker
NOTE_EMBEDDING_MODEL=sentence-transformers/all-MiniLM-L6-v2@<40-character-commit>
```

When the Resend settings are configured, each qualifying new activity is also
emailed with the subject `TRAINING_COACH_NEW_ACTIVITY`. Set the recipient to
the inbox monitored by the ChatGPT task. The message includes the activity ID
and its deterministic summary; Telegram feedback notifications remain available
independently. Activities already processed before email was configured are not
sent retroactively. Activities shorter than five minutes do not generate
notifications.

### Query Wellness Data

`query_wellness` in `coach_tools.py` queries Supabase's `daily_wellness`
without LLM calls or interpretation. Required dates `start_date` and `end_date`
use `YYYY-MM-DD` and are inclusive. Optional `metrics` selects a non-empty
list from `weight_kg`, `steps`, `resting_hr`, `sleep_seconds`, `sleep_score`,
`avg_sleep_hr`, `sleep_quality`, `hrv`, and `spo2` (all by default). `group_by` is `day` (default), `week`
(Monday start), or `month`.

The result includes original daily `records`, metric `units`, an overall
`summary`, and `groups` keyed by `period_start`. Each metric has `avg`, `min`,
`max`, and `days_with_data`; nulls are excluded and zeros are counted.
Empty metrics have null statistics and zero days. Periods without records
are omitted, and partial weeks/months include only the requested dates.
Invalid inputs return an error; database failures propagate rather than
appearing as empty data. The calling model can combine this data with
training tools for recovery comparisons.
The same `query_wellness` tool is available to stdio MCP clients via `mcp_server.py`.

### Note search and optional embeddings

The MCP `search_notes` tool accepts a required query and optional inclusive
`start_date`/`end_date`, `note_type`, exact `activity_id`, and `limit` (1–100).
It returns original text, date, activity reference where available, source,
mode and coverage limitations. Sources are `injury_logs` (including chat,
medical and synced workout notes) and exact-activity `activity_events.note`.
These can contain duplicates. Text mode uses a case-insensitive **literal
substring**, not synonyms or accent folding. It works without the embedding
index or Fedora, provided Supabase and the existing activity-event schema are
available. Database errors are reported, not converted into empty results.
Telegram and API sync, chat note saving, and medical-history saving do not
load an embedding model. The standalone sync CLI retains its existing local
embedding behavior; do not run it on the Pi if the ML stack is unavailable.

Activity sync retains `developer_text` as `workout_note`, falling back to
`description` when it is absent; when both are supplied, it also stores the
original description as `workout_description`. An edited stored note clears
its old legacy vector. Missing or empty upstream fields do not delete stored
notes, so removed upstream text and older pre-existing duplicates can remain
visible and must be reviewed separately. Exact-activity feedback remains in
`activity_events`; it is not overwritten by sync. New chat notes posted to an
Intervals.icu activity record that exact activity ID locally; older chat notes
without a stored reference cannot be reliably associated retroactively.

Semantic mode is **opt-in** and requires a separately deployed compatible
embedding service and the optional `sql/note_embeddings.sql` schema. Neither
is deployed by this change. Review the migration, permissions and existing
schema before applying it to a staging database. The new table enables RLS
and grants nothing to PUBLIC; restrict all grants and service access further
as appropriate. It does not import, alter or trust old vectors. Configure
`NOTE_EMBEDDING_MODEL` with an immutable 40-hex revision of the already
supported `sentence-transformers/all-MiniLM-L6-v2` on both worker and MCP.
Changing revisions creates a separate index and requires reprocessing; do not
assume existing vectors are compatible. No model or service is installed here.

The endpoint is a private POST URL that accepts
`{"text":"...","model":"sentence-transformers/all-MiniLM-L6-v2@<revision>"}`
and returns `{"model":"<same model and revision>","embedding":[...]}`
with 384 finite numbers that are not all zero. HTTPS is required except for
loopback HTTP. Protect the endpoint with private networking and authenticated
TLS/reverse-proxy controls; never expose note text publicly. Configure both
ends with the same model revision and ensure the service genuinely uses it:
the returned model label is not a cryptographic attestation. Requests have a
4.5-second overall caller deadline and 1-second connect/3-second read
timeouts; one stuck request at most remains in flight. If the service or
index is unavailable or incompatible, MCP falls back to text mode. No request
starts a machine or loads a model on the Pi.

With an isolated test database and a compatible already-running private service,
inspect coverage and explicitly process one bounded batch:

```bash
python note_search.py audit
python note_search.py process --batch-size 100
```

`audit` is read-only and reports legacy vector counts (their model and
freshness are unknown), plus missing/stale/current entries for the configured
revision and orphaned entries when the index is installed. The index stores
a text snapshot and can retain it after a source is deleted; review retention
and access controls before deployment. `process` is a one-shot operation that
**writes embeddings**; repeat it until no rows are selected, or schedule it
on Fedora only after reviewing the deployment. It retries pending or edited
notes on subsequent runs, commits each successful item, and checks the source
text before writing. Search also requires the stored snapshot to match the
current text, so edited notes are excluded until reprocessed. A failed item
stops that run visibly; retry after fixing the service. No live audit, backfill,
model-quality evaluation, automatic periodic worker, Wake-on-LAN, Home
Assistant startup flow, or MCP dashboard integration is performed here.
Semantic results omit pending/legacy notes and report that limitation; test
Spanish recall, latency and coverage on representative consented data before
relying on them.

### Sports Goals

Apply `sql/sports_goals.sql` manually to the coach Postgres database before using
the goal tools; it creates RLS-enabled tables and does not change existing data.
Ask the coach to create, edit, list or close a sports goal. Goals can be
competitive or non-competitive, have `principal` or `secondary` priority, and
need neither a target date nor a plan. Optional numeric targets use named
values and units, for example `{"distance": {"value": 42, "unit": "km"}}`.
Titles are unique case-insensitively for the same date (including no date);
closed goals retain their identity. Editing replaces the target-metrics object;
dates and notes can be cleared.

Use the activity ID returned by `query_activities` or plan ID from `list_plans`
to explicitly link a goal; links can also be removed and repeated links do not
duplicate records. These operations only change coach database goal records,
not the Intervals.icu account or calendar. Progress displays linked, locally
synced activities and plans, including missing/deleted references, and reports
data gaps. It does not infer plan adherence, goal completion, readiness,
predictions or unavailable metrics. Same-date goals are flagged as *possible*
conflicts, not proven schedule conflicts. The coach considers stored goals
when discussing training, without assuming availability or requiring a plan.

### Schedule a Running Library Workout

Ask the coach, for example: "Find a foundation run under 45 minutes" or
"Programa RF5 para el martes". The coach searches Supabase's
`plan_gen.workout_library` (or `PLAN_GEN_SCHEMA`) and matches workout names/codes
to running workouts in `INTERVALS_WORKOUT_FOLDER_ID`.

To inspect a workout's intervals before scheduling, pass the search result's
`intervals_workout_id` to `get_running_workout_details`. It retrieves the
Intervals.icu workout document, preserving nested steps and targets. Missing
targets and unavailable structures are marked explicitly. Duration fields are
in seconds; fixed-step totals are omitted when they cannot be calculated and
disagreements between available totals are flagged.

For MCP clients, run `python mcp_server.py` using stdio transport. The local
server exposes `search_running_workouts`, `get_running_workout_details`,
`query_wellness`, `search_notes`, `compare_longitudinal_performance`, and
`get_operational_diagnostics`; it
uses the same database, Intervals.icu credentials and folder configuration as
the coach.

### Operational Diagnostics

The read-only `get_operational_diagnostics` MCP tool and `GET /diagnostics`
endpoint report local activity, wellness, notification queue, weekly recap,
and webhook ledger state. They do not call Intervals.icu or send notifications.
The view distinguishes upstream delay, absent normal activity, technical
failure, and missing optional wellness fields. A notification/recap result
reported by the local ledger is marked as sent or provider-send confirmed;
that is not presented as proof of end-user delivery.

Thresholds are configurable with `OPERATIONAL_ACTIVITY_DELAY_HOURS`,
`OPERATIONAL_WELLNESS_DELAY_HOURS`, `OPERATIONAL_NOTIFICATION_FAILED_THRESHOLD`,
and `OPERATIONAL_STALE_PROCESSING_MINUTES`. Repeated incidents are deduplicated
in the alert reconciliation helper, and recovery produces a separate
recovered state. Raw database errors and provider response text are bounded and
secret-redacted before they can be displayed.

Automated verification uses synthetic snapshots and fake channels only:
`pytest -q test_operational_diagnostics.py test_activity_notification_delivery.py`.

After the workout and date are clear, it schedules just that workout in
Intervals.icu with the library's structured steps, duration and description.
Missing or ambiguous matches are not scheduled. Repeating the same workout/date
updates the same calendar entry rather than adding a duplicate.

### Compare Planned and Recorded Workouts

`compare_planned_vs_actual(target_date)` retains the `date`, `planned`,
`actual`, and applicable `delta` summaries and adds `step_comparison`. It
selects an activity only when exactly one recorded activity matches the
single planned workout's type; otherwise it reports the ambiguity instead of
guessing or producing a delta for the wrong activity.

For a structured `workout_doc`, nested repeats are expanded in order. The
heuristic alignment uses duration and, when available, heart-rate zone
boundaries and interval-average heart rate, not Intervals.icu's `WORK` label.
It can assign consecutive intervals to one step. Each step reports the
expected and actual duration in seconds, original objective, observed metric,
zero-based `segment_indices` and their original `segments`, `match_status`
(`matched`, `missing`, or `ambiguous`), alternative indices (null means a possible missing
step), and evaluation uncertainty. `extra_segments` contains unassigned
intervals with their own `extra` or `ambiguous` status. An alignment is an
estimate, not proof of compliance; no pass/fail threshold is assumed.

Heart-rate zone boundaries come from the activity's `icu_hr_zones` upper
limits; the first zone starts at 0 bpm. Boundaries are lower-inclusive and
upper-exclusive. Time in zone is calculated only from indexed heart-rate
streams with at least 90% duration coverage from sample gaps no greater than
five seconds; interval averages alone cannot establish time in zone. A
pace objective reports observed speed in m/s, and a power objective reports
watts when available. Missing structures, unsupported targets, missing zone
boundaries, incomplete streams, and upstream errors remain explicit rather
than being treated as success.

### Adaptive Training-Plan Review

For weekly or ad-hoc plan reviews, `review_training_schedule` gathers the
Intervals.icu calendar, recorded activities (including RPE and feel), weekly
load trends, the 14 days before the review start through its end for
sleep/recovery history, and relevant dated training notes.
It defaults to seven days from today and accepts date ranges up to 14 days.
Availability, goals, and sport preferences can be passed separately when the
athlete states them; a saved proposal retains these exact inputs for its
approval preview. Missing context and empty data sources are called out rather
than filled with assumptions.

Same-day sessions are not automatically paired when there is more than one
planned or recorded session. A unique same-sport daily pair is only a
candidate; use `compare_planned_vs_actual` for step-level comparison when
useful. Semantic training-note results are relevant matches, not a complete
log.

An adaptive review may save an immutable, exact-change proposal for up to 14
future days. The proposal includes the athlete-stated availability, goals and
sport preferences, a preview, and the observed history/data gaps. Increased
training is blocked when recent activity/RPE/feel, load, recovery or note data
is incomplete, or when discomfort is reported. Only a user on
`TELEGRAM_ALLOWED_USER_IDS`, approving the exact preview in their private
Telegram chat, can apply it; the model has no approval or apply tool. Apply
re-fetches the calendar, rejects stale changes and any target that is now
today, past or completed, then updates existing events by exact event ID and
creates new events with deterministic external IDs. It verifies the resulting
calendar before marking the proposal applied. Retries use the same approved
proposal; failed or unverifiable multi-event writes remain visibly
`partial_failure` rather than being reported as successful. This is not a
transaction across Intervals.icu events.

Apply `sql/adaptive_training_proposals.sql` before enabling proposals. Set
`TELEGRAM_ALLOWED_USER_IDS` to a comma-separated list of authorized numeric
Telegram user IDs; schedule approval stays disabled when this list is empty.

---

## 🚀 Running the Services

### Initial database backfill (run once)

```bash
source .venv/bin/activate
python sync_pipeline.py --days 3650
```

### Manual on-demand sync (incremental)

```bash
python sync_pipeline.py --days 7
```

### CLI conversational agent (no Telegram)

```bash
python chat_agent.py
```

### FastAPI server

```bash
uvicorn api:app --host 0.0.0.0 --port 8000
```

OpenAPI docs:

- Swagger UI: `http://localhost:8000/docs`
- ReDoc: `http://localhost:8000/redoc`

Main endpoints:

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Health check (`{"status": "ok"}`) |
| `GET` | `/ntc/workout/{workout_id}` | Local/API handoff page with buttons for Android (diagnostics) |
| `POST` | `/chat` | Sends a coach message and returns reply + `conversation_id` |
| `POST` | `/chat/reset` | Clears in-memory history for a `conversation_id` |
| `POST` | `/sync` | Runs Intervals.icu → Supabase sync for the last `N` days |
| `POST` | `/weekly-recap` | Generates and emails the Monday-Sunday recap |

Scheduled NTC workout descriptions link to the static handoff page at
`https://eloyrgz.github.io/personal-agent/ntc.html?id={workout_id}`. GitHub Pages
serves `docs/ntc.html`; it displays buttons for the verified Android intent link
and the native Nike app link. This page works directly on the phone and does not
depend on the agent server being online.

Example request:

```bash
curl -X POST http://localhost:8000/chat \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $COACH_API_KEY" \
  -d '{"message":"How hard should I train today?","conversation_id":"demo"}'
```

Sync example:

```bash
curl -X POST http://localhost:8000/sync \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $COACH_API_KEY" \
  -d '{"days":7}'
```

Weekly recap example (call Sunday from 21:00 Madrid time with that Monday):

```bash
curl --fail -X POST http://localhost:8000/weekly-recap \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $COACH_API_KEY" \
  -d '{"week_start":"2026-09-28"}'
```

Configure the Resend sender and set all three recap email variables above. Apply or rerun
`sql/proactive_notifications.sql`; its idempotent `ALTER TABLE` statements add feel, HR,
calories, activity deletion state, notification deletion status, and sleep columns and create
the RLS-protected daily wellness table. The endpoint accepts the current Monday-start week only on Sunday from 21:00
Europe/Madrid. Duplicate or concurrent requests do not send another email. The included
systemd user timer runs every Sunday at 21:00 Europe/Madrid. Install and enable it with:

```bash
systemctl --user link "$PWD/training-coach-weekly-recap.service" "$PWD/training-coach-weekly-recap.timer"
systemctl --user daemon-reload
systemctl --user enable --now training-coach-weekly-recap.timer
```

The email contains an agent-written opening and trend/suggestion sections, a compact
Intervals.icu-style weekly totals strip, a daily workout diary, sleep metrics, and email-safe
daily charts. The strip shows duration, load, ramp, fitness, fatigue, form, calories, elevation,
and a column for each activity type. The sync reads
`weight`, `steps`, `restingHR`, `sleepSecs`, `sleepScore`, `avgSleepingHR`, `sleepQuality`,
`hrv`, and `spO2` from Intervals.icu's
daily wellness endpoint. Run `python sync_pipeline.py --days 90` after applying the migration
to backfill wellness history and calories for recent activities. Feel, average heart rate, and
calories are populated for activities synced after the migration. The one-shot runner calls the local API with the current week's Monday
as `week_start` at the Sunday cutoff.

Existing installations must apply `sql/suunto_wellness.sql` before deploying this version;
new installations can use the updated `sql/proactive_notifications.sql`. Both migrations
add nullable columns without changing existing wellness values. Intervals.icu's
[public API schema](https://intervals.icu/api/v1/docs) defines `sleepQuality` as an
integer and `hrv` and `spO2` as numbers. Sleep quality is an Intervals.icu level;
[Suunto's integration](https://forum.intervals.icu/t/suunto-wellness-data-now-integrated/91204)
maps it from sleep score. `hrv` is intended as rMSSD in milliseconds (not `hrvSDNN`);
`spO2` is percent. Values are passed through, not inferred or converted, and availability
depends on the source device and configuration. Intervals.icu permits other HRV inputs,
so a field's actual meaning also depends on its source. Its schema does not specify
whether unavailable values are omitted or null; the sync handles both as unavailable.
On resync they preserve existing values, while explicit zero updates them.

To backfill wellness only after applying the migration, call the existing date-keyed
upsert for the desired inclusive range (this makes live API and database calls):

```python
from datetime import date
from sync_pipeline import build_pipeline_from_env

pipeline = build_pipeline_from_env(generate_embeddings=False)
try:
    pipeline.sync_daily_wellness(date(2026, 1, 1), date(2026, 1, 31))
finally:
    pipeline.close()
```

Repeating a range does not duplicate days, and absent measurements do not erase stored
values. History can only be imported if Intervals.icu has it; a device may not report HRV.

Activity sync updates existing rows by activity ID. Omitted or null metrics leave stored
values unchanged; zero is stored as a value. The first non-null alias is used for metrics
with multiple API names. A supplied null activity name clears the name, as before. Form
is recomputed when either fitness or fatigue is supplied and both values are available.
Null metrics cannot clear stored values without a distinct upstream clearing signal. Run
a sync over the desired historical range to refresh edited activities.

#### Private feature migrations

The metrics, adaptive proposals, sports equipment, sports goals, and optional note
embedding migration scripts each run in a transaction. They enable RLS on their
private tables and revoke table, column, and owned-sequence privileges from
`PUBLIC`, `anon`, and `authenticated` (when those roles exist), including inherited
default grants. They fail rather than commit if a client role still has effective
access through another role. Rerunning them removes any such client grants again;
these scripts do not set up client-facing policies or alter global default privileges.

Run each migration as the owner of its existing tables and sequences, or a role
permitted to alter them and revoke their grants. The application database role must
own the objects, bypass RLS, or otherwise have separately configured RLS policies and
table/sequence privileges. Check that access before deployment; migration scripts
do not grant application roles access. Do not wrap these scripts inside another
transaction: each script controls its own transaction boundary.

For the optional PostgreSQL integration test, use a **dedicated disposable local
cluster** with pgvector and a database named `training_coach_acl_test`; the test
creates cluster roles and tables. Set `TRAINING_COACH_DISPOSABLE_POSTGRES_DSN`
to its localhost connection string and `TRAINING_COACH_DISPOSABLE_POSTGRES_CONFIRMED=1`,
then run `pytest -q test_private_migrations_postgres.py`. Never point this test at
a shared or production server.

#### Historical activity metrics

Apply `sql/activity_coaching_metrics.sql` before deploying the expanded sync. Existing
nullable activity columns store `device_name`, elapsed time (seconds), elevation loss
(meters), average speed (meters/second), and max HR (beats/minute). The joined
`activity_coaching_metrics` table stores nullable power, cadence, stride, intensity, TRIMP,
60-second HR recovery, LTHR (bpm), reported activity source and power-meter name, along with
zone boundaries, metric version, source-field provenance and quality flags.

Mappings are restricted to fields in the public
[Intervals.icu Activity API schema](https://intervals.icu/api/v1/docs). The source
field names are `icu_average_watts`, `icu_weighted_avg_watts`, `average_cadence`,
`average_stride`, `icu_intensity`, `trimp`, `icu_hrr`, `lthr`, `source`, `power_meter`,
`has_heartrate`, `device_watts`, and the documented HR/pace/power zone fields. Values
available directly from bulk activity summaries are stored without fetching streams.
The existing `activity_analysis.py` semantics are retained: cadence is normalized to
steps/minute for supported foot sports and revolutions/minute for supported cycling sports;
stride is used only for supported foot sports; HR recovery is exposed in bpm. HR source and
sensor reliability remain unknown because the API does not identify the HR sensor. Power
zone boundaries are retained when present, but power-zone durations are not inferred from
the generic zone-time field. HR/pace/power boundaries are stored as returned, not replaced
with current athlete zones. Missing and null values remain unknown; summary backfills do not
overwrite previously saved detail-derived zones or quality metadata.

`backfill_activity_coaching_metrics(start_date, end_date)` refreshes summary fields for
existing non-deleted activities. It is idempotent, does not fetch streams, and does not
reconcile deletions. Pass `include_detail=True` only when full activity details are needed;
this still does not download streams. Run it only with a staging/test database; no
historical backfill is performed by this change.

```python
from datetime import date
from sync_pipeline import build_pipeline_from_env

pipeline = build_pipeline_from_env(generate_embeddings=False)
try:
    pipeline.backfill_activity_coaching_metrics(date(2024, 1, 1), date(2024, 12, 31))
finally:
    pipeline.close()
```

HR drift and aerobic decoupling remain on-demand stream analyses; intervals and variable
terrain can make those comparisons misleading. Raw streams and original activity files
remain in Intervals.icu and are fetched only by detailed analysis. Do not run a historical
sync against production as part of this change.

#### Longitudinal performance report

`compare_longitudinal_performance` is available to the chat agent and stdio MCP
clients. Pass `start_a`, `end_a`, `start_b`, `end_b` as inclusive `YYYY-MM-DD`
dates and `activity_type` as `Run`, `TrailRun`, `Ride`, or `MountainBikeRide`.
Periods must not overlap and may each cover at most 366 days. B is compared with A.
All non-deleted stored activities for that sport and each period are considered.
The report lists each included or excluded activity, reasons, sample size, matched
pairs, units and observed changes. It matches each session at most once using
duration (within 20% of the longer session), average HR (5 bpm), and elevation
gain per km (10 m/km); these are heuristic candidate matches, not proof of
equivalent workouts. Names suggesting intervals are excluded, but other interval
workouts cannot be reliably identified from the stored summaries.

HR sensor source and reliability are unknown, even when a recording device is
known. Route, actual surface, gradient profile, conditions, and workout type
are not established by sport or elevation gain. Speed/HR is only a rough
descriptive proxy; the report cannot establish improved fitness or causation.
Stored historical summaries do not support cadence, HR at comparable external
effort, or longitudinal HR drift/decoupling. Individual stream-based analysis
remains separate; this report makes no live Intervals.icu requests or writes.

#### Wellness sync diagnostics

Apply `sql/proactive_notifications.sql` on existing databases before running the updated sync.
The worker logs the requested inclusive date range and, for each date, `missing` (no dated
response record), `empty` (no mapped fields), `partial` (some mapped fields), or `populated`
(all five non-weight fields present). Weight is optional; a weight-only day is partial.
`present_fields` lists mapped field names, never values. Zero is present; null or absent
fields do not overwrite stored values.

For each returned date, `metrics=changed` means the stored metric values changed, including
the first non-null values in a new row; an empty new row is unchanged. The summary separates
returned/upserted, changed, unchanged, and invalid records. `synced_at` is the latest
successful attempt for a returned date, not proof that data changed; a missing date does not
update it. `last_metric_change_at` advances only when stored metrics change and remains null
for empty new rows and pre-existing rows until their next change. Historical change times
cannot be reconstructed from `synced_at`.

To investigate delays, compare the requested range and per-date categories across runs: a
missing or empty response points to upstream availability or the requested dates; a partial
response identifies absent mapped fields, which may be optional or not yet available. Compare
the API's documented field names with `present_fields` to investigate mapping without logging
payloads. If a populated response is unchanged, the values may already be stored; if an
expected change is not reflected, investigate database writes and migration state. Per-date
results are logged only after the transaction commits. These signals do not establish the
cause of the December 2026 delay, whose upstream responses were not captured.

Activity sync reconciles omissions only after a non-empty bulk response and a successful
per-ID lookup returning HTTP 404. Confirmed deletions are soft-deleted, excluded from activity
and aggregate queries, and their pending notification state is closed. Later upserts reactivate
restored activities; empty or failed responses do not delete local records.

#### Sports equipment and feedback

Apply `sql/sports_equipment.sql` before deploying the updated sync or equipment tools. Activity
sync stores Intervals.icu's `gear.id` when present; omitted, null, or malformed gear values do not
erase a previously saved ID. Intervals may assign default gear, so this is an upstream association,
not proof that the item was used. The [Intervals.icu developer confirms that activity responses
may contain only the gear ID](https://forum.intervals.icu/t/api-access-to-intervals-icu/609/491).
The local catalog can link an item to an explicitly identified Intervals gear ID; it does not
fetch or modify the upstream catalog. To populate historical IDs, run the normal activity sync
for the desired date range after the migration, when authorized.

In conversation, create individual items or shoe pairs with a name, optional model and intended
use, and optionally the known Intervals gear ID. List them and compare them by asking the coach;
mark items active or retired without deleting history. Identify the exact activity before assigning
or correcting its item. A local correction takes precedence over the imported association and
survives subsequent syncs; it never changes Intervals. One local item is tracked per activity.
Items can also be updated to add a known upstream ID. A user can explicitly mark an activity's
equipment unknown; this overrides the imported association without deleting it. Unmatched or
missing IDs remain unknown.

Record only user-supplied activity feedback: discomfort from 0 to 10, location, context, terrain,
and intensity. Zero is an explicit report of no discomfort; missing is unknown. Partial updates
retain previously recorded fields and never replace existing notes. Reports include linked notes,
activity details, assignment source, totals and observation counts, plus breakdowns by terrain,
duration and reported intensity. Totals cover only synced, assigned, non-deleted activities and
may omit earlier use or missing distances and times. Comparisons are descriptive, often have small
or uneven samples, and can be affected by training load, terrain, intensity, existing symptoms
and other confounders; they do not establish causation or diagnose injuries.

Run `python -m pytest -q test_sports_equipment.py test_wellness_sync.py` for offline regression
coverage of sync updates, manual correction, preserved notes, missing values and feedback.

Proactive notification architecture, OAuth setup, deployment, event lifecycle, feedback behavior, and troubleshooting are documented in [docs/PROACTIVE_NOTIFICATIONS.md](docs/PROACTIVE_NOTIFICATIONS.md). Apply `sql/proactive_notifications.sql` before using notifications on a new database.

Notification integration validation is opt-in and isolated: `TRAINING_COACH_NOTIFICATION_TEST_MODE=1`
enables the in-memory/fake-provider harness. PostgreSQL tests additionally require
`TRAINING_COACH_NOTIFICATION_TEST_CONFIRMED=1` and `TRAINING_COACH_NOTIFICATION_TEST_DSN`
pointing to a disposable loopback database named `training_coach_notification_test`.
These controls default off; do not put them in `.env` or deployed service configuration.
Live database/provider/service URLs are rejected. See the
[isolated validation instructions](docs/PROACTIVE_NOTIFICATIONS.md#opt-in-isolated-integration-harness).

### CLI injury-risk assessment

```bash
python injury_agent.py
```

Or pass the symptom query directly:

```bash
python injury_agent.py "Dolor 6/10 en antepié, inflamación, peor al correr más de 30 min"
```

Include one-off medical history in the same command:

```bash
python injury_agent.py --history "Neuroma en pie derecho en 2024" "Dolor 6/10 en antepié hoy"
```

### Plan Generator (CLI)

The plan generator is available as a submodule CLI and also exposed to the conversational agent as tools.

```bash
# Initialize plan generator schema
python -m plan_generator.plan_generator.cli init-db

# Import workout library
python -m plan_generator.plan_generator.cli import-workouts --zip plan_generator/data/workouts_from_levels.zip

# Import workouts from Intervals.icu library
python -m plan_generator.plan_generator.cli import-workouts-from-intervals --folder-id 897374

# Generate a plan (CLI)
python -m plan_generator.plan_generator.cli generate-plan --blueprint 4 --label "My Ultra 50K" --hours 7.0

# Show summary
python -m plan_generator.plan_generator.cli summary
```

The conversational agent can also generate and manage plans via natural language. It acts as a plan assistant, guiding you through the configuration step by step:

| Example message | What happens |
|---|---|
| "quiero crear un plan de entrenamiento" | Starts the plan assistant: fetches your CTL, shows blueprints, asks preferences |
| "genera un plan rápido de 7 horas semanales" | Quick plan with defaults, only confirms essentials |
| "mis planes" / "planes generados" | Lists existing generated plans |
| "resumen del plan" / "detalle del plan 13" | Week-by-week summary of a plan |
| "sube el plan a Intervals" | Pushes the plan to your Intervals.icu calendar |
| "borra el último plan" / "elimina el plan 13" | Deletes the plan from DB and Intervals.icu calendar |

---

## 🔧 Systemd Services (Linux)

A user-level systemd service manages the long-running bot process. The service file lives in `~/.config/systemd/user/`.

### Installed services

| Service | File | Description |
|---|---|---|
| `training-coach-telegram.service` | `~/.config/systemd/user/training-coach-telegram.service` | Telegram bot (`telegram_bot.py`) — runs permanently, auto-restarts on crash |

### Common commands

```bash
# Check status
systemctl --user status training-coach-telegram.service

# Restart after code changes
systemctl --user restart training-coach-telegram.service

# Stop / Start
systemctl --user stop training-coach-telegram.service
systemctl --user start training-coach-telegram.service

# Enable auto-start on login
systemctl --user enable training-coach-telegram.service

# Follow live logs
journalctl --user -u training-coach-telegram.service -f

# Last 50 log lines
journalctl --user -u training-coach-telegram.service -n 50 --no-pager
```

### Telegram bot commands

Once the bot is running, the following commands are available in the Telegram chat:

| Command | Description |
|---|---|
| `/start` | Initialises the bot and shows help |
| `/medhist set <texto>` | Saves medical/injury background used by `/injury` |
| `/medhist show` | Shows current saved medical history |
| `/medhist clear` | Clears saved medical history |
| `/injury <texto>` | Runs injury-risk assessment from symptoms + context |
| `/sync` | Syncs the last 1 day from Intervals.icu into the database |
| `/sync <N>` | Syncs the last N days (e.g. `/sync 7`) |
| `/reset` | Clears the current conversation history |

### Conversation history limits

- Telegram bot (`telegram_bot.py`): keeps per-user in-memory conversation history capped at the last 10 turns (10 user messages + 10 bot replies). Use `/reset` to clear it.
- CLI chat (`chat_agent.py`): keeps in-memory conversation history for the whole process without an explicit turn cap.
- In both modes, history is not persisted across process restarts.

### Proactive activity feedback groundwork

Apply `sql/proactive_notifications.sql` to the Supabase database before using the activity notification ledger. RPE feedback callbacks require `TELEGRAM_ALLOWED_USER_IDS` to contain the permitted user ID and are accepted only in that user's private chat. The webhook-only service is `intervals-webhook.service`; its Home Assistant NGINX server block is `deploy/intervals-webhook.conf`.
