"""Bronze layer: every source response saved byte-for-byte, never modified, plus an append-only manifest.

Layout: data/bronze/<logical_key>/<retrieved_utc>_<sha12>.<ext>
A logical key names one source object (e.g. ``iex/dam_snapshot/2026-11-10``). Fetching it again
appends a manifest line; new bytes become a new version file next to the old one, identical bytes
only record the check (``duplicate_of_previous``), or put an absent file back at its original path (``restored``).
"""

import hashlib
import json
import os
import threading
from datetime import datetime
from pathlib import Path

import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from gridlake.config import BRONZE, UTC, USER_AGENT

MANIFEST = BRONZE / "manifest.jsonl"
_lock = threading.Lock()
_latest: dict[str, dict] | None = None  # logical_key -> latest manifest record


def session() -> requests.Session:
    s = requests.Session()
    retry = Retry(total=6, backoff_factor=2, status_forcelist=[429, 500, 502, 503, 504], allowed_methods=["GET"])
    s.mount("https://", HTTPAdapter(max_retries=retry, pool_maxsize=16))
    s.headers["User-Agent"] = USER_AGENT
    return s


def _records() -> list[dict]:
    if not MANIFEST.exists():
        return []
    out = []
    for i, line in enumerate(MANIFEST.read_text().splitlines()):
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            # Only a crash during the final append can leave a partial line; its file is re-fetched next run.
            print(f"warning: skipping unreadable manifest line {i + 1}")
    return out


def _load_latest() -> dict[str, dict]:
    global _latest
    if _latest is None:
        _latest = {r["logical_key"]: r for r in _records() if r.get("valid", True)}
    return _latest


def _held(rec: dict | None) -> bool:
    """A manifest record counts only if its file is on disk (a fresh clone has the manifest, not the payloads)."""
    return rec is not None and (BRONZE / rec["path"]).exists()


def recorded(logical_key: str) -> dict | None:
    """Latest valid manifest record of a key, whether or not its file is on disk."""
    with _lock:
        return _load_latest().get(logical_key)


def latest(logical_key: str) -> dict | None:
    rec = recorded(logical_key)
    return rec if _held(rec) else None


def store(logical_key: str, content: bytes, *, url: str, ext: str, valid: bool = True, **meta) -> dict:
    """Save one received payload and append its manifest record. Thread-safe within one process.

    ``valid=False`` keeps a payload that failed validation (evidence) without making it the latest version.
    Bytes equal to the latest version are not a new version. If that version's file is absent (a fresh clone
    holds the manifest, not the bulky payloads), they are written back to its original path, so the version
    keeps its original retrieval time and every ``as_of`` selection made before still resolves to it.
    """
    sha = hashlib.sha256(content).hexdigest()
    retrieved = datetime.now(UTC)
    with _lock:
        prev = _load_latest().get(logical_key)
        duplicate = valid and prev is not None and prev["file_id"] == sha
        restored = duplicate and not _held(prev)
        if duplicate:
            path = Path(prev["path"])
        else:
            path = Path(logical_key) / f"{retrieved:%Y%m%dT%H%M%S%fZ}_{sha[:12]}.{ext}"
        if not duplicate or restored:
            target = BRONZE / path
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(target.suffix + ".part")
            with tmp.open("wb") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, target)  # atomic: a crash never leaves a half-written version
            target.chmod(0o444)
        rec = {
            "file_id": sha,
            "logical_key": logical_key,
            "path": str(path),
            "url": url,
            "retrieved_at_utc": retrieved.isoformat(),
            "bytes": len(content),
            "valid": valid,
            "duplicate_of_previous": duplicate,
            "restored": restored,
            **meta,
        }
        MANIFEST.parent.mkdir(parents=True, exist_ok=True)
        with MANIFEST.open("a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
            f.flush()
            os.fsync(f.fileno())
        if valid:
            _latest[logical_key] = rec
    return rec


def read(rec) -> bytes:
    return (BRONZE / rec["path"]).read_bytes()


def manifest() -> pd.DataFrame:
    df = pd.DataFrame(_records())
    df["retrieved_at_utc"] = pd.to_datetime(df["retrieved_at_utc"], utc=True, format="ISO8601")
    if "valid" not in df:
        df["valid"] = True
    df["valid"] = df["valid"].fillna(True).astype(bool)
    return df


def versions(prefix: str) -> pd.DataFrame:
    """Every version change under a logical-key prefix (A, B, A gives three versions), oldest first.

    ``retrieved_at_utc`` of a version is when our lake first held it; it stays current until the next version.
    """
    m = manifest()
    m = m[m["logical_key"].str.startswith(prefix) & m["valid"] & ~m["duplicate_of_previous"].astype(bool)]
    on_disk = m["path"].map(lambda p: (BRONZE / p).exists())
    if not on_disk.all():
        print(f"warning: {(~on_disk).sum()} {prefix}* versions listed in the manifest are not on disk; skipped")
    return m[on_disk].sort_values("retrieved_at_utc").reset_index(drop=True)


def as_of(df: pd.DataFrame, t=None) -> pd.DataFrame:
    """Rows of the version of each logical key that the lake held at system time ``t`` (all rows of that file)."""
    retrieved = pd.to_datetime(df["retrieved_at_utc"], utc=True, format="ISO8601")
    if t is not None:
        df, retrieved = df[retrieved <= pd.Timestamp(t)], retrieved[retrieved <= pd.Timestamp(t)]
        if df.empty:
            raise ValueError(f"the lake held no data at {t}; the earliest retrieval is later")
    newest = retrieved.groupby(df["logical_key"]).transform("max")
    return df[retrieved == newest]
