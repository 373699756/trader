from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]


def test_dashboard_keeps_the_fixed_long_watchlist_tabs() -> None:
    template = (ROOT / "src/trader/web/templates/index.html").read_text(encoding="utf-8")
    groups = (ROOT / "src/trader/web/static/long_groups.js").read_text(encoding="utf-8")
    dashboard = (ROOT / "src/trader/web/static/dashboard.js").read_text(encoding="utf-8")

    assert 'id="long-scope-tabs"' in template
    assert 'data-scope="chokepoint"' in template
    assert 'data-scope="future_growth"' in template
    assert 'data-scope="low_price_potential"' in template
    assert '"卡脖子行业"' in groups
    assert '"高成长赛道"' in groups
    assert '"低价潜力股"' in groups
    assert "/api/freezes/" in dashboard
    assert "/api/v2/" not in dashboard
    assert "/api/recommendations/" not in dashboard


def test_dashboard_keeps_six_seats_without_retired_score_panels() -> None:
    template = (ROOT / "src/trader/web/templates/index.html").read_text(encoding="utf-8")
    dashboard_css = (ROOT / "src/trader/web/static/dashboard_base.css").read_text(encoding="utf-8")

    assert "统一评分最高" not in template
    assert 'id="six-seat-status"' in template
    assert 'id="six-seat-meta"' in template
    assert 'id="scoreRangePanel"' not in template
    assert 'id="scoreLeadersPanel"' not in template
    assert 'id="outcome-summary"' not in template
    assert "box-shadow: inset 3px 0 0 var(--blue)" not in dashboard_css
