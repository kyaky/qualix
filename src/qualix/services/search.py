"""Text search and word-frequency queries over source text."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from ..db import Project
from ..text import tokenize, tokenize_with_spans, word_count
from . import items as items_svc
from . import sources as sources_svc

_CONTEXT_CHARS = 60


def _fts_candidate_ids(project: Project, mode: str, query: str,
                       groups) -> set[str] | None:
    """Narrow candidate sources via FTS5 when regex semantics are equivalent.

    Only whole-word, non-wildcard ASCII alphanumeric queries are eligible: for
    those, every regex match is guaranteed to be an FTS5 unicode61 token match,
    so FTS5 can be used as a safe index filter.  Everything else (CJK, partial
    words, wildcards, punctuation, regex) falls back to scanning.
    """
    if mode == "phrase":
        phrase = query.strip()
        if not re.fullmatch(r"[A-Za-z0-9]+(?:\s+[A-Za-z0-9]+)*", phrase):
            return None
        match = '"' + phrase.replace('"', '""') + '"'
    else:
        terms = [g[0] for g in groups]
        if not terms or not all(re.fullmatch(r"[A-Za-z0-9]+", t) for t in terms):
            return None
        joiner = " OR " if mode == "any" else " AND "
        match = joiner.join('"' + t.replace('"', '""') + '"' for t in terms)
    try:
        rows = project.query(
            "SELECT item_id FROM source_fts WHERE source_fts MATCH ?", (match,))
    except sqlite3.OperationalError:
        return None
    return {r["item_id"] for r in rows}


def _source_ids_in_scope(project: Project, scope_ids: list[str] | None,
                         include_children: bool = True) -> list[str]:
    """Expand a list of item ids (folders/codes/sources) to source ids."""
    if not scope_ids:
        return [r["item_id"] for r in project.query(
            """SELECT s.item_id FROM sources s JOIN items i ON i.id = s.item_id
               WHERE i.type = 'source' ORDER BY s.item_id""")]
    out: list[str] = []
    seen: set[str] = set()
    for sid in scope_ids:
        item = items_svc.get(project, sid)
        if item is None:
            continue
        if item["type"] == "set":
            from . import sets as sets_svc
            for mid in sets_svc.member_ids(project, sid):
                m_item = items_svc.get(project, mid)
                if m_item is None or m_item["type"] == "set":
                    continue
                for sub in _source_ids_in_scope(project, [mid], True):
                    if sub not in seen:
                        seen.add(sub)
                        out.append(sub)
            continue
        candidates = items_svc.subtree_ids(project, sid) if include_children else [sid]
        placeholders = ",".join("?" for _ in candidates)
        for r in project.query(
            f"""SELECT s.item_id FROM sources s JOIN items i ON i.id = s.item_id
                WHERE i.type = 'source' AND s.item_id IN ({placeholders})""", candidates
        ):
            if r["item_id"] not in seen:
                seen.add(r["item_id"])
                out.append(r["item_id"])
    return out


def _has_cjk(text: str) -> bool:
    return any(
        "\u3040" <= ch <= "\u30ff"       # kana
        or "\u3400" <= ch <= "\u4dbf"    # CJK ext A
        or "\u4e00" <= ch <= "\u9fff"    # CJK unified
        or "\uf900" <= ch <= "\ufaff"    # compatibility ideographs
        or "\uac00" <= ch <= "\ud7af"    # Hangul syllables
        for ch in text
    )


def _compile(term: str, *, match_case: bool, whole_words: bool, wildcard: bool):
    if wildcard:
        parts = []
        for ch in term:
            if ch == "*":
                parts.append(r"[^\W_]*")
            elif ch == "?":
                parts.append(r"[^\W_]")
            else:
                parts.append(re.escape(ch))
        body = "".join(parts)
    else:
        body = re.escape(term)
    # Scripts written without spaces have no word boundaries to anchor: a
    # whole-word mode would wrongly reject "河流" inside "河流很美".
    if whole_words and not _has_cjk(term):
        body = rf"(?<![^\W_]){body}(?![^\W_])"
    flags = re.UNICODE | (0 if match_case else re.IGNORECASE)
    return re.compile(body, flags)


def text_search(
    project: Project,
    query: str,
    *,
    mode: str = "all",              # phrase | all | any | boolean (Lucene-like)
    match_case: bool = False,
    whole_words: bool = True,
    wildcards: bool = False,
    scope_ids: list[str] | None = None,
    include_children: bool = True,
    max_hits: int = 5000,
    context_chars: int = _CONTEXT_CHARS,
) -> dict[str, Any]:
    """Search source text.

    ``mode``:
      * phrase  — the whole query is one phrase
      * all     — every whitespace-separated term must occur
      * any     — at least one term must occur
      * boolean — terms joined by AND / OR / NOT (uppercase) and quoted phrases
    Returns ``{"hits": [...], "total": n, "by_source": {...}}`` where each hit
    carries source id/name, offsets, matched text and context.
    """
    if not query or not query.strip():
        return {"hits": [], "total": 0, "by_source": {}}
    scope = _source_ids_in_scope(project, scope_ids, include_children)
    if not scope:
        return {"hits": [], "total": 0, "by_source": {}}

    if mode == "phrase":
        groups = [[query.strip()]]
        require_all = True
    elif mode == "all":
        groups = [[t] for t in _split_terms(query)]
        require_all = True
    elif mode == "any":
        groups = [[t] for t in _split_terms(query)]
        require_all = False
    elif mode == "boolean":
        return _boolean_search(
            project, query, scope, match_case=match_case,
            whole_words=whole_words, wildcards=wildcards,
            max_hits=max_hits, context_chars=context_chars,
        )
    else:
        raise ValueError("mode must be phrase, all, any or boolean")

    compiled = [
        [(term, _compile(term, match_case=match_case, whole_words=whole_words,
                         wildcard=wildcards)) for term in group]
        for group in groups
    ]

    hits: list[dict[str, Any]] = []
    by_source: dict[str, int] = {}
    search_scope = scope
    if whole_words and not wildcards:
        candidates = _fts_candidate_ids(project, mode, query, groups)
        if candidates is not None:
            search_scope = [sid for sid in scope if sid in candidates]
    for sid in search_scope:
        text = sources_svc.get_text(project, sid)
        if not text:
            continue
        source_name = items_svc.require(project, sid)["hierarchical_name"]
        if require_all:
            # All terms must occur; the hit set is the union of matches for
            # each term but only when every term is present in the source.
            per_term = []
            for group in compiled:
                term, rx = group[0]
                ms = list(rx.finditer(text))
                if not ms:
                    per_term = None
                    break
                per_term.append((term, ms))
            if per_term is None:
                continue
            for term, ms in per_term:
                for m in ms:
                    if len(hits) >= max_hits:
                        break
                    hits.append(_hit(sid, source_name, text, m.start(), m.end(),
                                     context_chars))
                    by_source[sid] = by_source.get(sid, 0) + 1
        else:
            for group in compiled:
                term, rx = group[0]
                for m in rx.finditer(text):
                    if len(hits) >= max_hits:
                        break
                    hits.append(_hit(sid, source_name, text, m.start(), m.end(),
                                     context_chars))
                    by_source[sid] = by_source.get(sid, 0) + 1
    hits.sort(key=lambda h: (h["source_path"], h["start"]))
    return {"hits": hits, "total": len(hits), "by_source": by_source}


def _split_terms(query: str) -> list[str]:
    return [t for t in re.findall(r'"[^"]+"|\S+', query) if t]


def _hit(sid: str, source_name: str, text: str, start: int, end: int,
         context_chars: int) -> dict[str, Any]:
    before = text[max(0, start - context_chars):start]
    after = text[end:end + context_chars]
    return {
        "source_id": sid,
        "source_path": source_name,
        "start": start,
        "end": end,
        "length": end - start,
        "text": text[start:end],
        "context_before": before,
        "context_after": after,
    }


def _boolean_search(project: Project, query: str, scope: list[str], *,
                    match_case: bool, whole_words: bool, wildcards: bool,
                    max_hits: int, context_chars: int) -> dict[str, Any]:
    """Boolean text search with document-level semantics.

    Terms combine with AND / OR / NOT and parentheses; quoted strings are
    phrases.  A source qualifies when the expression is true for its text;
    the reported hits are the occurrences of every positive term that matched
    in a qualifying source.
    """
    tokens = _lex_boolean(query)
    ast = _parse_boolean(tokens)
    hits: list[dict[str, Any]] = []
    by_source: dict[str, int] = {}
    for sid in scope:
        text = sources_svc.get_text(project, sid)
        if not text:
            continue
        matched, spans = _eval_ast(ast, text, match_case=match_case,
                                   whole_words=whole_words, wildcards=wildcards)
        if not matched:
            continue
        source_path = items_svc.require(project, sid)["hierarchical_name"]
        seen: set[tuple[int, int]] = set()
        for start, end in sorted(spans):
            if (start, end) in seen:
                continue
            seen.add((start, end))
            if len(hits) >= max_hits:
                break
            hits.append(_hit(sid, source_path, text, start, end, context_chars))
            by_source[sid] = by_source.get(sid, 0) + 1
    return {"hits": hits, "total": len(hits), "by_source": by_source}


def _lex_boolean(query: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    i = 0
    while i < len(query):
        ch = query[i]
        if ch.isspace():
            i += 1
        elif ch == "(":
            out.append(("(", "(")); i += 1
        elif ch == ")":
            out.append((")", ")")); i += 1
        elif ch == '"':
            j = query.find('"', i + 1)
            if j == -1:
                j = len(query)
            out.append(("TERM", query[i + 1:j])); i = j + 1
        else:
            j = i
            while j < len(query) and not query[j].isspace() and query[j] not in '()"':
                j += 1
            word = query[i:j]
            up = word.upper()
            if up in ("AND", "OR", "NOT"):
                out.append((up, up))
            else:
                out.append(("TERM", word))
            i = j
    return out


def _parse_boolean(tokens: list[tuple[str, str]]):
    pos = 0

    def peek():
        return tokens[pos] if pos < len(tokens) else ("EOF", "")

    def parse_or():
        nonlocal pos
        node = parse_and()
        while peek()[0] == "OR":
            pos += 1
            node = ("OR", node, parse_and())
        return node

    def parse_and():
        nonlocal pos
        node = parse_not()
        while True:
            kind = peek()[0]
            if kind == "AND":
                pos += 1
                node = ("AND", node, parse_not())
            elif kind in ("TERM", "(", "NOT"):
                node = ("AND", node, parse_not())
            else:
                break
        return node

    def parse_not():
        nonlocal pos
        if peek()[0] == "NOT":
            pos += 1
            return ("NOT", parse_not())
        return parse_atom()

    def parse_atom():
        nonlocal pos
        kind, val = peek()
        if kind == "(":
            pos += 1
            node = parse_or()
            if peek()[0] == ")":
                pos += 1
            return node
        if kind == "TERM":
            pos += 1
            return ("TERM", val)
        pos += 1
        return ("TERM", "")

    return parse_or()


def _eval_ast(ast, text: str, *, match_case: bool, whole_words: bool,
              wildcards: bool) -> tuple[bool, list[tuple[int, int]]]:
    """Return ``(matched, positive_spans)`` for one document."""
    kind = ast[0]
    if kind == "TERM":
        term = ast[1]
        if not term:
            return False, []
        rx = _compile(term, match_case=match_case, whole_words=whole_words,
                      wildcard=wildcards)
        spans = [(m.start(), m.end()) for m in rx.finditer(text)]
        return bool(spans), spans
    if kind == "NOT":
        matched, _ = _eval_ast(ast[1], text, match_case=match_case,
                               whole_words=whole_words, wildcards=wildcards)
        return (not matched), []
    if kind == "AND":
        lm, ls = _eval_ast(ast[1], text, match_case=match_case,
                           whole_words=whole_words, wildcards=wildcards)
        rm, rs = _eval_ast(ast[2], text, match_case=match_case,
                           whole_words=whole_words, wildcards=wildcards)
        if not (lm and rm):
            return False, []
        return True, ls + rs
    if kind == "OR":
        lm, ls = _eval_ast(ast[1], text, match_case=match_case,
                           whole_words=whole_words, wildcards=wildcards)
        rm, rs = _eval_ast(ast[2], text, match_case=match_case,
                           whole_words=whole_words, wildcards=wildcards)
        return (lm or rm), (ls if lm else []) + (rs if rm else [])
    return False, []


# -- word frequency -------------------------------------------------------

def word_frequency(
    project: Project,
    *,
    scope_ids: list[str] | None = None,
    include_children: bool = True,
    min_length: int = 1,
    use_stop_words: bool = True,
    extra_stop_words: list[str] | None = None,
    include_numbers: bool = True,
    max_words: int = 500,
) -> dict[str, Any]:
    """Count words across the sources in scope."""
    scope = _source_ids_in_scope(project, scope_ids, include_children)
    stop = set(project.settings().get("stop_words", [])) if use_stop_words else set()
    for w in extra_stop_words or []:
        stop.add(w.lower())
    counts: dict[str, int] = {}
    total_words = 0
    for sid in scope:
        text = sources_svc.get_text(project, sid)
        for word in tokenize(text):
            if not include_numbers and word.isdigit():
                continue
            w = word.lower()
            if len(w) < min_length:
                continue
            if w in stop:
                continue
            counts[w] = counts.get(w, 0) + 1
            total_words += 1
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    words = [
        {"word": w, "count": c, "percent": (c / total_words) if total_words else 0.0}
        for w, c in ordered[:max_words]
    ]
    return {
        "words": words,
        "total_words": total_words,
        "distinct_words": len(counts),
        "source_count": len(scope),
    }
