# Data lake design: Bronze, Silver, Gold

```
sources --fetch--> Bronze (raw bytes + manifest) --silver--> Silver (clean tables) --gold--> Gold (8,640 rows)
   IEX JSON API, IEX bid-area page        data/bronze/            data/silver/*.parquet       data/gold/
   NOAA GFS on AWS, ARCO-ERA5 on GCS                              docs/reports/*.md
   geoBoundaries, DoPT holiday PDFs
```

All layers are local files. Silver and Gold are Parquet, and Gold is also written as CSV.

## Sources and why they were chosen

| Data | Source | Why this one |
|---|---|---|
| MCP, MCV, bids, FSV, congestion (15 min and hourly) | IEX JSON API behind the official market-data pages (`/api/v1/dam/market-snapshot`) | The exchange's own figures for the auction itself. The undocumented API returns the same numbers as the "Market Snapshot" page the assignment links to. |
| Area prices and area volumes | `/api/v1/dam/area-price`, `/api/v1/dam/area-volume` | Same publisher. Area volumes exist only through this endpoint, not on the DAM page menu. |
| Bid area -> states | IEX bid-areas page (HTML) | The official mapping. It is used to name each area and link the weather states to their bid areas. |
| Reanalysis | ERA5 (ECMWF), via Google's public ARCO-ERA5 zarr copy | The standard hourly global reanalysis, 0.25 deg. Has 2 m temperature and dew point, 10 m and 100 m wind and a fractional land-sea mask. No account is needed (the ECMWF CDS API needs one). |
| Archived forecasts | NOAA GFS 0.25 deg, NODD bucket on AWS | The only free archive found with hourly steps, an exact issue time in every file name, and a per-file publication timestamp (S3 `LastModified`). Its 00Z run is published before DAM bidding opens. ECMWF open data has 3-hourly steps, and its 00Z run reaches AWS about 13:00 IST, after bidding. It remains an option for earlier runs (see weather.md). |
| Districts and states | geoBoundaries gbOpen IND ADM2 (2021, built from the Government's Local Government Directory) and ADM1 | Open licence. The API metadata dates each file. See weather.md for vintage caveats. |
| Holidays | Two published 2026 lists of central-government gazetted holidays (DoPT order, regional committees) | Official, and known a year ahead, so they are a valid feature. |

**When two sources disagree:**

- **National MCP vs area prices:** both are kept. The snapshot MCP is the target. Mismatches are flagged and
  explained in market.md.
- **Hourly vs 15-minute reports:** the hourly report is used only as a unit check. It always agrees: hourly
  MCV in MWh = sum(MW) x 0.25, and hourly MCP = the mean of the four quarter-hour MCPs.
- **GFS vs ERA5:** both are kept, with no blending. GFS feeds Gold because only it was available at decision
  time. ERA5 is the "truth" for measuring forecast error (`weather_forecast_vs_reanalysis`).
- **Several GFS runs predicting the same hour:** all are kept. Gold uses the latest run that was public at
  decision time.

## Bronze

- **Layout:** `data/bronze/<logical_key>/<retrieved_utc>_<sha12>.<ext>`.
- **Immutability:** files are written to `.part`, fsynced, atomically renamed and made read-only. They are
  never edited.
- **Manifest:** `data/bronze/manifest.jsonl` is append-only, with one line per retrieval. Fields:
  - `file_id` (sha256), `logical_key`, `path`, `url`, `retrieved_at_utc`, `bytes`
  - `valid`: false for payloads that failed validation (kept as evidence)
  - `duplicate_of_previous`: the bytes equal the current version, so no new file was written
  - `restored`: that version's file was absent, so these identical bytes were written back to its path
  - source extras: HTTP status and request params; for GFS, `byte_ranges`, `source_etag`, `source_size` and
    `source_last_modified_utc`
- **Revisions:** a revised source file (new bytes, same logical key) becomes a new file. A re-fetch of
  identical bytes only records the check, or, when that version's file is absent (a fresh clone), writes it
  back to its original path. A file that changes back to old content (A, B, A) counts as three
  versions.

| Logical key | One object = |
|---|---|
| `iex/dam_snapshot_15min/<date>` | National DAM snapshot of one delivery day (96 rows) |
| `iex/dam_snapshot_hourly/<date>` | Same day, hourly view (24 rows, MWh) |
| `iex/dam_area_price/<date>`, `iex/dam_area_volume/<date>` | 13-area prices / buy and sell volumes for one day |
| `iex/bid_areas_page` | The bid-area -> states HTML page |
| `iex/dam_product_page`, `iex/dam_timeline_diagram` | DAM product page and its timeline diagram (source of the decision time) |
| `iex/dam_snapshot_page/2026-11-11` | The public Market Snapshot page for one day; `arborum check` confirms it equals the API rows |
| `gfs/<YYYYMMDDHH>/listing` | S3 listing of one run (publication times) |
| `gfs/<run>/f<lead>.idx`, `gfs/<run>/f<lead>.grib2` | Index file and the 7 GRIB2 messages we need from one forecast step |
| `era5_arco/_zmetadata`, `era5_arco/{latitude,longitude,time/<chunk>}` | Store metadata and coordinate chunks needed to decode and verify |
| `era5_arco/<variable>/<YYYY-MM-DDTHH>` | One global hourly chunk of one variable (blosc-compressed float32) |
| `geoboundaries/IND/{ADM1,ADM2}/{meta,geojson}` | Boundary metadata and polygons |
| `holidays/cgewcc_{chennai,uttarakhand}_2026` | Holiday-list PDFs |

## Silver

A version is identified by (`source_file_id`, `retrieved_at_utc`): a file that changes and then changes back
repeats its sha256 but not its retrieval time.

**Lineage on every row:** `source_file_id` (the Bronze sha256) and `retrieved_at_utc` (when the lake first
held that version). Where it is meaningful there is also `available_at_utc` (when the world could know it).

**All versions are kept:** each IEX table and `weather_grid_hourly` hold the rows of every stored version
(weather rows carry their `logical_key`). `bronze.as_of(df, t)` picks
the version of each source file that the lake held at system time `t`, and returns all rows of that file
only, so versions are never mixed.

| Table | One row = | Unique key | Notes |
|---|---|---|---|
| `iex_dam_national` | one 15-min block of one delivery day, from one file version | delivery_date, block, source_file_id, retrieved_at_utc | MCP Rs/MWh; bids, MCV, FSV in MW (+ `mcv_mwh`, `fsv_mwh` = MW x 0.25); congestion bool; `available_at_utc` = D-1 13:00 IST, `fsv_available_at_utc` = D+3 00:00 IST |
| `iex_dam_hourly` | one hour of one day, one version | delivery_date, hour, source_file_id, retrieved_at_utc | MWh; used only for the unit check |
| `iex_dam_area_price` | one block x one bid area, one version | delivery_date, block, bid_area, source_file_id, retrieved_at_utc | final constrained prices; `available_at_utc` = D+3 (conservative) |
| `iex_dam_area_volume` | one block x one bid area, one version | delivery_date, block, bid_area, source_file_id, retrieved_at_utc | cleared buy and sell MW per area |
| `iex_bid_areas` | one bid area | bid_area | region and states covered |
| `iex_quality_flags` | one detected issue | series, field, delivery_date, block, issue, source_file_id | severity error / warn / info; see reports/part_a_quality.md |
| `holidays` | one holiday date | date | `scope` = all_india (on both lists) or regional_only |
| `regions` | one district or state polygon | region_level, region_id | district id = geoBoundaries shapeID; state id = tn / sk / rj; state = union of its districts |
| `grid_cells_static` | one 0.25 deg grid point near the states | lat, lon | land fraction `lsm` (ERA5), `elevation_m` from surface geopotential |
| `cell_region_weights` | one cell x region overlap | region_level, region_id, lat, lon | `overlap_km2`, `centre_inside`, `weight` = overlap x land fraction |
| `weather_grid_hourly` | one value: cell x hour x variable x source/run, one version | source, stream, run_init_utc, valid_time_utc, lat, lon, variable, source_file_id, retrieved_at_utc | long format, raw units (K, m/s, %); stream = era5 / era5t / gfs |
| `weather_cell_hourly` | one cell x hour x source/run | source, stream, run_init_utc, valid_time_utc, lat, lon | degC, %, m/s, with derived RH and wind speed; feeds the point lookup |
| `weather_region_hourly` | one district/state x hour x source/run | source, stream, run_init_utc, valid_time_utc, region_level, region_id | weighted means; `available_at_utc` = latest input publication |
| `weather_forecast_vs_reanalysis` | one GFS region-hour x variable | run_init_utc, valid_time_utc, region_level, region_id, variable | forecast, ERA5 value, error |

### Units and time zones

- **IEX:** blocks are IST calendar blocks (Asia/Kolkata, UTC+05:30, no daylight saving).
  - Block b of date d starts at d 00:00 IST + 15(b-1) min. The label "23:45 - 24:00" is block 96, and every
    label is checked to span exactly 15 minutes.
  - Both IST and UTC timestamps are stored.
  - The two IEX endpoints use different date formats (dd-mm-yyyy and yyyy-mm-dd). Both are parsed strictly,
    so a format change fails loudly.
- **Weather:** valid times are UTC on the hour, which is HH:30 IST. Units are converted from K to degC. RH (%)
  is computed from temperature and dew point with one formula for both sources: Magnus, with Alduchov and
  Eskridge 1996 constants. GFS's own RH is kept as `rh2m_native_pct`. Wind speed in m/s comes from u and v.
- **Every stored timestamp is timezone-aware.**

### Missing and overlapping records

- **Missing:** never filled. A missing block or value becomes a flag row (`missing_interval`,
  `missing_value`), and Gold leaves it null so `arborum check` fails. In the 90-day window there are none: see
  reports/part_a_quality.md.
- **Duplicates inside one file:** flagged `duplicate_interval` (error), with a note on whether the values
  conflict. None were found.
- **Overlap across versions** (the same day fetched twice): resolved per file by `as_of`, which never mixes
  rows from different versions of the same day.
- **Overlap across GFS runs** (the same valid hour predicted by up to three runs): every run is kept, keyed by
  `run_init_utc`. Selection happens in Gold, by publication time.

## Gold

- **What it is:** `data/gold/mcp_gold.parquet` (and `.csv`), one row per national delivery block, exactly
  90 x 96 = 8,640 rows. The column list with roles and units is in
  [reports/gold_dictionary.md](reports/gold_dictionary.md).
- **Point in time:** the decision time for delivery day D is D-1 10:00 IST, when bidding opens. Every
  `feature` column was public by then:
  - lags of earlier auctions, published by 13:00 on the day before their delivery
  - the calendar
  - the GFS run whose last needed file was on the bucket before 10:00 IST
- **Never features:** targets (`y_*`) and QA columns (`qa_*`) are outcomes. ERA5 is not in Gold because it
  appears about 5 days late, so it lives in Silver for analysis.
- **Hourly weather to 15-minute blocks:** GFS gives instantaneous values on the hour (HH:30 IST). The steps
  are:
  1. Average cells into the state value for each hour.
  2. Interpolate linearly in time to each block's midpoint (HH:07:30, :22:30, :37:30, :52:30 IST).

  Every midpoint lies between two forecast hours, so nothing is extrapolated. For a smooth field like
  temperature, linear interpolation is unbiased, whereas repeating the hourly value would create steps
  at :30.
- **The 83 days without weather:** the weather columns stay null and `has_weather_forecast` is false.
  Filling them with averages or climatology would invent data and teach a model a fake relationship.
  - **Training options:** train on the 672 weather rows, train a weather-free model on all 8,640 rows,
    or use a model that handles nulls natively.
  - **Extending:** run the same pipeline over more dates (see weather.md, "Extending").
- **Reproducibility:** every build has an `as_of` system time and writes
  `data/gold/builds/<as_of>_<code hash>/` with the table and `build.json` (input file hashes, code hash,
  output hash, GFS run per day).
  - `arborum gold --as-of <t>` rebuilds an earlier build into its own folder. It does not replace the current
    table.
  - For every source file, IEX and weather alike, the rebuild uses the version the lake held at `t`: the
    weather summaries are recomputed from the versioned grid.
  - The derived Silver views (`weather_cell_hourly`, `weather_region_hourly`) and the boundary weights
    describe the current state only.
