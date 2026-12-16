# Publisher result support

The collector has an explicit allow-list: an indicator is automated only when its
exact catalogue name and `source_release` are registered below. Every actual and
previous value comes from the publisher's own release. A missing, delayed, changed,
or ambiguous current release fails the whole source-release update and leaves stored
values unchanged. If an optional prior-period source needed only for `previous` is
unavailable, the current actual is still collected, `previous` is left blank (an
existing stored previous value is never cleared), and the evidence notes why.
Exclusions remain maintainable through the committed CSV importer.

Every registered event becomes due at Sydney `release_at + 2 minutes`. The normal
bounded retries and independent daily reconciliation then apply as described in the
[README](../README.md#automated-result-collection).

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

## Deterministic fixtures and verification

The small fixtures in `events/fixtures/abs/` and `events/fixtures/rba/` retain only
the publisher markup or workbook cells needed by the parsers. They are derived from
verified ABS/RBA release pages, not third-party calendars. Tests use in-memory HTTP
responses; the normal test suite never contacts a publisher.

The tests cover current and previous values, revision evidence, duplicate runs,
consensus preservation, blank-never-clears behavior, multi-indicator rollback,
missing/delayed pages and downloads, malformed markup, period and unit/basis
mismatches, quarter-month CPI, year-boundary navigation, and exact registry timing.
