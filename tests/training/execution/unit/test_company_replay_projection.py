"""Report the blind decision before settlement and preserve its evidence on partial reads."""

from __future__ import annotations

import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

from trader.recommendation.domain.publication.models import Strategy
from trader.training.application.company_replay import (
    BlindReplayDay,
    CompanyReplayInputAudit,
    CompanyReplayReport,
    ReplaySeatChange,
)
from trader.training.domain.evaluation.company_replay import CompanyReplayRejection, CompanyReplaySelection
from trader.training.entrypoints.company_replay_projection import ProjectCompanyReplayReport

_DAY = date(2026, 12, 22)
_PUBLICATION = datetime(2026, 12, 22, 13, 14, 12, 345, tzinfo=ZoneInfo("Asia/Shanghai"))


def test_blind_report_preserves_seat_order_replacements_action_changes_and_publication_receipts() -> None:
    audit = CompanyReplayInputAudit(
        _DAY, "v3", Strategy.D25, (), freeze_hash="a" * 64, record_hash="b" * 64,
        replay_digest="c" * 64, local_event_hash="d" * 64,
    )
    day = BlindReplayDay(
        trade_date=_DAY,
        signal_identity="signal",
        config_identity="config",
        model_identity="model",
        current_company="current",
        current_published_at=_PUBLICATION,
        candidate_company="candidate",
        candidate_published_at=_PUBLICATION.replace(hour=14),
        benchmark_count=2500,
        benchmark_sha256="e" * 64,
        selections=(
            CompanyReplaySelection("baseline", ("600001", "000001"), ("600001",)),
            CompanyReplaySelection(
                "risk", ("000001", "300001"), ("300001",),
                (CompanyReplayRejection("600001", ("pledge", "unlock")),),
            ),
            CompanyReplaySelection("financial", ("600001", "000001"), ("600001", "000001")),
            CompanyReplaySelection("combined", (), ()),
        ),
        changes=(
            ReplaySeatChange("risk", "600001", 1, None, "executable", None, (), ("pledge", "unlock")),
            ReplaySeatChange("risk", "300001", None, 2, None, "executable", ("rank",), ()),
            ReplaySeatChange("financial", "000001", 2, 2, "observe", "executable", ("score",), ()),
        ),
    )
    report = CompanyReplayReport(
        "point_in_time_blind_completed", "point_in_time", "v3", Strategy.D25, 100, (),
        input_audits=(audit,), blind_days=(day,), replays_sha256="f" * 64,
    )
    payload = json.loads(json.dumps(ProjectCompanyReplayReport(report)))
    assert payload["status"] == "point_in_time_blind_completed"
    assert payload["replays_sha256"] == "f" * 64
    assert payload["diagnostics"] is None
    assert payload["quality_accepted"] is payload["terminal_holdout_opened"] is payload["production_authority"] is False
    (receipt,) = payload["input_audits"]
    assert receipt["freeze_hash"] == "a" * 64 and receipt["record_hash"] == "b" * 64
    assert receipt["replay_digest"] == "c" * 64 and receipt["local_event_hash"] == "d" * 64
    assert receipt["replay_issue"] is None
    assert payload["blind_days"] == [{
        "trade_date": "2026-12-22",
        "signal_identity": "signal",
        "config_identity": "config",
        "model_identity": "model",
        "current_company": "current",
        "current_published_at": "2026-12-22T13:14:12.000345+08:00",
        "candidate_company": "candidate",
        "candidate_published_at": "2026-12-22T14:14:12.000345+08:00",
        "benchmark_count": 2500,
        "benchmark_sha256": "e" * 64,
        "selections": [
            {"arm": "baseline", "fixed": ["600001", "000001"], "executable": ["600001"], "rejections": []},
            {
                "arm": "risk", "fixed": ["000001", "300001"], "executable": ["300001"],
                "rejections": [{"code": "600001", "reasons": ["pledge", "unlock"]}],
            },
            {
                "arm": "financial", "fixed": ["600001", "000001"], "executable": ["600001", "000001"],
                "rejections": [],
            },
            {"arm": "combined", "fixed": [], "executable": [], "rejections": []},
        ],
        "changes": [
            {
                "arm": "risk", "code": "600001", "before_rank": 1, "after_rank": None,
                "before_action": "executable", "after_action": None,
                "before_reasons": [], "after_reasons": ["pledge", "unlock"],
            },
            {
                "arm": "risk", "code": "300001", "before_rank": None, "after_rank": 2,
                "before_action": None, "after_action": "executable",
                "before_reasons": ["rank"], "after_reasons": [],
            },
            {
                "arm": "financial", "code": "000001", "before_rank": 2, "after_rank": 2,
                "before_action": "observe", "after_action": "executable",
                "before_reasons": ["score"], "after_reasons": [],
            },
        ],
    }]


def test_missing_replay_evidence_keeps_issues_without_inventing_a_digest_or_seats() -> None:
    audit = CompanyReplayInputAudit(_DAY, "v1", Strategy.TOMORROW, (), replay_issue="capture_missing")
    report = CompanyReplayReport(
        "historical_data_insufficient", "point_in_time", "v1", Strategy.TOMORROW, 500, ("capture_missing",),
        input_audits=(audit,),
    )
    payload = json.loads(json.dumps(ProjectCompanyReplayReport(report)))
    assert payload["blind_days"] == [] and payload["replays_sha256"] is None
    assert payload["diagnostics"] is None and payload["failure_reasons"] == ["capture_missing"]
    (receipt,) = payload["input_audits"]
    assert receipt["replay_issue"] == "capture_missing"
    assert receipt["replay_digest"] is None and receipt["local_event_hash"] is None
