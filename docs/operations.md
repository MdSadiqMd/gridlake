# Running the lake every day

The lake is built to be re-run: every command is idempotent, Bronze is append-only, and Silver and Gold are
pure functions of Bronze. A scheduler (cron, Airflow or a launchd job) would run one sequence a day after
the DAM results are final (13:00 IST), and once more after IEX's T+2 upload of real-time curtailment.

## Daily sequence

```bash
uv run gridlake fetch iex --days <D-3>:<D+1> --refresh   # new auction (D+1) and re-check of the T+2 window
uv run gridlake fetch gfs                               # new runs (also era5, boundaries, holidays as needed)
uv run gridlake silver                                  # rebuild Silver + reports from Bronze
uv run gridlake gold || alert                           # new build in data/gold/builds/<id>; promoted only if valid
uv run gridlake check || alert                          # validate every layer of the promoted lake
```

`gold` runs the Gold table checks (row count, complete targets and lags, no leakage, forecast coverage) on the
new build before promoting it. A failing build is kept in its own folder for inspection, the current table is
left untouched, and the command exits non-zero. `check` then validates Bronze, Silver and the published Gold.

Moving the window forward means changing the dates in `config.py`. In production they would be arguments,
but this project studies one fixed window, so they are constants here.

## How new files are detected

- **IEX:** one request per delivery day and endpoint.
  - With `--refresh`, a day is fetched again and its bytes hashed (sha256).
  - Identical bytes add only a manifest line (`duplicate_of_previous: true`), which records that the source
    was checked and unchanged at that time.
  - Different bytes become a new version file next to the old one.
  - Re-fetching the last 3 days catches any T+2 revision.
- **GFS:** the S3 listing of each run is stored, and `LastModified` per object tells when each forecast step
  was published.
  - A run is usable for day D only when all 26 hours it must predict are present in Silver and the last of
    them was published by the decision time.
  - An ETag check on every byte range catches a file replaced mid-download.
- **ERA5 (ARCO):** `.zmetadata` is fetched on every run. Its attributes `valid_time_stop_era5t` and
  `last_updated` show new data, and `valid_time_stop` advancing past our dates shows the switch from ERA5T to
  final ERA5. Chunks are then re-fetched with `--refresh`, and changed bytes become new versions.

## Detecting a missing delivery interval

There are three independent nets, each built from config rather than from the data, so a silently absent day
is still caught:

1. **Watermark:** `gridlake check` compares the logical keys the window requires (every day x endpoint, GFS run
   x lead, ERA5 hour) with the manifest. Anything absent fails the check.
2. **Grid completeness:** the Silver quality step builds the expected 96 blocks for every day of every series
   (national plus 13 areas for price and for volume). It flags `missing_interval`, `duplicate_interval`,
   `missing_value`, `bad_period_label` and `date_mismatch` in `iex_quality_flags`. Any of these inside the
   window fails the check.
3. **Gold:** the Gold row count must be exactly 90 x 96, and targets and lags must be non-null. A missing block
   leaves a null target, which fails the check rather than being imputed.

## Recovering from a failed run

- **Downloads:**
  - Each file is written to `.part`, fsynced, then atomically renamed, so a crash never leaves a half file
    under a real name.
  - The manifest line is appended only after the rename, and an unreadable last manifest line is skipped with
    a warning.
  - A file renamed but not yet recorded shows up as an orphan in `gridlake check`.
  - Re-running `fetch` downloads only what the manifest lacks.
- **Builds:**
  - Silver and Gold are rebuilt from Bronze every run, so a failed build is fixed by re-running it.
  - Each Gold build writes its own folder first. The current `data/gold/mcp_gold.parquet` and `build.json` are
    then swapped in with `os.replace`, so readers never see a half-written table.
- **Concurrency:** `data/.lock` (flock) stops two pipeline processes from interleaving manifest writes or
  rebuilding the same files.
- **Retries:** HTTP 429 and 5xx responses are retried with exponential backoff. Invalid IEX payloads are kept
  in Bronze with `valid: false` and then raise, so the evidence survives and the run stops.

## Applying a correction while keeping earlier forecasts reproducible

This lake keeps two clocks:

- **Publication time (`available_at_utc`):** when the world could know a value.
  - For GFS, the S3 `LastModified`.
  - For IEX auction results, D-1 13:00 IST.
  - For final-stage values that a T+2 upload could still change (FSV, area tables), D+3 00:00 IST:
    deliberately conservative (market.md).
  - For ERA5, our retrieval time.

  Features in Gold must satisfy `available_at <= decision time`. Gold records the latest one per row in
  `feature_available_at_max_utc`, and `gridlake check` asserts it.
- **System time (`retrieved_at_utc`):** when *our lake* first held a version.
  `gold --as-of T` uses, for every source object, the newest version retrieved at or before T, which
  reproduces exactly what a forecast made at T saw.

A correction (IEX re-publishes a day, or ERA5T becomes final ERA5) flows like this:

1. `fetch --refresh` stores the new bytes as a new version. The old file stays untouched.
2. `silver` keeps rows from *all* versions, each tagged with `source_file_id` and `retrieved_at_utc`.
3. `gold` (default `as_of` = now) picks the corrected version, and a new build folder is written.
4. The build that produced an old forecast is rebuilt with `gridlake gold --as-of <its as_of>` into a new
   folder, without touching the current table.
   - For IEX tables and the weather grid, it selects the versions held at that time, and the weather summaries
     are recomputed from them.
   - `gridlake check` rebuilds the current build this way and compares the table with the stored one.
   - No real source revision happened during this work, so the versioning path is shown by
     `tests/test_core.py::test_bronze_versions_and_as_of_with_revert` (a file revised and then reverted: each
     `as_of` selects the version held at that time).
5. Every build's `build.json` lists its `as_of`, the code hash, the sha256 of every input file and of the
   output, and the GFS run chosen for each day.

**What is not versioned:** boundary weights and holidays always use the latest Bronze version. They change
rarely, and a change would show up as new Bronze versions.

**A fresh clone:** the repository holds the manifest, the raw IEX and holiday files, the GFS listings, the
ERA5 store metadata, the boundary metadata, Silver (except the two largest derived tables) and Gold. The GRIB
and zarr chunks and the boundary polygons, about 5.6 GB, are not committed. `just setup` (scripts/setup.sh)
downloads whatever the manifest lists but the disk lacks, then rebuilds Silver and runs the checks.

- **Byte-identical restore:** when downloaded bytes equal the version the manifest already records,
  `bronze.store` writes them back to that version's original path, with a `restored` manifest line. The version
  keeps its original retrieval time, so `gold --as-of` of an earlier build still selects it. Boundaries are
  re-downloaded from the snapshot URL in the manifest, not from the API, which may point to a newer snapshot.
- **Why the small metadata files are committed:** the ERA5 `.zmetadata` and the geoBoundaries API response
  change daily, so a re-download could never match the recorded sha256.
- **When a source changed meanwhile:** the new bytes become a new version, and the old version stays listed
  but absent, so `gridlake check` fails on it. This will happen to ERA5 once ERA5T becomes final ERA5 (2-3
  months later). Gold does not use ERA5, but the lost version can only be recovered from a copy of Bronze,
  which a production lake would keep in object storage.

**Limit of the backfill:** this lake was first built on 2026-11-26, so `--as-of` can only reproduce builds
made after that date. For the historical days we hold one version, retrieved after their T+2 window. We
therefore assume the auction outputs (MCP, MCV, bids) were not revised after 13:00 on D-1. IEX's note says
only real-time curtailment arrives at T+2. The columns that could carry it (FSV, area tables) are not used
as features.

## Producing tomorrow's feature row (daily inference)

The project uses a fixed 90-day training window, so `config.py` holds fixed dates. Gold is a training table,
and `gridlake check` requires every target to be present. A production forecaster also needs the row for
delivery day D+1 at D 10:00 IST, before its target exists. What changes:

1. **Window as arguments:** replace the fixed dates with a `--through` delivery date (training) plus an
   `--inference-day`. `iex_days()`, the watermark and the expected-interval grid already derive from those
   dates.
2. **Inference build:** the same `gold.build` code produces the D+1 rows with targets null.
   - The lags need D (published D-1 13:00) and D-6, both already fetched.
   - The calendar needs nothing new.
   - Weather needs the GFS 00Z run of D, chosen by the same `select_run` against the same decision time.
3. **Checks for inference rows:** the target non-null check is skipped. The leakage check
   (`feature_available_at_max_utc <= decision_time_utc`), the watermark for the inputs and the
   reproducibility check all stay.
4. **Same sequence, every morning:**
   - 09:40 IST: fetch the 00Z GFS run, falling back to 18Z if it is late.
   - Then: inference build, then check, then hand the row to the model, all before bidding opens at 10:00.
   - After 13:00: fetch the auction results, which become the next day's lags and the training labels.

This is not implemented here. The pieces it needs (point-in-time run selection, per-row publication times,
`as_of` builds) are the ones the training build already uses and tests.
