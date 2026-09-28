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
