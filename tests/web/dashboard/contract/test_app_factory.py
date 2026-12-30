from __future__ import annotations

from trader.web import CreateApp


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
    assert 'id="date-picker-button"' in page
    assert 'id="date-calendar-grid"' in page
    assert 'id="dateSelect"' not in page
    assert 'data-scope="future_growth"' in page
    assert 'data-scope="low_price_potential"' in page
    summary, research = page.split('id="research-summary"', 1)
    assert summary.count("summary-item") == 4
    assert research.split("</section>", 1)[0].count("summary-item") == 3
    assert 'id="research-results"' in page
    assert client.get("/static/research_boards.js").status_code == 200
    assert client.get("/static/research_boards.css").status_code == 200
    assert 'id="healthPanel"' not in page
    assert 'id="health-badge"' in page
    assert 'id="error-details-button"' in page
    assert 'id="observation-drawer"' in page
    assert "数据状态" in page
    assert 'id="input-quality-status"' in page
    assert 'id="input-quality-meta"' in page
    assert 'id="input-quality-blockers"' in page
    assert 'id="input-quality-degradations"' in page
    assert 'id="input-quality-stages"' in page
    assert 'id="input-quality-strategy"' in page
    assert 'id="input-quality-score-time"' in page
    assert 'id="quote-time" class="visually-hidden"' not in page
    assert 'id="dataStatusTopScores"' not in page
    assert 'id="dataReadinessStatus"' not in page
    assert 'id="headerFreeze"' not in page
    assert 'id="snapshotState"' not in page
    assert 'id="quote-freshness"' in page
    assert 'id="quoteCoverageStatus"' not in page
    assert 'id="quoteCoverageMeta"' not in page
    assert 'id="funnel-status"' in page
    assert 'id="funnelScoreRange"' not in page
    runtime_start = page.index('class="runtime-strip"')
    assert runtime_start < page.index('id="input-quality-strategy"') < page.index('id="runtime-status"')
    assert runtime_start < page.index('id="funnel-meta"') < page.index('id="runtime-status"')
    data_status_start = page.index('id="input-quality-panel"')
    six_seat_start = page.index('id="six-seat-panel"')
    model_budget_start = page.index('id="budget-status"')
    observation_start = page.index('id="observation-drawer"')
    assert data_status_start < page.index('id="input-quality-status"') < model_budget_start
    assert data_status_start < page.index('id="input-quality-meta"') < model_budget_start
    assert six_seat_start < page.index('id="six-seat-status"') < model_budget_start
    assert six_seat_start < page.index('id="six-seat-meta"') < model_budget_start
    assert 'id="six-seat-title">六席状态</span>' in page
    assert 'id="scoreRangePanel"' not in page
    assert 'id="scoreLeadersPanel"' not in page
    assert 'id="outcome-summary"' not in page
    assert model_budget_start < observation_start
    assert 'id="snapshotDate"' not in page
    assert 'id="snapshotStrategy"' not in page
    assert 'id="snapshotMeta"' not in page
    assert 'id="scoreTime"' not in page
    assert 'id="noticeText"' not in page
    assert 'id="publication-status"' in page
    assert 'id="publication-meta"' in page
    assert 'id="topScoresStatus"' not in page
    assert "<title>策略</title>" in page
    assert 'aria-label="策略"' in page
    assert "<h1>策略</h1>" in page
    assert "A股策略看板" not in page
    assert 'data-strategy="tomorrow">明天</button>' in page
    assert 'data-strategy="d25">D25</button>' in page
    assert 'id="quote-source">行情待确认</b>' in page
    assert 'data-strategy="long">长期</button>' in page
    assert "今早</button>" not in page
    assert "明日</button>" not in page
    assert "2-5日</button>" not in page
    assert page.index("freeze_payload.js") < page.index("dashboard.js")
    assert "quote_status: quote.status" in client.get("/static/freeze_payload.js").get_data(as_text=True)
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
