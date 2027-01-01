from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote

import pytest

from tests.helpers.shared.document import ReadDocumentHtml, ReadDocumentTables, ReadDocumentText
from tests.helpers.shared.python_source import ReadSourceText
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS

ROOT = Path(__file__).resolve().parents[4]
DOCS = ROOT / "docs"
PRODUCT_CODE_ROOT = ROOT / "src" / "trader"
HANDBOOK = DOCS / "index.html"
ARTICLES = ("a", "b", "c", "d", "e")
MARKDOWN = {
    "h": DOCS / "h_需求文档.md",
    "review": DOCS / "review.md",
    "f": DOCS / "f_人工审核.md",
    "g": DOCS / "g_施工进度.md",
    "models": DOCS / "预训练模型选型.md",
}


def _table(doc: str, title: str) -> tuple[tuple[str, ...], ...]:
    matches = [table for table in ReadDocumentTables(doc) if table[0][0] == title]
    assert len(matches) == 1, title
    return matches[0]


def test_freeze_contract_has_one_boundary_for_each_strategy() -> None:
    design = ReadDocumentText("b")
    strategy = ReadDocumentText("c")

    assert "Tomorrow／D25遵守15:00 first-wins冻结及合法close_fallback" in design
    assert "冻结不被当前轮等待阻塞" in design
    assert "有效 14:49:50 检查点" not in design
    assert "15:00 first-wins 冻结，已有同日正式记录不被迟到结果覆盖" in strategy
    assert "同日缺失才允许按合法条件生成一次 close_fallback" in strategy
    assert "Long 不冻结、不进入推荐历史" in strategy


def test_documented_cache_datasets_match_runtime_configuration() -> None:
    policy = json.loads(ReadSourceText(ROOT / "config/cache.json"))["cache_policy"]
    table = _table("b", "datasets名称")
    columns = (
        "refresh_ttl_seconds", "action_max_age_seconds", "cadence_task", "action_max_age_multiplier",
        "negative_ttl_seconds", "capacity", "group", "persisted",
    )
    rows = {}
    for name, *values in table[1:]:
        assert name not in rows
        rows[name] = dict(zip(columns, map(json.loads, values), strict=True))
    assert rows == policy["datasets"]
    amounts = [row[:2] for row in _table("b", "cache_policy下其它叶子")[1:]]
    expected = {name: value for name, value in policy.items() if name not in {"groups", "datasets"}}
    expected.update({f"groups.{group}": value for group, value in policy["groups"].items()})
    assert len(amounts) == len(expected)
    assert {name: json.loads(value) for name, value in amounts} == expected


def _deepseek_settings() -> dict[str, int]:
    return {
        row[0].removeprefix("deepseek."): int(row[2])
        for table in ReadDocumentTables("b")
        for row in table[1:]
        if row[0].startswith("deepseek.") and row[2].isdigit()
    }


def test_freeze_types_and_budget_belong_to_engineering_while_risk_belongs_to_scoring() -> None:
    design = ReadDocumentText("b")
    strategy = ReadDocumentText("c")

    for rule in (
        "15:00 冻结调度只在已取得正式记录时记正式成功",
        "已有同日记录可幂等恢复，Shadow 或预览按其身份跳过",
        "索引提交、索引恢复或持久化失败分别保留原因",
        "Long 无历史，日期为空",
    ):
        assert rule in design
    assert "long 永远只发布 local" not in strategy
    assert "local/hybrid FreezeEpoch" not in strategy
    assert "公司硬过滤已排除的风险不能再次当作另一份数值罚分" in strategy
    assert "窗口滚动不自动解除已确认有效风险" in strategy
    assert "tomorrow 独占正常目标 36、硬上限 66" not in design
    settings = _deepseek_settings()
    stages = ("tomorrow_morning", "tomorrow_afternoon", "tomorrow_final")
    assert sum(settings[f"stage_targets.{stage}"] for stage in stages) == 21
    assert sum(settings[f"stage_limits.{stage}"] for stage in stages) == settings["strategy_limits.tomorrow"] == 38
    assert settings["daily_hard_limit"] == 168


def test_authoritative_docs_keep_algorithm_and_product_ownership_separate() -> None:
    design = ReadDocumentText("b")
    strategy = ReadDocumentText("c")

    risk_formula = "applied_risk_penalty = min(去重风险合计, 风险扣分上限, base_score)"
    assert risk_formula not in design
    assert risk_formula in strategy
    for route in ("/api/freezes/<strategy>/current", "/api/status"):
        assert route in design
        assert route not in strategy
    assert "/api/v2/freezes/<strategy>/current" not in design
    assert _deepseek_settings()["timeout_seconds"] == 20
    assert "每日物理 HTTP 请求全局不超过168次，失败与重试也计数" in strategy


def test_scoring_contract_preserves_strict_qfq_equivalence_boundary() -> None:
    strategy = ReadDocumentText("c")
    download = ReadDocumentText("d")

    assert "只使用准确市场日对应的真实raw/qfq配对收盘锚" in strategy
    assert "前一交易日锚须与报价前收在价格舍入精度内一致" in strategy
    assert "HTTP成功或来源返回名为day的数据，不足以证明是合格qfq" in download
    assert "复权方法、锚点和特殊等价情况都要有明确同源证据" in download
    assert "历史增量的raw重叠只证明证券/日期及未复权价格相符，不能证明qfq基准仍相同" in download


def test_documented_profiles_and_action_thresholds_match_current_contracts() -> None:
    strategy = ReadDocumentText("c")
    selection = json.loads(ReadSourceText(ROOT / "config/selection.json"))["selection"]
    profiles = {
        match[1].lower()
        for table in ReadDocumentTables("c")
        for row in table[1:]
        if (match := re.fullmatch(r"(?:全新)?(V\d+)", row[0]))
    }
    assert profiles == set(SCORING_PROFILE_IDS)
    margin = selection["observation_margin"]
    thresholds = selection["thresholds"]
    tomorrow = thresholds["tomorrow"]
    d25 = thresholds["d25"]
    assert f"Tomorrow 推荐/关注门为{tomorrow:g}/{tomorrow - margin:g}分，D25 为{d25:g}/{d25 - margin:g}分" in strategy


class _HtmlAnchors(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.anchors: set[str] = set()
        self.links: list[str] = []
        self.tabs: list[tuple[str | None, str | None, str | None]] = []
        self.panels: list[tuple[str | None, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("a", "section"):
            attributes = dict(attrs)
            if attributes.get("role") == "tab":
                self.tabs.append((attributes.get("id"), attributes.get("aria-controls"), attributes.get("href")))
            elif attributes.get("role") == "tabpanel" and "book" in (attributes.get("class") or "").split():
                self.panels.append((attributes.get("id"), attributes.get("aria-labelledby")))
        for name, value in attrs:
            if value and (name == "id" or (tag == "a" and name == "name")):
                self.anchors.add(value)
            elif value and tag == "a" and name == "href":
                self.links.append(value)


def _document_anchors(content: str) -> set[str]:
    headings = re.findall(r"^#{1,6} +(.+)$", content, re.MULTILINE)
    parser = _HtmlAnchors()
    parser.feed(content)
    parser.close()
    return parser.anchors | {
        re.sub(r"[^\w\- ]", "", heading.replace("`", "")).lower().replace(" ", "-") for heading in headings
    }


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("## 工程 `Schema`", {"工程-schema"}),
        ('<a class="section" id="company-schema"></a>', {"company-schema"}),
        ("<a name='company-raw'></a>\n<section id=details></section>", {"company-raw", "details"}),
        ('<!-- <a id="missing"></a> --><a href="#missing" data-id="missing">link</a>', set()),
    ],
)
def test_document_anchor_extraction(content: str, expected: set[str]) -> None:
    assert _document_anchors(content) == expected


@pytest.mark.parametrize("doc", (*ARTICLES, *MARKDOWN))
def test_each_document_has_one_explicit_responsibility(doc: str) -> None:
    if doc in MARKDOWN:
        content = ReadSourceText(MARKDOWN[doc])
        assert len(re.findall(r"^# +\S", content, re.MULTILINE)) == 1
        return
    assert ReadDocumentHtml(doc).count("<h1 ") == 1
    if doc in ("b", "c", "d", "e"):
        assert "唯一" in ReadDocumentText(doc)


def test_progress_has_one_explicit_responsibility() -> None:
    assert "唯一活动台账" in ReadSourceText(MARKDOWN["g"])
    assert set(DOCS.glob("*.md")) == set(MARKDOWN.values())


def test_retired_blueprints_are_removed_without_forwarding_stubs() -> None:
    for name in (
        "项目重构大纲.md", "项目重构详细.md", "04_策略回溯.md", "1.md", "2.md", "todo.md",
        "company.md", "score.md", "f_人工审查.md", "g_实施进度.md",
    ):
        assert not (DOCS / name).exists()


def test_current_document_links_resolve() -> None:
    pages = {}
    for path in (HANDBOOK, DOCS / "gpt.html"):
        page = _HtmlAnchors()
        page.feed(ReadSourceText(path))
        page.close()
        pages[path] = page
    handbook = pages[HANDBOOK]
    assert "guide" in handbook.anchors
    assert handbook.anchors.isdisjoint(MARKDOWN)
    assert len(handbook.tabs) == len(handbook.panels) == len(ARTICLES)
    for doc in ARTICLES:
        assert (f"tab-{doc}", doc, f"#{doc}") in handbook.tabs
        assert (doc, f"tab-{doc}") in handbook.panels
    paths = [
        *pages,
        *MARKDOWN.values(),
        ROOT / "AGENTS.md",
        ROOT / "README.md",
        ROOT / "scripts/README.md",
        *(ROOT / ".agents/skills/python-engineering-guide").rglob("*.md"),
    ]
    anchors = {path: page.anchors for path, page in pages.items()}
    failures = []
    for path in paths:
        content = ReadSourceText(path)
        targets = pages[path].links if path in pages else re.findall(r"\[[^\]]*\]\(([^)]+)\)", content)
        for target in targets:
            if target.startswith(("http:", "https:", "mailto:")) or (path.parent != DOCS and target.startswith("#")):
                continue
            relative, _, anchor = unquote(target).partition("#")
            destination = (path.parent / relative).resolve() if relative else path
            if not destination.is_file():
                failures.append(f"{path.relative_to(ROOT)} -> {target}")
                continue
            if anchor and destination.suffix == ".md" and destination not in anchors:
                anchors[destination] = _document_anchors(ReadSourceText(destination))
            if anchor and destination in anchors and anchor not in anchors[destination]:
                failures.append(f"{path.relative_to(ROOT)} -> missing anchor {target}")
    assert failures == []


def test_normative_tables_and_round_deadline_have_one_definition() -> None:
    design = ReadDocumentText("b")
    headers = [table[0] for table in ReadDocumentTables("b")]
    for header in (
        ("资源", "创建/启动与唯一owner", "停止、等待与状态"),
        ("日期与时段", "行情获取及采用", "荐股与Web"),
        ("当前接口", "内容", "约束"),
    ):
        assert headers.count(header) == 1
    for rule in (
        "整轮共用180秒单调deadline",
        "验证179秒完成和180秒到期拒绝，阶段间不重置总预算",
        "共享市场切片失败时保留上一完整批",
        "单组评分失败时，当轮原子发布其它就绪组合与该组的失败状态",
        "冻结不被当前轮等待阻塞",
        "超时轮次彻底退出前不得开始下一轮",
    ):
        assert design.count(rule) == 1
    strategy = ReadDocumentText("c")
    assert "共享行情失败、整轮到期或批次提交被拒时，上一完整批继续展示" in strategy
    assert "失败组合有上次有效结果时标 retained 并保留原观察时间" in strategy


def test_scoring_and_download_contracts_do_not_reintroduce_retired_behavior() -> None:
    scoring = ReadDocumentText("c")
    history = ReadDocumentText("d")
    training = ReadDocumentText("e")
    compact = re.sub(r"\s+", "", scoring)
    assert "D25包含T+2、T+3、T+4、T+5四个期限" in compact
    assert "逐期计算exit_price/entry_price−1−benchmark_return−round_trip_cost再取四项算术平均" in compact
    assert "applied_bonus=min(合格公司加分合计,策略加分上限,100-weighted_base_score)" in compact
    assert "local_score=ROUND_HALF_UP(base_score-applied_risk_penalty,2)" in compact
    assert "deepseek_score*0.32" not in compact
    assert "ROUND_HALF_UP" in scoring and "168" in scoring
    assert "terminal_holdout_already_opened" in scoring
    for command in ("sync history", "sync company", "sync company fill"):
        assert f"./run.sh {command}" in history
    for invariant in (
        "各自保留任务、问题和断点",
        "缺行、推定停牌和未经供应商证实的重建价保持待证",
        "raw/qfq",
        "logical_hash",
        "latest_inferred_suspended_codes",
    ):
        assert invariant in history
    profiles = json.loads(ReadSourceText(ROOT / "config/training.json"))["profiles"]
    fit_dates = {item["profile"]: item["fit_dates"] for item in profiles}
    assert fit_dates == {"v1": 250, "v2": 250, "v3": 250, "v5": 250}
    v2 = next(item for item in profiles if item["profile"] == "v2")
    assert v2["d25_fit_dates"] == 500
    comparison = _table("e", "项目")
    assert comparison[0] == ("项目", "V1", "V2", "V3", "V5")
    d25_dates = {**fit_dates, "v2": v2["d25_fit_dates"]}
    for strategy, windows in (("Tomorrow", fit_dates), ("D25", d25_dates)):
        assert (f"{strategy} 拟合窗口（交易日）", *(str(windows[p]) for p in SCORING_PROFILE_IDS)) in comparison
    for invariant in (
        "CLI的train通过唯一组合根 bootstrap.ExecuteSelectedTraining独立启动，只使用本地已发布资料，不补下载",
        "推定停牌或缺行情保留待定，待定行从拟合和校准的标签分母剔除",
        "异常单侧价格不能补造，不能向后借值",
        "新股不要求上市前有数据",
        "LightGBM",
        "四档按策略各训练一个三分类预测器",
        "样本唯一的标签列是可空的 target_d25_class",
        "正常训练按所选策略在发布锁内恢复",
        "验证固定文件、策略模型与元数据后移回原路径",
        "证据歧义或损坏时保留现场",
        "服务加载保持只读，不在观察或推断时执行恢复",
        "工程可读、预测诊断合格、收益验证通过和人工允许生产是四种独立结论",
    ):
        assert invariant in training
    for retired in ("Today模型头", "三个生产头", "download --mode", "train-v3 --sessions"):
        assert retired not in history
        assert retired not in training


def test_test_entrypoints_distinguish_fast_owner_and_full_gates() -> None:
    design = ReadDocumentText("b")
    for command in ("make test-fast", "make test-history", "make test-train", "make test-full", "PYTEST_WORKERS"):
        assert command in design
    assert "禁止共享可变SQLite连接或硬链接" in design


def test_strategy_document_follows_the_end_to_end_stock_selection_chain() -> None:
    headings = re.findall(r"<h2\b[^>]*>([^<]+)</h2>", ReadDocumentHtml("c"))
    ordered_sections = (
        "1. 一轮怎样开始和结束",
        "2. 第1层：读取全部股票的名单和ST状态",
        "3. 第2层：先过滤ST，再处理其他资格和预加载",
        "4. 第3层：实时行情采集与批次锁定",
        "5. 第4层：动态过滤",
        "6. 第5层：市场总体和特征",
        "7. 第6层：达标预测与四档差异",
        "8. 第7层：本地评分",
        "9. 第8层：本地风险只扣一次",
        "10. 第9层：固定六席",
        "11. 第10层：可选 DeepSeek 复核",
        "12. 第11层：动作、整批发布和冻结",
        "13. 哪些共享，哪些必须分开",
        "14. 耗时、过滤分析与优化计划",
        "15. 荐股与收益研究",
        "16. 字段、配置与消费者核对",
    )

    positions = [headings.index(section) for section in ordered_sections]
    assert positions == sorted(positions)


def test_research_review_separates_measurements_from_return_claims() -> None:
    content = ReadDocumentText("c")
    research_start = content.index("15. 荐股与收益研究")
    review = content[content.index("14. 耗时、过滤分析与优化计划") : research_start]
    research = content[research_start : content.index("16. 字段、配置与消费者核对")]

    assert _table("c", "阶段")[0] == ("阶段", "必须记录", "候选方向，均须先测")
    assert "候选方向，均须先测" in review
    for topic in (
        "完整总体不能被缓存或候选容量静默截断",
        "模型门",
        "本地分/风险",
        "发布和Web",
        "P50/P95",
    ):
        assert topic in review
    for topic in (
        "DeepSeek增量研究暂缓",
        "历史证券人口、财报和公告均按当时可见性核验",
        "正式点时研究还须验证行业在当日可见",
        "research-models 的 D25 日线对照",
        "固定作业开始时的当前行业用于所有日期、分折和候选，缺行业保持缺失",
        "“按当前行业分组回测”，不计入历史行业资格",
        "Tomorrow 不引入当前行业",
        "拆分模型门、本地分、动作门和风险门的贡献",
        "当前V1的20日工程预测评价不替代长期收益验证",
        "成本与收益准入",
        "95%置信区间",
        "历史通过仍为production_authority=false",
    ):
        assert topic in research


def test_strategy_document_removes_delivery_history_and_implementation_noise() -> None:
    content = ReadDocumentText("c")
    executor_label = "Co" + "dex"
    headings = re.findall(r"<h4\b[^>]*>([^<]+)</h4>", ReadDocumentHtml("c"))
    retired = (9, 10, 11, 12, 13, 14, 16, 17, 18, 19, 20)
    assert not any(heading.startswith(f"15.1.{number}") for heading in headings for number in retired)

    for removed in (
        "engine_review28_2026_07",
        *(f"{executor_label} {lane}" for lane in "ABCD"),
        "CHOKEPOINT_INDUSTRY_LEADERS",
        "docs/reports/a-share-long-industry-research",
    ):
        assert removed not in content


def test_product_code_uses_business_responsibilities_instead_of_agent_lane_names() -> None:
    executor_label = ("co" + "dex").casefold()
    offending = tuple(
        path.relative_to(ROOT).as_posix()
        for path in PRODUCT_CODE_ROOT.rglob("*.py")
        if executor_label in path.as_posix().casefold() or executor_label in ReadSourceText(path).casefold()
    )

    assert offending == ()


def test_fixed_scoring_and_freeze_invariants_remain_explicit() -> None:
    content = ReadDocumentText("c")

    reliability = ("selection.minimum_board_reliability", "板内输入可靠性下界", "0.85")
    assert any(reliability in table for table in ReadDocumentTables("c"))
    for invariant in (
        "实际扣分=min(去重风险和,25,base_score)",
        "local_score = ROUND_HALF_UP(base_score - applied_risk_penalty, 2)",
        "自由文本不得扣分",
        "只有结构化证据通过核验且本地规则明确授权时，才可否决动作",
        "复核不改分、不重排、不补位",
        "15:00 first-wins 冻结",
        "每个策略、每个档位独立选最多6只股票",
        "每板最多4席，无行业限额",
        "完整总体不能被缓存或候选容量静默截断",
        "复核不删除席位、不重排或补第七只",
    ):
        assert invariant in content


def test_d25_means_one_future_t2_to_t5_rising_stock_signal() -> None:
    content = ReadDocumentText("c")

    for required in (
        "D25 取 D+2 至 D+5 四期各自相对同一信号日收盘的累计涨跌幅算术均值",
        "T+2、T+3、T+4、T+5",
        "D25 等第五个交易日价格发布后核验四期",
        "D25 每档按同一收益口径拟合三类",
        "实际成本后收益、风险和回撤沿用第15章独立验收",
        "Tomorrow/D25×V1/V2/V3/V5 共八个评分组合",
    ):
        assert required in content
