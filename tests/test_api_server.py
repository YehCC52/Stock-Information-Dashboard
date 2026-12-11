import pytest

from stock_daily_research.api_server import (
    DEFAULT_DB_PATH,
    MAX_CONTENT_LENGTH,
    _local_token_allowed,
    _origin_allowed,
    _parse_content_length,
    _resolved_db_path,
    normalize_research_state_payload,
)


def test_normalize_research_state_payload_accepts_api_wrapper() -> None:
    payload = normalize_research_state_payload({
        "research_state": {
            "NVDA": {"thesis_state": "active"},
            "MSFT": {"tag": "core"},
        }
    })

    assert payload["version"] == 1
    assert payload["tickers"]["NVDA"]["thesis_state"] == "active"
    assert payload["tickers"]["MSFT"]["tag"] == "core"


def test_normalize_research_state_payload_accepts_export_shape() -> None:
    original = {"version": 1, "tickers": {"NVDA": {"tag": "ai"}}}

    assert normalize_research_state_payload(original) is original


def test_normalize_research_state_payload_rejects_non_object() -> None:
    with pytest.raises(ValueError, match="research_state must be a JSON object"):
        normalize_research_state_payload({"research_state": []})


def test_api_server_uses_project_default_db_path() -> None:
    assert DEFAULT_DB_PATH.as_posix() == "data/stock_daily.sqlite3"


def test_resolved_db_path_is_anchored_to_project_root() -> None:
    resolved = _resolved_db_path()
    assert resolved.is_absolute()
    assert resolved.as_posix().endswith("data/stock_daily.sqlite3")


@pytest.mark.parametrize(
    "origin",
    [None, "null", "http://localhost:8000", "http://127.0.0.1:5500"],
)
def test_origin_allowed_accepts_local_and_non_browser(origin) -> None:
    assert _origin_allowed(origin) is True


@pytest.mark.parametrize(
    "origin",
    ["https://evil.com", "http://attacker.example", "http://localhost.evil.com"],
)
def test_origin_allowed_rejects_remote_sites(origin) -> None:
    assert _origin_allowed(origin) is False


@pytest.mark.parametrize("content_length", [None, "", "-1", "0", "not-a-number"])
def test_content_length_rejects_missing_or_invalid_values(content_length) -> None:
    with pytest.raises(ValueError):
        _parse_content_length(content_length)


def test_content_length_rejects_oversized_value() -> None:
    with pytest.raises(OverflowError, match="Request body too large"):
        _parse_content_length(str(MAX_CONTENT_LENGTH + 1))


def test_content_length_accepts_bounded_positive_value() -> None:
    assert _parse_content_length("1024") == 1024


def test_local_token_uses_constant_time_comparison(monkeypatch) -> None:
    monkeypatch.setattr(
        "stock_daily_research.api_server.get_or_create_local_api_token",
        lambda: "local-api-token-for-test-0123456789abcdef",
    )

    assert _local_token_allowed("local-api-token-for-test-0123456789abcdef") is True
    assert _local_token_allowed("wrong-token") is False
    assert _local_token_allowed(None) is False


def test_read_save_and_stale_revision_preserve_other_fields_and_trades(tmp_path, monkeypatch):
    import http.client
    import json
    import socket
    from datetime import date
    from types import SimpleNamespace
    from stock_daily_research.models import PositionConfig, StockSplit, TickerConfig
    from stock_daily_research import api_server
    from stock_daily_research.storage import init_db, import_research_state_payload

    path = tmp_path / "notes.db"
    monkeypatch.setattr(api_server, "DEFAULT_DB_PATH", path)
    monkeypatch.setattr(api_server, "get_or_create_local_api_token", lambda: "fixture-token")
    split_stock = TickerConfig(symbol="SNDK", company_name="Sandisk",
        position=PositionConfig(status="holding", shares=1, avg_cost=400, basis_date=date(2026,9,1)),
        stock_splits=(StockSplit(date(2026,11,20),8,"fixture"),))
    ordinary = TickerConfig(symbol="AAOI", company_name="Applied Optoelectronics",
        position=PositionConfig(status="holding", shares=2, avg_cost=50))
    monkeypatch.setattr(api_server, "load_config", lambda _: SimpleNamespace(tickers=[split_stock,ordinary]))
    conn = init_db(path)
    import_research_state_payload(conn, {"tickers":{"AAOI":{"note":"舊筆記","thesis_text":"保留論點",
                                                   "position":{"status":"holding","stop_loss":45}}},
                                       "trades":[{"ticker":"AAOI","trade_id":"existing","status":"planned"}]})
    conn.close()

    def request(method, url, *, data=None, revision=None, token="fixture-token"):
        body = json.dumps(data, ensure_ascii=False).encode() if data is not None else b""
        headers = {"Host":"localhost", "Origin":"null", "X-Stock-Daily-Token":token,
                   "Content-Type":"application/json", "Content-Length":str(len(body))}
        if revision:
            headers["If-Match"] = revision
        lines = [f"{method} {url} HTTP/1.0", *(f"{k}: {v}" for k, v in headers.items()), "", ""]
        client, server = socket.socketpair()
        with client, server:
            client.sendall("\r\n".join(lines).encode() + body)
            api_server.ResearchStateHandler(server, ("127.0.0.1",0), None)
            server.shutdown(socket.SHUT_WR)
            response = http.client.HTTPResponse(client)
            response.begin()
            raw = response.read()
            return response.status, json.loads(raw) if "application/json" in response.getheader("Content-Type","") else {}

    read, save = "/api/research-state?SNDK=2026-12-10", "/api/save-research-state"
    assert request("GET", read, token="wrong")[0] == 403
    status, a = request("GET", read)
    assert status == 200 and a["positions"]["SNDK"]["avg_cost"] == 50
    assert a["positions"]["AAOI"]["avg_cost"] == 50 and a["positions"]["AAOI"]["stop_loss"] == 45
    patch = {"partial":True, "research_state":{"tickers":{"AAOI":{"note":"新筆記"}}}}
    status, saved = request("POST", save, data=patch, revision=a["revision"])
    assert status == 200 and saved["revision"] != a["revision"]
    assert request("POST", save, data=patch, revision=a["revision"])[0] == 409
    readback = request("GET", read)[1]
    assert readback["research_state"]["trades"] == a["research_state"]["trades"]
    row = readback["research_state"]["tickers"]["AAOI"]
    assert row["note"] == "新筆記" and row["thesis_text"] == "保留論點"
    assert request("POST", save, data=[], revision=readback["revision"])[0] == 400
    patch["research_state"]["tickers"]["AAOI"] = {"note":""}
    assert request("POST", save, data=patch, revision=readback["revision"])[0] == 200
    assert request("GET", read)[1]["research_state"]["tickers"]["AAOI"]["note"] == ""
