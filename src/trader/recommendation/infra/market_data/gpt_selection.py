"""Explicit Responses boundary for the two-target market scan and single-target finals."""

from __future__ import annotations

import json
from dataclasses import dataclass

from trader.infra.openai.client import OpenAIClient
from trader.infra.openai.contracts import OpenAIModel, OpenAIRequest
from trader.recommendation.application.runtime.market_selection import SelectionChoice, SelectionInput, SelectionReply
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.selection.gpt_market import SelectionStock
from trader.recommendation.infra.market_data.selection_evidence import COMPANY_FIELDS, EVENT_FIELDS, CompanyRiskValues

_TARGETS = {
    Strategy.TOMORROW: "下一交易日可比收盘涨幅至少5%",
    Strategy.D25: "第2到第5个交易日相对今日收盘的四期累计涨幅均值至少1%",
}
_COMMON = (
    "仅从输入中的证券代码选择。每只写简短的理由和风险，source 必须照抄该股的 quote_id 或 news_sources 中的原件网址。"
    "结合量价、不同周期趋势、换手和成交额相对20日中位数、行业强度、波动回撤及已披露财报；成交额不能证明资金净流入。"
    "仅用 news_sources 关联热点。新闻、财报或数值缺失时不推测，不编造达标概率，不输出下单指令。"
    "净亏损或每股净资产非正时，正ROE不得视为盈利信号。"
    "company 按代码列已核资料，初筛为[风险标志,覆盖缺口]，终选按 company_fields 和 event_fields 列序读。"
    "gaps 为覆盖缺口，缺失不等于安全，事件级别4最严重。"
    "每股 metrics 和 report 分别按 metric_fields 和 report_fields 的列序解读。"
)
_METRIC_FIELDS = (
    "price", "pct_change", "change_5m", "turnover_rate", "volume_ratio", "amount_million",
    "amount_median_20d_million", "market_cap_million", "return_5d", "return_20d",
    "volatility_20d", "max_drawdown_20d", "industry_strength", "report_loss", "financial_deterioration",
)
_REPORT_FIELDS = (
    "report_date", "available_at", "source", "supplemented", "basic_eps", "book_value_per_share",
    "revenue_growth_pct", "net_profit_growth_pct", "core_profit_growth_pct", "roe_pct",
    "parent_net_profit_million", "core_net_profit_million",
)


def _schema(top_k: int | None) -> str:
    def record(**fields: object) -> dict[str, object]:
        return {
            "type": "object", "properties": fields, "required": list(fields), "additionalProperties": False,
        }

    text = {"type": "string"}
    pick = (
        record(code=text, rank={"type": "integer", "minimum": 1, "maximum": top_k}, reason=text, risk=text, source=text)
        if top_k is not None else record(code=text, reason=text, risk=text, source=text)
    )
    choices = {"type": "array", "items": pick, "maxItems": top_k if top_k is not None else 2}
    return json.dumps(
        record(target={"type": "string", "enum": ["tomorrow", "d25"]}, selected=choices)
        if top_k is not None else record(tomorrow=choices, d25=choices)
    )


_SCAN_SCHEMA = _schema(None)


def _million(value: float | None) -> float | None:
    return None if value is None else round(value / 1_000_000, 3)


def _stock(item: SelectionStock) -> dict[str, object]:
    metrics = (
        item.price, item.pct_change, item.change_5m, item.turnover_rate, item.volume_ratio, _million(item.amount),
        _million(item.amount_median_20d), _million(item.market_cap), item.return_5d, item.return_20d,
        item.volatility_20d, item.max_drawdown_20d, item.industry_strength, item.report_loss, item.financial_deterioration,
    )
    stock: dict[str, object] = {
        "code": item.code, "name": item.name, "industry": item.industry, "board": item.board.value,
        "unverified_st": item.unverified_st, "source": item.source, "quote_id": item.quote_id,
        "source_time": item.source_time.isoformat(),
        "metrics": [round(value, 4) if value is not None else None for value in metrics],
    }
    if item.risk_flags:
        stock["risk_flags"] = item.risk_flags
    if item.news_sources:
        stock["news_sources"] = item.news_sources
    report = item.financials
    if report is not None:
        stock["report"] = (
            report.report_date.isoformat(), report.available_at.isoformat(), report.source, report.supplemented,
            report.basic_eps, report.book_value_per_share, report.revenue_growth_pct, report.net_profit_growth_pct,
            report.core_profit_growth_pct, report.roe_pct, _million(report.parent_net_profit), _million(report.core_net_profit),
        )
    return stock


def _request(batch: SelectionInput) -> OpenAIRequest:
    target = batch.target
    news = batch.news
    data: dict[str, object] = {
        "as_of": batch.as_of.isoformat(), "stocks": [_stock(stock) for stock in batch.stocks],
        "metric_fields": _METRIC_FIELDS, "report_fields": _REPORT_FIELDS,
        "news_status": "unavailable" if news is None else "current",
    }
    if batch.risks:
        codes = {stock.code for stock in batch.stocks}
        if target is not None:
            data["company_fields"] = COMPANY_FIELDS
            data["event_fields"] = EVENT_FIELDS
        data["company"] = {
            row.code: (row.flags, row.gaps) if target is None else CompanyRiskValues(row)
            for row in batch.risks if row.code in codes and row.published_at <= batch.as_of
        }
    if news is not None:
        data["news"] = {
            "updated_at": news.updated_at.isoformat(), "judgment": news.judgment, "risk": news.risk,
            "themes": [{"name": theme.name, "source": theme.source_url} for theme in news.themes],
        }
    if target is None:
        data["targets"] = {strategy.value: goal for strategy, goal in _TARGETS.items()}
    else:
        data["target"] = target.value
        data["top_k"] = batch.top_k
        data["goal"] = _TARGETS[target]
        data["nominations"] = [{
            "code": pick.code, "reason": pick.reason, "risk": pick.risk, "source": pick.source,
        } for pick in batch.nominations]
    text = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if target is None:
        return OpenAIRequest(
            batch.task_id, OpenAIModel.SOL, _COMMON + "两个目标分别独立提名，每个目标最多两只，同一目标不得重复。",
            text, "market_nominations", _SCAN_SCHEMA, 1200, max_attempts=1,
        )
    return OpenAIRequest(
        batch.task_id, OpenAIModel.ASTRA,
        _COMMON + "提名仅供参考，按最新行情独立复核，只为指定目标终选。"
        f"按 rank 从1连续排序，最多{batch.top_k}席，每板最多{min(4, batch.top_k)}席，代码不得重复。",
        text, "market_final", _schema(batch.top_k), 1800, use_protected=True, max_attempts=1,
    )


def _text(raw: object, limit: int) -> str:
    if not isinstance(raw, str) or not raw.strip() or not raw.isprintable() or len(raw) > limit:
        raise ValueError("invalid_selection_text")
    return raw


def _choices(values: object, target: Strategy, *, ranked: bool) -> tuple[SelectionChoice, ...]:
    expected = {"code", "reason", "risk", "source"}
    if ranked:
        expected.add("rank")
    if not isinstance(values, list):
        raise ValueError("invalid_selection_list")
    choices: list[SelectionChoice] = []
    for item in values:
        if not isinstance(item, dict) or set(item) != expected:
            raise ValueError("invalid_selection_fields")
        code = _text(item["code"], 6)
        rank = item["rank"] if ranked else 0
        if len(code) != 6 or not code.isascii() or not code.isdigit() or type(rank) is not int:
            raise ValueError("invalid_selection_identity")
        choices.append(SelectionChoice(
            target, code, rank, _text(item["reason"], 240), _text(item["risk"], 240), _text(item["source"], 2048),
        ))
    return tuple(choices)


def _parse_scan(value: object) -> tuple[SelectionChoice, ...]:
    if not isinstance(value, dict) or set(value) != {"tomorrow", "d25"}:
        raise ValueError("invalid_market_nominations")
    return (
        *_choices(value["tomorrow"], Strategy.TOMORROW, ranked=False),
        *_choices(value["d25"], Strategy.D25, ranked=False),
    )


def _parse_final(value: object) -> tuple[SelectionChoice, ...]:
    if not isinstance(value, dict) or set(value) != {"target", "selected"}:
        raise ValueError("invalid_final_selection")
    return _choices(value["selected"], Strategy(_text(value["target"], 8)), ranked=True)


@dataclass(frozen=True, slots=True)
class OpenAISelectionSource:
    client: OpenAIClient

    def can_cover(self, batches: tuple[SelectionInput, ...], *, deadline: float) -> bool:
        try:
            requests = tuple(_request(batch) for batch in batches)
        except ValueError:
            return False
        return self.client.can_cover(requests, deadline=deadline)

    def select(self, request: SelectionInput, *, deadline: float) -> SelectionReply:
        try:
            prompt = _request(request)
        except ValueError:
            return SelectionReply((), 0, "invalid_selection_request")
        response = self.client.respond(
            prompt, deadline=deadline, parse=_parse_scan if request.target is None else _parse_final,
        )
        if response.value is None:
            return SelectionReply((), response.attempts, response.error or "selection_unavailable", prompt.model.value)
        return SelectionReply(response.value, response.attempts, model=prompt.model.value)
