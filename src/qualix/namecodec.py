"""Character-shift codec for item names in legacy desktop QDA project databases.

Some desktop QDA tools store ``Item.Name`` / ``Item.Nickname`` character-shifted
by a key (default 887) into the Greek/Cyrillic-looking Unicode range, so that
plain SQL browsing does not show the real names.  Legacy SQL helper functions
map the shifted values back to plain text.

Rules (derived from black-box probes of the legacy character-shift codec):

* encode:  n = cp + key; if n > 0xFFFF: n -= 0x10000;
           if 0xD800 <= n <= 0xDFFF: n += 0x800
* decode:  n = cp - key; if n < 0: n += 0x10000;
           if 0xD800 <= n <= 0xDFFF: n -= 0x800

Valid source code points are 0x0000..0xD7FF and 0xE000..0xFFFD.

This module is only needed when importing data from legacy desktop project
databases; qualix's own storage keeps plain, readable names.
"""

from __future__ import annotations

DEFAULT_NAME_KEY = 887

__all__ = [
    "DEFAULT_NAME_KEY",
    "encode_char",
    "decode_char",
    "encode_text",
    "decode_text",
    "decode_items",
]


def _valid_source(cp: int) -> bool:
    return 0x0000 <= cp <= 0xD7FF or 0xE000 <= cp <= 0xFFFD


def encode_char(ch: str, key: int = DEFAULT_NAME_KEY) -> str:
    """Apply the legacy character shift to one character."""
    if not (3 <= key <= 2047):
        raise ValueError("key must be between 3 and 2047 (0x003..0x7FF)")
    cp = ord(ch)
    if not _valid_source(cp):
        raise ValueError(f"cannot encode U+{cp:04X}")
    n = cp + key
    if n > 0xFFFF:
        n -= 0x10000
    if 0xD800 <= n <= 0xDFFF:
        n += 0x800
    return chr(n)


def decode_char(ch: str, key: int = DEFAULT_NAME_KEY) -> str:
    """Undo the legacy character shift for one character."""
    if not (3 <= key <= 2047):
        raise ValueError("key must be between 3 and 2047 (0x003..0x7FF)")
    cp = ord(ch)
    n = cp - key
    if n < 0:
        n += 0x10000
    if 0xD800 <= n <= 0xDFFF:
        n -= 0x800
    if not _valid_source(n):
        raise ValueError(f"cannot decode U+{cp:04X} with key {key}")
    return chr(n)


def encode_text(text: str, key: int = DEFAULT_NAME_KEY) -> str:
    return "".join(encode_char(c, key) for c in text)


def decode_text(text: str, key: int = DEFAULT_NAME_KEY) -> str:
    return "".join(decode_char(c, key) for c in text)


def decode_items(values, key: int = DEFAULT_NAME_KEY) -> list[str]:
    """Decode an iterable of shifted strings, leaving undecodable ones
    unchanged (some entries are not encoded: empty or already plain text)."""
    out: list[str] = []
    for v in values:
        if not v:
            out.append(v)
            continue
        try:
            out.append(decode_text(v, key))
        except ValueError:
            out.append(v)
    return out
