"""District and state boundaries (geoBoundaries gbOpen, India ADM1/ADM2) and grid-cell weights."""

import json

import geopandas as gpd
import numpy as np
import pandas as pd
from shapely.geometry import box

from gridlake import bronze
from gridlake.config import GEOBOUNDARIES_API, STATES

EQUAL_AREA = "EPSG:6933"  # WGS 84 / NSIDC EASE-Grid 2.0 Global: areas in m2 are true areas
HALF = 0.125  # half of the 0.25 deg grid spacing


def fetch(refresh: bool = False) -> None:
    s = bronze.session()
    for level in ("ADM1", "ADM2"):
        key = f"geoboundaries/IND/{level}"
        if not refresh and bronze.latest(f"{key}/geojson") is not None:
            continue
        rec = None if refresh else bronze.recorded(f"{key}/geojson")
        if rec is not None:
            # Restore the snapshot the manifest records; the API may point to a newer one by now.
            url, year, update = rec["url"], rec["boundary_year"], rec["source_update"]
        else:
            r = s.get(GEOBOUNDARIES_API.format(level=level), timeout=60)
            r.raise_for_status()
            bronze.store(f"{key}/meta", r.content, url=r.url, ext="json", http_status=r.status_code)
            meta = r.json()
            url, year, update = meta["gjDownloadURL"], meta["boundaryYearRepresented"], meta["sourceDataUpdateDate"]
        g = s.get(url, timeout=600)
        g.raise_for_status()
        bronze.store(
            f"{key}/geojson",
            g.content,
            url=g.url,
            ext="geojson",
            http_status=g.status_code,
            boundary_year=year,
            source_update=update,
        )


def metadata() -> pd.DataFrame:
    rows = []
    for level in ("ADM1", "ADM2"):
        m = json.loads(bronze.read(bronze.latest(f"geoboundaries/IND/{level}/meta")))
        rows.append(
            {
                "level": level,
                **{
                    k: m.get(k)
                    for k in (
                        "boundarySource",
                        "boundaryYearRepresented",
                        "sourceDataUpdateDate",
                        "buildDate",
                        "boundaryLicense",
                        "admUnitCount",
                        "gjDownloadURL",
                    )
                },
                "source_file_id": bronze.latest(f"geoboundaries/IND/{level}/geojson")["file_id"],
            }
        )
    return pd.DataFrame(rows)


def _read(level: str) -> gpd.GeoDataFrame:
    rec = bronze.latest(f"geoboundaries/IND/{level}/geojson")
    g = gpd.read_file(bronze.BRONZE / rec["path"])
    g["source_file_id"] = rec["file_id"]
    return g.to_crs("EPSG:4326")


def regions() -> gpd.GeoDataFrame:
    """Districts of the chosen states, plus each state as the union of its districts.

    ADM2 has no parent field, so a district belongs to the state containing its representative point.
    """
    adm1, adm2 = _read("ADM1"), _read("ADM2")
    names = {v[0]: k for k, v in STATES.items()}
    states = adm1[adm1["shapeName"].isin(names)][["shapeName", "geometry"]]
    if len(states) != len(STATES):
        raise ValueError(f"states not found in ADM1: {set(names) - set(states['shapeName'])}")
    pts = adm2.assign(geometry=adm2.representative_point())
    hit = gpd.sjoin(pts, states, predicate="within", how="inner")
    if hit.index.duplicated().any():
        raise ValueError("a district falls in two states")
    d = adm2.loc[hit.index].assign(state_code=hit["shapeName_right"].map(names).to_numpy())
    districts = gpd.GeoDataFrame(
        {
            "region_level": "district",
            "region_id": d["shapeID"],
            "name": d["shapeName"],
            "state_code": d["state_code"],
            "source_file_id": d["source_file_id"],
            "geometry": d.geometry,
        },
        crs="EPSG:4326",
    )
    st = districts.dissolve("state_code").reset_index()
    st_ids = adm1.set_index("shapeName").loc[[STATES[c][0] for c in st["state_code"]], "source_file_id"].to_numpy()
    st = gpd.GeoDataFrame(
        {
            "region_level": "state",
            "region_id": st["state_code"],
            "name": [STATES[c][0] for c in st["state_code"]],
            "state_code": st["state_code"],
            "source_file_id": st_ids,
            "geometry": st.geometry,
        },
        crs="EPSG:4326",
    )
    out = pd.concat([districts, st], ignore_index=True)
    out["area_km2"] = out.to_crs(EQUAL_AREA).area / 1e6
    adm1_km2 = states.assign(c=states["shapeName"].map(names)).to_crs(EQUAL_AREA).set_index("c").area / 1e6
    out["adm1_area_km2"] = out["state_code"].map(adm1_km2).where(out["region_level"] == "state")
    return gpd.GeoDataFrame(out, crs="EPSG:4326")


def candidate_cells(reg: gpd.GeoDataFrame, buffer_deg: float = 0.5) -> pd.DataFrame:
    """0.25 deg grid points around each state (buffer keeps 4 neighbours for bilinear point lookups)."""
    pts = []
    for _, s in reg[reg["region_level"] == "state"].iterrows():
        x0, y0, x1, y1 = s.geometry.bounds
        lats = np.arange(np.floor((y0 - buffer_deg) * 4), np.ceil((y1 + buffer_deg) * 4) + 1) / 4
        lons = np.arange(np.floor((x0 - buffer_deg) * 4), np.ceil((x1 + buffer_deg) * 4) + 1) / 4
        pts += [(la, lo) for la in lats for lo in lons]
    return pd.DataFrame(sorted(set(pts)), columns=["lat", "lon"])


def cell_weights(reg: gpd.GeoDataFrame, static: pd.DataFrame) -> pd.DataFrame:
    """Weight of every grid cell in every region.

    A cell is the 0.25 deg box centred on its grid point. overlap_km2 is the true area of the region inside
    the box (equal-area projection). Boundaries stop at the coast, so overlap already excludes sea; the land
    fraction multiplies it again because a mostly-sea cell's *value* is sea-influenced (milder, windier):
    weight = overlap_km2 x land_fraction. If a region's land-weighted total is ~0, plain overlap is used.
    State weights are the sum of their districts' weights, so a state is a consistent aggregate of districts.
    """
    cells = gpd.GeoDataFrame(
        static,
        geometry=[
            box(lo - HALF, la - HALF, lo + HALF, la + HALF) for la, lo in zip(static["lat"], static["lon"], strict=True)
        ],
        crs="EPSG:4326",
    )
    d = reg[reg["region_level"] == "district"][["region_id", "state_code", "geometry"]]
    ov = gpd.overlay(cells.to_crs(EQUAL_AREA), d.to_crs(EQUAL_AREA), how="intersection", keep_geom_type=True)
    ov["overlap_km2"] = ov.area / 1e6
    ov = pd.DataFrame(ov.drop(columns="geometry"))
    ov = ov[ov["overlap_km2"] > 1e-6]
    centres = gpd.GeoDataFrame(
        static[["lat", "lon"]], geometry=gpd.points_from_xy(static["lon"], static["lat"]), crs="EPSG:4326"
    )
    inside = gpd.sjoin(centres, d, predicate="within")[["lat", "lon", "region_id"]].assign(centre_inside=True)
    ov = ov.merge(inside, on=["lat", "lon", "region_id"], how="left")
    ov["centre_inside"] = ov["centre_inside"].astype("boolean").fillna(False).astype(bool)
    ov["weight"] = ov["overlap_km2"] * ov["lsm"]
    tiny = ov.groupby("region_id")["weight"].transform("sum") < 1e-3 * ov.groupby("region_id")["overlap_km2"].transform(
        "sum"
    )
    ov.loc[tiny, "weight"] = ov.loc[tiny, "overlap_km2"]
    ov["land_fallback"] = tiny
    dist = ov[
        [
            "region_id",
            "state_code",
            "lat",
            "lon",
            "overlap_km2",
            "lsm",
            "elevation_m",
            "centre_inside",
            "weight",
            "land_fallback",
        ]
    ].assign(region_level="district")
    st = dist.groupby(["state_code", "lat", "lon"], as_index=False).agg(
        overlap_km2=("overlap_km2", "sum"),
        lsm=("lsm", "first"),
        elevation_m=("elevation_m", "first"),
        centre_inside=("centre_inside", "any"),
        weight=("weight", "sum"),
        land_fallback=("land_fallback", "any"),
    )
    st = st.assign(region_id=st["state_code"], region_level="state")
    return pd.concat([dist, st[dist.columns]], ignore_index=True)


def coverage(reg: gpd.GeoDataFrame, w: pd.DataFrame) -> pd.DataFrame:
    """Per region: how many cells and centres it has and how dominated it is by one cell."""
    g = w.groupby(["region_level", "region_id"])
    cov = pd.DataFrame(
        {
            "n_cells": g.size(),
            "n_centres_inside": g["centre_inside"].sum(),
            "overlap_km2": g["overlap_km2"].sum(),
            "land_weighted_km2": g["weight"].sum(),
            "max_cell_share": g["weight"].max() / g["weight"].sum(),
            "mean_elevation_m": g.apply(
                lambda x: np.average(x["elevation_m"], weights=x["weight"]), include_groups=False
            ),
            "land_fallback": g["land_fallback"].any(),
        }
    ).reset_index()
    info = pd.DataFrame(reg.drop(columns="geometry"))[
        ["region_level", "region_id", "name", "state_code", "area_km2", "adm1_area_km2"]
    ]
    return info.merge(cov, on=["region_level", "region_id"], how="left")
