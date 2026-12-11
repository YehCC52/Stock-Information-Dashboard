"""Use a declared position basis and documented splits to compare shares and prices."""
from dataclasses import replace
from datetime import date
from math import prod

from .models import PositionConfig, TickerConfig, TickerReport


def position_on_price_date(item: TickerReport) -> TickerReport:
    ticker = item.ticker
    position = ticker.position
    if not ticker.stock_splits or position.status != "holding":
        return item
    raw_date = item.valuation.metrics.get("price_history_as_of_date") if item.valuation else None
    try:
        price_day = date.fromisoformat(str(raw_date)[:10])
    except ValueError:
        unresolved = replace(ticker, position=replace(position, avg_cost=None, shares=None, stop_loss=None),
                             position_basis_original=ticker.position_basis_original or position,
                             position_basis_note="持倉計價日期待核對，收盤日期未確認。")
        return replace(item, ticker=unresolved)
    return replace(item, ticker=position_on_date(ticker, price_day))


def position_on_date(ticker: TickerConfig, price_day: date) -> TickerConfig:
    position = ticker.position
    if not ticker.stock_splits or position.status != "holding":
        return ticker
    effective = [event for event in ticker.stock_splits if event.first_session <= price_day]
    if not effective:
        if not position.basis_date or position.basis_date <= price_day:
            return ticker
    if not position.basis_date or position.basis_date > price_day:
        # An undated override may already be split-adjusted. Preserve the input at
        # rest and suppress incomparable holding quantities in the projection.
        adjusted = replace(position, avg_cost=None, shares=None, stop_loss=None)
        note = "持倉計價日期待核對，暫停此部位的損益與曝險估算。"
    else:
        events = [event for event in effective if event.first_session > position.basis_date]
        if not events:
            return ticker
        ratio = prod(event.ratio for event in events)
        adjusted = replace(position,
                           shares=position.shares * ratio if position.shares is not None else None,
                           avg_cost=position.avg_cost / ratio if position.avg_cost is not None else None,
                           stop_loss=position.stop_loss / ratio if position.stop_loss is not None else None,
                           basis_date=events[-1].first_session)
        note = f"已依 {events[-1].first_session} 拆併股換算，股數倍率 {ratio:g}，總成本守恆。"
    return replace(ticker, position=adjusted, position_basis_note=note,
                   position_basis_original=ticker.position_basis_original or position)


def merge_position(ticker: TickerConfig, override: PositionConfig | None) -> TickerConfig:
    if override is None:
        return ticker
    raw = ticker.position
    # Project untouched YAML fields into the same units as a dated SQLite edit.
    base = position_on_date(ticker, override.basis_date).position if override.basis_date else raw
    unchanged_units = all(getattr(override, field) in (None, getattr(raw, field))
                          for field in ("shares", "avg_cost", "stop_loss"))
    basis = override.basis_date or (raw.basis_date if unchanged_units else None)
    fields = {field: getattr(override, field) if getattr(override, field) is not None else getattr(base, field)
              for field in ("shares", "avg_cost", "stop_loss", "portfolio_weight", "position_size")}
    return replace(ticker, position_basis_original=raw if ticker.stock_splits else None,
                   position=replace(base, **fields, status=override.status or base.status,
                                             sector=override.sector or base.sector, basis_date=basis))
