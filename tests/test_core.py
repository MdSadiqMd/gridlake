"""Checks for the non-trivial logic. Run: `uv run python tests/test_core.py` (pytest also collects them)."""

import tempfile
from datetime import date, datetime
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
from shapely.geometry import box

from gridlake import boundaries, bronze, gold, iex, weather
from gridlake.config import UTC, weather_valid_hours


def test_block_numbering():
    assert iex.block_of("00:00") == 1 and iex.block_of("00:15") == 2 and iex.block_of("23:45") == 96
    for bad in ("00:10", "24:00"):
        try:
            iex.block_of(bad)
        except ValueError:
            continue
        raise AssertionError(f"{bad} accepted")


def test_weather_hours_bracket_every_block():
    hours = weather_valid_hours(date(2026, 11, 11))
    mids = gold.block_midpoints_utc(date(2026, 11, 11))
    assert len(hours) == 26 and hours[0] == datetime(2026, 11, 10, 18, tzinfo=UTC)
    assert hours[0] < mids[0] and mids[-1] < hours[-1]  # 00:07:30 IST = 18:37:30 UTC; 23:52:30 IST = 18:22:30 UTC


def test_bronze_versions_and_as_of_with_revert():
    with tempfile.TemporaryDirectory() as tmp:
        old = bronze.BRONZE, bronze.MANIFEST, bronze._latest
        bronze.BRONZE, bronze.MANIFEST, bronze._latest = Path(tmp), Path(tmp) / "manifest.jsonl", None
        try:
            for content in (b"A", b"A", b"B", b"A"):  # second A is an unchanged re-fetch, last A is a revert
                bronze.store("x/day", content, url="u", ext="txt")
            v = bronze.versions("x/")
            assert list(v["file_id"].str[:4]) == [bronze.hashlib.sha256(c).hexdigest()[:4] for c in (b"A", b"B", b"A")]
            rows = v.assign(value=[1, 2, 3])[["logical_key", "retrieved_at_utc", "value"]]
            assert bronze.as_of(rows)["value"].tolist() == [3]
            assert bronze.as_of(rows, v["retrieved_at_utc"][1])["value"].tolist() == [2]
            try:
                bronze.as_of(rows, v["retrieved_at_utc"][0] - pd.Timedelta(seconds=1))
                raise AssertionError("as_of before any data must fail loudly")
            except ValueError:
                pass
        finally:
            bronze.BRONZE, bronze.MANIFEST, bronze._latest = old


def test_bronze_restores_an_absent_version_in_place():
    with tempfile.TemporaryDirectory() as tmp:
        old = bronze.BRONZE, bronze.MANIFEST, bronze._latest
        bronze.BRONZE, bronze.MANIFEST, bronze._latest = Path(tmp), Path(tmp) / "manifest.jsonl", None
        try:
            first = bronze.store("x/day", b"A", url="u", ext="txt")
            (Path(tmp) / first["path"]).chmod(0o644)
            (Path(tmp) / first["path"]).unlink()  # a fresh clone: manifest line present, payload absent
            assert bronze.latest("x/day") is None and bronze.recorded("x/day")["file_id"] == first["file_id"]
            again = bronze.store("x/day", b"A", url="u", ext="txt")
            assert (
                again["restored"]
                and again["path"] == first["path"]
                and (Path(tmp) / first["path"]).read_bytes() == b"A"
            )
            v = bronze.versions("x/")  # still one version, with its original retrieval time
            assert len(v) == 1 and str(v["retrieved_at_utc"][0].isoformat()) == first["retrieved_at_utc"]
            changed = bronze.store("x/day", b"B", url="u", ext="txt")  # the source was revised meanwhile
            assert not changed["restored"] and changed["path"] != first["path"] and len(bronze.versions("x/")) == 2
        finally:
            bronze.BRONZE, bronze.MANIFEST, bronze._latest = old


def test_quality_flags_catch_missing_duplicate_and_null_intervals():
    days = [date(2026, 11, 10), date(2026, 11, 11)]
    full = pd.DataFrame([(d, b) for d in days for b in range(1, 97)], columns=["delivery_date", "block"])
    full = full.assign(mcp_rs_mwh=5000.0, source_file_id="f")
    at = lambda df, d, b: (df["delivery_date"] == d) & (df["block"] == b)  # noqa: E731
    dup = full[at(full, days[1], 20)].assign(mcp_rs_mwh=5001.0)  # same block twice, different prices
    df = pd.concat([full[~at(full, days[0], 10)], dup], ignore_index=True)  # block 10 of day 1 missing
    df.loc[at(df, days[1], 30), "mcp_rs_mwh"] = np.nan
    old = iex.iex_days
    iex.iex_days = lambda with_lookback=True: days  # the expected grid comes from config, not from the data
    try:
        out = iex._completeness(df, lambda d: "national", ["mcp_rs_mwh"], ["national", "area_price.S2"])
    finally:
        iex.iex_days = old
    f = pd.concat([x for x in out if len(x)], ignore_index=True)
    nat = f[f["series"] == "national"]
    assert set(zip(nat["issue"], nat["delivery_date"], nat["block"], strict=True)) == {
        ("missing_interval", days[0], 10),
        ("duplicate_interval", days[1], 20),
        ("missing_value", days[1], 30),
    }
    assert (nat.loc[nat["issue"] == "duplicate_interval", "detail"] == "conflicting values").sum() == 2
    absent = f[f["series"] == "area_price.S2"]  # a series with no rows at all: every interval is missing
    assert len(absent) == 2 * 96 and set(absent["issue"]) == {"missing_interval"}


def test_relative_humidity():
    assert abs(weather.rh_from_dewpoint(25.0, 25.0) - 100) < 1e-9
    assert abs(weather.rh_from_dewpoint(30.0, 20.0) - 55.08) < 0.05


def test_bilinear_lookup_is_exact_for_a_plane():
    lats, lons = np.arange(12.5, 14.01, 0.25), np.arange(79.5, 81.01, 0.25)
    la, lo = np.meshgrid(lats, lons, indexing="ij")
    cell = pd.DataFrame(
        {
            "lat": la.ravel(),
            "lon": lo.ravel(),
            "source": "era5",
            "valid_time_utc": pd.Timestamp("2026-11-14 09:00", tz="UTC"),
        }
    )
    for c in weather.VALUE_COLS[:5]:
        cell[c] = 2 * cell["lat"] + 3 * cell["lon"]
    static = cell[["lat", "lon"]].assign(lsm=1.0)
    out = weather.lookup(cell, static, 13.0827, 80.2707, "2026-11-14T09:00Z")
    assert abs(out.loc["bilinear", "t2m_c"] - (2 * 13.0827 + 3 * 80.2707)) < 1e-9


def test_cell_weights_overlap_land_fraction_and_state_sum():
    # District = the box of cell (10.0, 10.0) plus the left half of cell (10.0, 10.25).
    poly = box(9.875, 9.875, 10.25, 10.125)
    reg = gpd.GeoDataFrame(
        {"region_level": ["district"], "region_id": ["d1"], "state_code": ["s"], "geometry": [poly]}, crs="EPSG:4326"
    )
    static = pd.DataFrame({"lat": [10.0, 10.0], "lon": [10.0, 10.25], "lsm": [1.0, 0.5], "elevation_m": [0.0, 0.0]})
    w = boundaries.cell_weights(reg, static).set_index(["region_level", "lon"])
    full, half = w.loc[("district", 10.0)], w.loc[("district", 10.25)]
    assert abs(half["overlap_km2"] / full["overlap_km2"] - 0.5) < 1e-3
    assert abs(half["weight"] - half["overlap_km2"] * 0.5) < 1e-9 and bool(full["centre_inside"])
    assert not bool(half["centre_inside"])  # the half cell's centre is outside: it still contributes
    assert abs(w.xs("state")["weight"].sum() - w.xs("district")["weight"].sum()) < 1e-9


def test_point_in_time_run_selection():
    t = lambda s: pd.Timestamp(s, tz="UTC")  # noqa: E731
    runs = pd.DataFrame(
        {
            "run_init_utc": [t("2026-11-09 18:00"), t("2026-11-10 00:00"), t("2026-11-10 06:00")],
            "available_at_utc": [t("2026-11-09 22:00"), t("2026-11-10 04:05"), t("2026-11-10 09:30")],
            "complete": [True, True, True],
        }
    )
    decision = t("2026-11-10 04:30")  # 10:00 IST
    assert gold.select_run(runs, decision)["run_init_utc"] == t("2026-11-10 00:00")
    late = runs.assign(available_at_utc=[t("2026-11-09 22:00"), t("2026-11-10 04:45"), t("2026-11-10 09:30")])
    assert gold.select_run(late, decision)["run_init_utc"] == t("2026-11-09 18:00")  # 00Z late -> fall back


def test_lag_publication_times_catch_leakage():
    from gridlake.config import decision_time_utc, results_published_utc

    days = [date(2026, 11, 10), date(2026, 11, 11)]
    n = pd.DataFrame(
        {
            "delivery_date": days,
            "block": [1, 1],
            "mcp_rs_mwh": [100.0, 200.0],
            "available_at_utc": [pd.Timestamp(results_published_utc(d)) for d in days],
        }
    )
    n = n.set_index(["delivery_date", "block"])
    dates, blocks = pd.Series([date(2026, 11, 11)]), pd.Series([1])
    decision = pd.Timestamp(decision_time_utc(date(2026, 11, 11)))
    value, pub = gold.lagged(n, dates, blocks, 1, "mcp_rs_mwh")
    assert value[0] == 100.0 and pd.Timestamp(pub[0]) <= decision
    value, pub = gold.lagged(n, dates, blocks, 0, "mcp_rs_mwh")  # same-day "lag" = the target itself
    assert value[0] == 200.0 and pd.Timestamp(pub[0]) > decision  # so the Gold leakage check would fail


def test_interpolation_to_block_midpoints():
    hours = pd.Series(pd.date_range("2026-11-10 18:00", periods=3, freq="h", tz="UTC"))
    vals = pd.Series([10.0, 20.0, 40.0])
    at = pd.DatetimeIndex([pd.Timestamp("2026-11-10 18:30", tz="UTC"), pd.Timestamp("2026-11-10 19:15", tz="UTC")])
    assert np.allclose(gold.interpolate(hours, vals, at), [15.0, 25.0])
    try:
        gold.interpolate(hours, vals, pd.DatetimeIndex([pd.Timestamp("2026-11-10 21:00", tz="UTC")]))
        raise AssertionError("extrapolation must fail")
    except ValueError:
        pass


def test_gold_validation_blocks_a_bad_build():
    g = pd.read_parquet(Path(__file__).parents[1] / "data/gold/mcp_gold.parquet")
    assert all(ok for _, ok, _ in gold.validate(g))
    leaky = g.copy()
    leaky.loc[0, "feature_available_at_max_utc"] = leaky.loc[0, "decision_time_utc"] + pd.Timedelta(minutes=1)
    short = g.drop(index=0)
    for bad in (leaky, short):
        assert not all(ok for _, ok, _ in gold.validate(bad))  # pipeline.gold_build would not promote it


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
