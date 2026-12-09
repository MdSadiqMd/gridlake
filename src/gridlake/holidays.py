"""Central-government gazetted holidays: known a year ahead, so a valid forecasting feature.

DoPT (OM 12/2/2023-JCA, 3 July 2025) fixes a core all-India list; regional committees (CGEWCC) add or
choose a few more. Bronze keeps two published regional lists (Chennai, Uttarakhand). A date counts as an
all-India holiday when it appears in both; the dates below were transcribed by hand from those PDFs.
"""

from datetime import date

import pandas as pd

from gridlake import bronze

SOURCES = {
    "holidays/cgewcc_chennai_2026": "https://cag.gov.in/uploads/media/closed-holidays-2026-069d8a7adbcbbf0-13268503.pdf",
    "holidays/cgewcc_uttarakhand_2026": "https://dfe.gov.in/uploads/documents/list-of-gazetted-holidays-2026.pdf",
}
# Gazetted holidays inside the IEX window listed in BOTH regional PDFs (all-India core list).
# Id-e-Milad's date is provisional in the DoPT order (para 5.2: may follow the state's moon-sighting notice).
ALL_INDIA_2026 = {
    date(2026, 8, 26): "Milad-un-Nabi / Id-e-Milad",
    date(2026, 10, 2): "Mahatma Gandhi's Birthday",
    date(2026, 10, 20): "Dussehra",
    date(2026, 11, 8): "Diwali (Deepavali)",
}
# In only one list (regional choice), kept for reference, not used as the national flag.
REGIONAL_ONLY_2026 = {
    date(2026, 9, 4): "Janmashtami (Uttarakhand list)",
    date(2026, 9, 14): "Ganesh Chaturthi (Chennai list)",
    date(2026, 10, 19): "Additional Dussehra / Maha Ashtami (Chennai list)",
}


def fetch(refresh: bool = False) -> None:
    s = bronze.session()
    for key, url in SOURCES.items():
        if refresh or bronze.latest(key) is None:
            r = s.get(url, timeout=60)
            r.raise_for_status()
            if not r.content.startswith(b"%PDF"):
                raise RuntimeError(f"{url} did not return a PDF")
            bronze.store(key, r.content, url=url, ext="pdf", http_status=r.status_code)


def table() -> pd.DataFrame:
    files = ";".join(bronze.latest(k)["file_id"] for k in SOURCES)
    rows = [{"date": d, "name": n, "scope": "all_india"} for d, n in ALL_INDIA_2026.items()]
    rows += [{"date": d, "name": n, "scope": "regional_only"} for d, n in REGIONAL_ONLY_2026.items()]
    return pd.DataFrame(rows).assign(source_file_ids=files).sort_values("date").reset_index(drop=True)
