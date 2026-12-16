"""Offline integration tests for screening, point-in-time archives and portfolio accounting."""

from datetime import date, datetime, time, timezone
import json

import pandas as pd
import pytest

from src.services.screening import archive, pipeline, snapshot
from src.services.screening.archive import archive_snapshot, normalize_panel, read_panel, trading_sessions
from src.services.screening.config import Config
from src.services.screening.evaluation import Assumptions, Evaluation, summarize
from src.services.screening.industry import enrich_industry_concepts
from src.services.screening.research import attach_evidence, run_research
from src.services.screening.risk import apply_portfolio_overlay
from src.services.screening.models import Pick


DAYS = trading_sessions(date(2025, 1, 2), date(2025, 12, 24))
COLUMNS = ["date", "code", "open", "price", "volume", "industry"]


def _data(n, codes=("000001",), industries=("银行",)):
    rows = []
    for i, day in enumerate(DAYS[:n]):
        price = 10 + 0.01 * i
        for code, industry in zip(codes, industries):
            rows.append((day, code, price, price, 20000000, industry))
    return pd.DataFrame(rows, columns=COLUMNS).assign(
        name="示例公司", high=lambda frame: frame.price + 0.1, low=lambda frame: frame.price - 0.1,
        change_pct=0.1, turnover_rate=2.0, volume_ratio=1.2, amount=200000000,
        total_mv=40000000000, pe_ratio=10, pb_ratio=1.0, benchmark_open=100, benchmark_close=101,
    )


def _signal(day=0, code="000001", industry="银行"):
    return {"date": DAYS[day], "code": code, "industry": industry}


def _simulation(data, signals, **costs):
    return Evaluation(normalize_panel(data), DAYS[:DAYS.index(data.date.max()) + 1], signals, Assumptions(**costs))


def _run(day, code="000001", hour=8):
    return datetime.combine(DAYS[day], time(hour)), {
        "run_id": f"run-{day}", "strategy_version": "1.2", "ranking_mode": "llm",
        "candidates": [dict(code=code, price=10 + 0.01 * day, industry="银行")],
    }


def test_industry_aliases_unknown_and_issuer_over_llm():
    picks = [
        Pick(i, f"{i:06}", "", 100 - i, 100 - i, industry=sector, llm_sector=f"theme-{i}")
        for i, sector in enumerate(("银行", "股份制银行", "银行Ⅱ", "", "未知", "nan", "证券"), 1)
    ]
    kept, notes = apply_portfolio_overlay(
        picks, max_same_sector=2, profile={"mode": "hard_cap"}, industry_only=True,
    )
    assert [p.code for p in kept] == ["000001", "000002", "000004", "000005", "000007"]
    assert [p.rank for p in kept] == list(range(1, 6))
    assert "excluded 2" in notes[0]


def test_industry_enrichment_date_priority_and_cache(monkeypatch, tmp_path):
    mapping = tmp_path / "map.csv"
    mapping.write_text(
        "code,industry,effective_from,effective_to\n000001,旧,2001-01-01,2002-01-01\n"
        "000001,银行,2003-01-01,\n000001,未来,2099-01-01,\n", encoding="utf8",
    )
    frame = pd.DataFrame({"code": ["000001", "000002", "000003"], "industry": ["", "", "医药"]})
    provider = pd.DataFrame({"code": frame.code, "industry": ["金融", "保险", "电力"]})
    monkeypatch.setattr(snapshot, "_fetch_em_datacenter", lambda: provider)
    options = dict(provider="em_datacenter", provider_cache_dir=tmp_path, map_files=[mapping])
    enriched, _ = enrich_industry_concepts(frame, **options)
    assert enriched.industry.tolist() == ["银行", "保险", "医药"]
    monkeypatch.setattr(snapshot, "_fetch_em_datacenter", lambda: pytest.fail("Unexpected second request"))
    cached, _ = enrich_industry_concepts(frame, **options)
    assert cached.industry.equals(enriched.industry)


def test_archive_fresh_post_close_only_and_integrity(monkeypatch, tmp_path):
    now = datetime.combine(DAYS[0], time(8), tzinfo=timezone.utc)
    real_now = archive.get_market_now
    monkeypatch.setattr(archive, "get_market_now", lambda market, dt=None: real_now(market, dt or now))
    frame = _data(1).assign(trade_date="20250102", future_score=1)
    frame.attrs["fallback_used"] = True
    assert "signal_date" not in archive_snapshot(frame, tmp_path)
    frame.attrs.update(fallback_used=False, cache_used=True, last_good_created_at="2025-01-02T06:59:00+00:00")
    assert "signal_date" not in archive_snapshot(frame, tmp_path)
    frame.attrs["cache_used"] = False
    frame.attrs["snapshot_requested_at"] = "2025-01-02T06:59:58+00:00"
    assert "signal_date" not in archive_snapshot(frame, tmp_path)
    del frame.attrs["snapshot_requested_at"]
    assert "signal_date" not in archive_snapshot(frame.assign(trade_date="20250101"), tmp_path)
    meta = archive_snapshot(frame, tmp_path)
    assert meta["date_basis"] == "provider" and meta["signal_date"] == "2025-01-02"
    assert archive_snapshot(frame, tmp_path) == meta
    directory = tmp_path / "archive"
    panel = read_panel(directory)
    assert panel.code.tolist() == ["000001"] and "future_score" not in panel
    item, = directory.iterdir()
    item.rename(directory / f"{DAYS[0]}-bad.csv.gz")
    with pytest.raises(ValueError, match="checksum"):
        read_panel(directory)


def test_real_replay_keeps_unknown_cap_ignores_live_context_and_precomputed_factors(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Live provider accessed during historical replay")
    monkeypatch.setattr(pipeline, "fetch_snapshot_with_fallback", forbidden)
    monkeypatch.setattr(pipeline, "enrich_industry_concepts", forbidden)
    monkeypatch.setattr(pipeline, "rank_candidates_with_metadata", forbidden)
    raw = _data(3, tuple(f"{i:06}" for i in range(1, 7)), ("银行", "城商银行", "银行", "", "", ""))
    config = Config(industry_provider="akshare", llm_api_key="fixture", post_analyzers=["scorecard", "dsa"])
    first = run_research(normalize_panel(raw), "dual_low", config, detail=True)
    raw.loc[raw.date > DAYS[0], "pe_ratio"] = 200
    mutated = run_research(normalize_panel(raw.assign(signal_score=100)), "dual_low", config, detail=True)
    prev, after = [r["segments"]["exploratory"]["records"] for r in (first, mutated)]
    assert len(prev) == 12 and len(after) == 4
    assert prev[:4] == after
    assert first["segments"]["exploratory"]["industries"]["coverage_pct"] == 50
    assert first["strategy_version"] and first["strategy_sha256"] and first["factor_weights"]


def test_historical_daily_features_use_only_available_bars():
    raw = _data(63)

    def first_pick(data):
        result = run_research(normalize_panel(data), "low_volatility_quality", Config(), detail=True)
        assert result["coverage"]["daily_success"] == 4
        return result["segments"]["exploratory"]["records"][0]
    original = first_pick(raw)
    raw.loc[raw.date > DAYS[59], "price"] = 15
    changed = first_pick(raw)
    assert original["date"] == DAYS[59]
    assert original["features"] == changed["features"]
    assert original["score"] == changed["score"]
    assert "stale_cache" not in original["features"]["daily_quality_flags"]


def test_next_open_costs_benchmark_and_t_plus_one():
    data = _data(6)
    data.loc[1, ["open", "price"]] = [10.5, 10.6]
    data.loc[3, "price"] = 10.8
    sim = _simulation(data, [_signal()], cost_bps=10, slippage_bps=2)
    report = sim.report(0, 6, detail=True)
    labels = report["records"][0]["labels"]
    assert labels[1]["status"] == "mark"
    assert labels[1]["return_pct"] == pytest.approx(100 * (10.6 / 10.5 - 1))
    net = 10.8 / 10.5 * (0.9995 * 0.9998) / (1.0005 * 1.0002) - 1
    assert labels[3]["return_pct"] == pytest.approx(100 * net)
    assert labels[3]["excess_pct"] == pytest.approx(100 * net - 1)
    assert labels[10]["status"] == "pending"
    assert report["horizons"][0]["ci95_pct"] is None


@pytest.mark.parametrize(("field", "value", "expected"), [
    ("volume", 0, "suspended"), ("open", 11, "limit_up"), ("open", None, "missing"),
])
def test_unfilled_orders_remain_cash(field, value, expected):
    data = _data(6)
    data.loc[1, field] = value
    report = _simulation(data, [_signal()]).report(0, 6)
    assert report["entry_status"] == {expected: 1}
    assert report["fill_pct"] == 0 and report["portfolio"]["entries"] == 0
    assert report["horizons"][2]["samples"] == 0


def test_portfolio_does_not_reinvest_locked_capital_or_bypass_industry_cap():
    data = _data(13)
    data.loc[5, "price"] = 9
    data.loc[6, "volume"] = 0
    data.loc[7, "price"] = 10.5
    signals = [_signal(day=i) for i in range(8)]
    sim = _simulation(data, signals, cost_bps=0, slippage_bps=0)
    report = sim.report(0, 13, detail=True)
    portfolio = report["portfolio"]
    assert report["records"][0]["labels"][5]["status"] == "limit_down"
    assert portfolio["delayed_exit_days"] == 2 and portfolio["batches"] == 2
    assert portfolio["max_entry_industry_pct"] == 30
    assert portfolio["curve"][5]["cash"] == pytest.approx(0.7)
    assert portfolio["curve"][6]["nav"] == pytest.approx(0.7 + 0.3 * 10.5 / 10.01)
    assert portfolio["max_drawdown_pct"] < 0 and portfolio["annual_volatility_pct"] > 0


def test_missing_day_does_not_compress_calendar_or_release_cash():
    data = _data(8).drop(index=2)
    result = run_research(normalize_panel(data), "dual_low", Config(), recorded_rows=[_run(0)])
    assert result["coverage"]["missing_sessions"] == [DAYS[2]]
    segment = result["segments"]["exploratory"]
    assert segment["portfolio"]["status"] == "missing_path"
    assert segment["horizons"][1]["statuses"] == {"missing_path": 1}


def test_time_splits_purge_labels_and_exclude_test_rows():
    raw = _data(200)
    rows = [_run(i) for i in range(200)]
    rows += [_run(0), _run(0, hour=4), _run(1, code="000002")]
    args = dict(recorded_rows=rows, detail=True, validation_start=DAYS[100], test_start=DAYS[160])
    report = run_research(normalize_panel(raw), "dual_low", Config(), **args)
    assert report["test_reserved"] and "test" not in report["segments"]
    assert report["coverage"]["duplicate_runs"] == 1
    assert report["coverage"]["observed_sessions"] == 160
    assert report["segments"]["development"]["signals"] == 80
    assert report["segments"]["validation"]["signals"] == 40
    assert report["segments"]["development"]["records"][-1]["labels"][20]["end"] == DAYS[99]
    assert report["rolling"][0]["train_last_signal"] == DAYS[39]
    assert report["rolling"][-1]["forward"]["end"] == DAYS[159]
    raw.loc[raw.date >= DAYS[160], "price"] = 0
    mutated = run_research(normalize_panel(raw), "dual_low", Config(), **args)
    assert report["segments"] == mutated["segments"]
    assert report["rolling"] == mutated["rolling"]
    opened = run_research(normalize_panel(_data(200)), "dual_low", Config(), include_test=True, **args)
    assert opened["segments"]["test"]["start"] == DAYS[160]
    assert opened["segments"]["test"]["horizons"][-1]["samples"] == 20


def test_confidence_intervals_count_dates_not_correlated_picks():
    rows = [{"date": DAYS[0], "status": "filled", "return_pct": 1.0}] * 200
    assert summarize(rows, 5)["insufficient"]
    rows = [dict(rows[0], date=day) for day in DAYS[:30]]
    assert summarize(rows, 5)["ci95_pct"] == [1.0, 1.0]


def test_cli_summary_and_output(tmp_path, monkeypatch, capsys):
    from scripts.screening_backtest import main

    source = tmp_path / "history.csv"
    output = tmp_path / "out.json"
    _data(7).to_csv(source, index=False)
    monkeypatch.setenv("SCREENING_DATA_DIR", str(tmp_path))
    main(["--strategy", "dual_low", "--input", str(source), "--output", str(output), "--publish"])
    assert json.loads(capsys.readouterr().out)["mode"] == "replay"
    assert json.loads(output.read_text(encoding="utf8"))["segments"]["exploratory"]["records"]
    stock = {"market": "cn", "strategy": "dual_low"}
    attach_evidence(stock, tmp_path)
    evidence, = stock["strategy_evidence"]
    assert evidence["horizon"]["samples"] == 2
    assert "curve" not in evidence["portfolio"]
    foreign = {"market": "us", "strategy": "dual_low"}
    attach_evidence(foreign, tmp_path)
    assert "strategy_evidence" not in foreign


def test_recorded_cache_and_db_hand_off_preserve_saved_picks(monkeypatch, tmp_path):
    from src.config import Config as AppConfig
    from src.services.backtest_service import BacktestService
    from src.services.screening.research import publish_summary
    from src.services.screening_service import ScreeningService
    from src.storage import DatabaseManager, ScreeningRun

    monkeypatch.setenv("SCREENING_DATA_DIR", str(tmp_path))
    cache = tmp_path / "cache.json"
    frame = _data(2).tail(1).drop(columns=["date", "industry"]).assign(settlement=10)
    frame.attrs["snapshot_source"] = "sina"
    snapshot._write_last_good_snapshot(cache, frame)
    payload = json.loads(cache.read_text(encoding="utf8"))
    payload["created_at"] = f"{DAYS[1]}T08:00:00+00:00"
    cache.write_text(json.dumps(payload), encoding="utf8")
    panel = archive.recorded_cache_panel(cache)
    assert sorted(set(panel.date)) == DAYS[:2]
    created, result = _run(0)
    saved = {**result, "strategy": "dual_low", "market": "cn"}
    DatabaseManager.reset_instance()
    try:
        db = DatabaseManager(db_url="sqlite:///:memory:")
        assert db.save_screening_run(saved) == 1
        with db.get_session() as session:
            session.query(ScreeningRun).one().created_at = created
            session.commit()
        report = BacktestService(db).evaluate_screening_runs(panel, "dual_low", Config(), detail=True)
        assert report["mode"] == "recorded"
        assert report["ranking_modes"] == {"llm": 1}
        record, = report["segments"]["exploratory"]["records"]
        assert record["entry_open"] == pytest.approx(10.01)
        assert record["labels"][1]["status"] == "mark"
        assert record["industry"] == "银行"
        publish_summary(tmp_path, report)
        detail = ScreeningService(AppConfig(screening_enabled=True), db_manager=db).history_detail("run-0")
        assert detail["result"]["strategy_evidence"][0]["horizon"]["samples"] == 0
        assert "strategy_evidence" not in db.get_screening_run("run-0")["result"]
    finally:
        DatabaseManager.reset_instance()
    payload["created_at"] = f"{DAYS[1]}T06:00:00+00:00"
    cache.write_text(json.dumps(payload), encoding="utf8")
    with pytest.raises(ValueError, match="post-close"):
        archive.recorded_cache_panel(cache)


def test_explicit_limits_and_adjusted_reference_price():
    data = _data(6)
    data.loc[1, ["open", "price", "up_limit"]] = [11, 11, 12]
    data.loc[2:, "price"] = 5.5
    data.loc[2, "pre_close"] = 5.5
    report = _simulation(data, [_signal()], cost_bps=0, slippage_bps=0).report(0, 6)
    assert report["entry_status"] == {"filled": 1}
    assert report["horizons"][2]["mean_pct"] == 0
    assert report["portfolio"]["return_pct"] == 0


def test_duplicate_panel_and_unavailable_calendar_are_rejected(monkeypatch):
    with pytest.raises(ValueError, match="duplicate"):
        normalize_panel(pd.concat([_data(1), _data(1)]))
    monkeypatch.setattr(archive, "get_trading_dates", lambda *args: None)
    with pytest.raises(ValueError, match="sessions"):
        run_research(normalize_panel(_data(2)), "dual_low", Config())


def test_automatic_holdout_and_recorded_mismatch():
    raw = _data(150)
    created, candidate = _run(0)
    candidate["candidates"][0]["price"] = 1
    report = run_research(normalize_panel(raw), "dual_low", Config(), recorded_rows=[(created, candidate)])
    assert report["test_start"] == DAYS[120]
    assert report["segments"]["validation"]["start"] == DAYS[90]
    assert report["coverage"]["unverified_runs"] == 1
    assert report["segments"]["development"]["signals"] == 0


def test_final_industry_resolution_cannot_bypass_cap(monkeypatch):
    from src.config import Config as AppConfig
    from src.services import screening_service

    monkeypatch.setattr(screening_service, "_get_screening_status_snapshot", lambda: ({}, True, None))
    items = [{"code": code, "industry": "银行" if i < 2 else ""} for i, code in enumerate(
        ["000001", "000002", "000003", "000004"]
    )]
    result = {"candidates": items, "snapshot_meta": {"industry_exposure": {}, "industry_limit": 2}}
    monkeypatch.setattr(screening_service, "_call_screening_screen", lambda *args, **kwargs: result)

    def enrich(candidates, **kwargs):
        candidates[2]["industry"] = "股份制银行"
        return candidates, {}

    monkeypatch.setattr(screening_service, "_enrich_candidates_with_dsa", enrich)
    service = screening_service.ScreeningService(AppConfig(screening_enabled=True))
    response = service.screen(strategy="dual_low", market="cn", max_results=4)
    assert [p["code"] for p in response["candidates"]] == ["000001", "000002", "000004"]
    assert response["snapshot_meta"]["industry_exposure"]["counts"] == {"银行": 2, "未知": 1}
