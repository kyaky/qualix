# Qualix User Manual

**English** | [简体中文](../zh/manual/README.md)

Qualix is an open-source, local-first qualitative data analysis workbench.
This manual covers installation, every workspace, privacy and AI controls, the
CLI/API, and file-format compatibility.

> **Documentation platform:** this manual is written as plain Markdown under
> `docs/manual/`, so GitHub renders it natively (and it is versioned with the
> code). A ready-to-use `mkdocs.yml` at the repository root lets you publish
> the same pages as a searchable site with **MkDocs Material** on GitHub Pages
> if you want a dedicated docs site later: `pip install mkdocs-material &&
> mkdocs serve`.

**Languages:** English is the canonical documentation language. A Simplified
Chinese mirror of the manual lives under [`docs/zh/manual/`](../zh/manual/README.md)
(with Chinese versions of the README and native-format notes as well). Each
page starts with a language switch.

## Chapters

| Chapter | Contents |
|---|---|
| [Getting started](getting-started.md) | Requirements, install, first project, desktop shell, health checks, backup/restore, env vars, troubleshooting |
| [Workbench tour](workbench-tour.md) | Sidebar tabs, sources, coding, codebook, framework, compare, reports, explore, classic workspace |
| [Sources, import & export](sources-import-export.md) | Adding sources, survey import, QDPX/QDC, native `.nvp`, report pack, share packages |
| [Coding & codebook](coding-codebook.md) | Coding workspace, keyboard/caret mode, in-vivo coding, codebook tree/table, merge/split/move, QDC import/export |
| [Cases, classifications & comparison](cases-classifications.md) | Cases, typed attributes, sheets, survey plans, matrices, crosstabs, reliability, framework matrices |
| [Analysis, search, reports & export](analysis-queries-reports.md) | Text search modes, QQL grammar, coding queries, saved queries, visualisations, reports, export pack |
| [Privacy, consent, AI & audit](privacy-ai.md) | Consent registry, withdrawal, PII scan, pseudonyms, AI preview/grounding, autonomy policy, prompts/chat, AI-use statement, audit |
| [Automation: CLI, HTTP API, MCP](automation-cli-api-mcp.md) | Command families, HTTP API conventions, OpenAPI, MCP tools and tokens |
| [Project formats & native compatibility](formats-and-compatibility.md) | `.qlx` schema, QDPX/QDC, `.nvp`/`.nvp15`/`.nvpx` internals and fidelity, legacy JSON |
| [FAQ & troubleshooting](faq.md) | Common questions, recovery, limitations |

## Quick links

- [README](../../README.md) · [Roadmap](../../ROADMAP.md) · [Native format notes](../NVIVO-COMPATIBILITY.md)
- [Contributing](../../CONTRIBUTING.md) · [Security](../../SECURITY.md) · [Changelog](../../CHANGELOG.md)

## Conventions in this manual

- Commands use `python -m qualix.cli`; after `pip install -e .` the `qualix`
  console script is equivalent. In a checkout set `PYTHONPATH=src`.
- Global options (`--project`, `--json`) go **before** the subcommand.
- `CASE_REF`, `CODE_REF` and `SOURCE_REF` accept an id, path or unique name.
- Screenshots come from the bundled demo project (`scripts/seed_demo.py`).
- Anything marked **experimental**, **gated** or **not yet validated** is
  tracked in the [Roadmap](../../ROADMAP.md); do not rely on it for
  production research without testing.
