"""Prepare one immutable reference cut through explicitly injected supplier ports."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Literal, Protocol

from trader.download.application.progress_message import (
    ProgressField,
    ProgressLevel,
    ProgressMessage,
    ProgressState,
    ProgressTask,
)
from trader.download.domain.exchange_calendar import PREDICTION_CALENDAR_SESSIONS, FutureSessionCount
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.prepared_reference import PreparedReference, SelectEligibleSecurities
from trader.download.domain.security_master import ListedSecurity


class ReferenceCalendarSourceError(ValueError):
    """The source calendar cannot safely supply the requested observation."""


@dataclass(frozen=True, slots=True)
class ReferenceCalendarProgress:
    """A calendar read or refresh, before the reference publication is committed."""

    status: Literal["running", "complete", "reused"]
    sources: tuple[str, ...]
    failure: str = ""


class ReferenceDatabaseIncompatibleError(ValueError):
    """The reference repository does not satisfy the current storage contract."""


class ReferenceStEvidenceChangedError(ValueError):
    """A concurrent ST checkpoint superseded the evidence used to prepare this reference."""

    def __init__(self, evidence: tuple[HistoryStEvidence, ...]) -> None:
        super().__init__("reference_st_evidence_changed")
        self.evidence = evidence


class IndustryDatabaseIncompatibleError(ValueError):
    """Only the industry download is incompatible with its current contract."""


class IndustryPublicationExpiredError(ValueError):
    """The earliest industry receipt reached its refresh deadline."""

    def __init__(self) -> None:
        super().__init__("current_industry_publication_expired")


class IndustryVersionPort(Protocol):
    @property
    def data_version(self) -> str: ...

    @property
    def received_at(self) -> datetime: ...


@dataclass(frozen=True)
class ReferencePreparationSources:
    st: str
    calendar: str
    industry: str

    def __post_init__(self) -> None:
        if any(not value.strip() for value in (self.st, self.calendar, self.industry)):
            raise ValueError("reference_preparation_source_invalid")


@dataclass(frozen=True)
class ReferencePreparationDependencies:
    st_evidence: Callable[[tuple[ListedSecurity, ...], date], tuple[HistoryStEvidence, ...]]
    calendar: Callable[[], tuple[date, ...]]
    industries: Callable[[datetime, tuple[ListedSecurity, ...], tuple[date, ...]], tuple[IndustryVersionPort, ...]]
    publish: Callable[[PreparedReference, tuple[HistoryStEvidence, ...]], PreparedReference]
    cancelled: Callable[[], bool]
    sources: ReferencePreparationSources


def PrepareReference(
    universe: tuple[ListedSecurity, ...],
    observed_at: datetime,
    dependencies: ReferencePreparationDependencies,
    *,
    report: Callable[[ProgressMessage], None] | None = None,
) -> PreparedReference:
    if dependencies.cancelled():
        raise RuntimeError("reference_preparation_cancelled")
    _report(report, "ST资格", f"总体 {len(universe)} 股", source=dependencies.sources.st, state="开始")
    source_evidence = dependencies.st_evidence(universe, observed_at.date())
    _report(report, "ST资格", f"完成核验 {len(source_evidence)} 股", source=dependencies.sources.st, state="完成")
    if dependencies.cancelled():
        raise RuntimeError("reference_preparation_cancelled")
    population = tuple(sorted(universe, key=lambda item: item.code))
    calendar = None
    retried = False
    while True:
        evidence = tuple(
            replace(item, checked_on=observed_at.date()) for item in sorted(source_evidence, key=lambda item: item.code)
        )
        eligible = SelectEligibleSecurities(population, evidence)
        if not eligible:
            raise ValueError("sync_population_empty")
        if calendar is None:
            _report(report, "交易日历", "检查有效缓存或请求来源", source=dependencies.sources.calendar, state="开始")
            calendar = dependencies.calendar()
            if not calendar or not calendar[0] <= observed_at.date() <= calendar[-1]:
                raise ValueError("reference_calendar_unavailable")
            remaining = FutureSessionCount(calendar, observed_at.date())
            short = remaining < PREDICTION_CALENDAR_SESSIONS
            details = f"交易日 {len(calendar)} 日，覆盖至 {calendar[-1]}，观察日后 {remaining} 个交易日"
            if short:
                affected = "Tomorrow 和 D25" if not remaining else "D25"
                details += f"，{affected} 的预测日期不足，保留已知日历继续同步"
            _report(
                report, "交易日历", details, ProgressLevel.WARNING if short else ProgressLevel.NORMAL,
                source=dependencies.sources.calendar, state="完成",
            )
        if dependencies.cancelled():
            raise RuntimeError("reference_preparation_cancelled")
        industries = _prepare_industries(observed_at, eligible, calendar, dependencies, report)
        completed_at = max(observed_at, *(item.received_at for item in industries)) if industries else observed_at
        reference = PreparedReference(population, evidence, completed_at, calendar, industries[0].data_version if industries else None)
        if dependencies.cancelled():
            raise RuntimeError("reference_preparation_cancelled")
        _report(report, "参考发布", "开始保存证券、ST资格及交易日历", source="本地", state="开始")
        try:
            published = dependencies.publish(reference, source_evidence)
        except ReferenceStEvidenceChangedError as exc:
            if retried or any(item.checked_on > observed_at.date() for item in exc.evidence):
                raise
            retried = True
            source_evidence = exc.evidence
            _report(report, "ST资格", "准备期间ST证据已更新，重新核对资格和行业", ProgressLevel.WARNING, source="本地")
            continue
        _report(report, "参考发布", "保存证券、ST资格及交易日历", ProgressLevel.SUCCESS, source="本地", state="完成")
        return published


def _prepare_industries(
    observed_at: datetime,
    eligible: tuple[ListedSecurity, ...],
    calendar: tuple[date, ...],
    dependencies: ReferencePreparationDependencies,
    report: Callable[[ProgressMessage], None] | None,
) -> tuple[IndustryVersionPort, ...]:
    _report(report, "当前行业", "开始准备，完成后继续下载", source=dependencies.sources.industry, state="开始")
    try:
        industries = dependencies.industries(observed_at, eligible, calendar)
    except IndustryPublicationExpiredError:
        industries = ()
        _report(
            report, "当前行业", "行业原件在准备期间已到期，保留已下载的原件。本次不绑定行业，继续资料同步",
            ProgressLevel.WARNING, source=dependencies.sources.industry, state="失败",
        )
    except IndustryDatabaseIncompatibleError:
        industries = ()
        _report(
            report, "当前行业",
            "行业下载库结构不兼容。请将 metadata/industry.sqlite3 及配套文件移至备份后重新下载行业资料。其他资料同步继续。",
            ProgressLevel.WARNING,
            source=dependencies.sources.industry,
            state="失败",
        )
    except (OSError, RuntimeError, ValueError) as exc:
        industries = ()
        _report(report, "当前行业", f"准备失败（{type(exc).__name__}），继续资料同步", ProgressLevel.WARNING,
                source=dependencies.sources.industry, state="失败")
    else:
        if any(item.received_at.date() > observed_at.date() for item in industries):
            # This publication remains available at its real receipt time. The ST cut belongs to the opening day.
            industries = ()
            _report(report, "当前行业", "行业发布已跨日，保留其实际收到时间，本次参考不绑定次日行业",
                    ProgressLevel.WARNING, source=dependencies.sources.industry, state="处理中")
        missing = len(eligible) - len(industries)
        _report(
            report,
            "当前行业",
            f"准备完成 {len(industries)}/{len(eligible)} 股，缺分类 {missing} 股，继续资料同步" if industries else "行业资料不可用，继续资料同步",
            ProgressLevel.SUCCESS if industries and missing == 0 else ProgressLevel.WARNING,
            source=dependencies.sources.industry,
            state="完成",
        )
    return industries


def _report(
    report: Callable[[ProgressMessage], None] | None,
    stage: str,
    details: str,
    level: ProgressLevel = ProgressLevel.NORMAL,
    *,
    source: str,
    state: ProgressState = "处理中",
) -> None:
    if report is not None:
        report(ProgressMessage(
            (ProgressField(details, level), ProgressField(f"来源 {source}")), task=ProgressTask("参考", stage, stage), state=state,
            finished=state in {"完成", "失败", "取消"},
        ))


__all__ = [
    "IndustryDatabaseIncompatibleError",
    "IndustryPublicationExpiredError",
    "ReferenceCalendarProgress",
    "ReferenceCalendarSourceError",
    "IndustryVersionPort", "PrepareReference", "ReferenceDatabaseIncompatibleError", "ReferencePreparationDependencies",
    "ReferencePreparationSources", "ReferenceStEvidenceChangedError",
]
