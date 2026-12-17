# OSS Economic Calendar

A free, open-source economic calendar — starting with Australian indicators.
No subscriptions, no paywalls: everything the commercial calendars offer, MIT licensed.

Each release records the three data points that matter:

| Actual result | Previous value | Consensus forecast |
| --- | --- | --- |

Plus a **daily email digest** summarising yesterday's results, so nothing slips past you.

## Status

🚧 **Early development.** Foundations are in place (Django project, security-hardened
settings, CI-ready tooling). The calendar itself is next — see the [roadmap](#roadmap).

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
uv run python manage.py import_events events/batches/2026-12-05.csv --dry-run
uv run python manage.py import_events events/batches/2026-12-05.csv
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
registered ABS, RBA, Westpac, ANZ, Ai Group, NAB, and Cotality adapters. The
[publisher support matrix](docs/publisher-support.md) lists every supported indicator and every
catalogue exclusion, including the Westpac Leading Index basis mismatch. Unlisted or excluded
series remain on the manual CSV path above; the collector never guesses a value, derives a
different basis, or uses a third-party actual. S&P Global PMI is deliberately manual-only after
the permitted-access investigation; the [S&P decision and recovery runbook](docs/publisher-support.md#sp-global)
lists the affected indicators and official-route evidence.

Preview or process work due now:

```bash
uv run python manage.py refresh_results --dry-run
uv run python manage.py refresh_results
uv run python manage.py refresh_results --event-id 123 --dry-run
uv run python manage.py refresh_results --indicator unemployment-rate --dry-run
```

The first attempt is due two elapsed minutes after `release_at`. Unavailable or
malformed releases retry after 4, 8, 15, 30 and 60 minutes, then stop due-mode
polling and wait for daily reconciliation. Attempt state is persisted, so a past
retry is picked up after downtime. Successful writes preserve consensus and the
release schedule, and one source release's indicator rows are written atomically.

Run an independent reconciliation manually:

```bash
uv run python manage.py refresh_results --reconcile --dry-run
uv run python manage.py refresh_results --reconcile
```

Reconciliation checks every registered released event with a missing actual, plus
the recent revision window (45 days by default). The foreground runner checks due
work every minute and automatically starts reconciliation at 03:00 Sydney time,
including after downtime:

```bash
uv run python manage.py refresh_results --run
```

`--run` cannot be combined with one-shot modes or filters. A filtered reconciliation
does not mark the global daily sweep complete. The runner holds a non-blocking lock
beside the SQLite database for its lifetime; a second invocation prints
`Collector already running; no work performed.` and exits without fetching or writing.

For a production invocation, select production settings explicitly and supply their
normal environment contract (`DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS`, and the
persistent `DJANGO_DB_PATH`):

```bash
DJANGO_SETTINGS_MODULE=config.settings.production uv run python manage.py refresh_results --run
```

Normal output lists each updated/unchanged event and finishes with a release/event
summary. Failures include the source release, event IDs, attempt counts and a bounded
diagnostic; response bodies, credentials and arbitrary exception payloads are not
logged. Inspect `Collection state`, `Fetch attempts` and `Result revisions` in the
Django admin for persistent diagnostics and old/new value evidence. Publisher adapters use
`events.http.HttpClient` for timeouts, request pacing, response-size limits and conditional
requests. Their audit notes identify the exact release table, workbook, article lead/headline,
or prior decision behind each value; failed or ambiguous parsing leaves stored values untouched.

## Environment variables

Development works out of the box with sensible defaults (console email backend,
insecure dev secret key). Production has a fail-fast contract — `DJANGO_SECRET_KEY`
and `DJANGO_ALLOWED_HOSTS` must be set. See [.env.example](.env.example) for the full list.

## Roadmap

1. **Models + admin** — `Indicator` and `Event` models with result / previous / forecast
2. **Calendar UI** — past & upcoming releases, htmx-powered partial updates
3. **Daily email digest** — management command + scheduled job
4. **Fly.io deployment** — persistent volume at `/data` for SQLite, secrets via `fly secrets`
5. **Broader coverage** — beyond Australian indicators once the core is solid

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
