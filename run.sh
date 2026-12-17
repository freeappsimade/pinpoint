#!/bin/sh
# Sets up a private Python environment on first run, then starts the app.
# Any arguments are passed through:  ./run.sh scan --top 50   |   ./run.sh report
set -e
cd "$(dirname "$0")"
# a setup made with a Python older than 3.11 (by an earlier version of this app) is rebuilt
if [ -x .venv/bin/python ] && ! .venv/bin/python -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
  echo "Rebuilding the Python environment with a newer Python"; rm -rf .venv
fi
if [ ! -x .venv/bin/python ]; then
  PY=""
  for c in python3.14 python3.13 python3.12 python3.11 python3; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then PY="$c"; break; fi
  done
  if [ -z "$PY" ]; then echo "Python 3.11 or newer is needed. Get it from https://www.python.org/downloads/ (on a Mac you can also run: brew install python)"; exit 1; fi
  echo "Setting up (first run only), using $("$PY" --version)"
  "$PY" -m venv .venv
fi
if ! cmp -s requirements.txt .venv/installed.txt; then
  .venv/bin/python -m pip install --quiet --disable-pip-version-check -r requirements.txt
  cp requirements.txt .venv/installed.txt
fi
exec .venv/bin/python -m app "$@"
