"""Automated prediction receipts must survive restarts without changing a prior signal."""

import argparse
import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader import bootstrap
from trader.infra.process_lock import ProcessLockError
from trader.recommendation.domain.outcomes.prediction_target import (
    PredictionTarget,
    PredictionTargets,
    ProfilePredictionTargets,
)
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS
from trader.training.application.company_replay import (
    CompanyCaptureError,
    CompanyCaptureReport,
    FallbackPredictionReview,
    FallbackVerification,
)
from trader.training.application.daily_predictions import DailyPredictionReport, PredictionGroup, RunDailyPredictions
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.domain.evaluation.company_replay import (
    COMPANY_REPLAY_ARMS,
    CompanyReplaySelection,
    FallbackPrediction,
)
from trader.training.domain.model_publication import ModelPublicationIdentity
from trader.training.entrypoints.research_evidence import AddResearchEvidenceParsers, RunResearchEvidence
from trader.training.infra.research.company_replay_evidence import PredictionLockName
from trader.training.infra.research.prediction_journal import PredictionJournal, PredictionJournalLock

_AT = datetime(2026, 12, 31, 14, tzinfo=ZoneInfo("Asia/Shanghai"))
_NEXT = date(2027, 1, 4)
_LATER = tuple(date(2027, 1, day) for day in range(5, 9))
_PAIR = ProfilePredictionTargets(PredictionTarget(Strategy.TOMORROW, 500), PredictionTarget(Strategy.D25, 100))
_TARGETS = PredictionTargets(_PAIR, _PAIR, _PAIR, _PAIR)


class _Source:
    at = _AT
    captures = 0
    locks = 0
    checks = 0
    partial = True

    def is_trading_day(self, day: date) -> bool:
        return day == _AT.date()

    def capture(self, directory: Path) -> CompanyCaptureReport:
        self.captures += 1
        return CompanyCaptureReport(
            _AT.date(), _AT, _AT, "c" * 64, "d" * 64, 7, _LATER[-1], (_NEXT,), _LATER, "a" * 64, "b" * 64,
            tuple(ModelPublicationIdentity(profile, strategy, "1"*64, "2"*64, _AT.date(), "3"*64, "4"*64, "1"*64)
                  for profile in SCORING_PROFILE_IDS for strategy in (Strategy.TOMORROW, Strategy.D25)),
        )

    def lock(self, group: PredictionGroup) -> FallbackVerification:
        directory, day, profile, target = group.session.directory, group.session.day, group.profile, group.target
        self.locks += 1
        path = directory / "signals" / f"{day}-{profile}-{target.strategy.value}"
        path.mkdir(parents=True)
        raw = json.dumps({
            "profile": profile, "strategy": target.strategy.value, "locked_at": self.at.isoformat(),
            "selections": [{"arm": arm, "fixed": ["600001"]} for arm in COMPANY_REPLAY_ARMS],
        }).encode()
        (path / PredictionLockName(day, profile, target.strategy)).write_bytes(raw)
        return FallbackVerification(
            None, prediction_dates=(_NEXT,) if target.strategy is Strategy.TOMORROW else _LATER,
            prediction_review=FallbackPredictionReview(self.at, sha256(raw).hexdigest()),
        )

    def check(self, group: PredictionGroup, lock_sha256: str) -> FallbackVerification:
        self.checks += 1
        assert group.target == _PAIR.tomorrow and group.session.adoption == "d" * 64
        price = FallbackPrediction("600001", None, None, None) if self.partial else FallbackPrediction("600001", True, 5., False)
        return FallbackVerification(
            None, prediction_dates=(_NEXT,),
            selections=tuple(CompanyReplaySelection(arm, ("600001",), ()) for arm in COMPANY_REPLAY_ARMS),
            prediction_review=FallbackPredictionReview(
                _AT + timedelta(hours=1), lock_sha256, ("a" if self.partial else "b") * 64, (price,),
            ),
        )


def _run(root: Path, source: _Source, targets: PredictionTargets = _TARGETS) -> DailyPredictionReport:
    def now() -> datetime:
        return source.at.astimezone(timezone.utc)

    def sealed_targets(path: Path) -> PredictionTargets:
        assert path.parts[-4:] == ("inputs", _AT.date().isoformat(), "config", "strategy.json")
        return targets

    journal = PredictionJournal(root, now, sealed_targets)
    with PredictionJournalLock(root):
        return RunDailyPredictions(source, journal, now=now, cancel_requested=lambda: False)


def test_partial_price_remains_retryable_and_tampered_lock_never_opens_prices(tmp_path: Path) -> None:
    source = _Source()
    assert _run(tmp_path, source).complete
    source.at = _AT + timedelta(hours=1)
    assert _run(tmp_path, source).complete and source.locks == 8 and source.captures == 1
    first = tmp_path / "2026-12-31"
    lock = next((first / "signals").glob("*-v1-tomorrow/predictions-*.json"))
    lock.write_bytes(b"changed")
    source.at = datetime(2027, 1, 4, 15, tzinfo=_AT.tzinfo)
    changed = replace(_TARGETS, v2=replace(_PAIR, tomorrow=PredictionTarget(Strategy.TOMORROW, 999)))
    report = _run(tmp_path, source, changed)
    assert [p.profile for p in report.progress if p.reason == "prediction_receipt_invalid"] == ["v1"]
    assert source.checks == 3 and not report.complete
    partials = tuple((first / "checks").glob("*.partial-*.json"))
    assert len(partials) == 3
    source.partial = False
    _run(tmp_path, source, changed)
    assert all(p.is_file() for p in partials) and len(tuple((first / "checks").glob("*.json"))) == 6
    _run(tmp_path, source)
    assert (source.captures, source.locks, source.checks) == (1, 8, 6)


def test_never_lock_yesterday_even_when_missing_the_whole_close(tmp_path: Path) -> None:
    source = _Source()
    _run(tmp_path, source)
    source.at += timedelta(days=1)
    report = _run(tmp_path, source)
    assert report.complete and sum(p.status == "missed" for p in report.progress) == 8
    assert source.locks == source.checks == 0


def test_capture_commit_rejects_late_finish_and_excludes_other_writers(tmp_path: Path) -> None:
    source = _Source()
    journal = PredictionJournal(tmp_path, lambda: _AT + timedelta(hours=1), lambda _: _TARGETS)
    with PredictionJournalLock(tmp_path):
        with pytest.raises(ProcessLockError):
            _run(tmp_path, source)
        with pytest.raises(CompanyCaptureError, match="outside_window"):
            journal.capture(_AT.date(), source.capture)
        assert not journal.days()
        with pytest.raises(ResearchCancelledError):
            RunDailyPredictions(source, journal, now=lambda: _AT, cancel_requested=lambda: True)


def test_missed_capture_is_visible_after_restart_without_permanently_failing_later_days(tmp_path: Path) -> None:
    source = _Source()
    source.at = _AT + timedelta(hours=1)
    assert not _run(tmp_path, source).complete
    source.at += timedelta(days=1)
    report = _run(tmp_path, source)
    assert report.complete and report.progress[-1].reason == "preclose_capture_missing"
    assert source.captures == source.locks == 0


def test_watch_rejects_overlapping_paths_and_stops_after_a_flushed_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    project = tmp_path / "project"
    config = project / "config"
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=str(config / "runtime.json"))
    AddResearchEvidenceParsers(parser.add_subparsers(dest="command"))
    evidence = tmp_path / "evidence"
    history = tmp_path / "history"
    calls: list[tuple[object, ...]] = []

    def execute(*args: object, **kwargs: object) -> DailyPredictionReport:
        calls.append(args)
        return DailyPredictionReport(_AT, ())

    monkeypatch.setattr(bootstrap, "ExecuteResearchEvidence", execute)

    def run(directory: Path, *options: str) -> int:
        args = parser.parse_args([
            "research-predictions", "--watch", "--candidate", str(tmp_path / "candidate" / "company_published.sqlite3"),
            "--history-root", str(history), "--evidence-dir", str(directory), *options,
        ])
        return RunResearchEvidence(
            args, project_root=project, data_root=project / "data", config_dir=config,
            strategy_config_path=config / "strategy.json", sqlite_policy=SQLitePolicyFixture(),
            cancel_requested=lambda: True,
        )

    for directory, options in (
        (history / "receipts", ()), (tmp_path / "candidate", ()), (evidence, ("--output", str(tmp_path / "result"))),
        (evidence, ("--candidate", str(tmp_path / "wrong" / "other.sqlite3"))),
    ):
        assert run(directory, *options) == 2
        assert json.loads(capsys.readouterr().out) == {
            "status": "execution_failed", "error_code": "invalid_prediction_evidence", "production_authority": False,
        }
    assert not calls
    assert run(evidence) == 130 and len(calls) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "daily_predictions_ready"

    with PredictionJournalLock(evidence):
        assert run(evidence) == 2 and len(calls) == 1
    assert json.loads(capsys.readouterr().out) == {
        "status": "execution_failed", "error_code": "prediction_journal_busy", "production_authority": False,
    }
