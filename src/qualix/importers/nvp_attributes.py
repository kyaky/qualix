"""Native NVivo attribute typing and value conversion helpers.

Maps ExtendedItem ``DataType`` codes observed in native projects to qualix
attribute types and derives typed value columns while preserving the original
decoded text in ``value_text``.  The mapping is evidence-driven; unknown or
text-like native types fall back to ``text`` with a diagnostic.
"""

from __future__ import annotations

import math
import re
from datetime import date
from typing import Any
from xml.etree import ElementTree as ET

# Native type code -> (qualix data_type, diagnostic)
NATIVE_ATTR_TYPES: dict[int, tuple[str, str | None]] = {
    0: ("text", None),
    1: ("integer", None),
    2: ("number", None),
    3: ("date", None),
    4: ("text", "native_type_4_text_fallback"),
    5: ("text", "native_type_5_time_text_fallback"),
    6: ("boolean", None),
}

# Dataset column metadata DataType -> (qualix data_type, role)
NATIVE_DATASET_COLUMN_TYPES: dict[str, tuple[str, str]] = {
    "Decimal": ("number", "classifying"),
    "Integer": ("integer", "classifying"),
    "String": ("text", "classifying"),
    "Boolean": ("boolean", "classifying"),
    "Date": ("date", "classifying"),
    "DateTime": ("text", "classifying"),
    "Time": ("text", "classifying"),
    "CodeableString": ("text", "codable"),
}

_INT_RE = re.compile(r"^[+-]?\d+$")
_SAFE_INT = 2 ** 53


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_properties_xml(xml: str | None) -> dict[str, str]:
    """Parse ``<Properties><Property Key=.. Value=../></Properties>``."""
    out: dict[str, str] = {}
    if not xml:
        return out
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return out
    for node in root.iter():
        if _local(node.tag) != "Property":
            continue
        key = node.attrib.get("Key")
        if key:
            out[key] = node.attrib.get("Value", "")
    return out


def native_attribute_type(extended_props: dict[str, str]) -> tuple[str | None, str | None]:
    """Return (qualix data_type or None when absent, diagnostic)."""
    raw = (extended_props or {}).get("DataType")
    if raw is None or str(raw).strip() == "":
        return None, None
    try:
        code = int(str(raw).strip())
    except ValueError:
        return None, "invalid_native_attribute_type"
    mapped = NATIVE_ATTR_TYPES.get(code)
    if mapped is None:
        return "text", f"unknown_native_attribute_type_{code}"
    return mapped


def typed_value_fields(data_type: str, text: str) -> dict[str, Any]:
    """Derive value_number / value_date / value_bool from decoded text."""
    value = (text or "").strip()
    if not value:
        return {}
    if data_type == "integer":
        if _INT_RE.match(value):
            try:
                ival = int(value)
            except ValueError:
                return {}
            if abs(ival) <= _SAFE_INT:
                return {"value_number": float(ival)}
        return {}
    if data_type == "number":
        try:
            num = float(value)
        except ValueError:
            return {}
        if math.isfinite(num):
            return {"value_number": num}
        return {}
    if data_type == "date":
        candidate = value[:10] if len(value) >= 10 and value[4] == "-" else value
        try:
            date.fromisoformat(candidate)
        except ValueError:
            return {}
        return {"value_date": candidate}
    if data_type == "boolean":
        low = value.lower()
        if low in ("true", "1", "yes", "y", "on"):
            return {"value_bool": 1}
        if low in ("false", "0", "no", "n", "off"):
            return {"value_bool": 0}
        return {}
    return {}
