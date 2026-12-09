"""Layer builds: Bronze -> Silver -> Gold, plus the generated reports in docs/reports."""

import pandas as pd

from gridlake import boundaries, bronze, era5, gfs, gold, holidays, iex, weather
from gridlake.config import REPORTS, SILVER, STATES

CHENNAI = (13.0827, 80.2707)  # Chennai Central: coastal example for the point lookup
KANYAKUMARI = (8.0780, 77.5410)  # nearest grid point is ~97% sea: shows the nearest-land variant


def silver() -> None:
    SILVER.mkdir(parents=True, exist_ok=True)
    REPORTS.mkdir(parents=True, exist_ok=True)
    t = iex.build_silver()
    (REPORTS / "iex_quality.md").write_text(iex.quality_report(t))
    holidays.table().to_parquet(SILVER / "holidays.parquet", index=False)

    reg = boundaries.regions()
    cand = boundaries.candidate_cells(reg)
    era5_grid, static = era5.build_grid(cand)
    grid = pd.concat([era5_grid, gfs.build_grid(cand)], ignore_index=True)
    w = boundaries.cell_weights(reg, static)
    cell = weather.cells(bronze.as_of(grid))  # current view; Gold re-selects versions for its own as_of
    rg = weather.regions(cell, w)
    fvr = weather.forecast_vs_reanalysis(rg)

    reg.to_parquet(SILVER / "regions.parquet", index=False)
    static.to_parquet(SILVER / "grid_cells_static.parquet", index=False)
    w.to_parquet(SILVER / "cell_region_weights.parquet", index=False)
    grid.to_parquet(SILVER / "weather_grid_hourly.parquet", index=False)
    cell.to_parquet(SILVER / "weather_cell_hourly.parquet", index=False)
    rg.to_parquet(SILVER / "weather_region_hourly.parquet", index=False)
    fvr.to_parquet(SILVER / "weather_forecast_vs_reanalysis.parquet", index=False)
    (REPORTS / "weather_coverage.md").write_text(weather_report(reg, w, static, cell, rg, fvr))


def gold_build(as_of=None) -> str:
    """Current build (promoted) when ``as_of`` is None; otherwise a rebuild of a past system time (not promoted)."""
    promote = as_of is None
    # Always record a concrete as_of so the build can be reproduced later, even after new versions arrive.
    as_of = pd.Timestamp.now(tz="UTC").floor("s") if as_of is None else as_of
    g, meta = gold.build(as_of)
    failed = [f"{name} ({detail})" for name, ok, detail in gold.validate(g) if not ok]
    # A failing build is still written to its own folder for inspection, but never replaces the current table.
    build_id = gold.write(g, meta, promote and not failed)
    gold.report_dictionary()
    if failed:
        raise SystemExit(f"gold build {build_id} failed validation, not promoted:\n  " + "\n  ".join(failed))
    return build_id


def _md(df: pd.DataFrame, floatfmt: str = ".2f") -> str:
    cols = list(df.columns)
    out = ["| " + " | ".join(map(str, cols)) + " |", "|" + "---|" * len(cols)]
    for _, r in df.iterrows():
        out.append("| " + " | ".join(format(v, floatfmt) if isinstance(v, float) else str(v) for v in r) + " |")
    return "\n".join(out)


def weather_report(reg, w, static, cell, rg, fvr) -> str:
    meta = boundaries.metadata()
    cov = boundaries.coverage(reg, w)
    st = cov[cov["region_level"] == "state"].copy()
    st["union_vs_adm1_pct"] = 100 * (st["area_km2"] / st["adm1_area_km2"] - 1)
    dist = cov[cov["region_level"] == "district"].sort_values(["state_code", "area_km2"])
    few = dist[dist["n_centres_inside"] <= 1]

    tn = w[(w["region_level"] == "state") & (w["region_id"] == "tn")]
    tn_cell = cell[(cell["source"] == "era5")].merge(tn[["lat", "lon", "overlap_km2", "weight"]], on=["lat", "lon"])
    sens = tn_cell.groupby("valid_time_utc").apply(
        lambda x: pd.Series(
            {
                "land_weighted": (x["t2m_c"] * x["weight"]).sum() / x["weight"].sum(),
                "area_only": (x["t2m_c"] * x["overlap_km2"]).sum() / x["overlap_km2"].sum(),
            }
        ),
        include_groups=False,
    )
    chennai = w[
        (w["region_level"] == "district") & (w["region_id"].isin(reg.loc[reg["name"] == "Chennai", "region_id"]))
    ][["lat", "lon", "overlap_km2", "lsm", "centre_inside", "weight"]]

    summary = (
        fvr.dropna(subset=["obs"])
        .merge(reg[["region_id", "region_level"]], on=["region_id", "region_level"])
        .query("region_level == 'state'")
        .groupby(["region_id", "variable", "run_role"])["error"]
        .agg(bias="mean", mae=lambda e: e.abs().mean(), n="size")
        .reset_index()
    )

    t0 = pd.Timestamp("2026-11-14 09:00", tz="UTC")  # 14:30 IST
    look_era5 = weather.lookup(cell, static, *CHENNAI, t0, "era5")
    run = pd.Timestamp("2026-11-13 00:00", tz="UTC")
    look_gfs = weather.lookup(cell, static, *CHENNAI, t0, "gfs", run_init=run)
    look_kk = weather.lookup(cell, static, *KANYAKUMARI, t0, "era5")
    rj = fvr[(fvr["region_level"] == "state") & (fvr["region_id"] == "rj") & (fvr["run_role"] == "00Z D-1")]
    diurnal = rj.assign(hour_utc=rj["valid_time_utc"].dt.hour).pivot_table(
        index="hour_utc", columns="variable", values=["forecast", "obs"], aggfunc="mean"
    )
    diurnal = pd.DataFrame(
        {
            "hour_utc": diurnal.index,
            "hour_ist": [f"{(h * 60 + 330) // 60 % 24:02d}:30" for h in diurnal.index],
            "gfs_t2m_c": diurnal[("forecast", "t2m_c")],
            "era5_t2m_c": diurnal[("obs", "t2m_c")],
            "gfs_d2m_c": diurnal[("forecast", "d2m_c")],
            "era5_d2m_c": diurnal[("obs", "d2m_c")],
            "gfs_rh_pct": diurnal[("forecast", "rh2m_pct")],
            "era5_rh_pct": diurnal[("obs", "rh2m_pct")],
        }
    )
    diurnal = diurnal[diurnal["hour_utc"] % 3 == 0]

    runs = (
        rg[rg["source"] == "gfs"]
        .groupby("run_init_utc")
        .agg(
            leads=("lead_h", lambda s: f"{int(s.min())}-{int(s.max())}"),
            first_valid=("valid_time_utc", "min"),
            last_valid=("valid_time_utc", "max"),
            available_at=("available_at_utc", "max"),
        )
        .reset_index()
    )
    runs["role"] = weather.run_role(runs["run_init_utc"])
    runs["available_at_ist"] = runs["available_at"].dt.tz_convert("Asia/Kolkata").dt.strftime("%m-%d %H:%M")

    lines = [
        "# Weather coverage report (generated by `gridlake silver`)",
        "",
        "## Boundary sources",
        "",
        _md(meta.drop(columns=["gjDownloadURL"])),
        "",
        "## States: union of districts vs the ADM1 polygon",
        "",
        _md(st[["region_id", "name", "area_km2", "adm1_area_km2", "union_vs_adm1_pct", "n_cells", "mean_elevation_m"]]),
        "",
        f"## Districts with at most one grid-cell centre inside ({len(few)} of {len(dist)})",
        "",
        "They still get values: every cell overlapping the district contributes in proportion to the overlapping"
        " land area.",
        "",
        _md(
            few[["state_code", "name", "area_km2", "n_cells", "n_centres_inside", "max_cell_share", "mean_elevation_m"]]
        ),
        "",
        "## Chennai district: cells and weights (coastal case)",
        "",
        _md(chennai.round(3)),
        "",
        "## Coastal sensitivity: Tamil Nadu ERA5 2 m temperature, land-weighted vs area-only",
        "",
        f"Mean absolute difference over {len(sens)} hours: {(sens['land_weighted'] - sens['area_only']).abs().mean():.3f}"
        f" degC (max {(sens['land_weighted'] - sens['area_only']).abs().max():.3f}).",
        "",
        "## All district coverage",
        "",
        _md(
            dist[
                ["state_code", "name", "area_km2", "n_cells", "n_centres_inside", "max_cell_share", "mean_elevation_m"]
            ]
        ),
        "",
        "## GFS runs kept (issue time, leads, publication time)",
        "",
        _md(runs[["run_init_utc", "role", "leads", "first_valid", "last_valid", "available_at_ist"]]),
        "",
        "## Forecast minus reanalysis, state level (GFS - ERA5)",
        "",
        "Errors barely change between the 12-49 h leads, so they are dominated by systematic model differences,"
        " not forecast age: terrain height in hilly Sikkim (GFS colder, 10 m wind stronger) and, largest of all,"
        " night-time 2 m temperature and humidity in Rajasthan (below). The Rajasthan humidity gap is a GFS dew"
        " point several degrees drier than ERA5 (GFS's own RH agrees with the RH derived here, so it is not the"
        " formula); why the models differ was not investigated. For modelling, use forecast anomalies or"
        " bias-correct against ERA5.",
        "",
        _md(summary),
        "",
        "### Rajasthan by hour of day (00Z D-1 runs vs ERA5, mean over the week)",
        "",
        _md(diurnal.round(1)),
        "",
        f"## Point lookup example: Chennai Central {CHENNAI}, {t0} ({t0.tz_convert('Asia/Kolkata'):%H:%M} IST)",
        "",
        "ERA5 reanalysis:",
        "",
        _md(look_era5.reset_index().rename(columns={"index": "method"})),
        "",
        f"GFS run {run} (lead {(t0 - run).total_seconds() / 3600:.0f} h):",
        "",
        _md(look_gfs.reset_index().rename(columns={"index": "method"})),
        "",
        f"Kanyakumari {KANYAKUMARI}, same hour, ERA5: the nearest grid point is almost all sea, so the"
        " nearest-land value differs and is the better choice for a land site.",
        "",
        _md(look_kk.reset_index().rename(columns={"index": "method"})),
        "",
        "States: " + "; ".join(f"{k} = {v[0]} (IEX bid area {v[1]}: {v[2]})" for k, v in STATES.items()),
    ]
    return "\n".join(lines) + "\n"
