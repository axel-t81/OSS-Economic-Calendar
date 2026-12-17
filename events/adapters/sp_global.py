"""Evidence-based manual-only decision for S&P Global Australian PMI releases.

On 2026-12-18 the official release calendar, site discovery files, and existing
publisher press-release URLs returned HTTP 403 to normal automated requests. No
official public RSS/API or alternative release index could be verified. No GUID
construction or access-control workaround is permitted, so this module exports
support metadata only and deliberately has no collector registration.
"""

FLASH_RELEASE = "S&P Global Flash Australia PMIs"
MANUFACTURING_FINAL_RELEASE = "S&P Global Australia Manufacturing PMI"
SERVICES_FINAL_RELEASE = "S&P Global Australia Services PMI"
COMPOSITE_FINAL_RELEASE = "S&P Global Australia Composite PMI"

SUPPORTED_INDICATORS: dict[str, frozenset[str]] = {}

_MANUAL_REASON = (
    "Manual-only as of 2026-12-18: S&P Global's official release calendar, "
    "robots.txt, sitemap.xml, and existing publisher press-release URLs returned "
    "HTTP 403 to normal automated requests. No dependable official public "
    "discovery alternative was verified; press-release GUIDs must not be guessed "
    "and access restrictions must not be bypassed. Maintain reviewed values from "
    "the publisher release through the documented CSV recovery path."
)

EXCLUDED_INDICATORS: dict[str, dict[str, str]] = {
    FLASH_RELEASE: {
        name: _MANUAL_REASON
        for name in (
            "S&P Global Manufacturing PMI (Flash)",
            "S&P Global Services PMI (Flash)",
            "S&P Global Composite PMI (Flash)",
        )
    },
    MANUFACTURING_FINAL_RELEASE: {"S&P Global Manufacturing PMI (Final)": _MANUAL_REASON},
    SERVICES_FINAL_RELEASE: {"S&P Global Services PMI (Final)": _MANUAL_REASON},
    COMPOSITE_FINAL_RELEASE: {"S&P Global Composite PMI (Final)": _MANUAL_REASON},
}
