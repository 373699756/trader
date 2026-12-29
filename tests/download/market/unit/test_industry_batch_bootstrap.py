"""Reference composition selects the user-authorized HDD original-response batch."""

import json
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader import bootstrap
from trader.download.application.sync_data import SyncTarget
from trader.download.domain.security_master import ListedSecurity
from trader.download.entrypoints.reference_preparation_progress import ReferencePreparationProgress
from trader.download.infra.current_industry_publication import CurrentIndustryPublication
from trader.download.infra.download_settings import LoadIndustryRefreshSchedule
from trader.infra.disk_types import DiskKind, DiskMedium, DiskProfile
from trader.infra.http_contracts import HttpRequest, HttpResponse
from trader.infra.http_transport import RequestsHttpTransport
from trader.infra.market_data.observations import SourceObservation
from trader.infra.settings import LoadRuntimeSettings
from trader.infra.settings.data_paths import DataPaths
from trader.infra.settings.parser import ConfigurationError


@pytest.mark.parametrize("day", (1, 15, 28, 0, 29, True, "1"))
def test_industry_schedule_uses_its_own_config(tmp_path: Path, day: object) -> None:
    document = {"monthly_refresh_day": day}
    (tmp_path / "config").mkdir()
    (tmp_path / "config/industry.json").write_text(json.dumps(document), encoding="utf-8")
    if type(day) is int and 1 <= day <= 28:
        schedule = LoadIndustryRefreshSchedule(tmp_path)
        assert schedule.monthly_refresh_day == day
    else:
        with pytest.raises(ConfigurationError):
            LoadIndustryRefreshSchedule(tmp_path)


@pytest.mark.parametrize(
    "detected,configured,expected",
    (("hdd", None, 64), ("ssd", None, 1), ("unknown", None, 1),
     ("unknown", "hdd", 64), ("hdd", "ssd", 1)),
)
def test_reference_uses_hdd_batch_and_preserves_population_and_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    detected: DiskKind, configured: DiskMedium | None, expected: int,
) -> None:
    now = datetime(2026, 11, 7, 12, tzinfo=ZoneInfo("Asia/Shanghai"))
    reference = PreparedFixture(now, open_dates=(date(2026, 11, 6), now.date()))
    batches: list[int] = []

    def reject_request(_request: HttpRequest) -> HttpResponse:
        raise AssertionError("reference composition must not request a supplier in this fixture")

    def industry(
        self: CurrentIndustryPublication, at: datetime,
        universe: tuple[ListedSecurity, ...], calendar: tuple[date, ...],
    ) -> tuple[SourceObservation, ...]:
        assert at == now and universe == reference.eligible_universe and calendar == reference.open_dates
        batches.append(self.source_batch_rows)
        return ()

    def automatic_profile(_path: Path, _device: int) -> DiskProfile:
        return DiskProfile(detected, "fixture", "automatic", "unit_test_fixture")

    monkeypatch.setattr(bootstrap, "LoadCurrentAShareUniverse", lambda *_args, **_kwargs: reference.official_universe)
    monkeypatch.setattr("trader.infra.disk_probe._probe_device", automatic_profile)
    monkeypatch.setattr(bootstrap, "_utc_now", lambda: now)
    index = bootstrap.SQLiteReferenceIndex(tmp_path / "company_st.sqlite3", sqlite_policy=SQLitePolicyFixture())
    index.merge_st(reference.st_evidence)
    monkeypatch.setattr(bootstrap, "FetchAkshareCalendar", lambda *_args, **_kwargs: reference.open_dates)
    monkeypatch.setattr(bootstrap, "OpenExternalHttp", lambda **kwargs: RequestsHttpTransport(**kwargs, execute_request=reject_request))
    monkeypatch.setattr(CurrentIndustryPublication, "fetch", industry)

    messages = []
    result = bootstrap._prepare_reference(
        tmp_path, now, ReferencePreparationProgress(messages.append), cancel_requested=lambda: False, shutdown_timeout_seconds=5,
        sqlite_policy=SQLitePolicyFixture(), disk_medium=configured,
    )

    assert batches == [expected]
    assert any(message.task.label == "新浪/Akshare交易日历" and message.finished for message in messages)
    summaries = [message for message in messages if message.task.key == "ST资格" and message.finished]
    assert len(summaries) == 1 and any("来源 本地缓存" in field.text for field in summaries[0].fields)
    assert result.eligible_universe == reference.eligible_universe
    assert index.read() == result


@pytest.mark.parametrize("target", ("all", "history", "company"))
def test_normal_sync_passes_the_configured_medium_to_shared_reference_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: SyncTarget,
) -> None:
    class ReferenceReached(Exception):
        pass

    root = Path(__file__).resolve().parents[4]
    assert LoadIndustryRefreshSchedule(root).monthly_refresh_day == 1
    runtime = replace(LoadRuntimeSettings(root / "config/runtime.json"), disk_medium="hdd", data_paths=DataPaths(tmp_path))

    def prepare(*_args: object, disk_medium: DiskMedium | None = None, **_kwargs: object) -> None:
        assert disk_medium == "hdd"
        assert _kwargs["industry_refresh"] == LoadIndustryRefreshSchedule(root)
        raise ReferenceReached

    monkeypatch.setattr(bootstrap, "LoadRuntimeSettings", lambda _path: runtime)
    monkeypatch.setattr(bootstrap, "_prepare_reference", prepare)
    with pytest.raises(ReferenceReached):
        bootstrap.ExecuteSync(runtime.config_path, target)
