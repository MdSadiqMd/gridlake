"""IEX Day-Ahead Market: fetch to Bronze, parse to Silver, flag data-quality issues.

Sources (the JSON API behind iexindia.com market-data pages; undocumented, so every response is kept):
  dam/market-snapshot  interval=ONE_FOURTH_HOUR  national MCP, MCV, bids, FSV, congestion flag per block
  dam/market-snapshot  interval=ONE_HOUR         same, hourly in MWh: proves quarter-hour volumes are MW
  dam/area-price                                 clearing price of each of the 13 bid areas
  dam/area-volume      volumeType=BOTH           cleared buy and sell volume (MW) of each bid area
  /market-data/day-ahead-market/bid-areas        official bid area -> states table (HTML)

Publication time (``available_at_utc``): MCP, MCV, bids and congestion come out of the D-1 auction, public by
13:00 IST on D-1. MCP/MCV are the first (unconstrained) matching; FSV and the area tables are the final
results after market splitting (see docs/market.md). IEX uploads real-time curtailment at T+2 and a backfill
cannot tell whether a value was revised, so FSV and area tables count as known only from D+3 00:00 IST.
"""

import html
import json
import re
import time
from datetime import date, datetime, timedelta

import pandas as pd

from arborum import bronze
from arborum.config import (
    BID_AREAS,
    BLOCKS_PER_DAY,
    DAM_PRICE_CAP,
    IEX_API,
    IEX_BID_AREAS_PAGE,
    IEX_DAM_PRODUCT_PAGE,
    IEX_DAM_TIMELINE_IMAGE,
    IEX_SNAPSHOT_PAGE,
    IST,
    SILVER,
    UTC,
    WEATHER_START,
    iex_days,
    results_published_utc,
)

ENDPOINTS = {
    "dam_snapshot_15min": ("market-snapshot", {"interval": "ONE_FOURTH_HOUR"}),
    "dam_snapshot_hourly": ("market-snapshot", {"interval": "ONE_HOUR"}),
    "dam_area_price": ("area-price", {"interval": "ONE_FOURTH_HOUR", "bidArea": ",".join(BID_AREAS)}),
    "dam_area_volume": (
        "area-volume",
        {"interval": "ONE_FOURTH_HOUR", "bidArea": ",".join(BID_AREAS), "volumeType": "BOTH"},
    ),
}
AREA_PRICE_COLS = [a.lower() for a in BID_AREAS]
AREA_VOLUME_COLS = [f"{a.lower()}{side}" for a in BID_AREAS for side in ("Buy", "Sell")]
FSV_GAP_MIN_MW = 1.0  # MCV vs FSV gaps below this are rounding in the published 2-decimal figures


def fetch(days: list[date] | None = None, refresh: bool = False) -> None:
    """One request per delivery day and endpoint (mirrors a daily pipeline; revisions stay per day)."""
    s = bronze.session()
    # Reference pages: the bid-area table, and the DAM page + timeline diagram behind config.DECISION_TIME_IST.
    for key, url, ext in (
        ("iex/bid_areas_page", IEX_BID_AREAS_PAGE, "html"),
        ("iex/dam_product_page", IEX_DAM_PRODUCT_PAGE, "html"),
        ("iex/dam_timeline_diagram", IEX_DAM_TIMELINE_IMAGE, "png"),
        (f"iex/dam_snapshot_page/{WEATHER_START}", IEX_SNAPSHOT_PAGE.format(d=WEATHER_START), "html"),
    ):
        if refresh or bronze.latest(key) is None:
            r = s.get(url, timeout=60)
            r.raise_for_status()
            bronze.store(key, r.content, url=r.url, ext=ext, http_status=r.status_code)
    for d in days or iex_days():
        for name, (path, params) in ENDPOINTS.items():
            key = f"iex/{name}/{d.isoformat()}"
            if not refresh and bronze.latest(key) is not None:
                continue
            q = {**params, "fromDate": f"{d:%d-%m-%Y}", "toDate": f"{d:%d-%m-%Y}"}
            r = s.get(f"{IEX_API}/{path}", params=q, timeout=60)
            r.raise_for_status()
            body = r.json()
            ok = body.get("statusCode") == 200 and bool(body.get("data"))
            bronze.store(key, r.content, url=r.url, ext="json", valid=ok, http_status=r.status_code, params=q)
            if not ok:
                raise RuntimeError(f"IEX {key}: unexpected payload {str(body)[:200]} (kept in Bronze as invalid)")
            time.sleep(0.3)  # be polite to a public website


def snapshot_page_records(rec) -> pd.DataFrame:
    """Rows embedded in the server-rendered Market Snapshot page (a Next.js payload with escaped JSON)."""
    page = bronze.read(rec).decode().replace('\\"', '"')
    start = page.index('"reportData":{"records":[') + len('"reportData":{"records":')
    rows, _ = json.JSONDecoder().raw_decode(page[start:])
    return _national_one(rows)


def block_of(hhmm: str) -> int:
    """'HH:MM' start time of a 15-minute block -> block number 1..96."""
    h, m = map(int, hhmm.split(":"))
    if m % 15 or not 0 <= h <= 23:
        raise ValueError(f"not a 15-minute block start: {hhmm}")
    return h * 4 + m // 15 + 1


def interval_start_ist(delivery_date: pd.Series, block: pd.Series) -> pd.Series:
    return pd.to_datetime(delivery_date).dt.tz_localize(IST) + pd.to_timedelta((block - 1) * 15, unit="min")


def _require_columns(df: pd.DataFrame, expected: list[str], what: str) -> None:
    if set(df.columns) != set(expected):
        raise ValueError(f"{what}: columns changed: got {sorted(df.columns)}")


def _national_one(rows: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    _require_columns(
        df,
        ["date", "period", "purchase_bid", "sell_bid", "mcv", "final_scheduled_volume", "mcp", "congestion"],
        "market-snapshot",
    )
    start, end = df["period"].str.split(" - ", expand=True).T.values
    out = pd.DataFrame(
        {
            "delivery_date": pd.to_datetime(df["date"], format="%d-%m-%Y").dt.date,
            "block": pd.Series(start).map(block_of),
            "period_label": df["period"],
            "purchase_bid_mw": pd.to_numeric(df["purchase_bid"], errors="coerce"),
            "sell_bid_mw": pd.to_numeric(df["sell_bid"], errors="coerce"),
            "mcv_mw": pd.to_numeric(df["mcv"], errors="coerce"),
            "fsv_mw": pd.to_numeric(df["final_scheduled_volume"], errors="coerce"),
            "mcp_rs_mwh": pd.to_numeric(df["mcp"], errors="coerce"),
            "congestion": df["congestion"].map({"YES": True, "NO": False}),
        }
    )
    # The last block is labelled "23:45 - 24:00"; every label must span exactly 15 minutes.
    end_min = pd.Series(end).str.replace("24:00", "00:00").map(lambda s: int(s[:2]) * 60 + int(s[3:]))
    out["period_is_15min"] = ((end_min - (out["block"] - 1) * 15) % 1440) == 15
    return out


def _hourly_one(rows: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    _require_columns(
        df,
        ["date", "hour", "purchase_bid", "sell_bid", "mcv", "final_scheduled_volume", "mcp", "weighted_mcp"],
        "market-snapshot hourly",
    )
    return pd.DataFrame(
        {
            "delivery_date": pd.to_datetime(df["date"], format="%d-%m-%Y").dt.date,
            "hour": df["hour"].astype(int),
            "mcv_mwh": pd.to_numeric(df["mcv"], errors="coerce"),
            "fsv_mwh": pd.to_numeric(df["final_scheduled_volume"], errors="coerce"),
            "mcp_rs_mwh": pd.to_numeric(df["mcp"], errors="coerce"),
            "weighted_mcp_rs_mwh": pd.to_numeric(df["weighted_mcp"], errors="coerce"),
        }
    )


def _area_price_one(rows: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    _require_columns(df, ["date", "timeperiod", *AREA_PRICE_COLS], "area-price")
    frames = [
        pd.DataFrame(
            {
                "delivery_date": pd.to_datetime(df["date"], format="%d-%m-%Y").dt.date,
                "block": df["timeperiod"].map(block_of),
                "bid_area": col.upper(),
                "price_rs_mwh": pd.to_numeric(df[col], errors="coerce"),
            }
        )
        for col in AREA_PRICE_COLS
    ]
    return pd.concat(frames, ignore_index=True)


def _area_volume_one(rows: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    _require_columns(df, ["date", "period", *AREA_VOLUME_COLS], "area-volume")
    frames = [
        pd.DataFrame(
            {
                "delivery_date": pd.to_datetime(df["date"], format="%Y-%m-%d").dt.date,  # this endpoint uses ISO dates
                "block": df["period"].map(block_of),
                "bid_area": area,
                "buy_mw": pd.to_numeric(df[f"{area.lower()}Buy"], errors="coerce"),
                "sell_mw": pd.to_numeric(df[f"{area.lower()}Sell"], errors="coerce"),
            }
        )
        for area in BID_AREAS
    ]
    return pd.concat(frames, ignore_index=True)


def _revisable_from(day: date) -> datetime:
    """Conservative publication time of values a T+2 real-time-curtailment upload could still change."""
    return datetime.combine(day + timedelta(days=3), datetime.min.time(), IST).astimezone(UTC)


def _parse_versions(prefix: str, parse_one, revisable: bool) -> pd.DataFrame:
    frames = []
    for _, rec in bronze.versions(prefix).iterrows():
        df = parse_one(json.loads(bronze.read(rec))["data"])
        day = date.fromisoformat(rec["logical_key"].rsplit("/", 1)[1])
        df["requested_date"] = day
        df["available_at_utc"] = pd.Timestamp(_revisable_from(day) if revisable else results_published_utc(day))
        df["source_file_id"] = rec["file_id"]
        df["logical_key"] = rec["logical_key"]
        df["retrieved_at_utc"] = rec["retrieved_at_utc"]
        frames.append(df)
    return pd.concat(frames, ignore_index=True)


def bid_areas() -> pd.DataFrame:
    rec = bronze.latest("iex/bid_areas_page")
    page = bronze.read(rec).decode()
    rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, flags=re.S):
        cells = [html.unescape(re.sub(r"<[^>]+>", "", c)).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(cells) == 4 and cells[1] in BID_AREAS:
            rows.append({"bid_area": cells[1], "region": cells[2], "states": cells[3]})
    df = pd.DataFrame(rows).drop_duplicates("bid_area")
    if sorted(df["bid_area"]) != sorted(BID_AREAS):
        raise RuntimeError(f"bid-area table incomplete: {sorted(df['bid_area'])}")
    df["source_file_id"] = rec["file_id"]
    df["retrieved_at_utc"] = pd.Timestamp(rec["retrieved_at_utc"])
    return df.sort_values("bid_area").reset_index(drop=True)


def build_silver() -> dict[str, pd.DataFrame]:
    nat = _parse_versions("iex/dam_snapshot_15min/", _national_one, revisable=False)
    # FSV is the only snapshot column from the final (post-splitting) results; it gets its own availability time.
    nat["fsv_available_at_utc"] = [pd.Timestamp(_revisable_from(d)) for d in nat["requested_date"]]
    nat["mcv_mwh"] = nat["mcv_mw"] * 0.25  # 15-minute block: MWh = average MW x 0.25 h
    nat["fsv_mwh"] = nat["fsv_mw"] * 0.25
    tables = {
        "iex_dam_national": nat,
        "iex_dam_hourly": _parse_versions("iex/dam_snapshot_hourly/", _hourly_one, revisable=True),
        "iex_dam_area_price": _parse_versions("iex/dam_area_price/", _area_price_one, revisable=True),
        "iex_dam_area_volume": _parse_versions("iex/dam_area_volume/", _area_volume_one, revisable=True),
        "iex_bid_areas": bid_areas(),
    }
    for name in ("iex_dam_national", "iex_dam_area_price", "iex_dam_area_volume"):
        t = tables[name]
        t["interval_start_ist"] = interval_start_ist(t["delivery_date"], t["block"])
        t["interval_start_utc"] = t["interval_start_ist"].dt.tz_convert("UTC")
    tables["iex_quality_flags"] = quality_flags(tables)
    SILVER.mkdir(parents=True, exist_ok=True)
    for name, t in tables.items():
        t.to_parquet(SILVER / f"{name}.parquet", index=False)
    return tables


FLAG_COLS = ["series", "field", "delivery_date", "block", "issue", "severity", "detail", "source_file_id"]


def _flags(frame: pd.DataFrame, series, field: str, issue: str, severity: str, detail) -> pd.DataFrame:
    """Vectorised flag rows; ``series`` and ``detail`` may be scalars or Series aligned with ``frame``."""
    out = pd.DataFrame(
        {
            "series": series,
            "field": field,
            "delivery_date": frame["delivery_date"],
            "block": frame.get("block"),
            "issue": issue,
            "severity": severity,
            "detail": detail,
            "source_file_id": frame.get("source_file_id"),
        },
        index=frame.index,
    )
    return out[FLAG_COLS]


def _completeness(df: pd.DataFrame, series_of, value_cols: list[str], expected_series: list[str]) -> list:
    """Missing intervals, duplicate intervals and missing values for every series in one Silver table.

    ``series_of(df)`` names the series of each row (``national`` or ``area_price.A1`` ...). The expected
    grid is built from config, not from the data, so a series or day that vanishes entirely is still flagged.
    """
    df = df.assign(series=series_of(df))
    keys = ["series", "delivery_date", "block"]
    expected = pd.MultiIndex.from_product(
        [expected_series, iex_days(), range(1, BLOCKS_PER_DAY + 1)], names=keys
    ).to_frame(index=False)
    present = df[keys].drop_duplicates()
    gap = expected.merge(present, how="left", indicator=True)
    gap = gap[gap["_merge"] == "left_only"]
    extra = df.merge(expected, how="left", indicator=True)
    extra = extra[extra["_merge"] == "left_only"]
    dup = df[df.duplicated(keys, keep=False)]
    conflicting = dup.groupby(keys)[value_cols].transform("nunique").max(axis=1) > 1
    out = [
        _flags(gap, gap["series"], "*", "missing_interval", "error", "no row for this block"),
        _flags(extra, extra["series"], "*", "unexpected_interval", "warn", "block outside the requested window"),
        _flags(
            dup,
            dup["series"],
            "*",
            "duplicate_interval",
            "error",
            conflicting.map({True: "conflicting values", False: "identical values"}),
        ),
    ]
    for c in value_cols:
        nulls = df[df[c].isna()]
        out.append(_flags(nulls, nulls["series"], c, "missing_value", "error", "null or non-numeric"))
    return out


def quality_flags(t: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Flags on the latest version of every file.

    Severity: error = incomplete or impossible data; warn = suspicious; info = real market behaviour worth
    knowing (final results differing from the first matching, price cap) that does not make the value wrong.
    """
    nat, ap, av, hr = (
        bronze.as_of(t[k]) for k in ("iex_dam_national", "iex_dam_area_price", "iex_dam_area_volume", "iex_dam_hourly")
    )
    area_series = lambda prefix: [f"{prefix}.{a}" for a in BID_AREAS]  # noqa: E731
    out = [
        *_completeness(
            nat,
            lambda d: "national",
            ["purchase_bid_mw", "sell_bid_mw", "mcv_mw", "fsv_mw", "mcp_rs_mwh", "congestion"],
            ["national"],
        ),
        *_completeness(ap, lambda d: "area_price." + d["bid_area"], ["price_rs_mwh"], area_series("area_price")),
        *_completeness(av, lambda d: "area_volume." + d["bid_area"], ["buy_mw", "sell_mw"], area_series("area_volume")),
    ]
    for df, series in ((nat, "national"), (ap, "area_price." + ap["bid_area"]), (av, "area_volume." + av["bid_area"])):
        bad = df[df["delivery_date"] != df["requested_date"]]
        out.append(
            _flags(
                bad,
                series if isinstance(series, str) else series[bad.index],
                "delivery_date",
                "date_mismatch",
                "error",
                "record date differs from the requested delivery date",
            )
        )

    out.append(
        _flags(
            nat[~nat["period_is_15min"]], "national", "period_label", "bad_period_label", "error", nat["period_label"]
        )
    )
    bad = nat[(nat["mcp_rs_mwh"] < 0) | (nat["mcp_rs_mwh"] > DAM_PRICE_CAP)]
    out.append(_flags(bad, "national", "mcp_rs_mwh", "out_of_range", "error", "mcp=" + bad["mcp_rs_mwh"].astype(str)))
    bad = ap[(ap["price_rs_mwh"] < 0) | (ap["price_rs_mwh"] > DAM_PRICE_CAP)]
    out.append(
        _flags(
            bad,
            "area_price." + bad["bid_area"],
            "price_rs_mwh",
            "out_of_range",
            "error",
            "price=" + bad["price_rs_mwh"].astype(str),
        )
    )
    vol = ["purchase_bid_mw", "sell_bid_mw", "mcv_mw", "fsv_mw"]
    bad = nat[(nat[vol] < 0).any(axis=1)]
    out.append(_flags(bad, "national", "volumes", "negative_volume", "error", "a volume is negative"))
    bad = av[(av[["buy_mw", "sell_mw"]] < 0).any(axis=1)]
    out.append(_flags(bad, "area_volume." + bad["bid_area"], "volumes", "negative_volume", "error", "negative"))
    bad = nat[nat["mcv_mw"] > nat[["purchase_bid_mw", "sell_bid_mw"]].min(axis=1) + 0.01]
    out.append(
        _flags(
            bad,
            "national",
            "mcv_mw",
            "mcv_exceeds_bids",
            "error",
            "mcv="
            + bad["mcv_mw"].astype(str)
            + " min(bid,sell)="
            + bad[["purchase_bid_mw", "sell_bid_mw"]].min(axis=1).astype(str),
        )
    )
    gap = (nat["fsv_mw"] - nat["mcv_mw"]).round(2)
    for issue, sel in (("fsv_below_mcv", gap <= -FSV_GAP_MIN_MW), ("fsv_above_mcv", gap >= FSV_GAP_MIN_MW)):
        out.append(_flags(nat[sel], "national", "fsv_mw", issue, "info", "fsv-mcv=" + gap[sel].astype(str)))
    out.append(
        _flags(
            nat[nat["mcp_rs_mwh"] >= DAM_PRICE_CAP],
            "national",
            "mcp_rs_mwh",
            "at_price_cap",
            "info",
            "MCP at the Rs 10,000/MWh cap: the true clearing price is censored",
        )
    )

    spread = ap.groupby(["delivery_date", "block"])["price_rs_mwh"].agg(["min", "max"]).reset_index()
    j = nat.merge(spread, on=["delivery_date", "block"], how="left")
    uniform = (j["max"] - j["min"]) < 0.005
    bad = j[j["congestion"] != ~uniform]
    out.append(
        _flags(
            bad,
            "national",
            "congestion",
            "congestion_flag_inconsistent",
            "warn",
            "area price spread=" + (bad["max"] - bad["min"]).round(2).astype(str),
        )
    )
    bad = j[uniform & ((j["mcp_rs_mwh"] - j["min"]).abs() > 0.005)]
    out.append(
        _flags(
            bad,
            "national",
            "mcp_rs_mwh",
            "mcp_differs_from_uniform_area_price",
            "info",
            "mcp=" + bad["mcp_rs_mwh"].astype(str) + " all-area price=" + bad["min"].astype(str),
        )
    )

    tot = av.groupby(["delivery_date", "block"])[["buy_mw", "sell_mw"]].sum().reset_index()
    k = nat.merge(tot, on=["delivery_date", "block"], how="left")
    bad = k[(k["buy_mw"] - k["sell_mw"]).abs() > 0.5]
    out.append(
        _flags(
            bad,
            "area_volume",
            "buy_mw",
            "area_buy_sell_imbalance",
            "warn",
            "buy=" + bad["buy_mw"].round(2).astype(str) + " sell=" + bad["sell_mw"].round(2).astype(str),
        )
    )
    bad = k[(k["buy_mw"] - k["mcv_mw"]).abs() > 0.5]
    out.append(
        _flags(
            bad,
            "area_volume",
            "buy_mw",
            "area_total_differs_from_mcv",
            "info",
            "area total="
            + bad["buy_mw"].round(2).astype(str)
            + " mcv="
            + bad["mcv_mw"].astype(str)
            + " equals_fsv="
            + ((bad["buy_mw"] - bad["fsv_mw"]).abs() <= 0.5).astype(str),
        )
    )

    q = nat.assign(hour=(nat["block"] - 1) // 4 + 1)
    agg = (
        q.groupby(["delivery_date", "hour"])
        .agg(mcv_q=("mcv_mw", "sum"), mcp_q=("mcp_rs_mwh", "mean"), n=("block", "size"))
        .reset_index()
    )
    h = hr.merge(agg, on=["delivery_date", "hour"], how="outer", indicator=True)
    h["block"] = (h["hour"] - 1) * 4 + 1  # flags are keyed by block: use the hour's first block
    bad = h[
        (h["_merge"] != "both")
        | (h["n"] != 4)
        | ((h["mcv_mwh"] - h["mcv_q"] * 0.25).abs() > 0.05)
        | ((h["mcp_rs_mwh"] - h["mcp_q"]).abs() > 0.05)
    ]
    out.append(
        _flags(
            bad,
            "national",
            "hourly_unit_check",
            "hourly_disagrees_with_quarter_hours",
            "error",
            "hour="
            + bad["hour"].astype(str)
            + " hourly mcv="
            + bad["mcv_mwh"].astype(str)
            + " sum(q MW)*0.25="
            + (bad["mcv_q"] * 0.25).round(2).astype(str),
        )
    )
    flags = (
        pd.concat([f for f in out if len(f)], ignore_index=True)
        if any(len(f) for f in out)
        else pd.DataFrame(columns=FLAG_COLS)
    )
    flags["block"] = flags["block"].astype("Int64")
    flags.attrs["hourly_rows_compared"] = int((h["_merge"] == "both").sum())
    return flags


def quality_report(t: dict[str, pd.DataFrame]) -> str:
    """Markdown summary of Part A completeness, written to docs/reports."""
    flags = t["iex_quality_flags"]
    window = set(iex_days(with_lookback=False))
    f = flags[flags["delivery_date"].isin(window)]
    nat = bronze.as_of(t["iex_dam_national"])
    nat = nat[nat["delivery_date"].isin(window)]
    hourly = bronze.as_of(t["iex_dam_hourly"])
    lines = [
        "# Part A data-quality report (generated by `arborum silver`)",
        "",
        f"Window: {min(window)} to {max(window)} ({len(window)} delivery days); national series and 13 bid areas.",
        f"Expected intervals per series: {len(window) * BLOCKS_PER_DAY:,}. National rows in the latest files:"
        f" {len(nat):,} ({nat[['delivery_date', 'block']].drop_duplicates().shape[0]:,} distinct intervals).",
        "",
        "## Completeness per series (90-day window)",
        "",
        "| series | missing intervals | duplicate interval rows | missing values |",
        "|---|---|---|---|",
    ]
    series = ["national"] + [f"area_price.{a}" for a in BID_AREAS] + [f"area_volume.{a}" for a in BID_AREAS]
    for s in series:
        g = f[f["series"] == s]
        lines.append(
            f"| {s} | {(g['issue'] == 'missing_interval').sum()} | "
            f"{(g['issue'] == 'duplicate_interval').sum()} | {(g['issue'] == 'missing_value').sum()} |"
        )
    lines += [
        "",
        "## All flags by issue (90-day window)",
        "",
        "| issue | severity | rows | days affected |",
        "|---|---|---|---|",
    ]
    for (issue, sev), g in f.groupby(["issue", "severity"]):
        lines.append(f"| {issue} | {sev} | {len(g)} | {g['delivery_date'].nunique()} |")
    ap = bronze.as_of(t["iex_dam_area_price"])
    spread = ap.groupby(["delivery_date", "block"])["price_rs_mwh"].agg(["min", "max"]).reset_index()
    cong = nat[nat["congestion"]].merge(spread, on=["delivery_date", "block"])
    inside = cong["mcp_rs_mwh"].between(cong["min"] - 0.005, cong["max"] + 0.005)
    fsv_days = set(nat.loc[(nat["fsv_mw"] - nat["mcv_mw"]).abs().round(2) >= FSV_GAP_MIN_MW, "delivery_date"])
    cong_days = set(cong["delivery_date"])
    lines += [
        "",
        "## Market splitting (90-day window)",
        "",
        f"- Congested blocks: {len(cong):,} of {len(nat):,}, on {len(cong_days)} days.",
        f"- MCP lies inside the range of the 13 area prices in {int(inside.sum()):,} of {len(cong):,} congested blocks"
        f" ({inside.mean():.1%}).",
        f"- Days where FSV differs from MCV by >= {FSV_GAP_MIN_MW:g} MW: {len(fsv_days)}; the same days as the"
        f" congestion days: {fsv_days == cong_days}.",
        "",
        "## Unit check",
        "",
        f"Hourly snapshot rows matched to their four quarter-hour blocks: {flags.attrs.get('hourly_rows_compared', 0):,}"
        f" of {len(hourly):,}. Hourly MCV (MWh) must equal the sum of the four quarter-hour MCV values (MW) x 0.25 h,"
        " and hourly MCP the mean of the four quarter-hour MCPs; any failure appears above as"
        " `hourly_disagrees_with_quarter_hours`.",
    ]
    return "\n".join(lines) + "\n"
