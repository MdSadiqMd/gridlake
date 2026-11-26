# `just` = everything from a fresh clone: download, build Silver, validate, test.
default: setup

# Download every missing source file, rebuild Silver, run all checks and tests
setup:
    ./scripts/setup.sh

# Download missing source files into Bronze
fetch:
    uv run arborum fetch all

# Rebuild Silver tables and docs/reports from Bronze
silver:
    uv run arborum silver

# New Gold build (promoted to data/gold/mcp_gold.parquet)
gold:
    uv run arborum gold

# Validate every layer
check:
    uv run arborum check

test:
    uv run python tests/test_core.py

# Format all Python code
fmt:
    uv run ruff format
