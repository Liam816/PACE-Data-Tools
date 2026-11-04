#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
source "${REPO_ROOT}/scripts/activate_repo_env.sh"
export PYTHONUNBUFFERED=1
export PYTHONPATH="${REPO_ROOT}${PYTHONPATH:+:${PYTHONPATH}}"
PYTHON_BIN="${PYTHON_BIN:-python}"

if ! "$PYTHON_BIN" -c 'import av, lz4.frame, numpy, pandas, pyarrow' 2>/dev/null; then
  printf 'Missing viewer dependencies. Install with:\n  %q -m pip install -r %q\n' "$PYTHON_BIN" "${REPO_ROOT}/requirements.txt" >&2
  exit 1
fi
exec "$PYTHON_BIN" -m tools.dataset_viewer.server "$@"
