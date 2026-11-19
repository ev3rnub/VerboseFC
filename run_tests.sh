#!/usr/bin/env bash
# F14 one-command test runner. Usage:
#
#   bash run_tests.sh            every src/test_*.py as a plain script,
#                                first failure stops the run (exit non-zero)
#   bash run_tests.sh --pytest   one `python -m pytest src/` process instead
#
# The suite needs pandas/streamlit/plotly (+ pytest for --pytest mode). The
# interpreter is $PYTHON when set, else the first of python3.13/python3.14/
# python3 whose module set satisfies the suite — pick the one matching the
# checkout's requirements.txt when several exist.
set -u
cd "$(dirname "$0")"

has_mods() { "$1" -c "import pandas, streamlit, plotly" >/dev/null 2>&1; }

PY="${PYTHON:-}"
if [ -n "$PY" ]; then
  :
elif has_mods python3.13; then
  PY=python3.13
elif has_mods python3.14; then
  PY=python3.14
elif has_mods python3; then
  PY=python3
elif command -v python3.13 >/dev/null 2>&1; then
  PY=python3.13
elif command -v python3 >/dev/null 2>&1; then
  PY=python3
else
  echo "run_tests.sh: no python3 interpreter found" >&2
  exit 2
fi

shopt -s nullglob
suites=(src/test_*.py)
if [ ${#suites[@]} -eq 0 ]; then
  echo "run_tests.sh: no test suites found under src/" >&2
  exit 2
fi

if [ "${1:-}" = "--pytest" ]; then
  if ! "$PY" -c "import pytest, pandas, streamlit, plotly" >/dev/null 2>&1; then
    echo "run_tests.sh: $PY is missing pytest/pandas/streamlit/plotly —" >&2
    echo "  install the test env first (pip install -r src/requirements.txt)" >&2
    echo "  or point PYTHON= at an interpreter that has them." >&2
    exit 2
  fi
  echo "== $PY -m pytest src/ -q"
  exec "$PY" -m pytest src/ -q
fi

fail=0
for f in "${suites[@]}"; do
  t="${f#src/}"
  echo "== $PY src/$t"
  (cd src && "$PY" "$t") || { echo "FAIL: $f"; fail=1; break; }
done
exit $fail
