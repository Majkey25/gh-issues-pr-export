# gh-issues-pr-export

[![Release](https://img.shields.io/github/v/release/Majkey25/gh-issues-pr-export?style=flat-square)](https://github.com/Majkey25/gh-issues-pr-export/releases)
[![License](https://img.shields.io/github/license/Majkey25/gh-issues-pr-export?style=flat-square)](LICENSE)
[![Stars](https://img.shields.io/github/stars/Majkey25/gh-issues-pr-export?style=flat-square)](https://github.com/Majkey25/gh-issues-pr-export/stargazers)
[![Forks](https://img.shields.io/github/forks/Majkey25/gh-issues-pr-export?style=flat-square)](https://github.com/Majkey25/gh-issues-pr-export/network/members)
[![Issues](https://img.shields.io/github/issues/Majkey25/gh-issues-pr-export?style=flat-square)](https://github.com/Majkey25/gh-issues-pr-export/issues)
[![PRs](https://img.shields.io/github/issues-pr/Majkey25/gh-issues-pr-export?style=flat-square)](https://github.com/Majkey25/gh-issues-pr-export/pulls)
[![Last Commit](https://img.shields.io/github/last-commit/Majkey25/gh-issues-pr-export?style=flat-square)](https://github.com/Majkey25/gh-issues-pr-export/commits/main)
[![Python](https://github.com/Majkey25/gh-issues-pr-export/actions/workflows/python.yml/badge.svg)](https://github.com/Majkey25/gh-issues-pr-export/actions/workflows/python.yml)
[![Pages](https://github.com/Majkey25/gh-issues-pr-export/actions/workflows/pages.yml/badge.svg)](https://github.com/Majkey25/gh-issues-pr-export/actions/workflows/pages.yml)

Export GitHub Issues and Pull Requests (including comments and images) to clean, deterministic Markdown. Built for private repos and repeatable runs.

Website: https://majkey25.github.io/gh-issues-pr-export/

## Table of Contents
- [Features](#features)
- [Requirements](#requirements)
- [Install](#install)
- [Configuration](#configuration)
- [Quick Start (Windows PowerShell)](#quick-start-windows-powershell)
- [Quick Start (bash)](#quick-start-bash)
- [Output Structure](#output-structure)
- [Attachments (GitHub user-attachments)](#attachments-github-user-attachments)
- [Security](#security)
- [Troubleshooting](#troubleshooting)
- [Contributing](#contributing)
- [License](#license)

## Features
- Exports all issues and PRs (open + closed)
- Includes bodies, comments, and review comments
- Downloads embedded images and rewrites links to local assets
- Preserves comment order
- Stores raw JSON for offline regeneration

## Requirements
- Git
- GitHub CLI (`gh`) installed and authenticated
- `uv` installed (creates the venv)
- Python 3 (provided by `uv` venv)
- Internet access to GitHub

## Install
```bash
git clone https://github.com/Majkey25/gh-issues-pr-export.git
cd gh-issues-pr-export
```

Tip: If you are using a fork, replace `Majkey25/gh-issues-pr-export` with your fork.

## Configuration
Create `.env` in the repo root:
```bash
EXPORT_REPOS=OWNER/REPO,OWNER/REPO
EXPORT_OUT_ROOT=export
EXPORT_RAW_ROOT=export/raw
EXPORT_PROFILE_DIR=export/browser_profile
# GH_TOKEN=
```

Notes:
- `EXPORT_REPOS` is required (comma-separated `OWNER/REPO`).
- `GH_TOKEN` is optional. Prefer `gh auth login`.
- `.env` is ignored by `.gitignore`.

## Quick Start (Windows PowerShell)

1. Create and edit `.env`
```powershell
Copy-Item .env.example .env
notepad .env
```

2. Download Markdown (issues + PRs)
```powershell
cd C:\path\to\gh-issues-pr-export
powershell -ExecutionPolicy Bypass -File .\run_export.ps1
```

3. Download images hosted on `github.com/user-attachments/...`
```powershell
powershell -ExecutionPolicy Bypass -File .\run_download_attachments.ps1
```

4. Rename/normalize image extensions
```powershell
powershell -ExecutionPolicy Bypass -File .\run_cleanup.ps1
```

## Quick Start (bash)

1. Create and edit `.env`
```bash
cp .env.example .env
${EDITOR:-nano} .env
```

2. Download Markdown (issues + PRs)
```bash
./run_export.sh
```

3. Download images hosted on `github.com/user-attachments/...`
```bash
test -d .venv || uv venv .venv
uv pip install -r requirements-download.txt
.venv/bin/python -m playwright install chromium
.venv/bin/python download_attachments.py --out-root export --profile-dir export/browser_profile
```

4. Rename/normalize image extensions
```bash
.venv/bin/python cleanup_img_ext.py --export-root export --debug
```

## Output Structure

**Choose the input first.** Use `--fetch` for a fresh snapshot. To change the Markdown layout while keeping the same conversations, rerun [the exporter](export_issues_prs.py) against the saved JSON without `--fetch`.

```mermaid
flowchart TD
    GH["GitHub via gh"] -->|With --fetch| Raw["Raw JSON snapshot"]
    Raw --> Issues["Issues and discussion"]
    Raw --> PRs["PRs, discussion and review comments"]
    Issues --> Stage["Stage Markdown and assets"]
    PRs --> Stage
    Stage --> Out["Publish repository output"]
    Stage --> Missing["Missing attachment report"]
```

If a PR is missing an inline comment, check `pr_review_comments/PR-<number>.json`. General conversation lives in `pr_issue_comments/`. For missing images, check `missing_attachments_<repo>.jsonl` before fetching the discussions again.

Both launchers use `--fetch` to stage one repository's raw JSON under `EXPORT_RAW_ROOT`.
If a request fails or returns invalid JSON, the previous files for that repository stay in place.
If replacement is interrupted, rerun the launcher before regenerating Markdown from the raw files.
Running `export_issues_prs.py` without `--fetch` uses the saved JSON.

Each export prepares the Markdown, images and attachment retry list together before updating a repository.
Unchanged Markdown keeps its modification time unless the file has multiple hard links.
Use one writer per output folder. After a power loss or forced termination, rerun the export and check the files before sharing.

```
export/
  OWNER_REPO/
    issues/ISSUE-<number>.md
    prs/PR-<number>.md
    assets/
      issues/<number>/...
      prs/<number>/...
  OWNER_REPO_2/
    ...
  raw/
    OWNER_REPO/
      issues.json
      prs.json
      issue_comments/ISSUE-<number>.json
      pr_issue_comments/PR-<number>.json
      pr_review_comments/PR-<number>.json
    OWNER_REPO_2/
      ...
```

## Attachments (GitHub user-attachments)
Attachments hosted at `github.com/user-attachments/...` cannot be downloaded via API/PAT.
Use Step 3 above. Missing attachment URLs are tracked in:
```
export/missing_attachments_<repo>.jsonl
```

## Security
- Do not commit `export/`, `.env`, or any token.
- Use `gh auth login` instead of hardcoding credentials.
- If exports were ever committed, remove them from Git history.
- Image downloads accept only public HTTP(S) destinations, including redirects, and connect directly without proxy settings.
- Downloads are limited to 25 MiB per image, 512 MiB and 1,000 images per repository or recovery run, with a 15-minute budget and 30-second socket/response limits. DNS resolution follows OS timeouts. Failed images are listed for recovery.
- Recovery processes up to 1,000 pending rows at a time. Successful rows are removed atomically from each manifest; failures and unprocessed rows remain for another run.
- Re-exporting an item refreshes its images, removes obsolete generated images and replaces its retry records. Items absent from the raw input keep their Markdown, images and pending retries. Use a new output directory when sharing only current items.
- Browser exports stop at 16 MiB per API response, 64 MiB of aggregate API data or ZIP input, or 50,000 aggregate rows. Use the CLI for larger exports.

## Troubleshooting
- `gh: Invalid request` -> Re-run (scripts already use `-X GET`).
- `ERROR: missing command: uv` -> Install `uv`.
- `ERROR: missing command: python` -> Rerun after `uv` setup.
- Missing images -> Run Step 3 (attachments downloader).
- An attachment retry record exceeds 65,536 characters -> Shorten the image URL in the reported item and rerun the export. The previous report stays in place.
- The export path redirects to another location -> Choose an output folder without links between repository or item folders.

## Contributing

Anyone can contribute. See [Contributing](CONTRIBUTING.md) for the fork-and-PR process and how to check your change.


For Python type checking, install the `attachments` extra in your virtual
environment and run `uvx --from ty==1.0.0 ty check`.

### Browser exporter

The browser UI uses Solid 2 and TypeScript. A Web Worker formats Markdown and
raw JSON, then uses a local Rust WebAssembly module to create the ZIP.
If the browser blocks workers or WebAssembly, the app loads a local JSZip
fallback and reuses the data it already fetched. GitHub
Pages publishes only `dist/web`. No browser assets load from a third-party CDN.

Use Node.js 24 or later, Python 3, and stable Rust with rustup. The CLI and
crate versions of wasm-bindgen must match.

```sh
rustup target add wasm32-unknown-unknown
cargo install wasm-bindgen-cli --version 0.2.131 --locked
npm ci
npm run build
npm test
npm run preview
```

For development, `npm run dev` builds the Rust module before starting Vite.
Run `npm run wasm` after Rust changes. The request regressions also run
independently with `node --test tests/browser-export.test.mjs`. The archive tests
read the compiled ZIP output with Python to verify file names, CRCs, Markdown,
comments, raw data, timestamps and size limits.

- Open an issue for bugs or feature requests.
- PRs are welcome. Keep changes focused and add notes in the PR description.

## License
MIT License. See `LICENSE`.
