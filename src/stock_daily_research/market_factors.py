"""Point-in-time observations for Taiwan company revenue and BTC/ETH market cards."""
from __future__ import annotations

import json
import math
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .market_sessions import is_market_session, latest_completed_session_day
from .models import TickerReport
from .taiwan_market import TPEX_MONTHLY_REVENUE_URL, TWSE_MONTHLY_REVENUE_URL

UTC = timezone.utc
FUNDING = "https://www.okx.com/api/v5/public/funding-rate-history"
DOMINANCE = "https://api.coingecko.com/api/v3/global"
FLOW = {"BTC": "https://farside.co.uk/bitcoin-etf-flow-all-data/",
        "ETH": "https://farside.co.uk/ethereum-etf-flow-all-data/"}
CARD_LABELS = {"funding": "永續合約資金費率", "etf_flow": "美國現貨 ETF 淨流入", "dominance": "全球加密市值占比"}
TW_SOURCES = {"twse": TWSE_MONTHLY_REVENUE_URL, "tpex": TPEX_MONTHLY_REVENUE_URL}


def _request(url, params=None):
    retries = Retry(total=1, status_forcelist=(429, 500, 502, 503, 504), backoff_factor=0.2,
                    respect_retry_after_header=False)
    with requests.Session() as session:
        session.mount("https://", HTTPAdapter(max_retries=retries))
        response = session.get(url, params=params, timeout=(4, 8), headers={"User-Agent": "StockDailyResearch/1.0"})
        response.raise_for_status()
        return response


def _number(value):
    if value is None or isinstance(value, bool):
        raise ValueError("missing numeric value")
    number = float(str(value).replace(",", ""))
    if not math.isfinite(number):
        raise ValueError("invalid numeric value")
    return number


def _observation(value, at, source, url, unit, *, provisional=False):
    return {"value": _number(value), "as_of": at.astimezone(UTC).isoformat(), "source": source,
            "url": url, "unit": unit, "provisional": provisional}


def fetch_funding(asset, cutoff):
    instrument = asset + "-USDT-SWAP"
    payload = _request(FUNDING, {"instId": instrument, "limit": 8}).json()
    if str(payload.get("code")) != "0":
        raise ValueError("funding unavailable")
    for row in sorted(payload["data"], key=lambda r: int(r["fundingTime"]), reverse=True):
        at = datetime.fromtimestamp(int(row["fundingTime"])/1000, UTC)
        if at <= cutoff and row.get("instId") == instrument and row.get("realizedRate") not in (None, ""):
            return _observation(_number(row["realizedRate"]) * 100, at, "OKX 已結算 · " + instrument, FUNDING, "%")
    raise ValueError("no settled funding observation")


def fetch_dominance(cutoff):
    data = _request(DOMINANCE).json()["data"]
    at = datetime.fromtimestamp(int(data["updated_at"]), UTC)
    if at > cutoff:
        raise ValueError("future dominance observation")
    result = {}
    for asset in FLOW:
        value = data["market_cap_percentage"].get(asset.lower())
        if value is not None and 0 <= _number(value) <= 100:
            result[asset] = _observation(value, at, "CoinGecko", DOMINANCE, "%")
    return result


class FlowTable(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tables = []
        self.table = self.row = self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.table = []
        elif self.table is not None and tag == "tr":
            self.row = []
        elif self.row is not None and tag in ("td", "th"):
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("th", "td") and self.cell is not None and self.row is not None:
            self.row.append("".join(self.cell).strip())
            self.cell = None
        elif tag == "tr" and self.row is not None and self.table is not None:
            self.table.append(self.row)
            self.row = None
        elif tag == "table" and self.table is not None:
            self.tables.append(self.table)
            self.table = None


def fetch_flow(asset, cutoff):
    parser = FlowTable()
    parser.feed(_request(FLOW[asset]).text)
    target = latest_completed_session_day("us", cutoff)
    results = {}
    for table in parser.tables:
        if not table or not any(row and row[-1].lower() == "total" and len(row) > 3 for row in table[:4]):
            continue
        for row in table:
            if len(row) < 4:
                continue
            try:
                day = datetime.strptime(row[0], "%d %b %Y").date()
                if not target or day > target or not is_market_session(day, "us"):
                    continue
                values = row[1:-1]
                if all(v in ("", "-", "–", "—") for v in values):
                    continue
                total = row[-1].replace("(", "-").replace(")", "")
                # The economic date is the US trading session, not Taipei's publication date.
                at = datetime.combine(day, time(0), ZoneInfo("America/New_York"))
                results[day] = _observation(total, at, "Farside Investors", FLOW[asset], "百萬美元",
                                            provisional=any(v in ("", "-", "–", "—") for v in values))
            except (ValueError, IndexError):
                continue
    if not results:
        raise ValueError("US spot ETF totals unavailable")
    return results[max(results)]


def revenue_period(label):
    raw = str(label).replace("/", "").replace("-", "").strip()
    if not raw.isdigit() or len(raw) not in (5, 6):
        return None
    try:
        return date(int(raw[:-2]) + (1911 if len(raw) == 5 else 0), int(raw[-2:]), 1)
    except ValueError:
        return None


def _store(conn, symbol, key, obs, retrieved):
    row = {**obs, "retrieved_at": retrieved.astimezone(UTC).isoformat()}
    conn.execute("""INSERT OR REPLACE INTO market_factor_observations
        (symbol, factor, as_of, retrieved_at, payload) VALUES (?,?,?,?,?)""",
        (symbol, key, row["as_of"], row["retrieved_at"], json.dumps(row, ensure_ascii=False)))
    return row


def attach_market_factors(conn: sqlite3.Connection, items: list[TickerReport], cutoff: datetime, *, online: bool):
    cutoff = cutoff.astimezone(UTC)
    target = latest_completed_session_day("us", cutoff)
    assets = {item.ticker.symbol.split("-")[0] for item in items
              if item.ticker.market == "crypto" and item.ticker.symbol in ("BTC-USD", "ETH-USD")}
    data = {}
    pending = []
    for item in items:
        symbol = item.ticker.symbol
        rows = conn.execute("""SELECT factor, payload FROM market_factor_observations
            WHERE symbol=? AND as_of<=? AND retrieved_at<=? ORDER BY as_of DESC, retrieved_at DESC""",
            (symbol, cutoff.isoformat(), cutoff.isoformat()))
        values = data[symbol] = {}
        for key, payload in rows:
            if key not in values:
                values[key] = json.loads(payload)
        tw = item.taiwan_market
        if not tw or item.ticker.market not in TW_SOURCES or not item.ticker.has_fundamentals:
            continue
        period = revenue_period(tw.revenue_month)
        if not period or period > cutoff.date() or not tw.retrieved_at or tw.retrieved_at > cutoff:
            continue
        at = datetime.combine(period, time.min, UTC)
        for key, val in (("revenue_yoy", tw.monthly_revenue_yoy_pct), ("revenue_mom", tw.monthly_revenue_mom_pct)):
            if val is not None and math.isfinite(val):
                obs = _observation(val, at, item.ticker.market.upper(), TW_SOURCES[item.ticker.market], "%")
                if key not in values or obs["as_of"] >= values[key]["as_of"]:
                    pending.append((symbol, key, obs, tw.retrieved_at))

    def needs(asset, key):
        obs = data[asset + "-USD"].get(key)
        if not obs:
            return True
        age = cutoff - datetime.fromisoformat(obs["retrieved_at"])
        if key == "etf_flow":
            return age >= timedelta(hours=1) if obs.get("provisional") or obs["as_of"][:10] != str(target) else age >= timedelta(hours=8)
        return age >= timedelta(hours=1)

    if online and assets:
        jobs = []
        with ThreadPoolExecutor(max_workers=4) as pool:
            if any(needs(asset, "dominance") for asset in assets):
                jobs.append((None, "dominance", pool.submit(fetch_dominance, cutoff)))
            for asset in sorted(assets):
                for key, getter in (("funding", fetch_funding), ("etf_flow", fetch_flow)):
                    if needs(asset, key):
                        jobs.append((asset, key, pool.submit(getter, asset, cutoff)))
            for asset, key, future in jobs:
                try:
                    result = future.result()
                    for coin, obs in ((asset, result),) if asset else result.items():
                        if coin in assets:
                            symbol = coin + "-USD"
                            old = data[symbol].get(key)
                            if old is None or obs["as_of"] >= old["as_of"]:
                                pending.append((symbol, key, obs, datetime.now(UTC)))
                except (requests.RequestException, KeyError, TypeError, ValueError, OverflowError):
                    continue

    # Complete all HTTP requests before acquiring a write lock on the shared DB.
    if pending:
        conn.execute("SAVEPOINT market_factors")
        try:
            for symbol, key, obs, retrieved in pending:
                data[symbol][key] = _store(conn, symbol, key, obs, retrieved)
        except Exception:
            conn.execute("ROLLBACK TO market_factors")
            raise
        finally:
            conn.execute("RELEASE market_factors")

    for asset in assets:
        values = data[asset + "-USD"]
        for key in CARD_LABELS:
            obs = values.get(key)
            if obs:
                age = cutoff - datetime.fromisoformat(obs["as_of"])
                overdue = obs["as_of"][:10] != str(target) if key == "etf_flow" else age > timedelta(hours=12 if key == "funding" else 24)
                values[key] = {**obs, "status": "沿用舊值" if overdue else "部分基金待公布" if obs["provisional"] else "已公布"}
    return [replace(item, market_factors=data[item.ticker.symbol]) for item in items]
