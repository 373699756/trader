"""Isolated desktop check for shared news, with no data directory or external supplier."""

from __future__ import annotations

import shutil
import threading
from dataclasses import replace
from datetime import datetime

from werkzeug.serving import make_server

from scripts.recommendation.web.browser_session import ChromeSession
from tests.helpers.recommendation import desktop_dashboard
from tests.helpers.recommendation.market_data import BuildMarketQuote
from tests.helpers.shared.web_contract import BuildWebFreeze
from trader.bootstrap import OpenExternalHttp
from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import UnifiedFreezeQueries
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.runtime.schedule import SHANGHAI
from trader.recommendation.domain.evidence.hotspots import HotspotSnapshot, HotspotStock, HotspotTheme, HotspotView
from trader.recommendation.domain.evidence.seat_review import ReviewSeat, SeatReview
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.selection.current import ResearchCurrent, ResearchQuote
from trader.recommendation.domain.selection.originals import (
    OriginalSeat,
    SeatQuote,
    SelectionClose,
    SelectionOriginal,
    SelectionView,
)
from trader.web import CreateApp


def CheckDesktopResearch() -> None:
    binary = shutil.which("google-chrome") or shutil.which("chromium")
    if binary is None:
        raise RuntimeError("Chrome required")
    history = desktop_dashboard._BrowserHistory()
    history.state = "ready"
    services, _ = desktop_dashboard._browser_services(history)
    now = datetime.now(SHANGHAI).replace(hour=14, minute=0, second=0, microsecond=0)
    url = "https://static.sse.com.cn/fixture.pdf"
    theme = HotspotTheme("晶圆代工", url, (
        HotspotStock("688981", "中芯国际", url + "#page=3"),
        HotspotStock("688347", "华虹公司", url + "#page=43"),
    ))
    snapshot = HotspotSnapshot(now, (theme,), "关注产业链披露。", "注意尾盘波动。")
    view = HotspotView("current", snapshot)
    unavailable = False
    hold = threading.Event()
    held = threading.Event()
    release = threading.Event()
    locked = now.replace(minute=50)
    seat = OriginalSeat(
        2, "688981", "中芯国际", Board.STAR, "测试原榜 <img src=x>", "注意披露时点", url, 50, locked, locked, "fixture",
        "a" * 64, True,
    )
    original = SelectionOriginal(
        Strategy.TOMORROW, locked, "scan", "final", "current", 5, 4, 4, 1,
        "b" * 64, "c" * 64, "d" * 64, "e" * 64, (seat,),
        (SeatQuote(1, "600002", 11, locked, locked, "fixture", True),),
    )
    after_lock = locked.replace(minute=51)
    close_at = now.replace(hour=15, second=3)
    quote = replace(
        BuildMarketQuote(seat.code), name=seat.name, board=seat.board, price=60, previous_close=50,
        source_time=after_lock, received_time=after_lock,
    )
    closing = SelectionClose(Strategy.TOMORROW, original.digest, close_at, close_at, (
        SeatQuote(seat.rank, seat.code, 59.20, close_at, close_at, "fixture", False),
    ))
    quotes: tuple[ResearchQuote, ...] = ()
    closes: tuple[SelectionClose, ...] = ()
    after_close = False
    local = replace(BuildWebFreeze(), trade_date=now.date(), observed_at=now)
    local = replace(local, items=(replace(local.items[0], risk_codes=("high_volatility",)),))
    index = UnifiedFreezeIndex()
    assert index.publish(local, expected_version=None).accepted
    seat_id = ReviewSeat("v2", Strategy.TOMORROW, local.version, 1, local.items[0].code)
    advisory = SeatReview(seat_id, now, "pending_verification", "high_volatility", "本地风险仍待核实")

    class Clock:
        def now(self) -> datetime:
            return now

    queries = UnifiedFreezeQueries(index, UnifiedFreezeDraftIndex(), history, Clock())

    def read_current() -> ResearchCurrent:
        if hold.is_set():
            held.set()
            if not release.wait(8):
                raise RuntimeError("fixture timeout")
            return ResearchCurrent(SelectionView(now.date()))
        if unavailable:
            raise ValueError("fixture-private")
        selection = SelectionView(
            now.date(), (original,) if not after_close or closes else (),
            () if after_close else ((Strategy.D25, "scan_incomplete"),), closes, after_close=after_close,
        )
        return ResearchCurrent(selection, quotes=quotes, reviews=(advisory,))

    primary = services.profiles["v2"]
    services = replace(services, profiles={
        **{name: replace(lane, queries=queries) for name, lane in services.profiles.items()},
        "v2": replace(primary, queries=queries, read_hotspots=lambda: view, read_research=read_current),
    })
    server = make_server("127.0.0.1", 0, CreateApp(services=services), threaded=True)
    worker = threading.Thread(target=server.serve_forever, name="research-fixture", daemon=True)
    worker.start()
    try:
        with ChromeSession(binary, desktop_dashboard._free_port(), open_http=OpenExternalHttp) as browser:
            browser.set_viewport(1280, 720)
            browser.navigate(f"http://127.0.0.1:{server.server_port}/")

            def check(test: str) -> None:
                script = 'const panel = document.querySelector("#market-hotspots"); return Boolean(panel && (' + test + '));'
                desktop_dashboard._wait(lambda: browser.execute(script), test)

            def click(selector: str) -> None:
                browser.execute(f'document.querySelector("{selector}").click();')

            check('panel.querySelectorAll("a").length === 3 && document.querySelector("#stream-status").textContent === "实时"')
            check('panel.innerText.includes("中芯国际（688981）") && panel.innerText.includes("华虹公司（688347）")')
            check('panel.scrollWidth <= panel.clientWidth && panel.querySelector("a").rel === "noopener noreferrer"')
            check('document.querySelector("#table-body .research-hint")')
            click("#table-body tr[data-code]")
            check('document.querySelector("#drawer-content .research-hint").innerText.includes("波动率偏高")')
            check('!document.querySelector("#drawer-content .research-hint a")')
            previous = browser.execute('return document.querySelector("#table-body .review-status").textContent;')
            unavailable = True
            click("#refresh-button")
            check('!document.querySelector(".research-hint")')
            assert previous and previous == browser.execute('return document.querySelector("#table-body .review-status").textContent;')
            unavailable = False
            click("#drawer-close")
            click("#refresh-button")
            check('document.querySelector("#table-body .research-hint")')
            for selector in ("[data-strategy=d25]", "[data-profile=v1]", "[data-profile=v3]", "[data-profile=v5]",
                             "[data-profile=v2]", "[data-strategy=tomorrow]"):
                click(selector)
                check('!panel.hidden && panel.querySelectorAll("dt").length === 3')
                if selector == "[data-profile=v3]":
                    check('!document.querySelector(".research-hint")')
            click("[data-strategy=long]")
            check("panel.hidden")
            click("[data-strategy=tomorrow]")
            check('!panel.hidden && !document.querySelector("#date-picker-button").disabled')
            click("#date-picker-button")
            click("#date-calendar-previous")
            check('document.querySelector(".date-calendar-day.has-freeze")')
            click(".date-calendar-day.has-freeze")
            check('panel.hidden && document.querySelector("#recommendation-table.is-history")')
            selected = browser.execute('return document.getElementById("date-picker-label").textContent;')
            click("[data-source=gpt]")
            check('!panel.hidden && document.querySelectorAll("#research-current th").length === 11')
            check('["summary-band","input-quality-status","six-seat-status","publication-status","date-control",'
                  '"strategy-description","funnel-meta"].every(id => document.getElementById(id).getClientRects().length)')
            check('document.querySelector("#six-seat-status").innerText === "1 / 6 只"')
            check('document.querySelector("#publication-status").innerText === "当日原榜已锁定"')
            check('document.querySelector("#funnel-meta").innerText.includes("锁榜前涨停剔除 1")')
            check('document.querySelector("#research-current tbody td").innerText === "2"')
            check('document.querySelector("#date-picker-button").disabled && document.querySelector("#date-picker-label").hidden')
            check('document.querySelector("#research-current").innerText.includes("独立选股")')
            check('document.querySelector("#research-current").innerText.includes("曾 ST 状态未核实")')
            check('!document.querySelector("#research-current img")')
            click("[data-strategy=d25]")
            check('document.querySelector("#research-current").innerText.includes("全市场初筛未完成")')
            check('document.querySelector("#publication-status").innerText === "全市场初筛未完成"')
            check('document.querySelector("#six-seat-status").innerText === "待选股"')
            click("[data-strategy=tomorrow]")
            click("#research-current tr[data-code]")
            check('document.querySelector("#drawer-content").innerText.includes("注意披露时点")')
            browser.execute(f"window.actualNow = Date.now; Date.now = () => {int(after_lock.timestamp() * 1000)};")
            quotes = (ResearchQuote(quote, "current", True),)
            primary.events.publish_research("current", now.date())
            check('document.querySelector("#research-current").innerText.includes("涨停，暂停推荐")')
            check('document.querySelector("#drawer-content").innerText.includes("暂停推荐")')
            quotes = ()
            after_close = True
            # Cross 15:00 without a stream event. A failed refresh must not retain the intraday rows.
            unavailable = True
            browser.execute(f"Date.now = () => {int(close_at.timestamp() * 1000)};")
            check('document.querySelector("#input-quality-status").innerText === "刷新失败"')
            check('document.querySelector("#research-current").hidden && !document.querySelector("#research-current tbody tr")')
            browser.execute("Date.now = window.actualNow; delete window.actualNow;")
            unavailable = False
            click("#refresh-button")
            check('document.querySelector("#publication-status").innerText === "今日未冻结"')
            check('document.querySelector("#research-current").hidden && !document.querySelector("#research-current tbody tr")')
            check('document.querySelector("#detail-drawer").getAttribute("aria-hidden") === "true"')
            check('document.querySelector("#six-seat-status").innerText === "暂无推荐"')
            check('document.querySelector("[data-source=gpt]").getClientRects().length')
            closes = (closing,)
            primary.events.publish_research("current", now.date())
            check('document.querySelector("#publication-status").innerText === "收盘价已冻结"')
            check('document.querySelector("#input-quality-status").innerText === "收盘价已确认"')
            check('document.querySelector("#research-current [data-field=price]").innerText.includes("59.20")')
            click("#research-current tr[data-code]")
            check('document.querySelector("#drawer-content").innerText.includes("冻结收盘价 59.20")')
            check('!document.querySelector("#drawer-content").innerText.includes("尚无可核实的当日报价")')
            click("#drawer-close")
            click("[data-strategy=d25]")
            check('document.querySelector("#research-current").hidden && !document.querySelector("#research-current tbody tr")')
            check('document.querySelector("#publication-status").innerText === "今日未冻结"')
            check('document.querySelector("#six-seat-status").innerText === "暂无推荐"')
            click("[data-strategy=tomorrow]")
            check('!document.querySelector("#research-current").hidden')
            unavailable = True
            click("#refresh-button")
            check('document.querySelector("#input-quality-status").innerText.includes("刷新失败")')
            check('document.querySelector("#research-current").innerText.includes("中芯国际")')
            unavailable = False
            primary.events.publish_resync("base_mismatch")
            check('!document.querySelector("#input-quality-status").innerText.includes("刷新失败")')
            hold.set()
            click("#refresh-button")
            assert held.wait(4)
            click("[data-profile=v2]")
            hold.clear()
            release.set()
            check('panel.hidden && document.querySelector("#research-current").hidden')
            check('!document.querySelector("#date-picker-button").disabled && !document.querySelector("#summary-band").innerText.includes("GPT")')
            assert selected and selected == browser.execute('return document.getElementById("date-picker-label").textContent;')
            click("#date-today-button")
            check('!panel.hidden && document.querySelector("#stream-status").textContent === "实时"')
            view = HotspotView("stale", snapshot, "timeout")
            primary.events.publish_research("hotspots", now.date())
            check('panel.innerText.includes("14:00 更新 · 已过期") && panel.querySelectorAll("a").length === 3')
            for count in (1, 0):
                topic = replace(theme, stocks=theme.stocks[:count], name="<img src=x onerror=alert(1)>")
                view = HotspotView("current", replace(snapshot, themes=(topic,)))
                click("#refresh-button")
                check(f'panel.querySelectorAll("a").length === {count + 1} && !panel.querySelector("img")')
            view = HotspotView("unavailable", None, "news_context_unavailable")
            click("#refresh-button")
            check('panel.innerText.includes("热点分析未启用，尚未接入可核验的新闻来源") && !panel.querySelector("a")')
            view = HotspotView("unavailable", None)
            click("#refresh-button")
            check('panel.innerText.includes("今日暂无可靠热点") && !panel.querySelector("a")')
            check("!window.TraderDashboardDiagnostics.snapshot().browserErrors.length")

            # A fresh page must be able to show D25 alone without an intraday quote or Tomorrow list.
            original = replace(original, strategy=Strategy.D25)
            closes = (replace(closing, strategy=Strategy.D25, original_digest=original.digest),)
            browser.navigate(f"http://127.0.0.1:{server.server_port}/?startup=close")
            check('location.search === "?startup=close" && document.querySelector("#stream-status").textContent === "实时"')
            click("[data-source=gpt]")
            check('document.querySelector("#publication-status").innerText === "今日未冻结"')
            check('document.querySelector("#research-current").hidden && !document.querySelector("#research-current tbody tr")')
            click("[data-strategy=d25]")
            check('document.querySelector("#publication-status").innerText === "收盘价已冻结"')
            check('document.querySelector("#research-current [data-field=price]").innerText.includes("59.20")')
            check('document.querySelector("#research-current [data-field=price] time").innerText === "15:00:03"')
            check("!window.TraderDashboardDiagnostics.snapshot().browserErrors.length")
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        worker.join(5)
        if worker.is_alive():
            raise RuntimeError("research fixture server did not stop")


if __name__ == "__main__":
    CheckDesktopResearch()
    print("Desktop research fixture passed")
