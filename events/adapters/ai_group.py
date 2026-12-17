"""Ai Group Australian Industry Index and construction levels from one HTML release."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, Comment, Tag

from ..collector import AdapterRegistry, CollectionFetchError, SourceResult, adapter_registry
from ..http import HttpClient
from ..models import Event
from ..services import PublisherResult
from .base import PublisherClient, number, retrieved_at, text
from .html_common import month_label, month_name, single_period

AI_GROUP_HOST = "www.australianindustrygroup.com.au"
AI_GROUP_ROOT = f"https://{AI_GROUP_HOST}"
INDEX_URL = f"{AI_GROUP_ROOT}/news-insights/research-economics/australian-industry-index/"
AII_RELEASE = "Australian Industry Index"
INDUSTRY_INDEX = "Australian Industry Index"
CONSTRUCTION_INDEX = "Australian Performance of Construction Index"
SUPPORTED_INDICATORS = {AII_RELEASE: frozenset({INDUSTRY_INDEX, CONSTRUCTION_INDEX})}
EXCLUDED_INDICATORS: dict[str, dict[str, str]] = {}
_HIDDEN_TAGS = frozenset({"head", "script", "style", "noscript", "template"})


class AustralianIndustryIndexAdapter:
    """Return both current levels from one release; point changes are not previous levels."""

    source_url = INDEX_URL
    parser_version = "ai-group-industry-index-v1"

    def __init__(self, *, client: HttpClient | None = None) -> None:
        self.publisher = PublisherClient(AI_GROUP_HOST, client=client)

    def collect(self, events: Sequence[Event]) -> SourceResult:
        period = single_period(events, SUPPORTED_INDICATORS[AII_RELEASE])
        page, response = self.publisher.html(self.source_url)
        self._validate_release(page, response.url, period)
        requested_names = {event.indicator.name for event in events}
        levels = {name: _read_level(page, period, name) for name in requested_names}
        results = []
        for event in events:
            name = event.indicator.name
            results.append(
                PublisherResult(
                    event.indicator,
                    period,
                    actual=levels[name],
                    previous=None,
                    evidence=(
                        f"Current release: {response.url}; {_series_label(name)} level for "
                        f"{month_name(period)}, in points on the release's seasonally adjusted "
                        "basis. No previous level is printed; the monthly point movement is not "
                        "used to derive one, so previous is left blank."
                    ),
                )
            )
        return SourceResult(
            results,
            response.url,
            retrieved_at(response),
            self.parser_version,
            notes=(
                "Australian Industry Index and Australian PCI (Construction) levels are read "
                "from the same current-month HTML release and returned together when scheduled "
                "together. Negative levels remain negative. Monthly point movements are not "
                "converted into previous levels."
            ),
        )

    def _validate_release(self, page: BeautifulSoup, response_url: str, period: date) -> None:
        expected_title = (
            f"Australian Industry Group Australian Industry Index - {month_label(period)}"
        )
        if page.title is None or text(page.title.get_text(" ")) != expected_title:
            raise CollectionFetchError(
                f"Ai Group page title is not the {month_label(period)} Industry Index release"
            )
        canonical = page.find_all("link", rel="canonical")
        if len(canonical) != 1 or not canonical[0].get("href"):
            raise CollectionFetchError("Ai Group release has no unambiguous canonical URL")
        canonical_url = self.publisher.url(response_url, canonical[0]["href"])
        if urlsplit(canonical_url).path != urlsplit(self.source_url).path:
            raise CollectionFetchError("Ai Group canonical URL is not the Industry Index page")
        release_text = _visible_text(page)
        if not re.search(r"\bon an? seasonally[ -]adjusted basis\b", release_text, re.IGNORECASE):
            raise CollectionFetchError(
                "Ai Group release does not state a seasonally adjusted basis"
            )


def _visible_text(page: BeautifulSoup) -> str:
    """Extract visible body text, excluding scripts and hidden elements."""
    pieces = []
    for node in page.find_all(string=True):
        if isinstance(node, Comment):
            continue
        parent = node.parent
        hidden = False
        for element in (parent, *parent.parents):
            if not isinstance(element, Tag):
                continue
            if element.name in _HIDDEN_TAGS:
                hidden = True
                break
            if (
                element.has_attr("hidden")
                or str(element.get("aria-hidden", "")).strip().lower() == "true"
            ):
                hidden = True
                break
            style = str(element.get("style", "")).replace(" ", "").lower()
            if "display:none" in style or "visibility:hidden" in style:
                hidden = True
                break
        if not hidden:
            pieces.append(str(node))
    return text(" ".join(pieces))


def _series_label(name: str) -> str:
    if name == INDUSTRY_INDEX:
        return "Australian Industry Index®"
    if name == CONSTRUCTION_INDEX:
        return "Australian PCI® (Construction)"
    raise CollectionFetchError("Ai Group adapter received an unsupported series")


def _read_level(page: BeautifulSoup, period: date, name: str) -> Decimal:
    current = re.escape(month_name(period))
    numeric = r"[+-]?\d+(?:\.\d+)?"
    change_phrase = r"(?P<change_phrase>[A-Za-z]+(?:\s+[A-Za-z]+){0,3}?)"
    if name == INDUSTRY_INDEX:
        patterns = (
            re.compile(
                rf"^The Australian Industry Index(?:®)?\s+{change_phrase}\s+"
                rf"(?P<change>{numeric})\s+points?\s+in {current}\s+to\s+"
                r"(?:(?:end|finish)\s+the\s+(?:year|month|quarter)\s+at\s+)?"
                rf"(?P<level>{numeric})\s+on an? seasonally[ -]adjusted basis\.$"
            ),
        )
    elif name == CONSTRUCTION_INDEX:
        suffix = (
            r"(?:\s+(?:but|and)\s+(?:was\s+)?still\s+in\s+(?:contraction|expansion))?"
            r"(?:\s*,?\s*on an? seasonally[ -]adjusted basis)?\.$"
        )
        patterns = (
            re.compile(
                rf"^The Australian PCI(?:®)?\s+\(Construction\)\s+{change_phrase}\s+"
                rf"(?P<change>{numeric})\s+points?\s+to\s+(?P<level>{numeric})\s+"
                rf"in {current}{suffix}"
            ),
            re.compile(
                rf"^The Australian PCI(?:®)?\s+\(Construction\)\s+{change_phrase}\s+"
                rf"(?P<change>{numeric})\s+points?\s+in {current}\s+to\s+"
                rf"(?P<level>{numeric}){suffix}"
            ),
        )
    else:
        raise CollectionFetchError("Ai Group adapter received an unsupported series")
    levels = set()
    for item in page.find_all(["li", "p"]):
        item_text = text(item.get_text(" "))
        for pattern in patterns:
            match = pattern.fullmatch(item_text)
            if match is not None:
                levels.add(number(match.group("level"), context=f"{_series_label(name)} level"))
    if len(levels) != 1:
        raise CollectionFetchError(
            f"expected one {_series_label(name)} level for {month_name(period)} {period.year}"
        )
    return levels.pop()


def register_adapters(
    registry: AdapterRegistry = adapter_registry, *, client: HttpClient | None = None
) -> None:
    registry.register(
        source="ai_group",
        source_release=AII_RELEASE,
        indicators=SUPPORTED_INDICATORS[AII_RELEASE],
        adapter=AustralianIndustryIndexAdapter(client=client),
    )
