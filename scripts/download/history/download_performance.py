"""Offline download persistence measurements on disposable, synthetic databases."""

from __future__ import annotations

from scripts.core.paths import PROJECT_ROOT as TOOL_ROOT

from trader.infra.sqlite_policy import SqliteIoPolicy

import argparse
import json
import os
import resource
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from trader.download.infra.company_facts_index import SQLiteCompanyFactsIndex
from trader.download.infra.company_facts_reader import SQLiteCompanyEvidenceReader
from trader.download.infra.history_control_index import HistoryControlIndex
from trader.download.infra.history_download_index import HistoryDownloadIndex
from trader.recommendation.domain.market.history_metrics import BuildHistoryContext, DailyBar, PriceAdjustment
from trader.infra.sqlite_connection import SqliteConnectionOptions, SqliteSession, SqliteTransaction
from trader.recommendation.infra.settings.loading import LoadStrategySettings
from trader.infra.settings.models import CompanyPreloadSettings
from trader.recommendation.infra.market_data.published_company_research import PublishedCompanyResearch

from scripts.core.reporting import emit_report
from scripts.infra.database.company_measurement_inputs import BuildCompanyMeasurementInputs

_PROJECT_ROOT = TOOL_ROOT


def _measure(root: Path, *, sqlite_policy: SqliteIoPolicy, preload_settings: CompanyPreloadSettings) -> dict[str, float | int]:
    usage_before = resource.getrusage(resource.RUSAGE_SELF)
    now = datetime(2026, 10, 18, 9, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
    strategy = LoadStrategySettings(_PROJECT_ROOT / "config/strategy.json")
    company_policy = strategy.company_scoring
    codes = tuple(str(600000 + offset) for offset in range(4402))
    index = SQLiteCompanyFactsIndex(
        root / "company_published.sqlite3",
        event_policy=company_policy.events, sqlite_policy=sqlite_policy,
    )
    index.initialize()
    started = time.monotonic()
    inputs = BuildCompanyMeasurementInputs(codes, now, index.extraction_hash, include_risks=True)
    prepare_inputs = time.monotonic() - started
    started = time.monotonic()
    head = index.publish(inputs.facts, dict(inputs.sources), None, now, receipts=inputs.receipts, field_results=()).identity
    publish = time.monotonic() - started
    reader = SQLiteCompanyEvidenceReader(index.path, event_policy=company_policy.events, sqlite_policy=sqlite_policy)
    started = time.monotonic()
    cold = reader.read(codes)
    cold_read = time.monotonic() - started
    started = time.monotonic()
    assert reader.read(codes) == cold
    warm_read = time.monotonic() - started
    started = time.monotonic()
    index.publish((), {}, head, now + timedelta(minutes=1), field_results=())
    repeat_publish = time.monotonic() - started
    assert len(reader.read(codes)) == len(cold)
    with SqliteSession(index.path, SqliteConnectionOptions(read_only=True), sqlite_policy=sqlite_policy) as connection:
        publication_bytes = connection.run("SELECT SUM(pgsize) FROM dbstat").require_one()[0]
    started = time.monotonic()
    reader.read(codes)
    decode = time.monotonic() - started
    del cold
    research = PublishedCompanyResearch(
        reader,
        wall_clock=lambda: now + timedelta(minutes=1),
        open_dates=lambda: tuple((now + timedelta(days=offset)).date() for offset in range(-5, 5)),
        monotonic=time.monotonic,
        company_policy=company_policy,
        preload_settings=preload_settings,
        financial_max_age_days=strategy.long_research.financial_max_age_days,
    )
    started = time.monotonic()
    research.initialize(codes, cancelled=lambda: False)
    preload = time.monotonic() - started
    assert research.status().entries == len(codes)
    started = time.monotonic()
    assert len(research.load(codes, now + timedelta(minutes=1), include_structured=True)) == len(codes)
    memory_read = time.monotonic() - started
    bars = tuple(
        DailyBar(
            (now.date() - timedelta(days=251 - offset)).isoformat(),
            10,
            10 + offset / 1000,
            11,
            9,
            1000,
            10000,
            0.1,
            adjustment=PriceAdjustment.QFQ,
            source="fixture",
        )
        for offset in range(251)
    )
    started = time.monotonic()
    for _ in codes:
        BuildHistoryContext(bars, lookback_sessions=251)
    derive = time.monotonic() - started
    gaps = HistoryDownloadIndex(root / "catalog.sqlite3", sqlite_policy=sqlite_policy)
    HistoryControlIndex(root / "catalog.sqlite3", sqlite_policy=sqlite_policy).initialize()
    with SqliteSession(root / "catalog.sqlite3", sqlite_policy=sqlite_policy) as connection, SqliteTransaction(connection):
        connection.run_many("INSERT INTO download_gaps VALUES(?,?)", ((code, "2026-10-16") for code in codes))
    started = time.monotonic()
    # Reproduce the retired per-stock connection/query workload, only on this fixture.
    all_gaps = 0
    for code in codes:
        with SqliteSession(root / "catalog.sqlite3", sqlite_policy=sqlite_policy) as connection:
            all_gaps += len(
                connection.run(
                    "SELECT gap.trade_date,unusable.checked_cutoff FROM download_gaps gap "
                    "LEFT JOIN download_qfq_unusable unusable ON unusable.code=gap.code AND unusable.trade_date=gap.trade_date "
                    "WHERE gap.code=? ORDER BY gap.trade_date",
                    (code,),
                ).fetchall()
            )
    individual = time.monotonic() - started
    started = time.monotonic()
    batched = gaps.gaps_by_code((now.date(),))
    batch = time.monotonic() - started
    assert all_gaps == sum(len(days) for days in batched.values()) == len(codes)
    return {
        "company_typed_inputs_seconds": prepare_inputs,
        "company_formal_publish_seconds": publish,
        "company_read_cold_seconds": cold_read,
        "company_read_warm_seconds": warm_read,
        "company_empty_commit_seconds": repeat_publish,
        "company_decode_seconds": decode,
        "company_startup_preload_seconds": preload,
        "company_memory_read_seconds": memory_read,
        "history_derive_seconds": derive,
        "gap_individual_seconds": individual,
        "gap_batch_seconds": batch,
        "stocks": len(codes),
        "physical_http_requests": 0,
        "peak_rss_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        * (1 if sys.platform == "darwin" else 1024),
        "major_page_faults": resource.getrusage(resource.RUSAGE_SELF).ru_majflt - usage_before.ru_majflt,
        "publication_bytes": publication_bytes,
    }


def _compare(baseline: Path, runtime_config: Path = TOOL_ROOT / "config/runtime.json") -> dict[str, object]:
    current = TOOL_ROOT
    baseline = baseline.resolve(strict=True)
    if baseline == current or current in baseline.parents or not (baseline / "src/trader").is_dir():
        raise ValueError("baseline must be an isolated checkout outside the active repository")
    runs: dict[str, list[dict[str, float]]] = {"baseline": [], "candidate": []}
    for number in range(5):
        order = ("baseline", "candidate") if number % 2 == 0 else ("candidate", "baseline")
        for label in order:
            checkout = baseline if label == "baseline" else current
            completed = subprocess.run(
                [sys.executable, str(current / "scripts/tools.py"), "--internal-worker", 'scripts.download.history.download_performance', "--", "--rounds", "1", "--runtime-config", str(runtime_config)],
                cwd=checkout,
                env={**os.environ, "PYTHONPATH": str(checkout / "src"), "PYTHONHASHSEED": "0"},
                capture_output=True,
                text=True,
                timeout=120,
                check=True,
            )
            runs[label].append(json.loads(completed.stdout)["summary"]["medians"])
    comparison = [
        {
            "metric": key,
            "baseline_median": median(run[key] for run in runs["baseline"]),
            "candidate_median": median(run[key] for run in runs["candidate"]),
            "median_paired_ratio": median(
                after[key] / before[key] for before, after in zip(runs["baseline"], runs["candidate"], strict=True)
            )
            if all(run[key] for run in runs["baseline"])
            else None,
        }
        for key in runs["baseline"][0]
    ]
    return {
        "status": "passed",
        "summary": {
            "fixture": True,
            "rounds": 5,
            "comparison": comparison,
            "runs": runs,
            "cache_policy": "fresh process and synthetic database; warm operating-system cache; alternating order",
            "acceptance": "measurement only; production latency and RSS gates require the production workload",
            "company_measurement_scope": "synthetic_typed_inputs_and_formal_writer_only; no source, PDF or extraction",
        },
        "findings": [],
    }


def Main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-checkout", type=Path)
    parser.add_argument("--st-checkpoint-comparison", action="store_true")
    parser.add_argument("--runtime-config", type=Path, default=TOOL_ROOT / "config/runtime.json")
    parser.add_argument("--rounds", type=int, choices=(1, 3), default=3)
    args = parser.parse_args()
    from trader.bootstrap import BuildSqlitePolicy
    from trader.infra.settings import LoadRuntimeSettings
    settings = LoadRuntimeSettings(args.runtime_config)
    sqlite_policy = BuildSqlitePolicy(settings)
    if args.st_checkpoint_comparison:
        from scripts.download.history.st_checkpoint_comparison import CompareStCheckpoints

        comparison = CompareStCheckpoints(sqlite_policy)
        emit_report(comparison)
        return 0 if comparison["status"] == "passed" else 1
    if args.baseline_checkout is not None:
        emit_report(_compare(args.baseline_checkout, args.runtime_config))
        return 0
    rounds = []
    for _ in range(args.rounds):
        with TemporaryDirectory(prefix="trader-download-perf-") as directory:
            rounds.append(_measure(Path(directory), sqlite_policy=sqlite_policy, preload_settings=settings.pipeline.company_preload))
    summary = {key: round(median(float(result[key]) for result in rounds), 6) for key in rounds[0]}
    emit_report(
        {
            "status": "passed",
            "summary": {"fixture": True, "rounds": args.rounds, "medians": summary,
                        "company_measurement_scope": "synthetic_typed_inputs_and_formal_writer_only; no source, PDF or extraction"},
            "findings": [],
        }
    )
    return 0
