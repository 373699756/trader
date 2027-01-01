"""A single constrained Terra search supplies both themes and related stocks."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime

from trader.infra.openai.client import OpenAIClient
from trader.infra.openai.contracts import OpenAIModel, OpenAIRequest
from trader.recommendation.application.runtime.gpt_schedule import GptSlot, GptTask
from trader.recommendation.application.runtime.news import NewsReply
from trader.recommendation.domain.evidence.hotspots import HotspotBriefing, HotspotStock, HotspotTheme


def _schema() -> str:
    def record(**properties: object) -> object:
        return {
            "type": "object", "properties": properties,
            "required": list(properties), "additionalProperties": False,
        }

    text = {"type": "string"}
    stock = record(code=text, name=text, source_url=text)
    theme = record(name=text, source_url=text, stocks={"type": "array", "items": stock, "maxItems": 2})
    return json.dumps(record(
        themes={"type": "array", "items": theme, "maxItems": 6}, judgment=text, risk=text,
    ))


_SCHEMA = _schema()
_INSTRUCTIONS = (
    "检索截至给定时点的当日 A 股公开原件，提取热点。多主题合计最多两只直接相关股票，"
    "仅提供准确简称、六位代码及同一事件原件网址，无法核实时允许零只。"
    "每个主题须有本次检索中的原件网址。市场判断和风险提醒各写一句，不提供交易指令。"
)


def _text(value: object, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or not value.isprintable():
        raise ValueError("invalid_news_text")
    return value.strip()


def ParseHotspotBriefing(value: object) -> HotspotBriefing:
    if not isinstance(value, dict) or set(value) != {"themes", "judgment", "risk"}:
        raise ValueError("invalid_news_briefing")
    raw = value["themes"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= 6:
        raise ValueError("invalid_news_themes")
    themes: list[HotspotTheme] = []
    for theme in raw:
        if not isinstance(theme, dict) or set(theme) != {"name", "source_url", "stocks"}:
            raise ValueError("invalid_news_theme")
        items = theme["stocks"]
        if not isinstance(items, list) or len(items) > 2:
            raise ValueError("invalid_news_stocks")
        stocks: list[HotspotStock] = []
        for item in items:
            if not isinstance(item, dict) or set(item) != {"code", "name", "source_url"}:
                continue
            try:
                stock = HotspotStock(
                    _text(item["code"], 6), _text(item["name"], 64), _text(item["source_url"], 2048)
                )
            except ValueError:
                continue
            stocks.append(stock)
        themes.append(HotspotTheme(_text(theme["name"], 80), _text(theme["source_url"], 2048), tuple(stocks)))
    return HotspotBriefing(tuple(themes), _text(value["judgment"], 240), _text(value["risk"], 240))


@dataclass(frozen=True, slots=True)
class TerraNewsSource:
    client: OpenAIClient
    allowed_domains: tuple[str, ...]

    def retrieve(self, slot: GptSlot, *, as_of: datetime, deadline: float, event_topic: str) -> NewsReply:
        if slot.task not in (GptTask.NEWS, GptTask.EVENT) or not self.allowed_domains:
            return NewsReply(None, (), "search_not_permitted")
        request = OpenAIRequest(
            slot.task_id, OpenAIModel.TERRA, _INSTRUCTIONS,
            json.dumps({"as_of": as_of.isoformat(), "event_topic": event_topic}, ensure_ascii=False),
            "market_news", _SCHEMA, 1000, search_domains=self.allowed_domains, max_search_calls=1,
            max_attempts=1 if slot.task == GptTask.EVENT else 3,
        )
        result = self.client.respond(request, deadline=deadline, parse=ParseHotspotBriefing)
        return NewsReply(result.value, result.sources, result.error)


__all__ = ["ParseHotspotBriefing", "TerraNewsSource"]
