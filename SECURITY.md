# Security policy

## Reporting a vulnerability

Please report security issues privately rather than opening a public issue:

- Use GitHub's **"Report a vulnerability"** flow on this repository
  (Security → Advisories), or
- contact the maintainer via the email listed on the GitHub profile.

Include a description, affected version/commit, reproduction steps and any
logs. Please do not include real research data in reports.

## Scope and design notes

- Qualix is a **local application**: the engine serves `127.0.0.1` only and
  ships no telemetry. Anything that would make the engine listen on non- loopback
  interfaces by default is a security bug.
- Research data is stored unencrypted in the `.qlx` SQLite file by design
  (single-file portability). Disk-level protection (BitLocker/FileVault) is the
  intended confidentiality boundary; document anything that silently weakens
  file permissions.
- Native `.nvp` loading only ever attaches a **temporary copy** to SQL Server
  LocalDB and verifies the original file's SHA-256 afterwards. Any code path
  that attaches, writes to, or deletes the user's original file is critical.
- The macOS `.nvpx` adapter is experimental and disabled by default; it must
  never guess credentials and must never enable network listeners.

## Supported versions

Only the latest `main` branch receives security fixes at this stage
(pre-1.0). Tagged releases are cut from `main`; please update before reporting
an issue against an older tag.
