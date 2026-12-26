from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import shutil
import errno
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import time
from pathlib import Path
from threading import Barrier

import pytest

from trader.training.application.terminal_holdout_execution import (
    ExecuteTerminalHoldout,
    InspectTerminalHoldout,
    ResearchCancelledError,
    TerminalHoldoutAlreadyOpenedError,
)
from trader.training.domain.evaluation.selection_experiment import ProductionSelectionEvidence
from trader.training.domain.evaluation.terminal_holdout import TerminalDecision, TerminalHoldoutParentState, TerminalHoldoutRow
from trader.training.domain.evaluation.point_in_time_dataset import PointInTimeDateSplit
from trader.training.infra.research.command_evidence import TerminalConclusionPublisher
from trader.training.infra.research.command_evidence import TerminalHoldoutParentsReader
from trader.training.infra.research.terminal_holdout_inputs import TerminalHoldoutInputFiles
from trader.training.infra.research_settings import LoadResearchPlan
from trader.training.infra.research.point_in_time_dataset_evidence import EncodePointInTimeDateSplit
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash, ResearchRowsHash
from trader.training.infra.memory_admission import TrainingMemoryBudget
from trader.infra.regular_file import RegularFileStream
from tests.helpers.training.research.registrations import (
    CandidateRegistrationFixture, RegistrationPayloadFixture, StateRegistrationFixture,
)

_CONFIG = Path(__file__).resolve().parents[4] / "config"
_OPENINGS = Path("data/research/terminal_holdout")
_FIRST_OPENING = _OPENINGS / "v2/1.json"


def _cli_config(root: Path) -> Path:
    config = root / "project/config"
    shutil.copytree(_CONFIG, config)
    path = config / "runtime.json"
    settings = json.loads(path.read_text())
    settings["data_dir"] = str(root / "data")
    path.write_text(json.dumps(settings))
    return path


def _split(fit_dates=750):
    terminal = tuple(date(2024, 1, 1) + timedelta(days=index) for index in range(200))
    start = terminal[0] - timedelta(days=fit_dates + 150)

    def dates(first, count):
        return tuple(start + timedelta(days=index) for index in range(first, first + count))

    return PointInTimeDateSplit(
        dates(0, fit_dates), dates(fit_dates, 20), dates(fit_dates + 20, 30), dates(fit_dates + 50, 5),
        dates(fit_dates + 55, 50), dates(fit_dates + 105, 5), terminal,
    )


class _Parents:
    def __init__(self, status="historical_candidate_ready", *, profile_id="v2", fit_dates=750, vary_state=False):
        securities = (("600001", "main"), ("300001", "chinext"), ("688001", "star"))
        membership = ResearchRowsHash(
            (day, *securities[index % 3 if vary_state else 0])
            for index, day in enumerate(_split(fit_dates).terminal_holdout_dates)
        ) if status == "historical_candidate_ready" else None
        self.values = (
            TerminalHoldoutParentState(
                status, "a" * 64, "b" * 64, date_split=_split(fit_dates) if status == "historical_candidate_ready" else None,
                board_membership_hash=membership,
                profile_id=profile_id, registration=CandidateRegistrationFixture(profile_id, fit_dates=fit_dates) if status == "historical_candidate_ready" else None,
            ),
            TerminalHoldoutParentState(
                status, "c" * 64, "d" * 64, date_split=_split(fit_dates) if status == "historical_candidate_ready" else None,
                board_membership_hash=membership,
                profile_id=profile_id, registration=CandidateRegistrationFixture(profile_id, strategy="d25", fit_dates=fit_dates) if status == "historical_candidate_ready" else None,
            ),
        )

    def read(self):
        return self.values


def _seal_parents(root, parents):
    root.mkdir()
    payload = {
        strategy: {
            "candidate_status": parent.candidate_status, "parent_hash": parent.parent_hash,
            "candidate_hash": parent.candidate_hash, "failure_reasons": list(parent.failure_reasons),
            "date_split": EncodePointInTimeDateSplit(parent.date_split) if parent.date_split is not None else None,
            "profile_id": parent.profile_id,
            "registration": RegistrationPayloadFixture(parent.registration) if parent.registration is not None else None,
            **({"opening_path_hash": CanonicalResearchHash((root.parent / _OPENINGS).resolve().as_posix()),
                "board_membership_hash": parent.board_membership_hash}
               if parent.ready else {}),
        }
        for strategy, parent in zip(("tomorrow", "d25"), parents.values, strict=True)
    }
    (root / "terminal_parents.json").write_text(
        json.dumps({**payload, "content_hash": CanonicalResearchHash(payload)}), encoding="utf-8"
    )


def _inputs(root, parents, *, config_dir=_CONFIG, vary_state=False, metadata_only=False):
    root.mkdir()
    plan = LoadResearchPlan(config_dir, config_dir / "strategy.json")
    manifest = {"research_plan_hash": plan.content_hash}
    for strategy, parent in zip(("tomorrow", "d25"), parents.values, strict=True):
        encoded = []
        assert parent.date_split is not None
        dates = parent.date_split.terminal_holdout_dates
        state = StateRegistrationFixture(dates, vary=vary_state)
        for index, day in enumerate(dates):
            market, volatility, liquidity = state.states(state.days[index])
            board, code = (("main", "600001"), ("chinext", "300001"), ("star", "688001"))[index % 3] if vary_state else ("main", "600001")
            row = TerminalHoldoutRow(
                day, code, board, "fixture-industry", market, volatility, liquidity,
                100.0, (102.0,) * (4 if strategy == "d25" else 1), (0.02,) * (4 if strategy == "d25" else 1),
                False, False, False, False, -0.1, -0.1, False, False, 10_000, 10_000, True,
                decision=TerminalDecision(
                    True, True,
                    ProductionSelectionEvidence(
                        True, 0.5, 50.0 if strategy == "d25" and parent.profile_id != "v1" else None,
                        parent.registration.control_components[0].model_hash
                        if strategy == "d25" and parent.profile_id == "v3" else None,
                        event_rank_raw=0.0 if strategy == "d25" and parent.profile_id == "v3" else None,
                    ),
                    False, True, True, True,
                ),
                ranking_score=50.0, local_score=50.0, target_probability=0.9 if parent.profile_id == "v1" else 0.5,
                event_rank_model_hash=(
                    parent.registration.candidate_components[0].model_hash
                    if strategy == "d25" and parent.profile_id == "v3" else None
                ),
                event_rank_raw=0.0 if strategy == "d25" and parent.profile_id == "v3" else None,
            )
            payload = asdict(row)
            for prediction in (payload, payload["decision"]["control"]):
                if prediction["event_rank_model_hash"] is None:
                    del prediction["event_rank_raw"]
            payload["trade_date"] = day.isoformat()
            encoded.append(json.dumps(payload, sort_keys=True) + "\n")
        content = "".join(encoded).encode()
        if not metadata_only:
            (root / f"{strategy}.jsonl").write_bytes(content)
        manifest[strategy] = {
            "parent_hash": parent.parent_hash, "candidate_hash": parent.candidate_hash,
            "trade_dates": [value.isoformat() for value in dates],
            "rows_sha256": hashlib.sha256(content).hexdigest(), "row_count": len(dates),
            "profile_id": parent.profile_id,
            "registration_hash": parent.registration.content_hash,
            "board_membership_hash": parent.board_membership_hash,
            "prediction_target": parent.registration.prediction_target.identity,
            "state_registration": RegistrationPayloadFixture(state),
        }
    (root / "plan.json").write_text(json.dumps(manifest), encoding="utf-8")
    return TerminalHoldoutInputFiles(root, root.parent / _OPENINGS), plan


def _open(holdout_source, evidence, strategies):
    with holdout_source.prepare(evidence, strategies) as prepared:
        return prepared.open_once()


def _use_case(parents, holdout_source, publisher, plan, **options):
    return ExecuteTerminalHoldout(
        parents, holdout_source, publisher, plan, options.pop("memory_admission", TrainingMemoryBudget(512 * 1024**2)),
        now=options.pop("now", lambda: datetime(2026, 11, 8, tzinfo=ZoneInfo("Asia/Shanghai"))),
        monotonic=options.pop("monotonic", time.monotonic),
        cancel_requested=options.pop("cancel_requested", lambda: False), **options,
    )


@dataclass
class _OutcomeAccess:
    read_calls: list[Path] = field(default_factory=list)
    descriptors: list[int] = field(default_factory=list)

    def assert_closed(self) -> None:
        assert self.descriptors
        for descriptor in self.descriptors:
            with pytest.raises(OSError) as failure:
                os.fstat(descriptor)
            assert failure.value.errno == errno.EBADF


class _ObservedOutcomeStream:
    def __init__(self, source: RegularFileStream, path: Path, access: _OutcomeAccess) -> None:
        self._source, self._path, self._access = source, path, access

    def read(self, size: int = -1, /) -> bytes:
        self._access.read_calls.append(self._path)
        return self._source.read(size)

    def readline(self, size: int = -1, /) -> bytes:
        self._access.read_calls.append(self._path)
        return self._source.readline(size)

    def seek(self, offset: int, whence: int = 0, /) -> int:
        return self._source.seek(offset, whence)

    def fileno(self) -> int:
        return self._source.fileno()

    def verify(self, path: Path | None = None) -> None:
        self._source.verify(path)


def _observe_outcome_reads(monkeypatch: pytest.MonkeyPatch) -> _OutcomeAccess:
    from trader.training.infra.research import terminal_holdout_inputs

    access = _OutcomeAccess()
    original = terminal_holdout_inputs.OpenRegularFile

    @contextmanager
    def opened(path: Path, *, maximum_bytes: int, check: Callable[[], None] | None = None) -> Iterator[RegularFileStream]:
        with original(path, maximum_bytes=maximum_bytes, check=check) as source:
            access.descriptors.append(source.fileno())
            yield _ObservedOutcomeStream(source, path, access)

    monkeypatch.setattr(terminal_holdout_inputs, "OpenRegularFile", opened)
    return access


def _assert_full_budget_available(budget: TrainingMemoryBudget) -> None:
    attempts = []

    def heartbeat() -> None:
        attempts.append(True)
        assert len(attempts) == 1, "the prior execution retained its reservation"

    with budget.reserve(budget.capacity_bytes, heartbeat):
        assert attempts == [True]


@pytest.mark.parametrize("conflict", ["tomorrow", "d25", "cross_strategy", "alias", "blocked_parent", "readonly"])
def test_output_conflict_never_consumes_a_terminal_opening(tmp_path, monkeypatch, conflict):
    parents = _Parents()
    source, plan = _inputs(tmp_path / "inputs", parents)
    if conflict == "blocked_parent":
        parents = _Parents("historical_data_insufficient")
    access = _observe_outcome_reads(monkeypatch)
    output = tmp_path / "out"
    output.mkdir()
    if conflict == "readonly":
        real_access = os.access
        monkeypatch.setattr(os, "access", lambda path, mode: path != output and real_access(path, mode))
    elif conflict in {"alias", "blocked_parent"}:
        (output / "d25").symlink_to(tmp_path / "inputs", target_is_directory=True)
    else:
        (output / conflict).mkdir()
        (output / conflict / "report.json").write_bytes(b"sealed")
    with pytest.raises(RuntimeError, match="output"):
        _use_case(parents, source, TerminalConclusionPublisher(output), plan).execute()
    assert not access.descriptors and not access.read_calls
    assert not (tmp_path / _FIRST_OPENING).exists()
    assert not (tmp_path / "inputs/report.json").exists()
    if conflict not in {"alias", "blocked_parent", "readonly"}:
        assert (output / conflict / "report.json").read_bytes() == b"sealed"


@pytest.mark.parametrize("rejection", ["insufficient", "cancelled", "timeout"])
def test_admission_rejection_reads_no_outcomes_and_preserves_the_unopened_partition(tmp_path, monkeypatch, rejection):
    parents = _Parents()
    holdout_source, plan = _inputs(tmp_path / "inputs", parents)
    access = _observe_outcome_reads(monkeypatch)
    budget = TrainingMemoryBudget(1 if rejection == "insufficient" else 512 * 1024**2)
    cancelled_checks = []
    clock = iter((0.0, 0.0, 31.0))

    def cancelled():
        cancelled_checks.append(True)
        return rejection == "cancelled" and len(cancelled_checks) >= 3

    error = {"insufficient": ValueError, "cancelled": ResearchCancelledError, "timeout": TimeoutError}[rejection]
    reason = {
        "insufficient": "training_memory_request_exceeds_budget", "cancelled": "research_cancelled",
        "timeout": "research_memory_admission_timeout",
    }[rejection]
    with ExitStack() as held:
        if rejection != "insufficient":
            held.enter_context(budget.reserve(budget.capacity_bytes, lambda: None))
        with pytest.raises(error, match=reason):
            _use_case(
                parents, holdout_source, TerminalConclusionPublisher(tmp_path / "out"), plan,
                memory_admission=budget, cancel_requested=cancelled,
                monotonic=lambda: next(clock, 31.0), admission_timeout_seconds=0.01,
            ).execute()
    assert access.read_calls == []
    access.assert_closed()
    assert not (tmp_path / _FIRST_OPENING).exists()
    assert not (tmp_path / "out").exists()
    _assert_full_budget_available(budget)


@pytest.mark.parametrize(("conflict", "reason"), (
    ("target", "terminal_prediction_target_differs_from_registration"),
    ("unbound_score_scale", "terminal_profile_or_registration_mismatch"),
    ("wrong_board_list", "terminal_board_membership_differs_from_parent"),
))
def test_registration_drift_is_rejected_before_opening_terminal_rows(tmp_path, monkeypatch, conflict, reason):
    parents = _Parents()
    root = tmp_path / "inputs"
    holdout_source, plan = _inputs(root, parents)
    manifest = root / "plan.json"
    payload = json.loads(manifest.read_text())
    if conflict == "target":
        payload["tomorrow"]["prediction_target"] = "next_close_gain_at_least_501_bps"
    elif conflict == "wrong_board_list":
        payload["tomorrow"]["board_membership_hash"] = "0" * 64
    else:
        # The same V2 model family once used local scores instead of probability percentiles.
        payload["d25"]["registration_hash"] = CanonicalResearchHash(parents.values[1].registration)
    manifest.write_text(json.dumps(payload))
    access = _observe_outcome_reads(monkeypatch)

    with pytest.raises(ValueError, match=reason):
        _use_case(parents, holdout_source, TerminalConclusionPublisher(tmp_path / "out"), plan).execute()

    assert access.read_calls == [] and access.descriptors == []
    assert not (tmp_path / _FIRST_OPENING).exists()


@pytest.mark.parametrize("failure_at", ["none", "decode", "evaluation", "publication", "cancel_after_read"])
def test_terminal_reservation_and_descriptors_are_released_after_every_post_open_exit(tmp_path, monkeypatch, failure_at):
    parents = _Parents()
    holdout_source, plan = _inputs(tmp_path / "inputs", parents)
    access = _observe_outcome_reads(monkeypatch)
    budget = TrainingMemoryBudget(512 * 1024**2)
    publisher = TerminalConclusionPublisher(tmp_path / "out")

    def failed():
        raise ValueError("fixture_evaluation_failure")

    def failed_publication(_conclusion):
        raise OSError("fixture_publication_failure")

    if failure_at == "decode":
        (tmp_path / "inputs/tomorrow.jsonl").write_text("{broken\n")
    elif failure_at == "evaluation":
        monkeypatch.setattr("trader.training.application.terminal_holdout_execution.TomorrowPointInTimeHoldoutService.execute", lambda self: failed())
    elif failure_at == "publication":
        monkeypatch.setattr(publisher, "publish", failed_publication)
    use_case = _use_case(
        parents, holdout_source, publisher, plan, memory_admission=budget,
        cancel_requested=lambda: failure_at == "cancel_after_read" and bool(access.read_calls),
    )
    if failure_at == "none":
        assert use_case.execute().tomorrow.metrics.evaluated_rows == 200
    else:
        error = OSError if failure_at == "publication" else ResearchCancelledError if failure_at == "cancel_after_read" else ValueError
        with pytest.raises(error):
            use_case.execute()
    assert access.read_calls
    access.assert_closed()
    assert (tmp_path / _FIRST_OPENING).is_file()
    _assert_full_budget_available(budget)
    marker = (tmp_path / _FIRST_OPENING).read_bytes()
    with pytest.raises(TerminalHoldoutAlreadyOpenedError):
        _open(holdout_source, holdout_source.inspect(), ("tomorrow", "d25"))
    assert (tmp_path / _FIRST_OPENING).read_bytes() == marker


@pytest.mark.parametrize("replacement", ["rows", "plan"])
def test_descriptor_or_metadata_replacement_during_admission_is_rejected_before_opening(tmp_path, monkeypatch, replacement):
    holdout_source, _plan = _inputs(tmp_path / "inputs", _Parents())
    evidence = holdout_source.inspect()
    access = _observe_outcome_reads(monkeypatch)
    with pytest.raises(ValueError, match="regular_file_identity_changed|terminal metadata changed"):
        with holdout_source.prepare(evidence, ("tomorrow", "d25")) as prepared:
            if replacement == "rows":
                path = tmp_path / "inputs/tomorrow.jsonl"
                content = path.read_bytes()
                path.rename(path.with_suffix(".original"))
                path.write_bytes(content)
            else:
                path = tmp_path / "inputs/plan.json"
                payload = json.loads(path.read_text())
                payload["tomorrow"]["rows_sha256"] = "f" * 64
                path.write_text(json.dumps(payload))
            prepared.open_once()
    assert access.read_calls == []
    access.assert_closed()
    assert not (tmp_path / _FIRST_OPENING).exists()


def test_report_appearing_during_admission_prevents_opening(tmp_path, monkeypatch):
    parents = _Parents()
    source, plan = _inputs(tmp_path / "inputs", parents)
    access = _observe_outcome_reads(monkeypatch)
    report = tmp_path / "out/cross_strategy/report.json"

    def read():
        if access.descriptors:
            report.parent.mkdir(parents=True)
            report.write_bytes(b"protected")
        return parents.values

    monkeypatch.setattr(parents, "read", read)
    with pytest.raises(RuntimeError, match="output"):
        _use_case(parents, source, TerminalConclusionPublisher(tmp_path / "out"), plan).execute()
    access.assert_closed()
    assert not access.read_calls and not (tmp_path / _FIRST_OPENING).exists()
    assert report.read_bytes() == b"protected"


def test_parent_change_during_admission_does_not_consume_the_partition(tmp_path, monkeypatch):
    parents = _Parents()
    source, plan = _inputs(tmp_path / "inputs", parents)
    access = _observe_outcome_reads(monkeypatch)
    initial = parents.values
    changed = (replace(initial[0], candidate_hash="e" * 64), initial[1])
    readings = iter((initial, changed))
    monkeypatch.setattr(parents, "read", lambda: next(readings))
    with pytest.raises(ValueError, match="terminal_parents_changed_during_admission"):
        _use_case(parents, source, TerminalConclusionPublisher(tmp_path / "out"), plan).execute()
    access.assert_closed()
    assert not access.read_calls and not (tmp_path / _OPENINGS).exists()


def test_cancel_during_receipt_sync_does_not_open_or_read_outcomes(tmp_path, monkeypatch):
    _inputs(tmp_path / "inputs", _Parents())
    cancelled = False
    source = TerminalHoldoutInputFiles(tmp_path / "inputs", tmp_path / _OPENINGS, cancel_requested=lambda: cancelled)
    access = _observe_outcome_reads(monkeypatch)
    sync = os.fsync

    def cancel_after_sync(descriptor):
        nonlocal cancelled
        sync(descriptor)
        cancelled = True

    monkeypatch.setattr(os, "fsync", cancel_after_sync)
    with pytest.raises(ResearchCancelledError):
        _open(source, source.inspect(), ("tomorrow", "d25"))
    assert not access.read_calls and not (tmp_path / _FIRST_OPENING).exists()
    access.assert_closed()


def test_terminal_inputs_are_typed_and_a_restart_cannot_reopen_them(tmp_path, monkeypatch):
    from trader.training.infra.research import terminal_holdout_inputs

    synced = []
    sync = terminal_holdout_inputs.SyncDirectory

    def record_sync(path):
        sync(path)
        synced.append(path)

    monkeypatch.setattr(terminal_holdout_inputs, "SyncDirectory", record_sync)
    holdout_source, _plan = _inputs(tmp_path / "inputs", _Parents())
    evidence = holdout_source.inspect()
    tomorrow, d25 = _open(holdout_source, evidence, ("tomorrow", "d25"))
    assert synced == list((tmp_path / _FIRST_OPENING).parents)[:5]
    assert len(tomorrow) == len(d25) == 200
    assert tomorrow[0].net_excess_returns == (-0.002, -0.005, -0.01)
    assert len(d25[0].horizon_net_excess_returns) == 4
    marker = (tmp_path / _FIRST_OPENING).read_bytes()
    with pytest.raises(TerminalHoldoutAlreadyOpenedError):
        _open(TerminalHoldoutInputFiles(tmp_path / "inputs", tmp_path / _OPENINGS), evidence, ("tomorrow", "d25"))
    assert (tmp_path / _FIRST_OPENING).read_bytes() == marker


def test_concurrent_terminal_opening_has_only_one_reader(tmp_path, monkeypatch):
    holdout_source, _plan = _inputs(tmp_path / "inputs", _Parents())
    evidence, barrier = holdout_source.inspect(), Barrier(2)
    access = _observe_outcome_reads(monkeypatch)

    def open_rows():
        barrier.wait(timeout=5)
        try:
            return len(_open(holdout_source, evidence, ("tomorrow", "d25"))[0])
        except TerminalHoldoutAlreadyOpenedError:
            return -1

    with ThreadPoolExecutor(max_workers=2) as workers:
        attempts = [workers.submit(open_rows), workers.submit(open_rows)]
        assert sorted(attempt.result(timeout=10) for attempt in attempts) == [-1, 200]
    assert access.read_calls.count(tmp_path / "inputs/tomorrow.jsonl") == 201
    assert access.read_calls.count(tmp_path / "inputs/d25.jsonl") == 201
    access.assert_closed()


def _open_in_process(root, strategies, barrier, result):
    source = TerminalHoldoutInputFiles(root / "inputs", root / _OPENINGS)
    with result, source.prepare(source.inspect(), strategies) as prepared:
        barrier.wait(timeout=20)
        try:
            result.send(tuple(len(rows) for rows in prepared.open_once()))
        except TerminalHoldoutAlreadyOpenedError:
            result.send((0, 0))


def test_partial_and_paired_processes_cannot_both_read_the_same_strategy(tmp_path):
    _inputs(tmp_path / "inputs", _Parents())
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    with ExitStack() as resources:
        readers = []
        workers = []
        for strategies in (("tomorrow",), ("tomorrow", "d25")):
            reader, writer = context.Pipe(duplex=False)
            readers.append(resources.enter_context(reader))
            worker = context.Process(target=_open_in_process, args=(tmp_path, strategies, barrier, writer))
            with writer:
                worker.start()
            workers.append(worker)
        try:
            for worker in workers:
                worker.join(timeout=30)
                assert worker.exitcode == 0
            results = [reader.recv() for reader in readers]
            assert results in ([(200, 0), (0, 0)], [(0, 0), (200, 200)])
            assert list((tmp_path / _FIRST_OPENING).parent.iterdir()) == [tmp_path / _FIRST_OPENING]
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.terminate()
                    worker.join(timeout=5)
                worker.close()


def test_opening_is_scoped_to_consumed_strategy_and_intersecting_dates(tmp_path):
    parents = _Parents()
    source, _plan = _inputs(tmp_path / "inputs", parents)
    evidence = source.inspect()
    _open(source, evidence, ("tomorrow",))
    original = (tmp_path / _FIRST_OPENING).read_bytes()
    first, second = parents.values
    dates = first.date_split.terminal_holdout_dates
    shifted = replace(first.date_split, terminal_holdout_dates=dates[1:] + (dates[-1] + timedelta(days=1),))
    with pytest.raises(TerminalHoldoutAlreadyOpenedError):
        source.check_unopened((replace(first, candidate_hash="e" * 64, date_split=shifted), second))
    _, d25 = _open(source, evidence, ("d25",))
    assert len(d25) == 200
    assert (tmp_path / _FIRST_OPENING).read_bytes() == original
    with pytest.raises(TerminalHoldoutAlreadyOpenedError):
        _open(source, evidence, ("d25",))


@pytest.mark.parametrize("name", ("1.json", "2.json"))
def test_preflight_rejects_damaged_or_incomplete_opening_history(tmp_path, name, monkeypatch):
    parents = _Parents()
    source, plan = _inputs(tmp_path / "inputs", parents)
    receipt = tmp_path / _OPENINGS / "v2" / name
    receipt.parent.mkdir(parents=True)
    receipt.write_bytes(b"{}")
    access = _observe_outcome_reads(monkeypatch)
    with pytest.raises(ValueError, match="terminal_opening_history_unverified"):
        _use_case(parents, source, TerminalConclusionPublisher(tmp_path / "out"), plan).execute()
    assert access.descriptors == access.read_calls == []
    assert receipt.read_bytes() == b"{}"


@pytest.mark.parametrize(
    "corruption", [
        "digest", "daily_state", "d25_return_filter", "candidate_loss", "baseline_loss", "missing_mae",
        "cost", "duplicate_control", "false_horizon_average", "missing_exit", "missing_action", "swapped_security",
    ],
)
def test_invalid_content_burns_the_partition_and_a_second_attempt_reads_no_rows(tmp_path, monkeypatch, corruption):
    parents = _Parents()
    holdout_source, plan = _inputs(tmp_path / "inputs", parents)
    path = tmp_path / "inputs" / ("d25.jsonl" if corruption in {"d25_return_filter", "baseline_loss", "missing_exit", "false_horizon_average"} else "tomorrow.jsonl")
    lines = path.read_text().splitlines(keepends=True)
    row = json.loads(lines[0])
    if corruption == "d25_return_filter":
        row["predicted_net_excess_return"] = 0.01
        reason = "terminal_row contains unknown keys"
    elif corruption == "digest":
        row["capacity"] = 10_001
        reason = "outcomes differ from their sealed metadata"
    elif corruption == "swapped_security":
        row.update(code="300002", board="chinext")
        reason = "terminal_board_membership_differs_from_parent"
    elif corruption == "candidate_loss":
        row["mae_atr20"] = -1.5
        reason = "candidate severe-loss"
    elif corruption == "baseline_loss":
        row["baseline_severe_loss"] = True
        reason = "baseline severe-loss"
    elif corruption == "cost":
        row["actual_net_excess_returns"] = [0.0025, 0.0025, -0.0055]
        reason = "terminal_row contains unknown keys"
    elif corruption == "duplicate_control":
        row["baseline_net_excess_returns"] = [0.0, -0.003, -0.008]
        reason = "terminal_row contains unknown keys"
    elif corruption == "false_horizon_average":
        row["exit_prices"] = [100.3, 100.3, 100.3, 95.2]
        row["actual_net_excess_returns"] = [0.009, 0.006, 0.001]
        reason = "terminal_row contains unknown keys"
    elif corruption == "missing_exit":
        row["exit_prices"].pop()
        reason = "paired prices"
    elif corruption == "missing_action":
        del row["decision"]["action_eligible"]
        reason = "terminal_decision.*action_eligible"
    elif corruption == "missing_mae":
        del row["mae_atr20"]
        reason = "terminal_row.*mae_atr20"
    else:
        row["market_state"] = "down"
        reason = "terminal_daily_state_differs_from_registration"
    path.write_text(json.dumps(row, sort_keys=True) + "\n" + "".join(lines[1:]))
    if corruption == "swapped_security":
        manifest = path.parent / "plan.json"
        metadata = json.loads(manifest.read_text())
        metadata["tomorrow"]["rows_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        manifest.write_text(json.dumps(metadata))
    access = _observe_outcome_reads(monkeypatch)
    with pytest.raises(ValueError, match=reason):
        _use_case(parents, holdout_source, TerminalConclusionPublisher(tmp_path / "out"), plan).execute()
    assert access.read_calls
    access.assert_closed()
    marker = (tmp_path / _FIRST_OPENING).read_bytes()
    read_count = len(access.read_calls)
    with pytest.raises(TerminalHoldoutAlreadyOpenedError):
        _open(holdout_source, holdout_source.inspect(), ("tomorrow", "d25"))
    assert len(access.read_calls) == read_count
    assert (tmp_path / _FIRST_OPENING).read_bytes() == marker
    assert not (tmp_path / "out").exists()


def test_missing_outcome_file_is_rejected_before_consuming_the_opening(tmp_path):
    holdout_source, _plan = _inputs(tmp_path / "inputs", _Parents())
    evidence = holdout_source.inspect()
    (tmp_path / "inputs/tomorrow.jsonl").unlink()
    with pytest.raises(FileNotFoundError):
        _open(holdout_source, evidence, ("tomorrow", "d25"))
    assert not (tmp_path / _FIRST_OPENING).exists()


@pytest.mark.parametrize("conflict", ["plan", "parent", "dates", "missing_split", "reused_dates", "embargo"])
def test_terminal_prerequisites_reject_before_opening_missing_rows(tmp_path, conflict):
    parents = _Parents()
    holdout_source, plan = _inputs(tmp_path / "inputs", parents)
    if conflict == "plan":
        plan = replace(plan, settings=replace(plan.settings, v2_fit_date_candidates=(1000,)))
    elif conflict == "parent":
        parents.values = (replace(parents.values[0], candidate_hash="e" * 64), parents.values[1])
    elif conflict == "dates":
        plan = replace(plan, settings=replace(plan.settings, terminal_holdout_sessions=201))
    elif conflict == "missing_split":
        parents.values = (replace(parents.values[0], date_split=None), parents.values[1])
    elif conflict == "reused_dates":
        path = tmp_path / "inputs/plan.json"
        metadata = json.loads(path.read_text())
        metadata["tomorrow"]["trade_dates"] = [
            value.isoformat() for value in parents.values[0].date_split.training_dates[:200]
        ]
        path.write_text(json.dumps(metadata))
    else:
        plan = replace(plan, settings=replace(plan.settings, tomorrow_embargo_sessions=6))
    (tmp_path / "inputs/tomorrow.jsonl").unlink()
    with pytest.raises(ValueError):
        _use_case(parents, holdout_source, TerminalConclusionPublisher(tmp_path / "out"), plan).execute()
    assert not (tmp_path / _FIRST_OPENING).exists()
    assert not (tmp_path / "out").exists()


def test_blocked_parents_publish_idempotently_without_inspecting_or_opening_inputs(tmp_path):
    holdout_source = TerminalHoldoutInputFiles(tmp_path / "missing-inputs", tmp_path / _OPENINGS)
    publisher = TerminalConclusionPublisher(tmp_path / "out")
    use_case = _use_case(_Parents("historical_data_insufficient"), holdout_source, publisher, LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json"))
    first = use_case.execute()
    assert first == use_case.execute()
    assert not first.tomorrow.terminal_holdout_opened
    assert not first.d25.terminal_holdout_opened
    assert not (tmp_path / "missing-inputs").exists()


def test_daily_close_proxy_cannot_read_or_open_point_in_time_holdout(tmp_path):
    parents = _Parents()
    parents.values = tuple(
        replace(parent, candidate_status="historical_daily_close_proxy_validated")
        for parent in parents.values
    )
    parent_root = tmp_path / "parents"
    _seal_parents(parent_root, parents)
    marker = tmp_path / _OPENINGS
    holdout_source = TerminalHoldoutInputFiles(tmp_path / "missing-inputs", marker)
    conclusion = _use_case(
        TerminalHoldoutParentsReader(parent_root, tmp_path / _OPENINGS), holdout_source,
        TerminalConclusionPublisher(tmp_path / "out"), LoadResearchPlan(_CONFIG, _CONFIG / "strategy.json"),
    ).execute()

    for report in (conclusion.tomorrow, conclusion.d25):
        assert report.status == "historical_data_insufficient"
        assert report.failure_reasons == ("historical_daily_close_proxy_validated",)
        assert not report.terminal_holdout_opened
    assert not marker.exists()
    assert not (tmp_path / "missing-inputs").exists()


@pytest.mark.parametrize("blocked_profile", ["v3", None])
@pytest.mark.parametrize("parent_source", ["reader", "injected_port"])
def test_mixed_ready_and_blocked_parent_profiles_are_rejected_without_consuming_the_opening(tmp_path, monkeypatch, blocked_profile, parent_source):
    parents = _Parents()
    holdout_source, plan = _inputs(tmp_path / "inputs", parents)
    parents.values = (parents.values[0], replace(
        parents.values[1], candidate_status="historical_data_insufficient", failure_reasons=("fixture_blocked",),
        profile_id=blocked_profile, date_split=None, registration=None,
    ))
    parent_root = tmp_path / "parents"
    _seal_parents(parent_root, parents)
    parent_port = TerminalHoldoutParentsReader(parent_root, tmp_path / _OPENINGS) if parent_source == "reader" else parents
    access = _observe_outcome_reads(monkeypatch)
    (tmp_path / "inputs/tomorrow.jsonl").unlink()
    (tmp_path / "inputs/d25.jsonl").unlink()
    with pytest.raises(ValueError, match="terminal_strategy_profile_pair_mismatch"):
        _use_case(parent_port, holdout_source, TerminalConclusionPublisher(tmp_path / "out"), plan).execute()
    assert access.read_calls == access.descriptors == []
    assert not (tmp_path / _FIRST_OPENING).exists()
    assert not (tmp_path / "out").exists()


def test_a_blocked_strategy_with_the_same_profile_preserves_the_qualified_strategy(tmp_path, monkeypatch):
    parents = _Parents()
    holdout_source, plan = _inputs(tmp_path / "inputs", parents)
    parents.values = (parents.values[0], replace(
        parents.values[1], candidate_status="historical_data_insufficient", failure_reasons=("fixture_blocked",),
        date_split=None, registration=None,
    ))
    parent_root = tmp_path / "parents"
    _seal_parents(parent_root, parents)
    parent_port = TerminalHoldoutParentsReader(parent_root, tmp_path / _OPENINGS)
    access = _observe_outcome_reads(monkeypatch)
    (tmp_path / "inputs/d25.jsonl").unlink()
    conclusion = _use_case(parent_port, holdout_source, TerminalConclusionPublisher(tmp_path / "out"), plan).execute()
    assert conclusion.tomorrow.terminal_holdout_opened
    assert not conclusion.d25.terminal_holdout_opened
    assert access.read_calls.count(tmp_path / "inputs/tomorrow.jsonl") == 201
    assert (tmp_path / "inputs/d25.jsonl") not in access.read_calls
    access.assert_closed()
    assert set(json.loads((tmp_path / _FIRST_OPENING).read_text())["partitions"]) == {"tomorrow"}


@pytest.mark.parametrize("profile_id", ["v1", "v2", "v3", "v5"])
def test_ready_bootstrap_consumes_real_fixture_rows_and_only_publication_can_repeat(tmp_path, profile_id):
    from tests.helpers.shared.configuration import SQLitePolicyFixture
    from trader.bootstrap import ExecuteResearchEvidence
    from trader.training.application.research_commands import HoldoutCommand

    config_dir = tmp_path / "config"
    shutil.copytree(_CONFIG, config_dir)
    if profile_id == "v1":
        path = config_dir / "research.json"
        configuration = json.loads(path.read_text())
        next(item for item in configuration["fit_date_candidates"] if item["profile"] == "v1")["dates"] = [750]
        path.write_text(json.dumps(configuration))
    parents = _Parents(profile_id=profile_id, fit_dates=61 if profile_id == "v5" else 750, vary_state=True)
    holdout_source, _plan = _inputs(tmp_path / "inputs", parents, config_dir=config_dir, vary_state=True)
    parent_root, output = tmp_path / "parents", tmp_path / "out"
    _seal_parents(parent_root, parents)
    command = HoldoutCommand(parent_root, tmp_path / "inputs", output, tmp_path / "data")
    conclusion = ExecuteResearchEvidence(
        command, config_dir=config_dir, strategy_config_path=config_dir / "strategy.json",
        sqlite_policy=SQLitePolicyFixture(), cancel_requested=lambda: False,
    )
    assert conclusion.tomorrow.metrics.evaluated_rows == conclusion.d25.metrics.evaluated_rows == 200
    assert conclusion.tomorrow.terminal_holdout_opened and conclusion.d25.terminal_holdout_opened
    assert conclusion.tomorrow.profile_id == conclusion.d25.profile_id == profile_id
    for report in (conclusion.tomorrow, conclusion.d25):
        assert report.research_identity == "eleven_layer_full_population"
        assert report.status == "historical_rejected"
        assert "net_excess_not_positive" in report.failure_reasons
        assert "net_excess_lower_bound_not_positive" in report.failure_reasons
        assert "bootstrap_lower_bound_not_positive" in report.failure_reasons
        assert "state_sample_below_40" not in report.failure_reasons
        assert all(count >= 40 for _label, count in report.metrics.state_sample_counts)
    original = (output / "cross_strategy/report.json").read_bytes()
    TerminalConclusionPublisher(output).publish(conclusion)
    assert (output / "cross_strategy/report.json").read_bytes() == original
    (tmp_path / "inputs/tomorrow.jsonl").unlink()
    with pytest.raises(TerminalHoldoutAlreadyOpenedError):
        ExecuteResearchEvidence(
            command, config_dir=config_dir, strategy_config_path=config_dir / "strategy.json",
            sqlite_policy=SQLitePolicyFixture(), cancel_requested=lambda: False,
        )
    assert holdout_source.inspect().research_plan_hash == _plan.content_hash


@pytest.mark.parametrize("failed_first_read", [False, True])
def test_cli_reopening_has_a_specific_error_even_after_a_burned_read(tmp_path, capsys, failed_first_read):
    from trader.entrypoints.cli import Main

    config = _cli_config(tmp_path)
    parents = _Parents()
    _inputs(tmp_path / "inputs", parents)
    parent_root = tmp_path / "parents"
    _seal_parents(parent_root, parents)
    if failed_first_read:
        (tmp_path / "inputs/tomorrow.jsonl").write_text("{broken\n")

    def run(evidence, output):
        return Main([
            "--config", str(config), "research-terminal-holdout",
            "--parent-artifact-dir", str(parent_root), "--evidence-dir", str(evidence),
            "--output-dir", str(output),
        ])

    assert run(tmp_path / "inputs", tmp_path / _OPENINGS / "v2") == 2
    assert json.loads(capsys.readouterr().out)["error_code"] == "invalid_parent_artifacts"
    assert not (tmp_path / _OPENINGS).exists()
    assert run(tmp_path / "inputs", tmp_path / "output") == (2 if failed_first_read else 1)
    first = json.loads(capsys.readouterr().out)
    assert first["production_authority"] is False
    if failed_first_read:
        assert first["error_code"] == "invalid_parent_artifacts"
    marker = (tmp_path / _FIRST_OPENING).read_bytes()
    assert not (parent_root / "terminal_opened.json").exists()
    shutil.copytree(parent_root, tmp_path / "copied-parents")
    parent_root = tmp_path / "copied-parents"
    assert Main([
        "--config", str(config), "research-terminal-holdout", "--preflight",
        "--parent-artifact-dir", str(parent_root), "--evidence-dir", str(tmp_path / "inputs"),
    ]) == 2
    assert json.loads(capsys.readouterr().out)["error_code"] == "terminal_holdout_already_opened"
    assert run(tmp_path / "different-inputs", tmp_path / "different-output") == 2
    second = json.loads(capsys.readouterr().out)
    assert second["error_code"] == "terminal_holdout_already_opened"
    assert second["production_authority"] is False
    assert (tmp_path / _FIRST_OPENING).read_bytes() == marker
    assert not (tmp_path / "different-inputs").exists()
    assert not (tmp_path / "different-output").exists()


def _preflight_args(root: Path) -> list[str]:
    return [
        "--config", str(_cli_config(root)), "research-terminal-holdout", "--preflight",
        "--parent-artifact-dir", str(root / "parents"), "--evidence-dir", str(root / "inputs"),
    ]


@pytest.mark.parametrize(("scope", "status", "strategies"), (
    ("both", "terminal_metadata_verified", ["tomorrow", "d25"]),
    ("partial", "terminal_metadata_partially_verified", ["tomorrow"]),
    ("daily_proxy", "historical_data_insufficient", []),
))
def test_preflight_cli_checks_only_declared_metadata_and_never_consumes_a_partition(
    tmp_path, monkeypatch, capsys, scope, status, strategies,
):
    from trader.entrypoints.cli import Main

    parents = _Parents()
    if scope == "daily_proxy":
        parents.values = tuple(
            replace(item, candidate_status="historical_daily_close_proxy_validated") for item in parents.values
        )
    else:
        _inputs(tmp_path / "inputs", parents, metadata_only=True)
        if scope == "partial":
            parents.values = (parents.values[0], replace(
                parents.values[1], candidate_status="historical_data_insufficient", failure_reasons=("missing_cost",),
                registration=None, date_split=None,
            ))
    _seal_parents(tmp_path / "parents", parents)
    access = _observe_outcome_reads(monkeypatch)
    args = _preflight_args(tmp_path)
    before = {file: file.read_bytes() for file in tmp_path.rglob("*") if file.is_file()}
    for _ in range(2):
        assert Main(args) == (0 if scope == "both" else 1)
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == status
        assert payload["scope"] == "terminal_metadata_only"
        assert payload["verified_strategies"] == strategies
        assert payload["minimum_sessions"] == 200
        assert bool(payload["evidence_hash"]) == bool(strategies)
        for key in ("memory_reserved", "outcome_rows_verified", "terminal_holdout_opened",
                    "return_validation_passed", "production_authority"):
            assert payload[key] is False
        for strategy in ("tomorrow", "d25"):
            item = payload[strategy]
            assert item["metadata_verified"] == (strategy in strategies)
            if strategy in strategies:
                assert item["declared_sessions"] == item["declared_rows"] == 200
                assert item["failure_reasons"] == []
            else:
                assert item["declared_sessions"] is item["declared_rows"] is None
                assert item["failure_reasons"] == (
                    ["missing_cost"] if scope == "partial" else ["historical_daily_close_proxy_validated"]
                )
    assert access.descriptors == access.read_calls == []
    assert {file: file.read_bytes() for file in tmp_path.rglob("*") if file.is_file()} == before
    assert (tmp_path / "inputs").exists() == bool(strategies)


def test_preflight_cli_rejects_writes_and_respects_the_durable_opening(tmp_path, capsys):
    from trader.entrypoints.cli import Main

    args = _preflight_args(tmp_path)
    output = tmp_path / "report.json"
    with pytest.raises(SystemExit) as incompatible:
        Main([*args, "--output-dir", str(tmp_path / "reports")])
    assert incompatible.value.code == 2
    assert Main([*args, "--output", str(output)]) == 2
    assert not output.exists() and not (tmp_path / "reports").exists()
    capsys.readouterr()
    marker = tmp_path / "parents/terminal_opened.json"
    marker.parent.mkdir()
    marker.write_bytes(b"already-opened")
    assert Main(args) == 2
    assert json.loads(capsys.readouterr().out)["error_code"] == "terminal_holdout_already_opened"
    assert marker.read_bytes() == b"already-opened"
    assert not (tmp_path / "inputs").exists()


def test_preflight_rejects_drift_future_registration_and_cancellation_before_access(tmp_path, monkeypatch):
    parents = _Parents()
    source, plan = _inputs(tmp_path / "inputs", parents, metadata_only=True)
    access = _observe_outcome_reads(monkeypatch)

    def inspect(*, year=2026, cancel=False):
        return InspectTerminalHoldout(
            parents, source, plan, now=lambda: datetime(year, 1, 1, tzinfo=ZoneInfo("Asia/Shanghai")),
            cancel_requested=lambda: cancel,
        )

    with pytest.raises(ResearchCancelledError):
        inspect(cancel=True)
    with pytest.raises(ValueError, match="research_registration_not_sealed_before_read"):
        inspect(year=2019)
    parents.values = (replace(parents.values[0], candidate_hash="e" * 64), parents.values[1])
    with pytest.raises(ValueError, match="sealed parents"):
        inspect()
    assert access.descriptors == access.read_calls == []
    assert not (tmp_path / _FIRST_OPENING).exists()


@pytest.mark.parametrize("conflict", ["missing_split", "null_ready_split", "overlapping_dates", "opened", "unbound", "other_root"])
def test_parent_codec_requires_the_complete_current_sealed_date_split(tmp_path, conflict):
    root = tmp_path / "parents"
    _seal_parents(root, _Parents())
    path = root / "terminal_parents.json"
    payload = json.loads(path.read_text())
    if conflict == "unbound":
        del payload["tomorrow"]["opening_path_hash"]
    elif conflict == "other_root":
        payload["tomorrow"]["opening_path_hash"] = CanonicalResearchHash("another-root")
    elif conflict == "missing_split":
        del payload["tomorrow"]["date_split"]
    elif conflict == "null_ready_split":
        payload["tomorrow"]["date_split"] = None
    elif conflict == "overlapping_dates":
        split = payload["tomorrow"]["date_split"]
        split["training_dates"][-1] = split["calibration_dates"][0]
    else:
        payload["tomorrow"]["date_split"]["terminal_holdout_opened"] = True
    payload.pop("content_hash")
    payload["content_hash"] = CanonicalResearchHash(payload)
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError):
        TerminalHoldoutParentsReader(root, tmp_path / _OPENINGS).read()
    assert not (root / "terminal_opened.json").exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX nonblocking input boundary")
@pytest.mark.parametrize("kind", ["parents", "plan", "rows"])
def test_terminal_codecs_reject_named_pipes_without_waiting_for_a_writer(tmp_path, kind):
    parents = _Parents()
    holdout_source, _plan = _inputs(tmp_path / "inputs", parents)
    evidence = holdout_source.inspect()
    parent_root = tmp_path / "parents"
    _seal_parents(parent_root, parents)
    path = {
        "parents": parent_root / "terminal_parents.json",
        "plan": tmp_path / "inputs/plan.json",
        "rows": tmp_path / "inputs/tomorrow.jsonl",
    }[kind]
    path.unlink()
    os.mkfifo(path)
    with pytest.raises(ValueError, match="regular_file_required"):
        if kind == "parents":
            TerminalHoldoutParentsReader(parent_root, tmp_path / _OPENINGS).read()
        elif kind == "plan":
            holdout_source.inspect()
        else:
            _open(holdout_source, evidence, ("tomorrow", "d25"))
    assert not (tmp_path / _FIRST_OPENING).exists()
