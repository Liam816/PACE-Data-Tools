#!/usr/bin/env bash

# Use an explicitly selected environment, the project's .venv, or the active
# Python environment. PACE-Data-Tools does not import code from Evo-RL.
if [[ -z "${REPO_ROOT:-}" ]]; then
  REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
fi

if [[ -n "${REPO_ENV_DIR:-}" ]]; then
  if [[ ! -f "${REPO_ENV_DIR}/bin/activate" ]]; then
    printf 'ERROR: environment activation script not found: %s/bin/activate\n' "$REPO_ENV_DIR" >&2
    return 1
  fi
  # shellcheck disable=SC1091
  source "${REPO_ENV_DIR}/bin/activate"
elif [[ -z "${PYTHON_BIN:-}" && -z "${VIRTUAL_ENV:-}" && -z "${CONDA_PREFIX:-}" && -f "${REPO_ROOT}/.venv/bin/activate" ]]; then
  # shellcheck disable=SC1091
  source "${REPO_ROOT}/.venv/bin/activate"
fi
