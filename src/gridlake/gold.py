"""Gold: one row per national 15-minute IEX delivery block (90 x 96 = 8,640), ready to train an MCP model.

Every feature column uses only information public at the decision time for its delivery day
(D-1 10:00 IST, before DAM bidding opens). Targets and QA columns are outcomes and must never be features.
Builds are reproducible: ``build(as_of=t)`` uses only Bronze versions the lake held at system time t.
"""

import hashlib
import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from gridlake import bronze, iex, weather
from gridlake.config import (
    BLOCKS_PER_DAY,
    DAM_PRICE_CAP,
    GOLD,
    IST,
    REPORTS,
    ROOT,
    SILVER,
    STATES,
    UTC,
    decision_time_utc,
    iex_days,
    weather_days,
    weather_valid_hours,
)
from gridlake.gfs import runs_for

WEATHER_FEATURES = {"t2m_c": "degC", "rh2m_pct": "%", "ws10_ms": "m/s", "ws100_ms": "m/s"}

# name -> (role, unit, description). role: key | target | feature | metadata | qa.
COLUMNS = {
    "interval_start_ist": ("key", "IST", "Start of the 15-minute delivery block (Asia/Kolkata, UTC+05:30)."),
    "interval_end_ist": ("key", "IST", "End of the block (exclusive)."),
    "interval_start_utc": ("key", "UTC", "Block start in UTC, for joins with UTC sources such as weather."),
    "delivery_date": ("key", "date", "IST calendar day the electricity is delivered (auction ran the day before)."),
    "block": ("key", "1-96", "IEX time block: 1 = 00:00-00:15 IST ... 96 = 23:45-24:00 IST."),
    "decision_time_utc": ("metadata", "UTC", "When the forecast for this row must be ready: D-1 10:00 IST."),
    "y_mcp_rs_mwh": (
        "target",
        "Rs/MWh",
        "National market clearing price from the IEX DAM market snapshot "
        "(first, unconstrained matching; in congested blocks trades settle at area prices).",
    ),
    "y_mcv_mw": ("target", "MW", "Market clearing volume of the same auction (average MW over the block)."),
    "y_mcp_at_cap": ("target", "bool", "MCP equals the Rs 10,000/MWh cap: the true clearing price is censored."),
    "hour_ist": ("feature", "0-23", "Hour of day (IST) of the block start."),
    "day_of_week": ("feature", "0-6", "Day of week of the delivery date, Monday = 0."),
    "is_weekend": ("feature", "bool", "Saturday or Sunday."),
    "is_all_india_holiday": (
        "feature",
        "bool",
        "Central-government gazetted holiday on both published regional lists (fixed a year ahead).",
    ),
    "mcp_lag1d": ("feature", "Rs/MWh", "MCP of the same block on D-1 (auction on D-2, public by D-2 13:00 IST)."),
    "mcp_lag7d": ("feature", "Rs/MWh", "MCP of the same block on D-7 (same weekday last week)."),
    "mcv_lag1d": ("feature", "MW", "MCV of the same block on D-1."),
    "purchase_bid_lag1d": ("feature", "MW", "Total buy bids of the same block on D-1."),
    "sell_bid_lag1d": ("feature", "MW", "Total sell bids of the same block on D-1."),
    "congestion_lag1d": ("feature", "bool", "Market splitting (congestion) in the same block on D-1."),
    "mcp_mean_lag1d": ("feature", "Rs/MWh", "Mean MCP over all 96 blocks of D-1."),
    "mcp_min_lag1d": ("feature", "Rs/MWh", "Lowest MCP of D-1."),
    "mcp_max_lag1d": ("feature", "Rs/MWh", "Highest MCP of D-1."),
    "cap_blocks_lag1d": ("feature", "count", "Number of D-1 blocks that cleared at the price cap."),
    **{
        f"fc_{s}_{v}": (
            "feature",
            u,
            f"GFS forecast for {STATES[s][0]} (state, land-weighted area mean): "
            f"{v.split('_')[0]}, linearly interpolated in time to the block midpoint. Null outside "
            "the 7-day weather window.",
        )
        for s in STATES
        for v, u in WEATHER_FEATURES.items()
    },
    "has_weather_forecast": (
        "metadata",
        "bool",
        "True on the 7 delivery days with weather; weather columns are null (not imputed) elsewhere.",
    ),
    "gfs_run_init_utc": (
        "metadata",
        "UTC",
        "Issue time of the GFS run used: the latest run whose files were all published before the decision time.",
    ),
    "gfs_run_available_at_utc": ("metadata", "UTC", "When the last file of that run appeared on the NOAA bucket."),
    "gfs_lead_h": ("metadata", "hours", "Forecast lead time from run issue to the block midpoint."),
    "feature_available_at_max_utc": (
        "metadata",
        "UTC",
        "Latest publication time among this row's features; always <= decision_time_utc (checked).",
    ),
    "qa_fsv_differs_from_mcv": (
        "qa",
        "bool",
        "Final scheduled volume differs from MCV by >= 1 MW: the final "
        "(post market splitting) result differs from the first matching. Occurs only on "
        "congestion days.",
    ),
    "qa_mcv_exceeds_bids": (
        "qa",
        "bool",
        "Published MCV is larger than the buy or sell bids of the block, which "
        "is impossible in a clean auction; a source inconsistency (1 block).",
    ),
    "qa_mcp_differs_from_area_price": (
        "qa",
        "bool",
        "All 13 final area prices agree but differ from the "
        "first-stage MCP (congestion days only; see docs/market.md).",
    ),
    "iex_source_file_id": ("metadata", "sha256", "Bronze file the target came from."),
}


def code_hash() -> str:
    h = hashlib.sha256()
    for p in sorted((ROOT / "src" / "gridlake").glob("*.py")):
        h.update(p.name.encode() + p.read_bytes())
    return h.hexdigest()


def code_state() -> dict:
    """What is needed to recover the code of a build: the source hash, the lockfile hash and git state."""

    def git(*args):
        r = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 else None

    return {
        "code_sha256": code_hash(),
        "uv_lock_sha256": hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest(),
        "git_head": git("rev-parse", "HEAD"),
        "git_uncommitted_changes": bool(git("status", "--porcelain")),
    }


def select_run(runs: pd.DataFrame, decision_utc) -> pd.Series | None:
    """Latest run that is complete and fully published before the decision time (no peeking at later runs)."""
    ok = runs[runs["complete"] & (runs["available_at_utc"] <= pd.Timestamp(decision_utc))]
    return None if ok.empty else ok.sort_values("run_init_utc").iloc[-1]


def block_midpoints_utc(day) -> pd.DatetimeIndex:
    start = pd.Timestamp(datetime.combine(day, datetime.min.time()), tz=IST)
    return (start + pd.to_timedelta(np.arange(BLOCKS_PER_DAY) * 15 + 7.5, unit="min")).tz_convert(UTC)


def interpolate(hours: pd.Series, values: pd.Series, at: pd.DatetimeIndex) -> np.ndarray:
    """Linear interpolation in time; refuses to extrapolate."""
    epoch = pd.Timestamp("1970-01-01", tz="UTC")  # explicit seconds: pandas 3 timestamps may be us, not ns
    x = (pd.DatetimeIndex(hours) - epoch).total_seconds().to_numpy()
    t = (at - epoch).total_seconds().to_numpy()
    if t.min() < x.min() or t.max() > x.max():
        raise ValueError("block midpoints outside the forecast hours")
    return np.interp(t, x, values.to_numpy())


def _weather(reg: pd.DataFrame) -> pd.DataFrame:
    """Forecast columns for every block of the weather window, from the point-in-time selected run."""
    states = reg[(reg["source"] == "gfs") & (reg["region_level"] == "state")]
    out = []
    for day in weather_days():
        hours = pd.DatetimeIndex(weather_valid_hours(day))
        cand = states[
            states["run_init_utc"].isin([pd.Timestamp(r) for r in runs_for(day)]) & states["valid_time_utc"].isin(hours)
        ]
        runs = (
            cand.groupby("run_init_utc")
            .agg(available_at_utc=("available_at_utc", "max"), n=("valid_time_utc", "nunique"))
            .reset_index()
        )
        runs["complete"] = runs["n"] == len(hours)
        run = select_run(runs, decision_time_utc(day))
        if run is None:
            raise ValueError(f"no GFS run published before the decision time for {day}")
        mid = block_midpoints_utc(day)
        row = pd.DataFrame(
            {
                "delivery_date": day,
                "block": np.arange(1, BLOCKS_PER_DAY + 1),
                "gfs_run_init_utc": run["run_init_utc"],
                "gfs_run_available_at_utc": run["available_at_utc"],
                "gfs_lead_h": (mid - run["run_init_utc"]).total_seconds() / 3600,
            }
        )
        sel = cand[cand["run_init_utc"] == run["run_init_utc"]].sort_values("valid_time_utc")
        for s in STATES:
            one = sel[sel["region_id"] == s]
            for v in WEATHER_FEATURES:
                row[f"fc_{s}_{v}"] = interpolate(one["valid_time_utc"], one[v], mid)
        out.append(row)
    return pd.concat(out, ignore_index=True)


def lagged(n: pd.DataFrame, dates: pd.Series, blocks: pd.Series, days_back: int, col: str):
    """Value of ``col`` for the same block ``days_back`` days earlier, and when that value became public."""
    idx = pd.MultiIndex.from_arrays([dates - timedelta(days=days_back), blocks])
    src = n.reindex(idx)
    return src[col].to_numpy(), src["available_at_utc"].to_numpy()


def weather_regions(as_of=None) -> pd.DataFrame:
    """State-level hourly weather rebuilt from the Silver grid versions held at system time ``as_of``."""
    grid = bronze.as_of(pd.read_parquet(SILVER / "weather_grid_hourly.parquet"), as_of)
    weights = pd.read_parquet(SILVER / "cell_region_weights.parquet")
    return weather.regions(weather.cells(grid), weights[weights["region_level"] == "state"])


def build(as_of) -> tuple[pd.DataFrame, dict]:
    """Assemble Gold using, for every source file, the version the lake held at system time ``as_of``."""
    as_of = pd.Timestamp(as_of)
    as_of = as_of.tz_localize("UTC") if as_of.tz is None else as_of.tz_convert("UTC")
    nat = bronze.as_of(pd.read_parquet(SILVER / "iex_dam_national.parquet"), as_of)
    if nat.duplicated(["delivery_date", "block"]).any():
        raise ValueError("duplicate national intervals in the selected versions")
    area = bronze.as_of(pd.read_parquet(SILVER / "iex_dam_area_price.parquet"), as_of)
    reg = weather_regions(as_of)
    hol = pd.read_parquet(SILVER / "holidays.parquet")

    days = iex_days(with_lookback=False)
    g = pd.MultiIndex.from_product([days, range(1, BLOCKS_PER_DAY + 1)], names=["delivery_date", "block"])
    g = g.to_frame(index=False)
    g["interval_start_ist"] = pd.to_datetime(g["delivery_date"]).dt.tz_localize(IST) + pd.to_timedelta(
        (g["block"] - 1) * 15, unit="min"
    )
    g["interval_end_ist"] = g["interval_start_ist"] + pd.Timedelta(minutes=15)
    g["interval_start_utc"] = g["interval_start_ist"].dt.tz_convert(UTC)
    g["decision_time_utc"] = g["delivery_date"].map(lambda d: pd.Timestamp(decision_time_utc(d)))

    n = nat.set_index(["delivery_date", "block"])
    t = n.reindex(pd.MultiIndex.from_frame(g[["delivery_date", "block"]]))
    g["y_mcp_rs_mwh"] = t["mcp_rs_mwh"].to_numpy()
    g["y_mcv_mw"] = t["mcv_mw"].to_numpy()
    g["y_mcp_at_cap"] = g["y_mcp_rs_mwh"] >= DAM_PRICE_CAP
    g["iex_source_file_id"] = t["source_file_id"].to_numpy()

    g["hour_ist"] = g["interval_start_ist"].dt.hour
    g["day_of_week"] = g["interval_start_ist"].dt.dayofweek
    g["is_weekend"] = g["day_of_week"] >= 5
    g["is_all_india_holiday"] = g["delivery_date"].isin(set(hol.loc[hol["scope"] == "all_india", "date"]))

    # Publication time of every value actually joined, so the leakage check tests the data, not a formula.
    published = []
    for col, days_back, src in (
        ("mcp_lag1d", 1, "mcp_rs_mwh"),
        ("mcp_lag7d", 7, "mcp_rs_mwh"),
        ("mcv_lag1d", 1, "mcv_mw"),
        ("purchase_bid_lag1d", 1, "purchase_bid_mw"),
        ("sell_bid_lag1d", 1, "sell_bid_mw"),
        ("congestion_lag1d", 1, "congestion"),
    ):
        g[col], pub = lagged(n, g["delivery_date"], g["block"], days_back, src)
        published.append(pd.Series(pub, index=g.index))
    g["congestion_lag1d"] = pd.array(g["congestion_lag1d"], dtype="boolean")
    daily = nat.groupby("delivery_date").agg(
        mcp_mean_lag1d=("mcp_rs_mwh", "mean"),
        mcp_min_lag1d=("mcp_rs_mwh", "min"),
        mcp_max_lag1d=("mcp_rs_mwh", "max"),
        cap_blocks_lag1d=("mcp_rs_mwh", lambda s: int((s >= DAM_PRICE_CAP).sum())),
        n_blocks=("block", "nunique"),
        available_at_utc=("available_at_utc", "max"),
    )
    daily = daily[daily["n_blocks"] == BLOCKS_PER_DAY]  # a daily statistic over a partial day would be wrong
    prev = g["delivery_date"] - timedelta(days=1)
    for c in ("mcp_mean_lag1d", "mcp_min_lag1d", "mcp_max_lag1d", "cap_blocks_lag1d"):
        g[c] = prev.map(daily[c]).to_numpy()
    published.append(prev.map(daily["available_at_utc"]))

    w = _weather(reg)
    g = g.merge(w, on=["delivery_date", "block"], how="left")
    g["has_weather_forecast"] = g["gfs_run_init_utc"].notna()
    published.append(g["gfs_run_available_at_utc"])
    g["feature_available_at_max_utc"] = pd.concat([pd.to_datetime(p, utc=True) for p in published], axis=1).max(axis=1)

    # QA columns from the selected versions (outcomes known after delivery; never features).
    g["qa_fsv_differs_from_mcv"] = ((t["fsv_mw"] - t["mcv_mw"]).abs().round(2) >= iex.FSV_GAP_MIN_MW).to_numpy()
    g["qa_mcv_exceeds_bids"] = (t["mcv_mw"] > t[["purchase_bid_mw", "sell_bid_mw"]].min(axis=1) + 0.01).to_numpy()
    spread = area.groupby(["delivery_date", "block"])["price_rs_mwh"].agg(["min", "max"])
    a = spread.reindex(pd.MultiIndex.from_frame(g[["delivery_date", "block"]]))
    g["qa_mcp_differs_from_area_price"] = (
        ((a["max"] - a["min"]) < 0.005) & ((t["mcp_rs_mwh"] - a["min"]).abs() > 0.005)
    ).to_numpy()

    g = g[list(COLUMNS)]
    sel_runs = set(g["gfs_run_init_utc"].dropna())
    meta = {
        "as_of_utc": str(as_of),
        "built_at_utc": datetime.now(UTC).isoformat(),
        **code_state(),
        "rows": len(g),
        "iex_source_file_ids": sorted(set(nat["source_file_id"]) | set(area["source_file_id"])),
        "gfs_source_file_ids": sorted(
            {f for fs in reg.loc[reg["run_init_utc"].isin(sel_runs), "source_file_ids"] for f in fs}
        ),
        "holiday_source_file_ids": sorted(set(hol["source_file_ids"].str.split(";").explode())),
        "gfs_runs_selected": {
            str(d): str(r)
            for d, r in g.dropna(subset=["gfs_run_init_utc"])
            .groupby("delivery_date")["gfs_run_init_utc"]
            .first()
            .items()
        },
    }
    return g, meta


def validate(g: pd.DataFrame) -> list[tuple[str, bool, str]]:
    """Table-level checks: run on a new build before it is promoted, and by `gridlake check` on the published one."""
    n_days = len(iex_days(with_lookback=False))
    target = ["y_mcp_rs_mwh", "y_mcv_mw", "mcp_lag1d", "mcp_lag7d"]
    leak = g[g["feature_available_at_max_utc"] > g["decision_time_utc"]]
    wx = g[g["has_weather_forecast"]]
    fc_cols = [c for c in g.columns if c.startswith("fc_")]
    return [
        (
            "gold: 8,640 rows = 90 days x 96 blocks, unique",
            len(g) == n_days * BLOCKS_PER_DAY and not g.duplicated(["delivery_date", "block"]).any(),
            f"{len(g)} rows",
        ),
        (
            "gold: target and lag features complete",
            g[target].notna().all().all(),
            repr(g[target].isna().sum().to_dict()),
        ),
        ("gold: every feature was public before the decision time (no leakage)", leak.empty, f"{len(leak)} rows"),
        (
            "gold: 7 x 96 = 672 rows with complete forecasts; none outside the window",
            len(wx) == len(weather_days()) * BLOCKS_PER_DAY
            and wx[fc_cols].notna().all().all()
            and g.loc[~g["has_weather_forecast"], fc_cols].isna().all().all(),
            f"{len(wx)} rows",
        ),
    ]


def write(g: pd.DataFrame, meta: dict, promote: bool) -> str:
    """Write an immutable build folder; ``promote`` also atomically replaces the current Gold files.

    Rebuilding a past ``as_of`` must not promote, or the production table would roll back.
    """
    build_id = f"{pd.Timestamp(meta['as_of_utc']):%Y%m%dT%H%M%SZ}_{meta['code_sha256'][:8]}"
    d = GOLD / "builds" / build_id
    if d.exists():
        build_id += "_rebuild_" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")  # never overwrite a past build
        d = GOLD / "builds" / build_id
    d.mkdir(parents=True)
    g.to_parquet(d / "mcp_gold.parquet", index=False)
    meta = meta | {
        "build_id": build_id,
        "gold_sha256": hashlib.sha256((d / "mcp_gold.parquet").read_bytes()).hexdigest(),
    }
    (d / "build.json").write_text(json.dumps(meta, indent=2))
    if promote:
        for name in ("mcp_gold.parquet", "build.json"):
            tmp = GOLD / f".{name}.tmp"
            shutil.copyfile(d / name, tmp)
            os.replace(tmp, GOLD / name)
        tmp = GOLD / ".mcp_gold.csv.tmp"
        g.to_csv(tmp, index=False)
        os.replace(tmp, GOLD / "mcp_gold.csv")
    return build_id


def dictionary_markdown() -> str:
    lines = [
        "# Gold table data dictionary (generated from `gold.COLUMNS`)",
        "",
        "File: `data/gold/mcp_gold.parquet` (also `.csv`). One row per national 15-minute delivery block,"
        " 90 days x 96 = 8,640 rows. Only `feature` columns may be model inputs.",
        "",
        "| column | role | unit | description |",
        "|---|---|---|---|",
    ]
    lines += [f"| `{c}` | {r} | {u} | {d} |" for c, (r, u, d) in COLUMNS.items()]
    return "\n".join(lines) + "\n"


def trace(delivery_date, block: int, column: str) -> str:
    """Follow one Gold value back to its Silver rows and Bronze files."""
    g = pd.read_parquet(GOLD / "mcp_gold.parquet")
    row = g[(g["delivery_date"] == pd.Timestamp(delivery_date).date()) & (g["block"] == block)].iloc[0]
    value = row[column].item() if hasattr(row[column], "item") else row[column]
    out = [
        f"Gold {column} = {value}  (delivery {row['delivery_date']} block {block}, "
        f"{row['interval_start_ist']:%H:%M} IST; decision time {row['decision_time_utc']})"
    ]
    as_of = json.loads((GOLD / "build.json").read_text())["as_of_utc"]
    m = bronze.manifest().drop_duplicates("file_id").set_index("file_id")

    def file_line(fid):
        r = m.loc[fid]
        return f"  Bronze {r['path']}\n    url {r['url']}\n    retrieved {r['retrieved_at_utc']}"

    if column.startswith("fc_"):
        reg = weather_regions(as_of)
        state, var = column.split("_", 2)[1], column.split("_", 2)[2]
        mid = block_midpoints_utc(row["delivery_date"])[block - 1]
        sel = reg[
            (reg["source"] == "gfs") & (reg["run_init_utc"] == row["gfs_run_init_utc"]) & (reg["region_id"] == state)
        ].sort_values("valid_time_utc")
        before, after = sel[sel["valid_time_utc"] <= mid].iloc[-1], sel[sel["valid_time_utc"] >= mid].iloc[0]
        out.append(
            f"GFS run {row['gfs_run_init_utc']} published by {row['gfs_run_available_at_utc']}; "
            f"block midpoint {mid}, lead {row['gfs_lead_h']:.2f} h"
        )
        for h in (before, after):
            out.append(
                f"Silver weather_region_hourly {state} {h['valid_time_utc']}: {var} = {h[var]:.3f} "
                f"(from {h['n_cells']} cell-weights)"
            )
            out += [file_line(f) for f in h["source_file_ids"]]
    elif column.startswith(("y_", "mcp_lag", "mcv_lag", "purchase", "sell", "congestion")):
        lag = {"1d": 1, "7d": 7}.get(column.rsplit("lag", 1)[-1], 0) if "lag" in column else 0
        day = row["delivery_date"] - timedelta(days=lag)
        nat = bronze.as_of(pd.read_parquet(SILVER / "iex_dam_national.parquet"), as_of)
        src = nat[(nat["delivery_date"] == day) & (nat["block"] == block)].iloc[0]
        out.append(
            f"Silver iex_dam_national {day} block {block}: mcp={src['mcp_rs_mwh']} mcv={src['mcv_mw']} "
            f"bids={src['purchase_bid_mw']}/{src['sell_bid_mw']} public at {src['available_at_utc']}"
        )
        out.append(file_line(src["source_file_id"]))
    elif column == "is_all_india_holiday":
        hol = pd.read_parquet(SILVER / "holidays.parquet")
        out.append(f"Silver holidays (all_india): {', '.join(map(str, hol.loc[hol['scope'] == 'all_india', 'date']))}")
        out += [file_line(f) for f in hol["source_file_ids"].iloc[0].split(";")]
    elif column.endswith("_lag1d"):
        out.append(
            f"Daily statistic of all 96 blocks of {row['delivery_date'] - timedelta(days=1)} "
            "(Silver iex_dam_national, public by 13:00 IST the day before that)"
        )
    else:
        out.append("(derived from the delivery date and block; no source file)")
    return "\n".join(out)


def report_dictionary() -> None:
    REPORTS.mkdir(parents=True, exist_ok=True)
    (REPORTS / "gold_dictionary.md").write_text(dictionary_markdown())
