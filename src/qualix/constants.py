"""Shared constants for qualix items, sources and query types."""

from __future__ import annotations


class ItemType:
    FOLDER = "folder"
    SOURCE = "source"
    MEMO = "memo"
    CODE = "code"
    CASE = "case"
    CLASSIFICATION = "classification"
    ATTRIBUTE = "attribute"
    RELATIONSHIP_TYPE = "relationship_type"
    RELATIONSHIP = "relationship"
    SET = "set"
    QUERY = "query"
    QUERY_RESULT = "query_result"
    MATRIX = "matrix"
    FRAMEWORK_MATRIX = "framework_matrix"
    MODEL = "model"
    REPORT = "report"
    SEARCH_FOLDER = "search_folder"


# Types that live inside the navigation tree as containers.
FOLDER_LIKE = {ItemType.FOLDER}


class SourceFormat:
    TEXT = "text"
    MARKDOWN = "markdown"
    DOCX = "docx"
    PDF = "pdf"
    HTML = "html"
    AUDIO = "audio"
    VIDEO = "video"
    PICTURE = "picture"
    DATASET = "dataset"
    EXTERNAL = "external"


TEXT_FORMATS = {
    SourceFormat.TEXT,
    SourceFormat.MARKDOWN,
    SourceFormat.DOCX,
    SourceFormat.PDF,
    SourceFormat.HTML,
    SourceFormat.DATASET,
}


class QueryType:
    TEXT_SEARCH = "text_search"
    WORD_FREQUENCY = "word_frequency"
    CODING = "coding"
    MATRIX_CODING = "matrix_coding"
    CROSSTAB = "crosstab"
    GROUP = "group"
    CODING_COMPARISON = "coding_comparison"
    COMPOUND = "compound"


class AICoder:
    """Reserved virtual coder identity for AI-generated coding references.

    AI confirmations remain attributed to their human confirmer in
    ``ai_suggestions.decided_by`` / ``coding_references.created_by`` (the
    existing audit contract); the AI coder identity is projected from
    ``coding_references.ai_suggestion_id IS NOT NULL`` so it can be badged,
    filtered and compared without rewriting historical references.
    """

    ID = "00000000-0000-0000-0000-0000000000a1"
    NAME = "AI Agent"
    INITIALS = "AI"
    COLOR_ARGB = 0xFF7C3AED
    BADGE = "AI"


class DataType:
    TEXT = "text"
    NUMBER = "number"
    INTEGER = "integer"
    DATE = "date"
    BOOLEAN = "boolean"
    SINGLE_SELECT = "single_select"
    MULTI_SELECT = "multi_select"
