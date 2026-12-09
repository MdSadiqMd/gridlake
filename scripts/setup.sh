#!/usr/bin/env bash
# Fresh clone -> complete, validated lake. Safe to re-run: every step skips what is already held.
#   1. install the locked dependencies
#   2. download every Bronze payload git does not hold (~5.6 GB, roughly an hour); each one is checked
#      against the sha256 in the manifest and put back at its original path, so earlier builds stay reproducible
#   3. rebuild Silver and the reports from Bronze
#   4. validate every layer (this rebuilds the committed Gold at its recorded as_of and compares) and run the tests
# The committed Gold table is not rebuilt; run `uv run gridlake gold` for a new build.
set -euo pipefail
cd "$(dirname "$0")/.."

command -v uv >/dev/null || { echo "uv is required: https://docs.astral.sh/uv/getting-started/installation/" >&2; exit 1; }

uv sync --locked
uv run gridlake fetch all
uv run gridlake silver
uv run gridlake check
uv run python tests/test_core.py
