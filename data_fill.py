"""
Fills gaps in the local feather files without ever discarding existing candles.

For every pair and timeframe the replay needs, find_gaps() works out which
stretches are missing (before the file's first candle, after its last one, or
holes in between).  Only those stretches are downloaded, by `freqtrade
download-data` into a temporary directory, and then merged into the existing
file.  The merged file replaces the old one atomically, so a failed or
interrupted download leaves the existing data untouched.
"""

import logging
import os
import subprocess
import tempfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import pandas as pd

from .data_store import TIMEFRAMES, _normalise_dt, _tf_secs, feather_name

logger = logging.getLogger(__name__)

# History fetched before the replay start whenever earlier candles are needed.
WARMUP = pd.Timedelta(days=90)

# Funding events are at most 8h apart, and mark candles at most 8h long.
_FUNDING_INTERVAL = pd.Timedelta(hours=8)

# In the order ReplayDataStore looks for them.
_FUNDING_TFS = {"funding_rate": ("8h", "1h"), "mark": ("1h", "8h")}

Gap = tuple[pd.Timestamp, pd.Timestamp]


def _utc(dt: datetime) -> pd.Timestamp:
    ts = pd.Timestamp(dt)
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


def _read(path: Path) -> pd.DataFrame | None:
    """The file's candles sorted by UTC date, or None if missing, empty or unreadable."""
    if not path.exists():
        return None
    try:
        df = pd.read_feather(path)
        df["date"] = _normalise_dt(df["date"])
    except Exception as exc:
        logger.warning("Could not read %s: %s", path.name, exc)
        return None
    return None if df.empty else df.sort_values("date").reset_index(drop=True)


def _funding_file(datadir: Path, base: str, kind: str) -> Path | None:
    """The funding_rate/mark file ReplayDataStore would load for this pair."""
    for tf in _FUNDING_TFS[kind]:
        path = datadir / f"{base}-{tf}-{kind}.feather"
        if path.exists():
            return path
    return None


def _missing_ranges(
    dates: pd.Series | None,
    step: pd.Timedelta,
    need_start: pd.Timestamp,
    fetch_start: pd.Timestamp,
    need_end: pd.Timestamp,
    holes: bool = True,
) -> list[Gap]:
    """Ranges to download so that `dates` covers need_start → need_end.

    Edge gaps always reach up to the existing data, however far away it is:
    leaving a stretch out would create a hole inside the file.
    """
    if dates is None:
        return [(fetch_start, need_end)]
    gaps: list[Gap] = []
    first, last = dates.iloc[0], dates.iloc[-1]
    if first - step >= need_start:
        gaps.append((fetch_start, first))
    if holes:
        for i in (dates.diff() > step).to_numpy().nonzero()[0]:
            before, after = dates.iloc[i - 1], dates.iloc[i]
            if after > need_start and before + step < need_end:
                gaps.append((before, after))
    # The last candle needed is the last one that closes by need_end.
    if last + 2 * step <= need_end:
        gaps.append((last, need_end))
    return gaps


def find_gaps(
    datadir: Path,
    pairs: list[str],
    start_dt: datetime,
    end_dt: datetime,
    tf: str,
    startup_count: int,
    trading_mode: str,
) -> dict[tuple[str, str], list[Gap]]:
    """Missing ranges per (pair, timeframe).  `tf` is the strategy timeframe."""
    start, end = _utc(start_dt), _utc(end_dt)
    gaps: dict[tuple[str, str], list[Gap]] = {}
    for pair in pairs:
        for t in TIMEFRAMES:
            step = pd.Timedelta(seconds=_tf_secs(t))
            warmup = startup_count * step
            if t != tf:
                warmup = min(warmup, WARMUP)
            df = _read(datadir / feather_name(pair, t, trading_mode))
            found = _missing_ranges(
                None if df is None else df["date"],
                step, start - warmup, start - max(warmup, WARMUP), end,
            )
            if found:
                gaps[pair, t] = found

        if trading_mode != "futures":
            continue
        base = pair.replace("/", "_").replace(":", "_")
        for kind in _FUNDING_TFS:
            path = _funding_file(datadir, base, kind)
            df = _read(path) if path else None
            if df is None:
                continue  # ReplayDataStore warns about pairs without funding data
            found = _missing_ranges(
                df["date"], _FUNDING_INTERVAL, start, start - WARMUP, end, holes=False
            )
            if found:
                # download-data fetches funding_rate and mark along with any timeframe
                gaps.setdefault((pair, "1h"), []).extend(found)
    return gaps


def _merge_file(new_path: Path, datadir: Path) -> None:
    """Merge one freshly downloaded file into its counterpart in datadir."""
    new = _read(new_path)
    if new is None:
        return
    target = datadir / new_path.name
    base, _, kind = new_path.stem.rsplit("-", 2) if new_path.stem.count("-") >= 2 else ("", "", "")
    if kind in _FUNDING_TFS:
        target = _funding_file(datadir, base, kind) or target

    old = _read(target)
    if old is None:
        if target.exists() and target.stat().st_size:
            target.replace(target.with_name(target.name + ".unreadable"))
        merged = new
        had = 0
    else:
        had = len(old)
        if "funding_rate" in new.columns and "funding_rate" not in old.columns:
            # older freqtrade versions stored the rate in "open"
            old = old[["date", "open"]].rename(columns={"open": "funding_rate"})
        elif "funding_rate" in old.columns and "funding_rate" not in new.columns:
            new = new[["date", "open"]].rename(columns={"open": "funding_rate"})
        # On overlap the fresh candle wins: the stored one may have been saved
        # while it was still forming.
        merged = (
            pd.concat([old, new])
            .drop_duplicates("date", keep="last")
            .sort_values("date")
            .reset_index(drop=True)
        )
    if len(merged) == had:
        return

    datadir.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    merged.to_feather(tmp, compression="lz4", compression_level=9)
    os.replace(tmp, target)
    logger.info("%s: kept %d candles, added %d", target.name, had, len(merged) - had)


def _download(
    config_path: str, pairs: list[str], tfs: list[str], timerange: str,
    datadir: Path, trading_mode: str,
) -> None:
    logger.info("Downloading %s %s for %s …", timerange, tfs, pairs)
    with tempfile.TemporaryDirectory(prefix="replay_dl_") as tmp:
        result = subprocess.run(
            [
                "freqtrade", "download-data",
                "--config", config_path,
                "--pairs", *pairs,
                "--timeframes", *tfs,
                "--timerange", timerange,
                "--trading-mode", trading_mode,
                "--data-format-ohlcv", "feather",
                "--datadir", tmp,
            ],
            check=False,
        )
        if result.returncode != 0:
            logger.warning(
                "download-data exited with code %d — proceeding anyway", result.returncode
            )
        for path in sorted(Path(tmp).rglob("*.feather")):
            _merge_file(path, datadir)


def fill_gaps(
    config_path: str,
    pairs: list[str],
    start_dt: datetime,
    end_dt: datetime,
    tf: str,
    startup_count: int,
    datadir: str,
    trading_mode: str = "futures",
) -> None:
    """Download whatever candles are missing for the replay, and nothing else.

    `end_dt` must not lie in the future; the caller clamps it, because this can
    run after the virtual clock has been started.
    """
    data_path = Path(datadir)
    args = (data_path, pairs, start_dt, end_dt, tf, startup_count, trading_mode)
    gaps = find_gaps(*args)
    if not gaps:
        return

    # Whole days, so that timeframes and pairs with the same gap share one download.
    by_range: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for (pair, t), ranges in gaps.items():
        for lo, hi in ranges:
            key = f"{lo.floor('D'):%Y%m%d}-{hi.ceil('D'):%Y%m%d}"
            by_range[key].add((pair, t))

    for timerange, wanted in sorted(by_range.items()):
        # Pairs that miss the same timeframes go into one command.
        by_tfs: dict[tuple[str, ...], list[str]] = defaultdict(list)
        for pair in pairs:
            tfs = tuple(t for t in TIMEFRAMES if (pair, t) in wanted)
            if tfs:
                by_tfs[tfs].append(pair)
        for tfs, tf_pairs in by_tfs.items():
            _download(config_path, tf_pairs, list(tfs), timerange, data_path, trading_mode)

    for (pair, t), ranges in find_gaps(*args).items():
        logger.warning(
            "%s %s: still no data for %s (not listed then, delisted, or download failed)",
            pair, t, ", ".join(f"{lo:%Y-%m-%d %H:%M} → {hi:%Y-%m-%d %H:%M}" for lo, hi in ranges),
        )
