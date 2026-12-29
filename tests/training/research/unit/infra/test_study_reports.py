"""Bounded and immutable external study summaries."""

from pathlib import Path

import pytest

from trader.infra.process_lock import ProcessLock, ProcessLockError
from trader.infra.serialization.canonical import CanonicalJsonBytes
from trader.training.infra.research import selection_reports
from trader.training.infra.research.selection_reports import (
    PublishSelectionReport,
    PublishStudyReport,
    SelectionReportConflictError,
    StudyReportBudgetExceededError,
)


def test_exact_directory_budget_allows_replays_but_no_new_files(tmp_path: Path) -> None:
    first = tmp_path / "a.json"
    second = tmp_path / "b"
    payload: dict[str, object] = {"group": "对照"}
    expected = CanonicalJsonBytes(payload)
    maximum = len(expected) * 2
    PublishStudyReport(first, payload, maximum_bytes=maximum)
    PublishStudyReport(second, payload, maximum_bytes=maximum)
    assert first.read_bytes() == second.read_bytes() == expected
    PublishStudyReport(first, payload, maximum_bytes=1)
    with pytest.raises(SelectionReportConflictError):
        PublishStudyReport(first, {"group": "更改"}, maximum_bytes=maximum)
    with pytest.raises(StudyReportBudgetExceededError, match="study_report_budget_exceeded"):
        PublishStudyReport(tmp_path / "more.json", {}, maximum_bytes=maximum)
    assert first.read_bytes() == expected and not (tmp_path / "more.json").exists()


def test_new_file_is_refused_before_publication_when_a_size_or_scan_limit_is_exceeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = tmp_path / "external" / "results.json"
    with pytest.raises(StudyReportBudgetExceededError):
        PublishStudyReport(report, {}, maximum_bytes=1)
    assert not report.parent.exists()
    report.parent.mkdir()
    (report.parent / "other").write_bytes(b"x")
    monkeypatch.setattr(selection_reports, "_MAX_DIRECTORY_ENTRIES", 1)
    with pytest.raises(StudyReportBudgetExceededError, match="directory_scan_limit"):
        PublishStudyReport(report, {})
    assert not report.exists()


def test_directory_lock_covers_distinct_destination_names(tmp_path: Path) -> None:
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    PublishStudyReport(first, {})
    with ProcessLock(tmp_path / ".study-reports.lock"):
        PublishStudyReport(first, {})
        with pytest.raises(ProcessLockError):
            PublishStudyReport(second, {})
    assert not second.exists()
    PublishStudyReport(second, {})
    assert first.read_bytes() == second.read_bytes()


def test_reserved_lock_cannot_collide_with_output_or_an_unrelated_file(tmp_path: Path) -> None:
    lock = tmp_path / ".study-reports.lock"
    with pytest.raises(ValueError, match="study_report_path_invalid"):
        PublishStudyReport(lock, {})
    lock.write_bytes(b"unrelated")
    with pytest.raises(ValueError, match="study_report_lock_invalid"):
        PublishStudyReport(tmp_path / "study.json", {})
    assert lock.read_bytes() == b"unrelated"


def test_non_study_publication_keeps_single_file_behavior(tmp_path: Path) -> None:
    path = tmp_path / "selection.json"
    PublishSelectionReport(path, {})
    PublishSelectionReport(path, {})
    with pytest.raises(SelectionReportConflictError):
        PublishSelectionReport(path, {"conflicting": True})
    assert tuple(tmp_path.iterdir()) == (path,)
