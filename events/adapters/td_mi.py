"""Manual-only support metadata for the TD-MI monthly Inflation Gauge.

No dependable permitted public discovery route was verified on 2026-12-22. This
module deliberately exports support metadata only: it does not register a
collector or provide economic values. Reviewed values from a manually obtained
publisher release remain maintainable through the existing CSV importer.
"""

INFLATION_GAUGE_RELEASE = "TD Securities-Melbourne Institute Inflation Gauge"
INFLATION_GAUGE_MOM = "TD Securities-Melbourne Institute Inflation Gauge (MoM)"

SUPPORTED_INDICATORS: dict[str, frozenset[str]] = {}

_MANUAL_REASON = (
    "Manual-only as of 2026-12-22: no dependable permitted public discovery route "
    "was verified. Do not construct an unverified release URL, bypass access "
    "restrictions, or substitute a third-party actual. Import reviewed values from "
    "a manually obtained publisher release through the documented CSV dry-run and "
    "import path."
)

EXCLUDED_INDICATORS: dict[str, dict[str, str]] = {
    INFLATION_GAUGE_RELEASE: {INFLATION_GAUGE_MOM: _MANUAL_REASON}
}
