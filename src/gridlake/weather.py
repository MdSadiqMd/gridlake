"""Weather Silver: per-cell variables, hourly district/state summaries, forecast-vs-reanalysis, point lookup.

Order of operations (each step is a plain function of the previous table):
  grid (long: one value per cell, hour, variable, source/run)  ->  cells (wide, derived variables per cell)
  -> regions (weighted means per district/state and hour)      ->  Gold interpolates hours to 15-min blocks.
Derived variables are computed per cell before any averaging: wind speed from that cell's u/v (averaging
u/v first would cancel opposite winds) and RH from that cell's temperature and dew point.
"""

import numpy as np
import pandas as pd

VALUE_COLS = ["t2m_c", "d2m_c", "rh2m_pct", "ws10_ms", "ws100_ms", "u10", "v10", "u100", "v100", "rh2m_native_pct"]
RUN_KEYS = ["source", "stream", "run_init_utc", "lead_h", "valid_time_utc"]


def rh_from_dewpoint(t_c, td_c):
    """Relative humidity (%) over water, Magnus form with Alduchov & Eskridge (1996) constants."""
    a, b = 17.625, 243.04
    return np.clip(100 * np.exp(a * td_c / (b + td_c) - a * t_c / (b + t_c)), 0, 100)


def cells(grid: pd.DataFrame) -> pd.DataFrame:
    """Long grid -> one row per (source/run, hour, cell) with derived variables in standard units."""
    keys = [*RUN_KEYS, "lat", "lon"]
    parts = []
    for _, part in grid.groupby("source"):
        # ERA5 rows have no run/lead (null); pivot each source on its non-null keys. unstack raises on duplicates.
        k = [c for c in keys if part[c].notna().any()]
        w = part.set_index([*k, "variable"])["value"].unstack("variable").reset_index()
        parts.append(w.assign(**{c: part[c].iloc[0] for c in keys if c not in k}))
    wide = pd.concat(parts, ignore_index=True)
    wide["run_init_utc"] = pd.to_datetime(wide["run_init_utc"], utc=True)
    # Every cell of one hour and run comes from the same files, so lineage is computed per hour, not per cell.
    files = grid[[*RUN_KEYS, "source_file_id", "available_at_utc", "retrieved_at_utc"]].drop_duplicates()
    lineage = (
        files.groupby(RUN_KEYS, dropna=False)
        .agg(
            source_file_ids=("source_file_id", lambda s: sorted(set(s))),
            available_at_utc=("available_at_utc", "max"),
            retrieved_at_utc=("retrieved_at_utc", "max"),
        )
        .reset_index()
    )
    wide = wide.merge(lineage, on=RUN_KEYS, how="left", validate="many_to_one")
    out = wide[[*keys, "source_file_ids", "available_at_utc", "retrieved_at_utc"]].copy()
    out["t2m_c"] = wide["t2m"] - 273.15
    out["d2m_c"] = wide["d2m"] - 273.15
    out["rh2m_pct"] = rh_from_dewpoint(out["t2m_c"], out["d2m_c"])
    for c in ("u10", "v10", "u100", "v100"):
        out[c] = wide[c]
    out["ws10_ms"] = np.hypot(wide["u10"], wide["v10"])
    out["ws100_ms"] = np.hypot(wide["u100"], wide["v100"])
    out["rh2m_native_pct"] = wide["rh2m_native"] if "rh2m_native" in wide else np.nan
    return out


def regions(cell: pd.DataFrame, weights: pd.DataFrame) -> pd.DataFrame:
    """Weighted mean of every variable per region and hour: sum(w * x) / sum(w)."""
    j = cell.merge(weights[["region_level", "region_id", "lat", "lon", "weight"]], on=["lat", "lon"])
    keys = [*RUN_KEYS, "region_level", "region_id"]
    weighted = j[VALUE_COLS].mul(j["weight"], axis=0)
    # A variable missing in a cell (GFS-only native RH for ERA5) must not count in the denominator.
    w_present = j[VALUE_COLS].notna().mul(j["weight"], axis=0)
    g = pd.concat(
        [j[keys], weighted, w_present.add_suffix("__w"), j[["available_at_utc", "retrieved_at_utc"]]], axis=1
    ).groupby(keys, dropna=False)
    sums = g.sum(numeric_only=True)
    out = pd.DataFrame({c: sums[c] / sums[f"{c}__w"].replace(0, np.nan) for c in VALUE_COLS})
    out["available_at_utc"] = g["available_at_utc"].max()
    out["retrieved_at_utc"] = g["retrieved_at_utc"].max()
    out["n_cells"] = g.size()
    out = out.reset_index()
    files = cell.groupby(RUN_KEYS, dropna=False)["source_file_ids"].first().reset_index()
    return out.merge(files, on=RUN_KEYS, how="left")


def run_role(run_init: pd.Series) -> pd.Series:
    """Each kept run serves one delivery day D; its init hour tells which (config.GFS_RUN_OFFSETS_H)."""
    return run_init.dt.hour.map({18: "18Z D-2", 0: "00Z D-1", 6: "06Z D-1"})


def forecast_vs_reanalysis(reg: pd.DataFrame) -> pd.DataFrame:
    """Every GFS region-hour next to the ERA5 value for the same region and hour, per variable."""
    obs = reg[reg["source"] == "era5"].set_index(["valid_time_utc", "region_level", "region_id"])
    fc = reg[reg["source"] == "gfs"]
    rows = []
    for var in ("t2m_c", "d2m_c", "rh2m_pct", "ws10_ms", "ws100_ms"):
        j = fc[["run_init_utc", "lead_h", "valid_time_utc", "region_level", "region_id", var]].join(
            obs[var].rename("obs"), on=["valid_time_utc", "region_level", "region_id"]
        )
        rows.append(j.rename(columns={var: "forecast"}).assign(variable=var))
    out = pd.concat(rows, ignore_index=True)
    out["error"] = out["forecast"] - out["obs"]
    out["run_role"] = run_role(out["run_init_utc"])
    return out


def lookup(
    cell: pd.DataFrame, static: pd.DataFrame, lat: float, lon: float, valid_time, source: str = "era5", run_init=None
) -> pd.DataFrame:
    """Weather at any latitude/longitude: bilinear from the 4 surrounding grid points, plus nearest-cell and
    nearest-land-cell (land fraction >= 0.5) values for comparison."""
    sel = cell[(cell["source"] == source) & (cell["valid_time_utc"] == pd.Timestamp(valid_time))]
    if run_init is not None:
        sel = sel[sel["run_init_utc"] == pd.Timestamp(run_init)]
    if sel[["lat", "lon"]].duplicated().any():
        raise ValueError("several runs match: pass run_init")
    grid = sel.set_index(["lat", "lon"])[VALUE_COLS[:5]]
    lat0, lon0 = np.floor(lat * 4) / 4, np.floor(lon * 4) / 4
    fy, fx = (lat - lat0) / 0.25, (lon - lon0) / 0.25
    corners = {
        (lat0, lon0): (1 - fy) * (1 - fx),
        (lat0, lon0 + 0.25): (1 - fy) * fx,
        (lat0 + 0.25, lon0): fy * (1 - fx),
        (lat0 + 0.25, lon0 + 0.25): fy * fx,
    }
    missing = [c for c in corners if c not in grid.index]
    if missing:
        raise ValueError(f"point outside the stored grid (missing {missing})")
    bilinear = sum(grid.loc[c] * w for c, w in corners.items())
    near = (round(lat * 4) / 4, round(lon * 4) / 4)
    land = static[static["lsm"] >= 0.5]
    d2 = (land["lat"] - lat) ** 2 + ((land["lon"] - lon) * np.cos(np.radians(lat))) ** 2
    near_land = tuple(land.loc[d2.idxmin(), ["lat", "lon"]])
    lsm = static.set_index(["lat", "lon"])["lsm"]
    return pd.DataFrame(
        {
            "bilinear": bilinear,
            f"nearest {near} lsm={lsm[near]:.2f}": grid.loc[near],
            f"nearest land {near_land} lsm={lsm[near_land]:.2f}": grid.loc[near_land],
        }
    ).T
