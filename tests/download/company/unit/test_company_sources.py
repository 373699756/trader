import json
from datetime import date, timedelta

import pytest

from tests.helpers.download.company.company_sources import (
    NOW,
    Session,
)
from tests.helpers.download.company_resources import CninfoMarketDisclosureSourceFixture as CninfoMarketDisclosureSource
from tests.helpers.download.company_resources import EastmoneyCompanySourceFixture as EastmoneyCompanySource
from trader.download.domain.company_evidence import (
    CompanySourceFailure,
    Disclosure,
    DisclosurePartition,
    DisclosureQuery,
    DisclosureSecurity,
    StructuredCompanyQuery,
)
from trader.download.domain.company_financial_report import CompanyFinancialReportRequest
from trader.download.domain.download_failure import DownloadFailureContext, DownloadValidationFailure
from trader.download.infra.company_disclosure_source import FetchCompanyReviewDisclosures
from trader.download.infra.company_structured_source import DecodeCompanyFinancialPage
from trader.download.infra.download_failure_diagnostics import DownloadFailureDiagnostics
from trader.infra.http_contracts import HttpResponse, HttpResponseTooLarge


@pytest.mark.parametrize("kind,category", (("connection", "http_transport_error"), ("timeout", "timeout")))
def test_source_transport_failures_are_translated_at_adapter_with_cause(kind, category):
    from trader.infra.http_contracts import HttpConnectionError, HttpTimeout

    error = HttpConnectionError("private transport detail") if kind == "connection" else HttpTimeout("private timeout")

    class FailedSession(Session):
        def get(self, url, **kwargs):
            raise error

    source = EastmoneyCompanySource(FailedSession({}), monotonic=lambda: 0)
    with pytest.raises(CompanySourceFailure) as caught:
        source.pledge_day(NOW)
    assert caught.value.category == category and caught.value.__cause__ is error


def test_source_boundary_does_not_translate_local_file_failure():
    error = FileNotFoundError("local file")

    class FailedSession(Session):
        def get(self, url, **kwargs):
            raise error

    source = EastmoneyCompanySource(FailedSession({}), monotonic=lambda: 0)
    with pytest.raises(FileNotFoundError) as caught:
        source.pledge_day(NOW)
    assert caught.value is error


def test_cninfo_issuer_split_translates_transport_cancel_and_preserves_local_file_failure():
    from trader.download.domain.company_sync import CompanySourceCancelled
    from trader.infra.http_contracts import HttpCancelled

    for error, expected in ((HttpCancelled("http_cancelled"), CompanySourceCancelled), (FileNotFoundError("local file"), FileNotFoundError)):
        class FailedSession(Session):
            def get(self, url, *, raised=error, **kwargs):
                raise raised

        source = CninfoMarketDisclosureSource(FailedSession({}), monotonic=lambda: 0, sleeper=lambda value: None)
        with pytest.raises(expected) as caught:
            source.split_queries(DisclosurePartition("sse", NOW.date(), NOW.date(), query=DisclosureQuery("shmb")))
        assert caught.value is error or caught.value.__cause__ is error


class _ReviewSession(Session):
    def get(self, url, **kwargs):
        assert url.endswith("szse_stock.json") and kwargs["max_response_bytes"] <= 8 * 1024 * 1024
        return HttpResponse(200, json.dumps({"stockList": [
            {"code": "600001", "orgId": "issuer"}, {"code": "300002", "orgId": "other"},
        ]}).encode())


def _review(session, codes=("600001",), *, deadline=20, cancelled=False):
    return FetchCompanyReviewDisclosures(
        session, codes, NOW, monotonic=lambda: 0, deadline=deadline,
        cancelled=lambda: cancelled, sleeper=lambda _: None,
    )


def _review_item(identity="12345", code="600001"):
    return {
        "secCode": code, "announcementId": identity, "announcementTitle": "分红公告",
        "announcementTime": NOW.timestamp() * 1000, "adjunctUrl": f"finalpage/2026-10-18/{identity}.PDF",
    }


def test_direct_review_queries_only_selected_boards_and_original_pdfs_over_seven_days():
    class Pages(_ReviewSession):
        def post(self, url, **kwargs):
            self.requests.append(kwargs)
            query = kwargs["data"]
            assert query["seDate"] == "2026-10-12~2026-10-18"
            assert query["pageSize"] == "30" and kwargs["deadline"] == 20
            if query["plate"] == "szcy":
                assert query["stock"] == "300002,other" and query["column"] == "szse"
                rows = [_review_item("78", "300002")]
            else:
                assert query["stock"] == "600001,issuer" and query["column"] == "sse"
                rows = [_review_item(), _review_item("56", "600001,600003"),
                        _review_item("57") | {"announcementTime": (NOW + timedelta(minutes=5)).timestamp() * 1000},
                        _review_item("58") | {"adjunctUrl": ""}]
            return HttpResponse(200, json.dumps({
                "announcements": rows, "totalRecordNum": len(rows), "hasMore": False,
            }).encode())

    session = Pages({})
    items = _review(session, ("600001", "300002"))
    assert [item.identity for item in items] == ["78", "12345"]
    assert len(session.requests) == 2 and all(item.url.endswith(f"/{item.identity}.PDF") for item in items)


@pytest.mark.parametrize("change", (
    {"secCode": "600002", "orgId": "issuer"}, {"orgId": "other"},
    {"adjunctUrl": "finalpage/2026-10-18/9876.PDF"}, {"adjunctUrl": "finalpage/2026-10-11/12345.PDF"},
    {"announcementTime": (NOW - timedelta(days=7)).timestamp() * 1000},
))
def test_direct_review_rejects_wrong_issuer_period_and_pdf_identity(change):
    session = _ReviewSession({"totalRecordNum": 1, "hasMore": False, "announcements": [_review_item() | change]})
    with pytest.raises((ValueError, DownloadValidationFailure)):
        _review(session)


def test_direct_review_rejects_duplicate_pages_and_never_calls_the_market_for_missing_stocks():
    session = _ReviewSession({"totalRecordNum": 3, "hasMore": True, "announcements": [_review_item()]})
    with pytest.raises(ValueError, match="duplicate_announcement"):
        _review(session)
    assert [row["data"]["pageNum"] for row in session.requests] == ["1", "2"]
    with pytest.raises(ValueError, match="security_list_incomplete"):
        _review(session, ("600003",))
    with pytest.raises(ValueError, match="scope_invalid"):
        _review(session, tuple(f"600{i:03d}" for i in range(49)))
    assert len(session.requests) == 2


def test_incomplete_roster_leaves_unmatched_codes_pending_without_losing_valid_issuers():
    session = _ReviewSession({"totalRecordNum": 1, "hasMore": False, "announcements": [_review_item()]})
    missing = []
    item, = FetchCompanyReviewDisclosures(
        session, ("600001", "600003"), NOW, monotonic=lambda: 0, deadline=20,
        cancelled=lambda: False, sleeper=lambda _: None, unavailable=missing.append,
    )
    assert item.codes == ("600001",) and missing == ["600003"]


def test_direct_review_propagates_http_deadline_and_cancellation_and_honors_total_cap():
    from trader.download.domain.company_sync import CompanySourceCancelled

    session = _ReviewSession({"totalRecordNum": 721, "hasMore": True, "announcements": [_review_item()]})
    with pytest.raises(CompanySourceCancelled):
        _review(session, cancelled=True)
    with pytest.raises(CompanySourceFailure) as timed_out:
        _review(session, deadline=0.5)
    assert timed_out.value.category == "timeout" and not session.requests
    with pytest.raises(ValueError, match="page_limit"):
        _review(session)
    assert len(session.requests) == 1
    with pytest.raises(CompanySourceFailure) as denied:
        _review(_ReviewSession({}, status=403))
    assert denied.value.category == "access_denied"
    assert _review(_ReviewSession({"totalRecordNum": 0, "hasMore": False, "announcements": None})) == ()


def test_cninfo_uses_market_dates_default_sort_and_actual_more_flag():
    session = Session(
        {
            "totalRecordNum": 31,
            "totalpages": 1,
            "hasMore": True,
            "announcements": [
                {
                    "announcementId": "one",
                    "secCode": "600001",
                    "announcementTitle": "普通公告",
                    "announcementTime": NOW.timestamp() * 1000,
                    "adjunctUrl": "finalpage/2026-10-18/one.PDF",
                }
            ],
        }
    )
    source = CninfoMarketDisclosureSource(session, monotonic=lambda: 0, sleeper=lambda value: None)
    page = source.fetch(DisclosurePartition("sse", NOW.date(), NOW.date()))
    assert page.has_more and page.total == 31
    assert page.rows[0].codes == ("600001",)
    query = session.requests[0]["data"]
    assert query["stock"] == query["sortName"] == query["sortType"] == ""
    assert query["pageSize"] == "30"
    assert session.requests[0]["timeout"] == 8


@pytest.mark.parametrize("invalid", (None, "changed_total", "missing_row"))
def test_quarterly_metadata_search_reads_later_pages_and_rejects_source_drift(invalid):
    class Pages(Session):
        def get(self, url, **kwargs):
            return HttpResponse(200, json.dumps({"stockList": [{"code": "600001", "orgId": "issuer"}]}).encode())

        def post(self, url, **kwargs):
            self.requests.append(kwargs)
            page = int(kwargs["data"]["pageNum"])
            sequence = range(1, 30 if invalid == "missing_row" else 31) if page == 1 else (31,)
            return HttpResponse(200, json.dumps({
                "totalRecordNum": 32 if invalid == "changed_total" and page == 2 else 31,
                "hasMore": page == 1,
                "announcements": [{"announcementId": str(i), "secCode": "600001", "orgId": "issuer",
                    "announcementTitle": "普通公告" if page == 1 else "2026年第三季度报告",
                    "announcementTime": NOW.timestamp() * 1000,
                    "adjunctUrl": f"finalpage/2026-10-18/{i}.PDF"} for i in sequence],
            }).encode())

    session = Pages({})
    source = CninfoMarketDisclosureSource(session, monotonic=lambda: 0, sleeper=lambda _: None)
    request = CompanyFinancialReportRequest("600001", date(2026, 9, 30), NOW)
    if invalid:
        with pytest.raises(ValueError, match="company_financial_report_directory_changed"):
            source.financial_reports(request, observed_at=NOW)
    else:
        item, = source.financial_reports(request, observed_at=NOW)
        assert item.title == "2026年第三季度报告" and item.identity == "31"
    assert [row["data"]["pageNum"] for row in session.requests] == ["1", "2"]


def test_cninfo_refuses_page_beyond_official_hundred_page_window_without_request():
    session = Session({})
    source = CninfoMarketDisclosureSource(session, monotonic=lambda: 0, sleeper=lambda _: None)
    with pytest.raises(ValueError, match="cninfo_page_limit"):
        source.fetch(DisclosurePartition("sse", NOW.date(), NOW.date(), page=101))
    assert not session.requests


def test_cninfo_board_and_group_queries_use_official_filter_shape():
    session = Session({"totalRecordNum": 0, "hasMore": False, "announcements": []})
    source = CninfoMarketDisclosureSource(session, monotonic=lambda: 0, sleeper=lambda _: None)
    securities = (DisclosureSecurity("600001", "one"), DisclosureSecurity("600002", "two"))
    query = DisclosureQuery("shmb", securities)
    source.fetch(DisclosurePartition("sse", NOW.date(), NOW.date(), query=query))
    request = session.requests[0]["data"]
    assert request["plate"] == "shmb" and request["stock"] == "600001,one;600002,two"
    assert source.split_queries(DisclosurePartition("sse", NOW.date(), NOW.date())) == (
        DisclosureQuery("shmb"),
        DisclosureQuery("shkcp"),
    )
    children = source.split_queries(DisclosurePartition("sse", NOW.date(), NOW.date(), query=query))
    assert tuple(q.securities for q in children) == ((securities[0],), (securities[1],))


def test_board_split_uses_frozen_official_members_and_rejects_an_unsplittable_security():
    class Lists(Session):
        def get(self, url, **kwargs):
            self.requests.append(kwargs)
            return HttpResponse(
                200, json.dumps({"stockList": [{"code": f"600{i:03d}", "orgId": str(i)} for i in range(65)]}).encode()
            )

    session = Lists({})
    source = CninfoMarketDisclosureSource(session, monotonic=lambda: 0, sleeper=lambda _: None)
    day = DisclosurePartition("sse", NOW.date(), NOW.date(), query=DisclosureQuery("shmb"))
    groups = source.split_queries(day)
    assert [len(q.securities) for q in groups] == [32, 32, 1]
    assert source.split_queries(day) == groups and len(session.requests) == 1
    with pytest.raises(ValueError, match="cninfo_query_unsplittable"):
        source.split_queries(DisclosurePartition("sse", NOW.date(), NOW.date(), query=groups[-1]))


@pytest.mark.parametrize(
    "query", [DisclosureQuery("shkcp"), DisclosureQuery("shmb", (DisclosureSecurity("600002", "other"),))]
)
def test_cninfo_ignored_query_filter_never_returns_a_trusted_page(query):
    session = Session(
        {
            "totalRecordNum": 1,
            "hasMore": False,
            "announcements": [
                {
                    "announcementId": "one",
                    "secCode": "600001",
                    "announcementTitle": "公告",
                    "announcementTime": NOW.timestamp() * 1000,
                    "adjunctUrl": "",
                }
            ],
        }
    )
    source = CninfoMarketDisclosureSource(session, monotonic=lambda: 0, sleeper=lambda _: None)
    with pytest.raises(ValueError, match="cninfo_query_filter_ignored"):
        source.fetch(DisclosurePartition("sse", NOW.date(), NOW.date(), query=query))


def test_cninfo_historical_code_alias_requires_matching_official_issuer():
    row = {
        "announcementId": "one",
        "secCode": "600002",
        "orgId": "issuer",
        "announcementTitle": "公告",
        "announcementTime": NOW.timestamp() * 1000,
        "adjunctUrl": "",
    }
    session = Session({"totalRecordNum": 1, "hasMore": False, "announcements": [row]})
    source = CninfoMarketDisclosureSource(session, monotonic=lambda: 0, sleeper=lambda _: None)
    query = DisclosureQuery("shmb", (DisclosureSecurity("600001", "issuer"),))
    partition = DisclosurePartition("sse", NOW.date(), NOW.date(), query=query)
    assert source.fetch(partition).rows[0].codes == ("600002",)
    row["orgId"] = "unrelated"
    with pytest.raises(ValueError, match="cninfo_query_filter_ignored"):
        source.fetch(partition)


def test_chinext_302_announcements_and_issuer_groups_use_the_same_board():
    row = {
        "announcementId": "chinext",
        "secCode": "302001",
        "orgId": "issuer",
        "announcementTitle": "公告",
        "announcementTime": NOW.timestamp() * 1000,
        "adjunctUrl": "",
    }

    class ListedSession(Session):
        def get(self, url, **kwargs):
            return HttpResponse(200, json.dumps({"stockList": [
                {"code": "302001", "orgId": "issuer"},
                {"code": "000001", "orgId": "main"},
            ]}).encode())

    source = CninfoMarketDisclosureSource(
        ListedSession({"totalRecordNum": 1, "hasMore": False, "announcements": [row]}),
        monotonic=lambda: 0,
        sleeper=lambda _: None,
    )
    partition = DisclosurePartition("szse", NOW.date(), NOW.date(), query=DisclosureQuery("szcy"))
    assert source.fetch(partition).rows[0].codes == ("302001",)
    assert source.split_queries(partition) == (
        DisclosureQuery("szcy", (DisclosureSecurity("302001", "issuer"),)),
    )
    with pytest.raises(ValueError, match="cninfo_query_filter_ignored"):
        source.fetch(DisclosurePartition("szse", NOW.date(), NOW.date(), query=DisclosureQuery("szmb")))


def test_historical_issuer_discovery_keeps_known_members_and_stops_when_gap_is_found():
    row = {
        "announcementId": "old",
        "secCode": "600009",
        "orgId": "historical",
        "announcementTitle": "公告",
        "announcementTime": NOW.timestamp() * 1000,
        "adjunctUrl": "",
    }
    session = Session({"totalRecordNum": 4000, "hasMore": True, "announcements": [row]})
    source = CninfoMarketDisclosureSource(session, monotonic=lambda: 0, sleeper=lambda _: None)
    target = DisclosurePartition("sse", NOW.date(), NOW.date())
    queries = source.repair_queries(target, (DisclosureSecurity("600001", "current"),), missing_rows=1)
    assert queries == (DisclosureQuery("shmb", (DisclosureSecurity("600009", "historical"),)),)
    assert len(session.requests) == 1
    assert session.requests[0]["data"]["sortName"] == "code" and session.requests[0]["data"]["sortType"] == "asc"


def test_issuer_discovery_alternates_sort_edges_and_keeps_shanghai_b_share_coverage():
    class Sorted(Session):
        def post(self, url, **kwargs):
            self.requests.append(kwargs)
            descending = kwargs["data"]["sortType"] == "desc"
            row = {
                "announcementId": "old" if descending else "known",
                "secCode": "900901" if descending else "600001",
                "orgId": "historical" if descending else "current",
                "announcementTitle": "公告",
                "announcementTime": NOW.timestamp() * 1000,
                "adjunctUrl": "",
            }
            return HttpResponse(
                200, json.dumps({"totalRecordNum": 4000, "hasMore": True, "announcements": [row]}).encode()
            )

    session = Sorted({})
    source = CninfoMarketDisclosureSource(session, monotonic=lambda: 0, sleeper=lambda _: None)
    queries = source.repair_queries(
        DisclosurePartition("sse", NOW.date(), NOW.date()),
        (DisclosureSecurity("600001", "current"),),
        missing_rows=1,
    )
    assert queries == (DisclosureQuery("shmb", (DisclosureSecurity("900901", "historical"),)),)
    assert [(request["data"]["pageNum"], request["data"]["sortType"]) for request in session.requests] == [
        ("1", "asc"),
        ("1", "desc"),
    ]


def test_historical_code_alias_of_known_issuer_is_not_ignored():
    row = {"announcementId": "old", "secCode": "600009", "orgId": "known", "announcementTitle": "公告", "announcementTime": NOW.timestamp() * 1000, "adjunctUrl": ""}
    session = Session({"totalRecordNum": 4000, "hasMore": True, "announcements": [row]})
    source = CninfoMarketDisclosureSource(session, monotonic=lambda: 0, sleeper=lambda _: None)
    queries = source.repair_queries(DisclosurePartition("sse", NOW.date(), NOW.date()), (DisclosureSecurity("600001", "known"),), missing_rows=1)
    assert queries == (DisclosureQuery("shmb", (DisclosureSecurity("600009", "known"),)),)


@pytest.mark.parametrize(("status", "category"), ((403, "access_denied"), (429, "rate_limited"), (500, "http_error")))
def test_rejections_have_distinct_safe_categories(status, category):
    source = CninfoMarketDisclosureSource(Session({}, status), monotonic=lambda: 0, sleeper=lambda value: None)
    with pytest.raises(CompanySourceFailure) as caught:
        source.fetch(DisclosurePartition("sse", NOW.date(), NOW.date()))
    assert caught.value.category == category
    assert caught.value.status_code == status


def test_oversized_pdf_remains_a_document_failure_instead_of_stopping_the_source():
    class Oversized:
        def execute(self, request):
            raise HttpResponseTooLarge("http_response_too_large")

    source = CninfoMarketDisclosureSource(Oversized(), monotonic=lambda: 0, sleeper=lambda value: None)
    item = Disclosure(
        "cninfo", "fixture", ("600001",), "风险公告", NOW, "https://static.cninfo.com.cn/finalpage/a.PDF", "a"
    )
    with pytest.raises(ValueError, match="disclosure_document_oversized"):
        source.download_document(item)


def test_financial_non_a_shares_are_excluded_without_corrupting_raw_page_count():
    rows = [
        {
            "SECUCODE": code,
            "REPORT_DATE": "2026-06-30",
            "NOTICE_DATE": "2026-10-17",
            "EPSJB": None, "BPS": None, "TOTALOPERATEREVETZ": None,
            "PARENTNETPROFITTZ": None, "KCFJCXSYJLRTZ": None, "ROEJQ": None,
            "PARENTNETPROFIT": -2,
            "KCFJCXSYJLR": 3,
        }
        for code in ("600001.SH", "XYZ.SH", "00001.HK")
    ]
    session = Session({"code": 0, "success": True, "result": {"count": 3, "pages": 1, "data": rows}})
    source = EastmoneyCompanySource(session, monotonic=lambda: 0)
    page = source.fetch(StructuredCompanyQuery("financial", date(2026, 10, 11), NOW.date()), observed_at=NOW)
    assert page.row_count == 3
    assert len(page.financials) == 1
    assert page.financials[0].parent_net_profit == -2
    assert page.financials[0].code == "600001"


def test_financial_date_validation_keeps_the_one_year_floor_when_caller_is_older():
    lower = NOW.date() - timedelta(days=365)
    session = Session({"code": 0, "success": True, "result": {"count": 1, "pages": 1, "data": [{
        "SECUCODE": "600001.SH", "REPORT_DATE": "2024-12-31",
        "NOTICE_DATE": (lower - timedelta(days=1)).isoformat(),
        "EPSJB": None, "BPS": None, "TOTALOPERATEREVETZ": None,
        "PARENTNETPROFITTZ": None, "KCFJCXSYJLRTZ": None, "ROEJQ": None,
        "PARENTNETPROFIT": 1, "KCFJCXSYJLR": 1,
    }]}})
    source = EastmoneyCompanySource(session, monotonic=lambda: 0)
    with pytest.raises(ValueError, match="financial_date_filter_ignored"):
        source.fetch(StructuredCompanyQuery("financial", date(2024, 1, 1), NOW.date()), observed_at=NOW)
    assert session.requests[0]["params"]["filter"] == (
        f"(NOTICE_DATE>='{lower}')(NOTICE_DATE<='{NOW.date()}')"
    )


def test_financial_fetch_and_shared_pure_decoder_keep_identical_values_and_raw_membership():
    payload = {"code": 0, "success": True, "result": {"count": 2, "pages": 1, "data": [
        {"SECUCODE": identity, "REPORT_DATE": "2026-06-30", "NOTICE_DATE": "2026-10-17",
         "EPSJB": 0, "BPS": None, "TOTALOPERATEREVETZ": None, "PARENTNETPROFITTZ": None,
         "KCFJCXSYJLRTZ": None, "ROEJQ": None, "PARENTNETPROFIT": -2, "KCFJCXSYJLR": 0}
        for identity in ("600001.SH", "00001.HK")
    ]}}
    query = StructuredCompanyQuery("financial", date(2024, 1, 1), NOW.date())
    session = Session(payload)
    actual = EastmoneyCompanySource(session, monotonic=lambda: 0).fetch(query, observed_at=NOW)
    assert actual == DecodeCompanyFinancialPage(payload, query, observed_at=NOW)
    assert actual.row_count == 2 and len(actual.financials) == 1
    assert actual.financials[0].basic_eps == actual.financials[0].core_net_profit == 0
    assert actual.financials[0].book_value_per_share is None and actual.financials[0].parent_net_profit == -2


def test_shared_financial_decoder_preserves_clipped_date_and_page_limit_failures():
    query = StructuredCompanyQuery("financial", date(2024, 1, 1), NOW.date())
    row = {"SECUCODE": "600001.SH", "REPORT_DATE": "2024-12-31",
           "NOTICE_DATE": (NOW.date() - timedelta(days=366)).isoformat(),
           "EPSJB": None, "BPS": None, "TOTALOPERATEREVETZ": None, "PARENTNETPROFITTZ": None,
           "KCFJCXSYJLRTZ": None, "ROEJQ": None, "PARENTNETPROFIT": None, "KCFJCXSYJLR": None}
    payload = {"code": 0, "success": True, "result": {"count": 1, "pages": 1, "data": [row]}}
    with pytest.raises(ValueError, match="financial_date_filter_ignored"):
        DecodeCompanyFinancialPage(payload, query, observed_at=NOW)
    payload["result"]["pages"] = 257
    payload["result"]["count"] = 257
    with pytest.raises(ValueError, match="company_source_page_limit"):
        DecodeCompanyFinancialPage(payload, query, observed_at=NOW)


@pytest.mark.parametrize("age,reason", [(365, None), (366, "outside_window"), (-1, "future")])
def test_pledge_day_never_requests_or_accepts_a_snapshot_older_than_one_year(age, reason):
    day = NOW.date() - timedelta(days=age)
    session = Session({"code": 0, "success": True, "result": {"count": 1, "pages": 1, "data": [{"TRADE_DATE": day.isoformat()}]}})
    source = EastmoneyCompanySource(session, monotonic=lambda: 0)
    if reason is None:
        assert source.pledge_day(NOW) == day
    else:
        with pytest.raises(ValueError, match=f"pledge_snapshot_{reason}"):
            source.pledge_day(NOW)
    lower = NOW.date() - timedelta(days=365)
    assert session.requests[0]["params"]["filter"] == (
        f"(TRADE_DATE>='{lower}')(TRADE_DATE<='{NOW.date()}')"
    )
    assert len(session.requests) == 1


def test_unlock_source_converts_fraction_to_percentage():
    session = Session(
        {
            "code": 0,
            "success": True,
            "result": {
                "count": 1,
                "pages": 1,
                "data": [
                    {
                        "SECURITY_CODE": "600001",
                        "FREE_DATE": "2026-10-19",
                        "TOTAL_RATIO": 0.031,
                    }
                ],
            }
        }
    )
    source = EastmoneyCompanySource(session, monotonic=lambda: 0)
    page = source.fetch(StructuredCompanyQuery("unlock", NOW.date(), date(2027, 1, 16)), observed_at=NOW)
    assert page.ratios[0].ratio_pct == pytest.approx(3.1)


def test_broken_empty_payload_is_not_a_successful_zero_snapshot():
    source = EastmoneyCompanySource(Session({"code": 0, "success": True, "result": None}), monotonic=lambda: 0)
    with pytest.raises(ValueError, match="result_missing"):
        source.fetch(StructuredCompanyQuery("pledge", NOW.date(), NOW.date()), observed_at=NOW)


@pytest.mark.parametrize("supplier", ["eastmoney", "cninfo"])
def test_invalid_json_keeps_decode_location_without_exposing_supplier_content(supplier):
    class Raw(Session):
        def post(self, url, **kwargs):
            return HttpResponse(200, b"private-payload /private/source.html")

        get = post

    session = Raw({})
    if supplier == "eastmoney":
        source = EastmoneyCompanySource(session, monotonic=lambda: 0)
        def call():
            return source.fetch(StructuredCompanyQuery("pledge", NOW.date(), NOW.date()), observed_at=NOW)
    else:
        source = CninfoMarketDisclosureSource(session, monotonic=lambda: 0, sleeper=lambda value: None)
        def call():
            return source.fetch(DisclosurePartition("sse", NOW.date(), NOW.date()))
    with pytest.raises(DownloadValidationFailure) as caught:
        call()
    failure = caught.value
    assert failure.field == "json" and failure.expected == "valid_json" and failure.actual == "line_1_column_1"
    records = []
    DownloadFailureDiagnostics(records.append, lambda: NOW)(DownloadFailureContext("company_directory"), failure)
    assert "JSONDecodeError" in records[0].diagnostic and "field=json" in records[0].diagnostic
    assert "private-payload" not in records[0].diagnostic and "/private/" not in records[0].diagnostic


def test_invalid_pagination_names_the_exact_field_and_safe_actual_type():
    source = EastmoneyCompanySource(Session({"code": 0, "success": True, "result": {"count": "private-remote-value", "pages": 1, "data": []}}), monotonic=lambda: 0)
    with pytest.raises(DownloadValidationFailure) as caught:
        source.fetch(StructuredCompanyQuery("pledge", NOW.date(), NOW.date()), observed_at=NOW)
    assert (caught.value.field, caught.value.expected, caught.value.actual) == ("count", "nonnegative_integer", "str")


def test_unlock_validation_reports_the_actual_supplier_fraction_before_conversion():
    source = EastmoneyCompanySource(Session({"code": 0, "success": True, "result": {"count": 1, "pages": 1, "data": [{
        "SECURITY_CODE": "600001", "FREE_DATE": NOW.date().isoformat(), "TOTAL_RATIO": 1.1,
    }]}}), monotonic=lambda: 0)
    with pytest.raises(DownloadValidationFailure, match="company_ratio_out_of_range") as caught:
        source.fetch(StructuredCompanyQuery("unlock", NOW.date(), NOW.date()), observed_at=NOW)
    assert (caught.value.field, caught.value.expected, caught.value.actual) == ("TOTAL_RATIO", "0..1_fraction", "1.1")


def test_request_endpoint_descriptors_match_real_routes_without_requests_or_dynamic_parameters():
    session = Session({})
    eastmoney = EastmoneyCompanySource(session, monotonic=lambda: 0)
    cninfo = CninfoMarketDisclosureSource(session, monotonic=lambda: 0, sleeper=lambda value: None)
    assert eastmoney.request_endpoint("financial") == "https://datacenter.eastmoney.com/securities/api/data/get"
    assert eastmoney.request_endpoint("pledge") == eastmoney.request_endpoint("unlock") == "https://datacenter-web.eastmoney.com/api/data/v1/get"
    assert eastmoney.request_endpoint("news") == ""
    assert eastmoney.request_endpoint("annual_income") == "Eastmoney.F10.NewFinanceAnalysis.interface_family"
    assert cninfo.request_endpoint("directory") == "https://www.cninfo.com.cn/new/hisAnnouncement/query"
    assert cninfo.request_endpoint("download") == "https://static.cninfo.com.cn/finalpage/"
    assert cninfo.request_endpoint("text") == "local_pdf_text_extraction"
    assert cninfo.request_endpoint("ocr") == "local_pdf_ocr"
    assert eastmoney.request_endpoint("unknown") == cninfo.request_endpoint("unknown") == ""
    assert session.requests == []
    assert all(token not in endpoint for endpoint in (
        eastmoney.request_endpoint("financial"), cninfo.request_endpoint("download"),
    ) for token in ("?", "#", "@", "600001", "private"))
