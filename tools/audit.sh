#!/bin/sh
# The dependency audit, for tools/check.sh and the CI (.forgejo/workflows/ci.yml):
# the exceptions are kept here only. It resolves the dependencies from
# pyproject.toml; the labelprinter fork is not on PyPI and cannot be audited.
set -eu
cd "$(dirname "$0")/.."
# GHSA-rr9w-vmjp-9cg9 (CVE-2026-137940), Pillow 13.0.0: an integer division or
# modulo of INT32_MIN by -1 in ImageMath crashes. Tavletta does not use
# ImageMath (tests/test_layering.py checks). No fixed version yet: remove this
# exception, and that test, once Pillow has a fixed release.
exec .venv/bin/pip-audit --progress-spinner off \
  --ignore-vuln GHSA-rr9w-vmjp-9cg9 \
  .
