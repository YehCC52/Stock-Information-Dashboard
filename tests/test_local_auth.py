import os
import stat

import pytest

from stock_daily_research.local_auth import get_or_create_local_api_token


def test_local_api_token_is_stable_and_owner_only(tmp_path) -> None:
    token_path = tmp_path / "state" / "token"

    token = get_or_create_local_api_token(token_path)

    assert token == get_or_create_local_api_token(token_path)
    assert len(token) >= 43
    assert stat.S_IMODE(os.stat(token_path).st_mode) == 0o600


def test_local_api_token_rejects_invalid_existing_file(tmp_path) -> None:
    token_path = tmp_path / "token"
    token_path.write_text("not-a-token\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="credential is invalid"):
        get_or_create_local_api_token(token_path)
