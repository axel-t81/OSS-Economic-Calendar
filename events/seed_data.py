"""Catalogue of tracked indicators, loaded by `manage.py seed_indicators`.

Names are source-faithful (the publishing organisation's own terminology), not
calendar-isms. `standard_name` holds the generic, country-agnostic concept so
indicators can be compared across countries once non-AU calendars exist.

Fields: name, standard_name, frequency, measure, unit, source, source_release,
notes (optional). `is_active` is deliberately absent — reseeding must never
reactivate an indicator the maintainer has retired.

RENAMED and RETIRED keep the catalogue reproducible on a database that already
holds rows: RENAMED moves an existing row to a corrected name, and RETIRED
deactivates rows that have been dropped from the catalogue.
"""

ABSLF = "Labour Force, Australia"
CPI = "Consumer Price Index, Australia"
TRADE = "International Trade in Goods"
LENDING = "Lending indicators"
AII = "Australian Industry Index"
RBA_ICP = "RBA Index of Commodity Prices"
RBA_DECISION = "Statement by the Monetary Policy Board: Monetary Policy Decision"
NAB_SURVEY = "NAB Monthly Business Survey"
JOB_ADS = "ANZ-Indeed Australian Job Ads"
SENTIMENT = "Westpac-Melbourne Institute Survey of Consumer Sentiment"
UNDERLYING_CPI_NOTE = (
    "Underlying inflation measure published within the ABS monthly CPI release; "
    "formerly RBA-calculated (quarterly)."
)
QUARTERLY_CPI_NOTE = (
    "Quarterly figure, published inside the monthly CPI release when the March, "
    "June, September and December months are released."
)
TRADE_NOTE = (
    "Goods only: the ABS stopped publishing services trade monthly after the "
    "September 2023 reference month."
)


def _indicator(
    name: str,
    standard_name: str,
    frequency: str,
    measure: str,
    unit: str,
    source: str,
    source_release: str,
    notes: str = "",
) -> dict:
    return {
        "name": name,
        "standard_name": standard_name,
        "frequency": frequency,
        "measure": measure,
        "unit": unit,
        "source": source,
        "source_release": source_release,
        "notes": notes,
    }


MONTHLY = "monthly"
QUARTERLY = "quarterly"
IRREGULAR = "irregular"
ABS = "abs"
RBA = "rba"
NAB = "nab"
ANZ = "anz"
PCT = "%"

INDICATORS: list[dict] = [
    # --- ABS Labour Force (monthly) ---
    _indicator("Employment Change", "Employment Change", MONTHLY, "mom", "k persons", ABS, ABSLF),
    _indicator(
        "Full-Time Employment Change",
        "Full-Time Employment Change",
        MONTHLY,
        "mom",
        "k persons",
        ABS,
        ABSLF,
    ),
    _indicator(
        "Part-Time Employment Change",
        "Part-Time Employment Change",
        MONTHLY,
        "mom",
        "k persons",
        ABS,
        ABSLF,
    ),
    _indicator("Unemployment Rate", "Unemployment Rate", MONTHLY, "level", PCT, ABS, ABSLF),
    _indicator("Participation Rate", "Participation Rate", MONTHLY, "level", PCT, ABS, ABSLF),
    # --- ABS CPI (monthly; a complete monthly CPI since November 2025) ---
    _indicator("Consumer Price Index (MoM)", "CPI (MoM)", MONTHLY, "mom", PCT, ABS, CPI),
    _indicator("Consumer Price Index (YoY)", "CPI (YoY)", MONTHLY, "yoy", PCT, ABS, CPI),
    _indicator("Consumer Price Index (Index)", "CPI (Index)", MONTHLY, "level", "index", ABS, CPI),
    _indicator(
        "Trimmed Mean CPI (MoM)",
        "CPI Trimmed Mean (MoM)",
        MONTHLY,
        "mom",
        PCT,
        ABS,
        CPI,
        UNDERLYING_CPI_NOTE,
    ),
    _indicator(
        "Trimmed Mean CPI (YoY)",
        "CPI Trimmed Mean (YoY)",
        MONTHLY,
        "yoy",
        PCT,
        ABS,
        CPI,
        UNDERLYING_CPI_NOTE,
    ),
    # --- ABS CPI (quarterly figures, published within the monthly release) ---
    _indicator(
        "Consumer Price Index (QoQ)",
        "CPI (QoQ)",
        QUARTERLY,
        "qoq",
        PCT,
        ABS,
        CPI,
        QUARTERLY_CPI_NOTE,
    ),
    _indicator(
        "Consumer Price Index (YoY, Quarterly)",
        "CPI (YoY, Quarterly)",
        QUARTERLY,
        "yoy",
        PCT,
        ABS,
        CPI,
        QUARTERLY_CPI_NOTE,
    ),
    _indicator(
        "Trimmed Mean CPI (YoY, Quarterly)",
        "CPI Trimmed Mean (YoY, Quarterly)",
        QUARTERLY,
        "yoy",
        PCT,
        ABS,
        CPI,
        QUARTERLY_CPI_NOTE,
    ),
    # --- ABS Wage Price Index (quarterly) ---
    _indicator(
        "Wage Price Index (QoQ)",
        "Wage Growth (QoQ)",
        QUARTERLY,
        "qoq",
        PCT,
        ABS,
        "Wage Price Index, Australia",
    ),
    _indicator(
        "Wage Price Index (YoY)",
        "Wage Growth (YoY)",
        QUARTERLY,
        "yoy",
        PCT,
        ABS,
        "Wage Price Index, Australia",
    ),
    # --- ABS Building Activity (quarterly) ---
    _indicator(
        "Construction Work Done (QoQ)",
        "Construction Output (QoQ)",
        QUARTERLY,
        "qoq",
        PCT,
        ABS,
        "Building Activity, Australia",
    ),
    # --- ABS Private New Capital Expenditure (quarterly) ---
    _indicator(
        "Building Capital Expenditure (QoQ)",
        "Capital Expenditure: Buildings (QoQ)",
        QUARTERLY,
        "qoq",
        PCT,
        ABS,
        "Private New Capital Expenditure and Expected Investment, Australia",
    ),
    _indicator(
        "Plant, Machinery & Equipment Capital Expenditure (QoQ)",
        "Capital Expenditure: Equipment (QoQ)",
        QUARTERLY,
        "qoq",
        PCT,
        ABS,
        "Private New Capital Expenditure and Expected Investment, Australia",
    ),
    _indicator(
        "Private Capital Expenditure (QoQ)",
        "Private Capital Expenditure (QoQ)",
        QUARTERLY,
        "qoq",
        PCT,
        ABS,
        "Private New Capital Expenditure and Expected Investment, Australia",
    ),
    # --- ABS Business Indicators (quarterly) ---
    _indicator(
        "Company Gross Profits (QoQ)",
        "Corporate Profits (QoQ)",
        QUARTERLY,
        "qoq",
        PCT,
        ABS,
        "Business Indicators, Australia",
    ),
    _indicator(
        "Business Inventories (QoQ)",
        "Business Inventories (QoQ)",
        QUARTERLY,
        "qoq",
        PCT,
        ABS,
        "Business Indicators, Australia",
    ),
    # --- ABS Lending indicators (quarterly) ---
    _indicator(
        "New Owner-Occupier Loan Commitments (QoQ)",
        "Home Loans (QoQ)",
        QUARTERLY,
        "qoq",
        PCT,
        ABS,
        LENDING,
        "Number of commitments for dwellings, seasonally adjusted.",
    ),
    # --- ABS Balance of Payments (quarterly) ---
    _indicator(
        "Current Account Balance",
        "Current Account",
        QUARTERLY,
        "level",
        "AUD m",
        ABS,
        "Balance of Payments and International Investment Position, Australia",
    ),
    # --- ABS National Accounts (quarterly) ---
    _indicator(
        "Net Exports Contribution to GDP Growth (QoQ)",
        "Net Exports Contribution to GDP",
        QUARTERLY,
        "qoq",
        "pp",
        ABS,
        "Australian National Accounts: National Income, Expenditure and Product",
    ),
    _indicator(
        "Gross Domestic Product (QoQ)",
        "GDP Growth (QoQ)",
        QUARTERLY,
        "qoq",
        PCT,
        ABS,
        "Australian National Accounts: National Income, Expenditure and Product",
    ),
    _indicator(
        "Gross Domestic Product (YoY)",
        "GDP Growth (YoY)",
        QUARTERLY,
        "yoy",
        PCT,
        ABS,
        "Australian National Accounts: National Income, Expenditure and Product",
    ),
    _indicator(
        "GDP Capital Expenditure (QoQ)",
        "GDP Capital Expenditure (QoQ)",
        QUARTERLY,
        "qoq",
        PCT,
        ABS,
        "Australian National Accounts: National Income, Expenditure and Product",
    ),
    _indicator(
        "GDP Chain Price Index (QoQ)",
        "GDP Deflator (QoQ)",
        QUARTERLY,
        "qoq",
        PCT,
        ABS,
        "Australian National Accounts: National Income, Expenditure and Product",
    ),
    _indicator(
        "GDP Final Consumption (QoQ)",
        "GDP Final Consumption (QoQ)",
        QUARTERLY,
        "qoq",
        PCT,
        ABS,
        "Australian National Accounts: National Income, Expenditure and Product",
    ),
    # --- ABS Building Approvals (monthly) ---
    _indicator(
        "Dwelling Approvals (MoM, Preliminary)",
        "Building Permits (MoM)",
        MONTHLY,
        "mom",
        PCT,
        ABS,
        "Building Approvals, Australia",
    ),
    _indicator(
        "Dwelling Approvals (YoY, Preliminary)",
        "Building Permits (YoY)",
        MONTHLY,
        "yoy",
        PCT,
        ABS,
        "Building Approvals, Australia",
    ),
    _indicator(
        "Private Sector House Approvals (MoM, Preliminary)",
        "House Approvals (MoM)",
        MONTHLY,
        "mom",
        PCT,
        ABS,
        "Building Approvals, Australia",
    ),
    # --- ABS Monthly Household Spending Indicator (monthly) ---
    _indicator(
        "Household Spending (MoM)",
        "Household Spending (MoM)",
        MONTHLY,
        "mom",
        PCT,
        ABS,
        "Monthly Household Spending Indicator",
    ),
    _indicator(
        "Household Spending (YoY)",
        "Household Spending (YoY)",
        MONTHLY,
        "yoy",
        PCT,
        ABS,
        "Monthly Household Spending Indicator",
    ),
    # --- ABS International Trade in Goods (monthly; goods only) ---
    _indicator(
        "Balance on Goods", "Trade Balance", MONTHLY, "level", "AUD m", ABS, TRADE, TRADE_NOTE
    ),
    _indicator(
        "Exports of Goods (MoM)", "Exports (MoM)", MONTHLY, "mom", PCT, ABS, TRADE, TRADE_NOTE
    ),
    _indicator(
        "Imports of Goods (MoM)", "Imports (MoM)", MONTHLY, "mom", PCT, ABS, TRADE, TRADE_NOTE
    ),
    # --- RBA (monthly) ---
    _indicator(
        "Housing Credit (MoM)",
        "Housing Credit (MoM)",
        MONTHLY,
        "mom",
        PCT,
        RBA,
        "RBA Credit and Money statistics",
    ),
    _indicator(
        "Private Sector Credit (MoM)",
        "Private Sector Credit (MoM)",
        MONTHLY,
        "mom",
        PCT,
        RBA,
        "RBA Credit and Money statistics",
    ),
    _indicator(
        "Private Sector Credit (YoY)",
        "Private Sector Credit (YoY)",
        MONTHLY,
        "yoy",
        PCT,
        RBA,
        "RBA Credit and Money statistics",
    ),
    _indicator(
        "Index of Commodity Prices (YoY, SDR)",
        "Commodity Price Index (YoY)",
        MONTHLY,
        "yoy",
        PCT,
        RBA,
        RBA_ICP,
        "Year-percentage change in SDR terms, the RBA's headline basis. The release "
        "also publishes an Australian dollar basis.",
    ),
    # --- RBA (eight scheduled Board meetings a year) ---
    _indicator(
        "Cash Rate Target",
        "Policy Rate",
        IRREGULAR,
        "level",
        PCT,
        RBA,
        RBA_DECISION,
        "Set at the Board's decision, released after each of its eight scheduled meetings a year.",
    ),
    # --- Westpac-Melbourne Institute (monthly) ---
    _indicator(
        "Westpac-Melbourne Institute Consumer Sentiment Index",
        "Consumer Sentiment",
        MONTHLY,
        "level",
        "index",
        "westpac_mi",
        SENTIMENT,
    ),
    # --- NAB (monthly) ---
    _indicator(
        "NAB Business Conditions",
        "Business Conditions",
        MONTHLY,
        "level",
        "index",
        NAB,
        NAB_SURVEY,
        "Reported in index points.",
    ),
    _indicator(
        "NAB Business Confidence",
        "Business Confidence",
        MONTHLY,
        "level",
        "index",
        NAB,
        NAB_SURVEY,
        "Reported in index points.",
    ),
    # --- ANZ (monthly) ---
    _indicator(
        "ANZ-Indeed Australian Job Ads (MoM)",
        "Job Advertisements (MoM)",
        MONTHLY,
        "mom",
        PCT,
        ANZ,
        JOB_ADS,
    ),
    # --- S&P Global PMIs (monthly) ---
    _indicator(
        "S&P Global Manufacturing PMI (Flash)",
        "Manufacturing PMI (Flash)",
        MONTHLY,
        "level",
        "index",
        "sp_global",
        "S&P Global Flash Australia PMIs",
    ),
    _indicator(
        "S&P Global Services PMI (Flash)",
        "Services PMI (Flash)",
        MONTHLY,
        "level",
        "index",
        "sp_global",
        "S&P Global Flash Australia PMIs",
    ),
    _indicator(
        "S&P Global Composite PMI (Flash)",
        "Composite PMI (Flash)",
        MONTHLY,
        "level",
        "index",
        "sp_global",
        "S&P Global Flash Australia PMIs",
    ),
    _indicator(
        "S&P Global Manufacturing PMI (Final)",
        "Manufacturing PMI",
        MONTHLY,
        "level",
        "index",
        "sp_global",
        "S&P Global Australia Manufacturing PMI",
    ),
    _indicator(
        "S&P Global Services PMI (Final)",
        "Services PMI",
        MONTHLY,
        "level",
        "index",
        "sp_global",
        "S&P Global Australia Services PMI",
    ),
    _indicator(
        "S&P Global Composite PMI (Final)",
        "Composite PMI",
        MONTHLY,
        "level",
        "index",
        "sp_global",
        "S&P Global Australia Composite PMI",
    ),
    # --- Ai Group (monthly) ---
    _indicator(
        "Australian Performance of Construction Index",
        "Construction PMI",
        MONTHLY,
        "level",
        "index",
        "ai_group",
        AII,
        "Construction sub-index (Australian PCI), reported within the monthly "
        "Australian Industry Index.",
    ),
    _indicator(
        "Australian Industry Index",
        "Industry Activity Index",
        MONTHLY,
        "level",
        "index",
        "ai_group",
        AII,
        "Points around zero: positive is expansion, negative is contraction.",
    ),
    # --- Other monthly ---
    _indicator(
        "Westpac-Melbourne Institute Leading Index of Economic Activity (6-month annualised)",
        "Leading Economic Index (6-month annualised)",
        MONTHLY,
        "6m_ann",
        PCT,
        "westpac_mi",
        "Westpac-Melbourne Institute Leading Index of Economic Activity",
        "Westpac's six-month annualised growth rate relative to trend, not a MoM change.",
    ),
    _indicator(
        "TD Securities-Melbourne Institute Inflation Gauge (MoM)",
        "Inflation Gauge (MoM)",
        MONTHLY,
        "mom",
        PCT,
        "td_mi",
        "TD Securities-Melbourne Institute Inflation Gauge",
    ),
    _indicator(
        "Cotality Home Value Index (MoM)",
        "House Price Index (MoM)",
        MONTHLY,
        "mom",
        PCT,
        "cotality",
        "Cotality Home Value Index",
    ),
]

# Corrected names for rows that already exist under an old name, keyed by the
# old name. The row keeps its slug and its events.
RENAMED: dict[str, str] = {
    "Balance on Goods and Services": "Balance on Goods",
    "Exports of Goods and Services (MoM)": "Exports of Goods (MoM)",
    "Imports of Goods and Services (MoM)": "Imports of Goods (MoM)",
    "Commodity Price Index (YoY)": "Index of Commodity Prices (YoY, SDR)",
    "Westpac-Melbourne Institute Leading Index of Economic Activity (MoM)": (
        "Westpac-Melbourne Institute Leading Index of Economic Activity (6-month annualised)"
    ),
}

# Dropped from the catalogue. Existing rows are deactivated, never deleted, so
# their event history is kept.
RETIRED: tuple[str, ...] = (
    "Weighted Median CPI (MoM)",
    "Weighted Median CPI (YoY)",
    "Australian Performance of Manufacturing Index",
)
