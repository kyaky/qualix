"""Product scope and deliberate non-goals (GAP-SCOPE-01)."""

from __future__ import annotations

from typing import Any

from ..db import Project
from . import privacy_guard


def scope_manifest(project: Project | None = None) -> dict[str, Any]:
    """Canonical scope statement shared by API, CLI and help surfaces."""
    out: dict[str, Any] = {
        "version": 1,
        "included": [
            "local-first SQLite project files",
            "sources, coding, cases, attributes, sets, queries, matrices",
            "framework matrices with summaries and excerpt links",
            "lexical search (FTS5 + boolean/wildcard options)",
            "deterministic visualisations with accessible tables",
            "optional language-model provider for suggestions and chat",
        ],
        "not_included": [
            {"id": "asr_transcription",
             "title": "Automatic speech-to-text transcription",
             "reason": "Media is stored and played but not transcribed; "
                       "import a researcher-prepared transcript."},
            {"id": "ocr_handwriting",
             "title": "OCR / handwriting recognition",
             "reason": "Images and PDFs are not automatically recognised."},
            {"id": "automatic_translation",
             "title": "Automatic translation",
             "reason": "Text is analysed in the language it was imported in."},
            {"id": "embeddings_reranking",
             "title": "Embedding indexes, vector search and reranking",
             "reason": "Search is lexical and deterministic; AI is an "
                       "opt-in chat/suggestion provider only."},
            {"id": "automated_sentiment_topics",
             "title": "Automated sentiment analysis and topic modelling",
             "reason": "Sentiment and topics are researcher-coded; qualix "
                       "does not run automatic sentiment or topic models."},
        ],
    }
    if project is not None:
        out["privacy_revision"] = privacy_guard.privacy_revision(project)
    return out
