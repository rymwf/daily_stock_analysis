"""Run a fixed strategy on dated market data and publish compact, versioned evidence."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import Counter
from dataclasses import asdict
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd

from src.core.trading_calendar import get_market_now
from src.services.screening.archive import recorded_signals, trading_sessions, write_atomic
from src.services.screening.config import Config
from src.services.screening.evaluation import Assumptions, Evaluation, HORIZONS, PORTFOLIO_DAYS
from src.services.screening.filter import requires_daily_features
from src.services.screening.pipeline import screen_historical
from src.services.screening.risk import UNKNOWN_INDUSTRY, industry_key
from src.services.screening.scorer import normalized_factor_weights
from src.services.screening.strategy import load_all_strategies

logger = logging.getLogger(__name__)


def _replay(panel, strategy, config, limit, sessions):
    needs_bars = requires_daily_features(strategy.screening.hard_filters) or config.daily_enrich_enabled
    if needs_bars and config.daily_lookback_days < 60:
        raise ValueError("Daily replay requires DAILY_LOOKBACK_DAYS >= 60")
    by_code = {}
    if needs_bars:
        cols = ["date", "code", "price", "volume", "amount", "open", "high", "low"]
        missing = [key for key in cols if key not in panel or panel[key].isna().all()]
        if missing:
            raise ValueError(f"Missing daily fields: {', '.join(missing)}")
        bars = panel.loc[panel.price.gt(0) & panel.volume.gt(0), cols].rename(columns={"price": "close"})
        by_code = {code: rows for code, rows in bars.groupby("code", sort=False)}

    signals = []
    diagnostics = Counter()
    positions = {day: i for i, day in enumerate(sessions)}
    for day, frame in panel.groupby("date", sort=True):
        def history(code, *, lookback_days, **kwargs):
            bars = by_code[code]
            end = bars.date.searchsorted(day, side="right")
            available = bars.iloc[max(0, end - lookback_days):end].copy()
            if len(available) < 60 or positions[day] - positions[available.date.iloc[-60]] != 59:
                raise ValueError("Need 60 consecutive sessions of warm-up")
            available.attrs["daily_source"] = "archive"
            return available

        if needs_bars and positions[day] < 59:
            diagnostics["warmup_sessions"] += 1
            continue
        eligible = frame.price.gt(0)
        if "name" in frame:
            eligible &= frame.name.fillna("").astype(str).str.strip().ne("")
        if "volume" in frame:
            eligible &= ~frame.volume.eq(0)
        snapshot = frame[eligible].copy()
        if snapshot.empty:
            diagnostics["empty_sessions"] += 1
            continue
        snapshot.attrs["snapshot_source"] = "archive"
        result = screen_historical(
            strategy.name, snapshot, config=config, session=day, max_output=limit, history_fetcher=history,
        )
        diagnostics["replayed_sessions"] += 1
        diagnostics["daily_success"] += result.daily_enrich_count
        if result.daily_enriched and not result.daily_enrich_count:
            diagnostics["sessions_without_daily_features"] += 1
        for pick in result.picks:
            signals.append({
                "date": day, "code": pick.code, "industry": industry_key(pick.industry),
                "score": pick.final_score, "rank": pick.rank, "factor_scores": pick.factor_scores,
                "risk_penalty": pick.risk_penalty, "portfolio_penalty": pick.portfolio_penalty,
                "features": {k: v for k, v in asdict(pick).items() if k in {
                    "price", "pe_ratio", "pb_ratio", "turnover_rate", "volume_ratio", "amount",
                    "signal_score", "ma_bullish", "price_above_ma20", "macd_status", "rsi_status",
                    "volatility_20d_pct", "breakout_20d_pct", "pullback_to_ma20_pct", "atr_20_pct",
                    "max_drawdown_20d_pct", "daily_quality_score", "daily_quality_flags",
                }},
            })
    return signals, dict(diagnostics)


def _boundaries(sessions, validation_start, test_start):
    if validation_start is None and test_start is None:
        if len(sessions) < 150:
            return None
        return len(sessions) * 3 // 5, len(sessions) * 4 // 5
    if validation_start not in sessions or test_start not in sessions:
        raise ValueError("Specify both --validation-start and --test-start as trading dates in the input")
    val, test = sessions.index(validation_start), sessions.index(test_start)
    if min(val, test - val, len(sessions) - test) <= max(HORIZONS):
        raise ValueError("Each segment needs more than 20 sessions")
    return val, test


def run_research(
    panel: pd.DataFrame, strategy: str, config: Config, *, max_output: int = 5,
    costs: Assumptions | None = None, recorded_rows=None,
    validation_start: date | None = None, test_start: date | None = None,
    include_test: bool = False, detail: bool = False,
) -> dict:
    """The caller supplies a normalized panel. Hide all reserved rows before signal generation."""
    definition = load_all_strategies(config.strategies_dir).get(strategy)
    if not definition or "cn" not in definition.screening.market_scope or max_output < 1:
        raise ValueError("Choose an enabled A-share screening strategy and a positive output count")
    now = get_market_now("cn")
    end = panel.date.max()
    if end > now.date() or (end == now.date() and now.hour < 15):
        raise ValueError("Supply completed sessions only")
    sessions = trading_sessions(panel.date.min(), end)
    splits = _boundaries(sessions, validation_start, test_start)
    if include_test and not splits:
        raise ValueError("No held-out test segment is defined")
    if splits and not include_test:
        panel = panel[panel.date < sessions[splits[1]]]
    active = sessions if not splits or include_test else sessions[:splits[1]]
    if panel.empty or not panel.date.isin(active).all():
        raise ValueError("Missing observations or non-trading dates in panel")
    if "open" not in panel or not panel.open.gt(0).any():
        raise ValueError("Next-open evaluation requires opening prices")
    if recorded_rows is None:
        signals, diagnostics = _replay(panel, definition, config, max_output, active)
        mode = "replay"
    else:
        signals, diagnostics = recorded_signals(recorded_rows, panel)
        mode = "recorded"
    simulator = Evaluation(panel, active, signals, costs or Assumptions(cost_bps=config.evaluation_cost_bps))
    reports = {}
    rolling = []
    if splits:
        val, test = splits
        reports["development"] = simulator.report(0, val, purge=True, detail=detail)
        reports["validation"] = simulator.report(val, test, purge=True, detail=detail)
        if include_test:
            reports["test"] = simulator.report(test, len(sessions), detail=detail)
        # Fixed parameters, no fitting. Each rolling origin uses only already matured labels.
        for start in range(60, test, 60):
            end = min(start + 60, test)
            if end - start <= max(HORIZONS):
                break
            origin = max(0, start - 252)
            rolling.append({
                "train_start": sessions[origin],
                "train_last_signal": sessions[start - max(HORIZONS) - 1],
                "train": simulator.report(origin, start, purge=True),
                "forward": simulator.report(start, end, purge=True),
            })
    else:
        reports["exploratory"] = simulator.report(0, len(active), detail=detail)
    counts = panel.groupby("date").size()
    known = [v for v in panel.industry.dropna().unique() if industry_key(v) != UNKNOWN_INDUSTRY]
    coverage = {
        "observed_sessions": len(counts), "expected_sessions": len(active),
        "missing_sessions": sorted(set(active) - set(counts.index)),
        "min_universe": int(counts.min()), "max_universe": int(counts.max()),
        "industry_pct": round(100 * panel.industry.isin(known).mean(), 2),
        "inferred_limits": any(k not in panel or not panel[k].gt(0).all() for k in ("up_limit", "down_limit")),
        "missing_adjustments": "pre_close" not in panel or not panel.pre_close.gt(0).all(),
        "date_basis": sorted(panel.date_basis.dropna().unique()) if "date_basis" in panel else ["imported"],
        "providers": sorted(panel.provider.dropna().unique()) if "provider" in panel else ["imported"],
        **diagnostics,
    }
    spec = asdict(definition)
    return {
        "strategy": strategy, "mode": mode, "strategy_version": definition.version if mode == "replay" else None,
        "panel_sha256": hashlib.sha256(pd.util.hash_pandas_object(panel, index=False).values.tobytes()).hexdigest(),
        "replay_settings": {
            "scorecard": "scorecard" in config.post_analyzers,
            "risk_enabled": config.risk_enabled, "risk_veto_high": config.risk_veto_high,
            "risk_max_penalty": config.risk_max_penalty, "daily_lookback_days": config.daily_lookback_days,
            "daily_enrich_enabled": config.daily_enrich_enabled, "daily_limit": config.daily_enrich_max_candidates,
            "candidate_multiplier": config.llm_candidate_multiplier, "candidate_limit": config.llm_max_candidates,
        } if mode == "replay" else None,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "strategy_sha256": hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
        if mode == "replay" else None,
        "factor_weights": normalized_factor_weights(definition.screening) if mode == "replay" else None,
        "max_output": max_output if mode == "replay" else None,
        "max_per_industry": config.max_per_industry if config.portfolio_diversity_enabled and mode == "replay" else None,
        "recorded_versions": sorted({str(s["strategy_version"]) for s in signals}) if mode == "recorded" else [],
        "ranking_modes": dict(Counter(s["ranking_mode"] for s in signals)) if mode == "recorded" else {"factor": len(signals)},
        "coverage": coverage, "test_start": sessions[splits[1]] if splits else None,
        "test_reserved": bool(splits and not include_test), "segments": reports, "rolling": rolling,
    }


def publish_summary(root: Path, report: dict) -> dict:
    """Publish a compact strategy-level summary separately from immutable run results."""
    stage = next(reversed(report["segments"]))
    segment = report["segments"][stage]
    horizon = next(h for h in segment["horizons"] if h["days"] == PORTFOLIO_DAYS)
    coverage = report["coverage"]
    summary = {
        "strategy": report["strategy"], "mode": report["mode"], "stage": stage,
        "generated_at": report["generated_at"], "strategy_version": report["strategy_version"],
        "max_output": report["max_output"], "max_per_industry": report["max_per_industry"],
        "start": segment["start"], "end": segment["end"], "fill_pct": segment["fill_pct"],
        "horizon": horizon, "portfolio": {k: v for k, v in segment["portfolio"].items() if k != "curve"},
        "assumptions": segment["assumptions"], "industry_pct": segment["industries"]["coverage_pct"],
        "missing_sessions": len(coverage["missing_sessions"]), "inferred_limits": coverage["inferred_limits"],
        "test_reserved": report["test_reserved"], "date_basis": coverage["date_basis"],
        "recorded_versions": report["recorded_versions"], "ranking_modes": report["ranking_modes"],
        "missing_adjustments": coverage["missing_adjustments"],
    }
    path = root / "research" / f"{report['strategy']}.{report['mode']}.json"
    write_atomic(path, json.dumps(summary, ensure_ascii=False, default=str, allow_nan=False).encode())
    return summary


def attach_evidence(result: dict, root: Path) -> None:
    """Only read locally published summaries. Never trigger research from a request."""
    name = result.get("strategy") or ""
    if result.get("market") != "cn" or not re.fullmatch(r"[a-z0-9_]+", name):
        return
    evidence = []
    for mode in ("replay", "recorded"):
        path = root / "research" / f"{name}.{mode}.json"
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            logger.warning("Cannot read screening evidence for %s (%s)", name, mode)
            continue
        if (isinstance(item, dict) and item.get("strategy") == name and item.get("mode") == mode
                and isinstance(item.get("horizon"), dict) and isinstance(item.get("portfolio"), dict)
                and isinstance(item.get("assumptions"), dict)):
            evidence.append(item)
    if evidence:
        result["strategy_evidence"] = evidence
