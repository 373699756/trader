"""Read independently acquired observations, without promoting a supplier quote to an issuer fact."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from types import MappingProxyType
from typing import Literal

from trader.download.domain.company_event_extraction import CompanyDocumentRiskRelevant
from trader.download.domain.company_evidence import CompanyFinancial
from trader.download.domain.company_source_records import CompanyFinancialSourceValues
from trader.download.domain.company_sync import CompanySyncFamily, CompanySyncRoundScope
from trader.download.infra.company_financial_observations import ReadCompanyFinancialObservations
from trader.download.infra.company_ratio_publication import CompanyRatioQueryDigest
from trader.infra.serialization.fields import IsFiniteNumber
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_connection import SQLiteConnection, SQLiteConnectionOptions, SQLiteSession, SQLiteTransaction
from trader.infra.sqlite_policy import SQLiteIoPolicy


@dataclass(frozen=True, slots=True)
class FinancialReview:
    code: str
    report: CompanyFinancial
    observed_at: datetime
    digest: str
    disclosure_id: str
    status: str
    fields: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class RatioReview:
    code: str
    day: date
    ratio_pct: float
    observed_at: datetime
    digest: str
    shares: int | None = None
    share_type: str | None = None
    prior_day: date | None = None
    prior_pct: float | None = None


@dataclass(frozen=True, slots=True)
class NoticeReview:
    code: str
    day: date
    observed_at: datetime
    digest: str
    evidence_id: str
    title: str


@dataclass(frozen=True, slots=True)
class CompanyReviewInputs:
    financial: Mapping[str, FinancialReview]
    pledge: Mapping[str, RatioReview]
    unlock: Mapping[tuple[str, date], RatioReview]
    notices: tuple[NoticeReview, ...]

    def latest(self, published_at: datetime) -> datetime:
        return max(
            max((row.observed_at for row in self.financial.values()), default=published_at),
            max((p.observed_at for p in self.pledge.values()), default=published_at),
            max((u.observed_at for u in self.unlock.values()), default=published_at),
            max((n.observed_at for n in self.notices), default=published_at),
            published_at,
        )


EMPTY_REVIEWS = CompanyReviewInputs(MappingProxyType({}), MappingProxyType({}), MappingProxyType({}), ())


def _financial(db: SQLiteConnection, check: Callable[[], None]) -> dict[str, FinancialReview]:
    latest = db.run("SELECT * FROM financial_latest WHERE status!='retained_only' ORDER BY code LIMIT 12001").fetchall()
    if len(latest) > 12000:
        raise ValueError("review_population_exceeded")
    sources = {
        (entry.financial.code, entry.financial.report_date.isoformat(), entry.record_hash): entry
        for entry in ReadCompanyFinancialObservations(db, [row["code"] for row in latest])
    }
    result = {}
    for row in latest:
        check()
        code = row["code"]
        source = sources.get((code, row["report_date"], row["record_hash"]))
        if (not source or code in result
                or row["url"].lower() != f"https://static.cninfo.com.cn/finalpage/{row['published_at'][:10]}/{row['identity']}.pdf"):
            raise ValueError("company_review_financial_identity")
        status = row["status"]
        values = CompanyFinancial(code, source.financial.report_date, source.financial.published_at, *row[5:13])
        marks = dict(item.split("=", 1) for item in (row["field_status"] or "").split(",") if item)
        fields = []
        for (field, value), (_, prior) in zip(
            CompanyFinancialSourceValues(values), CompanyFinancialSourceValues(source.financial), strict=True,
        ):
            if value != prior and field not in marks:
                raise ValueError("company_review_unsupported_change")
            fields.append((field, marks.get(field, "supplier" if value is not None else "unverified")))
        observed = max(source.observed_at, datetime.fromisoformat(row["verified_link_at"]))
        if row["checked_at"]:
            observed = max(observed, datetime.fromisoformat(row["checked_at"]))
        result[code] = FinancialReview(code, values, observed, source.record_hash, row["identity"], status, tuple(fields))
    return result


def _notices(
    db: SQLiteConnection, check: Callable[[], None],
) -> tuple[NoticeReview, ...]:
    rows = db.run("""
        SELECT code,identity,title,published_at,url,record_hash,observed_at
        FROM official_disclosure WHERE published_at >= (
          SELECT date(MAX(observed_at),'-120 days') FROM official_disclosure
        ) ORDER BY code,identity LIMIT 100001
    """)
    notices = []
    for index, (code, key, title, stamp, url, digest, seen) in enumerate(rows):
        if index >= 100000:
            raise ValueError("company_review_notice_limit")
        check()
        if not (title.isprintable() and 0 < len(title) <= 200 and (
            "业绩预告" in title or "业绩快报" in title or CompanyDocumentRiskRelevant(title)
        )):
            continue
        published, observed = datetime.fromisoformat(stamp), datetime.fromisoformat(seen)
        expected = f"https://static.cninfo.com.cn/finalpage/{published.date()}/{key}.pdf"
        if url.lower() == expected and key.isascii() and key.isdigit() and published <= observed:
            notices.append(NoticeReview(code, published.date(), observed, digest, key, title))
    return tuple(notices)


def _external_ratios(
    db: SQLiteConnection, check: Callable[[], None],
) -> tuple[dict[str, RatioReview], dict[tuple[str, date], RatioReview]]:
    pledges: dict[str, RatioReview] = {}
    unlocks: dict[tuple[str, date], RatioReview] = {}
    for report, page, stamp, digest, raw in db.run(
        "SELECT report,page,queried_at,digest,response FROM external_ratio_page ORDER BY report,page"
    ):
        check()
        if (report not in {"RPT_CSDC_LIST", "RPT_LIFT_STAGE"} or not 1 <= page <= 256
                or len(raw) > 8 * 1024 * 1024 or hashlib.sha256(raw).hexdigest() != digest):
            raise ValueError("review_ratio_page_invalid")
        payload = json.loads(raw)
        records = payload["result"]["data"]
        if payload["success"] is not True or not isinstance(records, list) or len(records) > 500:
            raise ValueError("review_ratio_page_invalid")
        pledge = report == "RPT_CSDC_LIST"
        by_id = {(x["SECURITY_CODE"], x["TRADE_DATE" if pledge else "FREE_DATE"][:10]): x for x in records}
        if len(by_id) != len(records):
            raise ValueError("review_ratio_duplicate")
        for code, day, ratio in db.run(
            "SELECT code,day,ratio_pct FROM external_ratio WHERE report=? AND page=? AND active=1", (report, page),
        ):
            item = by_id.get((code, day))
            if item is None or item["SECUCODE"].split(".")[0] != code:
                raise ValueError("review_ratio_identity_invalid")
            value = item["PLEDGE_RATIO" if pledge else "TOTAL_RATIO"]
            if not IsFiniteNumber(value) or not math.isclose(ratio, value * (1 if pledge else 100), rel_tol=1e-12):
                raise ValueError("review_ratio_value_invalid")
            day_value, observed = date.fromisoformat(day), datetime.fromisoformat(stamp)
            if pledge:
                pledges[code] = RatioReview(code, day_value, ratio, observed, digest)
            else:
                quantity = item.get("CURRENT_FREE_SHARES")
                shares = round(quantity * 10000) if IsFiniteNumber(quantity) and quantity >= 0 else None
                unlocks[code, day_value] = RatioReview(
                    code, day_value, ratio, observed, digest, shares, item.get("FREE_SHARES_TYPE"),
                )
    return pledges, unlocks


def _scopes(journal: SQLiteConnection, check: Callable[[], None]) -> Iterator[CompanySyncRoundScope]:
    """A completed round keeps its original membership and ordered producer list."""
    for round_id, cutoff in journal.run("SELECT round_id,cutoff FROM company_sync_round ORDER BY cutoff DESC,round_id"):
        check()
        codes = tuple(row[0] for row in journal.run(
            "SELECT code FROM company_sync_code WHERE round_id=? ORDER BY code", (round_id,),
        ))
        families = tuple(CompanySyncFamily(row[0]) for row in journal.run(
            "SELECT family FROM company_sync_plan WHERE round_id=? ORDER BY position", (round_id,),
        ))
        yield CompanySyncRoundScope(codes, datetime.fromisoformat(cutoff), families)


def _latest_batch(
    db: SQLiteConnection, scope: CompanySyncRoundScope, component: Literal["pledge", "unlock"], window: int,
) -> tuple[RatioReview, ...] | None:
    if CompanySyncFamily(component) not in scope.families:
        return None
    day = scope.cutoff.date()
    end = day + timedelta(days=window)
    if component == "pledge":
        result = db.run("SELECT day FROM company_pledge_day WHERE scope=?", (scope.identity,)).fetchone()
        if result is None:
            return None
        day = end = date.fromisoformat(result[0])
        if day > scope.cutoff.date():
            return None
    digest = CompanyRatioQueryDigest(db, scope, component, scope.codes, day, end)
    if digest is None:
        return None
    rows = tuple(RatioReview(code, date.fromisoformat(stamp), ratio, scope.cutoff, digest) for code, stamp, ratio in db.run(
        "SELECT code,day,ratio FROM company_ratio_observation WHERE scope=? AND component=?", (scope.identity, component),
    ))
    if any(not day <= row.day <= end for row in rows):
        raise ValueError("company_review_ratio_window_invalid")
    return rows


def _refresh(
    db: SQLiteConnection, scopes: Iterator[CompanySyncRoundScope], window: int, pledges: dict[str, RatioReview],
    unlocks: dict[tuple[str, date], RatioReview], check: Callable[[], None],
) -> tuple[NoticeReview, ...]:
    batches: dict[date, dict[str, RatioReview]] = {}
    for entry in pledges.values():
        batches.setdefault(entry.day, {})[entry.code] = entry
    unlock_stamp = max((entry.observed_at for entry in unlocks.values()), default=None)
    latest = None
    for scope in scopes:
        if latest is None:
            latest = scope
        # Newer rounds may repeat a weekly pledge date or have incomplete source pages.
        need_pledge = len(batches) < 2 or scope.cutoff.date() >= min(batches)
        need_unlock = unlock_stamp is None or scope.cutoff >= unlock_stamp
        if not need_pledge and not need_unlock:
            break
        if need_pledge:
            current = _latest_batch(db, scope, "pledge", window)
            if current:
                day = current[0].day
                if day not in batches or scope.cutoff > max(row.observed_at for row in batches[day].values()):
                    batches[day] = {row.code: row for row in current}
                if len(batches) > 2:
                    del batches[min(batches)]
        check()
        if need_unlock:
            fresh = _latest_batch(db, scope, "unlock", window)
            if fresh is not None:
                # Keep one complete window, including a verified empty window.
                previous = unlocks.copy()
                unlocks.clear()
                for row in fresh:
                    prior = previous.get((row.code, row.day))
                    if (prior and prior.observed_at == row.observed_at
                            and math.isclose(prior.ratio_pct, row.ratio_pct, rel_tol=1e-12)):
                        row = prior
                    unlocks[row.code, row.day] = row
                unlock_stamp = scope.cutoff
    if latest is None:
        return ()
    if batches:
        days = sorted(batches, reverse=True)
        earlier = batches[days[1]] if len(days) > 1 else {}
        pledges.clear()
        for row in batches[days[0]].values():
            prior = earlier.get(row.code)
            if prior and prior.observed_at <= row.observed_at:
                row = replace(row, prior_day=prior.day, prior_pct=prior.ratio_pct)
            pledges[row.code] = row
    check()
    notices = db.run("""
        SELECT c.code,d.published_at,d.record_hash,d.source_key,d.title
        FROM disclosures d JOIN disclosure_codes c ON c.disclosure_id=d.id
        WHERE d.source='cninfo' AND d.kind='announcement' AND d.published_at>=? AND d.published_at<=?
          AND (d.title LIKE '%业绩预告%' OR d.title LIKE '%业绩快报%' OR d.published_at>=?)
          AND NOT EXISTS(SELECT 1 FROM disclosure_codes x WHERE x.disclosure_id=d.id AND x.code<>c.code)
        ORDER BY c.code,d.published_at DESC,d.source_key
    """, ((latest.cutoff.date() - timedelta(days=120)).isoformat(), latest.cutoff.isoformat(),
          (latest.cutoff.date() - timedelta(days=7)).isoformat()))
    return tuple(NoticeReview(code, date.fromisoformat(stamp[:10]), latest.cutoff, digest, key, title)
                 for code, stamp, digest, key, title in notices if title.isprintable() and 0 < len(title) <= 200
                 and key.isascii() and key.isdigit() and (
                     "业绩预告" in title or "业绩快报" in title or CompanyDocumentRiskRelevant(title)
                 ))


def ReadCompanyReviewInputs(
    paths: DataPaths, policy: SQLiteIoPolicy, *, unlock_days: int, check: Callable[[], None],
) -> CompanyReviewInputs:
    """Run under the Company writer lock. The source archive never participates in scoring."""
    external = paths.company.parent / "financial_evidence.sqlite3"
    options = SQLiteConnectionOptions(read_only=True, query_only=True)
    financial: dict[str, FinancialReview] = {}
    pledges: dict[str, RatioReview] = {}
    unlocks: dict[tuple[str, date], RatioReview] = {}
    notices: tuple[NoticeReview, ...] = ()
    if external.is_file():
        with SQLiteSession(external, options, sqlite_policy=policy) as db, SQLiteTransaction(db):
            try:
                financial = _financial(db, check)
                pledges, unlocks = _external_ratios(db, check)
                notices = _notices(db, check)
            except (TypeError, IndexError, AttributeError, KeyError, OverflowError, RecursionError) as exc:
                raise ValueError("company_review_source_invalid") from exc
    if paths.company_sync.is_file() and paths.company_sources.is_file():
        with (
            SQLiteSession(paths.company_sync, options, sqlite_policy=policy) as journal, SQLiteTransaction(journal),
            SQLiteSession(paths.company_sources, options, sqlite_policy=policy) as db, SQLiteTransaction(db),
        ):
            notices += _refresh(db, _scopes(journal, check), unlock_days, pledges, unlocks, check)
    return CompanyReviewInputs(MappingProxyType(financial), MappingProxyType(pledges), MappingProxyType(unlocks), notices)


def ProjectRatioReview(row: RatioReview | None, *, unlock: bool = False) -> dict[str, object] | None:
    if row is None:
        return None
    return {
        "day": row.day, "ratio_pct": row.ratio_pct, "observed_at": row.observed_at, "source_sha256": row.digest,
        "shares": row.shares, "share_type": row.share_type, "prior_day": row.prior_day, "prior_pct": row.prior_pct,
        "change_pct_points": None if row.prior_pct is None else round(row.ratio_pct - row.prior_pct, 8),
        "denominator": "total_shares" if unlock else None,
    }


def ProjectFinancialReview(row: FinancialReview | None) -> dict[str, object] | None:
    if row is None:
        return None
    return {
        "day": row.report.report_date, "observed_at": row.observed_at, "source_sha256": row.digest,
        "disclosure_id": row.disclosure_id, "status": row.status, "field_status": dict(row.fields),
        "values": dict(CompanyFinancialSourceValues(row.report)),
    }


__all__ = [
    "CompanyReviewInputs", "EMPTY_REVIEWS", "ProjectFinancialReview", "ProjectRatioReview", "ReadCompanyReviewInputs",
]
