"""Shared research never changes the freeze profile or leaks provider replies."""

from dataclasses import replace
from datetime import datetime

import pytest

from tests.helpers.shared.web_contract import BuildWebApp
from trader.http_api.route_services import ProfiledWebServices, UnifiedWebServices
from trader.recommendation.domain.evidence.hotspots import HotspotSnapshot, HotspotStock, HotspotTheme, HotspotView
from trader.web import CreateApp

_ENDPOINT = "/api/research/hotspots"
_NOW = datetime.fromisoformat("2027-01-04T14:40:02+08:00")
_URL = "https://static.sse.com.cn/fixture.pdf#page=3"


def _client(read):
    _, queries, events = BuildWebApp()
    primary = UnifiedWebServices(queries, events, lambda: {}, read_hotspots=read)
    other = replace(primary, profile_id="v1", read_hotspots=lambda: pytest.fail("duplicate news reader"))
    services = ProfiledWebServices({"v1": other, "v2": primary}, "v2")
    return CreateApp(services=services).test_client(), events


@pytest.mark.parametrize("count", (0, 1, 2))
def test_hotspots_are_shared_get_only_and_etag_tracks_freshness(count):
    stocks = tuple(HotspotStock(f"60000{i}", f"简称{i}", _URL) for i in range(count))
    snapshot = HotspotSnapshot(_NOW, (HotspotTheme("主题", _URL, stocks),), "判断。", "提醒。")
    state = HotspotView("current", snapshot)
    client, _ = _client(lambda: state)
    first = client.get(_ENDPOINT)
    assert first.status_code == 200
    assert first.get_json() == {
        "status": "current", "updated_at": _NOW.isoformat(), "judgment": "判断。", "risk": "提醒。",
        "themes": [{"name": "主题", "source_url": _URL, "stocks": [
            {"code": stock.code, "name": stock.name, "source_url": _URL} for stock in stocks
        ]}],
    }
    headers = {"If-None-Match": first.headers["ETag"]}
    assert client.get(_ENDPOINT, headers=headers).status_code == 304
    state = HotspotView("stale", snapshot, "fixture-private")
    stale = client.get(_ENDPOINT, headers=headers)
    assert stale.status_code == 200 and stale.get_json() == {**first.get_json(), "status": "stale"}
    state = HotspotView("unavailable", None, "fixture-private")
    assert client.get(_ENDPOINT).get_json() == {
        "status": "unavailable", "updated_at": None, "themes": [], "judgment": "", "risk": "",
    }
    for query in ("?profile=v1", "?date=2027-01-04", "?refresh=1"):
        assert client.get(_ENDPOINT + query).status_code == 400
    assert client.post(_ENDPOINT).status_code == 405


@pytest.mark.parametrize("bad", (
    "http://sse.com.cn/x", "javascript:alert(1)", "https://sse.com.cn.evil.test/",
    "https://evil.test@sse.com.cn/", "https://sse.com.cn\\@evil.test", "https://sse.com.cn:9000/x",
))
def test_untrusted_evidence_never_becomes_a_link(bad):
    invalid = HotspotStock("600001", "异常", bad)
    themes = (HotspotTheme("伪造", bad, ()), HotspotTheme("有效", _URL, (invalid,)))
    snapshot = HotspotSnapshot(_NOW, themes, "判断。", "提醒。")
    client, _ = _client(lambda: HotspotView("current", snapshot))
    assert client.get(_ENDPOINT).get_json()["themes"] == [{"name": "有效", "source_url": _URL, "stocks": []}]


def test_hotspots_fail_independently_and_sse_only_invalidates_the_shared_read():
    def broken():
        raise ValueError("fixture-private")

    client, events = _client(broken)
    response = client.get(_ENDPOINT)
    assert response.status_code == 503 and b"fixture-private" not in response.data
    assert client.get("/api/freezes/current").status_code == 200
    with client.get("/api/events?profile=v1", buffered=False) as stream:
        iterator = iter(stream.response)
        assert next(iterator) == b": connected\n\n"
        event = events.publish_research("hotspots", _NOW.date())
        assert next(iterator).decode() == (
            f"id: {event.sequence}\nevent: research\n"
            'data: {"surface":"hotspots","trade_date":"2027-01-04"}\n\n'
        )
