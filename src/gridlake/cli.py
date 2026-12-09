"""Command line: `uv run gridlake <command>`. Every step is idempotent and safe to re-run.

fetch <source>   download into Bronze (skips objects already held unless --refresh)
silver           rebuild all Silver tables and reports from Bronze
gold             build Gold (optionally --as-of a past system time) into data/gold/builds/<id>
check            validate every layer, write docs/reports/checks.md, exit 1 on failure
trace            follow one Gold value back to its Bronze files
lookup           weather at a latitude/longitude and UTC hour
"""

import argparse
import fcntl
import sys
from datetime import date, timedelta

from gridlake.config import DATA


def _days(spec: str) -> list[date]:
    """'2026-11-20' or '2026-11-18:2026-11-21' (inclusive)."""
    a, _, b = spec.partition(":")
    start, end = date.fromisoformat(a), date.fromisoformat(b or a)
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def main() -> None:
    p = argparse.ArgumentParser(prog="gridlake", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch", help="download source files into Bronze")
    f.add_argument("source", choices=["iex", "era5", "gfs", "boundaries", "holidays", "all"])
    f.add_argument("--refresh", action="store_true", help="re-download even if a version exists (records revisions)")
    f.add_argument("--days", type=_days, help="IEX delivery days, e.g. 2026-11-18:2026-11-21 (default: config window)")
    sub.add_parser("silver", help="rebuild Silver tables and reports from Bronze")
    g = sub.add_parser("gold", help="build the Gold table")
    g.add_argument("--as-of", help="use only Bronze versions held at this UTC time (reproduce an old build)")
    sub.add_parser("check", help="validate all layers")
    t = sub.add_parser("trace", help="trace a Gold value to its sources")
    t.add_argument("date")
    t.add_argument("block", type=int)
    t.add_argument("column")
    lk = sub.add_parser("lookup", help="weather at a point")
    lk.add_argument("lat", type=float)
    lk.add_argument("lon", type=float)
    lk.add_argument("time", help="UTC hour, e.g. 2026-11-14T09:00Z")
    lk.add_argument("--source", choices=["era5", "gfs"], default="era5")
    lk.add_argument("--run", help="GFS run init (UTC), required with --source gfs")
    a = p.parse_args()
    if a.cmd == "lookup" and a.source == "gfs" and not a.run:
        p.error("--run is required with --source gfs (several runs predict the same hour)")

    # One pipeline process at a time: the manifest is append-only and Silver/Gold are rebuilt in place.
    DATA.mkdir(parents=True, exist_ok=True)
    lock = (DATA / ".lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("another gridlake run holds data/.lock; wait for it to finish") from None

    if a.cmd == "fetch":
        from gridlake import boundaries, era5, gfs, holidays, iex

        if a.source in ("iex", "all"):
            iex.fetch(days=a.days, refresh=a.refresh)
        if a.source in ("holidays", "all"):
            holidays.fetch(refresh=a.refresh)
        if a.source in ("boundaries", "all"):
            boundaries.fetch(refresh=a.refresh)
        if a.source in ("era5", "all"):
            era5.fetch(refresh=a.refresh)
        if a.source in ("gfs", "all"):
            gfs.fetch(refresh=a.refresh)
    elif a.cmd == "silver":
        from gridlake import pipeline

        pipeline.silver()
    elif a.cmd == "gold":
        from gridlake import pipeline

        print("gold build", pipeline.gold_build(a.as_of))
    elif a.cmd == "check":
        from gridlake import checks

        sys.exit(0 if checks.run() else 1)
    elif a.cmd == "trace":
        from gridlake import gold

        print(gold.trace(a.date, a.block, a.column))
    elif a.cmd == "lookup":
        import pandas as pd

        from gridlake import weather
        from gridlake.config import SILVER

        cell = pd.read_parquet(SILVER / "weather_cell_hourly.parquet")
        static = pd.read_parquet(SILVER / "grid_cells_static.parquet")
        print(
            weather.lookup(cell, static, a.lat, a.lon, pd.Timestamp(a.time), a.source, a.run)
            .astype(float)
            .round(2)
            .to_string()
        )


if __name__ == "__main__":
    main()
