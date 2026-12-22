"""Westpac Consumer Sentiment discovery and strict index-level parsing."""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal

from bs4 import BeautifulSoup
from django.utils import timezone

from ..collector import AdapterRegistry, CollectionFetchError, SourceResult, adapter_registry
from ..http import HttpClient
from ..models import Event
from ..services import PublisherResult
from .base import PublisherClient, number, retrieved_at, shift_month, text
from .html_common import month_name, single_period

WESTPAC_HOST = "www.westpaciq.com.au"
WESTPAC_ROOT = f"https://{WESTPAC_HOST}"
TOPIC_URL = f"{WESTPAC_ROOT}/topic.consumersentiment"
SENTIMENT_RELEASE = "Westpac-Melbourne Institute Survey of Consumer Sentiment"
SENTIMENT_INDEX = "Westpac-Melbourne Institute Consumer Sentiment Index"
LEADING_RELEASE = "Westpac-Melbourne Institute Leading Index of Economic Activity"
LEADING_ANNUALISED = (
    "Westpac-Melbourne Institute Leading Index of Economic Activity (6-month annualised)"
)

SUPPORTED_INDICATORS = {SENTIMENT_RELEASE: frozenset({SENTIMENT_INDEX})}
EXCLUDED_INDICATORS = {
    LEADING_RELEASE: {
        LEADING_ANNUALISED: (
            "The catalogue now matches Westpac's six-month annualised growth measure, "
            "but dependable automated discovery is unverified. Maintain reviewed values "
            "from official releases through the documented CSV recovery path."
        )
    }
}

_NUMERIC = r"[+-]?\d+(?:\.\d+)?"
_PERCENT = r"(?:\s*%|\s*per\s*cent|\s*percent)"
_JSON_LITERAL = re.compile(r"\bvar\s+JSONobject\s*=\s*('(?:\\.|[^'\\])*')\s*;", re.DOTALL)
_ARTICLE_PATH = re.compile(r"^/economics/[a-z0-9/_-]+/?$")
_CONSUMER_SENTIMENT_TAG = "Australian Consumer Sentiment"


class ConsumerSentimentAdapter:
    """Collect one sentiment release discovered in the topic's embedded article index."""

    source_url = TOPIC_URL
    parser_version = "westpac-consumer-sentiment-v1"

    def __init__(self, *, client: HttpClient | None = None) -> None:
        self.publisher = PublisherClient(WESTPAC_HOST, client=client)

    def collect(self, events: Sequence[Event]) -> SourceResult:
        period = single_period(events, SUPPORTED_INDICATORS[SENTIMENT_RELEASE])
        if len(events) != 1:
            raise CollectionFetchError("Consumer Sentiment collection expects exactly one event")
        event = events[0]
        release_date = timezone.localtime(event.release_at).date()
        topic, topic_response = self.publisher.html(self.source_url)
        article_url = self._article_url(topic, release_date)
        page, article_response = self.publisher.html(article_url)
        actual, previous = _read_lead(page, period)
        previous_evidence = (
            f"the same lead explicitly prints {month_name(shift_month(period, -1))}'s level"
            if previous is not None
            else "no previous level is printed; previous left blank"
        )
        return SourceResult(
            [
                PublisherResult(
                    event.indicator,
                    period,
                    actual=actual,
                    previous=previous,
                    evidence=(
                        f"Current release: {article_url}; unique Consumer Sentiment lead paragraph "
                        f"for {month_name(period)}. Previous: {previous_evidence}."
                    ),
                )
            ],
            article_url,
            retrieved_at(topic_response, article_response),
            self.parser_version,
            notes=(
                "Westpac-Melbourne Institute Consumer Sentiment index levels. The article was "
                "discovered in the Consumer Sentiment topic's embedded publisher index; no "
                "article or PDF URL was constructed. Previous is never derived from the monthly "
                "percentage movement."
            ),
        )

    def _article_url(self, topic: BeautifulSoup, release_date: date) -> str:
        urls = set()
        found_index = False
        saw_index_marker = False
        for script in topic.find_all("script"):
            content = script.string or script.get_text()
            if "articleAggregator" not in content:
                continue
            saw_index_marker = True
            match = _JSON_LITERAL.search(content)
            if match is None:
                continue
            try:
                literal = ast.literal_eval(match.group(1))
                payload = json.loads(literal)
            except (SyntaxError, ValueError, TypeError, json.JSONDecodeError) as exc:
                raise CollectionFetchError("Westpac topic article index is not valid JSON") from exc
            rows = payload.get("articleAggregator") if isinstance(payload, dict) else None
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise CollectionFetchError("Westpac topic article index has an invalid row shape")
            found_index = True
            for row in rows:
                path = row.get("articlePath")
                if (
                    row.get("publicationTag") != _CONSUMER_SENTIMENT_TAG
                    or row.get("primarytag") != "consumersentiment"
                    or row.get("tagUrl") != "/topic.consumersentiment"
                    or not isinstance(path, str)
                    or not _ARTICLE_PATH.fullmatch(path)
                ):
                    continue
                try:
                    published_at = datetime.fromisoformat(row["publishdate"])
                    if timezone.is_naive(published_at):
                        raise ValueError("publication date must be timezone-aware")
                    published = timezone.localtime(published_at).date()
                except (KeyError, TypeError, ValueError) as exc:
                    raise CollectionFetchError(
                        "Westpac Consumer Sentiment index entry has an invalid publication date"
                    ) from exc
                if release_date <= published <= release_date + timedelta(days=7):
                    urls.add(self.publisher.url(self.source_url, path))
        if not found_index:
            if saw_index_marker:
                raise CollectionFetchError("Westpac topic article index is not readable")
            raise CollectionFetchError("Westpac topic has no embedded article index")
        if len(urls) == 1:
            return urls.pop()
        if urls:
            raise CollectionFetchError(
                f"ambiguous Westpac Consumer Sentiment articles for {release_date}"
            )
        raise CollectionFetchError(
            f"Westpac topic has no Consumer Sentiment article for {release_date}"
        )


def _read_lead(page: BeautifulSoup, period: date) -> tuple[Decimal, Decimal | None]:
    current = month_name(period)
    previous_month = month_name(shift_month(period, -1))
    index = r"The Westpac(?:-Melbourne| Melbourne) Institute Consumer Sentiment Index"
    action = r"(?P<action>[A-Za-z]+(?: [A-Za-z]+){0,3}?)"
    from_previous = (
        rf"(?: from (?:[A-Za-z][A-Za-z -]* )?(?P<previous>{_NUMERIC}) "
        rf"in {re.escape(previous_month)})"
    )
    patterns = (
        re.compile(
            rf"^{index} {action} (?P<move>{_NUMERIC}){_PERCENT}"
            rf"(?:\s+(?:higher|lower))? to (?P<actual>{_NUMERIC}) "
            rf"in {re.escape(current)}{from_previous}?\.$"
        ),
        re.compile(
            rf"^{index} {action} in {re.escape(current)},?\s+"
            rf"(?P<participle>[A-Za-z]+(?: [A-Za-z]+)?) (?P<move>{_NUMERIC}){_PERCENT} "
            rf"to (?P<actual>{_NUMERIC})(?: in {re.escape(current)})?"
            rf"{from_previous}?\.$"
        ),
        re.compile(
            rf"^{index} {action} (?P<move>{_NUMERIC}){_PERCENT},? from "
            rf"(?:[A-Za-z][A-Za-z -]* )?(?P<previous>{_NUMERIC}) "
            rf"in {re.escape(previous_month)} to (?P<actual>{_NUMERIC}) "
            rf"in {re.escape(current)}\.$"
        ),
    )
    observations = set()
    for paragraph in page.find_all("p", class_="lead"):
        paragraph_text = text(paragraph.get_text(" "))
        for pattern in patterns:
            match = pattern.fullmatch(paragraph_text)
            if match is not None:
                match_previous = match.groupdict().get("previous")
                actual = number(match.group("actual"), context="Westpac Consumer Sentiment actual")
                previous = (
                    number(match_previous, context="Westpac Consumer Sentiment previous")
                    if match_previous is not None
                    else None
                )
                observations.add((actual, previous))
    if len(observations) != 1:
        raise CollectionFetchError(
            f"expected one Westpac Consumer Sentiment lead for {current} {period.year}"
        )
    actual, previous = observations.pop()
    if actual <= 0 or (previous is not None and previous <= 0):
        raise CollectionFetchError("Westpac Consumer Sentiment index levels must be positive")
    return actual, previous


def register_adapters(
    registry: AdapterRegistry = adapter_registry, *, client: HttpClient | None = None
) -> None:
    registry.register(
        source="westpac_mi",
        source_release=SENTIMENT_RELEASE,
        indicators=SUPPORTED_INDICATORS[SENTIMENT_RELEASE],
        adapter=ConsumerSentimentAdapter(client=client),
    )
