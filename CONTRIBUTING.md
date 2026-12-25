# Contributing to Qualix

Thanks for your interest in improving Qualix. This document covers the basics;
project direction and open work are tracked in [`ROADMAP.md`](ROADMAP.md).

## Development setup

```bash
git clone https://github.com/kyaky/qualix.git
cd qualix
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
(cd frontend && npm install && npm run build)   # only if you touch frontend/
PYTHONPATH=src python -m pytest -q
```

## Ground rules

- **Licence:** by contributing you agree your work is released under the
  project licence, **AGPL-3.0-or-later** (see [`LICENSE`](LICENSE)).
- **No competitor code or assets:** never copy code, decompiled content, or
  branded assets from other products into this repository. Interoperability
  work is independent implementation only. Do not commit real research data,
  sample projects, or native project files (`.nvp`/`.nvpx`/`.qdpx` are
  git-ignored on purpose).
- **Neutral vocabulary:** the codebase uses neutral terms (`source`, `code`,
  `case`, `reference`, `framework matrix`). Avoid vendor names in identifiers,
  strings and comments; comparative notes belong in docs, clearly marked.
- **Tests accompany behaviour:** bug fixes and features should come with tests
  that fail without the change. The parity tests that need the local-only
  commercial-sample fixture skip automatically when it is missing (see
  [`tests/fixtures/README.md`](tests/fixtures/README.md)).
- **Minimal dependencies:** prefer the Python standard library (the engine is
  stdlib `sqlite3` + a small service layer). New runtime dependencies need a
  justification in the PR description.
- **Privacy is part of the contract:** changes touching consent, withdrawal,
  PII masking or AI calls must keep the existing guarantees (preview, explicit
  confirmation unless an autonomy policy allows otherwise, audit events) and
  update the relevant tests.

## Commit and pull-request style

- Small, focused PRs with a short "what/why" description.
- CI runs the test suite on Linux and Windows; keep it green.
- Describe user-visible changes in [`CHANGELOG.md`](CHANGELOG.md) under
  *Unreleased*.

## Reporting bugs and security issues

- Bugs: open a GitHub issue with steps, expected/actual behaviour and version.
- Security: see [`SECURITY.md`](SECURITY.md) - please use private reporting.
