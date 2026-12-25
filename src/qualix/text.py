"""Text utilities shared by coding, search and word-frequency services."""

from __future__ import annotations

import re
from dataclasses import dataclass

# A "word" for tokenisation: runs of Unicode letters/digits (underscore kept),
# optionally joined by an inner apostrophe (don't, O'Brien).
_WORD_RE = re.compile(r"[^\W_]+(?:['’][^\W_]+)*", re.UNICODE)

_PARAGRAPH_SPLIT_RE = re.compile(r"(?:\r?\n)+")


@dataclass(frozen=True)
class Span:
    start: int
    end: int

    @property
    def length(self) -> int:
        return self.end - self.start


def tokenize_with_spans(text: str) -> list[tuple[str, int, int]]:
    """Return ``(token, start, end)`` for every word in *text*."""
    return [(m.group(0), m.start(), m.end()) for m in _WORD_RE.finditer(text)]


def tokenize(text: str) -> list[str]:
    return [m.group(0) for m in _WORD_RE.finditer(text)]


def word_count(text: str) -> int:
    return sum(1 for _ in _WORD_RE.finditer(text))


def paragraph_spans(text: str) -> list[Span]:
    """Spans of non-empty paragraphs; a paragraph is a run of non-blank lines.

    Paragraphs for coding and autocoding are blocks of text separated by one
    or more newlines, trimmed of trailing line breaks.
    """
    spans: list[Span] = []
    pos = 0
    for m in _PARAGRAPH_SPLIT_RE.finditer(text):
        _add_paragraph(spans, text, pos, m.start())
        pos = m.end()
    _add_paragraph(spans, text, pos, len(text))
    return spans


def _add_paragraph(spans: list[Span], text: str, start: int, end: int) -> None:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    if end > start:
        spans.append(Span(start, end))


def clamp_span(text_len: int, start: int, length: int) -> tuple[int, int]:
    """Validate a coding span; returns ``(start, length)`` clipped to the text."""
    if start < 0:
        raise ValueError("start must be >= 0")
    if length <= 0:
        raise ValueError("length must be > 0")
    if start >= text_len:
        raise ValueError(f"start {start} is past the end of the source ({text_len})")
    return start, min(length, text_len - start)


def merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge overlapping/adjacent ``(start, end)`` intervals."""
    if not spans:
        return []
    ordered = sorted(spans)
    merged = [list(ordered[0])]
    for s, e in ordered[1:]:
        if s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return [(s, e) for s, e in merged]


def spans_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return a_start < b_end and b_start < a_end


def spans_contain(outer_start: int, outer_end: int, inner_start: int, inner_end: int) -> bool:
    return outer_start <= inner_start and inner_end <= outer_end
