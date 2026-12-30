"""Project an immutable, verified daily publication into M-2-M bars."""

from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from trader.download.infra.v8_panel import ReadV8DailyPanel, V8DailyRow
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.domain.v8 import V8_WINDOW, V8Bar


@dataclass(frozen=True, slots=True)
class V8Panel:
    trade_date: date
    observed_at: datetime
    source_hash: str
    rows: tuple[V8Bar, ...]


def _bar(row: V8DailyRow) -> V8Bar:
    return V8Bar(
        trade_date=row.trade_date,
        ts_code=row.ts_code,
        open=row.open,
        high=row.high,
        low=row.low,
        close=row.close,
        pre_close=row.pre_close,
        pct_chg=row.pct_chg,
        vol=row.vol,
        amount=row.amount,
        vwap=row.vwap,
        turnover_rate=row.turnover_rate,
        turnover_rate_f=row.turnover_rate_f,
        volume_ratio=row.volume_ratio,
        pe_ttm=row.pe_ttm,
        pb=row.pb,
        ps_ttm=row.ps_ttm,
        net_mf_amount=row.net_mf_amount,
        buy_sm_amount=row.buy_sm_amount,
        buy_lg_amount=row.buy_lg_amount,
        buy_elg_amount=row.buy_elg_amount,
        industry=row.industry,
        float_market_cap=row.float_market_cap,
    )


def ReadV8Panel(
    history_root: Path, *, factors_path: Path, sqlite_policy: SQLiteIoPolicy,
    trade_dates: tuple[date, ...], as_of: datetime, industries: tuple[tuple[str, str], ...],
    intraday: bool = False,
) -> V8Panel:
    if len(trade_dates) != (V8_WINDOW - 1 if intraday else V8_WINDOW):
        raise ValueError("v8_model_window_invalid")
    receipt, rows = ReadV8DailyPanel(
        history_root, factors_path=factors_path, sqlite_policy=sqlite_policy,
        trade_dates=trade_dates, as_of=as_of, industries=industries, intraday=intraday,
    )
    if receipt.trade_date != trade_dates[-1] or receipt.observed_at > as_of:
        raise ValueError("v8_panel_not_visible")
    return V8Panel(
        trade_date=receipt.trade_date,
        observed_at=receipt.observed_at,
        source_hash=receipt.source_hash,
        rows=tuple(_bar(row) for row in rows),
    )


__all__ = [
    "ReadV8Panel",
    "V8Panel",
]
