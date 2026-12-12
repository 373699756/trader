"""ST qualification stops reference I/O and all dependent download work early."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader.download.application.prepare_reference import (
    IndustryDatabaseIncompatibleError,
    IndustryPublicationExpiredError,
    PrepareReference,
    ReferencePreparationDependencies,
    ReferencePreparationSources,
    ReferenceStEvidenceChangedError,
)
from trader.download.application.sync_data import SyncData
from trader.download.application.progress_message import ProgressLevel
from tests.helpers.download.company_round import CompanySyncRoundFixture
from trader.download.domain.history_maintenance import HistoryMaintenanceStatus
from trader.download.infra.reference_index import SQLiteReferenceIndex

_NOW = datetime(2026, 11, 4, 12, tzinfo=ZoneInfo("Asia/Shanghai"))
_SOURCES = ReferencePreparationSources("fixture-ST", "fixture-calendar", "fixture-industry")


@pytest.mark.parametrize("reused", (False, True))
def test_calendar_detail_retains_explicit_provider_on_fetch_and_cache_reuse(tmp_path, reused):
    reference = PreparedFixture(_NOW)
    index = SQLiteReferenceIndex(tmp_path / "reference.sqlite3", sqlite_policy=SQLitePolicyFixture())
    events, calls = [], []
    if reused:
        index.publish(reference, reference.st_evidence)

    def fetch():
        calls.append(True)
        return reference.open_dates

    assert index.calendar(_NOW.date(), fetch=fetch, progress=events.append, source="新浪/Akshare") == reference.open_dates
    assert events and all(event.sources == ("新浪/Akshare",) for event in events)
    assert bool(calls) is not reused
    assert events[-1].status == ("reused" if reused else "complete")


def test_incompatible_industry_reports_its_exact_download_scope_without_stopping_price_preparation():
    previous = PreparedFixture(_NOW)
    reports, published = [], []

    def incompatible(*_args):
        raise IndustryDatabaseIncompatibleError("industry_database_incompatible")

    def publish(reference, evidence):
        published.append(reference)
        return reference

    result = PrepareReference(previous.official_universe, _NOW, ReferencePreparationDependencies(
        lambda *_args: previous.st_evidence, lambda: previous.open_dates, incompatible,
        publish, lambda: False,
        _SOURCES,
    ), report=reports.append)
    text = str(reports)
    assert "metadata/industry.sqlite3" in text
    assert "移至备份" in text and "其他资料同步继续" in text
    assert result.industry_version is None and published == [result]


@dataclass(frozen=True)
class _Industry:
    data_version: str = "fixture-industry"
    received_at: datetime = _NOW


@pytest.mark.parametrize("cached_industry", (None, "industry"))
def test_repeated_reference_content_preserves_each_effective_time(tmp_path, cached_industry):
    index = SQLiteReferenceIndex(tmp_path / "company_st.sqlite3", sqlite_policy=SQLitePolicyFixture())
    seed = PreparedFixture(_NOW, open_dates=(_NOW.date(),))
    history = []
    for hour, version in ((9, None), (11, "industry"), (14, cached_industry), (15, cached_industry)):
        at = _NOW.replace(hour=hour)
        rows = (_Industry(version, _NOW.replace(hour=11)),) if version else ()
        result = PrepareReference(seed.official_universe, at, ReferencePreparationDependencies(
            lambda *_args: seed.st_evidence, lambda: seed.open_dates,
            lambda *_args: rows, lambda ref, evidence: index.publish(ref, evidence, completion_clock=lambda: at),
            lambda: False, _SOURCES,
        ))
        assert result == index.read() and result.industry_version == version
        history.append((at, result))
    final = history[1][1] if cached_industry else history[0][1]
    assert final == history[2][1] == history[3][1]
    assert history[1][1] != history[0][1]
    for at, expected in history:
        observation = index.read_as_of(at)
        assert observation.completed_at == at and observation.reference == expected
        assert index.read(expected.identity) == expected
    for late_at in (history[-2][0], history[-1][0]):
        with pytest.raises(ValueError, match="reference_observation_time_conflict"):
            index.publish(history[0 if cached_industry else 1][1], seed.st_evidence, completion_clock=lambda: late_at)
    assert index.read() == history[-1][1]
    assert index.read_as_of(history[-1][0]).reference == history[-1][1]


@pytest.mark.parametrize("second_conflict", (False, True))
def test_concurrent_st_checkpoint_requalifies_industry_and_bounds_publication_retries(tmp_path, second_conflict):
    index = SQLiteReferenceIndex(tmp_path / "company_st.sqlite3", sqlite_policy=SQLitePolicyFixture())
    stock = PreparedFixture(_NOW).official_universe[0]
    initial = PreparedFixture(
        _NOW.replace(hour=9), (stock, replace(stock, code="600002"), replace(stock, code="600003")),
        open_dates=(_NOW.date(),),
    )
    first, second, third = initial.st_evidence
    initial = replace(initial, st_evidence=(first, second, replace(third, status="unknown")))
    index.merge_st(initial.st_evidence)
    index.publish(initial, initial.st_evidence, completion_clock=lambda: initial.checked_at)
    competing = replace(initial, checked_at=_NOW, industry_version="competing",
                        st_evidence=(replace(first, status="ever_st"), *initial.st_evidence[1:]))
    cohorts, calendars = [], []

    def industries(_at, eligible, _dates):
        nonlocal competing
        cohorts.append(tuple(item.code for item in eligible))
        if len(cohorts) == 1:
            index.merge_st(competing.st_evidence, initial.st_evidence)
            index.publish(competing, competing.st_evidence, completion_clock=lambda: _NOW)
            # The stale candidate already exists as the 09:00 publication.
            return ()
        if second_conflict:
            changed = (competing.st_evidence[0], replace(second, status="ever_st"), competing.st_evidence[2])
            index.merge_st(changed, competing.st_evidence)
            competing = replace(competing, st_evidence=changed, checked_at=_NOW + timedelta(minutes=1))
            index.publish(competing, changed, completion_clock=lambda: competing.checked_at)
        return tuple(_Industry("retry", _NOW) for _ in eligible)

    def calendar():
        calendars.append(True)
        return initial.open_dates

    completed = _NOW + timedelta(minutes=2)
    dependencies = ReferencePreparationDependencies(
        lambda *_args: initial.st_evidence, calendar, industries,
        lambda ref, evidence: index.publish(ref, evidence, completion_clock=lambda: completed), lambda: False, _SOURCES,
    )
    if second_conflict:
        with pytest.raises(ReferenceStEvidenceChangedError):
            PrepareReference(initial.official_universe, _NOW, dependencies)
        assert index.read() == competing
    else:
        result = PrepareReference(initial.official_universe, _NOW, dependencies)
        assert index.read() == result and result.industry_version == "retry"
        assert result.st_evidence == competing.st_evidence
        assert tuple(item.code for item in result.eligible_universe) == ("600002", "600003")
    assert cohorts == [("600001", "600002", "600003"), ("600002", "600003")]
    assert calendars == [True]
    assert index.read(initial.identity) == initial
    assert index.read_as_of(initial.checked_at).reference == initial
    assert index.read_as_of(completed).reference == index.read()
    assert index.read_st() == competing.st_evidence


def test_later_st_writer_excludes_stock_after_clear_reference_completed(tmp_path):
    path = tmp_path / "company_st.sqlite3"
    first = SQLiteReferenceIndex(path, sqlite_policy=SQLitePolicyFixture())
    second = SQLiteReferenceIndex(path, sqlite_policy=SQLitePolicyFixture())
    stock = PreparedFixture(_NOW).official_universe[0]
    seed = PreparedFixture(_NOW, (stock, replace(stock, code="600002")), open_dates=(_NOW.date(),))
    first.merge_st(seed.st_evidence)
    baseline = second.read_st()
    first.publish(seed, seed.st_evidence, completion_clock=lambda: _NOW)
    completed = _NOW + timedelta(minutes=1)
    changed = second.merge_st((replace(baseline[0], status="ever_st"),), baseline)
    updated = PrepareReference(seed.official_universe, completed, ReferencePreparationDependencies(
        lambda *_args: changed, lambda: seed.open_dates, lambda *_args: (),
        lambda ref, evidence: second.publish(ref, evidence, completion_clock=lambda: completed), lambda: False, _SOURCES,
    ))
    assert first.read_as_of(_NOW).reference == seed
    assert updated.eligible_universe == (seed.official_universe[1],)
    assert first.read() == first.read_as_of(completed).reference == updated


@pytest.mark.parametrize("target", ("all", "history", "company"))
@pytest.mark.parametrize("population", ("ever_st", "current_st"))
def test_no_eligible_stock_stops_before_calendar_industry_publication_and_downloads(tmp_path, target, population):
    index = SQLiteReferenceIndex(tmp_path / "company_st.sqlite3", sqlite_policy=SQLitePolicyFixture())
    previous = PreparedFixture(_NOW - timedelta(days=1))
    index.publish(previous, previous.st_evidence)
    before = index.path.read_bytes()
    current = PreparedFixture(_NOW)
    universe = current.official_universe
    evidence = current.st_evidence
    if population == "current_st":
        universe = (replace(universe[0], name="*ST测试"),)
    else:
        evidence = (replace(evidence[0], status=population),)
    calls = []

    def st_evidence(securities, day):
        calls.append("st")
        assert securities == universe and day == _NOW.date()
        return evidence

    def forbidden(*_args):
        pytest.fail("ST-excluded population reached downstream work")

    dependencies = ReferencePreparationDependencies(
        st_evidence,
        forbidden,
        forbidden,
        forbidden,
        lambda: False,
        _SOURCES,
    )
    result = SyncData(
        lambda: PrepareReference(universe, _NOW, dependencies),
        forbidden,
        forbidden,
        lambda: False,
    ).execute(target)

    assert result.tasks == () and result.exit_code == 1
    assert result.failure == "preparation_ValueError"
    assert calls == ["st"]
    assert index.read() == previous and index.path.read_bytes() == before


def test_mixed_population_uses_one_st_cut_and_keeps_original_supplier_check_dates():
    first = PreparedFixture(_NOW).official_universe[0]
    universe = tuple(replace(first, code=f"60000{number}") for number in range(1, 6))
    universe = (*universe[:3], replace(universe[3], name="ＳＴ测试"), universe[4])
    old_day = (_NOW - timedelta(days=10)).date()
    source = tuple(
        replace(PreparedFixture(_NOW).st_evidence[0], code=item.code, status=status, checked_on=old_day)
        for item, status in zip(universe, ("clear", "ever_st", "unknown", "clear", "clear"), strict=True)
    )
    calls, published, received = [], [], []
    dates = PreparedFixture(_NOW).open_dates

    def st_evidence(securities, day):
        calls.append("st")
        return tuple(reversed(source))

    def calendar():
        calls.append("calendar")
        return dates

    def industry(at, eligible, open_dates):
        calls.append("industry")
        assert tuple(item.code for item in eligible) == ("600001", "600003", "600005")
        assert open_dates == dates
        return (_Industry(),)

    def publish(reference, original):
        calls.append("publish")
        published.append((reference, original))
        return reference

    def record(reference):
        received.append(reference)
        assert tuple(item.code for item in reference.eligible_universe) == ("600001", "600003", "600005")

    def history(reference):
        record(reference)
        return HistoryMaintenanceStatus(
            "completed",
            None,
            Path("history"),
            "tencent",
            None,
            "a" * 64,
            _NOW.date(),
            _NOW.date(),
        )

    def company(reference):
        record(reference)
        return CompanySyncRoundFixture(_NOW, tuple(item.code for item in reference.official_universe))

    dependencies = ReferencePreparationDependencies(
        st_evidence,
        calendar,
        industry,
        publish,
        lambda: False,
        _SOURCES,
    )
    result = SyncData(
        lambda: PrepareReference(tuple(reversed(universe)), _NOW, dependencies),
        history,
        company,
        lambda: False,
    ).execute("all")

    assert result.exit_code == 0 and len(received) == 2
    assert calls == ["st", "calendar", "industry", "publish"]
    reference, original = published[0]
    assert all(item is reference for item in received)
    assert reference.official_universe == universe
    assert reference.industry_version == "fixture-industry"
    assert reference.st_evidence == tuple(replace(item, checked_on=_NOW.date()) for item in source)
    expected = replace(
        PreparedFixture(_NOW, universe, industry_version="fixture-industry"), st_evidence=reference.st_evidence
    )
    assert reference == expected
    assert original == tuple(reversed(source))


def test_unknown_only_population_still_prepares_download_reference_without_changing_evidence():
    previous = PreparedFixture(_NOW)
    evidence = (replace(previous.st_evidence[0], status="unknown"),)
    calls = []

    def industry(_at, population, _dates):
        assert population == previous.official_universe
        calls.append("industry")
        return ()

    def publish(reference, original):
        calls.append((reference.st_evidence, original))
        return reference

    reference = PrepareReference(previous.official_universe, _NOW, ReferencePreparationDependencies(
        lambda *_args: evidence, lambda: previous.open_dates, industry,
        publish, lambda: False, _SOURCES,
    ))
    assert reference.eligible_universe == previous.official_universe
    assert reference.st_evidence == evidence
    assert calls == ["industry", (evidence, evidence)]


@pytest.mark.parametrize("invalid", ("missing", "duplicate", "foreign"))
def test_incomplete_st_cut_stops_before_other_reference_io(invalid):
    reference = PreparedFixture(_NOW)
    evidence = reference.st_evidence
    if invalid == "missing":
        evidence = ()
    elif invalid == "duplicate":
        evidence = (*evidence, evidence[0])
    else:
        evidence = (replace(evidence[0], code="600002"),)

    def forbidden(*_args):
        pytest.fail("invalid ST evidence reached reference I/O")

    dependencies = ReferencePreparationDependencies(
        lambda *_args: evidence,
        forbidden,
        forbidden,
        forbidden,
        lambda: False,
        _SOURCES,
    )
    with pytest.raises(ValueError, match="prepared_reference_incomplete"):
        PrepareReference(reference.official_universe, _NOW, dependencies)


@pytest.mark.parametrize("stage", ("st", "calendar"))
def test_cancellation_between_reference_steps_stops_further_io(stage):
    reference = PreparedFixture(_NOW)
    cancelled = False

    def st_evidence(*_args):
        nonlocal cancelled
        cancelled = stage == "st"
        return reference.st_evidence

    def calendar():
        nonlocal cancelled
        cancelled = True
        return reference.open_dates

    def forbidden(*_args):
        pytest.fail("cancelled preparation reached further I/O")

    dependencies = ReferencePreparationDependencies(
        st_evidence,
        calendar,
        forbidden,
        forbidden,
        lambda: cancelled,
        _SOURCES,
    )
    with pytest.raises(RuntimeError, match="reference_preparation_cancelled"):
        PrepareReference(reference.official_universe, _NOW, dependencies)


@pytest.mark.parametrize("industry_status", ("available", "empty", "failed", "expired"))
def test_industry_progress_explains_degradation_and_still_enters_history_update(industry_status):
    expected = PreparedFixture(_NOW)
    messages, published, downloaded = [], [], []

    def industry(_at, eligible, open_dates):
        assert messages[-1].task.label == "当前行业"
        assert eligible == expected.eligible_universe and open_dates == expected.open_dates
        assert "开始准备" in messages[-1].fields[0].text
        if industry_status == "failed":
            raise RuntimeError("private supplier payload must not appear in progress")
        if industry_status == "expired":
            raise IndustryPublicationExpiredError()
        return (_Industry(),) if industry_status == "available" else ()

    def publish(reference, evidence):
        published.append(reference)
        return reference

    dependencies = ReferencePreparationDependencies(
        lambda *_args: expected.st_evidence,
        lambda: expected.open_dates,
        industry,
        publish,
        lambda: False,
        _SOURCES,
    )

    def forbidden(_reference):
        pytest.fail("sync history must not run company")

    def history(reference):
        assert published == [reference]
        assert messages[-1].task.label == "参考发布"
        assert messages[-1].state == "完成"
        downloaded.append(reference)
        return HistoryMaintenanceStatus("completed", None, Path("history"), "tencent", None, "a" * 64, _NOW.date(), _NOW.date(), 0)

    result = SyncData(
        lambda: PrepareReference(expected.official_universe, _NOW, dependencies, report=messages.append),
        history,
        forbidden,
        lambda: False,
    ).execute("history")

    assert result.exit_code == 0 and len(downloaded) == 1
    industry_message = next(message.fields[0] for message in messages if message.task.label == "当前行业" and message.state in {"完成", "失败"})
    assert industry_message.level == (
        ProgressLevel.SUCCESS if industry_status == "available" else ProgressLevel.WARNING
    )
    if industry_status != "available":
        assert "继续资料同步" in industry_message.text
        assert published[0].industry_version is None
    if industry_status == "expired":
        assert "已到期" in industry_message.text and "本次不绑定行业" in industry_message.text
    assert "private supplier payload" not in str(messages)


def test_reference_completion_cut_preserves_the_actual_industry_received_time():
    expected = PreparedFixture(_NOW)
    received = _NOW + timedelta(seconds=8)
    dependencies = ReferencePreparationDependencies(
        lambda *_args: expected.st_evidence,
        lambda: expected.open_dates,
        lambda *_args: (_Industry(received_at=received),),
        lambda reference, _evidence: reference,
        lambda: False,
        _SOURCES,
    )
    result = PrepareReference(expected.official_universe, _NOW, dependencies)
    assert result.checked_at == received
    assert result.st_evidence == expected.st_evidence


def test_reference_across_midnight_allows_sync_without_binding_late_industry_or_same_day_proof(tmp_path):
    start = _NOW.replace(hour=23, minute=59)
    completed = start + timedelta(minutes=2)
    expected = PreparedFixture(start)
    index = SQLiteReferenceIndex(tmp_path / "company_st.sqlite3", sqlite_policy=SQLitePolicyFixture())
    dependencies = ReferencePreparationDependencies(
        lambda *_args: expected.st_evidence, lambda: expected.open_dates,
        lambda *_args: (_Industry(received_at=completed),),
        lambda reference, evidence: index.publish(reference, evidence, completion_clock=lambda: completed),
        lambda: False, _SOURCES,
    )
    reference = PrepareReference(expected.official_universe, start, dependencies)
    assert index.read() == reference and reference.checked_at == start
    assert reference.industry_version is None and reference.eligible_universe == expected.eligible_universe
    assert index.read_as_of(start) is None and index.read_as_of(completed) is None

    current = PreparedFixture(completed, open_dates=(completed.date(),))
    index.publish(current, current.st_evidence, completion_clock=lambda: completed)
    with pytest.raises(ValueError, match="reference_observation_time_conflict"):
        index.publish(reference, reference.st_evidence, completion_clock=lambda: completed + timedelta(minutes=1))
    assert index.read() == index.read_as_of(completed).reference == current


def test_partial_industry_preparation_reports_coverage_and_missing_count():
    first = PreparedFixture(_NOW).official_universe[0]
    expected = PreparedFixture(_NOW, (first, replace(first, code="600002")))
    messages = []
    dependencies = ReferencePreparationDependencies(
        lambda *_args: expected.st_evidence,
        lambda: expected.open_dates,
        lambda *_args: (_Industry(),),
        lambda reference, _evidence: reference,
        lambda: False,
        _SOURCES,
    )
    PrepareReference(expected.official_universe, _NOW, dependencies, report=messages.append)
    industry_message = next(message for message in messages if message.task.label == "当前行业" and message.state == "完成")
    assert industry_message.fields[0].level is ProgressLevel.WARNING
    assert "1/2 股，缺分类 1 股" in industry_message.fields[0].text


def test_reference_logs_use_injected_sources_and_keep_publication_local():
    expected = PreparedFixture(_NOW)
    messages = []
    dependencies = ReferencePreparationDependencies(
        lambda *_args: expected.st_evidence,
        lambda: expected.open_dates,
        lambda *_args: (_Industry(),),
        lambda reference, _evidence: reference,
        lambda: False,
        _SOURCES,
    )
    PrepareReference(expected.official_universe, _NOW, dependencies, report=messages.append)

    for message in messages:
        expected_source = {"ST资格": _SOURCES.st, "交易日历": _SOURCES.calendar, "当前行业": _SOURCES.industry, "参考发布": "本地"}[message.task.label]
        assert message.fields[-1].text == f"来源 {expected_source}"
    assert "Tencent" not in str(messages) and "BaoStock" not in str(messages)


@pytest.mark.parametrize("sources", (("", "calendar", "industry"), ("st", " ", "industry"), ("st", "calendar", "")))
def test_reference_source_labels_cannot_be_missing(sources):
    with pytest.raises(ValueError, match="reference_preparation_source_invalid"):
        ReferencePreparationSources(*sources)
