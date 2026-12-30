from __future__ import annotations

import re
from html import escape
from pathlib import Path

import pytest

from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.shared.document import ReadDocumentHtml, ReadDocumentTables, ReadDocumentText
from tests.helpers.shared.python_source import ReadSourceText
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS
from trader.training.infra.research.h1_point_in_time_snapshot import SQLiteH1PointInTimeSnapshot
from trader.training.infra.research.historical_screening_snapshot import SQLiteHistoricalScreeningSnapshot

ROOT = Path(__file__).resolve().parents[4]


def test_authoritative_design_requires_one_final_product_chain_without_runtime_compatibility() -> None:
    design = ReadDocumentText("b")
    readme = ReadSourceText(ROOT / "README.md")
    assert "源码只在src/trader" in readme
    assert "| 服务锁、日志和临时产物 | runtime_dir，默认.runtime/trader/ |" in readme
    assert "回退必须切换完整旧 release 及匹配数据副本" in ReadSourceText(ROOT / "AGENTS.md")

    for statement in (
        "bootstrap 唯一组合根",
        "当前链不试读或升级旧格式",
        "历史冻结和研究仅按原字节与原摘要只读投影",
        "DeepSeek的168上限并发、预留后崩溃、跨日迟到和状态丢失继续保留为隔离回归合同",
        "公司库读取失败时打印错误，服务和只读Web继续启动",
        "缺匹配工件的策略头显示未就绪",
        "V5缺依赖或工件关闭其新决策准入，保留只读Web及合法旧投影",
    ):
        assert statement in design
    routes = {row[0] for table in ReadDocumentTables("b") if table[0][0] == "当前接口" for row in table[1:]}
    assert {
        "/api/freezes/<strategy>/current",
        "/api/freezes/<strategy>/history?date=YYYY-MM-DD",
        "/api/freezes/<strategy>/dates?year=YYYY&month=MM",
        "/api/status",
        "/api/events",
    } <= routes
    assert "当前交付状态：current-only 工程与发布门禁验收已闭合" not in design


def test_strategy_contract_distinguishes_current_profile_authority_from_return_validation() -> None:
    strategy = ReadDocumentText("c")
    compact = " ".join(strategy.split())

    for statement in (
        "Tomorrow 和 D25 均使用 V1/V2/V3/V5 四个独立档",
        "四档不共用预测和排序身份",
        "V1/V5 已获人工生产授权，这不表示收益验证通过",
        "旧 Shadow 记录不升级",
        "V5 独立发展，不能替换 V3",
        "Long 不冻结、不进入推荐历史",
        "历史通过仍为production_authority=false",
    ):
        assert statement in compact
    assert "正式 0.2.0 release 尚未声明" not in compact


def test_status_documentation_preserves_the_read_only_boundary() -> None:
    rows = [row for table in ReadDocumentTables("b") for row in table[1:] if row[0] == "/api/status"]
    assert len(rows) == 1
    _, description, constraint = rows[0]
    assert "内存状态和诊断摘要" in description
    assert "不读库、文件或网络" in constraint


def test_release_guides_expose_only_unified_api_and_desktop_gate() -> None:
    readme = ReadSourceText(ROOT / "README.md")
    operations = ReadDocumentText("b")

    for content in (readme, operations):
        assert "/api/v2/" not in content
        assert "trader-cli perf-check" not in content
    assert "scripts/tools.py" in readme
    assert "scripts/tools.py" in operations
    assert "使用当前稳定版Chrome、Edge或Firefox，实际渲染、交互、模型身份、同轮诊断、历史及Long一致且可读" in operations
    assert "chokepoint/future_growth/low_price_potential" in operations
    download_design = ReadDocumentText("d")
    training_design = ReadDocumentText("e")
    assert 'settings.runtime_dir / "deepseek/state.json"' in ReadSourceText(ROOT / "src/trader/bootstrap.py")
    assert "deepseek_budget.sqlite3" not in download_design
    for public_command in ("./run.sh sync", "./run.sh sync company", "./run.sh sync company fill"):
        assert public_command in readme
        assert public_command in download_design
    assert "./run.sh train" in readme
    assert "CLI的train通过唯一组合根 bootstrap.ExecuteSelectedTraining独立启动" in training_design
    for retired_command in ("./run.sh validate-config", "./run.sh performance-check"):
        assert retired_command not in readme
        assert retired_command not in operations
    assert (ROOT / "tests/helpers/recommendation/desktop_dashboard.py").is_file()
    assert not (ROOT / "tests/performance/run_chrome_dashboard.py").exists()


@pytest.mark.parametrize(("path", "section"), (
    ("metadata/company_st.sqlite3", "db-reference"),
    ("metadata/industry.sqlite3", "db-industry"),
    ("history/catalog.sqlite3", "db-catalog"),
    ("history/prices_<year>.sqlite3", "db-prices"),
    ("daily_window.sqlite3", "db-market"),
    ("company/company_published.sqlite3", "db-company-published"),
    ("company/company_sources.sqlite3", "db-company-sources"),
    ("company/company_sync.sqlite3", "db-company-sync"),
))
def test_download_database_has_a_dictionary_and_consumer(path: str, section: str) -> None:
    design = ReadDocumentHtml("d")
    entries = [row for table in ReadDocumentTables("d") for row in table[1:] if row[0].split(" · ")[0] == path]
    assert len(entries) == 1
    _, consumers = entries[0]
    assert f'<td><a href="#d-{section}"><code>{escape(path)}</code></a>' in design
    assert f'id="d-{section}"' in design
    assert consumers.strip()


def test_training_dictionary_identifies_persistent_and_temporary_samples() -> None:
    training_design = ReadDocumentText("e")
    assert "data/train/maintenance.sqlite3" in training_design
    assert any(
        row[0] == "D25 V2/V3/V5" and "data/train/samples/<profile>/samples.sqlite3" in row[1]
        for table in ReadDocumentTables("e")
        for row in table[1:]
    )
    assert "V1临时样本位于 data/train/samples/v1/.temporary-training/" in training_design


def test_scoring_dictionary_covers_all_profiles() -> None:
    scoring = ReadDocumentText("c")
    profiles = re.search(r"<profile> 为 ([^。]+)", scoring)
    assert profiles is not None
    assert tuple(profiles[1].split("、")) == SCORING_PROFILE_IDS
    for path in (
        "data/recommendation/<profile>/freeze.sqlite3",
        "data/recommendation/<profile>/publication_state.sqlite3",
        "data/research/<profile>/outcomes.sqlite3",
        "data/research/<profile>/traces/<YYYY-MM-DD>.sqlite3",
        "data/research/tomorrow/outcomes.sqlite3",
    ):
        assert f"<code>{escape(path)}</code>" in ReadDocumentHtml("c")


def test_research_schemas_have_independent_directories(tmp_path: Path) -> None:
    policy = SQLitePolicyFixture()
    screening = SQLiteHistoricalScreeningSnapshot(tmp_path, sqlite_policy=policy)
    point_in_time = SQLiteH1PointInTimeSnapshot(tmp_path, sqlite_policy=policy)
    assert screening._database == tmp_path / "experiments/historical_screening/samples.sqlite3"
    assert point_in_time._database == tmp_path / "experiments/h1_point_in_time/samples.sqlite3"
    assert not (tmp_path / "samples.sqlite3").exists()
