#!/bin/bash
# Project checks: syntax of every Python file and the unit tests.
set -euo pipefail
cd "$(dirname "$0")/.."
PYTHON=${PYTHON:-python3}

{ git ls-files -z '*.py'; git ls-files -z -o --exclude-standard '*.py'; } \
  | xargs -0 -r "$PYTHON" -m py_compile
"$PYTHON" -m unittest discover -s tests -p 'test_*.py'
for script in deploy/*.sh deploy/cookies/*.sh; do
  bash -n "$script"
done
echo "check: OK"
