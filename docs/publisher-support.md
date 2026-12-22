# Publisher result support

The active catalogue contains **57 indicators: 46 automated and 11 manual-only**.
The collector has an explicit allow-list: an indicator is automated only when its
exact catalogue name and `source_release` are registered below. Every actual and
previous value comes from the publisher's own release. A missing, delayed, changed,
or ambiguous current release fails the whole source-release update and leaves stored
economic values unchanged. If an optional prior-period source needed only for
`previous` is unavailable, the current actual is still collected, `previous` is left
blank (an existing stored previous value is never cleared), and the evidence notes why.
Exclusions and failed automated releases remain maintainable through the committed CSV
importer.

Every registered event becomes due at Sydney `release_at + 2 minutes`. The normal
bounded retries and independent daily reconciliation then apply as described in the
[collector operations runbook](collector-operations.md). Manual-only events never enter
due collection, retries, or reconciliation and receive no automated actual/previous
writes.

## Coverage and discovery map

The detailed tables below name every indicator and its exact source release. This
summary is the operational count and adapter/discovery index; an empty adapter entry
is deliberate, not an implicit fallback to a generic parser.

| Publisher | Active | Automated | Manual-only | Adapter and permitted discovery route |
| --- | ---: | ---: | ---: | --- |
| Australian Bureau of Statistics | 37 | 34 | 3 | `events/adapters/abs.py`; validated [ABS statistics](https://www.abs.gov.au/statistics) reference-period archive paths, with workbook links discovered on the matching release page. |
| Reserve Bank of Australia | 5 | 5 | 0 | `events/adapters/rba.py`; [Financial Aggregates](https://www.rba.gov.au/statistics/frequency/fin-agg/) tables and RBA yearly [Commodity Prices](https://www.rba.gov.au/statistics/frequency/commodity-prices/) / [media-release](https://www.rba.gov.au/media-releases/) indexes leading to the matching release or policy statement. |
| Westpac–Melbourne Institute | 2 | 1 | 1 | `events/adapters/westpac.py`; the [Consumer Sentiment topic](https://www.westpaciq.com.au/topic.consumersentiment)'s embedded article aggregator, restricted to the expected tag and discovered article. |
| ANZ–Indeed | 1 | 1 | 0 | `events/adapters/anz.py`; [ANZ media archive](https://www.anz.com.au/newsroom/media/archive/), discovered year index, and Job Advertisements article cards. |
| Australian Industry Group | 2 | 2 | 0 | `events/adapters/ai_group.py`; the current-month [Australian Industry Index](https://www.australianindustrygroup.com.au/news-insights/research-economics/australian-industry-index/) HTML release only, not a constructed archive/PDF URL. |
| National Australia Bank | 2 | 2 | 0 | `events/adapters/nab.py`; [economic commentary](https://www.nab.com.au/business/insights/economic-commentary) index to a discovered survey article and then its full-report PDF. |
| Cotality | 1 | 1 | 0 | `events/adapters/cotality.py`; [Cotality insights](https://www.cotality.com/au/insights/all-insights) article cards and discovered pagination, then the article's discovered full-report PDF on `discover.cotality.com`. |
| S&P Global | 6 | 0 | 6 | None; the tested [official release calendar](https://www.pmi.spglobal.com/Public/Release/ReleaseDates) and other unattended discovery routes were not dependable. Use the manual runbook below. |
| TD Securities–Melbourne Institute | 1 | 0 | 1 | None; no dependable permitted public discovery route was verified on 2026-12-22. Use the manual runbook below. |

### Actual, previous, and revision policy

Each publisher section specifies the exact table, row, label, units, statistical basis,
and prior-period vintage. The adapter never substitutes a related series, derives a
percentage from levels unless explicitly documented above, or fills a missing previous
value by inference. A source release's rows are validated and written atomically;
consensus, the release schedule, and `(indicator, reference_period)` identity are
preserved. Repeated unchanged collection does not create duplicate events or economic
value revisions.

The first automated value and every later actual/previous change create append-only
`FetchAttempt` and `ResultRevision` audit records with publisher URL, retrieval time,
parser version, evidence, and old/new values. Daily full reconciliation rechecks missing
results and the recent revision window (45 days by default), so an exhausted retry
sequence or a publisher revision can be recovered without creating a new event. Filtered
one-shots and dry-runs do not mark the global sweep complete. Operational state,
reconciliation-attempt semantics, forced refresh, and audit inspection are covered in
the [collector operations runbook](collector-operations.md#audit-and-revisions).

For any manual-only indicator or failed automated route, obtain the publisher release
through a permitted manual route, review the exact actual/previous labels and vintages,
and retain its URL and concise evidence in the batch. Never substitute a third-party
actual. Preview and apply the batch with the existing importer:

```bash
uv run python manage.py import_events events/batches/<batch>.csv --dry-run
uv run python manage.py import_events events/batches/<batch>.csv
```

The importer is all-row atomic, upserts `(indicator, reference_period)`, and never
clears a stored value with a blank cell. CSV recovery does not fabricate collector fetch
or revision evidence; the dry-run/output and committed batch are its audit trail.

## Australian Bureau of Statistics

Thirty-four of the 37 ABS catalogue indicators are automated. Release URLs use ABS's
validated reference-period archive paths. Table and workbook mappings are exact:
units, current prices versus chain volume, original versus seasonally adjusted,
monthly versus quarterly, and reference period are checked before any row is written.
A workbook URL is followed only after that workbook link is discovered on the release
page read for the event.

| Source release | Exact supported indicators | Publisher mapping and evidence |
| --- | --- | --- |
| Labour Force, Australia | `Employment Change`; `Full-Time Employment Change`; `Part-Time Employment Change`; `Unemployment Rate`; `Participation Rate` | Seasonally adjusted Key statistics and the matching direct employment-change sentence. Signed person changes are explicitly scaled to thousand-persons and cross-checked; previous employment changes come from the prior month's publisher release. If a prior release is unavailable or lacks the full-time/part-time split, the total previous is used where present and unavailable split previous values stay blank. |
| Consumer Price Index, Australia | `Consumer Price Index (MoM)`; `Consumer Price Index (YoY)`; `Consumer Price Index (Index)`; `Trimmed Mean CPI (MoM)`; `Trimmed Mean CPI (YoY)` | Monthly Table 6. All-groups original monthly/annual movements and the weighted-capital-city index are distinct from seasonally adjusted trimmed-mean analytical rows. |
| Consumer Price Index, Australia | `Consumer Price Index (QoQ)`; `Consumer Price Index (YoY, Quarterly)`; `Trimmed Mean CPI (YoY, Quarterly)` | Quarter-month releases only. The page-discovered Appendix 1a workbook supplies direct seasonally adjusted analytical quarterly percentage series for all three indicators. Monthly Table 6 and quarterly rows are never interchanged, and original-basis values are not substituted. Quarter reference dates are stored at the quarter start. |
| Wage Price Index, Australia | `Wage Price Index (QoQ)`; `Wage Price Index (YoY)` | Table 1 seasonally adjusted quarterly and annual percentage changes for the matching quarter. |
| Building Activity, Australia | `Construction Work Done (QoQ)` | Total construction work done, seasonally adjusted chain-volume quarterly percentage change. |
| Private New Capital Expenditure and Expected Investment, Australia | `Building Capital Expenditure (QoQ)`; `Plant, Machinery & Equipment Capital Expenditure (QoQ)`; `Private Capital Expenditure (QoQ)` | `Buildings and structures`; `Equipment, plant and machinery`; and `Total new capital expenditure`, seasonally adjusted current-price quarterly changes. The publisher's current title/path says **Expected Expenditure**; this existing catalogue source-release key is retained as an alias. |
| Business Indicators, Australia | `Company Gross Profits (QoQ)`; `Business Inventories (QoQ)` | Company gross operating profits (current prices) and Inventories (chain volume), both seasonally adjusted quarterly changes; the price bases are not interchanged. |
| Lending indicators | `New Owner-Occupier Loan Commitments (QoQ)` | Quarterly Lending release, number of owner-occupier dwelling commitments, seasonally adjusted quarterly change. |
| Balance of Payments and International Investment Position, Australia | `Current Account Balance` | Current account balance, seasonally adjusted current-price AUD millions, with the prior-quarter value printed by the current release. |
| Australian National Accounts: National Income, Expenditure and Product | `Net Exports Contribution to GDP Growth (QoQ)`; `Gross Domestic Product (QoQ)`; `Gross Domestic Product (YoY)`; `GDP Capital Expenditure (QoQ)`; `GDP Chain Price Index (QoQ)`; `GDP Final Consumption (QoQ)` | Exact net-exports percentage-point contribution, real GDP, total gross fixed capital formation, original GDP chain price index, and total final consumption rows. Percentage points, percentages, original/seasonally adjusted, and chain-volume bases remain distinct. |
| Monthly Household Spending Indicator | `Household Spending (MoM)`; `Household Spending (YoY)` | Current-price seasonally adjusted monthly and annual changes for the matching month. |
| International Trade in Goods | `Balance on Goods`; `Exports of Goods (MoM)`; `Imports of Goods (MoM)` | Seasonally adjusted goods-only balance in AUD millions and goods credits/debits monthly percentage changes. No services or AUD-billions conversion is used. |

### ABS exclusions

| Exact excluded indicators | Reason for manual-only maintenance |
| --- | --- |
| `Dwelling Approvals (MoM, Preliminary)`; `Dwelling Approvals (YoY, Preliminary)`; `Private Sector House Approvals (MoM, Preliminary)` | The current Building Approvals release does not unambiguously identify its estimates as preliminary. Revision wording alone does not prove the catalogue's required preliminary status, so the adapter fails closed rather than silently dropping that qualifier. |

Each ABS source release is one atomic result group, including the mixed monthly and
quarterly CPI events in a quarter-month release. Parser evidence identifies the table,
row, columns and any workbook URL. A blank previous value does not clear an existing
one, and consensus is never supplied or modified by these adapters.

## Reserve Bank of Australia

| Source release | Exact supported indicators | Publisher mapping and evidence |
| --- | --- | --- |
| RBA Credit and Money statistics | `Housing Credit (MoM)` | Financial Aggregates percentage-change table, decoded `– Housing` row and current/prior monthly columns. |
| RBA Credit and Money statistics | `Private Sector Credit (MoM)` | The same table's `Total credit` row and current/prior monthly columns. This is not the Housing row and is not calculated from levels. |
| RBA Credit and Money statistics | `Private Sector Credit (YoY)` | `Total credit`, current year-ended column. Previous comes from the prior reference month's publisher release when indexed; otherwise it is blank. |
| RBA Index of Commodity Prices | `Index of Commodity Prices (YoY, SDR)` | The release discovered through the yearly index, matching its reference month and unique headline year-percentage change **in SDR terms**. `decreased by` is stored as a negative change. |
| Statement by the Monetary Policy Board: Monetary Policy Decision | `Cash Rate Target` | A dated statement discovered through the RBA yearly media-release index. Unchanged statements print actual and previous directly; raised/lowered targets use the preceding publisher decision, including the previous year's index at a year boundary, and validate any printed basis-point change. Historical RBA wording variants, including the Exchange Settlement balances clause and statements without a basis-point phrase, are supported. |

RBA exclusions are deliberate: Personal credit, Business credit, Broad money, any
growth rate derived from levels, Australian-dollar or monthly commodity-price
changes, spot-price bulk commodity measures, the actual/interbank cash rate, and
other interest-rate targets are not aliases for the supported catalogue indicators.

The Financial Aggregates rows are returned as one atomic source-release result.
Commodity evidence includes both current and prior release URLs when previous is
filled. Cash-rate evidence likewise retains the preceding statement URL when used.

**Live-access caveat (2026-12-22):** the initial Fly production reconciliation received
HTTP 403 from the Financial Aggregates, Commodity Prices, and media-release yearly index
routes. Parser fixtures and earlier successful reads elsewhere do not prove access from
Fly. Until a current on-time production collection succeeds through these official
routes, retain reviewed CSV fallback and do not bypass the access restriction.

## Westpac–Melbourne Institute

| Source release | Exact supported indicators | Publisher mapping and evidence |
| --- | --- | --- |
| Westpac-Melbourne Institute Survey of Consumer Sentiment | `Westpac-Melbourne Institute Consumer Sentiment Index` | The stable Consumer Sentiment topic embeds Westpac's article-aggregator index. The adapter only considers entries tagged `Australian Consumer Sentiment` (video/bulletin entries are excluded), follows a discovered article for the scheduled publication date (allowing a short delay), then validates the reference month in the article's lead paragraph. Lead wording observed in 2026 releases is supported, including current-first sentences (`rose ... to 83.5 in December from 78.2 in November`), month-first sentences (`fell heavily in December, declining ...`), `edged ... higher`, and previous-first sentences (`from 78.2 in November to 80.3 in December`). Current and previous index levels must be printed explicitly; a missing previous level stays blank rather than being derived from the percentage movement. |

The topic's unrelated latest-article cards are not treated as Consumer Sentiment results, and no
article slug, PDF name, pagination URL, or private API endpoint is constructed. An inaccessible,
unreadable, delayed, or ambiguous index fails with a diagnostic and remains on the manual CSV path.

### Westpac Leading Index manual-only series

`Westpac-Melbourne Institute Leading Index of Economic Activity (6-month annualised)` is
deliberately **not registered**. The catalogue uses Westpac's published **six-month
annualised growth rate**, indicating likely activity relative to trend three to nine
months ahead; it does not use a month-on-month measure or derive one from index levels.
Actual and previous must be the explicit annualised values printed in each event's own
release, including any explicitly marked revised comparison. Later rounded or revised
values do not rewrite that release's first-published actual unless a deliberate reviewed
recovery documents the revision.

The [Leading Index topic](https://www.westpaciq.com.au/topic.leadingindex) identifies the
official topic, but its embedded article-discovery metadata could not be verified
sufficiently for a safe adapter. Continue maintaining this series through reviewed CSV
batches from the official articles. Do not construct future article slugs or substitute
Consumer Sentiment discovery rules.

## ANZ–Indeed

| Source release | Exact supported indicators | Publisher mapping and evidence |
| --- | --- | --- |
| ANZ-Indeed Australian Job Ads | `ANZ-Indeed Australian Job Ads (MoM)` | The adapter follows ANZ's media archive to its discovered year index and Job Advertisements article cards. The article must match the archive publication date and reference month. Only the headline seasonally adjusted month-on-month movement is collected; trend MoM and headline/trend annual changes are separate and are never substituted. Previous is the explicitly printed prior-month headline movement — revised or plain — using both `after`/`following` wording, e.g. `after an upwardly revised … rise`, `following a downwardly revised … decline`, or `increase was revised up … to`. The prior-month clause is read only within the same sentence as the headline, so a trend sentence's comparison (`after a 0.7 per cent fall`) is never misused. Qualitative text such as `broadly unchanged` is not numeric zero and leaves previous blank. |

Repeated standfirst text is deduplicated by value. ANZ currently has two archive URLs carrying the
same June 2026 article; same-day candidates are all read and accepted only when their actual and
previous observations agree. Conflicting content, changed card/article markup, a missing year link,
or a delayed article fails closed. No inconsistent article slug or load-more endpoint is guessed.
Manual CSV import remains the fallback for inaccessible or unsupported material.

## Australian Industry Group

| Source release | Exact supported indicators | Publisher mapping and evidence |
| --- | --- | --- |
| Australian Industry Index | `Australian Industry Index`; `Australian Performance of Construction Index` | One current-month HTML page supplies both levels: the Australian Industry Index® and Australian PCI® (Construction), in points on the release's seasonally adjusted basis. The visible release text must explicitly state a seasonally adjusted basis for the page to be accepted, including narrow construction-only collections; hidden or script text is ignored. Negative levels remain negative and monthly point movements are not mistaken for levels. The two scheduled rows are returned together and written atomically; a narrow single-indicator collection is also supported. |

The page does not print prior-month levels, so automated `previous` values remain blank and existing
stored values are not cleared. In particular, subtracting a point movement can disagree with the
prior month's first print and is forbidden. The landing page exposes only the current month, not a
monthly archive; a wrong-period page therefore fails rather than updating an older event. The
adapter reads only that HTML release and never constructs a PDF or historical report URL.
Historical or inaccessible releases remain maintainable through the manual CSV importer.

## National Australia Bank

| Source release | Exact supported indicators | Publisher mapping and evidence |
| --- | --- | --- |
| NAB Monthly Business Survey | `NAB Business Conditions`; `NAB Business Confidence` | One article-linked survey PDF supplies both signed index levels. The adapter requires the survey title/reference month and matching release or embargo date, Australia/national scope, the seasonally adjusted data note, and exactly one `Table 1: Key Monthly Business Survey Statistics` caption. Within that table it validates the three monthly column headers, each requested `Business conditions` / `Business confidence` row, and `Net balance` units. Actual is the current reference-month column; previous is the immediately preceding column in the **current** table, including any revision or rounding. Neither value is derived from narrative point changes or an earlier report's first print. |

The economic-commentary index supplies the article URL and the article supplies the full-report URL.
No numeric prefix, abbreviated month, revision suffix, or other PDF filename is constructed. The two
scheduled rows are returned together and written atomically; a narrow one-indicator collection parses
only that requested row. The stored source is the discovered PDF on NAB's validated `www.nab.com.au`
or `news.nab.com.au` host, with retrieval time, parser version, article URL, and Table 1 evidence.

NAB's visible index is incomplete and its load-more mechanism is not assumed to be an archive API.
Publisher access restrictions, an undiscoverable current article, an inaccessible PDF, or table text
that cannot be aligned unambiguously all fail closed. In those cases retain reviewed manual CSV
maintenance; the collector must not guess a document URL or substitute narrative, state, trend, or
non-seasonally-adjusted figures.

**Live-access caveat (2026-12-22):** the initial Fly production reconciliation received
HTTP 403 from NAB's economic-commentary index. Deterministic fixtures prove the parser's
behavior, not that the current NAB index → article → PDF route is reachable from Fly.
A current on-time production collection must succeed through the complete route before
this operational path is treated as proven; access failure remains on the reviewed CSV
fallback rather than weakening parser checks or bypassing the restriction.

## Cotality

| Source release | Exact supported indicators | Publisher mapping and evidence |
| --- | --- | --- |
| Cotality Home Value Index | `Cotality Home Value Index (MoM)` | The adapter follows real insights article cards and discovered pagination, validates the article's `datePublished`, then follows its full-report link on `discover.cotality.com`. The PDF cover month is the publication month and must be one month after the reference month; its `Index results as at …` date and embargo date/time must agree with the scheduled event. Actual is the `National` row under the opening dwellings table's `Month` / `Quarter` / `Annual` / `Total return` / `Median value` headers, cross-checked to the article's national HVI headline. City, combined, quarterly, annual, total-return, yield, median-value, and trend measures are not aliases. Flat or unchanged headlines are accepted only when they explicitly print `0.0%`; qualitative wording alone is never converted into a numeric zero. |

Previous is the prior reference month's **original vintage** in the PDF's `Prior month level of
revision` chart. The chart's ordered Australia/geography arrays and previous/current vintage labels
are validated so the revised current vintage cannot be substituted. If that explicit original value
is absent or unreadable, actual remains collectible and previous stays blank; the shared upsert never
clears an existing stored previous value. No value is calculated from the printed revision delta.

Article slugs, archive query parameters, HubSpot paths, and `FINAL` report filenames are never
constructed. An unavailable or ambiguous discovery path, access restriction, embargo/reference-date
inconsistency, article/PDF mismatch, or ambiguous national table fails closed to reviewed manual CSV
maintenance. The stored source is the discovered PDF, with concise article, national-table, and
vintage evidence rather than retained document content.

## TD Securities–Melbourne Institute

The single active TD-MI catalogue indicator is **manual-only**. No adapter is registered,
so it never enters the +2-minute queue, retries, or reconciliation and receives no
automated actual/previous writes.

| Exact source release | Exact excluded indicator | Manual-only reason |
| --- | --- | --- |
| `TD Securities-Melbourne Institute Inflation Gauge` | `TD Securities-Melbourne Institute Inflation Gauge (MoM)` | No dependable permitted public discovery route was verified on 2026-12-22. |

That decision does not assert additional endpoint or live-access test results, and it
does not justify constructing an unverified URL, bypassing an access restriction, or
using a third-party actual. The metadata module `events/adapters/td_mi.py` contains no
economic values and no collector registration.

### Manual recovery runbook

1. Obtain the actual publisher release through a permitted manual route. Check its exact
   title, reference month, and MoM series label; do not substitute an annual movement,
   index level, another inflation release, or a derived value.
2. Enter actual and previous only when the matching values are explicitly printed and
   reviewed. Leave an uncertain value blank rather than guessing; blank cells never
   clear stored values. Retain the publisher URL in `source_url` and concise
   release/label/period evidence in `notes`.
3. Follow [README → Adding events](../README.md#adding-events), then preview and apply
   the reviewed batch with `import_events --dry-run` followed by `import_events`, using
   the commands in the [CSV fallback](#actual-previous-and-revision-policy) above.

This path preserves event identity and atomic validation without generating collector
fetch attempts. Future automation requires a newly verified permitted discovery route
and a fresh exact-series adapter review.

## S&P Global

All six S&P Global Australian PMI indicators are **manual-only**. No adapter is registered, so their
scheduled events do not enter the +2-minute queue, retries, or reconciliation and receive no automated
actual/previous writes.

| Source release | Exact excluded indicators | Required publisher mapping for reviewed manual maintenance |
| --- | --- | --- |
| S&P Global Flash Australia PMIs | `S&P Global Manufacturing PMI (Flash)`; `S&P Global Services PMI (Flash)`; `S&P Global Composite PMI (Flash)` | One flash document carries all three headline series. Previous is the prior month's **final** value printed by S&P in the flash comparison, never the prior flash. The separate Manufacturing PMI Output Index is not the headline Manufacturing PMI. |
| S&P Global Australia Manufacturing PMI | `S&P Global Manufacturing PMI (Final)` | Manufacturing final only. Current final titles omit the word `Final`; release-calendar context and exact body labels are required to distinguish them from flash. |
| S&P Global Australia Services PMI | `S&P Global Services PMI (Final)` | Services Business Activity Index from the services-titled final release. |
| S&P Global Australia Composite PMI | `S&P Global Composite PMI (Final)` | Composite Output Index from the same services-titled final release; do not search for an assumed separate composite document. |

PMI observations are seasonally adjusted diffusion-index points, not percentages or MoM percentage
changes. Fifty is the no-change threshold. Flash and final values are separate vintages and must never
be substituted for one another.

### Permitted-access decision — 2026-12-18

Normal automated requests received **HTTP 403**, with no usable response body, for the official
[release calendar](https://www.pmi.spglobal.com/Public/Release/ReleaseDates), its non-www and
`?language=en` variants, the PMI site root, `robots.txt`, and `sitemap.xml`. The three existing
publisher press-release URLs recorded in [`events/batches/2026-12-08.csv`](../events/batches/2026-12-08.csv)
also returned HTTP 403; their opaque GUIDs were not constructed or inferred. Checked S&P product,
news, economic-indicator, and terms pages were likewise inaccessible, and the developer portal exposed
no verified Australian PMI API documentation. No official public RSS feed or alternative release index
could be verified.

These results establish that the tested unattended discovery route is not dependable; they do not claim
that every interactive browser receives the same response. Current contractual terms could not be
retrieved, so a successful HTTP response alone would not establish redistribution permission. No bot
control, authentication, paywall, or other restriction was bypassed. Future automation requires a newly
verified official discovery mechanism, or a documented licensed S&P feed/API with appropriate usage
rights, followed by a fresh adapter review.

### Manual recovery runbook

1. In a normal interactive browser, open the official release calendar and follow the actual Australian
   flash/final release links. Never construct a press-release GUID or substitute a third-party actual.
2. Validate the release title and calendar type, reference month, exact series label, and explicit
   embargo in Sydney time and UTC. Finals omit `Final` from their titles; do not classify a document
   solely by the absence of `Flash`. Keep publication month, data-collection dates, and reference month
   distinct.
3. Record actual and previous only when explicitly printed by S&P. For flash, use the printed prior
   **final** comparison. Leave a value blank when the correct release, label, or vintage cannot be read;
   blank cells never clear stored data. Keep the discovered publisher URL in `source_url` and concise
   table/label/embargo evidence in `notes`.
4. Follow [README → Adding events](../README.md#adding-events), then preview and apply a reviewed batch:

   ```bash
   uv run python manage.py import_events events/batches/<batch>.csv --dry-run
   uv run python manage.py import_events events/batches/<batch>.csv
   ```

This CSV path preserves `(indicator, reference_period)` identity, atomic validation, revision-safe
updates, and blank-never-clears semantics without generating collector fetch attempts.

## Deterministic fixtures and verification

The small fixtures in `events/fixtures/abs/`, `events/fixtures/rba/`,
`events/fixtures/westpac/`, `events/fixtures/anz/`, `events/fixtures/ai_group/`,
`events/fixtures/nab/`, and `events/fixtures/cotality/` retain only the publisher markup,
workbook cells, or generated PDF table/chart text needed by the parsers. They are derived from
verified publisher release pages, not third-party calendars. Tests use in-memory HTTP responses;
the normal test suite never contacts a publisher.

The tests cover current and previous values, revision evidence, duplicate runs,
consensus preservation, blank-never-clears behavior, multi-indicator rollback,
missing/delayed pages and downloads, malformed markup, period and unit/basis
mismatches, quarter-month CPI, year-boundary navigation, ANZ seasonally adjusted
headline versus trend/annual wording and duplicate archive articles, Westpac
current/previous lead text and observed wording variants, Ai Group negative levels
and release-basis enforcement, NAB revised Table 1 previous values and atomic rollback,
Cotality publication/reference-month differences and original-versus-revised vintages,
document discovery/access failures, malformed PDFs, S&P and TD-MI manual-only exclusions and
no-collection behavior, and exact registry timing.
