"""Current typed source observations; independent from request and publication logs."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from trader.download.domain.company_annual_income import CompanyAnnualIncome, CompanyAnnualIncomeRequest
from trader.download.domain.company_evidence import (
    CompanyInputValidationFailure,
    CompanyRatio,
    DisclosurePartition,
    Market,
    StructuredCompanyPage,
    StructuredCompanyQuery,
)
from trader.download.domain.company_sync import CompanyStructuredDownloadProgress, CompanySyncFamily
from trader.download.infra.company_source_schema import COMPANY_SOURCE_SCHEMA
from trader.download.infra.company_sync_io import CompanySyncIoBudget
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_connection import (
    EnsureSQLiteSchema,
    SQLiteConnection,
    SQLiteConnectionOptions,
    SQLiteSession,
    SQLiteTransaction,
)
from trader.infra.sqlite_policy import SQLiteIoPolicy


@dataclass(frozen=True, slots=True)
class CompanyRecoveredInput:
    code: str
    source: str
    source_key: str
    record_hash: str
    body_hash: bytes


def CompanyRatioPageDigest(
    start: date, end: date, eligible: tuple[str, ...] | None, page_hash: str, retained: tuple[CompanyRatio, ...],
) -> str:
    """Bind the population filter and the exact observations retained from this page."""
    return CanonicalDigest((start, end, eligible, page_hash,
        tuple((row.code, row.day, float(row.ratio_pct)) for row in retained)))


def RecordRecoveredCompanyInput(
    connection: SQLiteConnection, scope: str, item: CompanyRecoveredInput, *, material_restored: bool = False,
) -> None:
    """Queue the exact recovered material in the caller's source transaction."""
    connection.run(
        """INSERT INTO company_recovered_input VALUES(?,?,?,?,?,?,0)
           ON CONFLICT(scope,code,source,source_key,record_hash,body_hash) DO UPDATE SET prepared=0 WHERE ?""",
        (scope, item.code, item.source, item.source_key, item.record_hash, item.body_hash, int(material_restored)),
    )


def ReadCompanyLatestAnnouncementWindow(
    connection: SQLiteConnection, scope: str, cutoff: datetime, market: Market,
) -> date | None:
    """Verify the original increment without advancing it from later coverage."""
    rows = connection.run("SELECT task,input_hash FROM company_source_task WHERE scope=? AND family=?",
                          (scope, f"latest_announcement_window:{market}")).fetchall()
    if not rows:
        return None
    start = date.fromisoformat(rows[0][0])
    if (len(rows) != 1 or not cutoff.date() - timedelta(days=365) < start <= cutoff.date()
        or rows[0][1] != CanonicalDigest((market, start, cutoff))):
        raise ValueError("company_latest_announcement_window_invalid")
    return start


class SQLiteCompanySyncInputs:
    def __init__(self, path: Path, *, sqlite_policy: SQLiteIoPolicy, io_budget: CompanySyncIoBudget | None = None) -> None:
        self.path, self._sqlite_policy = path, sqlite_policy
        self._io_budget = io_budget

    @contextmanager
    def _session(self, path: Path, options: SQLiteConnectionOptions | None = None, *,
        sqlite_policy: SQLiteIoPolicy, cancel_requested: Callable[[], bool] | None = None) -> Iterator[SQLiteConnection]:
        actual_options = SQLiteConnectionOptions() if options is None else options
        if self._io_budget is not None:
            with self._io_budget.session(path, actual_options, sqlite_policy=sqlite_policy, cancel_requested=cancel_requested) as connection:
                yield connection
        else:
            with SQLiteSession(path, actual_options, sqlite_policy=sqlite_policy, cancel_requested=cancel_requested) as connection:
                yield connection

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection:
            EnsureSQLiteSchema(connection, COMPANY_SOURCE_SCHEMA, allow_create=True, exact=True)

    def validate_existing(self) -> None:
        if self.path.exists():
            with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
                EnsureSQLiteSchema(connection, COMPANY_SOURCE_SCHEMA, exact=True)

    def ratio_cursor(self, scope: str, query: StructuredCompanyQuery, cutoff: datetime) -> StructuredCompanyQuery | None:
        component = _query(query, cutoff)
        progress = self.ratio_download_progress(scope, component)
        if progress is None:
            return StructuredCompanyQuery(query.component, query.start, query.end)
        if progress.accepted_pages == progress.expected_pages:
            if progress.accepted_rows != progress.expected_rows:
                raise ValueError("company_ratio_source_count_mismatch")
            return None
        return StructuredCompanyQuery(
            component=query.component,
            start=query.start,
            end=query.end,
            page=progress.accepted_pages + 1,
            expected_rows=progress.expected_rows,
            received_rows=progress.accepted_rows,
        )

    def ratio_download_progress(
        self, scope: str, component: Literal["pledge", "unlock"],
    ) -> CompanyStructuredDownloadProgress | None:
        """Read the exact persisted supplier page prefix for one fixed scope."""
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            row = connection.run(
                "SELECT MAX(page),pages,total,SUM(raw_count) FROM company_source_page WHERE scope=? AND component=?",
                (scope, component),
            ).require_one()
        if row[0] is None:
            return None
        return CompanyStructuredDownloadProgress(
            family=CompanySyncFamily(component),
            accepted_pages=row[0],
            expected_pages=row[1],
            accepted_rows=row[3],
            expected_rows=row[2],
        )

    def pledge_day(self, scope: str) -> date | None:
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            row = connection.run("SELECT day FROM company_pledge_day WHERE scope=?", (scope,)).fetchone()
            return date.fromisoformat(row[0]) if row is not None else None

    def freeze_pledge_day(self, scope: str, day: date, cutoff: datetime) -> None:
        today = cutoff.astimezone(ZoneInfo("Asia/Shanghai")).date()
        if not today - timedelta(days=365) <= day <= today:
            raise CompanyInputValidationFailure("company_pledge_snapshot_day_outside_window")
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection, immediate=True):
            old = connection.run("SELECT day FROM company_pledge_day WHERE scope=?", (scope,)).fetchone()
            if old is not None and old[0] != day.isoformat():
                raise ValueError("company_pledge_snapshot_day_changed")
            connection.run("INSERT OR IGNORE INTO company_pledge_day VALUES(?,?)", (scope, day.isoformat()))

    def accept_ratios(self, scope: str, query: StructuredCompanyQuery, page: StructuredCompanyPage, cutoff: datetime, *, eligible_codes: tuple[str, ...] | None = None) -> None:
        _query(query, cutoff)
        if (page.component != query.component or page.page != query.page or page.financials
            or query.expected_rows is not None and page.total != query.expected_rows
            or page.pages != max(1, (page.total + 499) // 500)
            or page.row_count != len(page.ratios)
            or page.row_count != min(500, page.total - query.received_rows)
            or any(not query.start <= item.day <= query.end for item in page.ratios)):
            raise CompanyInputValidationFailure("company_ratio_source_page_mismatch")
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection, immediate=True):
            row = connection.run(
                "SELECT page,pages,total,last_day,last_code FROM company_source_page "
                "WHERE scope=? AND component=? ORDER BY page DESC LIMIT 1", (scope, query.component),
            ).fetchone()
            if page.page != (1 if row is None else row[0] + 1) or row is not None and (page.pages, page.total) != (row[1], row[2]):
                raise ValueError("company_ratio_source_pagination_changed")
            previous = None if row is None or row[3] is None else (row[3], row[4])
            retained = []
            for item in page.ratios:
                key = (item.day.isoformat(), item.code)
                if previous is not None and key <= previous:
                    raise CompanyInputValidationFailure("company_ratio_source_key_order_invalid")
                previous = key
                if eligible_codes is not None and item.code not in eligible_codes:
                    continue
                retained.append(item)
                connection.run("INSERT INTO company_ratio_observation VALUES(?,?,?,?,?)", (scope, query.component, item.code, item.day.isoformat(), item.ratio_pct))
            last_day, last_code = previous if previous is not None else (None, None)
            page_hash = CanonicalDigest(page)
            connection.run("INSERT INTO company_source_page VALUES(?,?,?,?,?,?,?,?,?)", (
                scope, query.component, page.page, page.pages, page.total, page.row_count, page_hash, last_day, last_code,
            ))
            # A page count alone cannot distinguish a short query from the full risk window.
            connection.run("INSERT INTO company_source_task VALUES(?,?,?,?,?)", (
                scope, "ratio_query:" + query.component, str(page.page), len(retained),
                CompanyRatioPageDigest(query.start, query.end, eligible_codes, page_hash, tuple(retained)),
            ))

    def ratios(self, scope: str, component: str) -> tuple[CompanyRatio, ...]:
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            return tuple(CompanyRatio(row[0], date.fromisoformat(row[1]), row[2]) for row in connection.run(
                "SELECT code,day,ratio FROM company_ratio_observation WHERE scope=? AND component=? ORDER BY code,day", (scope, component),
            ))

    def freeze_latest_announcement_windows(
        self, scope: str, cutoff: datetime, markets: tuple[Market, ...],
    ) -> tuple[DisclosurePartition, ...]:
        """Bind each increment to its last confirmed directory day before any coverage is reopened."""
        today = cutoff.date()
        windows = []
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection, immediate=True):
            for market in markets:
                family = f"latest_announcement_window:{market}"
                start = ReadCompanyLatestAnnouncementWindow(connection, scope, cutoff, market)
                if start is None:
                    floor = (today - timedelta(days=365)).isoformat()
                    # Historical backfill can certify an old directory long after its publication day.
                    # Only a same-day check or a verified daily increment establishes a daily watermark.
                    daily = connection.run("""SELECT MAX(end_date) FROM coverage WHERE market=? AND start_date=end_date
                        AND substr(checked_at,1,10)=end_date AND end_date>? AND end_date<=? AND checked_at<=?""",
                        (market, floor, today.isoformat(), cutoff.isoformat())).require_one()[0]
                    checked = connection.run("""SELECT task,input_hash FROM company_source_task WHERE family=?
                        AND substr(task,1,10)>? AND task<=? ORDER BY task DESC LIMIT 1""",
                        (f"latest_announcement_checked:{market}", floor, cutoff.isoformat())).fetchone()
                    confirmed = [] if daily is None else [date.fromisoformat(daily)]
                    if checked is not None:
                        previous_cutoff = datetime.fromisoformat(checked[0])
                        if checked[1] != CanonicalDigest((market, previous_cutoff)):
                            raise ValueError("company_latest_announcement_check_invalid")
                        confirmed.append(previous_cutoff.date())
                    # Reconcile this last sampled day after its close in case it was still in progress.
                    start = max(confirmed, default=today)
                    connection.run("INSERT INTO company_source_task VALUES(?,?,?,0,?)",
                                   (scope, family, start.isoformat(), CanonicalDigest((market, start, cutoff))))
                windows.append(DisclosurePartition(market, start, today))
        return tuple(windows)

    def task_done(self, scope: str, family: str, task: str) -> bool:
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            return connection.run("SELECT 1 FROM company_source_task WHERE scope=? AND family=? AND task=?", (scope, family, task)).fetchone() is not None

    def announcement_turn(self, scope: str, partition: str) -> Literal["directory", "risk", "unlock"]:
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            row = connection.run("""SELECT
                EXISTS(SELECT 1 FROM company_source_task WHERE scope=? AND family='announcement_document_turn' AND task=?),
                EXISTS(SELECT 1 FROM company_source_task WHERE scope=? AND family='announcements' AND task='prefer_unlock')""",
                (scope, partition, scope)).require_one()
            if row[0]:
                return "directory"
            return "unlock" if row[1] else "risk"

    def complete_announcement_turn(self, scope: str, partition: str, *, chose_unlock: bool) -> None:
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection, immediate=True):
            recorded = connection.run("INSERT OR IGNORE INTO company_source_task VALUES(?,'announcement_document_turn',?,0,?)",
                (scope, partition, partition))
            if recorded.rowcount:
                if chose_unlock:
                    connection.run("DELETE FROM company_source_task WHERE scope=? AND family='announcements' AND task='prefer_unlock'", (scope,))
                else:
                    connection.run("INSERT OR IGNORE INTO company_source_task VALUES(?,'announcements','prefer_unlock',0,?)", (scope, partition))


    def field_input_identity(self, scope: str) -> str:
        """Bind only the structured inputs consumed by local field compilation."""
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection):
            annuals = tuple(tuple(row) for row in connection.run(
                "SELECT code,report_date,disclosed_at,updated_at,observed_at,currency,revenue,record_hash "
                "FROM company_annual_income_observation WHERE scope=? ORDER BY code,report_date,disclosed_at,updated_at",
                (scope,),
            ))
            recovered = tuple((row[0], row[1], row[2], row[3], row[4].hex()) for row in connection.run(
                "SELECT code,source,source_key,record_hash,body_hash FROM company_recovered_input WHERE scope=? ORDER BY code,source,source_key,record_hash,body_hash", (scope,),
            ))
            return CanonicalDigest((annuals, recovered))

    def record_recovered(self, scope: str, item: CompanyRecoveredInput) -> None:
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection, immediate=True):
            RecordRecoveredCompanyInput(connection, scope, item)

    def pending_recovered(self, scope: str) -> tuple[CompanyRecoveredInput, ...]:
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            return tuple(CompanyRecoveredInput(*row) for row in connection.run(
                "SELECT code,source,source_key,record_hash,body_hash FROM company_recovered_input WHERE scope=? AND prepared=0 ORDER BY code,source,source_key", (scope,),
            ))

    def acknowledge_recovered(self, scope: str, items: tuple[CompanyRecoveredInput, ...]) -> None:
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection, immediate=True):
            connection.run_many("UPDATE company_recovered_input SET prepared=1 WHERE scope=? AND code=? AND source=? AND source_key=? AND record_hash=? AND body_hash=?",
                ((scope, item.code, item.source, item.source_key, item.record_hash, item.body_hash) for item in items))

    def complete_task(self, scope: str, family: str, task: str, accepted: int, input_hash: str) -> None:
        if type(accepted) is not int or accepted < 0 or len(input_hash) != 64:
            raise ValueError("company_sync_source_task_invalid")
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection, immediate=True):
            old = connection.run("SELECT accepted,input_hash FROM company_source_task WHERE scope=? AND family=? AND task=?", (scope, family, task)).fetchone()
            if old is not None and (old[0], old[1]) != (accepted, input_hash):
                raise ValueError("company_sync_source_task_changed")
            connection.run("INSERT OR IGNORE INTO company_source_task VALUES(?,?,?,?,?)", (scope, family, task, accepted, input_hash))

    def pending_annual_request(self, scope: str) -> CompanyAnnualIncomeRequest | None:
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            rows = connection.run("""SELECT task FROM company_source_task request
                WHERE scope=? AND family='annual_income_request' AND NOT EXISTS(
                    SELECT 1 FROM company_source_task done WHERE done.scope=request.scope
                    AND done.family='annual_income' AND done.task=request.task)""", (scope,)).fetchall()
        if len(rows) > 1:
            raise ValueError("company_annual_income_multiple_pending_requests")
        return _annual_request(rows[0][0]) if rows else None

    def begin_annual_request(self, scope: str, request: CompanyAnnualIncomeRequest) -> None:
        pending = self.pending_annual_request(scope)
        if pending is not None and pending != request:
            raise ValueError("company_annual_income_request_changed")
        self.complete_task(scope, "annual_income_request", _annual_task(request), 0, CanonicalDigest(request))

    def attempted_annual_periods(self, scope: str, code: str) -> tuple[date, ...]:
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            requests = tuple(_annual_request(row[0]) for row in connection.run(
                "SELECT task FROM company_source_task WHERE scope=? AND family='annual_income' ORDER BY task", (scope,)))
        return tuple(sorted({day for request in requests if request.code == code for day in request.report_dates}))

    def annual_failures(self, scope: str) -> tuple[str, ...]:
        prefix = "annual_income_failed:"
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            return tuple(sorted({row[0][len(prefix):] for row in connection.run(
                "SELECT family FROM company_source_task WHERE scope=? AND family LIKE 'annual_income_failed:%'", (scope,))}))

    def reject_annual(self, scope: str, request: CompanyAnnualIncomeRequest, failure: str) -> None:
        if not failure or len(failure) > 160:
            raise ValueError("company_annual_income_failure_invalid")
        task = _annual_task(request)
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection, immediate=True):
            connection.run("INSERT INTO company_source_task VALUES(?,?,?,?,?)",
                (scope, "annual_income_failed:" + failure, task, 0, CanonicalDigest(failure)))
            connection.run("INSERT INTO company_source_task VALUES(?,?,?,?,?)",
                (scope, "annual_income", task, 0, CanonicalDigest((request, failure))))

    def accept_annual(self, scope: str, request: CompanyAnnualIncomeRequest, rows: tuple[CompanyAnnualIncome, ...], cutoff: datetime) -> None:
        if (any(item.observed_at != cutoff or item.code != request.code for item in rows)
            or tuple(sorted(item.report_date for item in rows)) != request.report_dates):
            raise ValueError("company_annual_income_observation_time_mismatch")
        with self._session(self.path, sqlite_policy=self._sqlite_policy) as connection, SQLiteTransaction(connection, immediate=True):
            connection.run_many("INSERT INTO company_annual_income_observation VALUES(?,?,?,?,?,?,?,?,?)", (
                (scope, item.code, item.report_date.isoformat(), item.disclosed_at.isoformat(), item.updated_at.isoformat(), item.observed_at.isoformat(), item.currency, item.operating_revenue, item.record_hash) for item in rows
            ))
            connection.run("INSERT INTO company_source_task VALUES(?,?,?,?,?)", (scope, "annual_income", _annual_task(request), len(rows), CanonicalDigest(rows)))

    def annuals(self, scope: str) -> tuple[CompanyAnnualIncome, ...]:
        with self._session(self.path, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            return tuple(CompanyAnnualIncome(row[0], date.fromisoformat(row[1]), datetime.fromisoformat(row[2]),
                datetime.fromisoformat(row[3]), datetime.fromisoformat(row[4]), row[5], row[6], row[7]) for row in connection.run(
                "SELECT code,report_date,disclosed_at,updated_at,observed_at,currency,revenue,record_hash FROM company_annual_income_observation WHERE scope=? ORDER BY code,report_date,disclosed_at,updated_at", (scope,),
            ))


def _query(query: StructuredCompanyQuery, cutoff: datetime) -> Literal["pledge", "unlock"]:
    today = cutoff.astimezone(ZoneInfo("Asia/Shanghai")).date()
    component = query.component
    if (component != "pledge" and component != "unlock" or query.start < today - timedelta(days=365)
        or component == "pledge" and query.end > today
        or component == "unlock" and (query.start < today or query.end > today + timedelta(days=180))):
        raise ValueError("company_ratio_source_query_invalid")
    return component


def _annual_task(request: CompanyAnnualIncomeRequest) -> str:
    return request.code + ":" + ",".join(day.isoformat() for day in request.report_dates)


def _annual_request(task: str) -> CompanyAnnualIncomeRequest:
    code, separator, days = task.partition(":")
    if not separator:
        raise ValueError("company_annual_income_task_invalid")
    return CompanyAnnualIncomeRequest(code, tuple(date.fromisoformat(day) for day in days.split(",")))


__all__ = [
    "CompanyRatioPageDigest", "CompanyRecoveredInput", "ReadCompanyLatestAnnouncementWindow",
    "RecordRecoveredCompanyInput", "SQLiteCompanySyncInputs",
]
