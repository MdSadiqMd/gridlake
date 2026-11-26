"""Every fixed choice of the lake: windows, regions, sources, paths. Change dates here only."""

from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")  # UTC+05:30, no daylight saving
UTC = ZoneInfo("UTC")

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"
BRONZE = DATA / "bronze"
SILVER = DATA / "silver"
GOLD = DATA / "gold"
REPORTS = ROOT / "docs" / "reports"

# 90 consecutive IEX delivery days (IST calendar days). Chosen as a recent 90 days whose
# T+2 real-time-curtailment uploads were already out when the lake was first built.
IEX_START = date(2026, 8, 24)
IEX_END = date(2026, 11, 21)
# Extra days before IEX_START so lag-1d/lag-7d features exist for the first Gold rows.
IEX_LOOKBACK_DAYS = 7
BLOCKS_PER_DAY = 96
DAM_PRICE_CAP = 10_000.0  # Rs/MWh (Rs 10/kWh)

# 7 consecutive delivery days with weather: the latest week fully covered by ERA5T on 2026-11-26.
WEATHER_START = date(2026, 11, 11)
WEATHER_END = date(2026, 11, 17)

# DAM timeline (IEX product page): bidding 10:00-11:00 IST on D-1, final results 12:15-13:00 IST.
DECISION_TIME_IST = time(10, 0)  # forecast for delivery day D must be ready at D-1 10:00 IST
RESULTS_PUBLISHED_IST = time(13, 0)  # results of the D-1 auction are public by 13:00 IST on D-1

BID_AREAS = ["A1", "A2", "E1", "E2", "N1", "N2", "N3", "S1", "S2", "S3", "W1", "W2", "W3"]

# code -> (geoBoundaries ADM1 name, IEX bid area that contains the state, why it was chosen)
STATES = {
    "tn": ("Tamil Nadu", "S2", "major coastal city (Chennai); large wind fleet"),
    "sk": ("Sikkim", "E1", "small and hilly; districts smaller than a grid cell"),
    "rj": ("Rajasthan", "N2", "largest solar and wind state; large interior area"),
}

# Hourly fields kept from both weather sources (names follow ERA5 short names).
WEATHER_VARS = ["t2m", "d2m", "u10", "v10", "u100", "v100"]

GFS_BUCKET = "https://noaa-gfs-bdp-pds.s3.amazonaws.com"
# GFS .idx field signature -> our variable name. RH is GFS's own 2 m humidity, kept for comparison.
GFS_FIELDS = {
    ":TMP:2 m above ground:": "t2m",
    ":DPT:2 m above ground:": "d2m",
    ":RH:2 m above ground:": "rh2m_native",
    ":UGRD:10 m above ground:": "u10",
    ":VGRD:10 m above ground:": "v10",
    ":UGRD:100 m above ground:": "u100",
    ":VGRD:100 m above ground:": "v100",
}
# Runs kept per delivery day D, as hours before D 00:00 UTC: 18Z D-2, 00Z D-1, 06Z D-1.
# 06Z D-1 is published ~15:00 IST, after bidding closes, so point-in-time selection must reject it.
GFS_RUN_OFFSETS_H = [30, 24, 18]

ARCO_ERA5 = "https://storage.googleapis.com/gcp-public-data-arco-era5/ar/full_37-1h-0p25deg-chunk-1.zarr-v3"
ERA5_VARS = {
    "2m_temperature": "t2m",
    "2m_dewpoint_temperature": "d2m",
    "10m_u_component_of_wind": "u10",
    "10m_v_component_of_wind": "v10",
    "100m_u_component_of_wind": "u100",
    "100m_v_component_of_wind": "v100",
}
ERA5_STATIC = {"land_sea_mask": "lsm", "geopotential_at_surface": "z_sfc"}

GEOBOUNDARIES_API = "https://www.geoboundaries.org/api/current/gbOpen/IND/{level}/"

IEX_API = "https://www.iexindia.com/api/v1/dam"
IEX_BID_AREAS_PAGE = "https://www.iexindia.com/market-data/day-ahead-market/bid-areas"
IEX_DAM_PRODUCT_PAGE = "https://www.iexindia.com/products/day-ahead-market"
# The public "Market Snapshot" page the assignment links to; one day is kept to prove the API returns the same numbers.
IEX_SNAPSHOT_PAGE = (
    "https://www.iexindia.com/market-data/day-ahead-market/market-snapshot?interval=ONE_FOURTH_HOUR"
    "&dp=SELECT_RANGE&showGraph=false&fromDate={d:%d-%m-%Y}&toDate={d:%d-%m-%Y}"
)
IEX_DAM_TIMELINE_IMAGE = "https://doc.iexindia.com/images/ccea7b56-b56d-4a25-87a9-98e79874b34c.png"

USER_AGENT = "arborum-data-lake/0.1"


def iex_days(with_lookback: bool = True) -> list[date]:
    start = IEX_START - timedelta(days=IEX_LOOKBACK_DAYS if with_lookback else 0)
    return [start + timedelta(days=i) for i in range((IEX_END - start).days + 1)]


def weather_days() -> list[date]:
    return [WEATHER_START + timedelta(days=i) for i in range((WEATHER_END - WEATHER_START).days + 1)]


def decision_time_utc(delivery_day: date) -> datetime:
    return datetime.combine(delivery_day - timedelta(days=1), DECISION_TIME_IST, IST).astimezone(UTC)


def results_published_utc(delivery_day: date) -> datetime:
    return datetime.combine(delivery_day - timedelta(days=1), RESULTS_PUBLISHED_IST, IST).astimezone(UTC)


def weather_valid_hours(delivery_day: date) -> list[datetime]:
    """UTC hours that bracket every 15-minute block midpoint of the IST delivery day.

    The IST day spans D-1 18:30 UTC .. D 18:30 UTC; block midpoints run 18:37:30 .. 18:22:30,
    so linear interpolation needs the hours D-1 18:00 .. D 19:00 UTC (26 hours).
    """
    first = datetime.combine(delivery_day - timedelta(days=1), time(18), UTC)
    return [first + timedelta(hours=h) for h in range(26)]
