#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")/.."

if [ -x .venv/bin/python ]; then
    python=.venv/bin/python
else
    python=python3
fi
export COVERAGE_RCFILE="$PWD/tests/coverage-e2e.ini"
export COVERAGE_FILE="$PWD/.coverage.e2e"

rm -f coverage-e2e.json
"$python" -m coverage erase
test_status=0
"$python" -m coverage run tests/test_e2e.py || test_status=$?
"$python" -m coverage combine
"$python" -m coverage report -m
"$python" -m coverage json -o coverage-e2e.json
exit "$test_status"
