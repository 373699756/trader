"""Explicit Responses boundary for the two-target market scan and single-target finals."""

from __future__ import annotations

import json
from dataclasses import dataclass

from trader.infra.openai.client import OpenAIClient
from trader.infra.openai.contracts import OpenAIModel, OpenAIRequest
from trader.recommendation.application.runtime.market_selection import SelectionChoice, SelectionInput, SelectionReply
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.selection.gpt_market import SelectionStock

_TARGETS = {
    Strategy.TOMORROW: "下一交易日可比收盘涨幅至少5%",
    Strategy.D25: "第2到第5个交易日相对今日收盘的四期累计涨幅均值至少1%",
}
_COMMON = (
    "仅从输入中的证券代码选择。每只写简短的理由和风险，source 必须照抄该股的 quote_id 或 news_sources 中的原件网址。"
    "不推测缺失信息，不编造达标概率，不输出下单指令。"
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


def _stock(item: SelectionStock) -> dict[str, object]:
    return {
        "code": item.code, "name": item.name, "industry": item.industry, "board": item.board.value,
        "unverified_st": item.unverified_st, "source": item.source, "quote_id": item.quote_id,
        "source_time": item.source_time.isoformat(), "received_time": item.received_time.isoformat(),
        "price": item.price, "pct_change": item.pct_change, "amount": item.amount, "turnover_rate": item.turnover_rate,
        "volume_ratio": item.volume_ratio, "market_cap": item.market_cap, "report_loss": item.report_loss,
        "financial_deterioration": item.financial_deterioration, "risk_flags": item.risk_flags,
        "news_sources": item.news_sources,
    }


def _request(batch: SelectionInput) -> OpenAIRequest:
    target = batch.target
    news = batch.news
    data: dict[str, object] = {
        "as_of": batch.as_of.isoformat(), "stocks": [_stock(stock) for stock in batch.stocks],
        "news_status": "unavailable" if news is None else "current",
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
            batch.task_id, OpenAIModel.LUNA, _COMMON + "两个目标分别独立提名，每个目标最多两只，同一目标不得重复。",
            text, "market_nominations", _SCAN_SCHEMA, 1200,
        )
    return OpenAIRequest(
        batch.task_id, OpenAIModel.ASTRA,
        _COMMON + f"只为指定目标终选，按 rank 从1连续排序，最多{batch.top_k}席，每板最多{min(4, batch.top_k)}席，代码不得重复。",
        text, "market_final", _schema(batch.top_k), 1800, use_protected=True,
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
