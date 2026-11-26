# Part B, Option 2: weather

Numbers quoted here come from [reports/part_b_weather.md](reports/part_b_weather.md), which `arborum silver`
regenerates.

## Choices

- **Week:** delivery days 2026-11-11 to 2026-11-17 (IST), inside the 90-day IEX window. It is the most recent
  week that ERA5T (preliminary ERA5) fully covered on 2026-11-26.
- **States:**

| State | Why | IEX bid area |
|---|---|---|
| Tamil Nadu | Major coastal city (Chennai), large wind fleet, so 100 m wind matters | S2 |
| Sikkim | Small and hilly (about 7,100 km^2, about 8.3 km of relief). Its districts are smaller than a few grid cells | E1 |
| Rajasthan | Largest solar and wind state, large interior desert | N2 |

- **Variables** (both datasets): 2 m temperature, 2 m dew point (RH derived; GFS also gives RH directly),
  and u/v wind at 10 m and 100 m.

## The two datasets

| | Reanalysis | Archived forecasts |
|---|---|---|
| Model | ERA5 (ECMWF), ERA5T stream for these dates | NOAA GFS 0.25 deg |
| Access | ARCO-ERA5 zarr on Google Cloud: one global chunk per variable per hour | NODD bucket on AWS: full GRIB2 per step, `.idx` byte index |
| Grid | 0.25 deg regular lat/lon (721 x 1440) | the same 0.25 deg grid (checked: both index the same points) |
| Time | hourly analyses, UTC | hourly forecast steps from each run's issue time, UTC |
| Available | about 5 days after real time; the exact copy time to ARCO is not published, so `available_at` = our retrieval time | per-file S3 `LastModified` |

### Forecast runs kept

The lake keeps three runs for each delivery day D. Each run predicts all 26 hours D-1 18:00 to D 19:00 UTC,
so every hour is predicted by three runs:

| Run | Leads (h) | Published (IST, observed) | Usable for D? |
|---|---|---|---|
| 18Z on D-2 | 24-49 | about 03:00-03:35 on D-1 | yes (fallback) |
| 00Z on D-1 | 18-43 | about 09:00-09:35 on D-1 | yes: the latest before the 10:00 IST decision time |
| 06Z on D-1 | 12-37 | about 15:00-15:30 on D-1 | no: after bidding closes |

- **What is recorded:** for every run, the issue time (`run_init_utc`), the publication time of each step
  (S3 `LastModified`, stored in Bronze through the listing) and the valid hour.
  - The listing was taken on 2026-11-25. `LastModified` is the object's last upload, so if NOAA ever
    re-uploaded a file this time would be later than first publication, never earlier. As a publication time
    it is therefore safe (conservative) for leakage.
- **How Gold chooses:** per day, the latest run that is complete and fully published by the decision time.
  If the 00Z run were ever late, the code would fall back to 18Z on its own.
- **Margin:** the 00Z runs landed 09:26-09:32 IST that week, 28-34 minutes before the decision time. A late
  00Z run is therefore a realistic production case, and the fallback handles it.

## From grid cells to districts and states

- **Boundaries:** geoBoundaries gbOpen.
  - Districts (ADM2): "Pathways Data Pvt. Ltd., lgdirectory.gov.in", representing 2021, source updated
    2023-01-19, ODbL 1.0.
  - States (ADM1): a different source (DataMeet, Census 2011 vintage).
  - The exact files, licences and build dates are in the report and in Bronze.
- **District to state:** ADM2 has no parent field, so each district is assigned to the state containing its
  representative point.
- **State polygon:** the union of its districts, so state and district summaries are consistent. The union
  differs from the ADM1 polygon by under 1% in area (see the report).

**How cells are weighted:**

1. **A cell is a box.** Each grid value covers the 0.25 deg box centred on its grid point (about 27 x 25 km,
   about 700 km^2 at these latitudes).
2. **Overlap, not centre-in-polygon.** For every district, the true area of the district inside each box is
   computed in an equal-area projection (EPSG:6933). A cell contributes in proportion to that overlap.
   Districts smaller than a cell therefore still get values (see "Small districts" below).
3. **Coastal cells.**
   - The boundaries stop at the coastline, so the overlap is already land.
   - But the *value* of a cell that is mostly sea is sea-like: milder temperature, stronger wind. Weights are
     therefore multiplied by the cell's ERA5 land fraction: `weight = overlap_km2 x land_fraction`.
   - If a region's land-weighted total were about zero, plain overlap would be used (`land_fallback`). This
     never triggers here.
   - The same mask is applied to GFS values, because the two grids are identical. GFS's own mask is binary,
     so this is an approximation, stated here.
   - The report compares land-weighted and area-only Tamil Nadu temperatures to show how much this choice
     matters.
4. **Small districts and districts with few or no grid-cell centres.**
   - Chennai district is about 175 km^2, a quarter of one cell, and Sikkim's districts are 700-4,300 km^2.
   - Centre-in-polygon assignment would give some of them no data at all. Overlap weighting gives every
     district a value from the cells it touches.
   - The report lists, per district, `n_cells`, `n_centres_inside` and `max_cell_share` (how much one cell
     dominates). A value of 1.0 means the district is effectively one cell, so its "summary" is that cell's
     value and carries the cell's limitations.
5. **Averaging.** A district or state value is `sum(w x) / sum(w)`. A state's weights are the sum of its
   districts' weights.
6. **Derived variables per cell before averaging.**
   - Wind speed comes from each cell's own u and v. Averaging u and v first would cancel opposite winds and
     understate speed, which drives wind generation.
   - RH comes from each cell's own temperature and dew point.
   - The mean u and v are also kept, for direction.

**Hilly terrain (Sikkim):** cell values are at model terrain height. An area-weighted Sikkim value is
dominated by high, cold North Sikkim, not by where people live and electricity is used. The report gives each
region's land-weighted mean elevation (from ERA5 surface geopotential). The GFS and ERA5 terrains also differ,
so part of their temperature gap is a height bias, not forecast error. Better options for a demand signal
would be a population-weighted mean, or a lapse-rate correction (about -6.5 degC/km) to a reference height.
Neither is applied here, so the method stays simple and auditable.

**Boundary vintage caveats:** the 2021 ADM2 file is older than some reorganisations.

- **Sikkim:** shows 4 districts. It has officially had 6 since 2021 (Pakyong and Soreng were carved out).
- **Rajasthan:** shows 33. The state created more in 2023 and partly reversed this in 2024, leaving 41 at
  last count.
- **Tamil Nadu:** shows 38, which matches the current count.
- **Chennai:** 175 km^2 matches the district before its 2018 expansion to about 426 km^2. This was not
  verified, so treat it as likely.

These caveats change district labels, not state totals.

## Hourly summaries and the point lookup

- **Tables:** `weather_region_hourly` holds one row per (source, run, valid hour, district or state) with
  `t2m_c`, `d2m_c`, `rh2m_pct`, `ws10_ms`, `ws100_ms`, u/v means, `n_cells`, lineage and `available_at_utc`.
  `weather_cell_hourly` holds the per-cell values.
- **Lookup:** `uv run arborum lookup <lat> <lon> <UTC hour> [--source gfs --run <init>]` returns three
  values:
  - bilinear interpolation of the 4 surrounding grid points
  - the nearest grid point
  - the nearest *land* grid point (land fraction >= 0.5)
- **Examples:** the report shows two.
  - Chennai Central (13.0827 N, 80.2707 E), for both ERA5 and the GFS 00Z run. Its nearest grid point is 40%
    sea.
  - Kanyakumari (8.078 N, 77.541 E). Its nearest grid point is 97% sea, so the nearest-land value is the one
    to use.

## Linking weather to the 15-minute market

See data_lake.md, "Gold": state hourly values from the selected GFS run, linearly interpolated to block
midpoints. The 83 days without weather stay null.

## Extending to more variables or runs

- **More variables:** add a line to `GFS_FIELDS` (GFS `.idx` signature) and to `ERA5_VARS` (ARCO variable
  name). The long Silver table needs no schema change. Derived columns go in `weather.cells`.
  - The most price-relevant gap is solar irradiance: `DSWRF:surface` in GFS (present in the idx), and
    `surface_solar_radiation_downwards` in ERA5. Midday solar is what pulls MCP down.
  - Cloud cover and precipitation (hydro, cooling load) would follow.
- **More runs or dates:**
  - Extend `WEATHER_START`/`WEATHER_END`, or add offsets to `GFS_RUN_OFFSETS_H`.
  - Backfilling the 00Z D-1 run for all 90 days would fill Gold's weather columns for every row. That is
    about 0.15 GB of GRIB subsets per day.
  - The point-in-time selection, interpolation and checks already handle any number of runs.
- **Other models:** ECMWF IFS open data (3-hourly steps at 0.25 deg) could be added the same way, with its
  publication time recorded.
  - Its 00Z run of D-1 reaches AWS around 13:00 IST, after bidding, so for D it would only be stored, not used.
  - Its 12Z and 18Z runs of D-2 are public well before D-1 10:00 IST, so they could serve as an alternative
    or ensemble member.
