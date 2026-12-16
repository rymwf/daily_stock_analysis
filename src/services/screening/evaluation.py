"""Session-based forward labels and a separate, self-financing A-share simulation."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import date
from math import ceil, isfinite
from statistics import mean

import numpy as np
import pandas as pd

from src.services.screening.risk import industry_exposure, industry_key

HORIZONS = (1, 3, 5, 10, 20)
PORTFOLIO_DAYS = 5


@dataclass(frozen=True)
class Assumptions:
    cost_bps: float = 11.0  # round trip, including estimated sell-side tax
    slippage_bps: float = 5.0  # each side
    industry_weight: float = 0.30

    def __post_init__(self):
        if not (0 <= self.cost_bps < 10000 and 0 <= self.slippage_bps < 10000
                and 0 < self.industry_weight <= 1):
            raise ValueError("Invalid transaction costs or industry weight")

    @property
    def buy(self) -> float:
        return (1 + self.slippage_bps / 10000) * (1 + self.cost_bps / 20000)

    @property
    def sell(self) -> float:
        return (1 - self.slippage_bps / 10000) * (1 - self.cost_bps / 20000)


def _pct(count, total):
    return round(100 * count / total, 4) if total else None


def _positive(value):
    return value is not None and isfinite(value) and value > 0


def _limit(row, previous, *, buy):
    official = row.get("up_limit" if buy else "down_limit")
    if _positive(official):
        return official
    code, name = row["code"], str(row.get("name", "")).upper()
    if code.startswith(("4", "8", "92")):
        ratio = 30
    elif code.startswith("68") or (code.startswith("30") and row["date"] >= date(2020, 8, 24)):
        ratio = 20
    else:
        ratio = 5 if "ST" in name else 10
    base = row.get("pre_close")
    if not _positive(base):
        base = previous
    # Round to the nearest fen, halves up.
    return int(base * (100 + (ratio if buy else -ratio)) + 0.5000001) / 100


def _trade_status(row, previous, *, buy):
    if not row:
        return "missing"
    if row.get("volume") == 0 or row.get("amount") == 0:
        return "suspended"
    price = row.get("open" if buy else "price")
    if not _positive(price) or not (_positive(row.get("volume")) or _positive(row.get("amount"))):
        return "missing"
    limit = _limit(row, previous, buy=buy)
    if buy and price >= limit - 1e-6:
        return "limit_up"
    if not buy and price <= limit + 1e-6:
        return "limit_down"
    return "filled"


def _mark(row, previous):
    """Carry known suspensions. Missing observations cannot be treated as flat returns."""
    if not row:
        return None
    if row.get("volume") == 0 or row.get("amount") == 0:
        return 1.0
    if not _positive(row.get("price")):
        return None
    reference = row.get("pre_close")
    return row["price"] / (reference if _positive(reference) else previous)


def _close_after(row, previous):
    if row.get("volume") == 0 or row.get("amount") == 0:
        return previous
    return row["price"]


def _bootstrap_interval(pairs, horizon):
    """Circular moving blocks of whole signal dates preserve within-day and overlapping labels."""
    grouped = defaultdict(list)
    for day, value in pairs:
        grouped[day].append(value)
    n = len(grouped)
    if n < max(30, 5 * horizon):
        return None
    sums = np.array([sum(grouped[day]) for day in sorted(grouped)])
    counts = np.array([len(grouped[day]) for day in sorted(grouped)])
    rng = np.random.default_rng(42)
    starts = rng.integers(n, size=(1000, ceil(n / horizon)))
    indices = ((starts[:, :, None] + np.arange(horizon)) % n).reshape(1000, -1)[:, :n]
    means = sums[indices].sum(axis=1) / counts[indices].sum(axis=1)
    return np.round(np.percentile(means, [2.5, 97.5]), 4).tolist()


def summarize(rows, horizon):
    statuses = Counter(r["status"] for r in rows)
    pairs = [(r["date"], r["return_pct"]) for r in rows if r.get("return_pct") is not None]
    returns = [value for _, value in pairs]
    wins, losses = [v for v in returns if v > 0], [v for v in returns if v < 0]
    excess = [r["excess_pct"] for r in rows if r.get("excess_pct") is not None]
    interval = _bootstrap_interval(pairs, horizon)
    return {
        "days": horizon, "mark_only": horizon == 1, "signals": len(rows),
        "samples": len(returns), "dates": len({day for day, _ in pairs}), "statuses": dict(statuses),
        "coverage_pct": _pct(len(returns), len(rows) - statuses["pending"]),
        "mean_pct": round(mean(returns), 4) if returns else None,
        "win_pct": _pct(len(wins), len(returns)),
        "payoff": round(mean(wins) / abs(mean(losses)), 4) if wins and losses else None,
        "benchmark_samples": len(excess), "excess_pct": round(mean(excess), 4) if excess else None,
        "ci95_pct": interval, "insufficient": interval is None,
    }


class Evaluation:
    def __init__(self, panel: pd.DataFrame, sessions: list[date], signals: list[dict], costs: Assumptions):
        self.sessions = sessions
        self.indices = {day: i for i, day in enumerate(sessions)}
        self.costs = costs
        self.signals = defaultdict(list)
        for signal in signals:
            self.signals[self.indices[signal["date"]]].append(signal)
        self.benchmark = {}
        if {"benchmark_open", "benchmark_close"} <= set(panel):
            levels = panel.groupby("date")[["benchmark_open", "benchmark_close"]]
            if levels.nunique().gt(1).any().any():
                raise ValueError("Conflicting benchmark prices on the same date")
            self.benchmark = levels.first().to_dict("index")
        selected = panel[panel.code.isin({s["code"] for s in signals})]
        self.bars = {(row["date"], row["code"]): row for row in selected.to_dict("records")}

    def bar(self, i, code):
        return self.bars.get((self.sessions[i], code))

    def _labels(self, i, signal, stop):
        code = signal["code"]
        first = self.bar(i + 1, code) if i + 1 < stop else None
        current = self.bar(i, code)
        previous = current["price"]
        entry = _trade_status(first, previous, buy=True) if i + 1 < stop else "pending"
        labels = {}
        value = 1.0
        for h in range(1, max(HORIZONS) + 1):
            status = entry
            if i + h >= stop:
                status = "pending"
            elif entry == "filled":
                row = self.bar(i + h, code)
                ratio = _mark(row, first["open"] if h == 1 else previous)
                if ratio is None or value is None:
                    value, status = None, "missing_path"
                else:
                    value *= row["price"] / first["open"] if h == 1 else ratio
                    status = "mark" if h == 1 else _trade_status(row, previous, buy=False)
                    previous = _close_after(row, previous)
            if h not in HORIZONS:
                continue
            label = {"date": signal["date"], "status": status}
            if status != "pending":
                label["end"] = self.sessions[i + h]
            if status in ("mark", "filled"):
                factor = value if h == 1 else value * self.costs.sell / self.costs.buy
                label["return_pct"] = (factor - 1) * 100
                start = self.benchmark.get(self.sessions[i + 1], {}).get("benchmark_open")
                end = self.benchmark.get(self.sessions[i + h], {}).get("benchmark_close")
                if _positive(start) and _positive(end):
                    label["excess_pct"] = (factor - end / start) * 100
            labels[h] = label
        return {
            **signal, "entry": entry, "labels": labels,
            "entry_date": self.sessions[i + 1] if i + 1 < stop else None,
            "entry_open": first["open"] if entry == "filled" else None,
        }

    def report(self, start, stop, *, purge=False, detail=False):
        # Purge the entire 20-session label tail even for shorter horizons.
        last = max(start, stop - max(HORIZONS)) if purge else stop
        records = [
            self._labels(i, signal, stop)
            for i in range(start, last) for signal in self.signals.get(i, [])
        ]
        entries = Counter(r["entry"] for r in records)
        exposure = industry_exposure([r["industry"] for r in records])
        day_groups = defaultdict(Counter)
        for record in records:
            day_groups[record["date"]][industry_key(record["industry"])] += 1
        exposure["largest_daily_pct"] = max(
            (_pct(max(count.values()), sum(count.values())) for count in day_groups.values()), default=None,
        )
        result = {
            "start": self.sessions[start], "end": self.sessions[stop - 1],
            "purged_sessions": stop - last, "signal_days": len({r["date"] for r in records}),
            "signals": len(records), "entry_status": dict(entries),
            "fill_pct": _pct(entries["filled"], len(records) - entries["pending"]),
            "industries": exposure, "assumptions": asdict(self.costs),
            "horizons": [summarize([r["labels"][h] for r in records], h) for h in HORIZONS],
            "portfolio": self._portfolio(start, last, stop, detail),
        }
        if detail:
            result["records"] = records
        return result

    def _portfolio(self, start, last, stop, detail):
        """One batch at a time. Size at entry, keep unused cash, wait out blocked sells."""
        cash, peak, drawdown = 1.0, 1.0, 0.0
        positions = {}
        curve, returns = [], []
        entries = batches = delayed = missing = 0
        max_weight = 0.0
        prior_nav = 1.0
        for i in range(start + 1, stop):
            picks = self.signals.get(i - 1, []) if i - 1 < last and not positions else []
            if picks:
                counts = Counter(industry_key(p["industry"]) for p in picks)
                invested = Counter()
                capital = cash
                for pick in picks:
                    code, sector = pick["code"], industry_key(pick["industry"])
                    row = self.bar(i, code)
                    previous = self.bar(i - 1, code)["price"]
                    status = _trade_status(row, previous, buy=True)
                    if status != "filled":
                        missing += int(status == "missing")
                        continue
                    weight = min(1 / len(picks), self.costs.industry_weight / counts[sector])
                    invested[sector] += weight
                    cash -= capital * weight
                    positions[code] = (i, capital * weight / self.costs.buy, row["open"])
                    entries += 1
                if invested:
                    batches += 1
                    max_weight = max(max_weight, max(invested.values()))
            for code, (entered, value, prev) in list(positions.items()):
                row = self.bar(i, code)
                ratio = _mark(row, prev)
                if ratio is None:
                    # No fabricated liquidation, no release of capital after a gap.
                    return {"days": PORTFOLIO_DAYS, "status": "missing_path", "date": self.sessions[i],
                            "code": code, "entries": entries, "return_pct": None}
                value *= row["price"] / prev if i == entered else ratio
                if i - entered + 1 >= PORTFOLIO_DAYS:
                    if _trade_status(row, prev, buy=False) == "filled":
                        cash += value * self.costs.sell
                        del positions[code]
                        continue
                    delayed += 1
                positions[code] = (entered, value, _close_after(row, prev))
            nav = cash + sum(item[1] for item in positions.values())
            peak = max(peak, nav)
            drawdown = min(drawdown, nav / peak - 1)
            returns.append(nav / prior_nav - 1)
            prior_nav = nav
            if detail:
                curve.append({"date": self.sessions[i], "nav": round(nav, 8), "cash": round(cash, 8)})
        report = {
            "days": PORTFOLIO_DAYS, "status": "marked" if positions else ("closed" if entries else "no_fills"),
            "entries": entries, "batches": batches, "open_positions": len(positions), "missing_entries": missing,
            "delayed_exit_days": delayed, "max_entry_industry_pct": round(100 * max_weight, 4),
            "return_pct": round(100 * (prior_nav - 1), 4) if entries else None,
            "max_drawdown_pct": round(100 * drawdown, 4) if entries else None,
            "annual_volatility_pct": round(float(np.std(returns, ddof=1) * np.sqrt(252) * 100), 4)
            if entries and len(returns) > 1 else None,
        }
        if detail:
            report["curve"] = curve
        return report
