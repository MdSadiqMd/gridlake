# gridlake: a small data lake for forecasting the IEX Day-Ahead Market price

This lake collects 90 days of the Indian Energy Exchange (IEX) Day-Ahead Market (DAM) clearing price (MCP)
and volume (MCV) at 15-minute resolution, plus hourly weather (reanalysis and archived forecasts) for three
states. It builds one leakage-safe Gold table, 8,640 rows, ready to train an MCP model.

- **Market:** IEX DAM MCP, MCV, bids, FSV and congestion for the 90 delivery days 2026-08-24 to 2026-11-21,
  national plus all 13 bid areas (prices and volumes), with completeness flags per series.
- **Weather:** ERA5 reanalysis and NOAA GFS archived forecasts (three overlapping runs per
  day, with issue and publication times) for Tamil Nadu, Sikkim and Rajasthan, 2026-11-11 to 2026-11-17. The
  results are hourly district and state summaries and a lat/lon lookup.
- **Lake:** Bronze (raw bytes + manifest, versioned), Silver (clean tables with lineage), Gold (one row per
  delivery block).

## Quick start

Needs [uv](https://docs.astral.sh/uv/) and, optionally, [just](https://github.com/casey/just). One command takes a
fresh clone to a complete, validated lake:

```bash
just            # or ./scripts/setup.sh
```

It installs the locked dependencies, downloads the weather GRIB/zarr chunks and boundary polygons that git does
not hold (about 5.6 GB, roughly an hour), rebuilds Silver and the reports, runs `gridlake check` (which rebuilds
the committed Gold at its recorded `as_of` and compares) and runs the tests. Every download is checked against
the sha256 in the manifest and put back at its original path, so earlier builds stay reproducible. Re-running
skips what is already held. Re-downloaded ERA5 can differ once ERA5T is replaced by final ERA5 (2-3 months
later); it is then kept as a new version and the original version cannot be restored.

The steps one by one (`just fetch`, `just silver`, `just gold`, `just check`, `just test`):

```bash
uv sync
uv run gridlake fetch all        # Bronze: IEX, holidays, boundaries, ERA5, GFS (skips what is already held)
uv run gridlake silver           # Silver tables + docs/reports/iex_quality.md, weather_coverage.md
uv run gridlake gold             # Gold: data/gold/mcp_gold.parquet (+ .csv, build.json, builds/<id>/)
uv run gridlake check            # validates every layer -> docs/reports/checks.md (exit 1 on failure)
uv run python tests/test_core.py

uv run gridlake trace 2026-11-14 76 fc_tn_t2m_c          # one Gold value back to its Bronze files
uv run gridlake lookup 13.0827 80.2707 2026-11-14T09:00Z  # weather at Chennai Central
```

## Where to find what

| Question | Answer in |
|---|---|
| The problem this project solves, and why it is hard | [docs/problem.md](docs/problem.md) |
| How the DAM works, what MCP/MCV mean, what is known before clearing | [docs/market.md](docs/market.md) |
| Sources and why; Bronze/Silver/Gold tables, keys, units, time zones, versions | [docs/data_lake.md](docs/data_lake.md) |
| Weather sources, runs, grid-to-district method, coastal and small districts, extensions | [docs/weather.md](docs/weather.md) |
| Daily updates, missing intervals, failed runs, corrections and reproducibility | [docs/operations.md](docs/operations.md) |
| Gold columns | [docs/reports/gold_dictionary.md](docs/reports/gold_dictionary.md) |
| IEX completeness flags | [docs/reports/iex_quality.md](docs/reports/iex_quality.md) |
| Weather coverage, run times, forecast vs reanalysis, lookup example | [docs/reports/weather_coverage.md](docs/reports/weather_coverage.md) |
| Validation results | [docs/reports/checks.md](docs/reports/checks.md) |
| A worked example, traced end to end | [docs/walkthrough.md](docs/walkthrough.md) |
| Decisions log | [docs/decisions.md](docs/decisions.md) |

## Layout

```
src/gridlake/
  config.py      every fixed choice: windows, states, sources, decision time
  bronze.py      immutable raw files + append-only manifest; versions and as-of selection
  iex.py         IEX fetch, Silver tables, quality flags
  holidays.py    official gazetted holiday lists
  boundaries.py  districts/states, grid-cell weights
  era5.py        ERA5 (ARCO zarr) fetch and decode
  gfs.py         GFS run listing, byte-range fetch, decode
  weather.py     per-cell variables, district/state summaries, forecast vs reanalysis, point lookup
  gold.py        point-in-time Gold build, data dictionary, trace
  pipeline.py    layer builds and generated reports
  checks.py      validation suite
  cli.py         `gridlake` command
tests/test_core.py
data/            bronze/ silver/ gold/  (bulky Bronze payloads and 2 large Silver tables are rebuilt, not committed)
scripts/setup.sh one-shot setup (also `just`)
```
