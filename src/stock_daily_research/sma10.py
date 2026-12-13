"""Independent 10MA holding-risk reference with auditable source evidence.

Nothing in this module produces an entry/add signal or changes a position.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sqlite3
import struct
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable
from uuid import uuid4

from .market_sessions import is_market_session, latest_completed_session_day, market_calendar_known
from .models import Sma10Settings, TickerConfig
from .sma10_provider import Sma10SourceError, fetch_alpha_vantage, fetch_nasdaq, fetch_yahoo

logger = logging.getLogger(__name__)
RULE_VERSION = "sma10-reduction-v1"
HISTORY_VERIFICATION_SESSIONS = 60
SMA10_BASIS_REVIEW_PCT = Decimal("0.5")
_CACHE_HOURS = 4
_DATA_ERRORS = frozenset({
    "IDENTITY_UNVERIFIED", "CORPORATE_ACTION_UNRESOLVED", "INVALID_DATE",
    "CALENDAR_UNAVAILABLE", "NON_SESSION_BAR", "DUPLICATE_DATE", "INVALID_OHLC",
})
_SPCX_FIRST_SESSION = date(2026, 6, 12)
_SPCX_IDENTITY_SOURCE = "https://www.sec.gov/Archives/edgar/data/1181412/000162828026052535/spcx-20260630.htm"


def _instrument(ticker: TickerConfig) -> tuple[str, date | None, str]:
    if ticker.symbol == "SPCX":
        return "us:SPCX:CIK0001181412", _SPCX_FIRST_SESSION, _SPCX_IDENTITY_SOURCE
    # Include the configured identity so a reused symbol does not silently
    # inherit the previous issuer's observations.
    digest = hashlib.sha256(ticker.company_name.strip().casefold().encode()).hexdigest()[:12]
    return f"us:{ticker.symbol}:{digest}", None, "Yahoo instrument metadata"


def _utc(instant: datetime) -> datetime:
    return (instant if instant.tzinfo else instant.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _save_instrument(conn: sqlite3.Connection, ticker: TickerConfig) -> tuple[str, date | None]:
    instrument_id, valid_from, identity_source = _instrument(ticker)
    conn.execute(
        """INSERT INTO sma10_instruments
           (instrument_id, symbol, company_name, market, currency, valid_from, identity_source)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(instrument_id) DO UPDATE SET company_name=excluded.company_name,
             identity_source=excluded.identity_source""",
        (instrument_id, ticker.symbol, ticker.company_name, ticker.market, ticker.currency,
         valid_from.isoformat() if valid_from else None, identity_source),
    )
    return instrument_id, valid_from


def _save_fetch(conn: sqlite3.Connection, instrument_id: str, target: date,
                source: str, retrieved_at: datetime, payload: dict[str, Any]) -> None:
    stamp = _utc(retrieved_at).isoformat()
    ok = bool(payload.get("bars")) and not payload.get("error")
    status = ("ok" if payload["bars"][-1]["date"] == target.isoformat() else "stale") if ok else "error"
    conn.execute(
        """INSERT INTO sma10_source_fetches
           (instrument_id, target_date, source, retrieved_at, status, payload_json)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (instrument_id, target.isoformat(), source, stamp, status,
         json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False)),
    )
    for bar in payload.get("bars", []):
        fingerprint = hashlib.sha256(json.dumps(bar, sort_keys=True, allow_nan=False).encode()).hexdigest()
        conn.execute(
            """INSERT OR IGNORE INTO sma10_price_observations
               (instrument_id, session_date, source, adjustment_type, open, high, low,
                close, volume, fingerprint, retrieved_at, source_reference)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (instrument_id, bar["date"], source, payload.get("basis", "UNKNOWN"),
             bar.get("open"), bar.get("high"), bar.get("low"), bar["close"],
             bar.get("volume"), fingerprint, stamp, payload.get("source_reference", "")),
        )


def _cached_fetch(conn: sqlite3.Connection, instrument_id: str, target: date, source: str,
                  known_at: datetime, *, offline: bool) -> dict[str, Any] | None:
    date_filter = "target_date<=?" if offline else "target_date=?"
    rows = conn.execute(
        f"""SELECT retrieved_at, payload_json, status FROM sma10_source_fetches
           WHERE instrument_id=? AND {date_filter} AND source=?
             AND retrieved_at<=? ORDER BY target_date DESC, retrieved_at DESC, id DESC""",
        (instrument_id, target.isoformat(), source, _utc(known_at).isoformat()),
    ).fetchall()
    for stamp, raw, status in rows:
        try:
            retrieved_at = datetime.fromisoformat(stamp)
            payload = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        payload["retrieved_at"] = stamp
        if status == "error":
            if payload.get("error") in _DATA_ERRORS:
                return payload if offline else None
            continue
        if status == "stale":
            return payload if offline else None
        if not offline and (_utc(known_at) - _utc(retrieved_at)).total_seconds() > _CACHE_HOURS * 3600:
            return None
        return payload
    return None


def _fetch(source: str, symbol: str, target: date, valid_from: date | None,
           *, require_splits: bool = False) -> dict[str, Any]:
    providers = {"yahoo": fetch_yahoo, "nasdaq": fetch_nasdaq, "alpha_vantage": fetch_alpha_vantage}
    try:
        if source == "alpha_vantage":
            payload = fetch_alpha_vantage(symbol, target, valid_from=valid_from, require_splits=require_splits)
        else:
            payload = providers[source](symbol, target, valid_from=valid_from)
        if not payload.get("bars"):
            return {"source": source, "error": "EMPTY_RESPONSE", "bars": []}
        return payload
    except Sma10SourceError as exc:
        return {"source": source, "error": str(exc), "bars": [],
                "request_count": 2 if source == "alpha_vantage" and require_splits else 1}
    except Exception:
        # Avoid logging provider URLs or optional API keys.
        logger.warning("10MA provider failed: %s %s", source, symbol)
        return {"source": source, "error": "FETCH_FAILED", "bars": [],
                "request_count": 2 if source == "alpha_vantage" and require_splits else 1}


def _complete_ohlcv(bar: dict[str, Any]) -> bool:
    for key in ("open", "high", "low", "close", "volume"):
        value = bar.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return False
        if value < 0 or (key != "volume" and value == 0):
            return False
    return bar["high"] >= max(bar["open"], bar["low"], bar["close"]) and bar["low"] <= min(bar["open"], bar["high"], bar["close"])


def _contiguous(bars: list[dict[str, Any]]) -> bool:
    if not bars:
        return False
    try:
        days = [date.fromisoformat(str(bar["date"])) for bar in bars]
    except (KeyError, TypeError, ValueError):
        return False
    if days != sorted(set(days)):
        return False
    if any(not market_calendar_known("us", day.year) or not is_market_session(day, "us") for day in days):
        return False
    present = set(days)
    cursor = days[0]
    while cursor <= days[-1]:
        if not market_calendar_known("us", cursor.year):
            return False
        if is_market_session(cursor, "us") and cursor not in present:
            return False
        cursor += timedelta(days=1)
    return True


def calculate_reference(bars: list[dict[str, Any]], *, near_pct: float = 2.0) -> dict[str, Any]:
    """Calculate from each session's own MA; preserve unknown streak origins."""
    if len(bars) < 10:
        return {"signal": "SIGNAL_UNAVAILABLE", "reason": "不足 10 個完整交易日"}
    closes = [Decimal(str(bar["close"])) for bar in bars]
    states: list[tuple[str, Decimal, Decimal]] = []
    for index in range(9, len(closes)):
        average = sum(closes[index - 9:index + 1]) / Decimal(10)
        states.append((str(bars[index]["date"]), closes[index], average))
    day, close, average = states[-1]
    previous = states[-2][2] if len(states) > 1 else None
    deviation = (close / average - Decimal(1)) * Decimal(100)
    direction = ("UP" if average > previous else "DOWN" if average < previous else "FLAT") if previous is not None else None
    below = close < average
    streak = 0
    for _day, value, mean in reversed(states):
        if (value < mean) != below:
            break
        streak += 1
    count = streak if below else 0
    exact = count == 0 or count < len(states)
    if len(states) < 3:
        signal, reason = "SIGNAL_UNAVAILABLE", "不足以確認連續狀態起點"
    elif count == 0:
        signal, reason = "ABOVE_OR_ON", "未觸發 10MA 減碼參考"
    elif count == 1 and exact:
        signal, reason = "HOLD_WATCH", "首次收盤跌破 10MA，觀察持倉風險"
    elif count == 1:
        signal, reason = "HOLD_WATCH", "至少一日收盤跌破 10MA，起點未確認"
    elif count == 2 and exact:
        signal, reason = "REDUCE_CANDIDATE", "連續兩個交易日收盤跌破 10MA，可評估持倉風險"
    else:
        signal, reason = "RISK_CONTROL", f"連續{'至少 ' if not exact else ''}{count} 日收盤跌破 10MA，持續觀察風險"
    return {
        "date": day, "close": float(close), "sma10": float(average),
        "previous_sma10": float(previous) if previous is not None else None,
        "deviation_pct": float(deviation), "sma_direction": direction,
        "consecutive_below_days": count, "streak_is_exact": exact,
        "consecutive_on_above_days": 0 if below else streak,
        "above_streak_is_exact": below or streak < len(states),
        "first_below_date": states[-count][0] if count and exact else None,
        "near_ma": abs(deviation) <= Decimal(str(near_pct)),
        "next_flat_close": float(closes[-10]), "signal": signal, "reason": reason,
    }


def suspend_reference(row: dict[str, Any]) -> None:
    row.update(signal="SIGNAL_UNAVAILABLE", near_ma=False, is_new_event=False, event_on_target_date=False)
    for key in ("sma10", "previous_sma10", "deviation_pct", "sma_direction", "next_flat_close",
                "consecutive_below_days", "streak_is_exact", "first_below_date",
                "consecutive_on_above_days", "above_streak_is_exact"):
        row.pop(key, None)


def _confirmed_close(close: float, corroborating_close: float, *, yahoo: bool) -> float:
    # Yahoo chart quotes can carry a binary32 approximation of the same price.
    # Only snap to the corroborating quote when it round-trips to that value.
    if yahoo:
        try:
            if struct.unpack("!f", struct.pack("!f", corroborating_close))[0] == close:
                return corroborating_close
        except OverflowError:
            pass
    return close


def assess_sources(symbol: str, target: date, sources: dict[str, dict[str, Any]],
                   settings: Sma10Settings, *, valid_from: date | None = None) -> dict[str, Any]:
    base: dict[str, Any] = {"symbol": symbol, "target_date": target.isoformat(),
        "quality": "FETCH_FAILED", "signal": "SIGNAL_UNAVAILABLE", "reason": "行情來源無可用資料",
        "near_ma": False, "is_new_event": False, "history_sessions": 0, "sources": []}
    if valid_from and target < valid_from:
        return {**base, "quality": "IDENTITY_UNVERIFIED", "reason": "目標日期早於此證券上市日"}
    for payload in sources.values():
        error = payload.get("error")
        if error in _DATA_ERRORS:
            quality = error if error in {"IDENTITY_UNVERIFIED", "CORPORATE_ACTION_UNRESOLVED"} else "INSUFFICIENT_HISTORY"
            return {**base, "quality": quality, "reason": "來源身分、拆股或日線資料未通過驗證"}
    usable = {name: payload for name, payload in sources.items() if payload.get("bars") and not payload.get("error")}
    base["sources"] = [{"source": name, "as_of_date": payload["bars"][-1]["date"],
                        "retrieved_at": payload.get("retrieved_at"), "basis": payload.get("basis", "UNKNOWN"),
                        "source_reference": payload.get("source_reference", "")}
                       for name, payload in sorted(usable.items())]
    if not usable:
        if any(payload.get("error") == "IDENTITY_UNVERIFIED" for payload in sources.values()):
            return {**base, "quality": "IDENTITY_UNVERIFIED", "reason": "證券身分未確認"}
        return base
    fresh = {name: payload for name, payload in usable.items()
             if payload["bars"][-1]["date"] == target.isoformat()}
    choices = fresh or usable
    primary = choices.get("yahoo") or choices.get("alpha_vantage") or choices.get("nasdaq")
    bars = list(primary["bars"])
    base.update({"history_sessions": len(bars), "as_of_date": bars[-1]["date"],
                 "close": bars[-1]["close"], "price_basis": primary.get("basis", "UNKNOWN")})
    if bars[-1]["date"] != target.isoformat():
        return {**base, "quality": "STALE_DATA", "reason": f"最新來源日為 {bars[-1]['date']}，尚未取得目標收盤"}
    if symbol == "SPCX" and not fresh.get("yahoo", {}).get("identity_verified"):
        return {**base, "quality": "IDENTITY_UNVERIFIED", "reason": "SPCX 的 SpaceX 身分未由行情來源確認"}
    authority = fresh.get("yahoo") or fresh.get("alpha_vantage")
    if not authority or not authority.get("identity_verified") or not authority.get("corporate_actions_known"):
        return {**base, "quality": "SINGLE_SOURCE", "reason": "缺少可核對身分與拆股資料的來源"}
    split_dates = sorted(str(split.get("date")) for split in authority.get("splits", []) if split.get("date"))
    if split_dates and split_dates[-1] >= bars[0]["date"]:
        split = split_dates[-1]
        # Never mix price scales around a split until a same-basis sequence is
        # independently verified. Post-split history remains safe to use.
        bars = [bar for bar in bars if bar["date"] >= split]
        base["last_split_date"] = split
        base["history_sessions"] = len(bars)
        if len(bars) < 12:
            return {**base, "quality": "CORPORATE_ACTION_UNRESOLVED", "reason": "拆股後歷史不足，暫停 10MA 參考"}
    # Start over at the last unexplained discontinuity even when both vendors
    # repeat it. Having the same close does not establish issuer continuity.
    for index in range(len(bars) - 1, 0, -1):
        before, after = Decimal(str(bars[index - 1]["close"])), Decimal(str(bars[index]["close"]))
        if abs(after - before) * 100 >= before * 40:
            bars = bars[index:]
            base["history_sessions"] = len(bars)
            if len(bars) < max(settings.history_sessions + 9, HISTORY_VERIFICATION_SESSIONS):
                return {**base, "quality": "CORPORATE_ACTION_UNRESOLVED",
                        "reason": "單日變動達 40%，拆併股或代號沿用待核對"}
            break
    if len(bars) < 12:
        return {**base, "quality": "INSUFFICIENT_HISTORY", "reason": "不足 12 個完整交易日"}
    # Sixty SMA states need nine earlier closes. Limit the streak calculation
    # to the exact input window checked against the other source.
    signal_window = settings.history_sessions + 9
    bars = bars[-max(signal_window, HISTORY_VERIFICATION_SESSIONS):]
    if not _contiguous(bars) or not all(_complete_ohlcv(bar) for bar in bars):
        return {**base, "quality": "INSUFFICIENT_HISTORY", "reason": "歷史日線缺漏或 OHLCV 未完整確認"}
    second = fresh.get("nasdaq") or (fresh.get("alpha_vantage") if authority.get("source") == "yahoo" else None)
    if not second or second["bars"][-1]["date"] != target.isoformat():
        return {**base, "quality": "SINGLE_SOURCE", "reason": "缺少同日第二來源，暫停減碼參考"}
    other = {bar["date"]: bar for bar in second["bars"]}
    if any(bar["date"] not in other for bar in bars):
        return {**base, "quality": "SINGLE_SOURCE", "reason": "第二來源歷史不完整，暫停減碼參考"}
    corroborating = [other[bar["date"]] for bar in bars]
    normalized = [
        {**bar, "close": _confirmed_close(bar["close"], alternative["close"], yahoo=primary.get("source") == "yahoo")}
        for bar, alternative in zip(bars, corroborating)
    ]
    main_average, other_average = (
        sum(Decimal(str(bar["close"])) for bar in series[-10:]) / 10
        for series in (normalized, corroborating)
    )
    # A large gap identifies series to investigate. Only verified corporate
    # actions establish whether one price series needs adjustment.
    gap_pct = abs(main_average - other_average) / max(main_average, other_average) * 100
    review_basis = gap_pct > SMA10_BASIS_REVIEW_PCT
    base.update(
        comparison_sma_gap_pct=round(float(gap_pct), 6),
        comparison_basis_review=review_basis,
        comparison_sma10=[
            {"source": str(payload.get("source")), "basis": payload.get("basis", "UNKNOWN"),
             "average": float(average)}
            for payload, average in ((primary, main_average), (second, other_average))
        ],
    )
    tolerance = Decimal(str(settings.tolerance_usd))
    if review_basis or any(abs(Decimal(str(bar["close"])) - Decimal(str(alternative["close"]))) > tolerance
           for bar, alternative in zip(normalized, corroborating)):
        reason = (
            f"雙來源 10MA 相差 {gap_pct:.2f}%，價格口徑待核對，暫停減碼參考"
            if review_basis else "同日收盤價來源衝突，暫停減碼參考"
        )
        return {**base, "quality": "SOURCE_CONFLICT", "reason": reason}
    reference = calculate_reference(normalized[-signal_window:], near_pct=settings.near_pct)
    alternative = calculate_reference(corroborating[-signal_window:], near_pct=settings.near_pct)
    if any(reference[key] != alternative[key] for key in ("signal", "consecutive_below_days", "streak_is_exact")):
        return {**base, "quality": "SOURCE_CONFLICT", "reason": "兩個來源對跌破 10MA 的判定不同，暫停減碼參考"}
    if any(reference[key] != alternative[key] for key in ("consecutive_on_above_days", "above_streak_is_exact")):
        reference.update(consecutive_on_above_days=None, above_streak_is_exact=None)
    return {**base, **reference, "quality": "VERIFIED", "comparison_sessions": len(bars),
            "price_basis": primary.get("basis", "UNKNOWN"), "rule_version": RULE_VERSION}


def _record_episode(conn: sqlite3.Connection, instrument_id: str, row: dict[str, Any],
                    target: date, instant: datetime, *, allow_new: bool) -> bool:
    if not allow_new or row.get("signal") != "REDUCE_CANDIDATE" or not row.get("first_below_date"):
        return False
    # A provider correction can shift the inferred first-below date. Keep the
    # original audit record without raising a second event for the same spell.
    existing = conn.execute(
        """SELECT 1 FROM sma10_signal_episodes WHERE instrument_id=? AND rule_version=?
           AND signal_date BETWEEN ? AND ? LIMIT 1""",
        (instrument_id, RULE_VERSION, row["first_below_date"], target.isoformat()),
    ).fetchone()
    if existing:
        return False
    cursor = conn.execute(
        """INSERT OR IGNORE INTO sma10_signal_episodes
           (instrument_id, first_below_date, signal_date, rule_version, created_at)
           VALUES (?, ?, ?, ?, ?)""",
        (instrument_id, row["first_below_date"], target.isoformat(), RULE_VERSION, _utc(instant).isoformat()),
    )
    return cursor.rowcount == 1


def _reserve_alpha_quota(conn: sqlite3.Connection, symbol: str, instant: datetime, count: int) -> bool:
    """Reserve requests atomically across scheduler and manual invocations."""
    # The caller has not started save_report's research-state transaction yet.
    # Commit any earlier provider-cache writes before taking a short quota lock.
    if conn.in_transaction:
        conn.commit()
    stamp = _utc(instant).isoformat()
    day = _utc(instant).date().isoformat()
    try:
        conn.execute("BEGIN IMMEDIATE")
        used = conn.execute("SELECT COUNT(*) FROM sma10_alpha_quota WHERE quota_day=?", (day,)).fetchone()[0]
        if used + count > 20:
            conn.rollback()
            return False
        conn.executemany("INSERT INTO sma10_alpha_quota(quota_day, symbol, reserved_at) VALUES (?, ?, ?)",
                         [(day, symbol, stamp)] * count)
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise


def _stability(conn: sqlite3.Connection, target: date, settings: Sma10Settings,
               known_at: datetime) -> dict[str, Any]:
    sessions: list[date] = []
    cursor = target
    while len(sessions) < 5:
        if not market_calendar_known("us", cursor.year):
            break
        if is_market_session(cursor, "us"):
            sessions.append(cursor)
        cursor -= timedelta(days=1)
    checks: list[dict[str, str]] = []
    for day in sessions:
        candidates = conn.execute(
            """SELECT status, requested_count, verified_count, results_json FROM sma10_runs
               WHERE target_date=? AND generated_at<=? ORDER BY generated_at DESC, rowid DESC""",
            (day.isoformat(), _utc(known_at).isoformat()),
        ).fetchall()
        status = "PENDING"
        for stored in candidates:
            try:
                previous = json.loads(stored[3])
                if previous.get("live_session") is not True:
                    continue
                same_scope = ({row.get("symbol") for row in previous.get("rows", [])} == set(settings.symbols)
                              and set(previous.get("priority_symbols", [])) == set(settings.priority_symbols)
                              and previous.get("rule_version") == RULE_VERSION
                              and previous.get("settings") == _settings_snapshot(settings)
                              and previous.get("history_covered_count") == len(settings.symbols))
            except (TypeError, ValueError, AttributeError):
                same_scope = False
            status = ("PASS" if stored[0] in {"SUCCESS", "REUSED"} and same_scope
                      and stored[1] == len(settings.symbols) and stored[2] == stored[1] else "INCOMPLETE")
            break
        checks.append({"date": day.isoformat(), "status": status})
    return {"required_sessions": 5, "passed_sessions": sum(row["status"] == "PASS" for row in checks),
            "complete": len(checks) == 5 and all(row["status"] == "PASS" for row in checks),
            "sessions": checks}


def _same_reference(left: list[dict[str, Any]], right: list[dict[str, Any]]) -> bool:
    keys = ("symbol", "as_of_date", "close", "sma10", "previous_sma10", "deviation_pct",
            "sma_direction", "consecutive_below_days", "streak_is_exact", "first_below_date",
            "near_ma", "signal", "quality", "price_basis", "comparison_sessions",
            "consecutive_on_above_days", "above_streak_is_exact", "comparison_sma_gap_pct")
    def signature(rows: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
        return sorted(tuple(row.get(key) for key in keys) + (tuple(sorted(
            (source.get("source"), source.get("as_of_date"), source.get("basis"))
            for source in row.get("sources", []))),) for row in rows)
    return signature(left) == signature(right)


def _settings_snapshot(settings: Sma10Settings) -> dict[str, Any]:
    return {"near_pct": settings.near_pct, "tolerance_usd": settings.tolerance_usd,
            "history_sessions": settings.history_sessions}


def _conflicts_to_retry(conn: sqlite3.Connection, target: date, known_at: datetime) -> set[str]:
    candidates = conn.execute(
        """SELECT results_json FROM sma10_runs WHERE target_date=? AND generated_at<=?
           ORDER BY generated_at DESC, rowid DESC""",
        (target.isoformat(), _utc(known_at).isoformat()),
    )
    for (raw,) in candidates:
        try:
            previous = json.loads(raw)
            if previous.get("live_session") is True:
                return {row["symbol"] for row in previous["rows"] if row.get("quality") == "SOURCE_CONFLICT"}
        except (ValueError, TypeError, AttributeError, KeyError):
            continue
    return set()


def build_sma10_monitor(conn: sqlite3.Connection, tickers: list[TickerConfig], settings: Sma10Settings,
                        report_date: date, known_at: datetime, *, online: bool,
                        current_report: bool, max_workers: int = 3,
                        clock: Callable[[], datetime] | None = None) -> dict[str, Any]:
    if not settings.enabled:
        return {}
    clock = clock or (lambda: datetime.now(timezone.utc))
    target = latest_completed_session_day("us", known_at)
    if target is None:
        return {"status": "FAILED", "report_date": report_date.isoformat(), "target_date": None, "requested_count": len(settings.symbols),
                "verified_count": 0, "priority_symbols": list(settings.priority_symbols),
                "rows": [{"symbol": symbol, "quality": "CALENDAR_UNAVAILABLE", "signal": "SIGNAL_UNAVAILABLE",
                          "reason": "美股交易日曆未確認"} for symbol in settings.symbols]}
    by_symbol = {ticker.symbol: ticker for ticker in tickers}
    ordered = sorted(settings.symbols, key=lambda symbol: (symbol not in settings.priority_symbols, settings.symbols.index(symbol)))
    identities: dict[str, tuple[str, date | None]] = {}
    observations: dict[str, dict[str, dict[str, Any]]] = {symbol: {} for symbol in ordered}
    pending: list[tuple[str, str, date | None]] = []
    fetched_payloads: list[tuple[str, str, datetime, dict[str, Any]]] = []
    conflicts = _conflicts_to_retry(conn, target, known_at) if online else set()
    for symbol in ordered:
        ticker = by_symbol[symbol]
        instrument_id, valid_from, _identity_source = _instrument(ticker)
        identities[symbol] = (instrument_id, valid_from)
        for source in ("yahoo", "nasdaq"):
            cached = (None if symbol in conflicts else
                      _cached_fetch(conn, instrument_id, target, source, known_at, offline=not online))
            if cached:
                observations[symbol][source] = cached
            elif online and (not valid_from or target >= valid_from):
                pending.append((symbol, source, valid_from))
    # No SQLite connection crosses threads. All network results are written by
    # the calling thread after the request completes.
    if pending:
        with ThreadPoolExecutor(max_workers=max(1, min(max_workers, 4))) as executor:
            futures = {executor.submit(_fetch, source, symbol, target, valid_from): (symbol, source)
                       for symbol, source, valid_from in pending}
            for future in as_completed(futures):
                symbol, source = futures[future]
                payload = future.result()
                retrieved_at = clock()
                payload["retrieved_at"] = retrieved_at.isoformat()
                fetched_payloads.append((symbol, source, retrieved_at, payload))
                if not payload.get("bars") and payload.get("error") not in _DATA_ERRORS:
                    cached = _cached_fetch(conn, identities[symbol][0], target, source, retrieved_at, offline=True)
                    observations[symbol][source] = cached or payload
                else:
                    observations[symbol][source] = payload
    if online and settings.alpha_vantage_enabled and os.getenv("ALPHA_VANTAGE_API_KEY", "").strip():
        for symbol in ordered:
            if all(observations[symbol].get(source, {}).get("bars")
                   and observations[symbol][source]["bars"][-1]["date"] == target.isoformat()
                   for source in ("yahoo", "nasdaq")):
                continue
            yahoo = observations[symbol].get("yahoo", {})
            nasdaq = observations[symbol].get("nasdaq", {})
            yahoo_fresh = bool(yahoo.get("bars") and yahoo["bars"][-1]["date"] == target.isoformat())
            nasdaq_fresh = bool(nasdaq.get("bars") and nasdaq["bars"][-1]["date"] == target.isoformat())
            require_splits = not yahoo_fresh and nasdaq_fresh
            cached = (None if symbol in conflicts else
                      _cached_fetch(conn, identities[symbol][0], target, "alpha_vantage", clock(), offline=False))
            if cached and (not require_splits or cached.get("corporate_actions_known")):
                observations[symbol]["alpha_vantage"] = cached
                continue
            if not _reserve_alpha_quota(conn, symbol, clock(), 2 if require_splits else 1):
                break
            payload = _fetch("alpha_vantage", symbol, target, identities[symbol][1],
                             require_splits=require_splits)
            retrieved_at = clock()
            payload["retrieved_at"] = retrieved_at.isoformat()
            fetched_payloads.append((symbol, "alpha_vantage", retrieved_at, payload))
            observations[symbol]["alpha_vantage"] = payload
            if payload.get("error") in {"QUOTA_OR_CAPABILITY", "RATE_LIMIT", "HTTP_401", "HTTP_403"}:
                break
    elif not online and settings.alpha_vantage_enabled:
        for symbol, payloads in observations.items():
            if all(payloads.get(source, {}).get("bars")
                   and payloads[source]["bars"][-1]["date"] == target.isoformat()
                   for source in ("yahoo", "nasdaq")):
                continue
            cached = _cached_fetch(conn, identities[symbol][0], target, "alpha_vantage", known_at, offline=True)
            if cached:
                payloads["alpha_vantage"] = cached
    # Only acquire the database writer after all bounded network requests have
    # finished, so the local Save API is not blocked during fetches.
    for symbol in ordered:
        _save_instrument(conn, by_symbol[symbol])
    for symbol, source, retrieved_at, payload in fetched_payloads:
        _save_fetch(conn, identities[symbol][0], target, source, retrieved_at, payload)
    expired_report_day = False
    if current_report:
        finished = clock()
        report_zone = known_at.tzinfo or timezone.utc
        expired_report_day = finished.astimezone(report_zone).date() != report_date
        completed = latest_completed_session_day("us", finished)
        if not expired_report_day and completed is not None and completed > target:
            # The market closed while requests were running. Keep the dated
            # observations but do not emit a signal for the previous session.
            target = completed
    rows = []
    for symbol in settings.symbols:
        ticker = by_symbol[symbol]
        instrument_id, valid_from = identities[symbol]
        row = assess_sources(symbol, target, observations[symbol], settings, valid_from=valid_from)
        if expired_report_day:
            row.update(quality="STALE_DATA", reason="報表日期已過，請等待重新產生")
            suspend_reference(row)
        row["company_name"] = ticker.company_name
        row["priority"] = symbol in settings.priority_symbols
        row["position_status"] = ticker.position.status
        event_cutoff = clock() if current_report else known_at
        row["is_new_event"] = _record_episode(conn, instrument_id, row, target, event_cutoff,
                                               allow_new=current_report)
        row["event_on_target_date"] = bool(row.get("signal") == "REDUCE_CANDIDATE" and conn.execute(
            """SELECT 1 FROM sma10_signal_episodes
               WHERE instrument_id=? AND signal_date=? AND rule_version=? AND created_at<=? LIMIT 1""",
            (instrument_id, target.isoformat(), RULE_VERSION, _utc(event_cutoff).isoformat())).fetchone())
        rows.append(row)
    verified = sum(row.get("quality") == "VERIFIED" for row in rows)
    history_covered = sum(row.get("quality") == "VERIFIED"
                          and row.get("comparison_sessions", 0) >= HISTORY_VERIFICATION_SESSIONS for row in rows)
    current_closes = sum(row.get("as_of_date") == target.isoformat() for row in rows)
    prior = conn.execute("""SELECT results_json FROM sma10_runs WHERE target_date=?
                            AND generated_at<=? AND status IN ('SUCCESS','REUSED')
                            ORDER BY generated_at DESC, rowid DESC LIMIT 1""",
                         (target.isoformat(), _utc(known_at).isoformat())).fetchone()
    reused = False
    if prior:
        try:
            previous = json.loads(prior[0])
            reused = (previous.get("rule_version") == RULE_VERSION
                      and previous.get("settings") == _settings_snapshot(settings)
                      and _same_reference(rows, previous.get("rows", [])))
        except (TypeError, ValueError, AttributeError):
            reused = False
    status = (("REUSED" if reused else "SUCCESS") if verified == len(rows) and history_covered == len(rows)
              else ("DEGRADED" if current_closes else "FAILED"))
    run_id = uuid4().hex
    result = {"run_id": run_id, "generated_at": _utc(clock()).isoformat(),
              "report_date": report_date.isoformat(), "target_date": target.isoformat(),
              "status": status, "requested_count": len(rows), "verified_count": verified,
              "current_close_count": current_closes, "history_covered_count": history_covered,
              "live_session": current_report, "priority_symbols": list(settings.priority_symbols),
              "near_pct": settings.near_pct, "rule_version": RULE_VERSION,
              "settings": _settings_snapshot(settings), "rows": rows}
    conn.execute("""INSERT INTO sma10_runs (run_id, report_date, target_date, generated_at, status,
                    requested_count, verified_count, results_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                 (run_id, report_date.isoformat(), target.isoformat(), result["generated_at"], status,
                  len(rows), verified, json.dumps(result, ensure_ascii=False, sort_keys=True, allow_nan=False)))
    result["stability"] = (_stability(conn, target, settings, clock()) if current_report else
                           {"required_sessions": 5, "passed_sessions": 0, "complete": False,
                            "sessions": [], "historical_unavailable": True})
    conn.execute("UPDATE sma10_runs SET results_json=? WHERE run_id=?",
                 (json.dumps(result, ensure_ascii=False, sort_keys=True, allow_nan=False), run_id))
    conn.commit()
    return result
