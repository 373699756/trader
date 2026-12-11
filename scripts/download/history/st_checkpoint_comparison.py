"""Compare ST checkpoint reads and writes on disposable databases with fixed name histories."""

from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from unittest.mock import patch

from scripts.infra.database.database_measurement import DatabaseMeasurement
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.history_st_source import HistoryStNameSource
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.infra.http_contracts import HttpRequest, HttpResponse
from trader.infra.http_transport import RequestsHttpTransport
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_policy import SqliteIoPolicy
from trader.infra.workers import InjectedExecutor


class _FixedNameHistory:
    def __init__(self) -> None:
        self.calls = 0
        self.response = HttpResponse(200, "<td>证券简称更名历史：</td><td>普通证券</td>".encode("gb18030"))

    def transport(self) -> RequestsHttpTransport:
        return RequestsHttpTransport(execute_request=self.respond)

    def respond(self, _request: HttpRequest) -> HttpResponse:
        self.calls += 1
        return self.response


class _ChangedCodeCheckpoints(SQLiteReferenceIndex):
    """The diagnostic submits only changed keys to the ordinary merge transaction."""

    def merge_st(
        self, incoming: tuple[HistoryStEvidence, ...], observed: tuple[HistoryStEvidence, ...] = (),
        *, requested_codes_only: bool = False,
    ) -> tuple[HistoryStEvidence, ...]:
        known = {item.code: item for item in observed}
        changed = tuple(item for item in incoming if known.get(item.code) != item)
        if not changed:
            # A second writer may have established permanent ST evidence since the initial read.
            return super().read_st()
        baseline = tuple(known[item.code] for item in changed if item.code in known)
        winners = super().merge_st(changed, baseline, requested_codes_only=True)
        known.update((item.code, item) for item in winners)
        return tuple(known[code] for code in sorted(known))


def _concurrent_checkpoint(
    path: Path, policy: SqliteIoPolicy, index_class: type[SQLiteReferenceIndex], concurrent: HistoryStEvidence,
) -> dict[str, object]:
    day = concurrent.checked_on
    writer = SQLiteReferenceIndex(path, sqlite_policy=policy)
    writer.merge_st((HistoryStEvidence(concurrent.code, day - timedelta(days=1), "clear"),))
    writer_observed = writer.read_st()
    reader = index_class(path, sqlite_policy=policy)
    merge = reader.merge_st
    committed = False

    def merge_after_other_writer(
        incoming: tuple[HistoryStEvidence, ...], observed: tuple[HistoryStEvidence, ...],
    ) -> tuple[HistoryStEvidence, ...]:
        nonlocal committed
        if not committed:
            writer.merge_st((concurrent,), writer_observed)
            committed = True
        return merge(incoming, observed)

    supplier = _FixedNameHistory()
    source = HistoryStNameSource(reader, supplier.transport, InjectedExecutor(None), lambda: False, report=lambda _: None)
    universe = (
        ListedSecurity("600001", "*ST甲", "main", date(2000, 1, 1), None, "fixture"),
        ListedSecurity(concurrent.code, "乙", "main", date(2000, 1, 1), None, "fixture"),
    )
    # Commit through an independent connection after fetch reads yesterday's status,
    # immediately before it checkpoints the current ST name of the other stock.
    with patch.object(reader, "merge_st", merge_after_other_writer):
        returned = source.fetch(universe, day)
    if not committed:
        raise ValueError("st_concurrent_checkpoint_not_reached")
    return {
        "returned": _evidence_rows(returned),
        "persisted": _evidence_rows(writer.read_st()),
        "source_fixture_calls": supplier.calls,
    }


def _evidence_rows(items: tuple[HistoryStEvidence, ...]) -> list[dict[str, str]]:
    return [{"code": item.code, "checked_on": item.checked_on.isoformat(), "status": item.status, "source": item.source}
            for item in items]


def _measure(path: Path, policy: SqliteIoPolicy, candidate: bool) -> dict[str, object]:
    day = date(2026, 12, 1)
    universe = tuple(ListedSecurity(str(600000 + n), "样本", "main", date(2000, 1, 1), None, "fixture")
                     for n in range(1024))
    index_class = _ChangedCodeCheckpoints if candidate else SQLiteReferenceIndex
    index = index_class(path, sqlite_policy=policy)
    supplier = _FixedNameHistory()
    source = HistoryStNameSource(index, supplier.transport, InjectedExecutor(None), lambda: False, report=lambda _: None)
    expected = tuple(HistoryStEvidence(item.code, day, "clear") for item in universe)
    phases: dict[str, object] = {}
    for phase, expected_requests in (("cold", len(universe)), ("warm", 0)):
        supplier.calls = 0
        with DatabaseMeasurement(path.parent, sample_wal=False) as measurement:
            result = source.fetch(universe, day)
        if result != expected or index.read_st() != expected or supplier.calls != expected_requests:
            raise ValueError("st_checkpoint_comparison_mismatch")
        phases[phase] = {**measurement.result, "source_fixture_calls": supplier.calls, "result_hash": CanonicalDigest(result)}
    return phases


def CompareStCheckpoints(policy: SqliteIoPolicy) -> dict[str, object]:
    concurrent_cases = []
    findings = []
    pairs: list[dict[str, object]] = []
    statuses: tuple[Literal["unknown", "ever_st", "clear"], ...] = ("unknown", "ever_st", "clear")
    for status in statuses:
        evidence = HistoryStEvidence("600002", date(2026, 12, 1), status)
        with TemporaryDirectory(prefix="trader-st-concurrency-") as root:
            baseline = _concurrent_checkpoint(Path(root) / "baseline.sqlite3", policy, SQLiteReferenceIndex, evidence)
            candidate_result = _concurrent_checkpoint(Path(root) / "candidate.sqlite3", policy, _ChangedCodeCheckpoints, evidence)
        differences = [field for field in baseline if baseline[field] != candidate_result[field]]
        concurrent_cases.append({"concurrent_status": status, "full_checkpoints": baseline, "changed_keys": candidate_result,
                                 "differing_fields": differences})
        if differences:
            findings.append({"code": "st_checkpoint_concurrency_mismatch", "severity": "error",
                             "evidence": f"600002 concurrent {status}: full and changed-key checkpoints differ in {', '.join(differences)}"})
    summary = {"fixture": True, "concurrent_cases": concurrent_cases, "alternating_pairs": pairs,
               "scope": "isolated SQLite checkpoints and fixed supplier responses; no live download or full-system load"}
    if findings:
        return {"status": "failed", "summary": summary, "findings": findings}
    summary["stocks"] = 1024
    for iteration in range(5):
        pair: dict[str, object] = {}
        for candidate in ((False, True) if iteration % 2 == 0 else (True, False)):
            with TemporaryDirectory(prefix="trader-st-checkpoints-") as root:
                pair["changed_keys" if candidate else "full_checkpoints"] = _measure(
                    Path(root) / "company_st.sqlite3", policy, candidate,
                )
        pairs.append(pair)
    return {"status": "passed", "summary": summary, "findings": []}
