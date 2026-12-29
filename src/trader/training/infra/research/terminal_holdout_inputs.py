"""Bounded external terminal inputs with a durable, first-writer opening record."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from datetime import date
from pathlib import Path
from typing import cast

from trader.infra.atomic_files.json import SyncDirectory
from trader.infra.regular_file import OpenRegularFile, ReadRegularFile, RegularFileStream
from trader.infra.serialization.sealing import PublishImmutable
from trader.infra.settings.parser import Boolean, Integer, Number, RequireExactKeys, RequireMapping, Text
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.application.terminal_holdout_execution import (
    ResearchCancelledError,
    TerminalHoldoutAlreadyOpenedError,
    TerminalPreparedInputsPort,
)
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash, ResearchRowsHash
from trader.training.domain.evaluation.research_registration import ResearchNotReadyError
from trader.training.domain.evaluation.terminal_holdout import (
    TerminalDecision,
    TerminalHoldoutParentState,
    TerminalHoldoutRow,
    TerminalStrategy,
    ValidateTerminalRow,
)
from trader.training.domain.evaluation.terminal_inputs import (
    EstimateTerminalWorkingSet,
    TerminalHoldoutEvidence,
    TerminalHoldoutPartition,
    TerminalInputFootprint,
)
from trader.training.infra.research.registration_codec import DecodeResearchPredictionTarget, DecodeStateRegistration
from trader.training.infra.research.selection_evidence import DecodeProductionEvidence

_MAX_OPENINGS = 256
_PartitionDates = tuple[tuple[TerminalStrategy, tuple[date, ...]], ...]


def _check_receipt(path: Path, profile: ScoringProfileId, requested: _PartitionDates) -> None:
    record = _object(json.loads(ReadRegularFile(path, maximum_bytes=1024 * 1024)))
    RequireExactKeys(record, {"profile_id", "partitions", "evidence_hash", "content_hash"}, "terminal_opening")
    partitions = RequireMapping(record, "partitions")
    if (
        record["profile_id"] != profile or not partitions or set(partitions) - {"tomorrow", "d25"}
        or re.fullmatch(r"[0-9a-f]{64}", Text(record, "evidence_hash")) is None
        or record["content_hash"] != CanonicalResearchHash((profile, partitions, record["evidence_hash"]))
    ):
        raise ValueError("terminal_opening_invalid")
    for strategy, days in partitions.items():
        if not isinstance(days, list) or not 1 <= len(days) <= 20_000 or any(not isinstance(day, str) for day in days):
            raise ValueError("terminal_opening_dates_invalid")
        prior = tuple(date.fromisoformat(day) for day in days)
        if prior != tuple(sorted(set(prior))):
            raise ValueError("terminal_opening_dates_invalid")
        prior_dates = set(prior)
        if any(name == strategy and not prior_dates.isdisjoint(dates) for name, dates in requested):
            raise TerminalHoldoutAlreadyOpenedError("terminal_holdout_already_opened")


class TerminalHoldoutInputFiles:
    def __init__(self, root: Path, openings: Path, *, cancel_requested: Callable[[], bool] | None = None) -> None:
        self._root = root
        self._openings = openings
        self._cancel = cancel_requested

    def check_unopened(self, parents: tuple[TerminalHoldoutParentState, TerminalHoldoutParentState]) -> None:
        profile = parents[0].profile_id
        if profile is None or parents[1].profile_id != profile:
            raise ValueError("terminal_strategy_profile_pair_mismatch")
        strategies: tuple[TerminalStrategy, ...] = ("tomorrow", "d25")
        requested = tuple(
            (strategy, parent.date_split.terminal_holdout_dates)
            for strategy, parent in zip(strategies, parents, strict=True)
            if parent.ready and parent.date_split is not None
        )
        self._next_opening(profile, requested)

    def _next_opening(self, profile: ScoringProfileId, requested: _PartitionDates) -> Path:
        # All competing combinations, including an individual strategy and a pair,
        # contend for the same next receipt. A scan never creates a file or directory.
        root = self._openings / profile
        try:
            if root.resolve() != root or not requested:
                raise ValueError("terminal_opening_location_invalid")
            names: set[str] = set()
            try:
                entries = os.scandir(root)
            except FileNotFoundError:
                return root / "1.json"
            with entries:
                for count, entry in enumerate(entries, 1):
                    if count > _MAX_OPENINGS + 8:
                        raise ValueError("terminal_opening_limit")
                    if not re.fullmatch(r"\.\d+\.json\.[a-z0-9_]+\.tmp", entry.name):
                        names.add(entry.name)
            if len(names) >= _MAX_OPENINGS or names != {f"{number}.json" for number in range(1, len(names) + 1)}:
                raise ValueError("terminal_opening_history_incomplete")
            for index in range(1, len(names) + 1):
                self._check()
                _check_receipt(root / f"{index}.json", profile, requested)
            return root / f"{len(names) + 1}.json"
        except ResearchCancelledError:
            raise
        except (OSError, ValueError) as exc:
            raise ResearchNotReadyError("terminal_opening_history_unverified") from exc

    def _check(self) -> None:
        if self._cancel is not None and self._cancel():
            raise ResearchCancelledError("research_cancelled")

    def inspect(self) -> TerminalHoldoutEvidence:
        path = self._root / "plan.json"
        self._check()
        encoded = ReadRegularFile(path, maximum_bytes=16 * 1024 * 1024)
        raw = _object(json.loads(encoded))
        RequireExactKeys(raw, {"research_plan_hash", "tomorrow", "d25"}, "terminal_inputs")
        return TerminalHoldoutEvidence(
            Text(raw, "research_plan_hash"),
            _partition(RequireMapping(raw, "tomorrow"), "tomorrow"),
            _partition(RequireMapping(raw, "d25"), "d25"),
        )

    @contextmanager
    def prepare(
        self, evidence: TerminalHoldoutEvidence, strategies: tuple[TerminalStrategy, ...]
    ) -> Iterator[TerminalPreparedInputsPort]:
        if not strategies or len(set(strategies)) != len(strategies) or any(value not in {"tomorrow", "d25"} for value in strategies):
            raise ValueError("terminal opening requires an explicit strategy set")
        if self.inspect() != evidence:
            raise ValueError("terminal metadata changed after admission")
        footprints = []
        with ExitStack() as resources:
            streams: dict[TerminalStrategy, RegularFileStream] = {}
            for partition in (evidence.tomorrow, evidence.d25):
                if partition.strategy not in strategies:
                    continue
                stream = resources.enter_context(OpenRegularFile(
                    self._root / f"{partition.strategy}.jsonl", maximum_bytes=4 * 1024**3, check=self._check,
                ))
                streams[partition.strategy] = stream
                footprints.append(TerminalInputFootprint(partition.row_count, len(partition.trade_dates), os.fstat(stream.fileno()).st_size))
            yield _PreparedInputs(self, evidence, strategies, streams, EstimateTerminalWorkingSet(tuple(footprints)))

    def _open_once(
        self, evidence: TerminalHoldoutEvidence, strategies: tuple[TerminalStrategy, ...],
        streams: Mapping[TerminalStrategy, RegularFileStream],
    ) -> tuple[tuple[TerminalHoldoutRow, ...], tuple[TerminalHoldoutRow, ...]]:
        self._check()
        profile = evidence.tomorrow.profile_id
        if evidence.d25.profile_id != profile:
            raise ValueError("terminal_strategy_profile_pair_mismatch")
        requested = tuple(
            (part.strategy, part.trade_dates) for part in (evidence.tomorrow, evidence.d25) if part.strategy in strategies
        )
        partitions = {name: [day.isoformat() for day in dates] for name, dates in requested}
        evidence_hash = evidence.content_hash
        opening = json.dumps({
            "profile_id": profile, "partitions": partitions, "evidence_hash": evidence_hash,
            "content_hash": CanonicalResearchHash((profile, partitions, evidence_hash)),
        }, sort_keys=True)
        marker = self._next_opening(profile, requested)
        # Persist every newly created directory entry, including a new data root.
        ancestor = self._openings.parent.parent
        while not ancestor.exists() and ancestor != ancestor.parent:
            ancestor = ancestor.parent

        def verify_inputs() -> None:
            if self.inspect() != evidence:
                raise ValueError("terminal metadata changed after admission")
            for stream in streams.values():
                stream.verify()
            self._check()

        if not PublishImmutable(marker, opening + "\n", before_publish=verify_inputs):
            # Recheck the winning claim to distinguish overlap from an unrelated writer.
            self._next_opening(profile, requested)
            raise ResearchNotReadyError("terminal_opening_busy")
        for directory in marker.parents:
            SyncDirectory(directory)
            if directory == ancestor:
                break
        self._check()
        tomorrow = self._read(evidence.tomorrow, streams["tomorrow"]) if "tomorrow" in strategies else ()
        d25 = self._read(evidence.d25, streams["d25"]) if "d25" in strategies else ()
        return tomorrow, d25

    def _read(self, partition: TerminalHoldoutPartition, stream: RegularFileStream) -> tuple[TerminalHoldoutRow, ...]:
        rows: list[TerminalHoldoutRow] = []
        digest = hashlib.sha256()
        state = partition.state_registration
        if state is None:
            raise ValueError("terminal_state_registration_missing")
        states = {day.trade_date: state.states(day) for day in state.days}
        while encoded := stream.readline(16_385):
            self._check()
            if len(encoded) > 16_384 or len(rows) >= partition.row_count:
                raise ValueError("terminal_outcome_line_or_row_limit")
            digest.update(encoded)
            row = _row(_object(json.loads(encoded)))
            ValidateTerminalRow(partition.strategy, partition.profile_id, row)
            if states.get(row.trade_date) != (row.market_state, row.volatility_state, row.liquidity_state):
                raise ValueError("terminal_daily_state_differs_from_registration")
            rows.append(row)
        if (
            digest.hexdigest() != partition.rows_sha256 or len(rows) != partition.row_count
            or tuple(sorted({row.trade_date for row in rows})) != partition.trade_dates
        ):
            raise ValueError("terminal outcomes differ from their sealed metadata")
        membership = sorted((row.trade_date, row.code, row.board) for row in rows)
        if ResearchRowsHash(membership) != partition.board_membership_hash:
            raise ValueError("terminal_board_membership_differs_from_parent")
        return tuple(rows)


class _PreparedInputs:
    def __init__(
        self, owner: TerminalHoldoutInputFiles, evidence: TerminalHoldoutEvidence,
        strategies: tuple[TerminalStrategy, ...], streams: Mapping[TerminalStrategy, RegularFileStream], memory_bytes: int,
    ) -> None:
        self._owner, self._evidence, self._strategies = owner, evidence, strategies
        self._streams, self._memory_bytes = streams, memory_bytes

    @property
    def memory_bytes(self) -> int:
        return self._memory_bytes

    def open_once(self) -> tuple[tuple[TerminalHoldoutRow, ...], tuple[TerminalHoldoutRow, ...]]:
        return self._owner._open_once(self._evidence, self._strategies, self._streams)


def _object(raw: object) -> Mapping[str, object]:
    if not isinstance(raw, dict) or any(not isinstance(key, str) for key in raw):
        raise ValueError("terminal input must contain JSON objects")
    return raw


def _partition(raw: Mapping[str, object], strategy: TerminalStrategy) -> TerminalHoldoutPartition:
    RequireExactKeys(raw, {
        "parent_hash", "candidate_hash", "trade_dates", "rows_sha256", "row_count", "profile_id",
        "registration_hash", "state_registration", "prediction_target", "board_membership_hash",
    }, "terminal_partition")
    dates = raw["trade_dates"]
    if not isinstance(dates, list) or len(dates) > 20_000 or any(not isinstance(value, str) for value in dates):
        raise ValueError("terminal partition date metadata is invalid")
    digest = Text(raw, "rows_sha256")
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("terminal row digest is invalid")
    return TerminalHoldoutPartition(
        strategy, Text(raw, "parent_hash"), Text(raw, "candidate_hash"),
        tuple(date.fromisoformat(value) for value in dates), digest, Integer(raw, "row_count", minimum=1),
        cast(ScoringProfileId, Text(raw, "profile_id")), Text(raw, "registration_hash"),
        None if raw["state_registration"] is None else DecodeStateRegistration(RequireMapping(raw, "state_registration")),
        DecodeResearchPredictionTarget(Text(raw, "prediction_target")),
        Text(raw, "board_membership_hash"),
    )


def _numbers(raw: Mapping[str, object], name: str) -> tuple[float, ...]:
    values = raw[name]
    if not isinstance(values, list) or len(values) > 4:
        raise ValueError("terminal outcome return vector is invalid")
    return tuple(Number({"value": value}, "value") for value in values)


def _row(raw: Mapping[str, object]) -> TerminalHoldoutRow:
    has_event_rank = raw.get("event_rank_model_hash") is not None
    RequireExactKeys(raw, {
        "trade_date", "code", "board", "industry", "market_state", "volatility_state", "liquidity_state",
        "ranking_score", "local_score", "entry_price", "exit_prices", "benchmark_returns", "selected",
        "baseline_selected", "severe_loss", "baseline_severe_loss", "mae_atr20", "baseline_mae_atr20",
        "exit_untradable", "baseline_exit_untradable", "capacity", "baseline_capacity", "point_in_time_parity",
        "decision", "target_probability", "event_rank_model_hash",
        *({"event_rank_raw"} if has_event_rank else set()),
    }, "terminal_row")
    decision = RequireMapping(raw, "decision")
    RequireExactKeys(decision, {
        "candidate_eligible", "benchmark_eligible", "control", "local_hard_veto", "risk_eligible", "action_eligible", "capacity_sufficient",
    }, "terminal_decision")
    return TerminalHoldoutRow(
        trade_date=date.fromisoformat(Text(raw, "trade_date")), code=Text(raw, "code"), board=Text(raw, "board"),
        industry=Text(raw, "industry"), market_state=Text(raw, "market_state"),
        volatility_state=Text(raw, "volatility_state"), liquidity_state=Text(raw, "liquidity_state"),
        ranking_score=Number(raw, "ranking_score"), local_score=Number(raw, "local_score"),
        target_probability=Number(raw, "target_probability"),
        event_rank_model_hash=Text(raw, "event_rank_model_hash") if raw["event_rank_model_hash"] is not None else None,
        event_rank_raw=Number(raw, "event_rank_raw") if has_event_rank else None,
        entry_price=Number(raw, "entry_price"),
        exit_prices=_numbers(raw, "exit_prices"),
        benchmark_returns=_numbers(raw, "benchmark_returns"),
        decision=TerminalDecision(
            candidate_eligible=Boolean(decision, "candidate_eligible"),
            benchmark_eligible=Boolean(decision, "benchmark_eligible"),
            control=DecodeProductionEvidence(RequireMapping(decision, "control")),
            local_hard_veto=Boolean(decision, "local_hard_veto"),
            risk_eligible=Boolean(decision, "risk_eligible"),
            action_eligible=Boolean(decision, "action_eligible"),
            capacity_sufficient=Boolean(decision, "capacity_sufficient"),
        ),
        selected=Boolean(raw, "selected"), baseline_selected=Boolean(raw, "baseline_selected"),
        severe_loss=Boolean(raw, "severe_loss"), baseline_severe_loss=Boolean(raw, "baseline_severe_loss"),
        mae_atr20=Number(raw, "mae_atr20"), baseline_mae_atr20=Number(raw, "baseline_mae_atr20"),
        exit_untradable=Boolean(raw, "exit_untradable"), baseline_exit_untradable=Boolean(raw, "baseline_exit_untradable"),
        capacity=Number(raw, "capacity"), baseline_capacity=Number(raw, "baseline_capacity"),
        point_in_time_parity=Boolean(raw, "point_in_time_parity"),
    )
