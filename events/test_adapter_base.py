"""Tests for strict scalar and transport handling shared by publisher adapters."""

from datetime import UTC, date, datetime
from decimal import Decimal

from django.test import SimpleTestCase

from .adapters.base import PublisherClient, number, quarter_end, shift_month, text
from .collector import CollectionFetchError
from .http import HttpResponse


class AdapterScalarTests(SimpleTestCase):
    def test_number_preserves_sign_scale_and_decimal_value(self) -> None:
        self.assertEqual(number(" -43,500 ", context="employment"), Decimal("-43500"))
        self.assertEqual(number("−0.6%", context="GDP"), Decimal("-0.6"))
        self.assertEqual(number("+76.3", context="employment"), Decimal("76.3"))

    def test_number_rejects_missing_ambiguous_and_extra_values(self) -> None:
        for value in (None, "", "—", "n.p.", "1.2 (r)", "1.2 3.4", "NaN"):
            with self.subTest(value=value), self.assertRaises(CollectionFetchError):
                number(value, context="test cell")

    def test_text_decodes_normalized_labels_and_minus_signs(self) -> None:
        self.assertEqual(text("Total\u00a0credit  −0.6%"), "Total credit -0.6%")
        self.assertEqual(
            text("ANZ\u2011Indeed — Westpac\u2013Melbourne \u201010.0%"),
            "ANZ-Indeed - Westpac-Melbourne -10.0%",
        )
        self.assertEqual(text(0), "0")

    def test_month_and_quarter_periods_cross_year_boundaries(self) -> None:
        self.assertEqual(shift_month(date(2026, 1, 1), -1), date(2025, 12, 1))
        self.assertEqual(shift_month(date(2026, 12, 1), 1), date(2027, 1, 1))
        self.assertEqual(quarter_end(date(2026, 10, 1)), date(2026, 12, 1))

    def test_invalid_reference_periods_fail_closed(self) -> None:
        with self.assertRaises(CollectionFetchError):
            shift_month(date(2026, 1, 2), 1)
        with self.assertRaises(CollectionFetchError):
            quarter_end(date(2026, 2, 1))


class _Client:
    def __init__(self, response: HttpResponse) -> None:
        self.response = response
        self.urls = []

    def get(self, url: str) -> HttpResponse:
        self.urls.append(url)
        return self.response


def response(url: str, *, body: bytes = b"ok") -> HttpResponse:
    return HttpResponse(
        url=url,
        status=200,
        headers={},
        body=body,
        retrieved_at=datetime(2026, 12, 16, tzinfo=UTC),
    )


class PublisherClientTests(SimpleTestCase):
    def test_same_host_https_response_is_returned(self) -> None:
        expected = response("https://www.rba.gov.au/table")
        transport = _Client(expected)
        client = PublisherClient("www.rba.gov.au", client=transport)
        self.assertIs(client.get(expected.url), expected)
        self.assertEqual(transport.urls, [expected.url])

    def test_only_exact_https_publisher_host_is_allowed(self) -> None:
        client = PublisherClient("www.rba.gov.au", client=_Client(response("https://unused")))
        for url in (
            "http://www.rba.gov.au/table",
            "https://rba.gov.au/table",
            "https://www.rba.gov.au.example.com/table",
            "https://example.com/table",
            "https://user:pass@www.rba.gov.au/table",
            "https://www.rba.gov.au:8443/table",
        ):
            with self.subTest(url=url), self.assertRaises(CollectionFetchError):
                client.get(url)

    def test_redirect_to_another_host_is_rejected(self) -> None:
        transport = _Client(response("https://example.com/result"))
        client = PublisherClient("www.abs.gov.au", client=transport)
        with self.assertRaisesRegex(CollectionFetchError, "expected HTTPS host"):
            client.get("https://www.abs.gov.au/release")

    def test_not_modified_without_cached_body_is_not_a_success(self) -> None:
        cached = response("https://www.abs.gov.au/release", body=b"")
        transport = _Client(
            HttpResponse(
                url=cached.url,
                status=304,
                headers={},
                body=b"",
                retrieved_at=cached.retrieved_at,
                not_modified=True,
            )
        )
        client = PublisherClient("www.abs.gov.au", client=transport)
        with self.assertRaisesRegex(CollectionFetchError, "without a cached source body"):
            client.get(cached.url)
