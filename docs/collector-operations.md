# Collector operations runbook

This runbook operates the publisher result collector on the single-Machine Fly.io
deployment. It complements [publisher support](publisher-support.md), which defines the
exact adapter allow-list and economic-series semantics.

> **Acceptance status:** CAL-25 and CAL-17 remain open until real deployed-release
> evidence is recorded. Local commands, fixtures, and this runbook are not evidence
> that production startup, alerting, or live collection has already been observed.
> The planned ABS CPI check is **6 January 2027 at 11:30 Australia/Sydney**, with the
> first fetch at +2 minutes and verified UI visibility by approximately +2–3 minutes
> if the publisher is on time and accessible. Do not mark that check complete in
> advance.

## Production shape and invariants

Production is one Fly Machine in one region, with one SQLite volume mounted at `/data`.
The container entrypoint performs these steps in order:

1. `python manage.py migrate --noinput`;
2. start `python manage.py refresh_results --run` in the background;
3. start one Gunicorn worker, supervising both processes.

If either web or collector process exits unexpectedly, the entrypoint stops the other
and exits nonzero so Fly can restart the container. Do not add a second Machine or an
autoscaled replica against the same SQLite database. The single-Machine/volume shape
is part of the collector's concurrency control, not an optional optimization.

> **Fly trial limitation:** a log saying `Trial machine stopping. To run for longer than
> 5m0s, add a credit card` means the Machine is not always on, regardless of
> `auto_stop_machines = "off"`. Add billing through [Fly's trial page](https://fly.io/trial)
> before claiming continuous collector operation. HTTP/SSH activity can wake a stopped
> trial Machine and persisted retries recover, but that is not the +2-minute production
> guarantee.

The normal production database path is `/data/db.sqlite3`. Two lock files live beside
it:

| Lock | Lifetime | Purpose |
| --- | --- | --- |
| `/data/db.sqlite3.collector.runner.lock` | Entire `refresh_results --run` process | Only one always-on runner. |
| `/data/db.sqlite3.collector.lock` | One collection pass or one-shot only | No overlapping publisher collection, whether scheduled or manual. |

The general form is `<DJANGO_DB_PATH>.collector.runner.lock` and
`<DJANGO_DB_PATH>.collector.lock`. A manual one-shot can run between runner ticks. If
it holds the collection lock when a tick begins, that tick skips collection and tries
again at the next interval. Conversely, a one-shot that finds a pass in progress reports
that the collector is already running and performs no fetch or write.

Both locks use non-blocking `flock`. The kernel releases them on process exit or death;
a remaining file is harmless. Lock files are coordination handles, not evidence by
themselves that a process is alive.

## Command contexts

For local development, use:

```bash
uv run python manage.py refresh_results <options>
```

For an interactive production shell:

```bash
fly ssh console --app oss-market-calendar
/app/.venv/bin/python /app/manage.py refresh_results <options>
```

Production settings and environment are supplied by the deployed container. Do not put
SMTP credentials, the Django secret, or other secret values in commands, committed CSV
files, logs, tickets, or this runbook. For a non-interactive Fly command, use absolute
paths; `fly ssh console -C` does not implicitly start a shell or change to `/app`.

The examples below use `python manage.py` for readability. In the production shell,
substitute `/app/.venv/bin/python /app/manage.py`.

## Deploy and restart

Before deployment, run the normal repository checks and review the support matrix:

```bash
uv run python manage.py test
uv run ruff check . && uv run ruff format --check .
DJANGO_SETTINGS_MODULE=config.settings.production \
DJANGO_SECRET_KEY=x DJANGO_ALLOWED_HOSTS=testserver \
uv run python manage.py check --deploy
```

Deploy and inspect the single Machine and its logs:

```bash
fly deploy --app oss-market-calendar
fly status --app oss-market-calendar
fly machine list --app oss-market-calendar
fly scale show --app oss-market-calendar
fly logs --app oss-market-calendar --no-tail
```

For each deploy or restart, collect evidence that:

- migrations completed before either service started;
- the log contains `Collector runner started; checking every 60 seconds.`;
- Gunicorn bound successfully and the HTTPS calendar responds;
- exactly one Machine and the expected `/data` volume remain in use;
- a second runner is not active; and
- the next genuine due event is collected without a manual CSV intervention.

To restart a running app deliberately:

```bash
fly apps restart oss-market-calendar
fly logs --app oss-market-calendar
```

If the Machine is already stopped, start it explicitly instead (an app restart alone
may leave it stopped):

```bash
fly machine list --app oss-market-calendar
fly machine start <machine-id> --app oss-market-calendar
fly machine wait <machine-id> --app oss-market-calendar --state started
```

Restarting is not a data reset. Event values, attempt history, retry deadlines, and
reconciliation state remain on the volume. After downtime, persisted due retries are
selected when their deadlines have passed. If the scheduled 03:00 Sydney reconciliation
was missed, the runner starts it after startup when it is due. A recent failed full
attempt is retried after 15 minutes, with at most three failed full attempts in one
Sydney day; the next automatic sweep then waits for the following day. The 15-minute
retry applies only at or after that day's 03:00 schedule. If a failed sweep's next
Sydney day is still before 03:00, the next full run waits until 03:00 instead.

Use the [README deployment section](../README.md#deploying-to-flyio) for secrets,
snapshots, rollback, and Fly troubleshooting. An image rollback does not reverse
migrations or restore event values.

## Scheduling and reconciliation state

A registered event first becomes eligible at `release_at + 2 elapsed minutes`. The
release+2 embargo applies even to forced and dry-run selection; it prevents an early
fetch rather than merely suppressing writes. Failed attempts retry after 4, 8, 15, 30,
and 60 minutes. After the final failure the event becomes `exhausted` and leaves normal
due polling, but full reconciliation can still recover it.

Runner ticks use a monotonic **start-to-start** 60-second cadence. Work duration is
subtracted from the sleep interval; a slow pass does not create overlapping ticks in
the same runner. A failed tick is logged and the runner survives.

Full reconciliation is independent of the per-event retry state:

```bash
python manage.py refresh_results --reconcile --dry-run
python manage.py refresh_results --reconcile
```

An unfiltered, non-dry, non-forced full sweep checks every registered released event
with a missing actual plus the recent revision window (45 days by default). Scheduler
state is deliberately conservative:

- `CollectorState.last_reconciliation_attempt_at` records every full, unfiltered,
  non-dry reconciliation attempt, before publisher work begins;
- `last_reconciliation_at` records the actual completion time of a full sweep with no
  failed source release;
- `last_reconciliation_for_date` records the attempt's Sydney date only after that
  success. Failed or interrupted attempts never advance it, and a late sweep crossing
  midnight does not suppress the new day's scheduled reconciliation;
- a failed full sweep is eligible again after 15 minutes, up to three failed full
  attempts in one Sydney day; after the third failure, automatic sweeping pauses until
  the next day rather than looping on a permanent parser/access failure;
- `reconciliation_failure_count` tracks those daily failed attempts and resets on a
  successful full sweep or when a new Sydney day's sweep begins;
- filtered, forced, or dry reconciliation never changes either global scheduler field;
- a successful filtered recovery does not falsely mark the daily global sweep complete.

Filtered non-dry runs still write their own event attempts/results. Dry-run means no
event, attempt, revision, alert, or global scheduler writes.

## Dry-run and targeted refresh

Preview all currently due work, one event, or one indicator:

```bash
python manage.py refresh_results --dry-run
python manage.py refresh_results --event-id 123 --dry-run
python manage.py refresh_results --indicator unemployment-rate --dry-run
python manage.py refresh_results --indicator "Unemployment Rate" --dry-run
```

`--indicator` accepts the exact catalogue name or its stable slug. `--event-id` and
`--indicator` are mutually exclusive. A dry-run performs real publisher HTTP reads and
parser validation but does not write results or audit/scheduler state. A failed
one-shot, including a failed dry-run, exits nonzero with a bounded diagnostic.

Apply a targeted refresh after reviewing the preview:

```bash
python manage.py refresh_results --event-id 123
python manage.py refresh_results --indicator unemployment-rate
```

Without `--force`, due mode respects the current retry state and `next_attempt_at`.
A targeted reconciliation can check a missing or recent event:

```bash
python manage.py refresh_results --reconcile --event-id 123 --dry-run
python manage.py refresh_results --reconcile --indicator unemployment-rate
```

### Forced one-event or one-indicator refresh

Use `--force` when an operator deliberately needs to ignore an exhausted/retry delay or
the reconciliation revision-window filter:

```bash
python manage.py refresh_results --event-id 123 --force --dry-run
python manage.py refresh_results --event-id 123 --force
python manage.py refresh_results --indicator unemployment-rate --force
python manage.py refresh_results --reconcile --event-id 123 --force
```

`--force` requires exactly one of `--event-id` or `--indicator`; there is no unfiltered
forced full sweep. Use plain `refresh_results --reconcile` for the global sweep. Force
still respects both safety boundaries:

- the event must be at least two elapsed minutes past release; and
- its exact indicator/source release must be in the adapter allow-list.

It does not make an S&P, TD-MI, Westpac Leading Index, or ABS preliminary-building-
approvals exclusion collectible. It does not bypass publisher validation or permit a
third-party actual. If a forced refresh of an already-collected event fails, its attempt
and diagnostic are recorded but its `COLLECTED` status, next-attempt state, and retry
budget are preserved; the historical diagnostic cannot pull it back into automatic
retry polling or exhaust its later retries.

`--run` is the always-on mode and cannot be combined with `--event-id`, `--indicator`,
`--force`, `--reconcile`, or `--dry-run`. A failed manual collection exits nonzero; an
adapter/tick failure inside the runner is logged without killing subsequent ticks.

## Lock inspection and recovery

Inspect paths and processes from the production shell. The production image does not
include `ps`; use `/proc` to confirm both supervised processes:

```bash
/bin/ls -l /data
/app/.venv/bin/python -c 'import glob; print("\n".join(p+": "+open(p,"rb").read().replace(b"\0",b" ").decode() for p in glob.glob("/proc/[0-9]*/cmdline")))'
```

The process list should include `/bin/bash ./docker-entrypoint.sh`,
`python manage.py refresh_results --run`, and Gunicorn with its worker.

Then correlate with `fly machine list`, `fly status`, and recent logs. Distinguish:

- **Runner lock held:** another `refresh_results --run` process is alive. Do not start a
  second runner; a second invocation reports `Collector runner already running; no work
  performed.` and exits.
- **Collection lock held:** a runner pass or manual one-shot is working. Wait for it to
  finish. A runner tick that loses this lock retries at the next interval.
- **Files remain after a crash:** no action is required merely because the files exist.
  Restart the single container/Machine and confirm a fresh runner acquires the locks.
- **No collector process and no runner-start log:** inspect container exit/status and
  restart the stopped Machine using the README procedure. Do not work around this by
  launching collectors on another Machine.

Never unlink an active lock file: other processes can retain an flock on the old inode
while a new process locks a new file at the same path, defeating mutual exclusion.
Deleting stale files is neither necessary nor a substitute for checking processes. If
SQLite itself is locked or corrupted, stop maintenance and use the snapshot/recovery
procedure rather than treating the collector lock as the database lock.

## Delayed publication, retries, and exhaustion

A delayed, inaccessible, or malformed publisher release must fail closed. The current
source release's stored actual/previous values remain unchanged; failed attempt and
retry metadata are still recorded. The diagnostic is bounded and excludes response
bodies, credentials, and arbitrary exception payloads.

Triage in this order:

1. Find the event ID, source release, attempt count, next retry, parser version, and
   latest diagnostic in logs or **Collection state** / **Fetch attempts** in admin.
2. Read the publisher's current official release manually through a permitted route.
   Check publication/embargo time, reference period, title, exact series label, units,
   seasonal/price basis, and any changed discovery link or document format.
3. Compare that page with the exact mapping in
   [publisher support](publisher-support.md). Do not weaken period/unit/vintage checks
   just to make a parser return a number.
4. After the publisher is available or a parser fix is deployed, preview the narrow
   event with `--event-id ... --force --dry-run`, then apply `--event-id ... --force`.
5. If the result cannot be verified, leave it blank or use reviewed manual CSV recovery.
   Never invent an actual to clear an alert or close acceptance.

Retry exhaustion is not data loss and does not stop other releases. Daily full
reconciliation continues to consider the missing result. Persistent exhaustion does,
however, require maintainer triage rather than indefinite silent retries.

### Optional exhaustion alert email

Set one recipient with:

```dotenv
DJANGO_COLLECTOR_ALERT_EMAIL=maintainer@example.com
```

The recipient is optional and is not inherently a credential. It may be set as an
ordinary environment variable or staged through Fly secrets if that is the deployment's
preferred configuration path:

```bash
fly secrets set --app oss-market-calendar --stage \
  DJANGO_COLLECTOR_ALERT_EMAIL="maintainer@example.com"
```

The existing SMTP and from-address settings must also be configured:
`DJANGO_EMAIL_BACKEND`, `DJANGO_EMAIL_HOST`, `DJANGO_EMAIL_PORT`,
`DJANGO_EMAIL_HOST_USER`, `DJANGO_EMAIL_HOST_PASSWORD`, `DJANGO_EMAIL_USE_TLS`, and
`DJANGO_DEFAULT_FROM_EMAIL`. `DJANGO_EMAIL_TIMEOUT` defaults to 30 seconds so a stalled
SMTP connection cannot block collection indefinitely; set a positive finite override if
needed. Staged secrets take effect on the next deploy. Use the README's SMTP connection
check to test connectivity without sending a message.

An alert is sent only when an event newly transitions to retry exhaustion; events that
exhaust in the same pass can be grouped in one notification. There is no email for every
retry or every later reconciliation of the same exhausted state. The message identifies
the event/source, bounded diagnostic, publisher index, and forced-refresh command.
SMTP failure is logged without stopping collection or rolling back collected results.
No alert is sent for a dry-run or a manual-only event.

## Parser changes and deterministic triage

Parser fixtures under `events/fixtures/` retain only the publisher markup, workbook
cells, or generated document text needed for tests. Normal tests use in-memory HTTP
responses and never contact a publisher. When changing a parser:

1. Reproduce against a minimal fixture that preserves the relevant publisher evidence.
2. Add cases for the new wording/markup and for near-miss series that must not match.
3. Verify current and previous values, revision vintage, source/evidence, atomic
   multi-indicator rollback, blank-never-clears behavior, and consensus preservation.
4. Run the focused adapter tests, full suite, ruff, and production check before deploy.
5. Use a targeted production dry-run only after the release+2 embargo, then inspect the
   real audit records. Fixture success alone is not live-access evidence.

In particular, NAB fixture coverage does not prove that its live index → article → PDF
route is accessible from Fly. Record a real release check before treating that route as
operationally verified.

## Audit and revisions

Use the Django admin's related records together:

| Record | What to inspect |
| --- | --- |
| **Events** | Current actual/previous/consensus, source URL and notes, reference period, release time. |
| **Collection state** | Latest status, failed-attempt count, next retry, last success/error, parser and retrieval time. |
| **Fetch attempts** | Append-only per-event success/failure history, publisher source, retrieval time, parser evidence. |
| **Result revisions** | Append-only actual/previous old/new values linked to the fetch that supplied them. |
| **Collector state** | Last full reconciliation attempt, actual successful completion, successfully covered Sydney date, and bounded daily failure count. |

The first automated value has a revision with a blank old value. A later publisher
revision updates the existing `(indicator, reference_period)` event and records old/new
values; it does not create a duplicate release. Re-fetching an unchanged release can
create a new successful fetch attempt but no economic value revision. One source
release's indicator rows are atomic: if validation fails, none of that release's
actual/previous changes is applied. Consensus and release scheduling remain unchanged.

For a revision investigation, save the event ID, reference period, source URL,
retrieval/attempt timestamps, parser version, evidence notes, and old/new revision IDs.
Read the cited publisher page independently. Do not overwrite the old value manually to
manufacture a revision test.

## Isolated safe retry and revision reproduction

Use the Django test database and deterministic adapter doubles to exercise failure
state transitions without touching production or inventing production economic values:

```bash
uv run python manage.py test \
  events.tests.CollectorEngineTests.test_bounded_retries_then_exhaustion_and_no_more_due_fetches \
  events.tests.CollectorEngineTests.test_daily_reconciliation_recovers_exhausted_event \
  events.tests.CollectorEngineTests.test_daily_reconciliation_records_a_revision
```

Add the command/runner tests when validating lock, alert, forced-refresh, and failed-
one-shot behavior. These tests are safe reproductions, not deployed acceptance evidence.

On production, use only real publisher behavior:

- **Idempotent retry:** for a genuinely failed but now accessible supported event, run a
  targeted forced dry-run and then a forced collection. Confirm the same event ID is
  retained, consensus is unchanged, and repeated unchanged runs add no value revision.
- **Delayed publication recovery:** observe a real delayed release through its retry and
  later success, or use the isolated test above. Do not point a production adapter at a
  fake endpoint or insert a false actual to simulate delay.
- **Revision:** wait for a real publisher revision, preview/recheck that narrow event,
  and inspect its old/new `ResultRevision`. Never edit a production value to create an
  artificial difference.
- **Exhaustion and alert:** use the isolated failure tests for deterministic rehearsal;
  record a production alert only if a real event exhausts. Do not manufacture repeated
  production failures merely to send email.

If a required deployed behavior has not genuinely occurred, leave that acceptance item
and CAL-25/CAL-17 open.

## CSV recovery

CSV is the supported fallback for every manual-only series and for an automated series
whose publisher cannot currently be collected safely.

1. Obtain and read the publisher release manually through a permitted route. Confirm
   exact indicator, source release, reference period, actual/previous labels, units,
   basis, and vintage. Consensus follows the existing adding-events rule: a third-party
   consensus is usable only if it was published before the release.
2. Create or update a committed batch under `events/batches/`. Keep the manually
   discovered publisher URL in `source_url` and concise evidence in `notes`. Never put
   credentials or response documents in the batch.
3. Preview every row, then apply:

   ```bash
   python manage.py import_events events/batches/<batch>.csv --dry-run
   python manage.py import_events events/batches/<batch>.csv
   ```

4. Review the event after import and, for an automated indicator, allow a later real
   reconciliation to confirm or revise it from the publisher with full audit evidence.

The importer validates the whole batch before writing, upserts
`(indicator, reference_period)`, and never clears a stored value because a cell is
blank. It does not create collector fetch attempts or automated `ResultRevision` rows;
retain the reviewed batch and dry-run output as the manual audit trail. Use a volume
snapshot before risky recovery, but never destroy the only production volume.

## Calendar UI update semantics

Collection updates the database immediately; the browser does not poll the collector.
There is no automatic refresh timer or websocket. New values appear when the user:

- reloads the page; or
- makes the next htmx navigation/filter request that renders the event partial/page.

For acceptance, reload or issue an explicit htmx filter/navigation request before
judging visibility. Do not describe a stale, already-open page as a collector failure,
and do not claim that the UI updates itself at +2 minutes without a request.

## Planned live acceptance: ABS CPI, 6 January 2027

Target release: **ABS Consumer Price Index, Australia, 11:30 Australia/Sydney on
6 January 2027**. The following is a checklist to execute, not a record that the release
has already occurred.

### Before publication

1. Confirm the production runner/Gunicorn startup evidence, single Machine/volume,
   recent migrations, and `check --deploy` result.
2. In admin, identify the exact supported CPI event IDs and reference period for this
   release. Record their scheduled 11:30 Sydney time, current actual/previous/consensus,
   and existing event/fetch/revision counts. Do not clear or replace good stored values.
3. Prepare independent access to the ABS release and the support matrix's exact Table 6
   and, if applicable, quarter-only workbook mappings. Do not fetch or write a result
   before the release+2 embargo.
4. Start timestamped production log capture and note timestamps in both Sydney time and
   UTC.

### At +2 minutes (11:30 + 2)

Record the first real collection attempt for the CPI source release. Evidence must
include event IDs, `FetchAttempt.attempted_at`, retrieved publisher URL/time, parser
version, outcome, and bounded diagnostic if it fails. A first attempt earlier than
11:32 Sydney is a failure of the embargo requirement. A later first attempt must be
explained from tick/lock/publisher evidence rather than relabelled as on time.

### By approximately +2–3 minutes

Reload the calendar or make an htmx navigation/filter request. Capture the page URL and
observation timestamp, then verify:

- the displayed actual and previous match the independently read ABS release and exact
  monthly/quarterly basis for every applicable supported CPI row;
- source/evidence and `FetchAttempt` records exist, with old/new `ResultRevision` rows
  for values written;
- event IDs and `(indicator, reference_period)` identities are unchanged, no duplicate
  events appeared, and consensus and release times were preserved;
- multi-indicator writing was atomic, and repeated collection produced no duplicate
  economic revisions; and
- no CSV intervention was needed for an on-time, accessible supported release.

If ABS is delayed or inaccessible, record the expected failure/retry behavior instead;
that is useful operational evidence but not successful on-time acceptance. If the UI is
checked without a reload/htmx request, repeat the check correctly before drawing a
conclusion. Record any alert or later reconciliation separately.

Only after the real evidence—including URLs, event/attempt/revision IDs, and
+2/+2–3-minute timestamps—has been attached to CAL-25 should the maintainers consider
closing CAL-25 and CAL-17. This document does not supply that evidence.
