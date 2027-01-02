"""One Sol analysis of time-bounded, independently sourced public disclosures."""

from __future__ import annotations

import html
import json
import math
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

from trader.infra.http_contracts import HttpError
from trader.infra.openai.client import OpenAIClient
from trader.infra.openai.contracts import OpenAIModel, OpenAIRequest
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.recommendation.application.runtime.gpt_schedule import GptSlot, GptTask
from trader.recommendation.application.runtime.market_selection import GptMarketCapture
from trader.recommendation.application.runtime.news import NewsReply, NewsUnavailable
from trader.recommendation.application.runtime.schedule import ShanghaiNow
from trader.recommendation.domain.evidence.hotspots import (
    HotspotBriefing,
    HotspotStock,
    HotspotTheme,
    HotspotView,
    NewsContext,
    NewsEvidence,
)
from trader.recommendation.domain.market.eligibility import HistoricalStEligibilitySnapshot
from trader.recommendation.domain.market.quote_freshness import MAX_CANDIDATE_QUOTE_AGE_SECONDS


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
    "仅根据给定的当日沪深公告标题样本和合资格股票行业涨跌概览，判断有证据支持的热点。"
    "不把部分公告当成全市场新闻，不推测正文。多主题合计最多两只直接相关股票，"
    "仅从该公告的 issuers 中照抄简称和代码，无法核实时允许零只。"
    "主题及其股票原样引用同一公告的 source_url。市场判断和风险提醒各写一句，不提供交易指令。"
)


def _disclosures(payload: object, as_of: datetime) -> tuple[NewsEvidence, ...]:
    rows = payload.get("announcements") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or len(rows) > 30:
        raise NewsUnavailable("directory_invalid")
    result: list[NewsEvidence] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        identity = row.get("announcementId")
        stamp = row.get("announcementTime")
        codes = row.get("secCode")
        title = row.get("announcementTitle")
        attachment = row.get("adjunctUrl")
        if (
            not isinstance(identity, str) or not re.fullmatch("[0-9]{6,20}", identity)
            or type(stamp) is not int or not 0 < stamp <= as_of.timestamp() * 1000
            or not isinstance(codes, str) or not re.fullmatch("[0-9]{6}(?:,[0-9]{6}){0,5}", codes)
            or not isinstance(title, str) or not isinstance(attachment, str)
        ):
            continue
        published = datetime.fromtimestamp(stamp / 1000, as_of.tzinfo)
        topic = html.unescape(re.sub(r"<[^>]+>", "", title)).strip()
        if (
            published.date() != as_of.date() or not topic or not topic.isprintable() or len(topic) > 80
            or attachment not in (f"finalpage/{as_of.date()}/{identity}.PDF", f"finalpage/{as_of.date()}/{identity}.pdf")
        ):
            continue
        result.append(NewsEvidence(
            identity, topic, f"https://static.cninfo.com.cn/{attachment}", published, as_of, tuple(codes.split(",")), True,
        ))
    return tuple(result)


@dataclass(frozen=True, slots=True)
class LiveNewsContext:
    """Read one current directory page per market through the approved proxy, without API credentials."""

    capture: GptMarketCapture
    client: OpenAIClient

    def __call__(self) -> NewsContext:
        if not self.client.active() or self.client.cancel_requested():
            raise NewsUnavailable("news_access_unavailable")
        day = ShanghaiNow(self.client.budget.clock()).date().isoformat()
        evidence: list[NewsEvidence] = []
        deadline = self.client.monotonic() + 12
        for market, plate in (("sse", "sh"), ("szse", "sz")):
            if self.client.cancel_requested() or self.client.monotonic() >= deadline:
                break
            try:
                with self.client.open_http() as transport:
                    response = transport.post(
                        "https://www.cninfo.com.cn/new/hisAnnouncement/query",
                        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.cninfo.com.cn/"},
                        data={
                            "pageNum": "1", "pageSize": "30", "column": market, "plate": plate, "tabName": "fulltext",
                            "stock": "", "searchkey": "", "secid": "", "category": "", "trade": "",
                            "seDate": f"{day}~{day}", "sortName": "", "sortType": "", "isHLtitle": "false",
                        },
                        timeout=6, deadline=deadline, max_response_bytes=524_288, cancel_requested=self.client.cancel_requested,
                    )
                    response.raise_for_status()
                    evidence.extend(_disclosures(response.json(), ShanghaiNow(self.client.budget.clock())))
            except (HttpError, ValueError, NewsUnavailable, RecursionError):
                continue
        if not evidence:
            raise NewsUnavailable("no_same_day_disclosure")
        cut = self.capture.read()
        age = MAX_CANDIDATE_QUOTE_AGE_SECONDS
        if cut is None or cut.batch.issuer_eligibility.population is None:
            return NewsContext(tuple(evidence), (), HistoricalStEligibilitySnapshot.unavailable(), frozenset(), age)
        market_cut = cut.project(ShanghaiNow(self.client.budget.clock()), HotspotView("unavailable", None))
        if not market_cut.eligible or any(not code for code, _ in market_cut.gaps):
            return NewsContext(tuple(evidence), (), HistoricalStEligibilitySnapshot.unavailable(), frozenset(), age)
        codes = tuple(item.code for item in market_cut.eligible)
        st = HistoricalStEligibilitySnapshot.ready(
            CanonicalDigest(market_cut.reference), codes,
            unknown_codes=tuple(item.code for item in market_cut.eligible if item.unverified_st),
        )
        eligible = frozenset(codes)
        quotes = tuple(item.quote for item in cut.batch.features if item.quote.code in eligible)
        return NewsContext(tuple(evidence), quotes, st, cut.policy.blacklist_codes, age)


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
class SolNewsSource:
    client: OpenAIClient
    allowed_domains: tuple[str, ...]

    def retrieve(self, slot: GptSlot, context: NewsContext, *, as_of: datetime, deadline: float) -> NewsReply:
        if slot.task != GptTask.NEWS or not slot.can_start(as_of) or not self.allowed_domains:
            return NewsReply(None, (), "search_not_permitted")
        names = {q.code: q.name for q in context.eligible_quotes}
        sectors: dict[str, list[float]] = defaultdict(list)
        for quote in context.eligible_quotes:
            if quote.industry and quote.pct_change is not None and math.isfinite(quote.pct_change):
                sectors[quote.industry].append(quote.pct_change)
        leaders = sorted(
            ((name, len(values), round(sum(values) / len(values), 2), sum(v > 0 for v in values))
             for name, values in sectors.items() if len(values) >= 3),
            key=lambda item: (-item[2], item[0]),
        )[:10]
        evidence = tuple(
            item for item in context.evidence
            if item.is_original and item.verified_at <= as_of and item.published_at.astimezone(as_of.tzinfo).date() == as_of.date()
            and any(
                urlsplit(item.source_url).hostname == domain
                or (urlsplit(item.source_url).hostname or "").endswith("." + domain)
                for domain in self.allowed_domains
            )
        )
        if not evidence:
            return NewsReply(None, (), "unverified_evidence")
        body = {
            "as_of": as_of.isoformat(), "industry_name_count_mean_pct_rising": leaders,
            "disclosures": [
                {"title": item.topic, "source_url": item.source_url,
                 "issuers": [{"code": code, "name": names[code]} for code in item.subject_codes if code in names]}
                for item in evidence
            ],
        }
        request = OpenAIRequest(
            slot.task_id, OpenAIModel.SOL, _INSTRUCTIONS, json.dumps(body, ensure_ascii=False, separators=(",", ":")),
            "market_news", _SCHEMA, 1000, max_attempts=1,
        )
        result = self.client.respond(request, deadline=deadline, parse=ParseHotspotBriefing, can_start=slot.can_start)
        return NewsReply(result.value, tuple(item.source_url for item in evidence), result.error)


__all__ = ["LiveNewsContext", "ParseHotspotBriefing", "SolNewsSource"]
