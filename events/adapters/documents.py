"""Bounded, in-memory document parsing shared by publisher adapters."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from io import BytesIO

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from ..collector import CollectionFetchError
from ..http import HttpResponse

_MAX_PDF_PAGES = 60
_MAX_PDF_CHARACTERS = 2_000_000
_DASHES = str.maketrans(
    {character: "-" for character in "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"}
)


@dataclass(frozen=True, slots=True)
class PdfPage:
    layout: str
    plain: str


def pdf_pages(response: HttpResponse) -> tuple[PdfPage, ...]:
    """Extract layout-preserving page text without retaining the source document."""
    if not response.body.startswith(b"%PDF-"):
        raise CollectionFetchError("publisher document is not a PDF")
    try:
        with BytesIO(response.body) as stream:
            reader = PdfReader(stream, strict=False)
            if reader.is_encrypted:
                raise CollectionFetchError("publisher PDF is encrypted")
            if len(reader.pages) > _MAX_PDF_PAGES:
                raise CollectionFetchError("publisher PDF exceeded the page limit")
            pages = []
            characters = 0
            for page in reader.pages:
                layout = page.extract_text(extraction_mode="layout") or ""
                plain = page.extract_text() or ""
                characters += len(layout) + len(plain)
                if characters > _MAX_PDF_CHARACTERS:
                    raise CollectionFetchError("publisher PDF exceeded the text limit")
                pages.append(PdfPage(_normalize_page(layout), _normalize_page(plain)))
            return tuple(pages)
    except CollectionFetchError:
        raise
    except (PdfReadError, OSError, TypeError, ValueError) as exc:
        raise CollectionFetchError("publisher PDF could not be parsed") from exc


def document_text(pages: tuple[PdfPage, ...]) -> str:
    return " ".join(" ".join(page.layout.split()) for page in pages)


def document_lines(pages: tuple[PdfPage, ...]) -> tuple[str, ...]:
    return tuple(
        " ".join(line.split())
        for page in pages
        for line in page.layout.splitlines()
        if line.strip()
    )


def _normalize_page(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).translate(_DASHES)
    return "\n".join(line.rstrip() for line in normalized.splitlines())
