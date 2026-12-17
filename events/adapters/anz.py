"""ANZ-Indeed Job Ads archive discovery and headline MoM parsing."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from django.utils import timezone

from ..collector import AdapterRegistry, CollectionFetchError, SourceResult, adapter_registry
from ..http import HttpClient
from ..models import Event
from ..services import PublisherResult
from .base import PublisherClient, number, retrieved_at, shift_month, text
from .html_common import MONTH_PATTERN, month_name, single_period

ANZ_HOST = "www.anz.com.au"
ANZ_ROOT = f"https://{ANZ_HOST}"
ARCHIVE_URL = f"{ANZ_ROOT}/newsroom/media/archive/"
JOB_ADS_RELEASE = "ANZ-Indeed Australian Job Ads"
JOB_ADS_MOM = "ANZ-Indeed Australian Job Ads (MoM)"
SUPPORTED_INDICATORS = {JOB_ADS_RELEASE: frozenset({JOB_ADS_MOM})}
EXCLUDED_INDICATORS: dict[str, dict[str, str]] = {}

_NUMERIC = r"[+-]?\d+(?:\.\d+)?"
_UNIT = r"(?:\s*%|\s*per\s*cent|\s*percent)"
_PERIOD = r"(?:m/m|month\s+on\s+month|month-on-month)"
_ACTUAL_VERB = (
    r"(?P<direction>edged up|edged down|rose|fell|increased|decreased|"
    r"declined|dropped|slipped|climbed|lifted)"
)
_YEAR_PATH = re.compile(r"^/newsroom/media/archive/(?P<year>\d{4})/$")
_ARTICLE_PATH = re.compile(r"^/newsroom/media/\d{4}/[^/]+/[^/]+/$")
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
_POSITIVE_DIRECTIONS = frozenset(
    {"rise", "rose", "increase", "increased", "edged up", "climbed", "lifted"}
)
_NEGATIVE_DIRECTIONS = frozenset(
    {
        "fall",
        "fell",
        "decrease",
        "decreased",
        "decline",
        "declined",
        "edged down",
        "dropped",
        "drop",
        "slipped",
        "slip",
    }
)


@dataclass(frozen=True)
class _ArchiveCard:
    url: str
    published: date


@dataclass(frozen=True)
class _Observation:
    actual: Decimal
    previous: Decimal | None
    previous_evidence: str


class JobAdsAdapter:
    """Collect the headline seasonally adjusted MoM series, never trend or annual rows."""

    source_url = ARCHIVE_URL
    parser_version = "anz-job-ads-v1"

    def __init__(self, *, client: HttpClient | None = None) -> None:
        self.publisher = PublisherClient(ANZ_HOST, client=client)

    def collect(self, events: Sequence[Event]) -> SourceResult:
        period = single_period(events, SUPPORTED_INDICATORS[JOB_ADS_RELEASE])
        if len(events) != 1:
            raise CollectionFetchError("Job Ads collection expects exactly one event")
        event = events[0]
        release_date = timezone.localtime(event.release_at).date()
        archive, archive_response = self.publisher.html(self.source_url)
        year_url = self._year_url(archive, release_date.year)
        year_page, year_response = self.publisher.html(year_url)
        cards = self._cards(year_url, year_page, release_date)
        if not cards:
            raise CollectionFetchError(f"ANZ archive has no Job Ads article for {release_date}")

        responses = [archive_response, year_response]
        observations = []
        for card in cards:
            page, response = self.publisher.html(card.url)
            responses.append(response)
            observations.append((card, _read_article(page, period, card.published)))
        signatures = {
            (observation.actual, observation.previous) for _card, observation in observations
        }
        if len(signatures) != 1:
            raise CollectionFetchError("ANZ archive contains conflicting same-day Job Ads releases")
        card, observation = observations[0]
        duplicate_evidence = ""
        if len(observations) > 1:
            duplicates = ", ".join(item.url for item, _observation in observations[1:])
            duplicate_evidence = f" Identical duplicate archive content: {duplicates}."
        previous_evidence = observation.previous_evidence + duplicate_evidence
        return SourceResult(
            [
                PublisherResult(
                    event.indicator,
                    period,
                    actual=observation.actual,
                    previous=observation.previous,
                    evidence=(
                        f"Current release: {card.url}; headline ANZ-Indeed Australian Job Ads "
                        f"{month_name(period)} MoM sentence, distinct from trend and annual "
                        f"figures. Previous: {previous_evidence}."
                    ),
                )
            ],
            card.url,
            retrieved_at(*responses),
            self.parser_version,
            notes=(
                "Headline seasonally adjusted month-on-month Job Ads movement. Trend and annual "
                "changes are excluded. Previous is the explicitly printed revised prior-month "
                "headline movement when available; it is never inferred from a change or from "
                "qualitative wording such as 'broadly unchanged'."
            ),
        )

    def _year_url(self, archive: BeautifulSoup, year: int) -> str:
        urls = set()
        for anchor in archive.find_all("a", href=True):
            match = _YEAR_PATH.fullmatch(urlsplit(anchor["href"]).path)
            if match is not None and int(match.group("year")) == year:
                urls.add(self.publisher.url(self.source_url, anchor["href"]))
        if len(urls) == 1:
            return urls.pop()
        if urls:
            raise CollectionFetchError(f"ambiguous ANZ media archive links for {year}")
        raise CollectionFetchError(f"ANZ media archive has no discovered year index for {year}")

    def _cards(self, year_url: str, page: BeautifulSoup, release_date: date) -> list[_ArchiveCard]:
        cards = {}
        for article in page.find_all("article"):
            tags = [
                anchor
                for anchor in article.find_all("a", href=True)
                if text(anchor.get("aria-label")) == "Article tag: Job Advertisements"
            ]
            if not tags:
                continue
            links = article.find_all("a", class_="article-list-wrapper__item-link", href=True)
            dates = article.find_all(class_="article-list-wrapper__item-date")
            if len(tags) != 1 or len(links) != 1 or len(dates) != 1:
                raise CollectionFetchError("ANZ Job Ads archive card has changed markup")
            if tags[0]["href"] != links[0]["href"]:
                raise CollectionFetchError("ANZ Job Ads archive card links do not agree")
            try:
                published = datetime.strptime(text(dates[0].get_text(" ")), "%Y-%m-%d %H:%M").date()
            except ValueError as exc:
                raise CollectionFetchError("ANZ Job Ads archive card has an invalid date") from exc
            if not release_date <= published <= release_date + timedelta(days=7):
                continue
            url = self.publisher.url(year_url, links[0]["href"])
            if not _ARTICLE_PATH.fullmatch(urlsplit(url).path):
                raise CollectionFetchError("ANZ Job Ads archive link is not a media article")
            cards.setdefault(url, _ArchiveCard(url, published))
        return list(cards.values())


def _read_article(page: BeautifulSoup, period: date, published: date) -> _Observation:
    headings = page.find_all("h1", class_="article-hub__banner-title")
    tags = page.find_all("p", class_="article-hub__banner-tag")
    dates = page.find_all("p", class_="article-hub__banner-publish-date")
    if len(headings) != 1 or not text(headings[0].get_text(" ")):
        raise CollectionFetchError("ANZ Job Ads article has no unambiguous title")
    if len(tags) != 1 or text(tags[0].get_text(" ")) != "Job Advertisements":
        raise CollectionFetchError("ANZ article is not tagged Job Advertisements")
    if len(dates) != 1:
        raise CollectionFetchError("ANZ Job Ads article has no unambiguous publication date")
    try:
        article_date = datetime.strptime(text(dates[0].get_text(" ")), "%Y-%m-%d %H:%M").date()
    except ValueError as exc:
        raise CollectionFetchError("ANZ Job Ads article date is invalid") from exc
    if article_date != published:
        raise CollectionFetchError("ANZ Job Ads article date does not match its archive card")

    current = month_name(period)
    previous_month = month_name(shift_month(period, -1))
    actual_pattern = re.compile(
        r"ANZ-Indeed Australian Job Ads\s+"
        rf"{_ACTUAL_VERB}\s+"
        r"(?:(?:by|a seasonally adjusted)\s+)*"
        rf"(?P<value>{_NUMERIC}){_UNIT}\s+{_PERIOD}\s+in (?P<month>{MONTH_PATTERN})\b"
    )
    previous_patterns = _previous_patterns(previous_month)
    actuals = set()
    previous_values = set()
    revised_previous = False
    for paragraph in page.find_all("p"):
        paragraph_text = text(paragraph.get_text(" "))
        for sentence in _SENTENCE_SPLIT.split(paragraph_text):
            match = actual_pattern.search(sentence)
            if match is None or match.group("month") != current:
                continue
            actuals.add(
                _movement(match.group("value"), match.group("direction"), "ANZ Job Ads actual")
            )
            rest = sentence[match.end() :].strip()
            if not re.match(r"^,?\s*(?:after|following)\b", rest, re.IGNORECASE):
                continue
            if not re.search(rf"\b{re.escape(previous_month)}\b", rest, re.IGNORECASE):
                continue
            parsed = _parse_previous(rest, previous_patterns)
            if parsed is None:
                raise CollectionFetchError(
                    "ANZ Job Ads revised previous-month wording is not unambiguous"
                )
            value, was_revised = parsed
            previous_values.add(value)
            revised_previous = revised_previous or was_revised
    if len(actuals) != 1:
        raise CollectionFetchError(f"expected one unambiguous ANZ Job Ads MoM value for {current}")
    if len(previous_values) > 1:
        raise CollectionFetchError("ANZ Job Ads revised previous-month wording is not unambiguous")
    previous = previous_values.pop() if previous_values else None
    if previous is None:
        previous_evidence = (
            "no numeric prior-month headline movement is printed; previous left blank"
        )
    elif revised_previous:
        previous_evidence = (
            f"the same headline explicitly prints the revised {previous_month} movement"
        )
    else:
        previous_evidence = (
            f"the same headline explicitly prints the {previous_month} prior-month movement"
        )
    return _Observation(actuals.pop(), previous, previous_evidence)


def _previous_patterns(previous_month: str) -> tuple[tuple[re.Pattern[str], bool], ...]:
    month = re.escape(previous_month)
    prefix = r"^\s*,?\s*(?:after|following)\s+"
    return (
        (
            re.compile(
                rf"{prefix}(?:an? |the )?"
                rf"(?P<revision>(?:(?:upwardly|downwardly|upwards|downwards) )?(?:revised )?)?"
                rf"(?:(?:strong|weak|small|large|sharp|marginal|slight|modest|further) ){{0,2}}"
                rf"(?P<value>{_NUMERIC}){_UNIT}\s+{_PERIOD}\s+"
                rf"(?P<direction>rise|increase|fall|decrease|decline)\s+in\s+{month}\b"
            ),
            False,
        ),
        (
            re.compile(
                rf"{prefix}(?P<month>{month})[’']s\s+"
                r"(?P<direction>rise|increase|fall|decrease|decline)\s+was\s+"
                r"(?:(?:upwardly|downwardly|upwards|downwards) )?"
                r"revised(?:\s+(?:up|down))?(?:\s+marginally)?\s+to\s+"
                rf"(?P<value>{_NUMERIC}){_UNIT}\s+{_PERIOD}\b"
            ),
            True,
        ),
    )


def _parse_previous(
    rest: str, patterns: tuple[tuple[re.Pattern[str], bool], ...]
) -> tuple[Decimal, bool] | None:
    for pattern, forced_revision in patterns:
        match = pattern.match(rest)
        if match is None:
            continue
        value = _movement(match.group("value"), match.group("direction"), "ANZ Job Ads previous")
        revised = forced_revision or bool(match.groupdict().get("revision"))
        return value, revised
    return None


def _movement(raw: str, direction: str, context: str) -> Decimal:
    value = number(raw, context=context)
    if value < 0:
        raise CollectionFetchError(f"{context} directional magnitude must not be negative")
    if direction in _POSITIVE_DIRECTIONS:
        return value
    if direction in _NEGATIVE_DIRECTIONS:
        return -value
    raise CollectionFetchError(f"{context} has an unrecognised direction")


def register_adapters(
    registry: AdapterRegistry = adapter_registry, *, client: HttpClient | None = None
) -> None:
    registry.register(
        source="anz",
        source_release=JOB_ADS_RELEASE,
        indicators=SUPPORTED_INDICATORS[JOB_ADS_RELEASE],
        adapter=JobAdsAdapter(client=client),
    )
