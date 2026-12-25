-- qualix project schema (SQLite), version 5
-- Logical model aligned with the reference desktop QDA project model
-- (item / extended item / source / coding reference / role / ...),
-- re-expressed in relational SQLite with readable names and explicit
-- foreign keys.

CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE project (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    modified_at TEXT NOT NULL,
    settings    TEXT NOT NULL DEFAULT '{}'       -- JSON: stop words, labels, backup, ...
);

CREATE TABLE users (
    id             TEXT PRIMARY KEY,
    name           TEXT NOT NULL,
    initials       TEXT NOT NULL DEFAULT '',
    account_name   TEXT,
    color_argb     INTEGER,
    role           TEXT NOT NULL DEFAULT 'editor' CHECK (role IN ('owner','editor','viewer')),
    locale         TEXT NOT NULL DEFAULT '',
    disabled       INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0, 1)),
    merged_into_id TEXT REFERENCES users(id) ON DELETE SET NULL,
    created_at     TEXT NOT NULL
);
CREATE INDEX idx_users_identity ON users(name COLLATE NOCASE, initials COLLATE NOCASE);
CREATE INDEX idx_users_merged ON users(merged_into_id);

-- One generic tree of everything the user sees in the navigation pane.
-- type: folder | source | memo | code | case | classification | attribute |
--       relationship_type | relationship | set | query | query_result |
--       matrix | framework_matrix | model | report | search_folder
CREATE TABLE items (
    id                TEXT PRIMARY KEY,
    type              TEXT NOT NULL,
    subtype           TEXT,                       -- e.g. source format / query type / classification kind
    parent_id         TEXT REFERENCES items(id) ON DELETE CASCADE,
    ordinal           INTEGER NOT NULL DEFAULT 0,
    name              TEXT NOT NULL,
    description       TEXT NOT NULL DEFAULT '',
    hierarchical_name TEXT NOT NULL DEFAULT '',   -- materialised path, '\' separated
    system            INTEGER NOT NULL DEFAULT 0,
    readonly          INTEGER NOT NULL DEFAULT 0,
    aggregate         INTEGER NOT NULL DEFAULT 0, -- aggregate code (rolls up child codes)
    nickname          TEXT NOT NULL DEFAULT '',
    code_role         TEXT NOT NULL DEFAULT 'theme'
                      CHECK (code_role IN ('theme', 'category')),
    color_argb        INTEGER,
    props             TEXT NOT NULL DEFAULT '{}', -- JSON for small type-specific extras
    created_at        TEXT NOT NULL,
    modified_at       TEXT NOT NULL,
    created_by        TEXT REFERENCES users(id),
    modified_by       TEXT REFERENCES users(id)
);
CREATE INDEX idx_items_parent ON items(parent_id, ordinal);
CREATE INDEX idx_items_type   ON items(type);
CREATE INDEX idx_items_code_tree ON items(type, parent_id, ordinal);
CREATE INDEX idx_items_parent_type ON items(parent_id, type, ordinal);

-- Content-addressed original file bytes, kept outside the undo journal so
-- source snapshots carry only the sha256 reference.
CREATE TABLE source_blobs (
    sha256     TEXT PRIMARY KEY,
    data       BLOB NOT NULL,
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    created_at TEXT NOT NULL
);

-- Actual content of sources (documents, PDFs, media, datasets, externals).
CREATE TABLE sources (
    item_id         TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    format          TEXT NOT NULL,                -- text | markdown | docx | pdf | html | audio | video | picture | dataset | external
    plain_text      TEXT NOT NULL DEFAULT '',     -- text that coding/search operate on
    content         BLOB,                         -- deprecated read fallback for pre-v5 rows
    metadata        TEXT NOT NULL DEFAULT '{}',   -- JSON: author, imported_at, pages, duration_ms, ...
    word_count      INTEGER NOT NULL DEFAULT 0,
    char_count      INTEGER NOT NULL DEFAULT 0,
    modified_at     TEXT NOT NULL,
    sha256          TEXT,                         -- lowercase hex of original bytes or NFC plain_text
    origin          TEXT NOT NULL DEFAULT 'local'
                    CHECK (origin IN ('local','pasted','url','email','qdpx','legacy','survey_response','survey_question')),
    import_batch_id TEXT,
    blob_sha256     TEXT REFERENCES source_blobs(sha256) ON DELETE RESTRICT
);
CREATE INDEX idx_sources_sha256 ON sources(sha256);
CREATE INDEX idx_sources_origin ON sources(origin);
CREATE INDEX idx_sources_batch  ON sources(import_batch_id);

-- Transcript segments / embedded regions inside a source.
CREATE TABLE regions (
    id          TEXT PRIMARY KEY,
    source_id   TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    ordinal     INTEGER NOT NULL DEFAULT 0,
    kind        TEXT NOT NULL DEFAULT 'transcript', -- transcript | embedded | section
    start_x     INTEGER NOT NULL DEFAULT 0,          -- char offset (text) or ms (media)
    length_x    INTEGER NOT NULL DEFAULT 0,
    start_y     INTEGER,
    length_y    INTEGER,
    start_z     INTEGER,
    text        TEXT NOT NULL DEFAULT '',
    properties  TEXT NOT NULL DEFAULT '{}',          -- JSON: speaker, name, time, ...
    entire      INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    modified_at TEXT NOT NULL,
    created_by  TEXT REFERENCES users(id),
    modified_by TEXT REFERENCES users(id)
);
CREATE INDEX idx_regions_source ON regions(source_id, ordinal);

-- Survey/questionnaire dataset mapping (v5). Codable cell spans live in
-- regions(kind='cell') on the generated response/question source.
CREATE TABLE datasets (
    source_id    TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    name         TEXT NOT NULL,
    layout       TEXT NOT NULL DEFAULT 'single'
                 CHECK (layout IN ('single','per_response','per_question')),
    row_count    INTEGER NOT NULL DEFAULT 0 CHECK (row_count >= 0),
    column_count INTEGER NOT NULL DEFAULT 0 CHECK (column_count >= 0),
    id_column    INTEGER,
    delimiter    TEXT NOT NULL DEFAULT ',',
    encoding     TEXT NOT NULL DEFAULT 'utf-8',
    created_at   TEXT NOT NULL,
    modified_at  TEXT NOT NULL
);
CREATE TABLE dataset_columns (
    id            TEXT PRIMARY KEY,
    dataset_id    TEXT NOT NULL REFERENCES datasets(source_id) ON DELETE CASCADE,
    ordinal       INTEGER NOT NULL CHECK (ordinal >= 0),
    name          TEXT NOT NULL,
    display_name  TEXT NOT NULL DEFAULT '',
    data_type     TEXT NOT NULL DEFAULT 'text'
                  CHECK (data_type IN ('text','integer','number','date','boolean','single_select','multi_select')),
    role          TEXT NOT NULL DEFAULT 'classifying'
                  CHECK (role IN ('codable','classifying','ignore')),
    question_text TEXT NOT NULL DEFAULT '',
    attribute_id  TEXT REFERENCES attributes(id) ON DELETE SET NULL,
    source_id     TEXT REFERENCES items(id) ON DELETE SET NULL,
    UNIQUE (dataset_id, ordinal)
);
CREATE TABLE dataset_rows (
    dataset_id TEXT NOT NULL REFERENCES datasets(source_id) ON DELETE CASCADE,
    row_index  INTEGER NOT NULL CHECK (row_index >= 0),
    identifier TEXT NOT NULL DEFAULT '',
    case_id    TEXT REFERENCES items(id) ON DELETE SET NULL,
    source_id  TEXT REFERENCES items(id) ON DELETE SET NULL,
    PRIMARY KEY (dataset_id, row_index)
);
CREATE INDEX idx_dataset_rows_case ON dataset_rows(case_id);
CREATE INDEX idx_dataset_rows_source ON dataset_rows(source_id);
CREATE INDEX idx_dataset_columns_attr ON dataset_columns(attribute_id);
-- Immutable row-scoped native/import payload snapshot (ordinal-indexed JSON
-- array of original lexical cell values, including nulls).  Never exposed by
-- ordinary/redacted exports; purged with its dataset row and on withdrawal.
CREATE TABLE dataset_row_payloads (
    dataset_id    TEXT NOT NULL,
    row_index     INTEGER NOT NULL CHECK (row_index >= 0),
    native_row_id TEXT NOT NULL,
    values_json   TEXT NOT NULL,
    modified_at   TEXT,
    PRIMARY KEY (dataset_id, row_index),
    UNIQUE (dataset_id, native_row_id),
    FOREIGN KEY (dataset_id, row_index)
        REFERENCES dataset_rows(dataset_id, row_index) ON DELETE CASCADE
);
-- Immutable provenance snapshots so withdrawal/journal purges can still find
-- deleted dataset mappings and their attribute provenance.
CREATE TABLE dataset_row_history (
    dataset_id  TEXT NOT NULL,
    row_index   INTEGER NOT NULL,
    identifier  TEXT NOT NULL DEFAULT '',
    case_id     TEXT,
    source_id   TEXT,
    archived_at TEXT NOT NULL,
    PRIMARY KEY (dataset_id, row_index)
);
CREATE TABLE dataset_column_history (
    dataset_id   TEXT NOT NULL,
    attribute_id TEXT NOT NULL,
    source_id    TEXT,
    archived_at  TEXT NOT NULL,
    PRIMARY KEY (dataset_id, attribute_id)
);
CREATE INDEX idx_ds_row_history_source ON dataset_row_history(source_id);
CREATE INDEX idx_ds_row_history_case ON dataset_row_history(case_id);
CREATE INDEX idx_ds_col_history_attr ON dataset_column_history(attribute_id);
CREATE TABLE dataset_inferred_options (
    attribute_id TEXT NOT NULL REFERENCES attributes(id) ON DELETE CASCADE,
    label        TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    PRIMARY KEY (attribute_id, label)
);
-- Per-row attribute provenance: which attributes the survey import actually
-- wrote for each response (values preserved by skip_existing are not listed).
CREATE TABLE dataset_row_attributes (
    dataset_id   TEXT NOT NULL,
    row_index    INTEGER NOT NULL,
    attribute_id TEXT NOT NULL,
    value_id     TEXT NOT NULL,
    PRIMARY KEY (dataset_id, row_index, attribute_id, value_id)
);
CREATE TABLE dataset_value_tracking (
    dataset_id TEXT PRIMARY KEY,
    tracked_at TEXT NOT NULL
);
INSERT OR IGNORE INTO meta(key, value) VALUES ('schema.v5.datasets', '1');

-- Coding references: a code applied to a span of a source (or a region).
CREATE TABLE coding_references (
    id          TEXT PRIMARY KEY,
    code_id     TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    source_id   TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    region_id   TEXT REFERENCES regions(id) ON DELETE SET NULL,
    ref_type    TEXT NOT NULL DEFAULT 'coding',     -- coding | image | ...
    start_x     INTEGER NOT NULL DEFAULT 0,
    length_x    INTEGER NOT NULL DEFAULT 0,
    start_y     INTEGER,
    length_y    INTEGER,
    start_z     INTEGER,
    cluster_id  INTEGER,
    of_x        INTEGER,
    anchor_state TEXT NOT NULL DEFAULT 'ok'
                 CHECK (anchor_state IN ('ok', 'review')),
    anchor_note TEXT NOT NULL DEFAULT '',
    ai_suggestion_id TEXT REFERENCES ai_suggestions(id) ON DELETE SET NULL,
    created_at  TEXT NOT NULL,
    modified_at TEXT NOT NULL,
    created_by  TEXT REFERENCES users(id),
    modified_by TEXT REFERENCES users(id)
);
CREATE INDEX idx_ref_source ON coding_references(source_id, start_x);
CREATE INDEX idx_ref_code   ON coding_references(code_id);
CREATE INDEX idx_ref_source_code ON coding_references(source_id, code_id);
CREATE INDEX idx_ref_code_source ON coding_references(code_id, source_id);
CREATE INDEX idx_ref_identity ON coding_references(code_id, source_id, start_x, length_x, ref_type);
CREATE INDEX idx_ref_source_region ON coding_references(source_id, region_id, start_x);
CREATE UNIQUE INDEX idx_ref_ai_suggestion
    ON coding_references(ai_suggestion_id)
    WHERE ai_suggestion_id IS NOT NULL;

-- Annotations: free-text notes attached to an item, optionally to a span.
CREATE TABLE annotations (
    id          TEXT PRIMARY KEY,
    item_id     TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    region_id   TEXT REFERENCES regions(id) ON DELETE SET NULL,
    text        TEXT NOT NULL,
    start_x     INTEGER NOT NULL DEFAULT 0,
    length_x    INTEGER NOT NULL DEFAULT 0,
    start_y     INTEGER,
    length_y    INTEGER,
    created_at  TEXT NOT NULL,
    modified_at TEXT NOT NULL,
    created_by  TEXT REFERENCES users(id),
    modified_by TEXT REFERENCES users(id)
);
CREATE INDEX idx_annotations_item ON annotations(item_id);

-- Links between two items (See Also, memo links, relationships with a type).
CREATE TABLE links (
    id              TEXT PRIMARY KEY,
    kind            TEXT NOT NULL DEFAULT 'see_also',  -- see_also | memo_link | relationship
    from_item_id    TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    to_item_id      TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    type_item_id    TEXT REFERENCES items(id) ON DELETE SET NULL, -- relationship type item
    from_region_id  TEXT REFERENCES regions(id) ON DELETE SET NULL,
    to_region_id    TEXT REFERENCES regions(id) ON DELETE SET NULL,
    from_start_x    INTEGER NOT NULL DEFAULT 0,
    from_length_x   INTEGER NOT NULL DEFAULT 0,
    to_start_x      INTEGER NOT NULL DEFAULT 0,
    to_length_x     INTEGER NOT NULL DEFAULT 0,
    name            TEXT NOT NULL DEFAULT '',
    description     TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    modified_at     TEXT NOT NULL,
    created_by      TEXT REFERENCES users(id),
    modified_by     TEXT REFERENCES users(id)
);
CREATE INDEX idx_links_from ON links(from_item_id, kind);
CREATE INDEX idx_links_to   ON links(to_item_id, kind);

-- First-class case <-> source/memo attachments (whole item, character span,
-- or dataset row/cell range).  Added in schema v5.
CREATE TABLE case_source_links (
    id          TEXT PRIMARY KEY,
    case_id     TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    source_id   TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    link_kind   TEXT NOT NULL DEFAULT 'whole' CHECK (link_kind IN ('whole','span','row')),
    start_x     INTEGER, length_x INTEGER,
    start_y     INTEGER, length_y INTEGER,
    start_z     INTEGER, length_z INTEGER,
    created_at  TEXT NOT NULL, modified_at TEXT NOT NULL,
    created_by  TEXT REFERENCES users(id),
    modified_by TEXT REFERENCES users(id),
    CHECK (
      (link_kind='whole' AND start_x IS NULL AND length_x IS NULL
       AND start_y IS NULL AND length_y IS NULL AND start_z IS NULL AND length_z IS NULL)
      OR (link_kind='span' AND start_x IS NOT NULL AND length_x IS NOT NULL
          AND start_x >= 0 AND length_x > 0
          AND start_y IS NULL AND length_y IS NULL AND start_z IS NULL AND length_z IS NULL)
      OR (link_kind='row' AND start_x IS NULL AND length_x IS NULL
          AND start_y IS NOT NULL AND start_y >= 0
          AND length_y IS NOT NULL AND length_y > 0
          AND ((start_z IS NULL AND length_z IS NULL)
               OR (start_z IS NOT NULL AND length_z IS NOT NULL AND start_z >= 0 AND length_z > 0)))
    )
);
CREATE INDEX idx_case_source_links_case ON case_source_links(case_id, source_id);
CREATE INDEX idx_case_source_links_source ON case_source_links(source_id, case_id);

-- Classifications and their attributes (case classifications, file classifications).
CREATE TABLE attributes (
    id              TEXT PRIMARY KEY,
    classification_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    name            TEXT NOT NULL,
    data_type       TEXT NOT NULL DEFAULT 'text',   -- text | number | date | boolean | single_select | multi_select
    ordinal         INTEGER NOT NULL DEFAULT 0,
    description     TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    modified_at     TEXT NOT NULL
);
CREATE INDEX idx_attributes_classification ON attributes(classification_id, ordinal);

-- Ordered option lists for single_select / multi_select attributes (v5).
CREATE TABLE attribute_options (
    id            TEXT PRIMARY KEY,
    attribute_id  TEXT NOT NULL REFERENCES attributes(id) ON DELETE CASCADE,
    label         TEXT NOT NULL,
    value_key     TEXT,
    ordinal       INTEGER NOT NULL DEFAULT 0,
    color_argb    INTEGER,
    option_kind   TEXT NOT NULL DEFAULT 'value' CHECK (option_kind IN ('value','unassigned','not_applicable')),
    active        INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1)),
    created_at    TEXT NOT NULL, modified_at TEXT NOT NULL
);
CREATE UNIQUE INDEX idx_attribute_options_label ON attribute_options(attribute_id, label);
CREATE INDEX idx_attribute_options_order ON attribute_options(attribute_id, ordinal);

-- A classified item (case or source) assigned to a classification.
CREATE TABLE classifications_members (
    classification_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    item_id           TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    created_at        TEXT NOT NULL,
    PRIMARY KEY (classification_id, item_id)
);

CREATE TABLE attribute_values (
    id            TEXT PRIMARY KEY,
    attribute_id  TEXT NOT NULL REFERENCES attributes(id) ON DELETE CASCADE,
    item_id       TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    value_text    TEXT,
    value_number  REAL,
    value_date    TEXT,
    value_bool    INTEGER,
    value_item_id TEXT REFERENCES items(id) ON DELETE SET NULL, -- for select values stored as items
    option_id     TEXT REFERENCES attribute_options(id) ON DELETE SET NULL,
    ordinal       INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    modified_at   TEXT NOT NULL
);
CREATE INDEX idx_attr_values_item ON attribute_values(item_id);
CREATE INDEX idx_attr_values_attr ON attribute_values(attribute_id);
CREATE INDEX idx_attr_values_option ON attribute_values(option_id);
CREATE INDEX idx_attr_values_lookup ON attribute_values(attribute_id, value_text, item_id);

-- Sets: static collections and dynamic collections with a filter.
CREATE TABLE sets (
    item_id  TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    kind     TEXT NOT NULL DEFAULT 'static',   -- static | dynamic
    criteria TEXT NOT NULL DEFAULT '{}',       -- JSON filter for dynamic sets
    modified_at TEXT NOT NULL
);

CREATE TABLE set_members (
    set_id    TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    item_id   TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    ordinal   INTEGER NOT NULL DEFAULT 0,
    added_at  TEXT NOT NULL,
    PRIMARY KEY (set_id, item_id)
);
CREATE INDEX idx_set_members_item ON set_members(item_id);

-- Queries (criteria) and snapshot results.
CREATE TABLE queries (
    item_id    TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    query_type TEXT NOT NULL,                  -- text_search | word_frequency | coding | matrix_coding | crosstab | group | coding_comparison | compound
    criteria   TEXT NOT NULL DEFAULT '{}',     -- JSON
    modified_at TEXT NOT NULL
);

CREATE TABLE query_results (
    item_id      TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    query_item_id TEXT REFERENCES items(id) ON DELETE SET NULL,
    result       TEXT NOT NULL DEFAULT '{}',   -- JSON snapshot
    modified_at  TEXT NOT NULL
);

-- Matrix coding / crosstab matrices (config + layout + computed data).
CREATE TABLE matrices (
    item_id    TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    matrix_type TEXT NOT NULL DEFAULT 'coding', -- coding | crosstab
    config     TEXT NOT NULL DEFAULT '{}',      -- JSON: rows / columns definitions
    layout     TEXT NOT NULL DEFAULT '{}',      -- JSON: display settings
    data       TEXT NOT NULL DEFAULT '{}',      -- JSON: computed cells
    modified_at TEXT NOT NULL
);

-- Framework matrices: rows x columns, each cell has a summary.
CREATE TABLE framework_matrices (
    item_id  TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    config   TEXT NOT NULL DEFAULT '{}',        -- JSON: row ids, column ids, layout
    config_revision INTEGER NOT NULL DEFAULT 0,
    modified_at TEXT NOT NULL
);

-- Cell-level summary library keyed by (row, column), independent of any
-- matrix so summaries survive matrix deletion and reappear in other matrices.
CREATE TABLE framework_summaries (
    row_item_id     TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    col_item_id     TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    summary         TEXT NOT NULL DEFAULT '',
    summary_format  TEXT NOT NULL DEFAULT 'plain'
                    CHECK (summary_format IN ('plain','markdown')),
    char_count      INTEGER NOT NULL DEFAULT 0 CHECK (char_count >= 0),
    revision        INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
    updated_at      TEXT NOT NULL,
    updated_by      TEXT REFERENCES users(id) ON DELETE NO ACTION,
    origin          TEXT NOT NULL DEFAULT 'human'
                    CHECK (origin IN ('human','ai')),
    ai_run_id       TEXT REFERENCES ai_runs(id) ON DELETE SET NULL,
    ai_confirmed_by TEXT REFERENCES users(id) ON DELETE NO ACTION,
    ai_confirmed_at TEXT,
    human_edited    INTEGER NOT NULL DEFAULT 0 CHECK (human_edited IN (0,1)),
    PRIMARY KEY (row_item_id, col_item_id)
);
CREATE INDEX idx_fw_summaries_col ON framework_summaries(col_item_id);
CREATE INDEX idx_fw_summaries_pair ON framework_summaries(row_item_id, col_item_id);
CREATE INDEX idx_fw_summaries_updated ON framework_summaries(updated_at);

CREATE TABLE framework_summary_links (
    id                  TEXT PRIMARY KEY,
    row_item_id         TEXT NOT NULL,
    col_item_id         TEXT NOT NULL,
    coding_reference_id TEXT REFERENCES coding_references(id) ON DELETE SET NULL,
    source_id           TEXT REFERENCES items(id) ON DELETE CASCADE,
    region_id           TEXT REFERENCES regions(id) ON DELETE SET NULL,
    start_x             INTEGER NOT NULL DEFAULT 0 CHECK (start_x >= 0),
    length_x            INTEGER NOT NULL DEFAULT 0 CHECK (length_x >= 0),
    summary_start       INTEGER NOT NULL DEFAULT 0 CHECK (summary_start >= 0),
    summary_length      INTEGER NOT NULL DEFAULT 0 CHECK (summary_length >= 0),
    summary_quote       TEXT NOT NULL DEFAULT '',
    anchor_quote        TEXT NOT NULL DEFAULT '',
    note                TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL,
    created_by          TEXT REFERENCES users(id) ON DELETE NO ACTION,
    FOREIGN KEY (row_item_id, col_item_id)
        REFERENCES framework_summaries(row_item_id, col_item_id) ON DELETE CASCADE,
    CHECK (coding_reference_id IS NOT NULL OR (source_id IS NOT NULL AND length_x > 0))
);
CREATE INDEX idx_fw_links_cell   ON framework_summary_links(row_item_id, col_item_id);
CREATE INDEX idx_fw_links_source ON framework_summary_links(source_id);
CREATE INDEX idx_fw_links_ref    ON framework_summary_links(coding_reference_id);
CREATE INDEX idx_fw_links_region ON framework_summary_links(region_id);

-- Diagrams / maps / sociograms.
CREATE TABLE models (
    item_id TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    model   TEXT NOT NULL DEFAULT '{}',         -- JSON: nodes, edges, layout
    groups  TEXT NOT NULL DEFAULT '{}',         -- JSON: groupings
    modified_at TEXT NOT NULL
);

-- Reports.
CREATE TABLE reports (
    item_id    TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    format     TEXT NOT NULL DEFAULT 'markdown',
    template   TEXT NOT NULL DEFAULT '',
    content    TEXT NOT NULL DEFAULT '',
    config     TEXT NOT NULL DEFAULT '{}',
    modified_at TEXT NOT NULL
);

-- Append-only, hash-chained audit trail (one row per mutation).
CREATE TABLE event_log (
    id          TEXT PRIMARY KEY,
    seq         INTEGER NOT NULL,
    occurred_at TEXT NOT NULL,
    user_id     TEXT,
    event_type  TEXT NOT NULL,
    item_id     TEXT,
    detail      TEXT NOT NULL DEFAULT '{}',
    prev_hash   TEXT NOT NULL DEFAULT '',
    hash        TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX idx_event_log_seq ON event_log(seq);
CREATE INDEX idx_event_log_time ON event_log(occurred_at);
CREATE TRIGGER event_log_no_update BEFORE UPDATE ON event_log
BEGIN
    SELECT RAISE(ABORT, 'event_log is append-only');
END;
CREATE TRIGGER event_log_no_delete BEFORE DELETE ON event_log
BEGIN
    SELECT RAISE(ABORT, 'event_log is append-only');
END;

-- Mutable undo/redo journal; forward/inverse row snapshots are applied by
-- services.audit. Audit history itself remains in event_log above.
CREATE TABLE command_journal (
    id           TEXT PRIMARY KEY,
    seq          INTEGER NOT NULL,
    event_id     TEXT REFERENCES event_log(id),
    occurred_at  TEXT NOT NULL,
    command_type TEXT NOT NULL,
    target_id    TEXT,
    forward      TEXT NOT NULL DEFAULT '{}',
    inverse      TEXT NOT NULL DEFAULT '{}',
    status       TEXT NOT NULL DEFAULT 'applied',  -- applied | undone | discarded
    undoing_seq  INTEGER,
    updated_at   TEXT NOT NULL
);
CREATE UNIQUE INDEX idx_command_journal_seq ON command_journal(seq);
CREATE INDEX idx_command_journal_status ON command_journal(status, undoing_seq);

-- AI runs, suggestions and grounding checks (v3).  AI output never writes
-- business tables directly: suggestions live here until explicitly confirmed.
CREATE TABLE ai_runs (
    id            TEXT PRIMARY KEY,
    provider      TEXT NOT NULL DEFAULT 'fake',
    model         TEXT NOT NULL DEFAULT 'fake',
    prompt_name   TEXT NOT NULL DEFAULT '',
    prompt_hash   TEXT NOT NULL DEFAULT '',
    params        TEXT NOT NULL DEFAULT '{}',
    source_id     TEXT REFERENCES items(id) ON DELETE SET NULL,
    source_hash   TEXT NOT NULL DEFAULT '',
    output        TEXT NOT NULL DEFAULT '',
    tokens_in     INTEGER NOT NULL DEFAULT 0,
    tokens_out    INTEGER NOT NULL DEFAULT 0,
    cost_usd      REAL NOT NULL DEFAULT 0,
    status        TEXT NOT NULL DEFAULT 'completed',
    created_at    TEXT NOT NULL,
    created_by    TEXT REFERENCES users(id)
);
CREATE INDEX idx_ai_runs_created ON ai_runs(created_at);

CREATE TABLE ai_suggestions (
    id                   TEXT PRIMARY KEY,
    run_id               TEXT NOT NULL REFERENCES ai_runs(id) ON DELETE CASCADE,
    source_id            TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    code_id              TEXT REFERENCES items(id) ON DELETE SET NULL,
    start_x              INTEGER NOT NULL DEFAULT 0,
    length_x             INTEGER NOT NULL DEFAULT 0,
    quote                TEXT NOT NULL DEFAULT '',
    rationale            TEXT NOT NULL DEFAULT '',
    confidence           REAL,
    status               TEXT NOT NULL DEFAULT 'suggested', -- suggested|confirmed|rejected|disputed|stale
    grounded             INTEGER NOT NULL DEFAULT 0,
    source_hash          TEXT NOT NULL DEFAULT '',
    coding_reference_id  TEXT REFERENCES coding_references(id) ON DELETE SET NULL,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    decided_by           TEXT REFERENCES users(id),
    decided_at           TEXT,
    decision_note        TEXT NOT NULL DEFAULT ''
);
CREATE INDEX idx_ai_suggestions_source ON ai_suggestions(source_id, status);
CREATE INDEX idx_ai_suggestions_run ON ai_suggestions(run_id);
CREATE INDEX idx_suggestions_code ON ai_suggestions(code_id, status);

CREATE TABLE ai_grounding_checks (
    id            TEXT PRIMARY KEY,
    suggestion_id TEXT NOT NULL REFERENCES ai_suggestions(id) ON DELETE CASCADE,
    method        TEXT NOT NULL DEFAULT 'exact',
    matched       INTEGER NOT NULL DEFAULT 0,
    coverage      REAL NOT NULL DEFAULT 0,
    detail        TEXT NOT NULL DEFAULT '{}',
    checked_at    TEXT NOT NULL
);
CREATE INDEX idx_ai_grounding_suggestion ON ai_grounding_checks(suggestion_id);

-- Participant consent registry and source-level consent links (v4).
-- A consent record is deleted on withdrawal; the immutable tombstone below
-- records that the purge happened without keeping names, contacts or content.
CREATE TABLE consent_records (
    id                TEXT PRIMARY KEY,
    participant_code  TEXT NOT NULL,                -- pseudonym / participant code
    participant_name  TEXT NOT NULL DEFAULT '',     -- real name (erased on withdrawal)
    contact           TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'granted', -- granted | pending | declined
    purposes          TEXT NOT NULL DEFAULT '["analysis","quotation","sharing"]',
    consent_reference TEXT NOT NULL DEFAULT '',     -- signed form / IRB reference
    granted_at        TEXT,
    expires_at        TEXT,
    notes             TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE UNIQUE INDEX idx_consent_participant ON consent_records(participant_code);

CREATE TABLE source_consents (
    consent_id TEXT NOT NULL REFERENCES consent_records(id) ON DELETE CASCADE,
    source_id  TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (consent_id, source_id)
);
CREATE INDEX idx_source_consents_source ON source_consents(source_id);

-- Historical source links survive normal source deletion (source_consents rows
-- cascade) so withdrawal can still find and purge deleted-source snapshots.
-- Rows are removed when a link is explicitly unlinked or withdrawn.
CREATE TABLE consent_source_history (
    consent_id TEXT NOT NULL,
    source_id  TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (consent_id, source_id)
);
CREATE INDEX idx_consent_source_history_source ON consent_source_history(source_id);

-- Explicit consent <-> case link (v5), for pseudonym inheritance and purge.
CREATE TABLE consent_cases (
    consent_id TEXT NOT NULL REFERENCES consent_records(id) ON DELETE CASCADE,
    case_id    TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (consent_id, case_id)
);
CREATE INDEX idx_consent_cases_case ON consent_cases(case_id);

CREATE TABLE consent_tombstones (
    id               TEXT PRIMARY KEY,
    consent_id       TEXT NOT NULL,
    participant_code TEXT NOT NULL DEFAULT '',
    source_ids       TEXT NOT NULL DEFAULT '[]',    -- JSON array of purged item ids
    reason           TEXT NOT NULL DEFAULT '',
    removed_counts   TEXT NOT NULL DEFAULT '{}',    -- JSON counts of purged rows
    method           TEXT NOT NULL DEFAULT 'secure_delete',
    vacuumed         INTEGER NOT NULL DEFAULT 0,
    maintenance_error TEXT NOT NULL DEFAULT '',
    purged_at        TEXT NOT NULL,
    purge_scope      TEXT NOT NULL DEFAULT 'consent', -- consent | source
    created_at       TEXT NOT NULL
);
CREATE TRIGGER consent_tombstones_insert_guard BEFORE INSERT ON consent_tombstones
WHEN NEW.id IS NULL OR NEW.id = ''
  OR EXISTS (SELECT 1 FROM consent_tombstones t WHERE t.id = NEW.id)
BEGIN
    SELECT RAISE(ABORT, 'consent_tombstones is append-only');
END;
CREATE TRIGGER consent_tombstones_no_delete BEFORE DELETE ON consent_tombstones
BEGIN
    SELECT RAISE(ABORT, 'consent_tombstones is append-only');
END;
CREATE TRIGGER consent_tombstones_immutable BEFORE UPDATE ON consent_tombstones
WHEN NEW.id IS NOT OLD.id OR NEW.consent_id IS NOT OLD.consent_id
  OR NEW.participant_code IS NOT OLD.participant_code OR NEW.source_ids IS NOT OLD.source_ids
  OR NEW.reason IS NOT OLD.reason OR NEW.removed_counts IS NOT OLD.removed_counts
  OR NEW.method IS NOT OLD.method OR NEW.purged_at IS NOT OLD.purged_at
  OR NEW.purge_scope IS NOT OLD.purge_scope OR NEW.created_at IS NOT OLD.created_at
  OR NEW.vacuumed IS NULL OR NEW.vacuumed NOT IN (0, 1)
  OR (OLD.vacuumed = 1 AND (NEW.vacuumed IS NOT 1 OR NEW.maintenance_error IS NOT OLD.maintenance_error))
BEGIN
    SELECT RAISE(ABORT, 'consent_tombstones is immutable except vacuumed');
END;

-- Identity/collaboration slice (v5): groups and merge audit history.
CREATE TABLE user_groups (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    created_by  TEXT REFERENCES users(id)
);
CREATE UNIQUE INDEX idx_user_groups_name ON user_groups(name COLLATE NOCASE);

CREATE TABLE user_group_members (
    group_id TEXT NOT NULL REFERENCES user_groups(id) ON DELETE CASCADE,
    user_id  TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    added_at TEXT NOT NULL,
    PRIMARY KEY (group_id, user_id)
);
CREATE INDEX idx_user_group_members_user ON user_group_members(user_id);

CREATE TABLE merge_runs (
    id                 TEXT PRIMARY KEY,
    source_project_id  TEXT,
    source_title       TEXT NOT NULL DEFAULT '',
    package_sha256     TEXT NOT NULL,
    content_sha256     TEXT NOT NULL DEFAULT '',
    source_actor_id    TEXT,
    policy             TEXT NOT NULL DEFAULT '{}',
    summary            TEXT NOT NULL DEFAULT '{}',
    conflicts          TEXT NOT NULL DEFAULT '[]',
    journal_command_id TEXT,
    backup_path        TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL,
    created_by         TEXT REFERENCES users(id)
);
CREATE INDEX idx_merge_runs_identity
    ON merge_runs(source_project_id, content_sha256, created_at);

-- Per-user coding preferences (v5 codebook slice).
CREATE TABLE code_recent (
    user_id      TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    code_id      TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    last_used_at TEXT NOT NULL,
    use_count    INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (user_id, code_id)
);
CREATE INDEX idx_code_recent_user ON code_recent(user_id, last_used_at DESC);

CREATE TABLE code_favorites (
    user_id  TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    code_id  TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    ordinal  INTEGER NOT NULL DEFAULT 0,
    added_at TEXT NOT NULL,
    PRIMARY KEY (user_id, code_id)
);
CREATE INDEX idx_code_favorites_user ON code_favorites(user_id, ordinal);

CREATE TABLE code_shortcuts (
    user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    slot       INTEGER NOT NULL CHECK (typeof(slot) = 'integer' AND slot BETWEEN 1 AND 9),
    code_id    TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, slot),
    UNIQUE (user_id, code_id)
);

-- Full-text index over sources.plain_text (maintained by services).
CREATE VIRTUAL TABLE source_fts USING fts5(
    item_id UNINDEXED,
    text,
    tokenize = 'unicode61 remove_diacritics 2'
);
