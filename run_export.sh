#!/usr/bin/env bash
set -euo pipefail

# Load .env if present
if [ -f ".env" ]; then
  set -a
  # shellcheck disable=SC1091
  . ".env"
  set +a
fi

# ============================
# CONFIG (set via environment)
# ============================
# Required: comma-separated list like "OWNER/REPO,OWNER/REPO"
: "${EXPORT_REPOS:?EXPORT_REPOS is not set. Example: EXPORT_REPOS=\"OWNER/REPO,OWNER/REPO\"}"

IFS=',' read -r -a REPOS <<< "$EXPORT_REPOS"
clean_repos=()
for repo in "${REPOS[@]}"; do
  # trim leading/trailing whitespace
  repo="${repo#"${repo%%[![:space:]]*}"}"
  repo="${repo%"${repo##*[![:space:]]}"}"
  if [ -n "$repo" ]; then
    clean_repos+=("$repo")
  fi
done
REPOS=("${clean_repos[@]}")
if [ "${#REPOS[@]}" -eq 0 ]; then
  echo "ERROR: EXPORT_REPOS is empty after parsing." >&2
  exit 1
fi

# Optional: override export locations
RAW_ROOT="${EXPORT_RAW_ROOT:-export/raw}"
OUT_ROOT="${EXPORT_OUT_ROOT:-export}"

# Optional: set GH_TOKEN if needed (private repos). If empty, script tries `gh auth token`.
# Token guidance (GitHub):
# - Recommended: Personal Access Token (classic)
# - Required scopes: `repo` (covers private repos + issues + PRs + comments)
# - Create at: GitHub -> Settings -> Developer settings -> Personal access tokens -> Tokens (classic)
# - Do NOT paste the real token into this file. Keep it empty and use `gh auth login` instead.
: "${GH_TOKEN:=}"

# ============================
# DO NOT EDIT BELOW
# ============================

need_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "ERROR: missing command: $1" >&2
    exit 1
  fi
}

need_cmd gh
need_cmd uv

# Ensure gh auth
if ! gh auth status -h github.com >/dev/null 2>&1; then
  echo "ERROR: gh is not authenticated. Run: gh auth login --hostname github.com --scopes repo" >&2
  exit 1
fi

if [ -z "$GH_TOKEN" ]; then
  GH_TOKEN="$(gh auth token || true)"
  export GH_TOKEN
fi

repo_args=()
for repo in "${REPOS[@]}"; do
  repo_args+=(--repo "$repo")
done

# Create venv via uv (if not exists) and install requirements
if [ ! -d ".venv" ]; then
  uv venv .venv
fi

if [ -f "requirements.txt" ]; then
  uv pip install -r requirements.txt
fi

# Generate Markdown and download images
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
.venv/bin/python "$SCRIPT_DIR/export_issues_prs.py" --fetch \
  --raw-root "$RAW_ROOT" \
  --out-root "$OUT_ROOT" \
  "${repo_args[@]}"

echo "Done. Output is in $OUT_ROOT/" 
