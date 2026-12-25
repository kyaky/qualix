# qualix desktop shell

Desktop shell for qualix using **Tauri 2** (native OS WebView) with the
**frozen Python engine sidecar** (PyInstaller). The Rust shell resolves the local
engine in this order:

1. `QUALIX_SIDECAR` environment variable;
2. bundled resource `resources/qualix-engine(.exe)` next to the executable / Tauri
   resource directory (release installer layout);
3. dev fallback: `python -m qualix.cli` (requires Python + `PYTHONPATH` repo `src`).

It resolves the initial project (`QUALIX_PROJECT`, first CLI argument, repo
`demo.qlx` in dev, otherwise `Documents/qualix/study.qlx`), initializes a missing
project, starts the engine on a free localhost port, waits for `/api/v1/version`,
opens the React workbench `/app/` in a 1440×900 native window, and terminates the
whole engine process tree on exit (Windows PyInstaller bootloader + server child).

## Native menu and project switching

The native window menu (macOS app menu + Windows/Linux menu bar) provides:

- **File** - Open Project… (`Ctrl/Cmd+O`), New Project… (`Ctrl/Cmd+N`), Open Recent
  submenu, Exit. Open Project accepts `.qlx` plus native `.nvp/.nvp15` (Windows
  LocalDB auto-conversion to a unique sibling `.qlx`); `.nvpx` routes through the
  gated SQL Anywhere adapter (`QUALIX_ENABLE_NVPX=1` + runtime required, see
  `docs/NVIVO-COMPATIBILITY.md`).
- **Edit** - Cut, Copy, Paste, Select All.
- **View** - Reload (`Ctrl/Cmd+R`), Minimize, Maximize, Toggle Full Screen.
- **Help** - About Qualix.

Open/New use native OS file dialogs (`rfd`) and start in the current project's
folder. The New Project dialog defaults to `study.qlx` and appends `.qlx` when no
extension is given. Open Recent is persisted to the app-data directory as
`recent_projects.json` (up to 8 entries, newest first; missing files are filtered
on startup).

Every switch goes through one flow: ensure/initialize the project → spawn a new
engine on a free loopback port → wait for `/api/v1/version` → terminate the old
engine process tree → update the recent list and rebuild the native menu →
navigate the existing window to the new engine URL. A failed switch keeps the
current engine running and shows an error dialog.

The React Add Source modal also has a local text-file chooser (`.txt`, `.md`,
`.csv`) that reads the file in the browser and fills the name/text fields; this
is independent of the Tauri shell and works in the browser build too.

The frozen sidecar embeds schema v5 (consent/privacy tables and performance indexes included); existing older projects auto-migrate on first open with a backup.

## Run (development)

- Source runs need Rust (MSVC toolchain on Windows), Node/npm, Python 3.10+ with
  repo Python dependencies.
- If `src-tauri/resources/qualix-engine(.exe)` exists, dev runs use the frozen
  sidecar automatically; otherwise they fall back to Python.

```powershell
cd desktop
npm install
npm run dev
# optional: pass a project path or set QUALIX_PROJECT
$env:QUALIX_PROJECT = "C:\path\to\study.qlx"
npm run dev
```

## Build frozen sidecar and installers

```powershell
python -m pip install pyinstaller
cd desktop
npm run sidecar   # builds resources/qualix-engine.exe (or qualix-engine on Unix)
npm run build     # sidecar + tauri build (release exe + NSIS/MSI installers)
```

Outputs (Windows x64 verified):

- `src-tauri/target/release/qualix-desktop.exe` (needs sibling `resources/qualix-engine.exe`);
- `src-tauri/target/release/bundle/nsis/Qualix_0.1.1_x64-setup.exe`;
- `src-tauri/target/release/bundle/msi/Qualix_0.1.1_x64_en-US.msi`.

`npm run build:app` skips rebuilding the sidecar. Verified on Windows x64:

- release standalone layout from an isolated temp directory auto-created a
  project, loaded the React workbench from the bundled sidecar, and left no
  `qualix-engine` process after window close;
- native File/Open Recent menus render with the current project, and the
  `recent:0` / `new_project` commands switch engines cleanly (new PID and port,
  old process tree terminated, window navigated and reloaded);
- closing the window via `WM_CLOSE` exits the desktop process with code 0 and
  leaves no engine processes.

Useful environment variables:

- `QUALIX_PROJECT` - project `.qlx` path
- `QUALIX_PYTHON` - Python executable for dev fallback
- `QUALIX_SRC` - path to `qualix/src` for dev fallback
- `QUALIX_SIDECAR` - explicit frozen engine executable
- `QUALIX_PORT` - backend port override (default: free localhost port)

The shell logs `qualix desktop: engine ready …` and menu/switch events to stderr
(inherit) for troubleshooting.

## Windows trust warnings and code signing procedure

Release binaries are currently **unsigned**. Windows SmartScreen may show
"Windows protected your PC" when launching an installer or the portable exe.
Users who trust the download can choose "More info" then "Run anyway", or verify
the file first against `SHA256SUMS.txt` published with the release:

```powershell
Get-FileHash .\Qualix_0.1.1_x64-setup.exe -Algorithm SHA256
Get-FileHash .\qualix-0.1.1-windows-x64-portable.zip -Algorithm SHA256
```

Maintainers can sign a release with an Authenticode certificate:

1. Install an OV or EV code-signing certificate in the Windows certificate store
   and record its thumbprint.
2. Rebuild `resources/qualix-engine.exe` first; sign the frozen sidecar and
   `qualix-desktop.exe` with `signtool sign /sha1 <thumbprint> /tr
   http://timestamp.digicert.com /td sha256 /fd sha256 <file>`.
3. Rebuild or post-sign the NSIS and MSI packages with the same certificate.
   Tauri can sign automatically when `bundle.windows.certificateThumbprint` and
   `bundle.windows.timestampUrl` are configured for the release build.
4. Verify every artifact with `signtool verify /pa /v <file>`, regenerate
   `SHA256SUMS.txt`, and publish the signed files together.
5. Keep the private key outside the repository and CI logs. macOS signing and
   notarization use a separate Developer ID certificate and `notarytool` on a
   macOS runner.

## Notes / next steps

- Cross-platform icon set is generated under `src-tauri/icons/` (including `.icns`
  for macOS and `.ico` for Windows).
- Packaging is verified on Windows x64; macOS `.app`/`.dmg` and Linux AppImage/.deb
  builds need matching CI runners (sidecar built per host platform).
- Still open: code signing/notarization, auto-update channel, drag-and-drop import,
  and macOS/Linux CI packaging.
