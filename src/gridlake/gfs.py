"""Archived NOAA GFS 0.25 deg forecasts from the NOAA Open Data Dissemination bucket on AWS.

For every run we keep, Bronze holds:
  - the S3 listing of the run (XML): the LastModified of each forecast file = when it became available
  - each step's .idx (byte offsets of every GRIB message in the full file)
  - the GRIB2 messages we need, downloaded by HTTP byte range (7 fields ~ 6 MB instead of ~500 MB per step);
    the manifest records the byte ranges, ETag and LastModified of the full source object.
"""

import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import pandas as pd
import xarray as xr

from gridlake import bronze
from gridlake.config import BRONZE, GFS_BUCKET, GFS_FIELDS, GFS_RUN_OFFSETS_H, UTC, weather_days, weather_valid_hours

S3_NS = {"s3": "http://s3.amazonaws.com/doc/2006-03-01/"}


def runs_for(day: date) -> list[datetime]:
    midnight = datetime.combine(day, datetime.min.time(), UTC)
    return [midnight - timedelta(hours=h) for h in GFS_RUN_OFFSETS_H]


def plan() -> dict[datetime, list[int]]:
    """Run init time -> forecast leads (hours) to keep: every run predicts all 26 hours of its delivery day."""
    out: dict[datetime, set[int]] = {}
    for d in weather_days():
        for init in runs_for(d):
            out.setdefault(init, set()).update(int((h - init).total_seconds() // 3600) for h in weather_valid_hours(d))
    return {k: sorted(v) for k, v in sorted(out.items())}


def _prefix(init: datetime) -> str:
    return f"gfs.{init:%Y%m%d}/{init:%H}/atmos/gfs.t{init:%H}z.pgrb2.0p25.f"


def _listing(s, init: datetime, refresh: bool) -> dict[str, dict]:
    key = f"gfs/{init:%Y%m%d%H}/listing"
    rec = None if refresh else bronze.latest(key)
    if rec is None:
        url = f"{GFS_BUCKET}/?list-type=2&prefix={_prefix(init)}"
        r = s.get(url, timeout=60)
        r.raise_for_status()
        if b"<IsTruncated>true</IsTruncated>" in r.content:
            raise RuntimeError(f"S3 listing truncated for {init}")  # a run has ~770 objects, under the 1000 page
        rec = bronze.store(key, r.content, url=url, ext="xml", http_status=r.status_code)
    root = ET.fromstring(bronze.read(rec))
    return {
        c.find("s3:Key", S3_NS).text: {
            "last_modified": c.find("s3:LastModified", S3_NS).text,
            "etag": c.find("s3:ETag", S3_NS).text.strip('"'),
            "size": int(c.find("s3:Size", S3_NS).text),
        }
        for c in root.findall("s3:Contents", S3_NS)
    }


def _ranges(idx_text: str) -> list[tuple[int, int, str]]:
    """Byte ranges (inclusive) of the wanted GRIB messages, from an .idx file."""
    lines = idx_text.strip().splitlines()
    offsets = [int(line.split(":")[1]) for line in lines]
    out = []
    for i, line in enumerate(lines):
        if any(sig in line for sig in GFS_FIELDS):
            out.append((offsets[i], offsets[i + 1] - 1, line))  # wanted fields are never the file's last message
    if len(out) != len(GFS_FIELDS):
        raise ValueError(f"expected {len(GFS_FIELDS)} fields, found {len(out)}")
    return out


def _fetch_step(s, init: datetime, lead: int, objects: dict, refresh: bool) -> None:
    key = f"gfs/{init:%Y%m%d%H}/f{lead:03d}"
    if not refresh and bronze.latest(key + ".grib2") is not None:
        return
    obj = _prefix(init) + f"{lead:03d}"
    if obj not in objects or obj + ".idx" not in objects:
        raise RuntimeError(f"GFS object missing from listing: {obj}")
    r = s.get(f"{GFS_BUCKET}/{obj}.idx", timeout=60)
    r.raise_for_status()
    bronze.store(
        key + ".idx", r.content, url=r.url, ext="idx", source_last_modified_utc=objects[obj + ".idx"]["last_modified"]
    )
    parts = []
    for start, end, _ in _ranges(r.text):
        g = s.get(f"{GFS_BUCKET}/{obj}", headers={"Range": f"bytes={start}-{end}"}, timeout=120)
        if g.status_code != 206 or len(g.content) != end - start + 1:
            raise RuntimeError(f"bad range response {g.status_code} for {obj} {start}-{end}")
        if g.headers.get("etag", "").strip('"') != objects[obj]["etag"]:
            raise RuntimeError(f"{obj} changed since it was listed; re-run fetch")
        parts.append(g.content)
    bronze.store(
        key + ".grib2",
        b"".join(parts),
        url=f"{GFS_BUCKET}/{obj}",
        ext="grib2",
        byte_ranges=[[a, b] for a, b, _ in _ranges(r.text)],
        source_etag=objects[obj]["etag"],
        source_size=objects[obj]["size"],
        source_last_modified_utc=objects[obj]["last_modified"],
    )


def fetch(refresh: bool = False) -> None:
    s = bronze.session()
    with ThreadPoolExecutor(8) as pool:
        futures = []
        for init, leads in plan().items():
            objects = _listing(s, init, refresh)
            futures += [pool.submit(_fetch_step, s, init, lead, objects, refresh) for lead in leads]
        for f in futures:
            f.result()  # re-raise the first failure


def build_grid(cells: pd.DataFrame) -> pd.DataFrame:
    """Decode every stored version of every kept step into a long table restricted to ``cells``."""
    lat = xr.DataArray(cells["lat"].to_numpy(), dims="cell")
    lon = xr.DataArray(cells["lon"].to_numpy(), dims="cell")
    names = {
        "t2m": "t2m",
        "d2m": "d2m",
        "r2": "rh2m_native",
        "u10": "u10",
        "v10": "v10",
        "u100": "u100",
        "v100": "v100",
    }
    versions = bronze.versions("gfs/").groupby("logical_key")
    frames = []
    for init, leads in plan().items():
        for lead in leads:
            key = f"gfs/{init:%Y%m%d%H}/f{lead:03d}.grib2"
            if key not in versions.groups:
                raise RuntimeError(f"{key} not in Bronze: run `gridlake fetch gfs`")
            for _, rec in versions.get_group(key).iterrows():
                path = BRONZE / rec["path"]
                for level in (2, 10, 100):
                    ds = xr.open_dataset(
                        path,
                        engine="cfgrib",
                        backend_kwargs={
                            "filter_by_keys": {"typeOfLevel": "heightAboveGround", "level": level},
                            "indexpath": "",
                        },
                    )
                    valid = pd.Timestamp(ds["valid_time"].values).tz_localize(UTC)
                    if valid != pd.Timestamp(init) + pd.Timedelta(hours=lead):
                        raise ValueError(f"{path}: valid time {valid} does not match init+lead")
                    pts = ds.sel(latitude=lat, longitude=lon)
                    for name, da in pts.data_vars.items():
                        frames.append(
                            pd.DataFrame(
                                {
                                    "lat": cells["lat"].to_numpy(),
                                    "lon": cells["lon"].to_numpy(),
                                    "variable": names[name],
                                    "value": da.values,
                                    "valid_time_utc": valid,
                                    "run_init_utc": pd.Timestamp(init),
                                    "lead_h": lead,
                                    "source_file_id": rec["file_id"],
                                    "logical_key": key,
                                    "retrieved_at_utc": rec["retrieved_at_utc"],
                                    "available_at_utc": pd.Timestamp(rec["source_last_modified_utc"]),
                                }
                            )
                        )
                    ds.close()
    grid = pd.concat(frames, ignore_index=True)
    grid["source"] = "gfs"
    grid["stream"] = "gfs"
    if grid["value"].isna().any():
        raise ValueError("GFS values contain NaN over the regions")
    return grid
