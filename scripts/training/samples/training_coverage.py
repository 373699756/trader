"""Read-only coverage audit of the current named sample format."""

from __future__ import annotations

import argparse
import math
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from scripts.core.reporting import EmitReport
from trader.download.domain.current_industry import CurrentIndustrySnapshot
from trader.infra.settings import LoadRuntimeSettings
from trader.infra.sqlite_codec import DecodeDate, EncodeDate
from trader.infra.sqlite_connection import SQLiteConnection, SQLiteConnectionOptions, SQLiteSession
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.training.infra.d25.labels import VerifiedD25Close
from trader.training.infra.history.history_training_input import SQLiteHistoryTrainingInputSnapshot
from trader.training.infra.sample_schema import D25_CLASS_COLUMN


def _audit(path: Path, *, sqlite_policy: SQLiteIoPolicy) -> dict[str, object]:
    with SQLiteSession(path, SQLiteConnectionOptions(read_only=True, timeout_seconds=10, cache_kib=8192), sqlite_policy=sqlite_policy) as connection:
        connection.run("PRAGMA query_only=ON")
        connection.run("PRAGMA cache_size=-8192")
        _require_sample_format(connection)
        return _audit_statistics(connection)


def _require_sample_format(connection: SQLiteConnection) -> None:
    required = {"samples", "sample_contract", "sample_split_dates", "sample_statistics", "sample_day_diagnostics"}
    actual = {row[0] for row in connection.run("SELECT name FROM sqlite_master WHERE type='table'")}
    targets = {row[1] for row in connection.run("PRAGMA table_info(samples)") if row[1].startswith("target_")}
    if not required.issubset(actual) or targets != {D25_CLASS_COLUMN}:
        raise ValueError("training_sample_format_requires_rebuild")


def _audit_statistics(connection: SQLiteConnection) -> dict[str, object]:
    rows = connection.run(
        "SELECT d.trade_date,d.split_name,"
        "COALESCE(SUM(CASE WHEN s.target='rows' THEN s.sample_count END),0),"
        "COALESCE(SUM(CASE WHEN s.target=? THEN s.sample_count END),0) "
        "FROM sample_split_dates d LEFT JOIN sample_statistics s ON s.trade_date=d.trade_date "
        "GROUP BY d.trade_date ORDER BY d.trade_date", (D25_CLASS_COLUMN,),
    ).fetchall()
    missing = [
        {"date": DecodeDate(day).isoformat(), "partition": partition, "sample_rows": samples, "d25_rows": d25}
        for day, partition, samples, d25 in rows
        if not d25
    ]
    projected = []
    for partition, expected, diagnosed, d25_dates, d25_rows in connection.run(
        "SELECT d.split_name,COUNT(*),COUNT(g.trade_date),"
        "SUM(CASE WHEN g.candidate_count>g.missing_t2+g.missing_t3+g.missing_t4+g.missing_t5 THEN 1 ELSE 0 END),"
        "SUM(MAX(0,COALESCE(g.candidate_count-g.missing_t2-g.missing_t3-g.missing_t4-g.missing_t5,0))) "
        "FROM sample_split_dates d LEFT JOIN sample_day_diagnostics g ON g.trade_date=d.trade_date "
        "GROUP BY d.split_name ORDER BY MIN(d.trade_date)"
    ):
        projected.append(
            {
                "partition": partition,
                "expected_dates": expected,
                "diagnosed_dates": diagnosed,
                "minimum_effective_d25_dates": d25_dates,
                "minimum_eligible_d25_rows": d25_rows,
            }
        )
    return {
        "expected_dates": len(rows),
        "missing": missing,
        "observed_label_contract": D25_CLASS_COLUMN,
        "observed_label_projection": projected,
        "projection_is_training_result": False,
    }


def _trace_labels(
    history: Path, path: Path, signal: date, *,
    industry_snapshot: CurrentIndustrySnapshot, sqlite_policy: SQLiteIoPolicy,
) -> dict[str, object]:
    source = SQLiteHistoryTrainingInputSnapshot.open(
        history, industry_snapshot=industry_snapshot, sqlite_policy=sqlite_policy,
    )
    calendar = source.snapshot.calendar.open_dates
    position = calendar.index(signal)
    future = calendar[position + 2 : position + 6]
    if len(future) != 4:
        raise ValueError("training_label_probe_requires_mature_signal")
    with SQLiteSession(path, SQLiteConnectionOptions(read_only=True, timeout_seconds=10, cache_kib=8192), sqlite_policy=sqlite_policy) as connection:
        _require_sample_format(connection)
        codes = frozenset(
            str(row[0])
            for row in connection.run(
                "SELECT code FROM samples WHERE trade_date=?", (EncodeDate(signal),)
            )
        )
    if not codes:
        raise ValueError("training_label_probe_requires_d25_population")
    records = tuple(row for row in source.iter_training_rows(frozenset(future)) if row.code in codes)
    horizons = []
    for horizon, day in enumerate(future, 2):
        rows = tuple(row for row in records if row.trade_date == day)
        unavailable = tuple(
            row
            for row in rows
            if (close := VerifiedD25Close(row)) is None or not math.isfinite(close) or close <= 0
        )
        horizons.append(
            {
                "horizon": horizon,
                "date": day.isoformat(),
                "population": len(codes),
                "absent_rows": len(codes) - len(rows),
                "unusable_source_rows": len(unavailable),
                "source_statuses": dict(Counter(row.cell_status or "complete" for row in unavailable)),
            }
        )
    return {
        "signal_date": signal.isoformat(),
        "population": len(codes),
        "horizons": horizons,
        "source_data_writes": 0,
        "price_scan_passes": 1,
        "interpretation": "d25_sample_population_and_verified_closes_t2_through_t5",
    }


def Main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--signal-date", type=date.fromisoformat)
    args = parser.parse_args()
    from trader.bootstrap import BuildSQLitePolicy, ReadIndustrySnapshot
    sqlite_policy = BuildSQLitePolicy(LoadRuntimeSettings(args.config))
    paths = LoadRuntimeSettings(args.config).data_paths
    if args.signal_date is not None:
        EmitReport(
            {
                "status": "degraded",
                "summary": _trace_labels(
                    paths.history, paths.samples / "v5/samples.sqlite3", args.signal_date,
                    industry_snapshot=ReadIndustrySnapshot(paths.reference, datetime.now(ZoneInfo("Asia/Shanghai")), sqlite_policy),
                    sqlite_policy=sqlite_policy,
                ),
            }
        )
        return 0
    profiles = []
    for profile in ("v2", "v3", "v5"):
        path = paths.samples / profile / "samples.sqlite3"
        if path.is_file():
            profiles.append({"profile": profile, **_audit(path, sqlite_policy=sqlite_policy)})
    EmitReport(
        {
            "status": "degraded" if not profiles or any(item["missing"] for item in profiles) else "passed",
            "summary": {"profiles": profiles, "source_data_writes": 0},
        }
    )
    return 0
