"""ERA5 reanalysis from Google's public ARCO-ERA5 zarr store (a cloud copy of ECMWF ERA5, no account needed).

The store keeps one compressed chunk per variable per hour covering the whole globe (721 x 1440, 0.25 deg).
Bronze keeps those chunks byte-for-byte together with the store's metadata (.zmetadata), which is all that
is needed to decode them. ARCO overwrites chunks in place when preliminary ERA5T data is replaced by final
ERA5 (about 2-3 months later); a re-fetch then stores the new bytes as a new version.
"""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import numcodecs
import numpy as np
import pandas as pd

from gridlake import bronze
from gridlake.config import ARCO_ERA5, ERA5_STATIC, ERA5_VARS, UTC, weather_days, weather_valid_hours

EPOCH = datetime(1900, 1, 1, tzinfo=UTC)  # time/.zattrs: "hours since 1900-01-01 00:00:00"


def hours_needed() -> list[datetime]:
    return sorted({h for d in weather_days() for h in weather_valid_hours(d)})


def _get(s, path: str, key: str, ext: str, refresh: bool) -> dict:
    rec = None if refresh else bronze.latest(key)
    if rec is None:
        r = s.get(f"{ARCO_ERA5}/{path}", timeout=120)
        r.raise_for_status()
        rec = bronze.store(
            key,
            r.content,
            url=r.url,
            ext=ext,
            http_status=r.status_code,
            etag=r.headers.get("etag"),
            source_last_modified_utc=r.headers.get("last-modified"),
        )
    return rec


def _decode(raw: bytes, meta: dict) -> np.ndarray:
    if meta["compressor"]["id"] != "blosc" or meta["filters"] or meta["order"] != "C":
        raise ValueError(f"unexpected zarr encoding {meta}")
    return np.frombuffer(numcodecs.Blosc().decode(raw), dtype=meta["dtype"]).reshape(meta["chunks"])


def fetch(refresh: bool = False) -> None:
    s = bronze.session()
    zmeta_rec = _get(s, ".zmetadata", "era5_arco/_zmetadata", "json", refresh=True)  # always: records ERA5T status
    meta = json.loads(bronze.read(zmeta_rec))["metadata"]
    for coord in ("latitude", "longitude"):
        _get(s, f"{coord}/0", f"era5_arco/{coord}", "blosc", refresh)

    hours = hours_needed()
    t_chunk = meta["time/.zarray"]["chunks"][0]
    index = {h: int((h - EPOCH).total_seconds() // 3600) for h in hours}
    # Verify the index against the stored time coordinate instead of assuming a regular axis.
    for c in sorted({i // t_chunk for i in index.values()}):
        rec = _get(s, f"time/{c}", f"era5_arco/time/{c}", "blosc", refresh)
        times = _decode(bronze.read(rec), meta["time/.zarray"] | {"chunks": [t_chunk]})
        for h, i in index.items():
            if i // t_chunk == c and EPOCH + timedelta(hours=int(times[i % t_chunk])) != h:
                raise ValueError(f"ARCO time index mismatch at {h}")

    jobs = [(var, h) for var in ERA5_VARS for h in hours] + [(var, hours[0]) for var in ERA5_STATIC]
    with ThreadPoolExecutor(8) as pool:
        list(
            pool.map(
                lambda j: _get(
                    s, f"{j[0]}/{index[j[1]]}.0.0", f"era5_arco/{j[0]}/{j[1]:%Y-%m-%dT%H}", "blosc", refresh
                ),
                jobs,
            )
        )


def build_grid(cells: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Decode every stored version of every needed chunk, keeping only ``cells`` (lat, lon).

    Returns (hourly long table with one row per value and version, static per-cell table with land
    fraction and surface elevation from the latest version).
    """
    zrec = bronze.latest("era5_arco/_zmetadata")
    if zrec is None:
        raise RuntimeError("ERA5 metadata not in Bronze: run `gridlake fetch era5`")
    meta = json.loads(bronze.read(zrec))["metadata"]
    lat = _decode(bronze.read(bronze.latest("era5_arco/latitude")), meta["latitude/.zarray"])
    lon = _decode(bronze.read(bronze.latest("era5_arco/longitude")), meta["longitude/.zarray"])
    if not (np.allclose(np.diff(lat), -0.25) and np.allclose(np.diff(lon), 0.25) and lat[0] == 90 and lon[0] == 0):
        raise ValueError("ARCO grid is not the expected 0.25 deg global grid")
    rows = np.round((90 - cells["lat"].to_numpy()) / 0.25).astype(int)
    cols = np.round(cells["lon"].to_numpy() / 0.25).astype(int)
    # Which stream a chunk holds (ERA5T or final ERA5) follows the store metadata current when it was fetched.
    zvers = bronze.versions("era5_arco/_zmetadata")
    zvers["stop_final"] = [
        pd.Timestamp(json.loads(bronze.read(r))["metadata"][".zattrs"]["valid_time_stop"]).date()
        for _, r in zvers.iterrows()
    ]
    versions = bronze.versions("era5_arco/").groupby("logical_key")

    def values(rec, var: str) -> np.ndarray:
        v = _decode(bronze.read(rec), meta[f"{var}/.zarray"])[0][rows, cols]
        if np.isnan(v).any():
            raise ValueError(f"ERA5 {rec['logical_key']} has NaN over the regions: not yet published in ARCO")
        return v

    def recs(var: str, h: datetime) -> pd.DataFrame:
        key = f"era5_arco/{var}/{h:%Y-%m-%dT%H}"
        if key not in versions.groups:
            raise RuntimeError(f"{key} not in Bronze: run `gridlake fetch era5`")
        return versions.get_group(key)

    frames = []
    for h in hours_needed():
        for var, name in ERA5_VARS.items():
            for _, rec in recs(var, h).iterrows():
                stop = zvers.loc[zvers["retrieved_at_utc"] <= rec["retrieved_at_utc"], "stop_final"]
                frames.append(
                    pd.DataFrame(
                        {
                            "lat": cells["lat"].to_numpy(),
                            "lon": cells["lon"].to_numpy(),
                            "variable": name,
                            "value": values(rec, var),
                            "valid_time_utc": pd.Timestamp(h),
                            "source_file_id": rec["file_id"],
                            "logical_key": rec["logical_key"],
                            "retrieved_at_utc": rec["retrieved_at_utc"],
                            "stream": "era5" if len(stop) and h.date() <= stop.iloc[-1] else "era5t",
                        }
                    )
                )
    grid = pd.concat(frames, ignore_index=True)
    grid["source"] = "era5"
    grid["run_init_utc"] = pd.Series(pd.NaT, index=grid.index, dtype="datetime64[us, UTC]")
    grid["lead_h"] = np.nan
    # ERA5T appears about 5 days after real time; we cannot see when ARCO copied it, so use our retrieval time.
    grid["available_at_utc"] = grid["retrieved_at_utc"]

    static = cells[["lat", "lon"]].copy()
    for var, name in ERA5_STATIC.items():
        rec = recs(var, hours_needed()[0]).iloc[-1]
        static[name] = values(rec, var)
        static[f"{name}_source_file_id"] = rec["file_id"]
    static["elevation_m"] = static.pop("z_sfc") / 9.80665  # surface geopotential (m2/s2) -> metres
    return grid, static
