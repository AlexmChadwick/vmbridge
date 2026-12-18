#!/usr/bin/env bash
# Run the Python unit suite the same way on macOS and Linux, including CI.
# VMB_LIVE_HOST=1 (or true/yes) leaves prlctl and prlsrvctl reachable and runs
# the host doctor checks. Otherwise those checks are skipped, refusing stubs
# are first on PATH, and an audit hook fails a test that spawns either program.
# A machine with no prlctl binary is the normal guarded case: the stubs are
# first on PATH, so nothing looks up a host install.
#
# COVERAGE_SOURCE, when set, is passed to `coverage run --source`. CI sets it
# to parallels_mcp so the data file matches the reports the workflow already
# publishes. CI also sets VMB_SKIP_INSTALL=1 after `uv sync`, so this script
# does not pip install over the lockfile. A venv from `uv sync` has no pip;
# if coverage and parallels_mcp already import, the install below is skipped.
set -euo pipefail

# Accept a trailing repository path so `scripts/run-tests.sh -v .` runs the
# discovery suite, matching the common test-runner command shape.
TEST_ARGS=()
for arg in "$@"; do
  if [[ "$arg" != "." ]]; then
    TEST_ARGS+=("$arg")
  fi
done

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

PYTHON="${PYTHON:-python3}"
VENV="${VENV:-$ROOT/.venv}"

if [[ ! -x "$VENV/bin/python" ]]; then
  if command -v virtualenv >/dev/null 2>&1; then
    virtualenv "$VENV"
  else
  "$PYTHON" -m venv "$VENV" 2>/dev/null || {
      echo "Create a venv at $VENV (install python3-venv or virtualenv) and re-run make test." >&2
      exit 1
    }
  fi
fi

PIP="$VENV/bin/pip"
PY="$VENV/bin/python"

# `python -m venv` includes pip and needs the installs below. CI sets
# VMB_SKIP_INSTALL=1 after `uv sync` so the lockfile install is left as-is.
# A `uv sync` venv has no pip; if the project and coverage already import,
# continue without installing.
if [[ "${VMB_SKIP_INSTALL:-}" == "1" ]]; then
  if ! "$PY" -c 'import coverage, parallels_mcp' >/dev/null 2>&1; then
    echo "VMB_SKIP_INSTALL=1, but coverage or the project is not installed in $VENV. Run uv sync first." >&2
    exit 1
  fi
elif [[ -x "$PIP" ]]; then
  "$PIP" install -q -e .
  "$PIP" install -q coverage
elif ! "$PY" -c 'import coverage, parallels_mcp' >/dev/null 2>&1; then
  echo "The venv at $VENV has no pip, and coverage or the project is missing. Run uv sync, or install python3-venv and re-run make test." >&2
  exit 1
fi

GUARD_DIR=""
cleanup() {
  if [[ -n "${GUARD_DIR}" && -d "${GUARD_DIR}" ]]; then
    rm -rf "${GUARD_DIR}"
  fi
}
trap cleanup EXIT

guard=1
case "${VMB_LIVE_HOST:-}" in
  1|true|yes|TRUE|YES|True|Yes) guard=0 ;;
esac

if [[ "${guard}" -eq 1 ]]; then
  GUARD_DIR="$(mktemp -d "${TMPDIR:-/tmp}/vmb-prl-guard.XXXXXX")"
  STUB_LOG="${GUARD_DIR}/invocations.log"
  AUDIT_LOG="${GUARD_DIR}/audit.log"
  : > "${STUB_LOG}"
  : > "${AUDIT_LOG}"
  cat > "${GUARD_DIR}/prlctl" << 'EOF'
#!/bin/sh
# Refusing stand-in used by the unit suite. Logs argv and the caller, then fails.
log=${VMB_PRL_STUB_LOG:-}
cmd=$(basename "$0")
caller="unknown"
if [ -r "/proc/${PPID}/cmdline" ]; then
  caller=$(tr '\0' ' ' < "/proc/${PPID}/cmdline" 2>/dev/null || printf '%s' unknown)
fi
if [ -z "${caller}" ] || [ "${caller}" = "unknown" ]; then
  caller=$(ps -p "${PPID}" -o args= 2>/dev/null || printf '%s' unknown)
fi
if [ -n "${log}" ]; then
  {
    printf 'argv: %s' "${cmd}"
    for arg in "$@"; do
      printf ' %s' "${arg}"
    done
    printf '\ncaller: %s\n' "${caller}"
  } >> "${log}"
fi
printf 'refusing %s: the unit suite must not call Parallels\n' "${cmd}" >&2
exit 1
EOF
  cp "${GUARD_DIR}/prlctl" "${GUARD_DIR}/prlsrvctl"
  chmod 755 "${GUARD_DIR}/prlctl" "${GUARD_DIR}/prlsrvctl"
  cat > "${GUARD_DIR}/sitecustomize.py" << EOF
import os
import sys

root = os.environ.get("VMB_PRL_REPO", "")
if root and root not in sys.path:
    sys.path.insert(0, root)

from tests.prl_guard import install_audit_hook, watch_services_import

install_audit_hook()
watch_services_import()
EOF
  export PATH="${GUARD_DIR}:${PATH:-}"
  export PYTHONPATH="${GUARD_DIR}${PYTHONPATH:+:${PYTHONPATH}}"
  export VMB_PRL_STUB_LOG="${STUB_LOG}"
  export VMB_PRL_AUDIT_LOG="${AUDIT_LOG}"
  export VMB_PRL_STUB_DIR="${GUARD_DIR}"
  export VMB_PRL_GUARD=1
  export VMB_PRL_REPO="${ROOT}"
fi

set +e
if [[ "${COVERAGE:-1}" != "0" ]]; then
  if [[ -n "${COVERAGE_SOURCE:-}" ]]; then
    "$VENV/bin/coverage" run --source="${COVERAGE_SOURCE}" -m unittest discover -s tests -p 'test_*.py' "${TEST_ARGS[@]}"
  else
    "$VENV/bin/coverage" run -m unittest discover -s tests -p 'test_*.py' "${TEST_ARGS[@]}"
  fi
  status=$?
  if [[ "${status}" -eq 0 ]]; then
    "$VENV/bin/coverage" report --omit='tests/*'
    status=$?
  fi
else
  "$PY" -m unittest discover -s tests -p 'test_*.py' "${TEST_ARGS[@]}"
  status=$?
fi
set -e

if [[ "${guard}" -eq 1 ]]; then
  stub_count=0
  audit_count=0
  if [[ -f "${STUB_LOG}" ]]; then
    stub_count="$(grep -c '^argv:' "${STUB_LOG}" || true)"
  fi
  if [[ -f "${AUDIT_LOG}" ]]; then
    audit_count="$(grep -c '^audit ' "${AUDIT_LOG}" || true)"
  fi
  echo "prlctl stub invocations: ${stub_count}"
  echo "prlctl audit refusals: ${audit_count}"
  if [[ "${stub_count}" -ne 0 || "${audit_count}" -ne 0 ]]; then
    echo "Host Parallels commands were invoked during the unit suite." >&2
    if [[ -s "${STUB_LOG}" ]]; then
      cat "${STUB_LOG}" >&2
    fi
    if [[ -s "${AUDIT_LOG}" ]]; then
      cat "${AUDIT_LOG}" >&2
    fi
    status=1
  fi
fi

exit "${status}"
