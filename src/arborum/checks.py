"""`arborum check`: validates every layer and writes docs/reports/checks.md. Exits non-zero on any FAIL."""

import hashlib
import io
import json

import pandas as pd

from arborum import bronze, gold, iex
from arborum.config import BLOCKS_PER_DAY, BRONZE, ERA5_STATIC, ERA5_VARS, GOLD, REPORTS, SILVER, iex_days, weather_days
from arborum.era5 import hours_needed
from arborum.gfs import plan
from arborum.holidays import SOURCES as HOLIDAY_SOURCES

SILVER_KEYS = {
    # retrieved_at_utc is part of the key: a file that reverts (A, B, A) repeats the same source_file_id.
    "iex_dam_national": ["delivery_date", "block", "source_file_id", "retrieved_at_utc"],
    "iex_dam_hourly": ["delivery_date", "hour", "source_file_id", "retrieved_at_utc"],
    "iex_dam_area_price": ["delivery_date", "block", "bid_area", "source_file_id", "retrieved_at_utc"],
    "iex_dam_area_volume": ["delivery_date", "block", "bid_area", "source_file_id", "retrieved_at_utc"],
    "iex_bid_areas": ["bid_area"],
    "holidays": ["date"],
    "regions": ["region_level", "region_id"],
    "grid_cells_static": ["lat", "lon"],
    "cell_region_weights": ["region_level", "region_id", "lat", "lon"],
    "weather_grid_hourly": [
        "source",
        "stream",
        "run_init_utc",
        "valid_time_utc",
        "lat",
        "lon",
        "variable",
        "source_file_id",
        "retrieved_at_utc",
    ],
    "weather_cell_hourly": ["source", "stream", "run_init_utc", "valid_time_utc", "lat", "lon"],
    "weather_region_hourly": ["source", "stream", "run_init_utc", "valid_time_utc", "region_level", "region_id"],
}


def run() -> bool:
    results: list[tuple[str, str, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        results.append((name, "PASS" if ok else "FAIL", detail))

    m = bronze.manifest()
    stored = m[~m["duplicate_of_previous"].astype(bool)]
    absent = [p for p in stored["path"] if not (BRONZE / p).exists()]
    check(
        "bronze: every file in the manifest is on disk",
        not absent,
        f"{len(absent)} absent e.g. {absent[:2]} (fresh clone: run `just setup`)",
    )
    bad = [
        p
        for p, f in zip(stored["path"], stored["file_id"], strict=True)
        if (BRONZE / p).exists() and hashlib.sha256((BRONZE / p).read_bytes()).hexdigest() != f
    ]
    check("bronze: every stored file matches its manifest sha256", not bad, f"{len(stored)} files, {len(bad)} bad")
    on_disk = {str(p.relative_to(BRONZE)) for p in BRONZE.rglob("*") if p.is_file() and p.name != "manifest.jsonl"}
    orphans = on_disk - set(m["path"])
    check("bronze: no orphan or partial files", not orphans, f"{len(orphans)} orphans e.g. {sorted(orphans)[:2]}")
    keys = set(m.loc[m["valid"], "logical_key"])
    want = (
        {
            f"iex/{e}/{d}"
            for e in ("dam_snapshot_15min", "dam_snapshot_hourly", "dam_area_price", "dam_area_volume")
            for d in iex_days()
        }
        | {
            "iex/bid_areas_page",
            "iex/dam_product_page",
            "iex/dam_timeline_diagram",
            *HOLIDAY_SOURCES,
            f"iex/dam_snapshot_page/{weather_days()[0]}",
        }
        | {f"geoboundaries/IND/{lv}/{k}" for lv in ("ADM1", "ADM2") for k in ("meta", "geojson")}
        | {f"gfs/{i:%Y%m%d%H}/listing" for i in plan()}
        | {
            f"gfs/{i:%Y%m%d%H}/f{lead:03d}.{x}"
            for i, leads in plan().items()
            for lead in leads
            for x in ("idx", "grib2")
        }
        | {"era5_arco/_zmetadata", "era5_arco/latitude", "era5_arco/longitude"}
        | {f"era5_arco/{v}/{h:%Y-%m-%dT%H}" for v in ERA5_VARS for h in hours_needed()}
        | {f"era5_arco/{v}/{hours_needed()[0]:%Y-%m-%dT%H}" for v in ERA5_STATIC}
    )
    check(
        "bronze: every expected source object present (watermark)",
        want <= keys,
        f"{len(want - keys)} missing e.g. {sorted(want - keys)[:3]}",
    )

    for name, k in SILVER_KEYS.items():
        df = pd.read_parquet(SILVER / f"{name}.parquet")
        dup = df.duplicated(k).sum()
        check(f"silver: {name} key {k} unique", dup == 0, f"{len(df):,} rows, {dup} duplicates")

    flags = pd.read_parquet(SILVER / "iex_quality_flags.parquet")
    window = set(iex_days())
    f = flags[flags["delivery_date"].isin(window)]
    structural = f[
        f["issue"].isin(
            [
                "missing_interval",
                "duplicate_interval",
                "missing_value",
                "date_mismatch",
                "bad_period_label",
                "out_of_range",
                "hourly_disagrees_with_quarter_hours",
            ]
        )
    ]
    check(
        "silver: IEX series complete (no missing/duplicate intervals, nulls, unit mismatches)",
        structural.empty,
        structural.groupby("issue").size().to_dict().__repr__(),
    )
    src = f[f["issue"].isin(["mcv_exceeds_bids", "negative_volume", "congestion_flag_inconsistent"])]
    results.append(
        (
            "silver: IEX source inconsistencies kept as published and flagged (Gold qa_* columns)",
            "INFO",
            src.groupby("issue").size().to_dict().__repr__(),
        )
    )

    day = weather_days()[0]
    page = iex.snapshot_page_records(bronze.latest(f"iex/dam_snapshot_page/{day}"))
    api = bronze.as_of(pd.read_parquet(SILVER / "iex_dam_national.parquet"))
    api = api[api["delivery_date"] == day].sort_values("block")
    cols = ["block", "purchase_bid_mw", "sell_bid_mw", "mcv_mw", "fsv_mw", "mcp_rs_mwh", "congestion"]
    check(
        f"silver: IEX API equals the public Market Snapshot page ({day}, all 96 blocks)",
        page[cols].sort_values("block").reset_index(drop=True).equals(api[cols].reset_index(drop=True)),
        f"page rows {len(page)}",
    )

    reg = pd.read_parquet(SILVER / "regions.parquet")
    w = pd.read_parquet(SILVER / "cell_region_weights.parquet")
    cov = w.groupby(["region_level", "region_id"])["overlap_km2"].sum()
    area = reg.set_index(["region_level", "region_id"])["area_km2"]
    ratio = (cov / area).dropna()
    check(
        "silver: grid cells cover every region's full area (overlap/area within 0.5%)",
        ((ratio - 1).abs() < 0.005).all() and len(ratio) == len(reg),
        f"min {ratio.min():.4f} max {ratio.max():.4f} regions {len(ratio)}/{len(reg)}",
    )

    rg = pd.read_parquet(SILVER / "weather_region_hourly.parquet")
    era5 = rg[rg["source"] == "era5"]
    check(
        "silver: ERA5 has every needed hour for every region, no NaN",
        era5["valid_time_utc"].nunique() == len(hours_needed()) and era5[["t2m_c", "ws100_ms"]].notna().all().all(),
        f"{era5['valid_time_utc'].nunique()} hours",
    )
    g_runs = rg[rg["source"] == "gfs"].groupby("run_init_utc")["lead_h"].nunique()
    check(
        "silver: every kept GFS run has all its leads",
        len(g_runs) == len(plan()) and (g_runs == 26).all(),
        f"{len(g_runs)} runs",
    )

    g = pd.read_parquet(GOLD / "mcp_gold.parquet")
    meta = json.loads((GOLD / "build.json").read_text())
    n_days = len(iex_days(with_lookback=False))
    check(
        "gold: 8,640 rows = 90 days x 96 blocks, unique",
        len(g) == n_days * BLOCKS_PER_DAY and not g.duplicated(["delivery_date", "block"]).any(),
        f"{len(g)} rows",
    )
    check(
        "gold: target and lag features complete",
        g[["y_mcp_rs_mwh", "y_mcv_mw", "mcp_lag1d", "mcp_lag7d"]].notna().all().all(),
        g[["y_mcp_rs_mwh", "y_mcv_mw", "mcp_lag1d", "mcp_lag7d"]].isna().sum().to_dict().__repr__(),
    )
    leak = g[g["feature_available_at_max_utc"] > g["decision_time_utc"]]
    check("gold: every feature was public before the decision time (no leakage)", leak.empty, f"{len(leak)} rows")
    wx = g[g["has_weather_forecast"]]
    fc_cols = [c for c in g.columns if c.startswith("fc_")]
    check(
        "gold: 7 x 96 = 672 rows with complete forecasts; none outside the window",
        len(wx) == len(weather_days()) * BLOCKS_PER_DAY
        and wx[fc_cols].notna().all().all()
        and g.loc[~g["has_weather_forecast"], fc_cols].isna().all().all(),
        f"{len(wx)} rows",
    )
    check(
        "gold: published file matches its build record",
        hashlib.sha256((GOLD / "mcp_gold.parquet").read_bytes()).hexdigest() == meta["gold_sha256"],
        meta["build_id"],
    )
    again, _ = gold.build(meta["as_of_utc"])
    buf = io.BytesIO()
    again.to_parquet(buf, index=False)  # same serialisation as the stored file, so dtypes compare like for like
    same = pd.read_parquet(io.BytesIO(buf.getvalue())).equals(g)
    check("gold: rebuilding with the recorded as_of reproduces the table exactly", same, f"as_of={meta['as_of_utc']}")

    lines = ["# Checks (generated by `arborum check`)", "", "| check | result | detail |", "|---|---|---|"]
    lines += [f"| {n} | {r} | {d} |" for n, r, d in results]
    REPORTS.mkdir(parents=True, exist_ok=True)
    (REPORTS / "checks.md").write_text("\n".join(lines) + "\n")
    for n, r, d in results:
        print(f"{r}  {n}  ({d})")
    return all(r != "FAIL" for _, r, _ in results)
