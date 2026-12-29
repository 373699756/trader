"""Compare OCR candidates on bounded failed PDFs, preferring verified local copies."""

from __future__ import annotations

from scripts.core.paths import PROJECT_ROOT as TOOL_ROOT
from scripts.download.company.output_paths import RequireNewOcrDirectory

import time
import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from trader.bootstrap import OpenExternalHttp
from trader.download.domain.company_evidence import BuildCompanyDocumentPolicies, CompanyDocumentFailure, Disclosure
from trader.download.infra.company_disclosure_source import CninfoMarketDisclosureSource
from trader.download.infra.company_document_ocr import CompanyOcrEngine, DetectCompanyOcr
from trader.download.infra.company_fact_inputs import DecodeCompanyDisclosure
from trader.download.infra.company_raw_files import CompanyRawFiles
from trader.download.infra.download_settings import LoadCompanySyncConfiguration
from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.infra.atomic_files import AtomicWriteJson
from trader.infra.regular_file import OpenRegularFile
from trader.infra.serialization.sealing import PublishImmutable


def _copy_local_pdf(
    source_root: Path,
    raw: CompanyRawFiles,
    item: Disclosure,
    expected_hash: bytes | None,
    maximum_bytes: int,
    check: Callable[[], None],
) -> bool:
    if expected_hash is None:
        return False
    key = raw.directory(item).name
    for tree in ("failed", "documents"):
        original = source_root / tree / key[:2] / key / (expected_hash.hex() + ".pdf")
        if not original.exists():
            continue
        target = raw.directory(item) / "download.part"
        with raw.reserve(target.parent, maximum_bytes):
            digest = hashlib.sha256()
            with OpenRegularFile(original, maximum_bytes=maximum_bytes, check=check) as incoming, target.open("xb") as outgoing:
                while block := incoming.read(65536):
                    digest.update(block)
                    outgoing.write(block)
            if digest.digest() != expected_hash:
                raise ValueError("company_ocr_audit_local_hash_mismatch")
            raw.complete(item, target, check=check)
        return True
    return False


def AuditCompanyOcr(
    path: Path, directory: Path, *, budget_seconds: float, sqlite_policy: SQLiteIoPolicy,
) -> dict[str, object]:
    """Own one fresh work tree, including progress files and the zero-sample report."""
    RequireNewOcrDirectory(directory)
    try:
        directory.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise ValueError("company_ocr_audit_directory_exists") from exc
    report = _audit_samples(path, directory, budget_seconds=budget_seconds, sqlite_policy=sqlite_policy)
    if not PublishImmutable(directory / "ocr-result.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n"):
        raise ValueError("company_ocr_audit_result_exists")
    return report


def _audit_samples(
    path: Path, directory: Path, *, budget_seconds: float, sqlite_policy: SQLiteIoPolicy,
) -> dict[str, object]:
    with SQLiteSession(path, SQLiteConnectionOptions(read_only=True, timeout_seconds=3), sqlite_policy=sqlite_policy) as connection:
        rows = connection.run(
            "SELECT d.source,d.source_key,d.kind,d.title,d.published_at,d.url,d.record_hash,MIN(c.code) AS code,r.payload_hash "
            "FROM document_retries r JOIN disclosures d ON d.id=r.disclosure_id "
            "JOIN disclosure_codes c ON c.disclosure_id=d.id "
            "WHERE r.failure IN ('disclosure_document_ocr_low_quality','disclosure_document_ocr_timeout',"
            "'disclosure_document_ocr_timeout_exhausted') AND r.record_hash=d.record_hash "
            "GROUP BY d.id ORDER BY r.attempted_at,d.id LIMIT 7"
        ).fetchall()
    if not rows:
        return { "status": "degraded",
                "summary": {"ocr_audit": {"sample_size": 0, "active_writes": False, "reason": "no_failed_sample"}}}
    configuration = LoadCompanySyncConfiguration(TOOL_ROOT)
    capability = DetectCompanyOcr(configuration.document_ocr_languages)
    policies = BuildCompanyDocumentPolicies(configuration, capability.identity)
    started = time.monotonic()
    deadline = started + budget_seconds
    raw = CompanyRawFiles(directory / "inputs", capacity=configuration.raw_capacity_bytes,
                          analysis_reserve=configuration.raw_analysis_reserve_bytes,
                          free_reserve=configuration.temporary_disk_reserve_bytes,
                          maximum_document_bytes=configuration.extended_document_limits.max_bytes)

    def cancelled() -> bool:
        return time.monotonic() >= deadline

    def check() -> None:
        if cancelled():
            raise TimeoutError("company_ocr_audit_deadline_exceeded")

    observations = []
    recovered = 0
    with OpenExternalHttp() as session:
        source = CninfoMarketDisclosureSource(
            session, monotonic=time.monotonic, sleeper=time.sleep,
            timeout_seconds=configuration.source_timeout_seconds,
            document_download_timeout_seconds=min(30.0, configuration.document_download_timeout_seconds),
            document_parse_timeout_seconds=configuration.document_parse_timeout_seconds,
            document_limits=configuration.document_limits, extended_document_limits=configuration.extended_document_limits,
            request_interval_seconds=configuration.request_interval_seconds, cancel_requested=cancelled,
            document_policies=policies, raw_files=raw,
            text_reserve_bytes=configuration.text_task_reserve_bytes,
            ocr_reserve_bytes=configuration.ocr_task_reserve_bytes,
        )
        for row in rows:
            item, previous_hash = DecodeCompanyDisclosure(row), row[8]
            observation: dict[str, object] = {"record": item.identity}
            runs = []
            try:
                copied = _copy_local_pdf(
                    path.parent / "raw", raw, item, previous_hash, configuration.extended_document_limits.max_bytes, check,
                )
                observation["input_source"] = "local" if copied else "download"
                if not copied:
                    source.download_document(item)
                local = raw.local(item)
                if local is None:
                    raise ValueError("audit_pdf_missing")
                observation["same_pdf"] = local.payload_hash == previous_hash
                for dpi, each_page in ((150, False), (150, True), (300, True)):
                    engine = CompanyOcrEngine(
                        capability, timeout_seconds=configuration.document_ocr_timeout_seconds,
                        page_timeout_seconds=configuration.document_ocr_page_timeout_seconds,
                        max_pages=configuration.document_ocr_max_pages, dpi=dpi,
                        cancel_requested=cancelled, retry_each_page=each_page,
                    )
                    before = time.monotonic()
                    run: dict[str, object] = {"dpi": dpi, "retry_each_page": each_page}
                    try:
                        text, quality = engine.extract(local.path, local.payload_hash)
                        run.update(passed=True, characters=len("".join(text.split())), confidence=quality)
                    except CompanyDocumentFailure as exc:
                        run.update(passed=False, failure=exc.reason,
                                   diagnostic=asdict(exc.diagnostic) if exc.diagnostic else None)
                    run["seconds"] = time.monotonic() - before
                    runs.append(run)
                    if each_page and run.get("passed") is True:
                        break
            except (OSError, RuntimeError, ValueError) as exc:
                observation["failure"] = type(exc).__name__
            observation["runs"] = runs
            if observation.get("same_pdf") is True and any(run.get("passed") is True and run.get("retry_each_page") is True for run in runs):
                recovered += 1
            observations.append(observation)
            AtomicWriteJson(directory / "ocr-progress.json", {"samples": observations})
            if cancelled():
                break
    passed = recovered == len(rows) and len(observations) == len(rows)
    return {
         "status": "passed" if passed else "degraded",
        "summary": {"ocr_audit": {"sample_size": len(observations), "active_writes": False, "policy": policies.ocr,
                                  "passed": passed, "recovered_documents": recovered,
                                  "seconds": time.monotonic() - started, "samples": observations}},
    }
