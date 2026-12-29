"""One immutable official reference input shared by a manual download wave."""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from trader.download.domain.baostock_daily import BaoStockCalendar
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.security_eligibility import IsStSecurityName
from trader.download.domain.security_master import ListedSecurity
from trader.infra.serialization.canonical_codec import CanonicalDigest


def SelectEligibleSecurities(
    universe: tuple[ListedSecurity, ...], st_evidence: tuple[HistoryStEvidence, ...]
) -> tuple[ListedSecurity, ...]:
    """Select download securities, excluding known ST while retaining unknown evidence."""
    codes = tuple(item.code for item in universe)
    if (
        not codes
        or len(codes) > 12_000
        or codes != tuple(sorted(set(codes)))
        or tuple(item.code for item in st_evidence) != codes
    ):
        raise ValueError("prepared_reference_incomplete")
    return tuple(
        security
        for security, evidence in zip(universe, st_evidence, strict=True)
        if evidence.status != "ever_st" and not IsStSecurityName(security.name)
    )


@dataclass(frozen=True)
class PreparedReference:
    official_universe: tuple[ListedSecurity, ...]
    st_evidence: tuple[HistoryStEvidence, ...]
    checked_at: datetime
    open_dates: tuple[date, ...]
    industry_version: str | None = None
    identity: str = field(init=False)

    def __post_init__(self) -> None:
        SelectEligibleSecurities(self.official_universe, self.st_evidence)
        if (
            self.checked_at.tzinfo is None
            or self.checked_at.utcoffset() != timedelta(hours=8)
            or any(item.checked_on != self.checked_at.date() for item in self.st_evidence)
            or not self.open_dates
            or len(self.open_dates) > 20_000
            or self.open_dates != tuple(sorted(set(self.open_dates)))
            or self.open_dates[-1] < self.checked_at.date()
        ):
            raise ValueError("prepared_reference_incomplete")
        object.__setattr__(
            self,
            "identity",
            CanonicalDigest(
                {
                    "official": tuple(item.content_hash for item in self.official_universe),
                    "st": tuple((item.code, item.checked_on.isoformat(), item.status) for item in self.st_evidence),
                    "checked_on": self.checked_at.date().isoformat(),
                    "open_dates": tuple(day.isoformat() for day in self.open_dates),
                    "industry_version": self.industry_version,
                }
            ),
        )

    @property
    def eligible_universe(self) -> tuple[ListedSecurity, ...]:
        return SelectEligibleSecurities(self.official_universe, self.st_evidence)

    def calendar(self, as_of: date, sessions: int) -> BaoStockCalendar:
        dates = tuple(day for day in self.open_dates if day <= as_of)
        if not 1 <= sessions <= 2000 or len(dates) < sessions or as_of > self.open_dates[-1]:
            raise ValueError("prepared_calendar_incomplete")
        return BaoStockCalendar(dates[-sessions:])


@dataclass(frozen=True, slots=True)
class PreparedReferenceObservation:
    """Facts finished collecting during a particular local reference session."""

    reference: PreparedReference
    completed_at: datetime

    def __post_init__(self) -> None:
        if (
            self.completed_at.utcoffset() != timedelta(hours=8)
            or self.completed_at.date() != self.reference.checked_at.date()
            or self.completed_at < self.reference.checked_at
        ):
            raise ValueError("reference_observation_time_invalid")


@dataclass(frozen=True, slots=True)
class HistoryReferenceBinding:
    """Bind an official publication to the exact exclusions applied to its history."""

    publication_id: str
    exclusions: tuple[str, ...]

    @classmethod
    def parse(cls, key: str) -> "HistoryReferenceBinding":
        publication_id, *codes = key.split(",")
        return cls(publication_id, tuple(codes))

    @property
    def key(self) -> str:
        return ",".join((self.publication_id, *self.exclusions))

    def select(self, reference: PreparedReference) -> tuple[ListedSecurity, ...]:
        eligible = reference.eligible_universe
        excluded = frozenset(self.exclusions)
        if reference.identity != self.publication_id or self.exclusions != tuple(
            item.code for item in eligible if item.code in excluded
        ):
            raise ValueError("history_reference_exclusions_invalid")
        return tuple(item for item in eligible if item.code not in excluded)


def RecordedHistoryPopulations(
    reference: PreparedReference, binding: HistoryReferenceBinding,
) -> tuple[tuple[ListedSecurity, ...], ...]:
    """Return the distinct nonempty ST cohorts whose original identities may be recorded."""
    downloaded = binding.select(reference)
    if binding.exclusions:
        return (downloaded,) if downloaded else ()
    verified_codes = frozenset(item.code for item in reference.st_evidence if item.status == "clear")
    verified = tuple(item for item in downloaded if item.code in verified_codes)
    if verified == downloaded or not verified:
        return (downloaded,) if downloaded else ()
    return verified, downloaded


__all__ = [
    "HistoryReferenceBinding",
    "PreparedReference",
    "PreparedReferenceObservation",
    "RecordedHistoryPopulations",
    "SelectEligibleSecurities",
]
