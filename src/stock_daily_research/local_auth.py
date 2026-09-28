"""Local-only credential management for the report save API.

The API deliberately listens only on loopback, but a loopback service can
still receive requests from untrusted content running on the same computer.
Each generated report therefore carries a per-installation, high-entropy
credential.  The credential is stored separately from source control with
owner-only permissions.
"""

from __future__ import annotations

import os
import re
import secrets
import stat
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LOCAL_API_TOKEN_PATH = PROJECT_ROOT / "data" / "research_state_api_token"
_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{43,}$")


def get_or_create_local_api_token(token_path: Path | None = None) -> str:
    """Return this installation's API token, creating it with mode 0600.

    ``O_EXCL`` prevents two simultaneous report runs from replacing one
    another's token.  A malformed or non-regular existing file is refused so
    the save API never silently falls back to a weak credential.
    """
    path = token_path or DEFAULT_LOCAL_API_TOKEN_PATH
    path.parent.mkdir(parents=True, exist_ok=True)

    try:
        existing_stat = path.lstat()
    except FileNotFoundError:
        existing_stat = None

    if existing_stat is not None:
        if not stat.S_ISREG(existing_stat.st_mode):
            raise RuntimeError("Local API credential path must be a regular file")
        token = path.read_text(encoding="utf-8").strip()
        if not _is_valid_token(token):
            raise RuntimeError("Local API credential is invalid; remove it and regenerate the report")
        # Tighten permissions if a previous installation created a broader file.
        os.chmod(path, 0o600)
        return token

    token = secrets.token_urlsafe(32)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        # A concurrent process won the race. Re-read and validate its token.
        return get_or_create_local_api_token(path)

    try:
        os.write(descriptor, (token + "\n").encode("ascii"))
    finally:
        os.close(descriptor)
    return token


def _is_valid_token(token: str) -> bool:
    return bool(_TOKEN_PATTERN.fullmatch(token))
