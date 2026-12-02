#!/bin/sh
# Clones the four projects and builds the three test interpreters that ab.py expects.
#   tools/dj   what Django's test suite needs (Django itself is imported from the workspace)
#   tools/py   pytest, for Werkzeug and SymPy
#   tools/pyt  what pytest's own test suite needs, without an installed pytest
# The pinned versions in requirements/ were installed on Python 3.14.
set -eu
cd "$(dirname "$0")"
mkdir -p repos tools
for url in https://github.com/django/django https://github.com/pallets/werkzeug \
           https://github.com/pytest-dev/pytest https://github.com/sympy/sympy; do
    name=$(basename "$url")
    [ -d "repos/$name" ] || git clone -q "$url.git" "repos/$name"
done
for env in dj py pyt; do
    [ -x "tools/$env/bin/python" ] || python3 -m venv "tools/$env"
    "tools/$env/bin/pip" -q install -r "requirements/$env.txt"
done
