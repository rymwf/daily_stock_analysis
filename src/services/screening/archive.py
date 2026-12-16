"""Point-in-time A-share snapshots for deterministic replay and forward evaluation."""

from __future__ import annotations

import gzip
import hashlib
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from src.core.trading_calendar import get_market_now, get_trading_dates
from src.services.screening.normalize import normalize_code
from src.services.screening.risk import industry_key

# Whitelist market data. In particular, never accept precomputed scores, technical
# features or future returns from an imported panel as inputs to the screener.
MARKET_FIELDS = (
    "code", "name", "industry", "concepts", "open", "high", "low", "price", "volume", "amount",
    "change_pct", "total_mv", "circ_mv", "pe_ratio", "pb_ratio", "volume_ratio", "turnover_rate",
    "pre_close", "up_limit", "down_limit", "benchmark_open", "benchmark_close",
    "industry_rank", "industry_change_pct", "industry_heat_score", "concept_heat_score",
    "board_heat_score", "board_heat_latest_score", "board_heat_trend_score",
    "board_heat_persistence_score", "board_heat_cooling_score", "board_heat_observations",
)
TEXT_FIELDS = ("code", "name", "industry", "concepts")


def write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{time.time_ns()}.tmp")
    try:
        temporary.write_bytes(data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _started_before_close(frame: pd.DataFrame, day: date) -> bool:
    raw = frame.attrs.get("snapshot_requested_at")
    if not raw:
        return False
    requested = get_market_now("cn", datetime.fromisoformat(raw))
    return requested.date() != day or requested.hour < 15


def archive_snapshot(frame: pd.DataFrame, root: Path) -> dict:
    """Record only fresh same-session post-close observations. Never promote fallback data."""
    now = get_market_now("cn")
    day = now.date()
    attrs = frame.attrs
    if attrs.get("fallback_used") or attrs.get("stale") or now.hour < 15 or _started_before_close(frame, day):
        return {"archive_status": "stale_or_intraday"}
    sessions = get_trading_dates("cn", day, day)
    if sessions is None or sessions.empty:
        return {"archive_status": "unconfirmed_session"}
    if attrs.get("cache_used"):
        stamp = attrs.get("last_good_created_at")
        if not stamp:
            return {"archive_status": "undated_cache"}
        created = datetime.fromisoformat(stamp)
        local = get_market_now("cn", created)
        if not created.tzinfo or local > now or local.date() != day or local.hour < 15:
            return {"archive_status": "stale_or_intraday"}
    basis = "observed"
    if "trade_date" in frame:
        dates = pd.to_datetime(frame.trade_date.astype(str), errors="coerce", format="mixed")
        if not dates.dt.date.eq(day).all():
            return {"archive_status": "session_mismatch"}
        basis = "provider"
    data = frame.copy()
    if "settlement" in data and "pre_close" not in data:
        data["pre_close"] = data["settlement"]
    data = data[[k for k in MARKET_FIELDS if k in data]].copy()
    data["date"] = day.isoformat()
    data["date_basis"] = basis
    data["provider"] = attrs.get("last_good_snapshot_source") or attrs.get("snapshot_source", "")
    data["industry_source"] = attrs.get("industry_source", data["provider"])
    content = data.to_csv(index=False, lineterminator="\n").encode()
    digest = hashlib.sha256(content).hexdigest()
    directory = root / "archive"
    if not any(directory.glob(f"{day}-*-{digest}.csv.gz")):
        path = directory / f"{day}-{now:%H%M%S%f}-{digest}.csv.gz"
        write_atomic(path, gzip.compress(content, compresslevel=5, mtime=0))
    return {
        "signal_date": day.isoformat(), "date_basis": basis, "snapshot_sha256": digest,
        "observed_at": now.isoformat(), "archive_status": "saved",
    }


def read_panel(path: Path) -> pd.DataFrame:
    """Read one external panel or the earliest archived observation per session."""
    if path.is_dir():
        files = {}
        for item in sorted(path.glob("????-??-??-*.csv.gz")):
            files.setdefault(item.name[:10], item)
        if not files:
            raise ValueError("No post-close snapshots. Supply a dated CSV with --input.")
        parts = []
        for label, item in sorted(files.items()):
            with gzip.open(item, "rb") as stream:
                if hashlib.sha256(stream.read()).hexdigest() != item.name[:-7].rsplit("-", 1)[-1]:
                    raise ValueError(f"Archive checksum mismatch: {label}")
            part = pd.read_csv(item, dtype={"code": str, "date": str})
            if not part["date"].eq(label).all():
                raise ValueError(f"Archive date mismatch: {label}")
            parts.append(part)
        data = pd.concat(parts, ignore_index=True)
    else:
        if not path.exists():
            raise ValueError(f"Missing panel or archive {path}. Supply a dated CSV with --input.")
        data = pd.read_csv(path, dtype={"code": str, "date": str})
    return normalize_panel(data)


def recorded_cache_panel(path: Path | None) -> pd.DataFrame:
    """Bootstrap recorded picks from one dated observation and an independently matched prior close."""
    from src.services.screening.snapshot import _read_last_good_snapshot

    frame = _read_last_good_snapshot(
        path, required_columns=["code", "price", "open"], source_errors=[], expected_market="cn", fresh=True,
    )
    if frame is None or not frame.attrs.get("last_good_created_at"):
        raise ValueError("No dated close observation. Supply a CSV with --input.")
    stamp = datetime.fromisoformat(frame.attrs["last_good_created_at"])
    observed = get_market_now("cn", stamp)
    day = observed.date()
    sessions = trading_sessions(day - timedelta(days=30), day)
    if (not stamp.tzinfo or observed.hour < 15 or sessions[-1] != day or observed > get_market_now("cn")
            or _started_before_close(frame, day)):
        raise ValueError("The cached observation is not a confirmed post-close capture")
    if "trade_date" in frame and not pd.to_datetime(frame.trade_date.astype(str)).dt.date.eq(day).all():
        raise ValueError("Cached trading date mismatch")
    if "trade_date" not in frame and frame.attrs.get("last_good_snapshot_source") != "sina":
        raise ValueError("Undated provider. Supply a CSV with --input.")
    if "pre_close" not in frame:
        if "settlement" not in frame:
            raise ValueError("A prior close is required to verify the recorded picks")
        frame["pre_close"] = frame.settlement
    # No historical factors, industries or opening prices are inferred. Only use this
    # reference to verify yesterday's saved price and estimate today's opening limit.
    prior = frame[["code", "pre_close"]].rename(columns={"pre_close": "price"})
    prior["date"] = sessions[-2]
    prior["date_basis"] = "prior_close_check"
    frame["date"] = day
    frame["date_basis"] = "provider" if "trade_date" in frame else "observed"
    return normalize_panel(pd.concat([prior, frame], ignore_index=True))


def normalize_panel(data: pd.DataFrame) -> pd.DataFrame:
    if "price" not in data:
        data = data.rename(columns={"close": "price"})
    if data.empty or not {"date", "code", "price"}.issubset(data):
        raise ValueError("Provide date, code and price (or close) for each security and session")
    allowed = (*MARKET_FIELDS, "date", "date_basis", "provider", "industry_source")
    frame = data[[k for k in allowed if k in data]].copy()
    frame["date"] = pd.to_datetime(frame.date.astype(str), format="%Y-%m-%d").dt.date
    if not frame.code.astype(str).str.strip().str.fullmatch(r"(?i)(?:sh|sz|bj)?\d{1,6}(?:\.(?:sh|sz|bj|0))?").all():
        raise ValueError("Invalid A-share ticker")
    frame["code"] = frame.code.map(normalize_code)
    if (frame.date.isna().any() or not frame.code.str.fullmatch(r"\d{6}").all()
            or frame.code.eq("000000").any() or frame.duplicated(["date", "code"]).any()):
        raise ValueError("Invalid or duplicate (date, code) in panel")
    if "industry" not in frame:
        frame["industry"] = ""
    for key in MARKET_FIELDS:
        if key in frame and key not in TEXT_FIELDS:
            frame[key] = pd.to_numeric(frame[key], errors="raise").replace([float("inf"), -float("inf")], float("nan"))
    if "pre_close" not in frame and "settlement" in data:
        frame["pre_close"] = pd.to_numeric(data.settlement, errors="raise")
    return frame.sort_values(["date", "code"], kind="stable", ignore_index=True)


def trading_sessions(start: date, end: date) -> list[date]:
    dates = get_trading_dates("cn", start, end)
    if dates is None or dates.empty:
        raise ValueError("No confirmed A-share sessions for this range")
    return list(dates.date)


def recorded_signals(rows, panel: pd.DataFrame) -> tuple[list[dict], dict]:
    """Select the first eligible saved run per day. Verify legacy observations independently."""
    by_day = {day: frame.set_index("code").price for day, frame in panel[["date", "code", "price"]].groupby("date")}
    used = set()
    signals = []
    counts = {"unverified_runs": 0, "duplicate_runs": 0}
    first, last = min(by_day), max(by_day)
    for created_at, result in rows:
        local = get_market_now("cn", created_at if created_at.tzinfo else created_at.replace(tzinfo=timezone.utc))
        day = local.date()
        if not first <= day <= last:
            continue
        meta = result.get("snapshot_meta") or {}
        picks = result.get("candidates") or []
        if local.hour < 15 or day not in by_day or (
            meta.get("signal_date") and meta["signal_date"] != day.isoformat()
        ) or meta.get("archive_status") not in (None, "saved"):
            counts["unverified_runs"] += 1
            continue
        snapshot = by_day[day]
        if not picks or len({pick.get("code") for pick in picks}) != len(picks) or any(
            pick.get("code") not in snapshot.index or not pick.get("price")
            or not snapshot.at[pick["code"]] > 0
            or not abs(snapshot.at[pick["code"]] - float(pick["price"])) <= 0.005
            for pick in picks
        ):
            counts["unverified_runs"] += 1
            continue
        if day in used:
            counts["duplicate_runs"] += 1
            continue
        used.add(day)
        for pick in picks:
            signals.append({
                "date": day, "code": pick["code"], "industry": industry_key(pick.get("industry")),
                "run_id": result["run_id"], "ranking_mode": result.get("ranking_mode", "unknown"),
                "strategy_version": result.get("strategy_version"), "score": pick.get("score"),
            })
    return signals, counts
