# The problem

## Forecasting a price that is set tomorrow, with only what is known today

India trades most of its short-term electricity on the Indian Energy Exchange (IEX). In its Day-Ahead Market
(DAM), bids for delivery day D close at 11:00 IST on D-1. IEX then clears all 96 quarter-hour blocks of D in
one auction and publishes a **market clearing price (MCP)** and **market clearing volume (MCV)** for each block.

Anyone who bids, such as a distribution company buying power, a generator selling it, or a trader, has to
decide before 11:00 what the price is likely to be. gridlake builds the dataset for that forecast: one row per
delivery block, with the MCP as the target and only features that were public by the **decision time**, which
is **D-1 10:00 IST**, an hour before bidding closes.

## Why it is hard

- **The price moves a lot.** In the 90 days covered, MCP runs from Rs 99 to the Rs 10,000/MWh cap. Midday
  solar pushes it down and evenings push it up. The cap binds in 44% of blocks, so many targets are
  censored: the true clearing price could have been higher.
- **Leakage is easy and quiet.** The obvious features hide the future. Prices for D-1 are public (that
  auction cleared on D-2), but anything about D itself, such as its bids, congestion or final volumes, is
  not. A weather forecast downloaded today may be a newer run that appeared after the decision time, and
  reanalysis such as ERA5 is observed weather, known only after the fact. A model trained with any of these
  looks good in backtests and fails in use. Every feature needs a publication time, and every row has to be
  built as of its own decision time.
- **Weather drives both sides.** Temperature sets demand (cooling load), and sun and wind set solar and
  wind output. Neither is uniform across India, so weather has to be summarised per state and district,
  with care for coastal cities and small hilly states that a coarse weather grid barely covers.
- **The sources are messy.** The IEX figures come from an undocumented API. Weather comes from global grids
  (ERA5 reanalysis, NOAA GFS forecasts) in GRIB and zarr, in UTC, on a grid that does not line up with
  district boundaries. Holidays come from gazette PDFs. Data can arrive late, be revised, or be missing.

## What gridlake does

1. **Bronze:** keeps every source file byte for byte, with a manifest that records the URL, sha256 and
   fetch time. Nothing is overwritten, so any earlier build can be reproduced.
2. **Silver:** turns these files into clean tables with lineage: 15-minute and hourly market data for India
   and all 13 bid areas with completeness flags, holidays, and hourly weather per district and state for
   Tamil Nadu, Sikkim and Rajasthan from both reanalysis and archived forecast runs.
3. **Gold:** builds one leakage-safe training table, 90 days x 96 blocks = 8,640 rows. Lagged prices,
   calendar and holiday flags, and the latest GFS run published before the decision time are joined in.
   A check proves no feature was published after its row's decision time.
4. **Checks:** validate every layer and rebuild the published Gold table from its recorded `as_of` to prove
   it reproduces exactly.

Modelling itself is out of scope. gridlake stops at a table that a model can be trained on safely.

## Further reading

- [market.md](market.md): how the DAM auction works and what MCP and MCV really represent
- [data_lake.md](data_lake.md): sources, tables, keys, units and versions
- [weather.md](weather.md): weather sources and the grid-to-district method
- [operations.md](operations.md): daily updates, missing data and corrections
- [walkthrough.md](walkthrough.md): one Gold value traced back to its source files
