"""Offline, paired fill probes on a sealed snapshot and subsequent directory rows.

Pass a frozen runtime copy (formal, company_sources, journal and raw/text),
a later company_sources SQLite backup and a fresh repository-external path.
Run each arm in a fresh process. Check inputs, dispatch and publication results
before comparing times. For field scope changes, compare all business rows and
pending counts separately from the scope-dependent publication identities.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from datetime import timedelta
import hashlib
from pathlib import Path
import shutil
import sqlite3
import time
from unittest.mock import patch
from urllib.parse import urlsplit

from scripts.download.company.output_paths import RequireIsolatedReplay
from tests.helpers.download.company.sync_runtime import BuildCompanyRuntime
from tests.helpers.download.configuration import CompanySyncConfigurationFixture
from trader.download.application.company_financial_producer import ResolveCompanyFinancialScoringQuery
from trader.download.domain.company_event_extraction import CompanyDocumentNeedsReview
from trader.download.domain.company_events import CompanyDataState
from trader.download.domain.company_evidence import BuildCompanyDocumentPolicies, DisclosurePage, DisclosurePartition, EvidenceMarket
from trader.download.domain.company_sync import CompanySyncFamily, CompanySyncPhaseState, CompanySyncStepResult
from trader.download.domain.company_unlock_notice import IsCompanyUnlockListingNotice
from trader.download.infra.company_disclosure_source import CNINFO_DIRECTORY_URL
from trader.download.infra.company_fact_inputs import DecodeCompanyDisclosure
from trader.download.infra.company_financial_document_work import CompanyFinancialDocumentWork
from trader.download.infra.company_sync_producers import CompanyAnnouncementProducer
from trader.download.infra.company_sync_runtime import _FieldProducer
from trader.infra.http_contracts import HttpAttempt, HttpRequest, HttpResponse
from trader.infra.serialization.canonical_codec import CanonicalDigest


class _BeforeNetwork(Exception):
    """Stop at the source port, before any call or local write."""


def _pages(seed: Path, later: Path, partition: DisclosurePartition, count: int) -> tuple[DisclosurePage, ...]:
    with closing(sqlite3.connect(later.as_uri() + "?mode=ro", uri=True, timeout=2)) as source:
        source.row_factory = sqlite3.Row
        source.execute("ATTACH DATABASE ? AS start", (seed.as_uri() + "?mode=ro",))
        rows = tuple(DecodeCompanyDisclosure(row) for row in source.execute("""
            SELECT d.*,p.code FROM main.partition_rows p
            JOIN main.disclosures d ON d.source='cninfo' AND d.source_key=p.source_key
            WHERE p.market=? AND p.start_date=? AND p.end_date=?
              AND NOT EXISTS (SELECT 1 FROM start.partition_rows s WHERE s.market=p.market
                AND s.start_date=p.start_date AND s.end_date=p.end_date AND s.source_key=p.source_key)
              AND (SELECT COUNT(*) FROM main.disclosure_codes c WHERE c.disclosure_id=d.id)=1
            ORDER BY d.id LIMIT ?""", (partition.market, partition.start.isoformat(), partition.end.isoformat(),
                                       count * partition.page_size)))
    if (len(rows) != count * partition.page_size or partition.expected_rows is None
            or partition.received_rows + len(rows) >= partition.expected_rows):
        raise ValueError("fill_measurement_insufficient_rows")
    return tuple(DisclosurePage(rows[i:i + partition.page_size], partition.expected_rows, True)
                 for i in range(0, len(rows), partition.page_size))


def _copy_field_seed(seed: Path, later: Path, output: Path) -> None:
    RequireIsolatedReplay(output, (Path(__file__).resolve().parents[4], seed, later))
    if any(wal.stat().st_size for wal in seed.glob("*.sqlite3-wal")):
        raise ValueError("fill_measurement_requires_sealed_backup")
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name in ("formal.sqlite3", "formal.sqlite3.sha256", "company_sources.sqlite3", "journal.sqlite3"):
        shutil.copyfile(seed / name, output / name)
    shutil.copytree(seed / "raw/text", output / "raw/text")


def _published_rows(path: Path) -> str:
    """Compare business rows separately from generation records bound to the prepared scope."""
    digest = hashlib.sha256()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        for table, in db.execute("""SELECT name FROM sqlite_master WHERE type='table'
                AND name NOT IN ('company_normalization_commit','company_publication') ORDER BY name"""):
            if not table.isidentifier():
                raise ValueError("fill_measurement_unexpected_table")
            digest.update(table.encode())
            for row in sorted(repr(row) for row in db.execute(f'SELECT * FROM "{table}"')):
                digest.update(row.encode())
    return digest.hexdigest()


def MeasureCompanyFieldChanges(seed: Path, later: Path, output: Path) -> dict[str, object]:
    """Close two simulated partitions and revise one retained unlock notice after a full pass."""
    seed, later = seed.resolve(), later.resolve()
    _copy_field_seed(seed, later, output)
    runtime, reader, transport, requests = BuildCompanyRuntime(output)
    resume = runtime.journal.unfinished_round()
    if resume is None or runtime.normalized.has_pending_publication():
        raise ValueError("fill_measurement_unconfirmed_seed")
    scope = resume.scope
    query = ResolveCompanyFinancialScoringQuery(scope.cutoff)
    fields = _FieldProducer(runtime, time.monotonic, scope.codes, query)
    day = scope.cutoff.date()
    window = DisclosurePartition("sse", day - timedelta(days=365), day)
    partition = next(p for p in runtime.material.pending_partitions(window) if p.page == 1)
    empty = next(p for p in runtime.material.pending_partitions(DisclosurePartition("szse", window.start, day))
                 if p.page == 1 and p.start == partition.start and p.end == partition.end)
    with closing(sqlite3.connect(later.as_uri() + "?mode=ro", uri=True, timeout=2)) as source:
        source.row_factory = sqlite3.Row
        rows = tuple(DecodeCompanyDisclosure(row) for row in source.execute("""
            SELECT d.*,c.code FROM disclosures d JOIN disclosure_codes c ON c.disclosure_id=d.id
            WHERE d.source='cninfo' AND d.kind='announcement' AND d.published_at>=? AND d.published_at<?
              AND c.code LIKE '6%' AND (SELECT COUNT(*) FROM disclosure_codes m WHERE m.disclosure_id=d.id)=1
            ORDER BY d.id LIMIT 30""", (str(partition.start), str(partition.end + timedelta(days=1)))))
    if len(rows) != 30 or any(EvidenceMarket(row.codes[0]) != partition.market for row in rows):
        raise ValueError("fill_measurement_insufficient_rows")
    ratios = {r.code for r in runtime.inputs.ratios(scope.identity, "unlock")
              if day <= r.day <= day + timedelta(days=180) and r.ratio_pct > 0}
    with closing(sqlite3.connect(runtime.material.path.as_uri() + "?mode=ro", uri=True, timeout=2)) as source:
        source.row_factory = sqlite3.Row
        original = next(DecodeCompanyDisclosure(row) for row in source.execute("""
            SELECT d.*,c.code FROM disclosures d JOIN disclosure_codes c ON c.disclosure_id=d.id
            JOIN document_extractions x ON x.disclosure_id=d.id AND x.record_hash=d.record_hash
            WHERE d.source='cninfo' AND d.body_retained=1 AND d.published_at>=?
              AND (SELECT COUNT(*) FROM disclosure_codes m WHERE m.disclosure_id=d.id)=1
            ORDER BY d.id""", (str(partition.end + timedelta(days=1)),))
            if row["code"] in ratios and row["code"] in scope.codes and IsCompanyUnlockListingNotice(row["title"])
            and not CompanyDocumentNeedsReview(row["title"])
            and reader.read((row["code"],))[0].unlock_state is not CompanyDataState.COMPLETE)
    revised = replace(original, digest=CanonicalDigest(("revision", original)))
    states = []
    outcomes = []
    accepted = []
    wall = []
    cpu = []
    with transport:
        for scenario in ("initial", "populated", "empty", "unlock"):
            start, busy = time.perf_counter(), time.process_time()
            if scenario == "populated":
                runtime.material.commit_page(partition, DisclosurePage(rows, len(rows), False), scope.cutoff)
            elif scenario == "empty":
                runtime.material.commit_page(empty, DisclosurePage((), 0, False), scope.cutoff)
            elif scenario == "unlock":
                runtime.material.register_disclosures((revised,))
            state = fields.state(scope)
            result = fields.advance(scope, cancel_requested=lambda: False, deadline=float("inf"))
            wall.append(time.perf_counter() - start)
            cpu.append(time.process_time() - busy)
            if not result.processed_scope_complete or result.failure or runtime.normalized.has_pending_publication():
                raise ValueError("fill_measurement_publication_pending")
            accepted.append(result.accepted_inputs)
            runtime.facts.verify_publication()
            states.append(CanonicalDigest((state, reader.publication_identity())))
            outcomes.append(CanonicalDigest((result.changed_codes, result.pending_count, result.gaps,
                                             _published_rows(runtime.facts.path))))
    return {"population": len(scope.codes), "inputs": CanonicalDigest((partition, rows, empty, revised)),
            "states": states, "outcomes": outcomes, "accepted": accepted, "wall": wall, "cpu": cpu, "requests": len(requests)}


def MeasureCompanyFillSteps(
    seed: Path, later: Path, output: Path, *, count: int = 4, interval: int = 1,
) -> dict[str, object]:
    """Replay only in a new directory. Each probe starts from the same three SQLite snapshots."""
    if not 1 <= count <= 32 or not 1 <= interval <= count:
        raise ValueError("fill_measurement_limits")
    seed, later = seed.resolve(), later.resolve()
    _copy_field_seed(seed, later, output)
    runtime, reader, transport, requests = BuildCompanyRuntime(output)
    resume = runtime.journal.unfinished_round()
    if resume is None or runtime.normalized.has_pending_publication():
        raise ValueError("fill_measurement_unconfirmed_seed")
    scope = resume.scope
    config = CompanySyncConfigurationFixture()
    query = ResolveCompanyFinancialScoringQuery(scope.cutoff)
    reports = runtime.normalized.latest_financial_observations(query, scope.codes, scope.cutoff)
    producer = CompanyAnnouncementProducer(
        runtime.inputs, runtime.material, runtime._official_source, scope, sqlite_policy=runtime._sqlite_policy,
        extraction_hash=runtime.facts.extraction_hash, configuration=config,
        policies=BuildCompanyDocumentPolicies(config, "offline", text_identity="offline"),
        wall_clock=lambda: scope.cutoff, financial_documents=CompanyFinancialDocumentWork(lambda: reports, scope.codes, scope, ()),
    )
    partition = producer._work(scope)
    if not isinstance(partition, DisclosurePartition) or partition.query is not None:
        raise ValueError("fill_measurement_ordinary_partition_required")
    pages = _pages(seed / "company_sources.sqlite3", later, partition, count)
    selected = []

    def before_network(target: DisclosurePartition, *, order: str) -> None:
        selected.append((target, order))
        raise _BeforeNetwork

    # Repeat the same dispatch up to the source port. Page acceptance is a
    # separate probe so changing document priorities cannot change its inputs.
    wall = time.perf_counter()
    cpu = time.process_time()
    with transport, patch.object(runtime._official_source, "fetch", before_network):
        for _ in pages:
            state = producer.state(scope)
            if state.identity != CanonicalDigest(partition) or not state.source_required:
                raise ValueError("fill_measurement_state_mismatch")
            try:
                producer.advance(scope, cancel_requested=lambda: False, deadline=float("inf"))
            except _BeforeNetwork:
                continue
            raise ValueError("fill_measurement_no_dispatch")
    dispatch_seconds = time.perf_counter() - wall
    dispatch_cpu = time.process_time() - cpu
    if selected != [(partition, "desc")] * count or requests:
        raise ValueError("fill_measurement_dispatch_mismatch")

    fields = _FieldProducer(runtime, time.monotonic, scope.codes, query)
    previous = fields.state(scope)
    # Start immediately after a confirmed pass, retaining subsequent changed codes exactly as in fill.
    fields._prepared = fields._current
    fields._confirmed = runtime._read_publication_identity(runtime.facts.path)
    if fields._current is None or fields._confirmed is None or fields._confirmed != fields._current.publication:
        raise ValueError("fill_measurement_seed_changed")
    identities = []
    field_wall = field_cpu = publish_wall = publish_cpu = 0.0
    accepted = []
    heads = []
    pending = None
    started = time.perf_counter()
    with runtime.material.keep_wal_open():
        for index, page in enumerate(pages, 1):
            runtime.material.commit_page(partition, page, scope.cutoff)
            partition, = runtime.material.pending_partitions(partition)
            if index % interval and index != count:
                continue
            wall, cpu = time.perf_counter(), time.process_time()
            current = fields.state(scope)
            field_wall += time.perf_counter() - wall
            field_cpu += time.process_time() - cpu
            identities.append(current.identity)
            if current.identity != previous.identity:
                wall, cpu = time.perf_counter(), time.process_time()
                result = fields.advance(scope, cancel_requested=lambda: False, deadline=float("inf"))
                publish_wall += time.perf_counter() - wall
                publish_cpu += time.process_time() - cpu
                if result.accepted_inputs is None:
                    raise ValueError("fill_measurement_unconfirmed_work")
                accepted.append(result.accepted_inputs)
                heads.append(reader.publication_identity())
                pending = result.pending_count
                if not result.processed_scope_complete or result.failure or runtime.normalized.has_pending_publication():
                    raise ValueError("fill_measurement_publication_pending")
            previous = current
    elapsed = time.perf_counter() - started
    return {
        "page_processing": elapsed,
        "population": len(scope.codes), "pages": len(pages), "inputs": CanonicalDigest(pages),
        "selection": CanonicalDigest(selected), "cursor": CanonicalDigest(partition),
        "watermarks": identities, "head": CanonicalDigest(reader.publication_identity()),
        "dispatch": dispatch_seconds, "dispatch_cpu": dispatch_cpu, "field": field_wall, "field_cpu": field_cpu,
        "publication": publish_wall, "publication_cpu": publish_cpu, "prepared": sum(accepted), "pending": pending,
        "accepted": accepted, "heads": heads,
        "requests": len(requests),
    }


def MeasureCompanyDirectoryWrites(seed: Path, later: Path, output: Path, *, count: int = 4) -> dict[str, object]:
    """Measure isolated directory and journal commits, including writer open and close.

    Replay real directory rows with fixed synthetic HTTP receipts and no network.
    The source and request journal use separate timers. No field publication runs.
    """
    seed, later = seed.resolve(), later.resolve()
    RequireIsolatedReplay(output, (Path(__file__).resolve().parents[4], seed, later))
    if not 1 <= count <= 32 or any(wal.stat().st_size for wal in seed.glob("*.sqlite3-wal")):
        raise ValueError("directory_measurement_requires_sealed_backup")
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name in ("company_sources.sqlite3", "journal.sqlite3"):
        shutil.copyfile(seed / name, output / name)
    runtime, _, transport, requests = BuildCompanyRuntime(output)
    journal = runtime.journal
    resume = journal.unfinished_round()
    if resume is None or journal.outstanding_family(resume.round_id) is not None:
        raise ValueError("directory_measurement_idle_round_required")
    family, round_id = CompanySyncFamily.ANNOUNCEMENTS, resume.round_id
    producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, runtime._official_source, resume.scope,
        sqlite_policy=runtime._sqlite_policy, extraction_hash=runtime.facts.extraction_hash)
    partition = producer._partition(resume.scope)
    if partition is None or partition.query is not None:
        raise ValueError("directory_measurement_ordinary_partition_required")
    pages = _pages(seed / "company_sources.sqlite3", later, partition, count)
    response = HttpResponse(200, b" " * 32766 + b"{}")
    attempt = HttpAttempt(urlsplit(CNINFO_DIRECTORY_URL).netloc, "POST", 0.1, len(response.content), 200, "")
    before = journal.source_calls(round_id)
    material = material_cpu = receipt = 0.0
    wall, cpu = time.perf_counter(), time.process_time()
    with transport, journal.writer_session():
        for page in pages:
            request = HttpRequest("POST", CNINFO_DIRECTORY_URL, 1, body=CanonicalDigest(partition).encode())
            journal.start(round_id, family, CompanySyncPhaseState(CanonicalDigest(partition), True))
            journal.authorize_request(request)
            started = time.perf_counter()
            journal.retain_directory_response(request, response)
            receipt += time.perf_counter() - started
            journal.observe_attempt(attempt)
            started, busy = time.perf_counter(), time.process_time()
            runtime.material.commit_page(partition, page, resume.scope.cutoff)
            partition, = runtime.material.pending_partitions(partition)
            material += time.perf_counter() - started
            material_cpu += time.process_time() - busy
            journal.finish(round_id, family, CompanySyncStepResult(False, True, accepted_inputs=len(page.rows), source_calls=1))
    elapsed, used_cpu = time.perf_counter() - wall, time.process_time() - cpu
    result = journal.family(round_id, family)
    if (requests or result is None or result.unknown_attempts or journal.source_calls(round_id) != before + count
            or journal.outstanding_family(round_id) is not None):
        raise ValueError("directory_measurement_confirmation_failed")
    return {
        "count": count, "inputs": CanonicalDigest(pages), "cursor": CanonicalDigest(partition),
        "result": CanonicalDigest(result), "network": len(requests), "elapsed": elapsed, "cpu": used_cpu,
        "journal": elapsed - material - receipt, "receipt": receipt, "material": material, "material_cpu": material_cpu,
    }
