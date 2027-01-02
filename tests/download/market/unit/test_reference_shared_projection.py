"""A holiday reference can be projected without fabricating a trading session or an ST clearance."""

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from scripts.download.market.reference_projection import StageReferenceProjection
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.prepared_reference import PreparedReference
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.download.infra.reference_shared_projection import (
    ReferenceManifestMetadata,
    ValidateReferenceProjection,
    ValidateReferenceProjectionRow,
)
from trader.infra.serialization.canonical import CanonicalJsonBytes
from trader.infra.serialization.shared_manifest import REFERENCE_FILES

_DAY = datetime(2027, 1, 1, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
_COMPLETED = _DAY + timedelta(seconds=30)
_SOURCE = "exchange_security_master"


def _publication(tmp_path):
    database = tmp_path / "company_st.sqlite3"
    shared = tmp_path / "shared"
    shared.mkdir()
    index = SQLiteReferenceIndex(database, sqlite_policy=SQLitePolicyFixture())
    start = date(2010, 2, 1)
    universe = (
        ListedSecurity("000001", "示例甲", "main", start, None, _SOURCE),
        ListedSecurity("000002", "*ST乙", "main", start, None, _SOURCE),
        ListedSecurity("300001", "示例丙", "chinext", start, _DAY.date(), _SOURCE),
        ListedSecurity("600001", "示例丁", "main", start, None, _SOURCE),
        ListedSecurity("688001", "示例戊", "star", date(2027, 1, 4), None, _SOURCE),
    )
    source = (
        HistoryStEvidence("000001", _DAY.date(), "unknown"),
        HistoryStEvidence("000002", _DAY.date(), "unknown"),
        HistoryStEvidence("300001", _DAY.date(), "clear"),
        HistoryStEvidence("600001", date(2021, 1, 1), "ever_st"),
        HistoryStEvidence("688001", _DAY.date(), "clear"),
    )
    days = (date(2026, 12, 31), date(2027, 1, 4), date(2027, 1, 5))
    reference = PreparedReference(universe, tuple(replace(row, checked_on=_DAY.date()) for row in source), _DAY, days)
    index.publish(reference, source, completion_clock=lambda: _COMPLETED)
    return index, reference, source, shared


def _files(shared):
    return {item.name: item.read_bytes() for item in (shared / "meta").iterdir()}


def _rows(contents):
    return [json.loads(row) for row in contents.splitlines()]


def test_completed_holiday_publication_keeps_source_st_dates_and_unknown_status(tmp_path):
    index, reference, source, shared = _publication(tmp_path)
    assert index.read_as_of(_COMPLETED) is None
    with pytest.raises(ValueError, match="observation_missing"):
        StageReferenceProjection(index.path, shared, cutoff=_DAY)
    assert not (shared / "meta").exists()
    before = index.path.read_bytes()
    staged = StageReferenceProjection(index.path, shared, cutoff=_COMPLETED)
    assert staged.changed == REFERENCE_FILES and before == index.path.read_bytes()
    files = _files(shared)
    assert set(files) == set(REFERENCE_FILES)
    for name, data in files.items():
        keys = [ValidateReferenceProjectionRow(name, row, cutoff=_COMPLETED) for row in _rows(data)]
        assert keys == sorted(set(keys))
    snapshot = ValidateReferenceProjection(files, cutoff=_COMPLETED)
    assert snapshot.observation.reference == reference and snapshot.source_evidence == source
    metadata = ReferenceManifestMetadata(snapshot)
    assert metadata["industry_included"] is False and metadata["next_check_at"] is None
    assert ValidateReferenceProjection(files, metadata, cutoff=_COMPLETED) == snapshot
    assert reference.open_dates == snapshot.observation.reference.open_dates
    assert _DAY.date() not in snapshot.observation.reference.open_dates
    st, securities = _rows(files["st.jsonl"]), _rows(files["securities.jsonl"])
    assert metadata["industry"] is None and snapshot.industry is None
    assert _rows(files["industry.jsonl"]) == [
        {"code": item["code"], "industry_id": None, "name": None, "effective_date": None,
         "reason": "reference_industry_unbound", "observation": None} for item in securities
    ]
    assert st[0]["status"] == "unknown" and not st[0]["current_st"]
    assert st[1]["status"] == "unknown" and st[1]["current_st"]
    assert st[3]["status"] == "ever_st" and st[3]["ever_st_checked_on"] == "2021-01-01"
    assert securities[2]["listing_status"] == "delisted" and securities[4]["listing_status"] == "not_listed"
    assert [s["code"] for s, evidence in zip(securities, st, strict=True)
            if s["listing_status"] == "listed" and not evidence["current_st"] and evidence["status"] != "ever_st"] == ["000001"]
    stamps = {item.name: item.stat().st_mtime_ns for item in (shared / "meta").iterdir()}
    assert not StageReferenceProjection(index.path, shared, cutoff=_COMPLETED).changed
    assert stamps == {item.name: item.stat().st_mtime_ns for item in (shared / "meta").iterdir()}
    later = _COMPLETED + timedelta(minutes=3)
    updated = (replace(source[0], status="clear"), *source[1:])
    second = replace(reference, checked_at=later, st_evidence=tuple(replace(row, checked_on=_DAY.date()) for row in updated))
    index.publish(second, updated, completion_clock=lambda: later)
    assert not StageReferenceProjection(index.path, shared, cutoff=_COMPLETED).changed
    assert StageReferenceProjection(index.path, shared, cutoff=later).changed == ("calendar.json", "st.jsonl")
    changed = _files(shared)
    assert changed["st.jsonl"].splitlines()[1:] == files["st.jsonl"].splitlines()[1:]
    assert changed["securities.jsonl"] == files["securities.jsonl"]


def test_snapshot_rejects_late_or_inconsistent_metadata_and_rewritten_qualifications(tmp_path):
    index, _, _, shared = _publication(tmp_path)
    StageReferenceProjection(index.path, shared, cutoff=_COMPLETED)
    files = _files(shared)
    metadata = json.loads(files["calendar.json"])["meta"]
    with pytest.raises(ValueError, match="after_cutoff"):
        ValidateReferenceProjection(files, cutoff=_DAY)
    with pytest.raises(ValueError):
        ValidateReferenceProjection(files, metadata | {"industry_included": True}, cutoff=_COMPLETED)
    for name, changes in (
        ("st.jsonl", {"status": "clear"}), ("st.jsonl", {"current_st": True}),
        ("st.jsonl", {"body": "not-exported"}), ("securities.jsonl", {"listing_status": "delisted"}),
        ("securities.jsonl", {"market": "SSE"}), ("securities.jsonl", {"name": "篡改名称"}),
        ("industry.jsonl", {"code": "000002"}), ("industry.jsonl", {"reason": "industry_records_empty"}),
        ("industry.jsonl", {"name": "未发布分类"}), ("industry.jsonl", {"extra": "invalid"}),
    ):
        rows = _rows(files[name])
        rows[0].update(changes)
        data = b"".join(CanonicalJsonBytes(row, ascii_only=False) + b"\n" for row in rows)
        with pytest.raises(ValueError):
            ValidateReferenceProjection(files | {name: data}, cutoff=_COMPLETED)
    for data in (files["st.jsonl"][:-1], b" " + files["st.jsonl"], files["st.jsonl"] * 2):
        with pytest.raises(ValueError):
            ValidateReferenceProjection(files | {"st.jsonl": data}, cutoff=_COMPLETED)
