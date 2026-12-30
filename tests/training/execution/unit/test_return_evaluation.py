"""Exercise the offline return CLI against a synthetic publication with a sealed tail."""

import json
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path

import pytest

from trader import bootstrap
from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.download.domain.prepared_reference import PreparedReferenceObservation
from trader.entrypoints.cli import Main
from trader.recommendation.domain.market.models import Board
from trader.training.domain.evaluation.history_qualification import HistoryCoverage, HistoryDayQualification
from trader.training.domain.evaluation.study_inputs import StudyDay, StudySecurity
from trader.training.infra import memory_admission
from trader.training.infra.research import study_history

_CONFIG = Path(__file__).resolve().parents[4] / "config" / "runtime.json"
_COMMAND = ["--config", str(_CONFIG), "research-returns"]
_CALENDAR = tuple(date(2020, 1, 1) + timedelta(days=i) for i in range(800))
_CODES = ("600001", "600002", "600003", "600004", "600005", "300001", "300002", "300003")


def _point(day: date, stock: int) -> HistoryTrainingPoint:
    price = 100 + (day.toordinal() + stock) % 7
    return HistoryTrainingPoint(
        day,
        price,
        100_000 + stock,
        qfq_open=100,
        qfq_high=107,
        qfq_low=99,
        raw_volume=1_000 + stock,
        raw_close_price=price,
        raw_preclose=100,
        raw_high=107,
        raw_low=99,
    )


class _SyntheticHistory:
    calendar = _CALENDAR
    snapshot_hash = "d" * 64
    industry_receipt = None
    universe_size = len(_CODES)
    capacity = 3 * 1024**3
    allow_reads = False
    exclude_evaluation = False

    def __init__(self) -> None:
        self.reads: list[tuple[tuple[date, ...], int, int, date | None]] = []
        self.checks = 0

    @property
    def label_cutoff(self) -> date:
        return self.calendar[-6]

    def check_publication(self) -> None:
        self.checks += 1

    def observations(
        self,
        dates: tuple[date, ...],
        *,
        lookback: int,
        horizon: int,
        blind_from: date | None = None,
    ) -> Iterator[tuple[StudyDay, PreparedReferenceObservation | None]]:
        assert self.allow_reads, "calendar and memory checks must precede market reads"
        self.reads.append((dates, lookback, horizon, blind_from))
        for day in dates:
            position = self.calendar.index(day)
            assert position >= lookback and position + horizon < len(self.calendar) - 200
            blind = blind_from is not None and day >= blind_from
            eligible = not (blind and self.exclude_evaluation)
            rows = []
            for stock, code in enumerate(_CODES):
                history = tuple(_point(d, stock) for d in self.calendar[position - lookback:position + 1])
                # Only the separate settlement pass can supply evaluation returns.
                if blind:
                    realized = None
                elif blind_from is None:
                    realized = 6.0 if day == dates[0] else -2.0
                else:
                    realized = 6.0 if (position + stock) % 3 == 0 else -2.0
                rows.append(StudySecurity(
                    code,
                    Board.MAIN if code.startswith("6") else Board.CHINEXT,
                    history,
                    industry=None,
                    eligible=eligible,
                    tomorrow_return_pct=realized,
                    d25_return_pct=realized if horizon == 5 else None,
                ))
            size = len(rows)
            coverage = HistoryCoverage(
                size,
                size,
                size if eligible else 0,
                st_unknown=size,
                tomorrow_priced=size if not blind else 0,
                tomorrow_immature=size if blind and eligible else 0,
                d25_priced=size if not blind and horizon == 5 else 0,
                d25_immature=size if eligible and (blind or horizon == 1) else 0,
            )
            yield StudyDay(day, tuple(rows), HistoryDayQualification(day, coverage)), None


@pytest.fixture
def source(monkeypatch: pytest.MonkeyPatch) -> _SyntheticHistory:
    history = _SyntheticHistory()

    def open_history(*args: object, **kwargs: object) -> _SyntheticHistory:
        assert kwargs["current_industry_at"] is None
        return history

    monkeypatch.setattr(study_history, "StudyHistory", open_history)
    monkeypatch.setattr(memory_admission, "FittingMemoryCapacity", lambda settings: history.capacity)
    monkeypatch.setattr(bootstrap, "OpenExternalHttp", lambda: pytest.fail("unexpected HTTP"))
    return history


@pytest.mark.parametrize(
    ("profile", "strategy", "sessions", "days", "fit", "prior", "maximum"),
    (
        ("v1", "tomorrow", 800, None, 250, 21, 269),
        ("v2", "tomorrow", 800, None, 250, 21, 269),
        ("v3", "d25", 800, None, 250, 21, 269),
        ("v2", "d25", 800, None, 500, 21, 19),
        ("v2", "d25", 800, 20, 500, 21, 19),
        ("v2", "d25", 800, 19, 500, 21, 19),
        ("v5", "tomorrow", 800, None, 250, 81, 209),
        ("v5", "d25", 651, None, 250, 81, 60),
        ("v5", "d25", 650, None, 250, 81, 59),
    ),
)
def test_calendar_preflight_never_shortens_requested_period_or_opens_prices(
    source: _SyntheticHistory,
    capsys: pytest.CaptureFixture[str],
    profile: str,
    strategy: str,
    sessions: int,
    days: int | None,
    fit: int,
    prior: int,
    maximum: int,
) -> None:
    source.calendar = _CALENDAR[:sessions]
    count = days if days is not None else 60
    args = [*_COMMAND, "--model", profile, "--strategy", strategy]
    if days is not None:
        args.extend(("--evaluation-days", str(days)))
    if count > maximum:
        args.append("--fit")
    assert Main(args) == int(count > maximum)
    report = json.loads(capsys.readouterr().out)
    assert source.checks and not source.reads
    assert report["profile"] == profile and report["strategy"] == strategy
    assert report["available_sessions"] == sessions and report["maximum_evaluation_days"] == maximum
    assert report["prior_sessions"] == prior and report["fitting_days"] == fit
    assert report["evaluation_days"] == count and report["holdout_start"] == source.calendar[-200].isoformat()
    assert not report["terminal_holdout_opened"] and not report["production_authority"]
    assert report["trials"] == [] and report["qualification"] is None
    if count > maximum:
        assert report["status"] == "blocked" and report["issue"] == "return_study_dates_insufficient"
        assert report["periods"] is None and report["workspace_bytes"] is None
        return
    assert report["status"] == "preflight_ready" and report["issue"] is None
    assert 0 < report["workspace_bytes"] <= report["capacity_bytes"] == source.capacity
    periods = report["periods"]
    assert periods["fitting"]["start"] == source.calendar[prior + maximum - count].isoformat()
    assert periods["fitting"]["count"] == fit
    assert periods["early"]["count"] == periods["calibration"]["count"] == 20
    assert periods["evaluation"]["count"] == count
    assert periods["evaluation"]["end"] == source.calendar[-206].isoformat()


def test_long_calendar_reports_only_requestable_dates(source: _SyntheticHistory, capsys: pytest.CaptureFixture[str]) -> None:
    source.calendar = tuple(date(2015, 1, 1) + timedelta(days=i) for i in range(2000))
    args = [*_COMMAND, "--model", "v1", "--strategy", "tomorrow"]
    assert Main(args) == 0
    maximum = json.loads(capsys.readouterr().out)["maximum_evaluation_days"]
    assert maximum == 366
    assert Main([*args, "--evaluation-days", str(maximum)]) == 0
    assert not source.reads


@pytest.mark.parametrize("profile", ("v1", "v5"))
def test_fit_rejects_tight_memory_before_observations(
    source: _SyntheticHistory, capsys: pytest.CaptureFixture[str], profile: str,
) -> None:
    source.capacity = 1
    assert Main([*_COMMAND, "--model", profile, "--strategy", "tomorrow", "--fit"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "blocked" and report["issue"] == "training_memory_request_exceeds_budget"
    assert report["workspace_bytes"] > report["capacity_bytes"] == 1
    assert not source.reads and not report["trials"]


@pytest.mark.parametrize("excluded", (False, True))
def test_synthetic_fit_settles_only_locked_rankings_and_reports_missing_coverage(
    source: _SyntheticHistory, capsys: pytest.CaptureFixture[str], excluded: bool,
) -> None:
    source.allow_reads = True
    source.exclude_evaluation = excluded
    args = [*_COMMAND, "--model", "v1", "--strategy", "tomorrow", "--evaluation-days", "2", "--fit"]
    assert Main(args) == int(excluded)
    report = json.loads(capsys.readouterr().out)
    assert not report["terminal_holdout_opened"] and not report["production_authority"]
    assert not report["point_in_time_parity"] and report["scope"] == "published_daily_close_proxy"
    assert report["snapshot_hash"] == source.snapshot_hash
    assert len(report["plan_hash"]) == len(report["implementation_hash"]) == 64
    evaluation = _CALENDAR[-207:-205]
    dates, lookback, horizon, blind = source.reads[0]
    assert (len(dates), lookback, horizon, blind) == (292, 21, 1, evaluation[0])
    assert dates[-2:] == evaluation
    if excluded:
        assert report["status"] == "blocked" and report["issue"] == "study_no_evaluation_coverage"
        assert len(source.reads) == 1 and not report["trials"]
        return
    assert report["status"] == "development_completed" and report["issue"] is None
    assert source.reads[1:] == [(evaluation, 1, 1, None)]
    assert report["qualification"]["missing_reference_days"] == 292
    assert report["tomorrow_raw_qfq_conflicts"] == 0
    assert "d25_labels_incomplete" not in report["qualification"]["failure_reasons"]
    assert report["qualification"]["totals"]["eligible_label_evidence"]["tomorrow_priced"] == 292 * 8
    assert [trial["model"] for trial in report["trials"]] == ["linear", "ridge"]
    for trial in report["trials"]:
        assert trial["hit_rows"] == trial["return_rows"] == 250 * 8
        assert trial["calibration"]["rows"] == 20 * 8
        assert trial["matched_original_days"] == 0 and trial["matched_original"] is None
        assert trial["matched_local"] is None and trial["matched_local_proxy"] is not None
        summary = trial["candidate"]["summary"]
        assert summary["universe"] == summary["scored"] == 16
        assert summary["selected"] == summary["priced"] == 12 and summary["hits"] == 6
        assert summary["mean_pct"] == 2.0 and summary["pending"] == 0
        assert [cost["bps"] for cost in summary["costs"]] == [20, 50]
        assert [cost["selected_mean_pct"] for cost in summary["costs"]] == pytest.approx([1.8, 1.5])
        for daily, expected in zip(trial["candidate"]["daily"], (6.0, -2.0), strict=True):
            assert len(set(daily["selected"])) == len(daily["probabilities"]) == 6
            assert all(0 <= p <= 1 for p in daily["probabilities"])
            assert daily["returns_pct"] == [expected] * 6
