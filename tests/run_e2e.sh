#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")/.."

python=.venv/bin/python
if [ ! -x "$python" ]; then
    echo "Create .venv and install tests/requirements-e2e.txt before running E2E coverage (see README.md)." >&2
    exit 1
fi
site_packages=$("$python" -c 'import site; print(site.getsitepackages()[0])')
if [ ! -d "$site_packages" ] || [ ! -w "$site_packages" ]; then
    echo "E2E subprocess coverage requires writable site-packages: $site_packages" >&2
    exit 1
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
