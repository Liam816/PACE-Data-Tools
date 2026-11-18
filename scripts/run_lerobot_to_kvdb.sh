#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

usage() {
  cat <<'EOF'
Usage: bash scripts/run_lerobot_to_kvdb.sh DATASET_DIR [DATASET_DIR ...] [--] --urdf URDF [CONVERTER_ARGS...]
       URDF=/path/to/robot.urdf bash scripts/run_lerobot_to_kvdb.sh DATASET_DIR [DATASET_DIR ...] [-- CONVERTER_ARGS...]

Example:
PYTHON_BIN=/usr/local/bin/python bash scripts/run_lerobot_to_kvdb.sh \
  /mnt/cpfs/heping/data/private/atom_20261104_113657 \
  /mnt/cpfs/heping/data/private/atom_20261104_115614 \
  /mnt/cpfs/heping/data/private/atom_20261104_120616 \
  -- --urdf P3-AtomW-HRChassis-URDF-0630.urdf

Convert datasets in order; each output is a sibling named DATASET_DIR_kvdb.
Specify a filename from scripts/lerobot_to_kvdb/urdf/ or an absolute path to a .urdf file.
The entire batch uses the same URDF.
Put shared converter options after all dataset paths (the -- separator is optional).
Relative dataset paths are resolved from the caller's working directory.
The batch stops on the first failure. Existing non-empty outputs require FORCE=true.

Legacy single-dataset mode:
  INPUT_DIR=/path [OUTPUT_DIR=/path] bash scripts/run_lerobot_to_kvdb.sh --urdf URDF
Converter options: python scripts/lerobot_to_kvdb/convert.py --help
EOF
}

DATASET_DIRS=()
CONVERTER_ARGS=()
while (( $# > 0 )); do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --) shift; CONVERTER_ARGS=("$@"); break ;;
    -*) CONVERTER_ARGS=("$@"); break ;;
    *) DATASET_DIRS+=("$1"); shift ;;
  esac
done

LEGACY_OUTPUT_DIR=""
if (( ${#DATASET_DIRS[@]} == 0 )); then
  if [[ -z "${INPUT_DIR:-}" ]]; then
    usage >&2
    exit 2
  fi
  DATASET_DIRS=("$INPUT_DIR")
  LEGACY_OUTPUT_DIR="${OUTPUT_DIR:-}"
fi

# Inputs/outputs are managed here so shared options cannot redirect the batch.
if (( ${#CONVERTER_ARGS[@]} > 0 )); then
  for arg in "${CONVERTER_ARGS[@]}"; do
    case "$arg" in
      --input-dir|--input-dir=*|--output-dir|--output-dir=*)
        printf 'ERROR: pass dataset paths before options; outputs are derived automatically.\n' >&2
        exit 2
        ;;
    esac
  done
fi

# Validate every input before starting, and remove trailing slashes and /./ parts.
# Keep the caller's working directory so relative paths have their usual meaning.
for index in "${!DATASET_DIRS[@]}"; do
  input_dir="${DATASET_DIRS[$index]}"
  if [[ ! -d "$input_dir" || ! -f "$input_dir/meta/info.json" ]]; then
    printf 'ERROR: not a local LeRobot dataset (missing meta/info.json): %s\n' "$input_dir" >&2
    exit 2
  fi
  DATASET_DIRS[$index]="$(cd "$input_dir" && pwd -P)"
done

source "${REPO_ROOT}/scripts/activate_repo_env.sh"
export PYTHONUNBUFFERED=1

PYTHON_BIN="${PYTHON_BIN:-python}"
ROBOT="${ROBOT:-auto}"
URDF="${URDF:-}"
FORCE="${FORCE:-false}"
NO_SEGMENTS="${NO_SEGMENTS:-true}"
SKIP_VERIFY="${SKIP_VERIFY:-false}"
SKIP_ACTION_STATE_CHECK="${SKIP_ACTION_STATE_CHECK:-false}"
CODEC="${CODEC:-libx264}"
CRF="${CRF:-18}"
GOP="${GOP:-15}"
PRESET="${PRESET:-veryfast}"

COMMON_ARGS=(
  --robot "$ROBOT"
  --codec "$CODEC"
  --crf "$CRF"
  --gop "$GOP"
  --preset "$PRESET"
)

if [[ -n "$URDF" ]]; then
  COMMON_ARGS+=(--urdf "$URDF")
fi
if [[ "$FORCE" == "true" ]]; then
  COMMON_ARGS+=(--force)
fi
if [[ "$NO_SEGMENTS" == "true" ]]; then
  COMMON_ARGS+=(--no-segments)
fi
if [[ "$SKIP_VERIFY" == "true" ]]; then
  COMMON_ARGS+=(--skip-verify)
fi
if [[ "$SKIP_ACTION_STATE_CHECK" == "true" ]]; then
  COMMON_ARGS+=(--skip-action-state-check)
fi

total=${#DATASET_DIRS[@]}
current=0
for input_dir in "${DATASET_DIRS[@]}"; do
  current=$((current + 1))
  output_dir="${LEGACY_OUTPUT_DIR:-${input_dir}_kvdb}"
  CMD=(
    "$PYTHON_BIN"
    "${REPO_ROOT}/scripts/lerobot_to_kvdb/convert.py"
    --input-dir "$input_dir"
    --output-dir "$output_dir"
    "${COMMON_ARGS[@]}"
  )
  if (( ${#CONVERTER_ARGS[@]} > 0 )); then
    CMD+=("${CONVERTER_ARGS[@]}")
  fi
  printf '\n[%d/%d] %s -> %s\n' "$current" "$total" "$input_dir" "$output_dir"
  printf '+ '; printf '%q ' "${CMD[@]}"; printf '\n'
  if "${CMD[@]}"; then
    printf '[%d/%d] done\n' "$current" "$total"
  else
    status=$?
    printf 'ERROR: [%d/%d] conversion failed (exit %d): %s\n' "$current" "$total" "$status" "$input_dir" >&2
    exit "$status"
  fi
done
printf '\nAll %d dataset(s) converted successfully.\n' "$total"
