"""
Ingestion guards: content that must not enter the corpus.

Found in production (2026-12): 8 "course" pages of one site carried tens of
thousands of spam comments in Russian (one page: 820,847 words, 15,488
chunks). Together they held more than half of the embedding backlog and
polluted full-text search. Three cheap checks, applied by the ingestor right
after cleaning:

  - script: a document whose letters are mostly not Latin script is rejected.
    Ewe and Kabiye are written in Latin script with a few extended letters
    (ɖ ɛ ɔ ŋ ƒ ɣ ʋ ɩ ʊ) and tone marks, which all count as Latin here;
  - size: a web page (not a PDF or office file) above a word limit is
    rejected, such pages are comment-stuffed;
  - numbers: a chunk made mostly of numbers (a table torn out of its headers)
    is dropped, it only adds noise to the index.

Thresholds come from the environment so they can be tuned without a release.
"""

import os
from urllib.parse import urlparse

MAX_NON_LATIN_RATIO = float(os.getenv("INGEST_MAX_NON_LATIN_RATIO", "0.15"))
MAX_HTML_WORDS = int(os.getenv("INGEST_MAX_HTML_WORDS", "60000"))
MAX_NUMERIC_TOKEN_RATIO = float(os.getenv("INGEST_MAX_NUMERIC_TOKEN_RATIO", "0.5"))

# Below this many letters a ratio means nothing (short notices, tables).
_MIN_LETTERS = 50
# Long texts are sampled evenly: the ratio of a 5 M-character page does not
# need every character, and the spam usually sits at the end of the page.
_SAMPLE_CHARS = 200_000

# Unicode blocks of the Latin script beyond U+024F (everything below is Basic
# Latin, Latin-1 Supplement, Latin Extended-A and B).
_LATIN_BLOCKS = (
    (0x0250, 0x02AF),  # IPA Extensions: ɖ ɛ ɔ ɣ ʋ ɩ ʊ
    (0x1D00, 0x1DBF),  # Phonetic Extensions
    (0x1E00, 0x1EFF),  # Latin Extended Additional
    (0x2C60, 0x2C7F),  # Latin Extended-C
    (0xA720, 0xA7FF),  # Latin Extended-D
    (0xAB30, 0xAB6F),  # Latin Extended-E
    (0xFB00, 0xFB06),  # ligatures (ﬁ, ﬂ)
    (0xFF21, 0xFF5A),  # fullwidth forms
)

_DOCUMENT_EXTENSIONS = (".pdf", ".doc", ".docx", ".odt", ".rtf", ".xls", ".xlsx", ".ppt", ".pptx")


def _is_latin(code: int) -> bool:
    if code < 0x0250:
        return True
    return any(low <= code <= high for low, high in _LATIN_BLOCKS)


def non_latin_ratio(text: str) -> float:
    """Share of letters that are not Latin script (Cyrillic, CJK, Arabic...).

    Digits, punctuation and combining marks (tone marks) are not letters and
    are ignored.
    """
    if len(text) > _SAMPLE_CHARS:
        text = text[:: len(text) // _SAMPLE_CHARS + 1]
    latin = other = 0
    for ch in text:
        if not ch.isalpha():
            continue
        if _is_latin(ord(ch)):
            latin += 1
        else:
            other += 1
    letters = latin + other
    if letters < _MIN_LETTERS:
        return 0.0
    return other / letters


def is_html_url(url: str | None) -> bool:
    """True for a web page, False for a PDF/office file or a local document."""
    if not url or not url.lower().startswith(("http://", "https://")):
        return False
    return not urlparse(url).path.lower().endswith(_DOCUMENT_EXTENSIONS)


def rejection_reason(clean_content: str, url: str | None) -> str | None:
    """Why this cleaned document must not be stored, or None when it may."""
    if is_html_url(url) and len(clean_content.split()) > MAX_HTML_WORDS:
        return "oversized_page"
    if non_latin_ratio(clean_content) > MAX_NON_LATIN_RATIO:
        return "non_latin"
    return None


def is_mostly_numeric(chunk_text: str) -> bool:
    """True when more than MAX_NUMERIC_TOKEN_RATIO of the tokens are numbers.

    A token is a number when it holds at least one digit and no letter
    ("1 250", "12,5%", "2024-03-01", "(45)").
    """
    tokens = chunk_text.split()
    if not tokens:
        return False
    numeric = sum(
        1
        for token in tokens
        if any(c.isdigit() for c in token) and not any(c.isalpha() for c in token)
    )
    return numeric / len(tokens) > MAX_NUMERIC_TOKEN_RATIO
