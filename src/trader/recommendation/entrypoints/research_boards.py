"""Closed-session replay. Writing a new daily candidate requires explicit --save."""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import date
from pathlib import Path

from trader.download.entrypoints.v8_panel import ExecutePanel
from trader.infra.serialization.canonical_codec import EncodeCanonicalValue
from trader.infra.settings import RuntimeSettings
from trader.infra.signal_cancellation import ManualCancellation
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.v8_inference import InstallV8Weights


def AddBoardParser(subparsers: argparse._SubParsersAction) -> None:
    train = subparsers.add_parser("train-v9", help="Fit one independent V9 strategy on published local bars.")
    train.add_argument("strategy", choices=("tomorrow", "d25"))
    train.add_argument("--root", type=Path, help="Candidate root, defaults to data/research/candidates.")
    weights = subparsers.add_parser("v8-weights", help="Verify and install a local M-2-M checkpoint once.")
    weights.add_argument("--source", type=Path, required=True)
    weights.add_argument("--root", type=Path, help="Candidate root, defaults to data/research/candidates.")
    parser = subparsers.add_parser("research-boards", help="Read or reconstruct one closed research board offline.")
    parser.add_argument("--date", type=date.fromisoformat, required=True, metavar="YYYY-MM-DD")
    parser.add_argument("--lane", choices=("v6", "v8", "v9"), required=True)
    parser.add_argument("--strategy", choices=("tomorrow", "d25"), help="Required for V6 and V9.")
    parser.add_argument("--compare-v6", action="store_true", help="Compare four V6 selections on one closed pool.")
    parser.add_argument("--root", type=Path, help="Candidate root containing panels, weights and separate results.")
    parser.add_argument("--weights", type=Path, help="Local M-2-M checkpoint for V8 only.")
    parser.add_argument("--full-panel", action="store_true", help="Compare the full V8 panel offline without saving.")
    parser.add_argument("--save", action="store_true", help="Persist once, never replace an existing result.")


def ExecuteBoards(args: argparse.Namespace, runtime: RuntimeSettings) -> int:
    from trader.bootstrap import BuildBoardReplay, OpenExternalHttp
    from trader.recommendation.infra.derived_boards import BoardFailure

    try:
        if args.command == "v8-weights":
            InstallV8Weights(args.source, args.root or runtime.data_paths.root / "research" / "candidates")
            print(json.dumps({"status": "verified", "lane": "v8"}))
            return 0
        engine, dates = BuildBoardReplay(runtime, args.root)
        if args.command == "train-v9":
            with ManualCancellation(timeout_seconds=runtime.pipeline.shutdown_timeout_seconds) as cancelled:
                def check() -> None:
                    if cancelled.is_set():
                        raise InterruptedError("v9_cancelled")

                receipt = engine.v9.train(Strategy(args.strategy), check)
            print(json.dumps({"status": "trained", "lane": "v9", "result": EncodeCanonicalValue(receipt)}))
            return 0
        day: date = args.date
        if day not in dates:
            raise ValueError("board_calendar_missing")
        if args.command == "v8-panel":
            return ExecutePanel(
                args, runtime, dates, engine.now, OpenExternalHttp,
                factors_path=engine.factors_path, sqlite_policy=engine.sqlite_policy,
            )
        if args.compare_v6 and (args.lane != "v6" or args.save):
            raise ValueError("v6_comparison_read_only")
        if args.lane in ("v6", "v9"):
            if args.strategy is None or args.weights is not None or args.full_panel:
                raise ValueError(f"{args.lane}_requires_strategy_only")
            strategy = Strategy(args.strategy)
            if args.compare_v6:
                result = EncodeCanonicalValue(engine.compare_v6(strategy, day))
            elif args.lane == "v9":
                result = EncodeCanonicalValue(engine.closed_v9(strategy, dates[:dates.index(day) + 1], save=args.save))
            else:
                result = EncodeCanonicalValue(engine.closed_v6(strategy, day, save=args.save))
        else:
            if args.strategy is not None:
                raise ValueError("v8_daily_only")
            window = dates[:dates.index(day) + 1]
            if args.full_panel and args.save:
                raise ValueError("v8_comparison_read_only")
            result = EncodeCanonicalValue(
                engine.compare_v8_panel(window, weights=args.weights) if args.full_panel
                else engine.closed_v8(window, save=args.save, weights=args.weights)
            )
        print(json.dumps({"status": "closed", "lane": args.lane, "result": result}, ensure_ascii=False, sort_keys=True))
        return 0
    except (KeyboardInterrupt, InterruptedError):
        print(json.dumps({"status": "cancelled"}))
        return 130
    except (OSError, RuntimeError, ValueError, sqlite3.Error, ArithmeticError) as error:
        print(json.dumps({"status": "failed", "failure": BoardFailure(error), "category": type(error).__name__}))
        return 1


__all__ = ["AddBoardParser", "ExecuteBoards"]
