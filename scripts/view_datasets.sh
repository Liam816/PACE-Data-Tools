#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
source "${REPO_ROOT}/scripts/activate_repo_env.sh"
# External annotation location for the read-only GPP dataset mount.
export PACE_GROUNDING_DATASET="${PACE_GROUNDING_DATASET:-/mnt/oss/post-train/data_collection/gpp/lerobot/pick_place_20261125}"
export PACE_GROUNDING_META="${PACE_GROUNDING_META:-/mnt/cpfs/heping/outputs/pick_place_20261125/meta}"
export PYTHONUNBUFFERED=1
export PYTHONPATH="${REPO_ROOT}${PYTHONPATH:+:${PYTHONPATH}}"
PYTHON_BIN="${PYTHON_BIN:-python}"

if ! "$PYTHON_BIN" -c 'import av, lz4.frame, numpy, pandas, pyarrow' 2>/dev/null; then
  printf 'Missing viewer dependencies. Install with:\n  %q -m pip install -r %q\n' "$PYTHON_BIN" "${REPO_ROOT}/requirements.txt" >&2
  exit 1
fi
exec "$PYTHON_BIN" -m tools.dataset_viewer.server "$@"
