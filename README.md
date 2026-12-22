# OSS Economic Calendar

A free, open-source economic calendar — starting with Australian indicators.
No subscriptions, no paywalls: everything the commercial calendars offer, MIT licensed.

Each release records the three data points that matter:

| Actual result | Previous value | Consensus forecast |
| --- | --- | --- |

A planned **daily email digest** will summarise yesterday's results, so nothing slips past you.

## Status

🚧 **Active development.** The calendar UI, CSV import workflow, publisher result
collectors, and Fly.io production deployment are implemented. The daily email
digest is not built yet — it is the next milestone in the [roadmap](#roadmap).

## Tech stack

- **Backend:** Django 5.2 LTS · Python 3.13
- **Database:** SQLite (persistent-volume friendly — deployable on Fly.io for ~$2–4/month)
- **Frontend:** Django templates, plain HTML/CSS, [htmx](https://htmx.org) (vendored, no build step)
- **Tooling:** [uv](https://docs.astral.sh/uv/) for dependencies, ruff for lint/format
- **Hosting:** Fly.io (primary target)

## Getting started

Prerequisites: [uv](https://docs.astral.sh/uv/getting-started/installation/) and Python 3.13+.

```bash
uv sync                                   # create .venv and install dependencies
cp .env.example .env                      # optional in development; see comments inside
uv run python manage.py migrate
uv run python manage.py createsuperuser   # for /admin
uv run python manage.py runserver         # http://127.0.0.1:8000
```

Run the checks:

```bash
uv run python manage.py test
uv run ruff check . && uv run ruff format --check .
```

## The indicator catalogue

The catalogue lives in `events/seed_data.py` and is loaded with:

```bash
uv run python manage.py seed_indicators
```

Safe to run repeatedly: it creates missing indicators and refreshes the metadata
of existing ones. Names are the publisher's own terminology, not calendar
shorthand, and each definition should be checked against the publisher's page
before it is committed.

- **Add an indicator:** append it to `INDICATORS`.
- **Rename one:** change the name in `INDICATORS` and add `old name → new name`
  to `RENAMED`. The row keeps its slug and its events.
- **Retire one:** remove it from `INDICATORS` and add its name to `RETIRED`.
  The row is deactivated rather than deleted, so its event history is kept.

## Adding events

Events are loaded from CSV batch files rather than entered one at a time. Each
batch is committed under `events/batches/`, so the calendar's data can be rebuilt
from the repo:

```bash
uv run python manage.py import_events events/batches/2026-12-08.csv --dry-run
uv run python manage.py import_events events/batches/2026-12-08.csv
```

Columns — the first three are required, the rest optional:

| Column | Content |
| --- | --- |
| `indicator` | Exact indicator name, e.g. `Unemployment Rate` |
| `reference_period` | First day of the reference month or quarter, `YYYY-MM-DD` |
| `release_at` | Publication time in Sydney time, `YYYY-MM-DD HH:MM` |
| `actual`, `previous`, `consensus` | The three data points |
| `source_url`, `notes` | Where the figures came from |

Rows are matched on `(indicator, reference_period)`, so re-running a batch — or
re-running it with actuals filled in — updates in place instead of duplicating.
A blank cell never clears a stored value. Nothing is written unless every row
validates; `--dry-run` shows what would change.

## Automated result collection

`refresh_results` collects publisher actual/previous values through explicitly
registered ABS, RBA, Westpac, ANZ, Ai Group, NAB, and Cotality adapters. The active
catalogue has **57 indicators: 46 automated and 11 manual-only**. The
[publisher support matrix](docs/publisher-support.md) lists every supported indicator,
exact discovery route and exclusion, including the discovery-limited Westpac Leading Index
six-month annualised series, three preliminary-building-approvals exclusions, six S&P
Global PMIs, and the TD-MI Inflation Gauge. Unlisted or excluded series remain on the
collector never guesses a value, derives a different basis, or uses a third-party actual.
S&P and TD-MI have no adapter registration, so their events never enter due collection,
retries, or reconciliation. See the matrix's access decisions and recovery runbooks.

The [collector operations runbook](docs/collector-operations.md) covers deployment,
locks, targeted/forced refresh, reconciliation, alerts, audit/revision triage, CSV
recovery, and the production acceptance evidence still to be collected.

Preview or process work due now:

```bash
uv run python manage.py refresh_results --dry-run
uv run python manage.py refresh_results
uv run python manage.py refresh_results --event-id 123 --dry-run
uv run python manage.py refresh_results --event-id 123
uv run python manage.py refresh_results --indicator unemployment-rate --dry-run
uv run python manage.py refresh_results --indicator unemployment-rate
```

The first attempt is due two elapsed minutes after `release_at`. Unavailable or
malformed releases retry after 4, 8, 15, 30 and 60 minutes, then stop due-mode
polling and wait for daily reconciliation. Attempt state is persisted, so a past
retry is picked up after downtime. Successful writes preserve consensus and the
release schedule, and one source release's indicator rows are written atomically.
A failed one-shot exits nonzero; the always-on runner logs tick failures and survives.

Use `--force` with exactly one event or indicator filter to bypass retry/exhaustion or
reconciliation-window selection after triage:

```bash
uv run python manage.py refresh_results --event-id 123 --force --dry-run
uv run python manage.py refresh_results --event-id 123 --force
uv run python manage.py refresh_results --indicator unemployment-rate --force
uv run python manage.py refresh_results --reconcile --event-id 123 --force
```

Force does **not** bypass the release+2-minute embargo, exact adapter allow-list, or
publisher validation. It cannot make a manual-only series collectible and cannot be
used without `--event-id` or `--indicator`. If a forced refresh of an already-collected
event fails, the attempt and diagnostic are recorded without changing its collected
status, consuming its retry budget, or requeuing it for due-mode polling.

Run an independent reconciliation manually:

```bash
uv run python manage.py refresh_results --reconcile --dry-run
uv run python manage.py refresh_results --reconcile
```

Reconciliation checks every registered released event with a missing actual, plus
the recent revision window (45 days by default). The foreground runner checks due
work every minute using monotonic start-to-start cadence and automatically starts
reconciliation at 03:00 Sydney time, including after downtime:

```bash
uv run python manage.py refresh_results --run
```

A full, unfiltered, non-dry reconciliation records its attempt time. Only a full sweep
with no failed source release records completion. Failed sweeps become eligible again
after 15 minutes, up to three failed full attempts per Sydney day; further automatic
sweeps wait for the next day while logs/admin retain the persistent failure. Filtered,
forced, or dry reconciliation does not alter global scheduler state. `--run` cannot be
combined with one-shot modes, filters, `--force`, `--reconcile`, or `--dry-run`.

The runner holds `<DJANGO_DB_PATH>.collector.runner.lock` for its lifetime. Each
scheduled pass and manual one-shot separately holds the existing
`<DJANGO_DB_PATH>.collector.lock` only while working, so one-shots can run between
ticks but never overlap collection. A second runner or concurrent one-shot prints a
no-work diagnostic and exits without fetching or writing. Both locks use `flock`;
stale files after process death are harmless and active lock files must not be deleted.

For a production invocation, select production settings explicitly and supply their
normal environment contract (`DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS`, and the
persistent `DJANGO_DB_PATH`):

```bash
DJANGO_SETTINGS_MODULE=config.settings.production uv run python manage.py refresh_results --run
```

The committed production entrypoint runs migrations and then starts this runner and
Gunicorn together on the same single Fly Machine/volume. Deploy/restart verification,
lock inspection/recovery, and safe retry/revision reproduction are in the
[collector operations runbook](docs/collector-operations.md).

Normal output lists each updated/unchanged event and finishes with a release/event
summary. Failures include the source release, event IDs, attempt counts and a bounded
diagnostic; response bodies, credentials and arbitrary exception payloads are not
logged. Inspect `Collection state`, `Fetch attempts`, `Result revisions`, and
`Collector state` in the Django admin for persistent diagnostics, reconciliation
timestamps, and old/new value evidence. Publisher adapters use `events.http.HttpClient`
for timeouts, request pacing, response-size limits and conditional requests. Their
audit notes identify the exact release table, workbook, article lead/headline, or prior
decision behind each value; failed or ambiguous parsing leaves stored values untouched.

Set optional `DJANGO_COLLECTOR_ALERT_EMAIL` to notify one recipient when an event newly
transitions to retry exhaustion. It uses the existing SMTP/from settings, does not send
mail for every retry, and logs delivery failures without stopping collection. See
[alert setup](docs/collector-operations.md#optional-exhaustion-alert-email).

The calendar does not poll for collector updates. Values appear on browser reload or
the next htmx navigation/filter request; there is no automatic page-refresh timer.

## Environment variables

Development works out of the box with sensible defaults (console email backend,
insecure dev secret key). Production has a fail-fast contract — `DJANGO_SECRET_KEY`
and `DJANGO_ALLOWED_HOSTS` must be set. See [.env.example](.env.example) for the full list.

## Deploying to Fly.io

The production calendar is [oss-market-calendar.fly.dev](https://oss-market-calendar.fly.dev).
It runs as **one 512 MB `shared-cpu-1x` Machine in `sin` (Singapore)** with one
Gunicorn worker and one 1 GB volume mounted at `/data`. Keep the single-Machine
shape: Fly does not replicate SQLite between volumes, so adding another Machine
would create an independent, diverging database.

An always-on collector also requires a Machine that Fly will keep running. If logs say
`Trial machine stopping. To run for longer than 5m0s, add a credit card`, resolve that
limitation through [Fly billing](https://fly.io/trial). `auto_stop_machines = "off"`
does not override the trial stop. A stopped Machine can be started explicitly and its
persisted retries will recover, but wake-on-request operation is not the +2-minute
release guarantee.

### Prerequisites and first-time setup

Install Python 3.13+, uv, Docker, and
[flyctl](https://docs.fly.io/flyctl/install/), then authenticate:

```bash
fly auth login
```

The committed `Dockerfile`, `docker-entrypoint.sh`, and `fly.toml` contain the
runtime configuration. For a different deployment, choose another globally
unique app name and update `app` in `fly.toml` and the commands below. Check
available regions with `fly platform regions`; Sydney (`syd`) is deprecated for
new resources in this app, so production uses `sin`.

Create the app and its volume once (the existing production app and volume do
not need to be recreated):

```bash
fly apps create oss-market-calendar
fly volumes create calendar_data --app oss-market-calendar --region sin --size 1
```

Build and check the image locally before the first deployment:

```bash
docker build -t oss-economic-calendar:cal-6 .
uv run python manage.py test
uv run ruff check . && uv run ruff format --check .
```

Run the production-hardening check with a generated, local-only key:

```bash
DJANGO_SETTINGS_MODULE=config.settings.production \
DJANGO_ALLOWED_HOSTS=testserver \
DJANGO_SECRET_KEY="$(uv run python -c 'from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())')" \
uv run python manage.py check --deploy
```

### Environment variables and secrets

Non-sensitive runtime settings live in `fly.toml`: production settings, the
`/data/db.sqlite3` path, disabled debug mode, and the optional public GA4
measurement ID. Credentials and host policy are set with `fly secrets`; never
put their values in the image, git, tickets, or documentation.

Required production secret names:

- `DJANGO_SECRET_KEY`
- `DJANGO_ALLOWED_HOSTS` (`oss-market-calendar.fly.dev`, plus any custom hostname)
- `DJANGO_EMAIL_BACKEND`
- `DJANGO_EMAIL_HOST`, `DJANGO_EMAIL_PORT`
- `DJANGO_EMAIL_HOST_USER`, `DJANGO_EMAIL_HOST_PASSWORD`
- `DJANGO_EMAIL_USE_TLS`
- `DJANGO_DEFAULT_FROM_EMAIL`

Optional collector setting:

- `DJANGO_COLLECTOR_ALERT_EMAIL` — one recipient for retry-exhaustion notifications;
  uses the SMTP/from settings above. The recipient is not inherently secret, but it may
  be staged with `fly secrets` if preferred. Leave it unset to disable collector mail.
- `DJANGO_EMAIL_TIMEOUT` — positive finite SMTP socket timeout in seconds (default 30),
  preventing alert delivery from stalling collection indefinitely.

See [.env.example](.env.example) for the corresponding local variables. Generate
and stage the Django key without printing it (the `=-` form reads standard
input):

```bash
uv run python -c 'from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())' | fly secrets set --app oss-market-calendar --stage DJANGO_SECRET_KEY=-
fly secrets set --app oss-market-calendar --stage DJANGO_ALLOWED_HOSTS="oss-market-calendar.fly.dev"
```

Load the SMTP values into temporary shell variables, stage the remaining names
with `fly secrets set --stage`, and pipe the password to Fly using
`DJANGO_EMAIL_HOST_PASSWORD=-`. Unset the local variables afterwards. Staging
avoids an extra single-Machine restart; the next `fly deploy` applies everything.
Check names and deployment status—never values—with:

```bash
fly secrets list --app oss-market-calendar
```

### Deploy, migrate, and initialise data

```bash
fly deploy
```

`docker-entrypoint.sh` runs `migrate --noinput` before starting both Gunicorn and the
always-on `refresh_results --run` process on the same Machine. Migrations deliberately
do **not** use Fly's `release_command`: volumes are not available during release
commands, so `/data/db.sqlite3` would be inaccessible. The image build runs
`collectstatic`; WhiteNoise serves the collected assets. Keep the one-Machine shape and
verify both processes after each deploy or restart using the
[collector operations runbook](docs/collector-operations.md#deploy-and-restart).

After the first successful deployment, seed the catalogue, import the committed
batches, and create the production admin user:

```bash
fly ssh console --app oss-market-calendar
cd /app
/app/.venv/bin/python manage.py seed_indicators
/app/.venv/bin/python manage.py import_events events/batches/2026-12-08.csv
/app/.venv/bin/python manage.py import_events events/batches/2026-12-08-upcoming.csv
/app/.venv/bin/python manage.py createsuperuser
exit
```

The seed and import commands are idempotent. Use the batches needed by a new
environment rather than blindly repeating historical batches during every
deploy. The local development database and its users are not copied to Fly.

### Status, logs, and production checks

```bash
fly status --app oss-market-calendar
fly machine list --app oss-market-calendar
fly scale show --app oss-market-calendar
fly volumes list --app oss-market-calendar
fly secrets list --app oss-market-calendar
fly logs --app oss-market-calendar                 # stream; Ctrl+C to stop
fly logs --app oss-market-calendar --no-tail       # recent lines, then exit
fly ssh console --app oss-market-calendar -C "/app/.venv/bin/python /app/manage.py check --deploy"
```

The basic deployed acceptance check is HTTPS at
`https://oss-market-calendar.fly.dev/`, successful CSS/htmx responses under
`/static/`, a working `/admin/` login, and unchanged event/indicator counts after
`fly apps restart oss-market-calendar`. Collector acceptance additionally requires
runner/lock/restart evidence and a real supported on-time publisher release. The
planned 6 January 2027 11:30 Sydney ABS CPI +2/+2–3-minute protocol is in the
[operations runbook](docs/collector-operations.md#planned-live-acceptance-abs-cpi-6-january-2027).
CAL-25/CAL-17 stay open until that real evidence is recorded; this README does not
claim it has already happened.

To verify SMTP connectivity and authentication **without sending email**, open a
Django shell through `fly ssh console` and run:

```python
from django.core.mail import get_connection

connection = get_connection()
connection.open()
connection.close()
```

### Rollback

List recent releases and their immutable image references:

```bash
fly releases --image --app oss-market-calendar
```

Deploy a known-good image:

```bash
fly deploy --app oss-market-calendar --image <previous-image-reference>
```

An image rollback does **not** reverse database migrations or restore data—the
same `/data` volume remains attached. Prefer a forward fix for incompatible
schema/data changes, and take a snapshot before risky maintenance.

### Snapshots and backups

Fly takes daily volume snapshots, retained for five days by default. List the
volume ID, create an on-demand snapshot, and inspect retention with:

```bash
fly volumes list --app oss-market-calendar
fly volumes snapshots create <volume-id>
fly volumes snapshots list <volume-id>
fly volumes update <volume-id> --snapshot-retention 14
```

Snapshots restore into a new volume of equal or greater size. They may omit very
recent writes and are not a substitute for a separate logical backup/recovery
procedure. Never destroy the only production volume as part of a rollback.

### Troubleshooting

- **Repeated Gunicorn `SIGKILL` / `Out of memory`:** the app needs more than
  256 MB with its current dependencies. Keep one worker and use
  `fly scale memory 512 --app oss-market-calendar`; inspect with
  `fly scale show` and `fly logs`.
- **Stopped Machine:** use the ID from `fly machine list`, then
  `fly machine start <machine-id> --app oss-market-calendar` and
  `fly machine wait <machine-id> --app oss-market-calendar --state started`.
- **`fly ssh console -C` reports `cd: executable file not found`:** `-C` does
  not implicitly start a shell. Use absolute paths such as
  `-C "/app/.venv/bin/python /app/manage.py check --deploy"` instead of `cd`.
- **Missing static assets:** confirm WhiteNoise is immediately after Django's
  `SecurityMiddleware`, rebuild so `collectstatic` runs, and check
  `/static/css/main.css` and `/static/js/htmx.min.js`.
- **Region rejected:** choose a region returned by `fly platform regions` and
  keep `primary_region`, the volume, and the Machine in the same region.

### GA4 and internal-traffic filtering

`DJANGO_GA4_MEASUREMENT_ID` is a public `G-…` identifier, not a credential. When
set in `fly.toml`, `config.context_processors.analytics` exposes it to
`templates/base.html`; when blank, no analytics script is emitted. Create a GA4
web data stream for `https://oss-market-calendar.fly.dev`, deploy the tag, and
check **GA4 → Realtime** from a non-filtered connection.

To exclude the maintainer's traffic:

1. In GA4, open **Admin → Data streams → the web stream → Configure tag settings
   → Define internal traffic** and create an `internal` rule for the current
   IPv4/IPv6 address.
2. Open **Admin → Data filters → Create filter → Internal Traffic**, choose
   **Exclude**, and start in **Testing**.
3. Verify the test dimension, then set the filter to **Active**. Allow 24–36
   hours when assessing filter behaviour.

Active exclusions permanently remove matching events from GA4 processing. A
dynamic home IP needs periodic rule updates or a fixed VPN egress address. Keep
IP addresses out of git and Linear, and configure privacy/consent notices as
appropriate for the audience.

## Roadmap

1. ✅ **Models + admin — complete:** `Indicator` and `Event` models with result / previous / forecast
2. ✅ **Calendar UI — complete:** past & upcoming releases, htmx-powered partial updates
3. **Daily email digest — next:** management command + scheduled job
4. ✅ **Fly.io deployment — complete:** persistent volume at `/data` for SQLite, secrets via `fly secrets`
5. **Broader coverage — future:** beyond Australian indicators once the core is solid

## Why SQLite on Fly?

Fly.io mounts persistent volumes to a VM, so the SQLite file survives restarts and
deploys — no managed database bill, and this project's scale (single-user reads, a
write per release day) is exactly what SQLite is built for. Alternatives considered:
PythonAnywhere's free tier, a small DigitalOcean droplet, and self-hosting behind a
Cloudflare Tunnel.

## Contributing

Issues and PRs welcome. All work happens on feature branches, reviewed via pull
requests before merging into `main`.

## License

[MIT](LICENSE)
