# Test fixtures

## `sample_project_export.json` (local-only, not redistributed)

`sample_project_export.json` is a read-only JSON export (~6 MB) of a **real
commercial QDA sample project** database, produced by the native `.nvp` bridge
(`src/qualix/importers/nvp_project.py`). It contains plaintext source text,
user profiles, event-log entries and the full relational content of that
sample project.

Because it contains real third-party project content, **it is intentionally
not committed to the public repository** (see the root `.gitignore`).

Tests that consume it — `tests/test_parity.py`,
`tests/test_gap_qdpx_full_merge.py`, and two tests in `tests/test_exports.py`
— skip automatically when the file is absent, so a fresh clone runs the full
non-parity suite without it.

If you have a local copy of the sample project, you can regenerate the export
yourself:

```bash
# Produce a bridge payload JSON from a Windows .nvp file
PYTHONPATH=src python - <<'PY'
from qualix.importers.nvp_project import run_nvp_bridge
payload = run_nvp_bridge("path/to/sample.nvp")
import json, pathlib
pathlib.Path("tests/fixtures/sample_project_export.json").write_text(
    json.dumps(payload), encoding="utf-8")
PY
```

Place the file at `tests/fixtures/sample_project_export.json` and the skipped
parity tests will run against it.
