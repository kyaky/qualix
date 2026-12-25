"""Qualix Query Language (QQL) — human-readable boolean coding queries.

Grammar (case-insensitive keywords)::

    expr     := or
    or       := and (OR and)*
    and      := not (AND not)*
    not      := NOT not | primary
    primary  := '(' expr ')'
              | code '(' string [',' boolean] ')' | code_exact '(' string ')'
              | near '(' expr ',' expr [',' int] ')'
              | preceding '(' expr ',' expr [',' int] ')'
              | surrounding '(' expr ',' expr ')'

``code("Name")`` resolves a code by hierarchical name, name or UUID and includes
child codes by default (``children=false`` or ``code_exact`` excludes them).
Hierarchical paths accept either backslash or slash separators.
``near``/``preceding``/``surrounding`` mirror the deterministic coding-query
criteria tree. Expressions compile to the existing coding-query criteria tree.

Parsing errors carry structured fields (``error_type``, ``position``,
``snippet``, ``hint``) and ``to_dict()`` for API responses.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from typing import Any

from ..db import Project
from . import items as items_svc
from . import queries as queries_svc

MAX_LENGTH = 5000
MAX_TOKENS = 500
MAX_DEPTH = 50
MAX_DISTANCE = 1_000_000
DEFAULT_NEAR_DISTANCE = 100
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_ERROR_TYPES = {
    "qql_syntax_error", "qql_resolution_error", "qql_limit_error",
    "qql_scope_error",
}


class QQLError(ValueError):
    """Syntax/semantic error in a QQL expression with structured details."""

    def __init__(self, message: str, *, position: int | None = None,
                 token: Any = None, snippet: str | None = None,
                 hint: str | None = None,
                 error_type: str = "qql_syntax_error") -> None:
        self.position = position
        self.token = token
        self.snippet = snippet if snippet is not None else ""
        self.hint = hint
        self.error_type = (error_type if error_type in _ERROR_TYPES
                           else "qql_syntax_error")
        super().__init__(message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": str(self),
            "error_type": self.error_type,
            "position": self.position,
            "snippet": self.snippet,
            "hint": self.hint,
        }


@dataclass
class Token:
    kind: str
    value: Any
    pos: int


def _tokenize(expression: str) -> list[Token]:
    if not isinstance(expression, str):
        raise QQLError("expression must be a string",
                       error_type="qql_syntax_error")
    if not expression.strip():
        raise QQLError("expression must not be empty", position=0,
                       snippet=expression, hint="Enter a QQL expression.")
    if len(expression) > MAX_LENGTH:
        raise QQLError(
            f"expression exceeds {MAX_LENGTH} characters",
            position=MAX_LENGTH, snippet=expression[:MAX_LENGTH + 50],
            error_type="qql_limit_error",
            hint=f"Shorten the expression to at most {MAX_LENGTH} characters.")
    tokens: list[Token] = []
    i = 0
    n = len(expression)
    while i < n:
        ch = expression[i]
        if ch.isspace():
            i += 1
            continue
        if ch in "(),":
            kind = {"(": "LPAREN", ")": "RPAREN", ",": "COMMA"}[ch]
            tokens.append(Token(kind, ch, i))
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            start = i
            i += 1
            chars: list[str] = []
            while i < n:
                c = expression[i]
                if c == "\\":
                    if i + 1 >= n:
                        raise QQLError(
                            f"unterminated escape at position {start}",
                            position=start, token="\\", snippet=expression,
                            hint="Escape quotes or backslashes with '\\\\'.")
                    nxt = expression[i + 1]
                    mapped = {"\\": "\\", '"': '"', "'": "'"}.get(nxt)
                    # Only quote/backslash escapes are interpreted; other
                    # backslashes stay literal so hierarchical code paths such
                    # as Alpha\trust, Alpha\risk and Alpha\negative work as typed.
                    chars.append(mapped if mapped is not None else "\\" + nxt)
                    i += 2
                    continue
                if c == quote:
                    i += 1
                    break
                chars.append(c)
                i += 1
            else:
                raise QQLError(
                    f"unterminated string starting at position {start}",
                    position=start, token=quote, snippet=expression,
                    hint=f"Add the closing {quote} quote.")
            tokens.append(Token("STRING", "".join(chars), start))
            continue
        if ch.isdigit():
            match = re.match(r"\d+", expression[i:])
            assert match is not None
            text = match.group(0)
            # Decimal and negative distances are rejected explicitly.
            end = i + len(text)
            if end < n and (expression[end] in ".-" or
                            (expression[end].isalpha() and
                             expression[end].isascii())):
                raise QQLError(
                    f"unexpected character {expression[end]!r} at position "
                    f"{end}",
                    position=end, token=expression[end], snippet=expression,
                    hint="Distance arguments must be whole non-negative numbers.")
            tokens.append(Token("NUMBER", int(text), i))
            i = end
            continue
        match = re.match(r"[A-Za-z_][A-Za-z0-9_]*", expression[i:])
        if match:
            word = match.group(0)
            tokens.append(Token("IDENT", word, i))
            i += len(word)
            continue
        raise QQLError(f"unexpected character {ch!r} at {i}",
                       position=i, token=ch, snippet=expression,
                       hint="Check the QQL grammar: code(\"Name\"), near(...), "
                            "AND/OR/NOT.")
    if len(tokens) > MAX_TOKENS:
        raise QQLError(
            f"expression exceeds {MAX_TOKENS} tokens",
            position=tokens[MAX_TOKENS].pos, token=None,
            snippet=expression[:MAX_LENGTH],
            error_type="qql_limit_error",
            hint=f"Reduce the expression to at most {MAX_TOKENS} tokens.")
    return tokens


class _Parser:
    def __init__(self, project: Project, tokens: list[Token],
                 expression: str = ""):
        self.project = project
        self.tokens = tokens
        self.expression = expression
        self.index = 0
        self.depth = 0
        self.resolved: list[dict[str, Any]] = []

    def peek(self) -> Token | None:
        return self.tokens[self.index] if self.index < len(self.tokens) else None

    def take(self, kind: str | None = None, value: str | None = None) -> Token:
        tok = self.peek()
        if tok is None:
            pos = len(self.expression)
            raise QQLError(
                f"unexpected end of expression at position {pos}",
                position=pos, token=None, snippet=self.expression,
                hint="The expression is incomplete; check parentheses and "
                     "function arguments.")
        if kind is not None and tok.kind != kind:
            expected = {
                "RPAREN": "')'", "LPAREN": "'('", "COMMA": "','",
                "STRING": "a quoted string", "IDENT": "an identifier",
                "NUMBER": "a number",
            }.get(kind, kind.lower())
            raise QQLError(
                f"expected {expected} at position {tok.pos}",
                position=tok.pos, token=tok.value, snippet=self.expression,
                hint=f"Expected {expected} here.")
        if value is not None and (
                not isinstance(tok.value, str)
                or tok.value.upper() != value.upper()):
            raise QQLError(
                f"expected {value} at position {tok.pos}",
                position=tok.pos, token=tok.value, snippet=self.expression,
                hint=f"Expected '{value}' here.")
        self.index += 1
        return tok

    def _is_kw(self, tok: Token | None, word: str) -> bool:
        return (tok is not None and tok.kind == "IDENT"
                and tok.value.upper() == word)

    def parse(self) -> dict[str, Any]:
        node = self._parse_or()
        if self.peek() is not None:
            tok = self.peek()
            assert tok is not None
            raise QQLError(
                f"unexpected token at position {tok.pos}",
                position=tok.pos, token=tok.value, snippet=self.expression,
                hint="Combine expressions with AND/OR/NOT or remove the "
                     "extra token.")
        return node

    def _parse_or(self) -> dict[str, Any]:
        children = [self._parse_and()]
        while self._is_kw(self.peek(), "OR"):
            self.take()
            children.append(self._parse_and())
        if len(children) == 1:
            return children[0]
        return {"op": "OR", "children": children}

    def _parse_and(self) -> dict[str, Any]:
        children = [self._parse_not()]
        while self._is_kw(self.peek(), "AND"):
            self.take()
            children.append(self._parse_not())
        if len(children) == 1:
            return children[0]
        return {"op": "AND", "children": children}

    def _parse_not(self) -> dict[str, Any]:
        if self._is_kw(self.peek(), "NOT"):
            self.take()
            self._enter()
            try:
                return {"op": "NOT", "children": [self._parse_not()]}
            finally:
                self.depth -= 1
        return self._parse_primary()

    def _enter(self, pos: int | None = None) -> None:
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise QQLError(
                f"expression nesting exceeds {MAX_DEPTH}",
                position=pos, token=None, snippet=self.expression,
                error_type="qql_limit_error",
                hint=f"Reduce nesting to at most {MAX_DEPTH} levels.")

    def _parse_primary(self) -> dict[str, Any]:
        tok = self.peek()
        if tok is None:
            pos = len(self.expression)
            raise QQLError(
                f"unexpected end of expression at position {pos}",
                position=pos, token=None, snippet=self.expression,
                hint="The expression is incomplete.")
        if tok.kind == "LPAREN":
            self.take()
            self._enter(tok.pos)
            try:
                node = self._parse_or()
            finally:
                self.depth -= 1
            self.take("RPAREN")
            return node
        if tok.kind == "IDENT":
            word = str(tok.value).upper()
            if word in ("CODE", "CODE_EXACT"):
                return self._parse_code(tok, word == "CODE_EXACT")
            if word in ("NEAR", "PRECEDING", "SURROUNDING"):
                return self._parse_proximity(tok, word)
        raise QQLError(
            f"expected code(...) or '(' at position {tok.pos}",
            position=tok.pos, token=tok.value, snippet=self.expression,
            hint="Start with code(\"Name\"), near(...), preceding(...), "
                 "surrounding(...) or a parenthesised expression.")

    def _parse_code(self, tok: Token, exact: bool) -> dict[str, Any]:
        self.take()
        self.take("LPAREN")
        name_tok = self.take("STRING")
        include_children = not exact
        nxt = self.peek()
        if not exact and nxt is not None and nxt.kind == "COMMA":
            self.take()
            bool_tok = self.take("IDENT")
            word = str(bool_tok.value).upper()
            if word == "TRUE":
                include_children = True
            elif word == "FALSE":
                include_children = False
            else:
                raise QQLError(
                    f"expected true or false at position {bool_tok.pos}",
                    position=bool_tok.pos, token=bool_tok.value,
                    snippet=self.expression,
                    hint="Use true or false as the second argument of code().")
        self.take("RPAREN")
        return self._resolve_code(str(name_tok.value), include_children,
                                  name_tok.pos, exact)

    def _parse_proximity(self, tok: Token, op: str) -> dict[str, Any]:
        self.take()
        self.take("LPAREN")
        self._enter(tok.pos)
        try:
            first = self._parse_or()
            self.take("COMMA")
            second = self._parse_or()
            distance: int | None = None
            if op == "SURROUNDING":
                if self.peek() is not None and self.peek().kind == "COMMA":
                    raise QQLError(
                        "surrounding() accepts exactly two arguments",
                        position=self.peek().pos, token=",",  # type: ignore[union-attr]
                        snippet=self.expression,
                        hint="Use surrounding(outer, inner).")
            else:
                nxt = self.peek()
                if nxt is not None and nxt.kind == "COMMA":
                    self.take()
                    dist_tok = self.take("NUMBER")
                    distance = int(dist_tok.value)
                    if distance > MAX_DISTANCE:
                        raise QQLError(
                            f"distance must be between 0 and {MAX_DISTANCE}",
                            position=dist_tok.pos, token=dist_tok.value,
                            snippet=self.expression,
                            error_type="qql_limit_error",
                            hint=f"Use a distance up to {MAX_DISTANCE}.")
                    if self.peek() is not None and self.peek().kind == "COMMA":
                        raise QQLError(
                            f"{op.lower()}() accepts at most three arguments",
                            position=self.peek().pos, token=",",  # type: ignore[union-attr]
                            snippet=self.expression,
                            hint=f"Use {op.lower()}(a, b[, distance]).")
            self.take("RPAREN")
        finally:
            self.depth -= 1
        node: dict[str, Any] = {"op": op, "children": [first, second]}
        if op == "NEAR":
            node["distance"] = (DEFAULT_NEAR_DISTANCE
                                if distance is None else distance)
        elif op == "PRECEDING" and distance is not None:
            node["distance"] = distance
        return node

    def _resolve_code(self, raw: str, include_children: bool,
                      pos: int = 0, exact_call: bool = False) -> dict[str, Any]:
        needle = raw.strip()
        if not needle:
            raise QQLError(
                "code name must not be empty", position=pos, token=raw,
                snippet=self.expression, error_type="qql_resolution_error",
                hint='Provide a code name, path or UUID: code("Theme\\\\Sub").')
        rows = [dict(r) for r in self.project.query(
            "SELECT id, name, hierarchical_name, code_role FROM items "
            "WHERE type = 'code'")]

        def _try(needle_value: str) -> list[dict[str, Any]]:
            if _UUID_RE.fullmatch(needle_value):
                return [r for r in rows
                        if r["id"].casefold() == needle_value.casefold()]
            exact = [r for r in rows if r["name"] == needle_value
                     or (r["hierarchical_name"] or "") == needle_value]
            if exact:
                return exact
            folded = needle_value.casefold()
            return [r for r in rows if r["name"].casefold() == folded
                    or (r["hierarchical_name"] or "").casefold() == folded]

        found = _try(needle)
        if not found and "/" in needle:
            # Hierarchical paths are stored with backslashes; accept slash
            # notation (exact first so names legitimately containing '/'
            # still win).
            found = _try(needle.replace("/", "\\"))
        if not found:
            candidates = difflib.get_close_matches(
                needle, [r["name"] for r in rows]
                + [r["hierarchical_name"] for r in rows if r["hierarchical_name"]],
                n=5, cutoff=0.4)
            closest = ""
            if candidates:
                closest = " Closest: " + ", ".join(candidates) + "."
            hint = ("Use hierarchical paths such as Natural environment\\"
                    "Fishing (backslash or slash accepted)." + closest)
            raise QQLError(
                f"code not found: {needle}. {hint}",
                position=pos, token=raw, snippet=self.expression,
                hint=hint, error_type="qql_resolution_error")
        if len(found) > 1:
            choices = ", ".join(
                (r["hierarchical_name"] or r["name"]) for r in found[:5])
            hint = f"Use a full path or UUID. Candidates: {choices}"
            raise QQLError(
                f"ambiguous code name: {needle}. {hint}",
                position=pos, token=raw, snippet=self.expression,
                hint=hint, error_type="qql_resolution_error")
        code = found[0]
        if (code.get("code_role") or "theme") == "category" \
                and not include_children:
            message = (f"“{code['name']}” is a category; use code() to include "
                       "its subcodes.")
            raise QQLError(message, position=pos, token=raw,
                           snippet=self.expression, error_type="qql_resolution_error",
                           hint='Use code("Name") without false, or code_exact '
                                "only on a theme code.")
        info = {"id": code["id"], "name": code["name"],
                "path": code["hierarchical_name"] or code["name"],
                "include_children": include_children}
        if info not in self.resolved:
            self.resolved.append(info)
        return {"code_id": code["id"],
                "include_children": include_children}


def _escape_qql_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _canonical(node: dict[str, Any],
               by_id: dict[str, dict[str, Any]]) -> str:
    if node.get("op"):
        op = str(node["op"]).upper()
        children = node.get("children", [])
        if op in ("NEAR", "PRECEDING", "SURROUNDING"):
            name = op.lower()
            parts = [_canonical(c, by_id) for c in children]
            if op == "NEAR":
                parts.append(str(node.get("distance", DEFAULT_NEAR_DISTANCE)))
            elif op == "PRECEDING" and node.get("distance") is not None:
                parts.append(str(node["distance"]))
            return f"{name}(" + ", ".join(parts) + ")"
        return f"{op}(" + ", ".join(
            _canonical(c, by_id) for c in children) + ")"
    info = by_id.get(node["code_id"], {})
    name = (info.get("path") or info.get("name") or node["code_id"])
    escaped = _escape_qql_string(name)
    if node.get("include_children", True):
        return f'code("{escaped}")'
    return f'code_exact("{escaped}")'


def _validate_scope(project: Project, scope_ids: Any) -> list[str] | None:
    if scope_ids is None:
        return None
    if not isinstance(scope_ids, list) or any(
            not isinstance(s, str) or not s.strip() for s in scope_ids):
        raise QQLError("scope_ids must be a list of non-empty item ids",
                       error_type="qql_scope_error",
                       hint="Pass scope_ids as an array of item ids.")
    cleaned: list[str] = []
    for sid in scope_ids:
        ident = sid.strip()
        if items_svc.get(project, ident) is None:
            raise QQLError(
                f"scope item not found: {sid}", error_type="qql_scope_error",
                hint="Choose an existing source, case, folder or set.")
        cleaned.append(ident)
    return cleaned


def parse_qql(project: Project, expression: str) -> dict[str, Any]:
    """Parse and resolve a QQL expression into a coding-query criteria tree."""
    tokens = _tokenize(expression)
    parser = _Parser(project, tokens, expression)
    try:
        criteria = parser.parse()
    except QQLError as exc:
        if not exc.snippet:
            exc.snippet = expression
        raise
    by_id = {c["id"]: c for c in parser.resolved}
    normalized = _canonical(criteria, by_id)
    return {
        "expression": expression.strip(),
        "normalized": normalized,
        "criteria": criteria,
        "codes": parser.resolved,
        "cases": [],
        "attrs": [],
    }


def parse_only_qql(project: Project, expression: str, *,
                   scope_ids: list[str] | None = None) -> dict[str, Any]:
    """Parse/validate without evaluating (optionally validating scope)."""
    if scope_ids is not None:
        _validate_scope(project, scope_ids)
    return parse_qql(project, expression)


def evaluate_qql(project: Project, expression: str, *,
                 scope_ids: list[str] | None = None) -> dict[str, Any]:
    """Parse and evaluate a QQL expression against coding references."""
    scope_ids = _validate_scope(project, scope_ids)
    parsed = parse_qql(project, expression)
    result = queries_svc.coding_query(
        project, parsed["criteria"], scope_ids=scope_ids)
    return {**parsed, "result": result,
            "total_segments": result["total_segments"],
            "source_count": result["source_count"]}


QQL_HELP: dict[str, Any] = {
    "grammar": (
        "expr := or; or := and (OR and)*; and := not (AND not)*; "
        "not := NOT not | primary; primary := '(' expr ')' | "
        "code('Name'[, true|false]) | code_exact('Name') | "
        "near(expr, expr[, distance]) | preceding(expr, expr[, distance]) | "
        "surrounding(expr, expr)"
    ),
    "operators": [
        {"name": "AND", "description": "Both operands overlap (intersection)."},
        {"name": "OR", "description": "Either operand (union)."},
        {"name": "NOT", "description": "Exclude an operand."},
    ],
    "precedence": [
        "Parentheses", "NOT", "AND", "OR",
    ],
    "functions": [
        {"name": "code", "signature": 'code("Name"[, true|false])',
         "description": "Match a code by name, hierarchical path or UUID; "
                        "includes descendant codes by default.",
         "example": 'code("Theme\\\\Trust")'},
        {"name": "code_exact", "signature": 'code_exact("Name")',
         "description": "Match only the exact code (no descendants).",
         "example": 'code_exact("Theme\\\\Trust")'},
        {"name": "near", "signature": "near(expr, expr[, distance])",
         "description": "Spans of the first operand within distance characters "
                        "of the second (default 100).",
         "example": 'near(code("Trust"), code("Risk"), 50)'},
        {"name": "preceding", "signature": "preceding(expr, expr[, distance])",
         "description": "Spans of the first operand that end before the "
                        "second starts (optionally within distance).",
         "example": 'preceding(code("Trust"), code("Risk"))'},
        {"name": "surrounding", "signature": "surrounding(expr, expr)",
         "description": "Spans of the first operand that contain the second.",
         "example": 'surrounding(code("Outer"), code("Risk"))'},
        {"name": "case", "signature": 'case("Name")',
         "description": "Match items attached to a case (planned leaf).",
         "example": 'case("Ken") AND code("Trust")'},
        {"name": "attr", "signature": 'attr("Classification.Attribute", ">", 40)',
         "description": "Match cases by an attribute condition (planned leaf).",
         "example": 'attr("Participants.Age Group", "=", "50-59")'},
    ],
    "examples": [
        {"label": "Simple code", "expression": 'code("Trust")'},
        {"label": "Slash path", "expression": 'code("Theme/Trust")'},
        {"label": "Combine", "expression": 'code("Trust") AND NOT code("Risk")'},
        {"label": "Proximity",
         "expression": 'near(code("Trust"), code("Risk"), 30)'},
    ],
    "limits": {"max_length": MAX_LENGTH, "max_tokens": MAX_TOKENS,
               "max_depth": MAX_DEPTH, "max_distance": MAX_DISTANCE},
    "error_types": sorted(_ERROR_TYPES),
}
