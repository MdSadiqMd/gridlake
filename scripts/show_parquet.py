"""Print a Parquet file: shape, column types and the first rows.

    uv run python scripts/show_parquet.py [path] [rows]
    uv run python scripts/show_parquet.py data/silver/iex_dam_national.parquet 20
"""

import sys

import pandas as pd

path = sys.argv[1] if len(sys.argv) > 1 else "data/gold/mcp_gold.parquet"
rows = int(sys.argv[2]) if len(sys.argv) > 2 else 10

df = pd.read_parquet(path)
print(f"{path}: {len(df):,} rows x {df.shape[1]} columns\n")
print(df.dtypes.to_string(), "\n")
with pd.option_context("display.max_columns", None, "display.width", 200):
    print(df.head(rows))
