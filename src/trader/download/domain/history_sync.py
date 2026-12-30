"""Typed contracts for zero-argument historical synchronization."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Literal, Protocol, get_args

from trader.download.domain.baostock_daily import (
    BaoStockCalendar,
    BaoStockIndustryInterval,
    BaoStockSourceVersions,
)
from trader.download.domain.history_price_coverage import HistoryPriceCoverage
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.price_review import PriceReviewConfiguration, PriceReviewRequestBudgetPort
from trader.download.domain.published_history import PublishedHistoryWindow
from trader.download.domain.security_master import ListedSecurity

HistorySyncProgressStage = Literal[
    "initializing",
    "disk_profile",
    "loading_context",
    "supplier_login",
    "supplier_calendar",
    "supplier_universe",
    "supplier_industry",
    "supplier_daily_raw",
    "supplier_daily_qfq",
    "supplier_routing",
    "tencent_history",
    "baostock_repair",
    "history_st_reference",
    "history_published_gaps",
    "history_gap_inventory",
    "persisting_partitions",
    "preparing_partitions",
    "downloading_codes",
    "preparing_publication",
    "checking_partitions",
    "sealing_partitions",
    "publishing_snapshot",
    "confirming_download",
    "synchronization",
]
HistorySyncProgressState = Literal["started", "waiting", "retrying", "obtained", "completed", "failed", "cancelled"]
_PROGRESS_ITEM = re.compile(r"[0-9A-Za-z_.:-]{1,64}")
_PROGRESS_STAGES = frozenset(get_args(HistorySyncProgressStage))
_PROGRESS_STATES = frozenset(get_args(HistorySyncProgressState))
BAOSTOCK_MIN_QUERY_INTERVAL_SECONDS = 1.5
BAOSTOCK_PREPARATION_INTERVAL_SECONDS = 2.0
MAX_HISTORY_DOWNLOAD_SESSIONS = 800


@dataclass(frozen=True)
class HistoryWriteBatchPolicy:
    maximum_codes: int
    maximum_cells: int
    hdd_fresh_codes: int
    hdd_fresh_cells: int
    hdd_incremental_codes: int
    hdd_incremental_cells: int
    ssd_fresh_codes: int
    ssd_fresh_cells: int
    ssd_incremental_codes: int
    ssd_incremental_cells: int

    def __post_init__(self) -> None:
        code_values = (
            self.hdd_fresh_codes,
            self.hdd_incremental_codes,
            self.ssd_fresh_codes,
            self.ssd_incremental_codes,
        )
        cell_values = (
            self.hdd_fresh_cells,
            self.hdd_incremental_cells,
            self.ssd_fresh_cells,
            self.ssd_incremental_cells,
        )
        if (
            type(self.maximum_codes) is not int
            or type(self.maximum_cells) is not int
            or not 1 <= self.maximum_codes <= 64
            or not 1 <= self.maximum_cells <= 32768
            or any(type(value) is not int or not 1 <= value <= self.maximum_codes for value in code_values)
            or any(type(value) is not int or not 1 <= value <= self.maximum_cells for value in cell_values)
        ):
            raise ValueError("history write batch policy is invalid")


@dataclass(frozen=True)
class HistorySyncConfiguration:
    history_root: Path
    reference_root: Path
    sessions: int
    reread_sessions: int
    download_batch_size: int
    history_workers: int
    minimum_free_bytes: int
    supplier_timeout_seconds: float
    supplier_retries: int
    query_interval_seconds: float
    cancellation_grace_seconds: float
    progress_heartbeat_seconds: float
    write_batches: HistoryWriteBatchPolicy
    price_review: PriceReviewConfiguration = field(default_factory=PriceReviewConfiguration)
    tencent_timeout_seconds: float = 15.0
    tencent_retries: int = 2

    def __post_init__(self) -> None:
        if (
            type(self.sessions) is not int or not 1 <= self.sessions <= MAX_HISTORY_DOWNLOAD_SESSIONS
            or not 1 <= self.reread_sessions <= self.sessions
            or not 1 <= self.download_batch_size <= 256
            or not 1 <= self.history_workers <= 12
            or self.minimum_free_bytes < 0
            or self.supplier_timeout_seconds <= 0
            or not 0 <= self.supplier_retries <= 3
            or not 0.1 <= self.tencent_timeout_seconds <= 120
            or not 0 <= self.tencent_retries <= 2
            or self.query_interval_seconds < BAOSTOCK_MIN_QUERY_INTERVAL_SECONDS
            or not 0 < self.cancellation_grace_seconds <= 10.0
            or not 0 < self.progress_heartbeat_seconds <= self.supplier_timeout_seconds
        ):
            raise ValueError("history synchronization configuration is invalid")


@dataclass(frozen=True)
class HistoryIndustryReadiness:
    requested_codes: int
    candidate_codes: int
    point_in_time_codes: int
    source: str = "capco"
    failure_category: str | None = None

    def __post_init__(self) -> None:
        if (
            any(type(value) is not int for value in (self.requested_codes, self.candidate_codes, self.point_in_time_codes))
            or not 0 <= self.point_in_time_codes <= self.candidate_codes <= self.requested_codes
            or self.source != "capco"
        ):
            raise ValueError("history_industry_readiness_invalid")

    @property
    def ready(self) -> bool:
        return self.failure_category is None and self.requested_codes > 0 and self.point_in_time_codes == self.requested_codes


@dataclass(frozen=True)
class HistorySupplierContext:
    calendar: BaoStockCalendar
    universe: tuple[ListedSecurity, ...]
    source_versions: BaoStockSourceVersions
    industry_intervals: tuple[BaoStockIndustryInterval, ...] = ()
    st_evidence: tuple[HistoryStEvidence, ...] = ()
    reference_id: str | None = None
    industry_readiness: HistoryIndustryReadiness | None = None

    def __post_init__(self) -> None:
        universe = tuple(sorted(self.universe, key=lambda item: item.code))
        intervals = tuple(sorted(self.industry_intervals, key=lambda item: (item.code, item.effective_from)))
        codes = {item.code for item in universe}
        if not universe or len(codes) != len(universe) or any(item.code not in codes for item in intervals):
            raise ValueError("history supplier context is invalid")
        object.__setattr__(self, "universe", universe)
        object.__setattr__(self, "industry_intervals", intervals)


@dataclass(frozen=True)
class HistoryGapSummary:
    price_pair_cells: int
    failed_codes: int

    def __post_init__(self) -> None:
        if any(
            type(value) is not int or value < 0
            for value in (
                self.price_pair_cells,
                self.failed_codes,
            )
        ):
            raise ValueError("history gap summary is invalid")


@dataclass(frozen=True)
class HistoryRepairSummary:
    attempted: int
    repaired: int
    skipped: int
    supplier_seconds: float = 0.0
    source_seconds: float = 0.0
    price_read_seconds: float = 0.0
    recheck_read_seconds: float = 0.0
    connection_seconds: float = 0.0
    query_seconds: float = 0.0
    decode_seconds: float = 0.0
    qualification_seconds: float = 0.0
    persistence_seconds: float = 0.0

    def __post_init__(self) -> None:
        if (
            not 0 <= self.repaired <= self.attempted
            or self.skipped < 0
            or any(
                not math.isfinite(seconds) or seconds < 0.0
                for seconds in (
                    self.supplier_seconds, self.source_seconds, self.price_read_seconds, self.recheck_read_seconds,
                    self.connection_seconds, self.query_seconds, self.decode_seconds,
                    self.qualification_seconds, self.persistence_seconds,
                )
            )
        ):
            raise ValueError("history_repair_summary_invalid")


@dataclass(frozen=True)
class HistoryTencentSummary:
    processed_codes: int
    succeeded_codes: int
    failed_codes: int
    overlap_conflicts: int
    partial_codes: int = 0
    pending_codes: int = 0
    reused_codes: int = 0

    def __post_init__(self) -> None:
        if (
            any(
                type(value) is not int or value < 0
                for value in (
                    self.processed_codes,
                    self.succeeded_codes,
                    self.failed_codes,
                    self.overlap_conflicts,
                    self.partial_codes,
                    self.pending_codes,
                    self.reused_codes,
                )
            )
            or self.succeeded_codes + self.failed_codes + self.partial_codes != self.processed_codes
            or self.overlap_conflicts > self.failed_codes
            or self.pending_codes > self.failed_codes
            or self.reused_codes > self.succeeded_codes
        ):
            raise ValueError("history Tencent summary is invalid")

    @property
    def other_failures(self) -> int:
        return self.failed_codes - self.overlap_conflicts


@dataclass(frozen=True)
class HistoryStEligibilitySummary:
    clear: int
    ever_st: int
    unknown: int

    def __post_init__(self) -> None:
        if any(type(value) is not int or value < 0 for value in (self.clear, self.ever_st, self.unknown)):
            raise ValueError("history ST eligibility summary is invalid")

    @property
    def total(self) -> int:
        return self.clear + self.ever_st + self.unknown


@dataclass(frozen=True)
class HistoryStCheckFailure:
    code: str
    name: str
    reason: str
    diagnostic: str
    attempts: int
    maximum_attempts: int
    elapsed_seconds: float
    timeout_seconds: float

    def __post_init__(self) -> None:
        if (
            len(self.code) != 6 or not self.code.isdigit() or not self.reason
            or type(self.attempts) is not int or type(self.maximum_attempts) is not int
            or not 0 <= self.attempts <= self.maximum_attempts or self.maximum_attempts < 1
            or not math.isfinite(self.elapsed_seconds) or self.elapsed_seconds < 0
            or not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0
        ):
            raise ValueError("history_st_check_failure_invalid")

    @property
    def is_empty_history(self) -> bool:
        return self.reason == "history_st_name_history_empty"


@dataclass(frozen=True)
class HistoryStCheckProgress:
    processed: int
    persisted: int
    total: int
    summary: HistoryStEligibilitySummary | None = None
    failures: tuple[HistoryStCheckFailure, ...] = ()
    cache_only: bool = False
    request_limit: int | None = None
    reused_empty_histories: int = 0
    check_report_unreadable: bool = False
    check_report_unsaved: bool = False

    def __post_init__(self) -> None:
        if (
            any(type(value) is not int for value in (self.processed, self.persisted, self.total))
            or not 0 <= self.persisted <= self.processed <= self.total
            or type(self.cache_only) is not bool
            or self.request_limit is not None and (type(self.request_limit) is not int or self.request_limit < 1)
            or type(self.reused_empty_histories) is not int or not 0 <= self.reused_empty_histories <= self.processed
            or type(self.check_report_unreadable) is not bool or type(self.check_report_unsaved) is not bool
            or self.summary is not None and (
                self.processed != self.total or self.persisted != self.total or self.summary.total != self.total
            )
        ):
            raise ValueError("history_st_check_progress_invalid")


@dataclass(frozen=True)
class HistoryPipelineProgress:
    downloaded_codes: int
    queued_codes: int
    download_seconds: float
    write_seconds: float
    backpressure_seconds: float
    inflight_codes: int = 0
    pending_codes: int = 0
    oldest_inflight_seconds: float = 0.0
    read_seconds: float = 0.0
    validation_seconds: float = 0.0
    unconfirmed_write_seconds: float = 0.0
    network_completed_codes: int = 0
    reused_codes: int = 0
    writing_codes: int = 0
    oldest_inflight_code: str | None = None
    seconds_since_commit: float = 0.0
    write_operation: str = "空闲"

    def __post_init__(self) -> None:
        if self.writing_codes > self.queued_codes or (
            self.oldest_inflight_code is not None and not re.fullmatch(r"[0-9]{6}", self.oldest_inflight_code)
        ):
            raise ValueError("history_pipeline_progress_invalid")
        if any(
            type(value) is not int or value < 0
            for value in (
                self.downloaded_codes,
                self.queued_codes,
                self.inflight_codes,
                self.pending_codes,
                self.network_completed_codes,
                self.reused_codes,
                self.writing_codes,
            )
        ) or any(
            not math.isfinite(value) or value < 0
            for value in (
                self.download_seconds,
                self.write_seconds,
                self.backpressure_seconds,
                self.oldest_inflight_seconds,
                self.read_seconds,
                self.validation_seconds,
                self.unconfirmed_write_seconds,
                self.seconds_since_commit,
            )
        ):
            raise ValueError("history_pipeline_progress_invalid")


@dataclass(frozen=True)
class HistoryStockRequest:
    code: str
    name: str
    start: date
    end: date
    state: Literal["started", "finished"]

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[0-9]{6}", self.code) or self.start > self.end or self.state not in {"started", "finished"}:
            raise ValueError("history_stock_request_invalid")


@dataclass(frozen=True)
class HistorySyncProgress:
    stage: HistorySyncProgressStage
    state: HistorySyncProgressState
    completed_units: int
    total_units: int
    current_item: str | None = None
    attempt: int = 1
    max_attempts: int = 1
    call_elapsed_seconds: float = 0.0
    supplier_source: Literal["baostock", "tencent"] | None = None
    requested_sessions: int | None = None
    gap_summary: HistoryGapSummary | None = None
    tencent_summary: HistoryTencentSummary | None = None
    st_summary: HistoryStEligibilitySummary | None = None
    failure_reason: str | None = None
    cache_hit: bool | None = None
    required_free_bytes: int | None = None
    price_coverage: HistoryPriceCoverage | None = None
    pipeline: HistoryPipelineProgress | None = None
    current_name: str | None = None
    industry_missing_codes: int | None = None
    failure_detail: str | None = None
    repair_summary: HistoryRepairSummary | None = None
    requested_from: date | None = None
    requested_to: date | None = None
    stock_download_seconds: float | None = None
    stock_read_seconds: float | None = None
    stock_validation_seconds: float | None = None
    request: HistoryStockRequest | None = None
    data_source: str | None = None
    retry_delay_seconds: float | None = None

    def __post_init__(self) -> None:
        if self.state == "obtained" and (self.stage != "baostock_repair" or self.current_item is None):
            raise ValueError("history_repair_obtained_identity_invalid")
        if self.request is not None and (self.stage != "tencent_history" or self.current_item != self.request.code):
            raise ValueError("history_stock_request_identity_invalid")
        if any(value is not None and (not math.isfinite(value) or value < 0) for value in (
            self.stock_download_seconds, self.stock_read_seconds, self.stock_validation_seconds,
        )) or (self.requested_from is None) != (self.requested_to is None) or (
            self.requested_from is not None and self.requested_to is not None and self.requested_from > self.requested_to
        ):
            raise ValueError("history_stock_progress_invalid")
        if (
            self.stage not in _PROGRESS_STAGES
            or self.state not in _PROGRESS_STATES
            or type(self.completed_units) is not int
            or type(self.total_units) is not int
            or not 0 <= self.completed_units <= self.total_units
            or type(self.attempt) is not int
            or type(self.max_attempts) is not int
            or not 1 <= self.attempt <= self.max_attempts
            or not math.isfinite(self.call_elapsed_seconds)
            or self.call_elapsed_seconds < 0.0
            or self.retry_delay_seconds is not None and (
                self.state != "retrying"
                or type(self.retry_delay_seconds) not in (int, float)
                or not math.isfinite(self.retry_delay_seconds)
                or self.retry_delay_seconds < 0.0
            )
            or (self.current_item is not None and _PROGRESS_ITEM.fullmatch(self.current_item) is None)
            or (self.current_name is not None and (self.current_item is None or not self.current_name.strip()))
            or (
                self.industry_missing_codes is not None
                and (
                    type(self.industry_missing_codes) is not int
                    or self.industry_missing_codes < 0
                    or self.stage != "supplier_industry"
                    or self.state != "completed"
                )
            )
            or (
                self.failure_detail is not None
                and (self.state != "failed" or not re.fullmatch(r"[0-9A-Za-z_.:> -]{1,512}", self.failure_detail))
            )
            or self.supplier_source not in (None, "baostock", "tencent")
            or self.data_source is not None and not self.data_source.strip()
            or (
                self.required_free_bytes is not None
                and (
                    type(self.required_free_bytes) is not int
                    or self.required_free_bytes < 0
                    or self.stage != "preparing_partitions"
                )
            )
            or (
                self.cache_hit is not None
                and (type(self.cache_hit) is not bool or self.stage != "supplier_industry" or self.state != "completed")
            )
            or (self.supplier_source is None) != (self.requested_sessions is None)
            or (
                self.requested_sessions is not None
                and (type(self.requested_sessions) is not int or not 1 <= self.requested_sessions <= 2000)
            )
            or (
                self.tencent_summary is not None
                and (
                    self.stage != "tencent_history"
                    or self.state != "completed"
                    or self.current_item is not None
                    or self.tencent_summary.processed_codes != self.completed_units
                    or self.completed_units != self.total_units
                    or self.supplier_source is not None
                )
            )
            or (
                self.st_summary is not None
                and (
                    self.stage != "history_st_reference"
                    or self.completed_units != self.total_units
                    or self.st_summary.total != self.total_units
                )
            )
            or (
                self.failure_reason is not None
                and (self.state != "failed" or _PROGRESS_ITEM.fullmatch(self.failure_reason) is None)
            )
        ):
            raise ValueError("history synchronization progress is invalid")


class HistorySyncProgressPort(Protocol):
    def publish(self, progress: HistorySyncProgress) -> None: ...


class HistoryTwoStageSupplierPort(Protocol):
    def load_context(self, as_of: date, sessions: int) -> HistorySupplierContext: ...

    def fetch_tencent_window(
        self,
        security: ListedSecurity,
        dates: tuple[date, ...],
        *,
        request_budget: PriceReviewRequestBudgetPort | None = None,
    ) -> PublishedHistoryWindow: ...

    def fetch_baostock_window(self, security: ListedSecurity, dates: tuple[date, ...]) -> PublishedHistoryWindow: ...


__all__ = [
    "MAX_HISTORY_DOWNLOAD_SESSIONS",
    "HistoryIndustryReadiness",
    "HistorySupplierContext",
    "HistorySyncConfiguration",
    "HistorySyncProgress",
    "HistorySyncProgressPort",
    "HistorySyncProgressStage",
    "HistoryGapSummary",
    "HistoryStEligibilitySummary",
    "HistoryStCheckFailure",
    "HistoryStCheckProgress",
    "HistoryTencentSummary",
    "HistoryTwoStageSupplierPort",
    "HistoryPipelineProgress",
    "HistoryStockRequest",
]
