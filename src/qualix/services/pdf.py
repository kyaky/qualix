"""Deterministic, portable PDF rendering helpers backed by ReportLab.

The same structured block list is used by the report-pack, logbook and
AI-use-statement exporters.  A system Unicode font is registered when
available (Microsoft YaHei on Windows, PingFang/Arial Unicode on macOS,
Noto/DejaVu on Linux) so CJK and accented text render without bundling fonts.
"""

from __future__ import annotations

import io
import math
import os
import re
from typing import Any

_XML_INVALID_RE = re.compile(
    "[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")

_FONT_CACHE: list[tuple[str, set[int] | None]] | None = None
_TOUNICODE_PATCHED = False


def _candidate_paths() -> list[str]:
    win = os.environ.get("WINDIR", r"C:\Windows")
    return [
        os.path.join(win, "Fonts", "msyh.ttc"),
        os.path.join(win, "Fonts", "msjh.ttc"),
        os.path.join(win, "Fonts", "simsun.ttc"),
        os.path.join(win, "Fonts", "simhei.ttf"),
        os.path.join(win, "Fonts", "arial.ttf"),
        os.path.join(win, "Fonts", "seguiemj.ttf"),
        os.path.join(win, "Fonts", "seguisym.ttf"),
        os.path.join(win, "Fonts", "Nirmala.ttf"),
        os.path.join(win, "Fonts", "Leelawadee UI.ttf"),
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        "/Library/Fonts/Arial Unicode.ttf",
        "/System/Library/Fonts/Apple Symbols.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]


def _patch_reportlab_tounicode() -> None:
    """Fix ReportLab ToUnicode output for astral codepoints (e.g. emoji).

    ReportLab writes a bare hex codepoint like ``<1F600>`` which is not valid
    UTF-16BE in a CMap; write the surrogate pair instead so PDF text extraction
    preserves emoji and CJK-adjacent characters.
    """
    global _TOUNICODE_PATCHED
    if _TOUNICODE_PATCHED:
        return
    import reportlab.pdfbase.ttfonts as tt

    if getattr(tt, "_qualix_tounicode_patch", False):
        _TOUNICODE_PATCHED = True
        return
    original = tt.makeToUnicodeCMap

    def fixed_make(fontname: str, subset: Any) -> str:
        text = original(fontname, subset)

        def repl(match: re.Match[str]) -> str:
            value = int(match.group(2), 16)
            if value > 0xFFFF:
                encoded = chr(value).encode("utf-16-be").hex().upper()
                return f"<{match.group(1)}> <{encoded}>"
            return match.group(0)

        return re.sub(r"<([0-9A-Fa-f]+)> <([0-9A-Fa-f]{5,})>", repl, text)

    tt.makeToUnicodeCMap = fixed_make  # type: ignore[assignment]
    tt._qualix_tounicode_patch = True  # type: ignore[attr-defined]
    _TOUNICODE_PATCHED = True


def _register_fonts() -> list[tuple[str, set[int] | None]]:
    """Register all available Unicode fonts with their glyph coverage.

    Returns a list of ``(font_name, covered_codepoints)``; when no TrueType
    font is available, ``("Helvetica", None)`` is used and unsupported
    characters are rendered as visible ``[U+XXXX]`` markers instead of black
    squares or silently disappearing.
    """
    global _FONT_CACHE
    if _FONT_CACHE is not None:
        return _FONT_CACHE
    _patch_reportlab_tounicode()
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    fonts: list[tuple[str, set[int] | None]] = []
    for path in _candidate_paths():
        if not os.path.isfile(path):
            continue
        try:
            kwargs = ({"subfontIndex": 0}
                      if path.lower().endswith(".ttc") else {})
            name = f"QualixFont{len(fonts)}"
            font = TTFont(name, path, **kwargs)
            pdfmetrics.registerFont(font)
            coverage = set(font.face.charToGlyph.keys())
            if coverage:
                fonts.append((name, coverage))
        except Exception:
            continue
    if not fonts:
        fonts = [("Helvetica", None)]
    _FONT_CACHE = fonts
    return fonts


def _text(value: Any) -> str:
    return _XML_INVALID_RE.sub("", "" if value is None else str(value))


def _font_for_codepoint(cp: int, base_font: str
                        ) -> tuple[str | None, bool]:
    """Return (font_name, supported) for *cp*, preferring *base_font*."""
    fonts = _register_fonts()
    if len(fonts) == 1 and fonts[0][1] is None:
        ch = chr(cp)
        try:
            ch.encode("cp1252")
            return base_font, True
        except UnicodeEncodeError:
            return None, False
    for name, coverage in fonts:
        if name == base_font and coverage is not None and cp in coverage:
            return name, True
    for name, coverage in fonts:
        if coverage is not None and cp in coverage:
            return name, True
    return None, False


def display_text(value: Any, base_font: str | None = None) -> str:
    """Return text with unsupported-glyph markers expanded for sizing.

    Used before PDF table row chunking/header-width checks so a character that
    expands to ``[U+XXXX]`` cannot create an oversized row after splitting.
    """
    fonts = _register_fonts()
    font_name = base_font or fonts[0][0]
    text = _text(value).replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    for ch in text:
        if ch == "\n":
            out.append(ch)
            continue
        _, supported = _font_for_codepoint(ord(ch), font_name)
        if supported:
            out.append(ch)
        else:
            if out and out[-1] not in (" ", "\n"):
                out.append(" ")
            out.append(f"[U+{ord(ch):04X}] ")
    return "".join(out)


def _wrap_logical_lines(text: str, base_font: str, font_size: float,
                        max_width: float) -> list[str]:
    """Greedy wrap logical lines without bidi reordering (for RTL inputs)."""
    from reportlab.pdfbase.pdfmetrics import stringWidth

    fonts = _register_fonts()
    if len(fonts) == 1 and fonts[0][1] is None:
        font_names: dict[int, tuple[str, str]] = {}
    else:
        font_names = {}

    def char_width(ch: str) -> float:
        cp = ord(ch)
        font, supported = _font_for_codepoint(cp, base_font)
        if not supported:
            return stringWidth(f"[U+{cp:04X}] ", base_font, font_size)
        return stringWidth(ch, font or base_font, font_size)

    lines: list[str] = []
    for para in text.split("\n"):
        if not para:
            lines.append("")
            continue
        words = re.findall(r"\S+|\s+", para)
        cur = ""
        cur_w = 0.0
        for token in words:
            token_w = sum(char_width(ch) for ch in token)
            if cur.strip() and cur_w + token_w > max_width:
                lines.append(cur.rstrip())
                cur = ""
                cur_w = 0.0
                if token.isspace():
                    continue
            if token_w > max_width and not token.isspace():
                for ch in token:
                    w = char_width(ch)
                    if cur_w + w > max_width and cur:
                        lines.append(cur.rstrip())
                        cur = ""
                        cur_w = 0.0
                    cur += ch
                    cur_w += w
            else:
                cur += token
                cur_w += token_w
        if cur or not words:
            lines.append(cur.rstrip())
    return lines or [""]


def _paragraph_markup(value: Any, base_font: str,
                      max_width: float | None = None,
                      font_size: float = 9.5) -> str:
    """Escape text and insert per-glyph font fallback runs."""
    from xml.sax.saxutils import escape

    text = _text(value)
    out: list[str] = []
    buf: list[str] = []
    current: str | None = None

    def flush() -> None:
        nonlocal buf, current
        if not buf:
            return
        segment = escape("".join(buf))
        if current is not None and current != base_font:
            out.append(f'<font name="{current}">{segment}</font>')
        else:
            out.append(segment)
        buf = []
        current = None

    rtl = re.compile(r"[\u0590-\u08FF\uFB1D-\uFDFF\uFE70-\uFEFF]")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if rtl.search(text) and max_width is not None and max_width > 0:
        # Wrap logical RTL text before bidi reordering; ReportLab cannot wrap
        # RTL paragraphs in correct reading order itself.
        text = "\n".join(_wrap_logical_lines(
            text, base_font, font_size, max_width))
    for idx, line in enumerate(text.split("\n")):
        if idx:
            flush()
            out.append("<br/>")
        has_supported_rtl = any(
            rtl.match(ch) and _font_for_codepoint(ord(ch), base_font)[1]
            for ch in line)
        if rtl.search(line) and has_supported_rtl:
            try:
                from bidi.algorithm import get_display

                line = get_display(line)
            except Exception:
                pass
        last_char = ""
        for ch in line:
            cp = ord(ch)
            font, supported = _font_for_codepoint(cp, base_font)
            if not supported:
                flush()
                # Space-separated markers leave wrap opportunities between
                # markers instead of splitting a marker across lines.
                if last_char and not last_char.isspace():
                    out.append(" ")
                out.append(escape(f"[U+{cp:04X}]") + " ")
                last_char = " "
                continue
            if font != current:
                flush()
                current = font
            buf.append(ch)
            last_char = ch
    flush()
    return "".join(out) or "&#160;"


def _para(value: Any, style: Any, max_width: float | None = None) -> Any:
    from reportlab.platypus import Paragraph

    return Paragraph(_paragraph_markup(
        value, style.fontName, max_width=max_width,
        font_size=getattr(style, "fontSize", 9.5)), style)


def render_pdf(*, title: str, subtitle: str = "",
               blocks: list[dict[str, Any]]) -> bytes:
    """Render structured blocks into PDF bytes.

    Supported block types: ``heading2``, ``heading3``, ``label``,
    ``paragraph``, ``meta``, ``table`` (``headers``/``rows``/optional
    ``widths``/``font_size``), ``spacer`` and ``pagebreak``.
    """
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        PageBreak, SimpleDocTemplate, Spacer, Table, TableStyle,
    )

    fonts = _register_fonts()
    normal = fonts[0][0]
    bold = fonts[0][0] if fonts[0][1] is not None else 'Helvetica-Bold'
    purple = colors.HexColor("#3a1148")
    muted = colors.HexColor("#5b6470")
    border = colors.HexColor("#d9dde3")
    zebra = colors.HexColor("#f6f2f8")

    title_style = ParagraphStyle(
        "QxTitle", fontName=bold, fontSize=18, leading=22,
        textColor=purple, spaceAfter=6)
    subtitle_style = ParagraphStyle(
        "QxSubtitle", fontName=normal, fontSize=9, leading=12,
        textColor=muted, spaceAfter=8)
    h2_style = ParagraphStyle(
        "QxH2", fontName=bold, fontSize=13, leading=16,
        textColor=purple, spaceBefore=12, spaceAfter=5)
    h3_style = ParagraphStyle(
        "QxH3", fontName=bold, fontSize=10.5, leading=13,
        textColor=purple, spaceBefore=7, spaceAfter=3)
    label_style = ParagraphStyle(
        "QxLabel", fontName=bold, fontSize=9, leading=11.5,
        textColor=colors.HexColor("#1f2933"), spaceBefore=4, spaceAfter=1)
    body_style = ParagraphStyle(
        "QxBody", fontName=normal, fontSize=9.5, leading=13,
        textColor=colors.HexColor("#1f2933"), spaceAfter=4)
    meta_style = ParagraphStyle(
        "QxMeta", fontName=normal, fontSize=8, leading=10.5,
        textColor=muted, spaceAfter=3)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        leftMargin=16 * mm, rightMargin=16 * mm,
        topMargin=15 * mm, bottomMargin=15 * mm,
        title=_text(title), author="qualix", creator="qualix",
        subject="qualix export")
    width = doc.width
    story: list[Any] = []
    text_width = max(72.0, width - 12.0)
    story.append(_para(title, title_style, text_width))
    if subtitle:
        story.append(_para(subtitle, subtitle_style, text_width))

    for block in blocks:
        kind = block.get("type")
        if kind == "heading2":
            story.append(_para(block.get("text", ""), h2_style, text_width))
        elif kind == "heading3":
            story.append(_para(block.get("text", ""), h3_style, text_width))
        elif kind == "label":
            story.append(_para(block.get("text", ""), label_style, text_width))
        elif kind == "paragraph":
            text = _text(block.get("text", ""))
            if text.strip():
                story.append(_para(text, body_style, text_width))
        elif kind == "meta":
            text = _text(block.get("text", ""))
            if text.strip():
                story.append(_para(text, meta_style, text_width))
        elif kind == "spacer":
            story.append(Spacer(1, float(block.get("height", 4))))
        elif kind == "pagebreak":
            story.append(PageBreak())
        elif kind == "table":
            headers = [display_text(h, normal)
                       for h in (block.get("headers") or [])]
            rows = [[display_text(v, normal) for v in row]
                    for row in (block.get("rows") or [])]
            if not headers and not rows:
                continue
            font_size = float(block.get("font_size") or 7.5)
            cell_style = ParagraphStyle(
                f"QxCell{len(story)}", fontName=normal, fontSize=font_size,
                leading=font_size + 2.2, textColor=colors.HexColor("#1f2933"))
            head_style = ParagraphStyle(
                f"QxHead{len(story)}", fontName=bold, fontSize=font_size,
                leading=font_size + 2.2, textColor=colors.white)
            ncols = (len(headers) if headers
                     else max((len(r) for r in rows), default=1))
            ncols = max(1, ncols)
            widths = block.get("widths")
            if isinstance(widths, list) and len(widths) == ncols:
                total = sum(float(w) for w in widths) or 1.0
                col_widths = [width * float(w) / total for w in widths]
            else:
                col_widths = [width / ncols] * ncols
            # Rows taller than a page frame raise ReportLab LayoutError; split
            # long multi-line cells into continuation rows so full content is
            # preserved across pages.
            max_lines = max(4, int((doc.height * 0.35)
                                   / (font_size + 2.2)))

            def _chunks(value: str, col_width: float) -> list[str]:
                # Conservative 1.1em per character accounts for wide CJK glyphs
                # and conservative wrapping so no table row exceeds a frame.
                chars_per_line = max(1, int(col_width
                                            / (font_size * 1.10)))
                out: list[str] = []
                current: list[str] = []

                def flush() -> None:
                    nonlocal current
                    out.append("\n".join(current))
                    current = []

                for raw_line in value.split("\n"):
                    line_buf = ""
                    tokens = re.findall(
                        r"\[U\+[0-9A-Fa-f]+\]|[^ \t]+|[ \t]+", raw_line)
                    for token in tokens:
                        is_marker = bool(re.fullmatch(
                            r"\[U\+[0-9A-Fa-f]+\]", token))
                        if len(token) <= chars_per_line or is_marker:
                            if (len(line_buf) + len(token) > chars_per_line
                                    and line_buf.strip()):
                                current.append(line_buf.rstrip())
                                line_buf = ""
                                if len(current) >= max_lines:
                                    flush()
                            line_buf += token
                        else:
                            if line_buf.strip():
                                current.append(line_buf.rstrip())
                                line_buf = ""
                                if len(current) >= max_lines:
                                    flush()
                            pos = 0
                            while pos < len(token):
                                piece = token[pos:pos + chars_per_line]
                                pos += chars_per_line
                                current.append(piece)
                                if len(current) >= max_lines:
                                    flush()
                    if line_buf:
                        current.append(line_buf.rstrip())
                    elif raw_line == "":
                        current.append("")
                    if len(current) >= max_lines:
                        flush()
                if current:
                    flush()
                return out or [""]

            expanded: list[list[str]] = []
            for row in rows:
                cells = list(row[:ncols]) + [""] * max(0, ncols - len(row))
                per_cell = [_chunks(v, col_widths[i])
                            for i, v in enumerate(cells)]
                parts = max(len(c) for c in per_cell)
                for part in range(parts):
                    if part == 0:
                        expanded.append([
                            per_cell[i][0] if per_cell[i] else ""
                            for i in range(ncols)])
                    else:
                        next_row = [
                            per_cell[i][part] if part < len(per_cell[i]) else ""
                            for i in range(ncols)]
                        if headers and next_row:
                            next_row[0] = ("(cont.)"
                                           if not next_row[0] else
                                           next_row[0])
                        expanded.append(next_row)
            data: list[list[Any]] = []
            if headers:
                data.append([
                    _para(h, head_style, max(12.0, col_widths[i] - 8.0))
                    for i, h in enumerate(headers)])
            for row in expanded:
                data.append([
                    _para(v, cell_style, max(12.0, col_widths[i] - 8.0))
                    for i, v in enumerate(row)])
            table = Table(data, colWidths=col_widths, repeatRows=1 if headers else 0)
            style = [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("GRID", (0, 0), (-1, -1), 0.35, border),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 2.5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
            ]
            if headers:
                style += [
                    ("BACKGROUND", (0, 0), (-1, 0), purple),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ]
                start = 1
            else:
                start = 0
            for i in range(start, len(data)):
                if (i - start) % 2 == 1:
                    style.append(("BACKGROUND", (0, i), (-1, i), zebra))
            table.setStyle(TableStyle(style))
            story.append(table)
            story.append(Spacer(1, 4))
        else:
            raise ValueError(f"unsupported PDF block type: {kind}")

    def _footer(canvas: Any, doc_obj: Any) -> None:
        canvas.saveState()
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(muted)
        canvas.drawString(doc_obj.leftMargin, 9 * mm, "qualix")
        canvas.drawRightString(
            doc_obj.pagesize[0] - doc_obj.rightMargin, 9 * mm,
            f"Page {doc_obj.page}")
        canvas.restoreState()

    from reportlab.pdfgen.canvas import Canvas

    def _deterministic_canvas(*args: Any, **kwargs: Any) -> Any:
        # Fixed creation metadata/document id keeps exports reproducible.
        kwargs["invariant"] = 1
        return Canvas(*args, **kwargs)

    doc.build(story, onFirstPage=_footer, onLaterPages=_footer,
              canvasmaker=_deterministic_canvas)
    return buf.getvalue()
