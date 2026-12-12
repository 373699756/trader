from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from trader.web import CreateApp

ROOT = Path(__file__).resolve().parents[3]


def test_create_app_has_no_thread_or_filesystem_side_effects(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    app = CreateApp()
    assert list(tmp_path.iterdir()) == []
    assert app.test_client().get("/").status_code == 200
    assert app.test_client().get("/api/status").status_code == 503
    assert app.test_client().get("/api/v2/status").status_code == 404


def test_create_app_snapshots_template_and_static_release_before_serving_requests() -> None:
    app = CreateApp()

    assert app.static_folder is None
    assert app.jinja_env.cache
    assert app.test_client().get("/static/dashboard.js").status_code == 200


def test_dashboard_uses_only_packaged_assets_and_fixed_long_groups() -> None:
    client = CreateApp().test_client()
    page = client.get("/").get_data(as_text=True)
    dashboard = client.get("/static/dashboard.js").get_data(as_text=True)
    release_contract = client.get("/static/release_contract.js").get_data(as_text=True)
    groups = client.get("/static/long_groups.js").get_data(as_text=True)

    assert "?rev=" not in page
    assert 'id="long-panel-title">卡脖子行业<' in page
    assert 'id="datePickerButton"' in page
    assert 'id="dateCalendarGrid"' in page
    assert 'id="dateSelect"' not in page
    assert 'data-scope="future_growth"' in page
    assert 'data-scope="low_price_potential"' in page
    assert page.count("summary-item") == 4
    assert 'id="healthPanel"' not in page
    assert 'id="healthBadge"' in page
    assert 'id="errorDetailsButton"' in page
    assert 'id="observationDrawer"' in page
    assert "数据状态" in page
    assert 'id="inputQualityStatus"' in page
    assert 'id="inputQualityMeta"' in page
    assert 'id="inputQualityBlockers"' in page
    assert 'id="inputQualityDegradations"' in page
    assert 'id="inputQualityStages"' in page
    assert 'id="inputQualityStrategy"' in page
    assert 'id="inputQualityScoreTime"' in page
    assert 'id="quoteTime" class="visually-hidden"' not in page
    assert 'id="dataStatusTopScores"' not in page
    assert 'id="dataReadinessStatus"' not in page
    assert 'id="headerFreeze"' not in page
    assert 'id="snapshotState"' not in page
    assert 'id="quoteFreshness"' in page
    assert 'id="quoteCoverageStatus"' not in page
    assert 'id="quoteCoverageMeta"' not in page
    assert 'id="funnelStatus"' in page
    assert 'id="funnelScoreRange"' not in page
    runtime_start = page.index('class="runtime-strip"')
    assert runtime_start < page.index('id="inputQualityStrategy"') < page.index('id="runtimeStatus"')
    assert runtime_start < page.index('id="funnelMeta"') < page.index('id="runtimeStatus"')
    data_status_start = page.index('id="inputQualityPanel"')
    six_seat_start = page.index('id="sixSeatPanel"')
    model_budget_start = page.index('id="budgetStatus"')
    observation_start = page.index('id="observationDrawer"')
    assert data_status_start < page.index('id="inputQualityStatus"') < model_budget_start
    assert data_status_start < page.index('id="inputQualityMeta"') < model_budget_start
    assert six_seat_start < page.index('id="sixSeatStatus"') < model_budget_start
    assert six_seat_start < page.index('id="sixSeatMeta"') < model_budget_start
    assert 'id="sixSeatTitle">六席状态</span>' in page
    assert 'id="scoreRangePanel"' not in page
    assert 'id="scoreLeadersPanel"' not in page
    assert 'id="outcomeSummary"' in page
    assert model_budget_start < observation_start
    assert 'id="snapshotDate"' not in page
    assert 'id="snapshotStrategy"' not in page
    assert 'id="snapshotMeta"' not in page
    assert 'id="scoreTime"' not in page
    assert 'id="noticeText"' not in page
    assert 'id="publicationStatus"' in page
    assert 'id="publicationMeta"' in page
    assert 'id="topScoresStatus"' not in page
    assert "<title>策略</title>" in page
    assert 'aria-label="策略"' in page
    assert "<h1>策略</h1>" in page
    assert "A股策略看板" not in page
    assert 'data-strategy="tomorrow">明天</button>' in page
    assert 'data-strategy="d25">D25</button>' in page
    assert 'id="quoteSource">行情待确认</b>' in page
    assert 'data-strategy="long">长期</button>' in page
    assert "今早</button>" not in page
    assert "明日</button>" not in page
    assert "2-5日</button>" not in page
    assert "quote_status: quote.status" in dashboard
    assert "/api/freezes/" in dashboard
    assert "/api/v2/" not in dashboard
    assert "/api/recommendations/" not in dashboard
    assert "WEB_ASSET_REVISION" not in release_contract
    assert "卡脖子行业" in groups
    assert "高成长赛道" in groups
    assert "低价潜力股" in groups
    assert "staticFallbackPayload" in groups
    assert "longGroups.staticFallbackPayload" in dashboard
    assert "服务名单暂不可用，当前显示随包长期名单" in client.get("/static/dashboard_patches.js").get_data(as_text=True)
    assert client.get("/static/long_watchlist_data.js").status_code == 200
    assert client.get("/static/release_contract.js").status_code == 200
    assert client.get("/static/dashboard_stream.js").status_code == 200
    assert client.get("/static/render.js").status_code == 200
    assert client.get("/static/status_health.js").status_code == 200


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is required")
@pytest.mark.parametrize(
    "script", ("test_dashboard_state.js", "test_dashboard_stream_polling.js", "test_empty_recommendations.js")
)
def test_dashboard_state_contract(script: str) -> None:
    # This bounds the test process, including cold Node.js startup under parallel test load.
    result = subprocess.run(
        ["node", str(ROOT / "tests/web/js" / script)],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr or result.stdout
