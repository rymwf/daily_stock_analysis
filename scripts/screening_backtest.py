"""Offline screening research. Run from the project root with python -m scripts.screening_backtest."""

from __future__ import annotations

import argparse
import json
from datetime import date
from pathlib import Path

from src.services.screening.archive import read_panel, recorded_cache_panel
from src.services.screening.config import Config, resolve_screening_env
from src.services.screening.evaluation import Assumptions
from src.services.screening.research import publish_summary, run_research
from src.services.screening_service import (
    DSA_SCREENING_LLM_CANDIDATE_MULTIPLIER, _resolve_dsa_llm_max_candidates, _resolve_screening_data_dir,
)


def main(argv=None):
    parser = argparse.ArgumentParser(description="回放 A 股确定性筛选或跟踪已保存的选股信号")
    parser.add_argument("--strategy", required=True, help="内置 A 股策略名，例如 dual_low")
    parser.add_argument("--input", type=Path, help="按交易日和股票排列的 CSV[.gz]，默认读取盘后归档")
    parser.add_argument("--recorded", action="store_true", help="使用数据库中当时保存的选股名单")
    parser.add_argument("--max-output", type=int, default=5, help="回放每日入选上限，默认 5")
    parser.add_argument("--validation-start", type=date.fromisoformat, help="固定验证段首个交易日 YYYY-MM-DD")
    parser.add_argument("--test-start", type=date.fromisoformat, help="固定测试段首个交易日 YYYY-MM-DD")
    parser.add_argument("--include-test", action="store_true", help="冻结参数后打开预留测试段")
    parser.add_argument("--slippage-bps", type=float, default=5, help="单边滑点，基点")
    parser.add_argument("--industry-weight", type=float, default=0.30, help="组合建仓时的行业权重上限 (0, 1]")
    parser.add_argument("--output", type=Path, help="另存含逐笔标签和资金曲线的 JSON")
    parser.add_argument("--publish", action="store_true", help="更新本地选股页的该策略研究摘要")
    args = parser.parse_args(argv)
    env = resolve_screening_env()
    root = _resolve_screening_data_dir(env)
    defaults = {
        "SCREENING_DATA_DIR": str(root),
        "LLM_CANDIDATE_MULTIPLIER": str(DSA_SCREENING_LLM_CANDIDATE_MULTIPLIER),
        "LLM_MAX_CANDIDATES": str(_resolve_dsa_llm_max_candidates(args.max_output)),
    }
    config = Config.from_env(overrides={k: v for k, v in defaults.items() if not env.get(k)})
    try:
        directory = root / "archive"
        if args.recorded and args.input is None and not any(directory.glob("*.csv.gz")):
            panel = recorded_cache_panel(config.fallback_snapshot_path)
        else:
            panel = read_panel(args.input or directory)
        evaluate = run_research
        if args.recorded:
            from src.services.backtest_service import BacktestService
            evaluate = BacktestService().evaluate_screening_runs
        report = evaluate(
            panel, args.strategy, config, max_output=args.max_output,
            costs=Assumptions(config.evaluation_cost_bps, args.slippage_bps, args.industry_weight),
            validation_start=args.validation_start, test_start=args.test_start,
            include_test=args.include_test, detail=bool(args.output),
        )
        if args.output:
            with args.output.open("x", encoding="utf-8") as stream:
                json.dump(report, stream, ensure_ascii=False, default=str, allow_nan=False)
        if args.publish:
            publish_summary(root, report)
        for segment in report["segments"].values():
            segment.pop("records", None)
            segment["portfolio"].pop("curve", None)
        print(json.dumps(report, ensure_ascii=False, default=str, indent=2, allow_nan=False))
    except (ValueError, OSError, RuntimeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
