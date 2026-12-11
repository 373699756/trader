"""Compare ST checkpoint reads and writes on disposable databases with fixed name histories."""

from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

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


def _measure(path: Path, policy: SqliteIoPolicy, candidate: bool) -> dict[str, object]:
    day = date(2026, 12, 1)
    universe = tuple(ListedSecurity(str(600000 + n), "样本", "main", date(2000, 1, 1), None, "fixture")
                     for n in range(1024))
    index_class = _ChangedCodeCheckpoints if candidate else SQLiteReferenceIndex
    index = index_class(path, sqlite_policy=policy)
    requests = 0
    response = HttpResponse(200, "<td>证券简称更名历史：</td><td>普通证券</td>".encode("gb18030"))

    def respond(_request: HttpRequest) -> HttpResponse:
        nonlocal requests
        requests += 1
        return response

    source = HistoryStNameSource(index, lambda: RequestsHttpTransport(execute_request=respond),
                                 InjectedExecutor(None), lambda: False, report=lambda _: None)
    expected = tuple(HistoryStEvidence(item.code, day, "clear") for item in universe)
    phases: dict[str, object] = {}
    for phase, expected_requests in (("cold", len(universe)), ("warm", 0)):
        requests = 0
        with DatabaseMeasurement(path.parent, sample_wal=False) as measurement:
            result = source.fetch(universe, day)
        if result != expected or index.read_st() != expected or requests != expected_requests:
            raise ValueError("st_checkpoint_comparison_mismatch")
        phases[phase] = {**measurement.result, "source_fixture_calls": requests, "result_hash": CanonicalDigest(result)}
    return phases


def CompareStCheckpoints(policy: SqliteIoPolicy) -> dict[str, object]:
    pairs: list[dict[str, object]] = []
    for iteration in range(5):
        pair: dict[str, object] = {}
        for candidate in ((False, True) if iteration % 2 == 0 else (True, False)):
            with TemporaryDirectory(prefix="trader-st-checkpoints-") as root:
                pair["changed_keys" if candidate else "full_checkpoints"] = _measure(
                    Path(root) / "company_st.sqlite3", policy, candidate,
                )
        pairs.append(pair)
    return {"status": "passed", "summary": {"fixture": True, "stocks": 1024, "alternating_pairs": pairs,
        "scope": "isolated SQLite checkpoints and fixed supplier responses; no live download or full-system load"},
        "findings": []}
