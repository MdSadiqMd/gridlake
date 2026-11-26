# How the IEX Day-Ahead Market works

Sources: IEX Day-Ahead Market product page and its "Process Flow and Timeline" diagram
(https://www.iexindia.com/products/day-ahead-market), the bid-area table
(https://www.iexindia.com/market-data/day-ahead-market/bid-areas), and the market snapshot data in this
lake. Statements that were not verified are marked as such.

## Timeline for delivery day D (all times IST, from IEX's diagram)

| When (on D-1) | Step | What happens |
|---|---|---|
| 09:30 | Initial margin check | Members must have margin in place to bid. |
| 10:00-11:00 | Bidding session | Closed, double-sided, anonymous bidding. Members submit, modify or delete buy and sell bids for each of the 96 15-minute blocks of D. |
| 11:00-11:45 | Matching | IEX computes MCP and MCV for every block, then sends a provisional requisition to Grid-India. |
| 11:45-12:15 | Transmission corridor check | Grid-India confirms that inter-regional transmission can carry the flows. |
| 12:15-13:00 | Results and scheduling | Final area clearing prices and volumes (ACP/ACV) are calculated, and the final schedule goes to Grid-India. |
| by 13:30 | Obligations | IEX issues each member's final obligations report. |
| D, 00:00-24:00 | Delivery | Power flows block by block. IEX notes that real-time curtailment, if any, is uploaded on T+2. |

## Bidding and clearing

- **Bidders:** buyers (distribution companies and open-access consumers) and sellers (generators, traders).
  They must be grid-connected and hold standing clearance from their state or regional load despatch centre.
- **Bids:** each bid is a set of price-quantity points for a block. IEX aggregates all buy bids into a demand
  curve and all sell bids into a supply curve for each block.
- **MCP (market clearing price):** the price where the two curves cross. Every cleared trade in the block pays
  or receives it (a uniform price). The engine is a mixed-integer optimiser (MILP), because some bid types
  link blocks together.
- **MCV (market clearing volume):** the quantity cleared at that price. For a 15-minute block IEX publishes it
  in MW, meaning the average power over the block. Energy in MWh = MW x 0.25. The lake checks this: the hourly
  MCV in MWh equals the sum of the four quarter-hour values x 0.25 on all 2,328 hours (97 days, lookback
  included).
- **Congestion and market splitting:** if the cleared flows exceed the transmission available between
  regions, the country is split into bid areas. Each side clears at its own area clearing price (ACP). Areas
  that import pay more, areas that export receive less. India has 13 bid areas, A1 ... W3. The chosen
  weather states sit in S2 (Tamil Nadu), E1 (Sikkim) and N2 (Rajasthan), per the official bid-area table.
- **Price limits:** MCP in this window ranges from Rs 99 to the Rs 10,000/MWh cap (Rs 10/kWh). The cap binds
  often: in 3,798 of 8,640 blocks (44%), mostly nights and evenings. Midday solar pushes prices down. A price
  at the cap is censored: the true clearing price could have been higher. The Gold table flags these blocks
  (`y_mcp_at_cap`).
- **MCV is not always the final volume:** the snapshot also publishes a **Final Scheduled Volume (FSV)**. FSV
  differs from MCV by at least 1 MW in 746 of 8,640 blocks: 459 lower, 287 higher (up to +1,343 MW). The
  next section explains why.
- **One impossible value, kept as published:** on 2026-10-19, block 33, MCV (11,771 MW) exceeds the sell bids
  (11,083.5 MW). It is kept unchanged and flagged as `mcv_exceeds_bids` in Silver and `qa_mcv_exceeds_bids`
  in Gold.

## What MCP and MCV represent in this lake

The data points to two stages of the same auction, matching the timeline above. The first is matching
(11:00-11:45: "MCP & MCV calculated"). The second, after the corridor check, is the final run
(12:15-13:00: "Final ACP & ACV calculated").

- **Snapshot MCP and MCV are the first-stage, unconstrained result.** `y_mcp_rs_mwh` is this national price.
  The hourly report's MCP is exactly the mean of the four quarter-hour MCPs.
- **The area tables and FSV are the final, constrained result.**
  - The days where FSV differs from MCV are exactly the 29 days with any congestion, and there are no FSV
    differences on the other 61 days.
  - The area-volume total equals FSV, not MCV, in all 773 blocks where the two differ.
  - The 466 blocks where all 13 area prices agree yet differ from MCP all fall on those congestion days.
  - Congestion is rare: 365 of 8,640 blocks. In 356 of those 365 (97.5%), MCP lies between the lowest and
    highest area price, as an unconstrained price should. All 9 exceptions sit above the highest area price:
    5 by under Rs 1/MWh (rounding), 4 by Rs 11.56-74.89 (at most 2.8%), all on 2026-10-01..10-23. The
    whole-day re-solve described below could explain those 4, but that is not confirmed. The counts are
    regenerated in reports/part_a_quality.md ("Market splitting").
- **Why volume and price also change in blocks that were not congested:** after market splitting the whole
  day is solved again, and some bids link several blocks (block bids). This is a plausible mechanism, not
  confirmed. It would also explain why FSV can be *higher* than MCV.
- **What that means for the target:**
  - The assignment asks for the national MCP, and on 61 of 90 days it is the price everyone paid.
  - In congested blocks, trades settle at their area's ACP, so MCP is the reference price for India, not the
    settlement price.
  - A model trader would also want the area price of their own bid area. The lake keeps both, and flags blocks
    where they differ (`qa_mcp_differs_from_area_price`).
- **Why the area tables count as public only from D+3:** the final results are out by 13:00 on D-1. But IEX
  also says real-time curtailment is uploaded at T+2, and a backfill retrieved later cannot show whether a value
  was changed afterwards. The lake therefore treats FSV and the area tables as public only from D+3. This is
  deliberately conservative, and it is why they are not lag features.
  - Once the pipeline runs daily, the version retrieved at D-1 13:00 has its own system time, so the area
    prices of a trader's own bid area become legitimate features.
- **Not confirmed by IEX documentation:** this reading comes from the published data and IEX's timeline
  diagram, both kept in Bronze.

**How sensitive the design is to these times:** the decision time (D-1 10:00 IST) and the results time
(13:00 IST) come from IEX's diagram, which is kept in Bronze (`iex/dam_timeline_diagram`). If bidding closed
later or results came out later, nothing changes: lag-1d data would still be public about 21 hours before the
decision time. Only the GFS choice is tight: the 00Z run landed 09:26-09:32 IST that week.

## What is known before the auction clears (at D-1 10:00 IST)

**Known:**

- Results of every earlier auction, including delivery day D-1 (published D-2 by 13:00). These become the
  `*_lag1d` and `*_lag7d` features.
- The calendar: weekday and gazetted holidays, fixed a year ahead.
- Weather forecasts published before 10:00. For GFS that means the 00Z run of D-1, which appears on the NOAA
  bucket about 09:00-09:35 IST, or the 18Z run of D-2 if 00Z is late.
- Other public data not collected here: Real-Time Market prices up to the morning of D-1, Grid-India demand
  forecasts, plant outages, reservoir levels, coal stocks.

**Not known:**

- Anyone else's bids, the D auction's MCP and MCV, congestion on D, final area prices and FSV for D, and
  real-time curtailment on D, which is uploaded at T+2.
- Reanalysis weather for D, which comes about 5 days later.
- Weather forecast runs published after the decision time. The GFS 06Z run of D-1 lands at about 15:00 IST:
  the lake stores it, and the point-in-time join must reject it.

## Market coupling (status as of 2026-11-26)

- **What CERC ordered:** in July 2025 CERC ordered the Day-Ahead Market to be coupled across the power
  exchanges. A central operator would then clear one price for India when there is no congestion. The
  original target was January 2026.
- **Draft rules:** CERC's draft regulations of April 2026 name Grid-India as the Market Coupling Operator.
- **Status:** reports up to August 2026 describe the framework as not yet final, and this lake found no
  official go-live notice. Treat that as unconfirmed.
- **Why it matters:** once coupling is live, "IEX MCP" becomes the coupled price discovered across all
  exchanges, which would change both the target's definition and its source.
- Sources (secondary): Mercom (2025), SolarQuarter (2026-04-30), Daily Pioneer, Saur Energy. The CERC
  regulation itself should be checked before relying on this.
