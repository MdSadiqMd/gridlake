# Gold table data dictionary (generated from `gold.COLUMNS`)

File: `data/gold/mcp_gold.parquet` (also `.csv`). One row per national 15-minute delivery block, 90 days x 96 = 8,640 rows. Only `feature` columns may be model inputs.

| column | role | unit | description |
|---|---|---|---|
| `interval_start_ist` | key | IST | Start of the 15-minute delivery block (Asia/Kolkata, UTC+05:30). |
| `interval_end_ist` | key | IST | End of the block (exclusive). |
| `interval_start_utc` | key | UTC | Block start in UTC, for joins with UTC sources such as weather. |
| `delivery_date` | key | date | IST calendar day the electricity is delivered (auction ran the day before). |
| `block` | key | 1-96 | IEX time block: 1 = 00:00-00:15 IST ... 96 = 23:45-24:00 IST. |
| `decision_time_utc` | metadata | UTC | When the forecast for this row must be ready: D-1 10:00 IST. |
| `y_mcp_rs_mwh` | target | Rs/MWh | National market clearing price from the IEX DAM market snapshot (first, unconstrained matching; in congested blocks trades settle at area prices). |
| `y_mcv_mw` | target | MW | Market clearing volume of the same auction (average MW over the block). |
| `y_mcp_at_cap` | target | bool | MCP equals the Rs 10,000/MWh cap: the true clearing price is censored. |
| `hour_ist` | feature | 0-23 | Hour of day (IST) of the block start. |
| `day_of_week` | feature | 0-6 | Day of week of the delivery date, Monday = 0. |
| `is_weekend` | feature | bool | Saturday or Sunday. |
| `is_all_india_holiday` | feature | bool | Central-government gazetted holiday on both published regional lists (fixed a year ahead). |
| `mcp_lag1d` | feature | Rs/MWh | MCP of the same block on D-1 (auction on D-2, public by D-2 13:00 IST). |
| `mcp_lag7d` | feature | Rs/MWh | MCP of the same block on D-7 (same weekday last week). |
| `mcv_lag1d` | feature | MW | MCV of the same block on D-1. |
| `purchase_bid_lag1d` | feature | MW | Total buy bids of the same block on D-1. |
| `sell_bid_lag1d` | feature | MW | Total sell bids of the same block on D-1. |
| `congestion_lag1d` | feature | bool | Market splitting (congestion) in the same block on D-1. |
| `mcp_mean_lag1d` | feature | Rs/MWh | Mean MCP over all 96 blocks of D-1. |
| `mcp_min_lag1d` | feature | Rs/MWh | Lowest MCP of D-1. |
| `mcp_max_lag1d` | feature | Rs/MWh | Highest MCP of D-1. |
| `cap_blocks_lag1d` | feature | count | Number of D-1 blocks that cleared at the price cap. |
| `fc_tn_t2m_c` | feature | degC | GFS forecast for Tamil Nadu (state, land-weighted area mean): t2m, linearly interpolated in time to the block midpoint. Null outside the 7-day weather window. |
| `fc_tn_rh2m_pct` | feature | % | GFS forecast for Tamil Nadu (state, land-weighted area mean): rh2m, linearly interpolated in time to the block midpoint. Null outside the 7-day weather window. |
| `fc_tn_ws10_ms` | feature | m/s | GFS forecast for Tamil Nadu (state, land-weighted area mean): ws10, linearly interpolated in time to the block midpoint. Null outside the 7-day weather window. |
| `fc_tn_ws100_ms` | feature | m/s | GFS forecast for Tamil Nadu (state, land-weighted area mean): ws100, linearly interpolated in time to the block midpoint. Null outside the 7-day weather window. |
| `fc_sk_t2m_c` | feature | degC | GFS forecast for Sikkim (state, land-weighted area mean): t2m, linearly interpolated in time to the block midpoint. Null outside the 7-day weather window. |
| `fc_sk_rh2m_pct` | feature | % | GFS forecast for Sikkim (state, land-weighted area mean): rh2m, linearly interpolated in time to the block midpoint. Null outside the 7-day weather window. |
| `fc_sk_ws10_ms` | feature | m/s | GFS forecast for Sikkim (state, land-weighted area mean): ws10, linearly interpolated in time to the block midpoint. Null outside the 7-day weather window. |
| `fc_sk_ws100_ms` | feature | m/s | GFS forecast for Sikkim (state, land-weighted area mean): ws100, linearly interpolated in time to the block midpoint. Null outside the 7-day weather window. |
| `fc_rj_t2m_c` | feature | degC | GFS forecast for Rajasthan (state, land-weighted area mean): t2m, linearly interpolated in time to the block midpoint. Null outside the 7-day weather window. |
| `fc_rj_rh2m_pct` | feature | % | GFS forecast for Rajasthan (state, land-weighted area mean): rh2m, linearly interpolated in time to the block midpoint. Null outside the 7-day weather window. |
| `fc_rj_ws10_ms` | feature | m/s | GFS forecast for Rajasthan (state, land-weighted area mean): ws10, linearly interpolated in time to the block midpoint. Null outside the 7-day weather window. |
| `fc_rj_ws100_ms` | feature | m/s | GFS forecast for Rajasthan (state, land-weighted area mean): ws100, linearly interpolated in time to the block midpoint. Null outside the 7-day weather window. |
| `has_weather_forecast` | metadata | bool | True on the 7 delivery days with weather; weather columns are null (not imputed) elsewhere. |
| `gfs_run_init_utc` | metadata | UTC | Issue time of the GFS run used: the latest run whose files were all published before the decision time. |
| `gfs_run_available_at_utc` | metadata | UTC | When the last file of that run appeared on the NOAA bucket. |
| `gfs_lead_h` | metadata | hours | Forecast lead time from run issue to the block midpoint. |
| `feature_available_at_max_utc` | metadata | UTC | Latest publication time among this row's features; always <= decision_time_utc (checked). |
| `qa_fsv_differs_from_mcv` | qa | bool | Final scheduled volume differs from MCV by >= 1 MW: the final (post market splitting) result differs from the first matching. Occurs only on congestion days. |
| `qa_mcv_exceeds_bids` | qa | bool | Published MCV is larger than the buy or sell bids of the block, which is impossible in a clean auction; a source inconsistency (1 block). |
| `qa_mcp_differs_from_area_price` | qa | bool | All 13 final area prices agree but differ from the first-stage MCP (congestion days only; see docs/market.md). |
| `iex_source_file_id` | metadata | sha256 | Bronze file the target came from. |
