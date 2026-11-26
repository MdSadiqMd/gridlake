# Worked example: one row of Gold, end to end

**The row:** delivery day 2026-11-11, block 75 (18:30-18:45 IST, the evening ramp). It sits inside the
weather week and is one of only four congested blocks that week. Reproduce every number below with
`uv run arborum trace 2026-11-11 75 <column>` and the `lookup` command at the end.

## 1. The auction behind the target

- **Bidding:** the auction for 11 Nov ran on 10 Nov. Bids were taken 10:00-11:00 IST and results were final
  by 13:00 IST. The **decision time** for this row is therefore 2026-11-10 10:00 IST (04:30 UTC).
- **Silver** (`iex_dam_national`) has this block's figures:

| Field | Value |
|---|---|
| Buy bids | 12,620.9 MW |
| Sell bids | 6,241.4 MW |
| MCV | 4,254.1 MW (= 1,063.5 MWh over 15 minutes) |
| MCP | Rs 6,500.71/MWh |
| Congestion | YES |

- **Gold target:** `y_mcp_rs_mwh = 6500.71`.
- **Source:** Bronze file
  `iex/dam_snapshot_15min/2026-11-11/20261125T190054052498Z_6de7859da02a.json`, fetched from
  `https://www.iexindia.com/api/v1/dam/market-snapshot?interval=ONE_FOURTH_HOUR&fromDate=11-11-2026&toDate=11-11-2026`
  on 2026-11-25 19:00:54 UTC.
- **Market splitting:** `iex_dam_area_price` shows S3 (Kerala) at Rs 8,001.91 and the other 12 areas at
  Rs 6,040.06. Kerala could not import enough over the constrained corridor, so it cleared higher.
  - The snapshot MCP of 6,500.71 lies between the two area prices. It comes from the first, unconstrained
    matching, before the corridor check split the market (see market.md, "What MCP and MCV represent").
  - Trades in this block settled at their area's ACP. MCP is the national reference price that the
    assignment asks to forecast.

## 2. Lagged market features (known at decision time)

- **`mcp_lag1d = 5056.64`:** the same block on 10 Nov. That auction ran on 9 Nov and was public by 9 Nov
  13:00 IST, before the 10 Nov 10:00 IST decision time. Its Bronze file is
  `iex/dam_snapshot_15min/2026-11-10/...dfdf843b3539.json`.
- **`mcp_max_lag1d = 6000.18`:** the highest of the 96 blocks of 10 Nov.
- **`feature_available_at_max_utc`:** records the latest publication time among the features. Checks assert
  it is never later than `decision_time_utc`.

## 3. The weather forecast feature

`fc_tn_t2m_c = 24.97` (degC):

1. **Run choice.** Three GFS runs predict this hour. The 00Z run of 10 Nov had all its files on the NOAA
   bucket by 04:02:38 UTC (09:32 IST), 28 minutes before the decision time, so it is chosen. The 06Z run of
   10 Nov is newer but appeared at 15:27 IST, after bidding. Using it would be look-ahead, and the selection
   rejects it.
2. **Block midpoint.** The midpoint is 18:37:30 IST = 13:07:30 UTC, at lead 37.1 h.
3. **Bracketing hours.** The Tamil Nadu state means (`weather_region_hourly`, 217 cell weights) are 25.037 at
   13:00 UTC (file `gfs/2026111000/f037.grib2`) and 24.466 at 14:00 UTC (`f038.grib2`).
4. **Interpolation.** 25.037 + (7.5/60) x (24.466 - 25.037) = 24.966.
5. **Lineage of each GRIB file.** Each is the 7 GRIB messages cut by byte range from
   `https://noaa-gfs-bdp-pds.s3.amazonaws.com/gfs.20261110/00/atmos/gfs.t00z.pgrb2.0p25.f037`. The manifest
   keeps the byte ranges, the source ETag and its S3 `LastModified`.

## 4. The same hour at a point: Chennai Central

```
uv run arborum lookup 13.0827 80.2707 2026-11-11T13:00Z --source gfs --run 2026-11-10T00:00Z
                                     t2m_c  d2m_c  rh2m_pct  ws10_ms  ws100_ms
bilinear                             26.57  21.36     73.18     5.91      7.92
nearest (13.0, 80.25) lsm=0.60       26.90  21.36     71.71     6.17      7.97
nearest land (13.0, 80.25) lsm=0.60  26.90  21.36     71.71     6.17      7.97
```

The nearest grid point is 40% sea (`lsm=0.60`), which is why the coastal handling matters for Chennai.

## 5. What a model must not use from this row

- `y_mcv_mw`: the same auction's outcome.
- `qa_*`: differences between the first matching and the final results (FSV, area prices); treated as
  public only from D+3.
- Area prices of 11 Nov: published with the result, and treated as revisable until 14 Nov.
- ERA5 for 11 Nov: about 5 days late, so it is not in Gold at all.
