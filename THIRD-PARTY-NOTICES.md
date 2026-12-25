# Third-party notices

Qualix is licensed under AGPL-3.0-or-later. It depends on / bundles the
following third-party components, each under its own licence. This file is a
convenience summary, not legal advice; consult the upstream packages for the
authoritative licence text.

## Bundled assets

| Component | Use | Licence | Notice |
|---|---|---|---|
| **Lato** font family (`src/qualix/web/static/fonts/Lato_*.ttf`) | UI typography | SIL Open Font License 1.1 | Copyright (c) 2010-2014 by tyPoland Lukasz Dziedzic with Reserved Font Name "Lato". Full text: `src/qualix/web/static/fonts/OFL-Lato.txt`. |
| **Buy Me a Coffee button** (`docs/assets/buy-me-a-coffee.png`) | README support-link button | Official Buy Me a Coffee brand asset, used solely to link to the project's support page | "Buy Me a Coffee" branding is a trademark of its respective owner; no affiliation or endorsement is implied. |
| **Prebuilt React workbench bundle** (`src/qualix/web/static_next/`) | Served UI for zero-Node installs | Includes React (MIT) | Built from `frontend/`; see `frontend/package.json` for the dependency list. |

## Runtime Python dependencies

| Package | Licence |
|---|---|
| Starlette | BSD-3-Clause |
| Uvicorn | BSD-3-Clause |
| python-multipart | Apache-2.0 |
| idna | BSD-3-Clause |
| Jinja2 | BSD-3-Clause |
| Typer | MIT |
| Pydantic | MIT |
| lxml | BSD-3-Clause |
| pypdf | BSD-3-Clause |
| ReportLab | BSD-3-Clause |
| python-bidi | LGPL-2.1-or-later (used as a library, not modified) |

## Optional / development dependencies

| Package | Licence |
|---|---|
| `sqlanydb` (optional `nvpx` extra) | SAP / SQL Anywhere SDK terms - not bundled; user-installed |
| pytest | MIT |
| httpx | BSD-3-Clause |
| pandas | BSD-3-Clause |
| PyInstaller (desktop build) | GPL-2.0-or-later with bootloader exception |
| Tauri 2 (desktop shell) | MIT / Apache-2.0 |
| React, Vite and frontend dev tooling | MIT / ISC (see `frontend/package.json`) |

## Interchange standards

Qualix implements import/export for the open **REFI-QDA** QDPX and QDC
formats. It is an independent implementation and does not include code or
assets from any reference QDA product.
