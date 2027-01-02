"""Bounded CNInfo pages and explicit, period-bound annual evidence requests."""

from __future__ import annotations

import hashlib
import html
import json
import math
import os
import re
import sys
import tempfile
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import replace
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import BinaryIO, Literal, cast
from urllib.parse import parse_qsl, urlencode
from zoneinfo import ZoneInfo

from trader.download.application.company_failures import IsTransientCompanyFailure
from trader.download.domain.company_evidence import (
    COMPANY_DOCUMENT_OCR_REQUIRED,
    CompanyDocumentExtraction,
    CompanyDocumentFailure,
    CompanyDocumentLimits,
    CompanyDocumentPolicies,
    CompanyInputValidationFailure,
    CompanySourceFailure,
    Disclosure,
    DisclosurePage,
    DisclosurePartition,
    DisclosureQuery,
    DisclosureSecurity,
    DocumentRoute,
    EvidenceMarket,
    Market,
)
from trader.download.domain.company_financial_report import CompanyFinancialReportRequest
from trader.download.domain.download_failure import DownloadValidationFailure
from trader.download.domain.security_master import CHINEXT_PREFIXES
from trader.download.infra.company_document_ocr import CompanyOcrEngine
from trader.download.infra.company_document_parser import CompanyTextCapability
from trader.download.infra.company_document_process import CaptureDocumentTool
from trader.download.infra.company_financial_publication import (
    IsCompanyFinancialCorrectionForPeriod,
    IsCompanyFinancialDirectoryEvidence,
    IsCompanyFinancialOriginal,
)
from trader.download.infra.company_http import CheckCompanyResponse, CompanyRequestPacer, CompanySourceOperation
from trader.download.infra.company_raw_files import CompanyLocalDocument, CompanyRawCapacityError, CompanyRawFiles
from trader.infra.atomic_files import AtomicReadJson, AtomicWriteJson
from trader.infra.atomic_files.json import SyncDirectory
from trader.infra.http_contracts import (
    HttpCancelled,
    HttpConnectionError,
    HttpError,
    HttpRequest,
    HttpResponse,
    HttpResponseTooLarge,
    HttpTimeout,
    HttpTransport,
)
from trader.infra.regular_file import OpenRegularFile

CNINFO_DIRECTORY_URL = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
CNINFO_DOCUMENT_PREFIX = "https://static.cninfo.com.cn/finalpage/"
_CNINFO_SECURITIES_URL = "https://www.cninfo.com.cn/new/data/szse_stock.json"
_REVIEW_PAGE_LIMIT = 24
_CNINFO_HEADERS = (("User-Agent", "Mozilla/5.0"), ("Referer", "https://www.cninfo.com.cn/"))
_DOCUMENT_HEADERS = (*_CNINFO_HEADERS, ("Accept-Encoding", "identity"))
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_DOWNLOAD_VALIDATOR_MAX_BYTES = 8192
_DEFAULT_POLICIES = CompanyDocumentPolicies("text_4:poppler-path", "ocr_3:unavailable", "limits_1:default")
_DEFAULT_TEXT_CAPABILITY = CompanyTextCapability("poppler-path", "pdftotext", "pdfinfo")


class CompanyDownloadCapacityError(HttpError):
    """Mark a GET interrupted by local admission in the durable HTTP observation."""

    def __init__(self, error: CompanyRawCapacityError) -> None:
        super().__init__("company_raw_capacity_unavailable")
        self.snapshot = error.snapshot


class CninfoMarketDisclosureSource:
    source = "cninfo"

    def request_endpoint(self, component: str) -> str:
        """Expose stable public routes and local processing names without a document URL."""
        return {
            "announcements": CNINFO_DIRECTORY_URL,
            "directory": CNINFO_DIRECTORY_URL,
            "annual_income": CNINFO_DIRECTORY_URL,
            "financial": CNINFO_DIRECTORY_URL,
            "download": CNINFO_DOCUMENT_PREFIX,
            "risk_documents": CNINFO_DOCUMENT_PREFIX,
            "text": "local_pdf_text_extraction",
            "ocr": "local_pdf_ocr",
        }.get(component, "")

    def __init__(
        self,
        session: HttpTransport,
        *,
        monotonic: Callable[[], float],
        sleeper: Callable[[float], None],
        timeout_seconds: float,
        document_download_timeout_seconds: float,
        document_parse_timeout_seconds: float,
        request_interval_seconds: float,
        document_limits: CompanyDocumentLimits,
        extended_document_limits: CompanyDocumentLimits,
        document_policies: CompanyDocumentPolicies = _DEFAULT_POLICIES,
        text_capability: CompanyTextCapability = _DEFAULT_TEXT_CAPABILITY,
        ocr_engine: CompanyOcrEngine | None = None,
        cancel_requested: Callable[[], bool] | None = None,
        raw_files: CompanyRawFiles | None = None,
        pacer: CompanyRequestPacer | None = None,
        text_reserve_bytes: int | None = None,
        ocr_reserve_bytes: int | None = None,
        retain_document_response: Callable[[Disclosure, int, int, bytes], None] | None = None,
    ) -> None:
        if raw_files is not None and (text_reserve_bytes is None or ocr_reserve_bytes is None or min(text_reserve_bytes, ocr_reserve_bytes) <= 0):
            raise ValueError("company_document_reservations_required")
        self._session = session
        self._monotonic = monotonic
        self._sleep = sleeper
        self._timeout = timeout_seconds
        self._document_download_timeout = document_download_timeout_seconds
        self._document_parse_timeout = document_parse_timeout_seconds
        self._document_limits = document_limits
        self._extended_document_limits = extended_document_limits
        self._document_policies = document_policies
        self._text_capability = text_capability
        self._ocr_engine = ocr_engine
        self._request_interval = request_interval_seconds
        self._cancel_requested = cancel_requested
        self._next_request = 0.0
        self._securities: tuple[DisclosureSecurity, ...] | None = None
        self._raw_files = raw_files
        self._pacer = pacer
        self._text_reserve_bytes = text_reserve_bytes
        self._ocr_reserve_bytes = ocr_reserve_bytes
        self._retain_document_response = retain_document_response

    @CompanySourceOperation
    def fetch(self, partition: DisclosurePartition, *, order: Literal["", "asc", "desc"] = "") -> DisclosurePage:
        if partition.page > 100:
            raise CompanyInputValidationFailure("cninfo_page_limit")
        response = self._request(partial(self._fetch_page, partition, order=order))
        return _parse_page(_response_json(response), partition)

    def _fetch_page(self, partition: DisclosurePartition, *, order: str = "") -> HttpResponse:
        return self._session.post(
            CNINFO_DIRECTORY_URL,
            data=_directory_page_form(partition, order=order),
            headers=dict(_CNINFO_HEADERS),
            timeout=self._timeout,
            deadline=self._monotonic() + self._timeout,
            cancel_requested=self._cancel_requested,
        )

    def financial_reports(self, request: CompanyFinancialReportRequest, *, observed_at: datetime) -> tuple[Disclosure, ...]:
        day = request.disclosed_at.date()
        partition = DisclosurePartition(EvidenceMarket(request.code), max(day - timedelta(days=1), observed_at.date() - timedelta(days=365)),
                                        min(day + timedelta(days=1), observed_at.date()),
                                        query=DisclosureQuery(_plate(request.code)))
        queries = self.split_queries(partition)
        members = tuple(member for query in queries for member in query.securities if member.code == request.code)
        if len(members) != 1:
            raise CompanyInputValidationFailure("company_annual_report_issuer_unavailable")
        page = self.fetch(replace(partition, query=DisclosureQuery(_plate(request.code), members)))
        rows = list(page.rows)
        pages = 1
        while page.has_more and pages < 3:
            following = self.fetch(replace(partition, query=DisclosureQuery(_plate(request.code), members), page=pages + 1))
            if following.total != page.total or {row.identity for row in rows}.intersection(row.identity for row in following.rows):
                raise CompanyInputValidationFailure("company_financial_report_directory_changed")
            rows.extend(following.rows)
            page = following
            pages += 1
        if page.has_more:
            raise CompanyInputValidationFailure("company_annual_report_directory_limit")
        if len(rows) != page.total or len({row.identity for row in rows}) != len(rows):
            raise CompanyInputValidationFailure("company_financial_report_directory_changed")
        return tuple(item for item in rows if item.codes == (request.code,)
                     and item.published_at <= observed_at and (IsCompanyFinancialOriginal(item.title, request.report_date)
                     or IsCompanyFinancialCorrectionForPeriod(item.title, request.report_date)))

    @CompanySourceOperation
    def split_queries(self, partition: DisclosurePartition) -> tuple[DisclosureQuery, ...]:
        query = partition.query
        if query is None:
            return tuple(
                DisclosureQuery(plate)
                for plate in {"sse": ("shmb", "shkcp"), "szse": ("szmb", "szcy"), "bse": ("bj",)}[partition.market]
            )
        if query.securities:
            if len(query.securities) == 1:
                raise CompanyInputValidationFailure("cninfo_query_unsplittable")
            middle = len(query.securities) // 2
            return (
                DisclosureQuery(query.plate, query.securities[:middle]),
                DisclosureQuery(query.plate, query.securities[middle:]),
            )
        if self._securities is None:
            response = self._request(
                lambda: self._session.get(
                    _CNINFO_SECURITIES_URL,
                    timeout=self._timeout,
                    deadline=self._monotonic() + self._timeout,
                    cancel_requested=self._cancel_requested,
                ),
            )
            self._securities = _security_members(response)
        members = tuple(s for s in self._securities if _plate(s.code) == query.plate)
        if not members:
            raise CompanyInputValidationFailure("cninfo_security_list_incomplete")
        return tuple(DisclosureQuery(query.plate, members[i : i + 32]) for i in range(0, len(members), 32))

    @CompanySourceOperation
    def repair_queries(
        self,
        partition: DisclosurePartition,
        members: tuple[DisclosureSecurity, ...],
        *,
        missing_rows: int,
        report: Callable[[DisclosurePartition], None] | None = None,
    ) -> tuple[DisclosureQuery, ...]:
        """Discover omitted historical issuers without discarding completed queries.

        The current autocomplete list is not a historical issuer universe. Bounded
        code-sorted parent samples discover absent issuers; only a later exact
        record-union check can declare coverage, even if discovery is incomplete.
        """
        if missing_rows <= 0:
            return ()
        known = {(member.code, member.org_id) for member in members}
        # Check both edges of every board before spending the next page on any one board.
        boards = sorted({_plate(member.code) for member in members})
        directions = [(board, order) for board in boards for order in ("asc", "desc")]
        for number in range(1, 101):
            for plate, order in tuple(directions):
                sample = replace(partition, query=DisclosureQuery(plate), page=number)
                response = self._request(partial(self._fetch_page, sample, order=order))
                payload = _response_json(response)
                page = _parse_page(payload, sample)
                if report is not None:
                    report(replace(sample, expected_rows=page.total))
                assert isinstance(payload, Mapping)  # The page parser has validated the envelope.
                found: list[DisclosureSecurity] = []
                for raw, item in zip(payload.get("announcements") or [], page.rows, strict=True):
                    issuer = raw.get("orgId")
                    if not isinstance(issuer, str) or not issuer:
                        continue
                    for code in item.codes:
                        if (code, issuer) in known:
                            continue
                        try:
                            found.append(DisclosureSecurity(code, issuer))
                        except ValueError as exc:
                            raise CompanyInputValidationFailure("cninfo_security_list_invalid") from exc
                        known.add((code, issuer))
                if found:
                    # Persist the new group before spending another request on discovery.
                    if len({member.code for member in found}) != len(found):
                        raise CompanyInputValidationFailure("cninfo_security_list_invalid")
                    return _repair_groups(found)
                if not page.has_more:
                    directions.remove((plate, order))
            if not directions:
                break
        return ()

    def _request(self, send: Callable[[], HttpResponse], *, attempt_limit: int = 3) -> HttpResponse:
        # Only the read-only CNInfo protocol owns retries; the shared transport remains single-attempt.
        for attempt in range(attempt_limit):
            self._pace()
            try:
                response = send()
                CheckCompanyResponse(response)
                self._check_cancelled()
                return response
            except (HttpError, CompanySourceFailure) as exc:
                if isinstance(exc, CompanySourceFailure) and (
                    exc.category != "http_error" or not IsTransientCompanyFailure(exc)
                ):
                    raise
                if (
                    isinstance(exc, HttpError)
                    and not isinstance(exc, (HttpTimeout, HttpConnectionError))
                    and str(exc) not in {"http_transport_failed", "http_compressed_body_invalid"}
                ):
                    raise
                self._check_cancelled()
                if attempt + 1 == attempt_limit:
                    raise
                self._next_request = max(self._next_request, self._monotonic() + 2 ** (attempt + 1))
        raise AssertionError("bounded CNInfo attempts must return or raise")

    def _check_cancelled(self) -> None:
        if self._cancel_requested is not None and self._cancel_requested():
            raise HttpCancelled("http_cancelled")

    def _document_read_check(self) -> Callable[[], None]:
        deadline = self._monotonic() + self._document_parse_timeout

        def check() -> None:
            self._check_cancelled()
            if self._monotonic() >= deadline:
                raise CompanyDocumentFailure("disclosure_document_parse_timeout")

        return check

    def _pace(self) -> None:
        self._check_cancelled()
        delay = max(0.0, self._next_request - self._monotonic())
        while delay > 0:
            interval = min(0.25, delay)
            self._sleep(interval)
            self._check_cancelled()
            delay -= interval
        self._next_request = self._monotonic() + self._request_interval
        if self._pacer is not None:
            self._pacer.wait()

    @CompanySourceOperation
    def document_ready(self, item: Disclosure) -> bool:
        if self._raw_files is None:
            raise RuntimeError("company_raw_files_required")
        return self._raw_files.result(item, self._report_policies(item)) is not None or self._raw_files.local(item, check=self._document_read_check()) is not None

    @CompanySourceOperation
    def document_payload_hash(self, item: Disclosure) -> bytes | None:
        if self._raw_files is None:
            raise RuntimeError("company_raw_files_required")
        result = self._raw_files.result(item, self._report_policies(item))
        if result is not None:
            return result.payload_hash
        local = self._raw_files.local(item, check=self._document_read_check())
        return local.payload_hash if local is not None else None

    @CompanySourceOperation
    def recover_document_transfer(self, item: Disclosure, size: int | None, digest: bytes) -> bool:
        if self._raw_files is None:
            raise RuntimeError("company_raw_files_required")
        local = self._raw_files.local(item, check=self._document_read_check())
        if local is not None:
            return local.payload_hash == digest and (size is None or local.size == size)
        directory = self._raw_files.directory(item)
        try:
            self._raw_files.complete(item, directory / "download.part", check=self._document_read_check(), expected=(size, digest))
        except (FileNotFoundError, ValueError):
            return False
        return True

    @CompanySourceOperation
    def verify_document_partial(self, item: Disclosure, *, expected_payload_hash: bytes | None, replace_missing: bool) -> bool:
        """Check retained bytes or replace a missing body bound to the original supplier validator."""
        if self._raw_files is None or self._retain_document_response is None:
            return False
        if item.source != "cninfo" or not item.url.startswith(CNINFO_DOCUMENT_PREFIX):
            return False
        directory = self._raw_files.directory(item)
        path = directory / "download.part"
        limit = self._extended_document_limits.max_bytes
        check = self._document_read_check()
        try:
            size = None
            digest = expected_payload_hash
            if replace_missing:
                if self._raw_files.local(item, check=check) is not None:
                    return False
                if path.exists():
                    with OpenRegularFile(path, maximum_bytes=limit, check=check) as local:
                        if local.read(1):
                            return False
            else:
                with OpenRegularFile(path, maximum_bytes=limit, check=check) as local:
                    header = local.read(1024)
                    if b"%PDF-" not in header:
                        return False
                    size = os.fstat(local.fileno()).st_size
                    expected = hashlib.sha256(header)
                    while block := local.read(65536):
                        expected.update(block)
                    os.fsync(local.fileno())
                    digest = expected.digest()
            validator = ""
            metadata_path = directory / "download.json"
            if metadata_path.exists():
                with OpenRegularFile(metadata_path, maximum_bytes=_DOWNLOAD_VALIDATOR_MAX_BYTES, check=check) as metadata_file:
                    metadata = json.loads(metadata_file.read())
                if not isinstance(metadata, dict) or not isinstance(saved_validator := metadata.get("validator"), str):
                    return False
                validator = saved_validator
        except (FileNotFoundError, ValueError):
            return False
        if replace_missing and (not validator or validator.startswith("W/")):
            return False
        if expected_payload_hash is not None and digest != expected_payload_hash:
            return False
        with ExitStack() as stack:
            if replace_missing:
                stack.enter_context(self._raw_files.reserve(directory, limit + 65536))
                staging = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=directory))) / "verified.part"
                output = stack.enter_context(staging.open("xb"))
            else:
                output = None
            return self._verify_document_stream(item, validator, size, digest, path, output, self._retain_document_response)

    def _verify_document_stream(
        self, item: Disclosure, validator: str, size: int | None, digest: bytes | None,
        path: Path, output: BinaryIO | None, retain: Callable[[Disclosure, int, int, bytes], None],
    ) -> bool:
        received = 0
        streamed = hashlib.sha256()
        completed = False
        declared: int | None = None
        limit = self._extended_document_limits.max_bytes

        def headers(status: int, values: tuple[tuple[str, str], ...]) -> None:
            nonlocal declared
            response = HttpResponse(status, b"", values)
            CheckCompanyResponse(response)
            fields = response.headers
            length = fields.get("Content-Length")
            if (status != 200 or fields.get("Content-Encoding", "identity") != "identity"
                or fields.get("Content-Range") is not None
                or length is not None and (not re.fullmatch(r"[0-9]{1,18}", length) or int(length) > limit)
                or validator and validator not in (fields.get("ETag"), fields.get("Last-Modified"))):
                raise CompanyDocumentFailure("disclosure_document_verification_mismatch")
            declared = int(length) if length is not None else None
            if size is not None and declared is not None and size != declared:
                raise CompanyDocumentFailure("disclosure_document_verification_mismatch")

        def chunk(block: bytes) -> None:
            nonlocal received
            received += len(block)
            if received > (limit if size is None else size):
                raise CompanyDocumentFailure("disclosure_document_verification_mismatch")
            streamed.update(block)
            if output is not None:
                output.write(block)

        def complete() -> None:
            nonlocal completed
            if (not received or size is not None and received != size or declared is not None and received != declared
                or digest is not None and streamed.digest() != digest):
                raise CompanyDocumentFailure("disclosure_document_verification_mismatch")
            if output is not None:
                output.flush()
                os.fsync(output.fileno())
                staging = Path(output.name)
                output.close()
                with OpenRegularFile(staging, maximum_bytes=limit, check=self._document_read_check()) as candidate:
                    header = candidate.read(1024)
                    candidate.seek(max(0, received - 1024))
                    if b"%PDF-" not in header or b"%%EOF" not in candidate.read(1024):
                        raise CompanyDocumentFailure("disclosure_document_verification_mismatch")
                if path.exists() and path.lstat().st_size:
                    raise CompanyDocumentFailure("disclosure_document_verification_mismatch")
                os.replace(staging, path)
                SyncDirectory(path.parent)
            retain(item, 200, received, streamed.digest())
            completed = True

        self._pace()
        self._session.execute(HttpRequest("GET", item.url, self._document_download_timeout,
            headers=_DOCUMENT_HEADERS, deadline=self._monotonic() + self._document_download_timeout,
            max_response_bytes=limit, cancel_requested=self._cancel_requested, io_timeout_seconds=self._timeout,
            receive_headers=headers, receive_chunk=chunk, receive_complete=complete))
        if not completed or not self.recover_document_transfer(item, received, streamed.digest()):
            raise CompanyDocumentFailure("disclosure_document_verification_mismatch")
        return True

    def _report_policies(self, item: Disclosure) -> tuple[str, str, str]:
        policy = self._document_policies
        if _financial_layout(item):
            return _layout_policy(policy.standard), policy.ocr, _layout_policy(policy.limits)
        return policy.standard, policy.ocr, policy.limits

    @CompanySourceOperation
    def download_document(self, item: Disclosure, *, attempt_limit: int = 3) -> None:
        if type(attempt_limit) is not int or not 1 <= attempt_limit <= 3:
            raise ValueError("company_document_attempt_limit_invalid")
        if self._raw_files is None:
            raise RuntimeError("company_raw_files_required")
        if not item.url.startswith(CNINFO_DOCUMENT_PREFIX):
            raise CompanyDocumentFailure("disclosure_document_unavailable")
        local = self._raw_files.local(item, check=self._document_read_check())
        if local is not None:
            return
        directory = self._raw_files.directory(item)
        transferred: tuple[int, bytes] | None = None

        def retain(status: int, size: int, digest: bytes) -> None:
            nonlocal transferred
            if self._retain_document_response is not None:
                self._retain_document_response(item, status, size, digest)
                transferred = (size, digest)

        with self._raw_files.reserve_download(directory, self._extended_document_limits.max_bytes) as check:
            def check_size(size: int) -> None:
                try:
                    check(size)
                except CompanyRawCapacityError as exc:
                    raise CompanyDownloadCapacityError(exc) from exc

            try:
                callback = retain if self._retain_document_response else None
                send = partial(self._transfer_document, item, directory, check_size, retain=callback)
                self._request(send, attempt_limit=attempt_limit)
            except CompanyDownloadCapacityError as exc:
                raise CompanyRawCapacityError(exc.snapshot) from exc
            except HttpResponseTooLarge as exc:
                raise CompanyDocumentFailure("disclosure_document_oversized") from exc
            try:
                self._raw_files.complete(item, directory / "download.part", check=self._document_read_check(), expected=transferred)
            except ValueError as exc:
                if str(exc) != "company_document_transfer_changed":
                    raise
                raise CompanyDocumentFailure("disclosure_document_verification_mismatch") from exc

    def _transfer_document(
        self,
        item: Disclosure,
        directory: Path,
        check_size: Callable[[int], None],
        *,
        retain: Callable[[int, int, bytes], None] | None = None,
    ) -> HttpResponse:
        partial_path, metadata_path = directory / "download.part", directory / "download.json"
        metadata = AtomicReadJson(metadata_path) if metadata_path.exists() else None
        validator = metadata.get("validator", "") if isinstance(metadata, dict) else ""
        offset = partial_path.stat().st_size if partial_path.exists() and isinstance(validator, str) and validator else 0
        headers: tuple[tuple[str, str], ...] = _DOCUMENT_HEADERS
        if offset:
            headers += (("Range", f"bytes={offset}-"), ("If-Range", validator))
        expected: int | None = None
        response_status = 0
        checkpoint: str | None = None
        payload_digest = hashlib.sha256() if retain is not None else None
        with partial_path.open("r+b" if partial_path.exists() else "w+b") as stream:
            def receive_headers(status: int, values: tuple[tuple[str, str], ...]) -> None:
                nonlocal offset, expected, response_status, checkpoint
                response_status = status
                response = HttpResponse(status, b"", values)
                if status == 416:
                    stream.seek(0)
                    stream.truncate()
                    metadata_path.unlink(missing_ok=True)
                    raise HttpConnectionError("company_download_range_changed")
                CheckCompanyResponse(response)
                fields = response.headers
                if fields.get("Content-Encoding", "identity") != "identity":
                    raise CompanyDocumentFailure("disclosure_document_encoding_unsupported")
                length = fields.get("Content-Length")
                if length is not None and re.fullmatch(r"[0-9]+", length) is None:
                    raise CompanyDocumentFailure("disclosure_document_response_invalid")
                if status == 206:
                    returned_validator = fields.get("ETag", "")
                    if returned_validator.startswith("W/"):
                        returned_validator = ""
                    returned_validator = returned_validator or fields.get("Last-Modified", "")
                    if not offset or returned_validator != validator:
                        stream.seek(0)
                        stream.truncate()
                        metadata_path.unlink(missing_ok=True)
                        raise HttpConnectionError("company_download_range_changed")
                    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", fields.get("Content-Range", ""))
                    if not match or int(match[1]) != offset or int(match[2]) + 1 != int(match[3]):
                        stream.seek(0)
                        stream.truncate()
                        metadata_path.unlink(missing_ok=True)
                        raise HttpConnectionError("company_download_range_changed")
                    expected = int(match[3])
                    if length is not None and int(length) != expected - offset:
                        raise HttpConnectionError("company_download_incomplete")
                elif status == 200:
                    offset = 0
                    if fields.get("Content-Range") is not None:
                        raise CompanyDocumentFailure("disclosure_document_response_invalid")
                    expected = int(length) if length is not None else None
                else:
                    raise CompanyDocumentFailure("disclosure_document_response_invalid")
                if expected is not None and expected > self._extended_document_limits.max_bytes:
                    raise CompanyDocumentFailure("disclosure_document_oversized")
                if expected is not None:
                    check_size(expected)
                if payload_digest is not None and offset:
                    stream.seek(0)
                    remaining = offset
                    check = self._document_read_check()
                    while remaining:
                        check()
                        prefix = stream.read(min(65536, remaining))
                        if not prefix:
                            raise HttpConnectionError("company_download_incomplete")
                        payload_digest.update(prefix)
                        remaining -= len(prefix)
                tag = fields.get("ETag", "")
                if tag.startswith("W/"):
                    tag = ""
                checkpoint = tag or fields.get("Last-Modified", "")
                serialized = json.dumps({"validator": checkpoint}, ensure_ascii=False, separators=(",", ":")).encode()
                if len(serialized) > _DOWNLOAD_VALIDATOR_MAX_BYTES:
                    raise CompanyDocumentFailure("disclosure_document_response_invalid")
                stream.seek(offset)

            def receive_chunk(chunk: bytes) -> None:
                nonlocal checkpoint
                size = stream.tell() + len(chunk)
                if size > self._extended_document_limits.max_bytes:
                    raise CompanyDocumentFailure("disclosure_document_oversized")
                check_size(size)
                # A server can ignore Range and stream a replacement without a length.
                # Keep the saved prefix and validator until the first block fits.
                if checkpoint is not None:
                    stream.truncate()
                    AtomicWriteJson(metadata_path, {"validator": checkpoint})
                    checkpoint = None
                stream.write(chunk)
                if payload_digest is not None:
                    payload_digest.update(chunk)

            def receive_complete() -> None:
                size = stream.tell()
                if not size or expected is not None and size != expected:
                    raise HttpConnectionError("company_download_incomplete")
                if retain is not None and payload_digest is not None:
                    stream.flush()
                    os.fsync(stream.fileno())
                    retain(response_status, size, payload_digest.digest())

            try:
                response = self._session.execute(HttpRequest(
                    "GET", item.url, self._document_download_timeout, headers=headers,
                    deadline=self._monotonic() + self._document_download_timeout,
                    max_response_bytes=self._extended_document_limits.max_bytes,
                    cancel_requested=self._cancel_requested, io_timeout_seconds=self._timeout,
                    receive_headers=receive_headers, receive_chunk=receive_chunk, receive_complete=receive_complete,
                ))
            finally:
                stream.flush()
                os.fsync(stream.fileno())
            if stream.tell() == 0 or expected is not None and stream.tell() != expected:
                raise HttpConnectionError("company_download_incomplete")
        return response

    @CompanySourceOperation
    def extract_document(
        self, item: Disclosure, *, route: DocumentRoute = "standard",
        page_progress: Callable[[int, int], None] | None = None,
    ) -> CompanyDocumentExtraction:
        if self._raw_files is None:
            raise RuntimeError("company_raw_files_required")
        policies = self._report_policies(item)
        cached = self._raw_files.result(item, policies)
        if cached is not None:
            return cached
        local = self._raw_files.local(item, check=self._document_read_check())
        if local is None:
            raise RuntimeError("company_local_document_missing")
        # Scratch, page checkpoints and result are covered by this reservation.
        reserve = self._ocr_reserve_bytes if route == "ocr" else self._text_reserve_bytes
        if reserve is None:
            raise ValueError("company_document_reservations_required")
        with self._raw_files.reserve(local.directory, reserve, analysis=True):
            result = self._analyze_document(local, route, page_progress=page_progress, layout=_financial_layout(item))
            self._raw_files.save_result(item, result)
            return result

    def _analyze_document(
        self, local: CompanyLocalDocument, route: DocumentRoute, *,
        page_progress: Callable[[int, int], None] | None = None,
        layout: bool = False,
    ) -> CompanyDocumentExtraction:
        limits = self._extended_document_limits if route == "limits" or local.size > self._document_limits.max_bytes else self._document_limits
        if limits is self._extended_document_limits and route == "standard":
            route = "limits"
        payload, payload_hash = local.path, local.payload_hash
        if route == "ocr":
            return self._ocr(payload, payload_hash, page_progress=page_progress)
        parse = partial(self._parse_document, layout=True) if layout else self._parse_document
        try:
            text = parse(payload, limits)
        except CompanyDocumentFailure as exc:
            if exc.reason in {
                "disclosure_document_no_text",
                "disclosure_document_short_text",
                "disclosure_document_unreadable",
                "disclosure_document_parse_timeout",
                "disclosure_document_text_unavailable",
            }:
                raise CompanyDocumentFailure(COMPANY_DOCUMENT_OCR_REQUIRED, payload_hash=payload_hash) from exc
            if route == "standard" and exc.reason in {
                "disclosure_document_page_limit",
                "disclosure_document_text_limit",
            }:
                try:
                    text = parse(payload, self._extended_document_limits)
                except CompanyDocumentFailure as expanded:
                    if expanded.reason in {
                        "disclosure_document_no_text",
                        "disclosure_document_short_text",
                        "disclosure_document_unreadable",
                        "disclosure_document_parse_timeout",
                        "disclosure_document_text_unavailable",
                    }:
                        raise CompanyDocumentFailure(COMPANY_DOCUMENT_OCR_REQUIRED, payload_hash=payload_hash) from expanded
                    raise
                route = "limits"
            else:
                raise
        policy = self._document_policies.for_route(route)
        return CompanyDocumentExtraction(text, "text", payload_hash, _layout_policy(policy) if layout else policy)

    def _ocr(
        self, payload: Path, payload_hash: bytes, *,
        page_progress: Callable[[int, int], None] | None = None,
    ) -> CompanyDocumentExtraction:
        if self._ocr_engine is None:
            raise CompanyDocumentFailure("disclosure_document_ocr_unavailable", payload_hash=payload_hash)
        text, quality = self._ocr_engine.extract(payload, payload_hash, page_progress=page_progress)
        return CompanyDocumentExtraction(text, "ocr", payload_hash, self._document_policies.ocr, quality)

    def _parse_document(self, payload: Path, limits: CompanyDocumentLimits | None = None, *, layout: bool = False) -> str:
        limits = limits or self._document_limits
        with tempfile.TemporaryDirectory(prefix="text-", dir=payload.parent) as directory:
            return self._extract_document(payload, limits, directory, layout=True) if layout else self._extract_document(payload, limits, directory)

    def _extract_document(self, payload: Path, limits: CompanyDocumentLimits, directory: str, *, layout: bool = False) -> str:
        payload_hash = bytes.fromhex(payload.stem)
        if not self._text_capability.available:
            raise CompanyDocumentFailure(
                self._text_capability.failure or "disclosure_document_text_unavailable",
                payload_hash=payload_hash,
            )
        self._check_cancelled()
        parse_deadline = self._monotonic() + self._document_parse_timeout

        def check() -> None:
            self._check_cancelled()
            if self._monotonic() >= parse_deadline:
                raise CompanyDocumentFailure("disclosure_document_parse_timeout", payload_hash=payload_hash)

        try:
            returncode, output = CaptureDocumentTool(
                (
                    sys.executable,
                    "-m",
                    "trader.download.infra.company_document_parser",
                    "--directory",
                    directory,
                    "--input",
                    str(payload),
                    "--max-bytes",
                    str(limits.max_bytes),
                    "--max-pages",
                    str(limits.max_pages),
                    "--max-text-characters",
                    str(limits.max_text_characters),
                    "--pdftotext",
                    self._text_capability.pdftotext or "pdftotext",
                    "--pdfinfo",
                    self._text_capability.pdfinfo or "pdfinfo",
                    *(("--layout",) if layout else ()),
                ),
                maximum_bytes=4 * limits.max_text_characters,
                check=check,
            )
        except OverflowError as exc:
            raise CompanyDocumentFailure("disclosure_document_text_limit", payload_hash=payload_hash) from exc
        if returncode:
            reason = {
                3: "encrypted",
                4: "page_limit",
                5: "expanded_page_limit",
                6: "text_limit",
                7: "no_text",
                8: "short_text",
            }
            raise CompanyDocumentFailure(
                f"disclosure_document_{reason.get(returncode, 'unreadable')}", payload_hash=payload_hash
            )
        return output.decode("utf-8")


def _security_members(response: HttpResponse) -> tuple[DisclosureSecurity, ...]:
    payload = _response_json(response)
    rows = payload.get("stockList") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list) or not rows:
        raise CompanyInputValidationFailure("cninfo_security_list_invalid")
    parsed = []
    for row in rows:
        if (
            not isinstance(row, Mapping)
            or not isinstance(row.get("code"), str)
            or not isinstance(row.get("orgId"), str)
        ):
            raise CompanyInputValidationFailure("cninfo_security_list_invalid")
        try:
            parsed.append(DisclosureSecurity(row["code"], row["orgId"]))
        except ValueError as exc:
            if str(exc) not in {"invalid stock code", "cninfo_security_invalid"}:
                raise
            raise CompanyInputValidationFailure("cninfo_security_list_invalid") from exc
    if len({s.code for s in parsed}) != len(parsed):
        raise CompanyInputValidationFailure("cninfo_security_list_invalid")
    return tuple(sorted(parsed, key=lambda s: s.code))


@CompanySourceOperation
def FetchCompanyReviewDisclosures(
    transport: HttpTransport, codes: tuple[str, ...], cutoff: datetime, *,
    monotonic: Callable[[], float], deadline: float, cancelled: Callable[[], bool], sleeper: Callable[[float], None],
    unavailable: Callable[[str], None] | None = None,
) -> tuple[Disclosure, ...]:
    """Read seven calendar days for selected issuers. No global coverage or journal is advanced."""
    if (not 1 <= len(codes) <= 48 or len(set(codes)) != len(codes) or cutoff.utcoffset() is None
        or not math.isfinite(deadline) or any(not re.fullmatch("[0-9]{6}", code) for code in codes)):
        raise CompanyInputValidationFailure("cninfo_review_scope_invalid")
    cutoff = cutoff.astimezone(_SHANGHAI)
    last_request = monotonic()

    def remaining() -> float:
        if cancelled():
            raise HttpCancelled("http_cancelled")
        seconds = deadline - monotonic()
        if seconds <= 0:
            raise HttpTimeout("cninfo_review_timeout")
        return min(8.0, seconds)

    response = transport.get(_CNINFO_SECURITIES_URL, timeout=remaining(), deadline=deadline,
                             max_response_bytes=8 * 1024 * 1024, cancel_requested=cancelled)
    CheckCompanyResponse(response)
    remaining()
    wanted = frozenset(codes)
    members = [member for member in _security_members(response) if member.code in wanted]
    if not members or (len(members) != len(wanted) and unavailable is None):
        raise CompanyInputValidationFailure("cninfo_security_list_incomplete")
    if unavailable is not None:
        for missing in wanted.difference(member.code for member in members):
            unavailable(missing)
    results: list[Disclosure] = []
    pages = 0
    for group in _repair_groups(members):
        selected = {member.code: member.org_id for member in group.securities}
        partition = DisclosurePartition(EvidenceMarket(group.securities[0].code), cutoff.date() - timedelta(days=6),
                                        cutoff.date(), query=group)
        seen: set[str] = set()
        while True:
            if pages >= _REVIEW_PAGE_LIMIT:
                raise CompanyInputValidationFailure("cninfo_review_page_limit")
            delay = last_request + 1.0 - monotonic()
            if delay > 0:
                if delay >= remaining():
                    raise HttpTimeout("cninfo_review_timeout")
                sleeper(delay)
            last_request = monotonic()
            response = transport.post(
                CNINFO_DIRECTORY_URL, data=_directory_page_form(partition, order=""), headers=dict(_CNINFO_HEADERS),
                timeout=remaining(), deadline=deadline, max_response_bytes=2 * 1024 * 1024, cancel_requested=cancelled,
            )
            pages += 1
            CheckCompanyResponse(response)
            remaining()
            payload = _response_json(response)
            page = _parse_page(payload, partition)
            page.validate_cursor(partition)
            if page.total > (_REVIEW_PAGE_LIMIT - pages + 1) * partition.page_size + partition.received_rows:
                raise CompanyInputValidationFailure("cninfo_review_page_limit")
            assert isinstance(payload, Mapping)
            for item, raw in zip(page.rows, payload.get("announcements") or (), strict=True):
                if item.identity in seen:
                    raise CompanyInputValidationFailure("cninfo_review_duplicate_announcement")
                seen.add(item.identity)
                if len(item.codes) != 1:
                    continue
                code = item.codes[0]
                if code not in selected or raw.get("orgId") and raw["orgId"] != selected[code]:
                    raise CompanyInputValidationFailure("cninfo_query_filter_ignored")
                if item.published_at > cutoff or not item.url.lower().endswith(".pdf"):
                    continue
                prefix = f"{CNINFO_DOCUMENT_PREFIX}{item.published_at.date()}/{item.identity}."
                if not re.fullmatch("[0-9]{1,20}", item.identity) or item.url[:-3] != prefix:
                    raise CompanyInputValidationFailure("cninfo_review_document_identity_invalid")
                results.append(item)
            if not page.has_more:
                break
            partition = replace(partition, page=partition.page + 1, received_rows=len(seen), expected_rows=page.total)
    remaining()
    if len({item.identity for item in results}) != len(results):
        raise CompanyInputValidationFailure("cninfo_review_duplicate_announcement")
    return tuple(sorted(results, key=lambda item: (item.codes, item.published_at, item.identity)))


def _plate(code: str) -> str:
    # CNInfo's main-board announcement totals include Shanghai B-share issuers.
    # Keep those rows for exact coverage; publication still uses its A-share population.
    if code.startswith(("6", "900")):
        return "shkcp" if code.startswith(("688", "689")) else "shmb"
    if code.startswith(("4", "8", "9")):
        return "bj"
    return "szcy" if code.startswith(CHINEXT_PREFIXES) else "szmb"


def _repair_groups(members: list[DisclosureSecurity]) -> tuple[DisclosureQuery, ...]:
    queries: list[DisclosureQuery] = []
    for plate in sorted({_plate(member.code) for member in members}):
        group = tuple(member for member in members if _plate(member.code) == plate)
        queries.extend(DisclosureQuery(plate, group[start : start + 32]) for start in range(0, len(group), 32))
    return tuple(queries)


def _directory_page_form(partition: DisclosurePartition, *, order: str) -> dict[str, str]:
    return {
        "pageNum": str(partition.page),
        "pageSize": str(partition.page_size),
        "column": partition.market,
        "plate": partition.query.plate if partition.query else {"sse": "sh", "szse": "sz", "bse": "bj"}[partition.market],
        "tabName": "fulltext",
        "stock": ";".join(f"{s.code},{s.org_id}" for s in partition.query.securities) if partition.query else "",
        "searchkey": "",
        "secid": "",
        "category": "",
        "trade": "",
        "seDate": f"{partition.start.isoformat()}~{partition.end.isoformat()}",
        "sortName": "code" if order else "",
        "sortType": order,
        "isHLtitle": "false",
    }


def DecodeCninfoDirectoryResponse(
    body: bytes, response: HttpResponse, *, children_complete: Callable[[DisclosurePartition], bool] | None = None,
    issuer_probe: Callable[[DisclosurePartition], bool] | None = None,
) -> tuple[DisclosurePartition, DisclosurePage] | None:
    """Validate the exact saved form, including optional read-only issuer probes."""
    try:
        form = dict(parse_qsl(body.decode("ascii"), keep_blank_values=True, strict_parsing=True, max_num_fields=14))
        market = form["column"]
        if market not in ("sse", "szse", "bse"):
            return None
        start, end = form["seDate"].split("~")
        partition = DisclosurePartition(
            cast(Market, market), date.fromisoformat(start), date.fromisoformat(end),
            page=int(form["pageNum"]), page_size=int(form["pageSize"]),
        )
        if partition.page > 100 or partition.page_size != 30:
            return None
        if body != urlencode(_directory_page_form(partition, order="desc")).encode("ascii"):
            if issuer_probe is None or partition.start != partition.end or form["sortType"] not in {"asc", "desc"}:
                return None
            sample = replace(partition, query=DisclosureQuery(form["plate"]))
            if body != urlencode(_directory_page_form(sample, order=form["sortType"])).encode("ascii"):
                return None
            if not issuer_probe(replace(partition, page=1)):
                return None
            return sample, _parse_page(_response_json(response), sample)
        page = _parse_page(_response_json(response), partition)
    except (KeyError, ValueError, DownloadValidationFailure, HttpError):
        return None
    if page.total > 100 * partition.page_size and (
        partition.page != 1 or partition.start != partition.end or not page.has_more
        or children_complete is None or not children_complete(partition)
    ):
        return None
    return partition, page


def _response_json(response: HttpResponse) -> object:
    try:
        return response.json()
    except json.JSONDecodeError as exc:
        raise DownloadValidationFailure("cninfo_schema_invalid", "json", "valid_json", f"line_{exc.lineno}_column_{exc.colno}") from exc
    except ValueError as exc:
        raise DownloadValidationFailure("cninfo_schema_invalid", "json", "bounded_json_numbers", "invalid") from exc


def _parse_page(payload: object, partition: DisclosurePartition) -> DisclosurePage:
    if not isinstance(payload, Mapping):
        raise DownloadValidationFailure("cninfo_schema_invalid", "root", "mapping", type(payload).__name__)
    total, more = payload.get("totalRecordNum"), payload.get("hasMore")
    rows = payload.get("announcements")
    if rows is None and total == 0:
        rows = []
    if type(total) is not int or total < 0:
        raise DownloadValidationFailure("cninfo_pagination_invalid", "totalRecordNum", "nonnegative_integer", total if type(total) is int else type(total).__name__)
    if type(more) is not bool:
        raise DownloadValidationFailure("cninfo_pagination_invalid", "hasMore", "bool", type(more).__name__)
    if not isinstance(rows, list):
        raise DownloadValidationFailure("cninfo_pagination_invalid", "announcements", "list", type(rows).__name__)
    result: list[Disclosure] = []
    query = partition.query
    selected = {security.code for security in query.securities} if query else set()
    issuers = {security.org_id for security in query.securities} if query else set()
    for raw in rows:
        item = _parse_disclosure(raw, partition)
        if query is not None:
            assert isinstance(raw, Mapping)
            if (selected and not selected.intersection(item.codes) and str(raw.get("orgId") or "") not in issuers) or (
                not selected and any(_plate(code) != query.plate for code in item.codes)
            ):
                raise DownloadValidationFailure("cninfo_query_filter_ignored", "issuer", "matching_query", "outside_query")
        result.append(item)
    if more and not result:
        raise DownloadValidationFailure("cninfo_empty_nonterminal_page", "announcements.length", "nonempty_when_hasMore", 0)
    page = DisclosurePage(tuple(result), total, more)
    page.validate_sample(partition)
    return page


def _parse_disclosure(row: object, partition: DisclosurePartition) -> Disclosure:
    if not isinstance(row, Mapping):
        raise DownloadValidationFailure("cninfo_row_invalid", "announcement", "mapping", type(row).__name__)
    identity = str(row.get("announcementId") or "")
    # Keep every supplied link until the page validator has checked duplicates.
    codes = tuple(sorted(str(row.get("secCode") or "").split(",")))
    title = html.unescape(re.sub(r"<[^>]+>", "", str(row.get("announcementTitle") or ""))).strip()
    stamp = row.get("announcementTime")
    adjunct = str(row.get("adjunctUrl") or "")
    try:
        valid_stamp = isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and math.isfinite(stamp)
    except OverflowError:
        valid_stamp = False
    if (
        not identity
        or not title
        or not valid_stamp
        or any(len(code) != 6 or not code.isdigit() for code in codes)
    ):
        field = "announcementId" if not identity else "announcementTitle" if not title else "announcementTime" if not valid_stamp else "secCode"
        actual = "empty" if field in {"announcementId", "announcementTitle"} else type(stamp).__name__ if field == "announcementTime" else "invalid_security_code"
        raise DownloadValidationFailure("cninfo_identity_invalid", field, "valid_announcement_identity", actual)
    assert isinstance(stamp, (int, float))
    try:
        published = datetime.fromtimestamp(stamp / 1000, _SHANGHAI)
    except (ValueError, OverflowError, OSError) as exc:
        raise DownloadValidationFailure("cninfo_timestamp_invalid", "announcementTime", "representable_timestamp", "invalid") from exc
    if not partition.start <= published.date() <= partition.end:
        raise DownloadValidationFailure("cninfo_date_filter_ignored", "announcementTime", f"{partition.start}..{partition.end}", published.date().isoformat())
    if adjunct and (not adjunct.startswith("finalpage/") or ".." in adjunct):
        raise DownloadValidationFailure("cninfo_document_path_invalid", "adjunctUrl", "relative_finalpage_path", "unexpected_path_shape")
    digest = hashlib.sha256(
        f"{identity}\n{title}\n{published.isoformat()}\n{adjunct}\n{row.get('adjunctSize')}\n{row.get('adjunctType')}".encode()
    ).hexdigest()
    return Disclosure(
        "cninfo",
        identity,
        codes,
        title,
        published,
        f"https://static.cninfo.com.cn/{adjunct}" if adjunct else "",
        digest,
    )


def _financial_layout(item: Disclosure) -> bool:
    return item.kind == "announcement" and (IsCompanyFinancialDirectoryEvidence(item.title)
        or re.search(r"20[0-9]{2}年(?:第三季度|三季度|三季)报告", "".join(item.title.split())) is not None)


def _layout_policy(policy: str) -> str:
    return hashlib.sha256((policy + "\0pdftotext:-layout").encode()).hexdigest()


__all__ = [
    "CNINFO_DIRECTORY_URL",
    "CNINFO_DOCUMENT_PREFIX",
    "CninfoMarketDisclosureSource",
    "CompanyDownloadCapacityError",
    "DecodeCninfoDirectoryResponse",
    "FetchCompanyReviewDisclosures",
]
