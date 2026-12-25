# qualix frontend (React 19 + TypeScript + Vite)

Component SPA for the first text-research workflow. It talks only to the
`/api/v1` API and currently supports: add/import sources, select-and-code
(UTF-16 DOM selection ↔ Unicode code-point API offsets), annotations, create
hierarchical codes, delete codes/references/annotations, memos, text search,
audit history, Undo/Redo, and Codebook CSV / Quotes CSV / summary Markdown
export. The existing vanilla SPA served at `/` remains available until parity
is reached; both share the same Python service layer and project format.

## Develop

```sh
cd frontend
npm install
npm run dev          # http://127.0.0.1:5173/app/ (proxies /api to :8765)
```

Run the Python server in another terminal:

```sh
qualix --project demo.qlx serve --port 8765
```

## Build

```sh
npm run build        # outputs to ../src/qualix/web/static_next
```

`qualix serve` automatically mounts the built SPA at `/app/` when
`src/qualix/web/static_next/index.html` exists. No Node runtime is needed in
production.

## Conventions

- API base is `/api/v1` (override with `VITE_QUALIX_API`); legacy `/api`
  routes remain as aliases.
- Source/region coordinates are Unicode code points; convert to/from UTF-16
  only at DOM selection boundaries (see `cpIndexToU16` / `u16IndexToCp` in
  the classic SPA for the reference implementation).
- Keep UI copy neutral; no commercial product names.
