"""Local HTTP API server for saving research state from a generated report."""

import hashlib
import hmac
import json
import sqlite3
import sys
from contextlib import closing
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from datetime import date
from urllib.parse import parse_qs, urlparse

from .config import load_config
from .position_basis import merge_position, position_on_date
from .report import position_payload
from .local_auth import get_or_create_local_api_token
from .storage import init_db, import_research_state_payload, load_ticker_research_states, export_research_state_payload

# Relative default kept as the documented DB location. Resolved against the
# project root at runtime so the server doesn't silently create a fresh empty
# DB when started from a different working directory.
DEFAULT_DB_PATH = Path("data/stock_daily.sqlite3")
PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Reject oversized bodies before reading them into memory.
MAX_CONTENT_LENGTH = 5 * 1024 * 1024  # 5 MB

# Only same-machine origins may write. CORS response headers alone do NOT stop a
# cross-origin write (the request still reaches this handler), so the Origin is
# validated server-side and rejected before any DB mutation.
_ALLOWED_ORIGIN_HOSTS = ("localhost", "127.0.0.1")


def _resolved_db_path() -> Path:
    """Anchor the relative default DB path to the project root."""
    if DEFAULT_DB_PATH.is_absolute():
        return DEFAULT_DB_PATH
    return PROJECT_ROOT / DEFAULT_DB_PATH


def _origin_allowed(origin: str | None) -> bool:
    """Allow local report pages and non-browser clients; block remote sites.

    - Absent Origin: non-browser client (curl, tests) or same-origin -> allow.
    - "null": file:// page, which is how the report is normally opened -> allow.
    - localhost / 127.0.0.1 (any port): locally served report -> allow.
    - Anything else (a remote website doing a drive-by POST) -> deny.

    Every accepted request must also carry the report's local API token. This
    permits the expected ``file://`` report while preventing an arbitrary
    local HTML file from writing to the database.

    Matches on the parsed hostname, not a string prefix, so lookalikes such as
    "http://localhost.evil.com" are correctly rejected.
    """
    if not origin or origin == "null":
        return True
    parsed = urlparse(origin)
    return parsed.scheme in ("http", "https") and parsed.hostname in _ALLOWED_ORIGIN_HOSTS


def _parse_content_length(raw_content_length: str | None) -> int:
    """Validate Content-Length before reading any request body."""
    if raw_content_length is None:
        raise ValueError("Missing Content-Length")
    try:
        content_length = int(raw_content_length)
    except ValueError as exc:
        raise ValueError("Invalid Content-Length") from exc
    if content_length <= 0:
        raise ValueError("Content-Length must be positive")
    if content_length > MAX_CONTENT_LENGTH:
        raise OverflowError("Request body too large")
    return content_length


def _local_token_allowed(candidate: str | None) -> bool:
    """Compare the local credential without leaking match timing."""
    if not candidate:
        return False
    return hmac.compare_digest(candidate, get_or_create_local_api_token())


def normalize_research_state_payload(data: dict) -> dict:
    """Accept either API wrapper or export JSON shape and return storage payload."""
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    raw = data.get("research_state", data)
    if not isinstance(raw, dict):
        raise ValueError("research_state must be a JSON object")
    if "tickers" in raw:
        if not isinstance(raw["tickers"], dict) or not isinstance(raw.get("trades", []), list):
            raise ValueError("Expected ticker mapping and trade list")
        return raw
    return {
        "version": 1,
        "tickers": raw,
    }


def _state_version(conn):
    state = export_research_state_payload(conn)
    state.pop("exported_at", None)
    canonical = json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return state, hashlib.sha256(canonical.encode()).hexdigest()


def _merge_changes(current, patch):
    rows = {}
    for symbol, changes in patch.get("tickers", {}).items():
        if not isinstance(changes, dict):
            raise ValueError("Invalid ticker changes")
        row = {**current["tickers"].get(symbol, {}), **changes}
        if "post_earnings_review" in changes:
            if not isinstance(changes["post_earnings_review"], dict):
                raise ValueError("Invalid post-earnings review")
            row["post_earnings_review"] = {**current["tickers"].get(symbol, {}).get("post_earnings_review", {}),
                                           **changes["post_earnings_review"]}
        rows[symbol] = row
    return {"tickers": rows, "trades": patch.get("trades", [])}


class ResearchStateHandler(BaseHTTPRequestHandler):
    """HTTP request handler for research state API."""

    def _cors_origin(self) -> str:
        """Echo the request Origin when allowed (supports file:// 'null')."""
        origin = self.headers.get("Origin")
        if origin and _origin_allowed(origin):
            return origin
        return "null"

    def end_headers(self) -> None:
        """Apply response headers appropriate for a state-changing local API."""
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def _json(self, status, payload):
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", self._cors_origin())
        self.send_header("Vary", "Origin")
        self.end_headers()
        self.wfile.write(json.dumps(payload, ensure_ascii=False).encode())

    def do_GET(self):
        if urlparse(self.path).path != "/api/research-state":
            self.send_error(404)
            return
        if not _origin_allowed(self.headers.get("Origin")) or not _local_token_allowed(self.headers.get("X-Stock-Daily-Token")):
            self.send_error(403)
            return
        with closing(sqlite3.connect(_resolved_db_path().as_uri() + "?mode=ro", uri=True)) as conn:
            conn.execute("BEGIN")
            state, revision = _state_version(conn)
            query = parse_qs(urlparse(self.path).query)
            projections = {}
            states = load_ticker_research_states(conn)
            for ticker in load_config(PROJECT_ROOT / "watchlist.yaml").tickers:
                saved = states.get(ticker.symbol)
                current = merge_position(ticker, saved.position if saved else None)
                if ticker.stock_splits:
                    if ticker.symbol not in query:
                        continue
                    try:
                        price_day = date.fromisoformat(query[ticker.symbol][0])
                    except ValueError:
                        self._json(400, {"message": "持倉計價日無效"})
                        return
                    current = position_on_date(current, price_day)
                if (saved and saved.position) or ticker.stock_splits:
                    projections[ticker.symbol] = position_payload(current.position)
        self._json(200, {"research_state": state, "positions": projections, "revision": revision})

    def do_POST(self):
        """Handle POST requests to save research state."""
        parsed_path = urlparse(self.path)

        if parsed_path.path == "/api/save-research-state":
            self.handle_save_research_state()
        else:
            self.send_error(404, "Not Found")

    def do_OPTIONS(self):
        """Handle CORS preflight requests."""
        origin = self.headers.get("Origin")
        if origin is not None and not _origin_allowed(origin):
            self.send_error(403, "Origin not allowed")
            return
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", self._cors_origin())
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Stock-Daily-Token, If-Match")
        self.send_header("Vary", "Origin")
        self.end_headers()

    def handle_save_research_state(self):
        """Save research state from report to database."""
        try:
            # Block cross-origin writes up front, before reading/parsing the body.
            origin = self.headers.get("Origin")
            if origin is not None and not _origin_allowed(origin):
                self.send_error(403, "Origin not allowed")
                return

            if not _local_token_allowed(self.headers.get("X-Stock-Daily-Token")):
                self.send_error(403, "Local API credential required")
                return

            if self.headers.get("Transfer-Encoding"):
                self.send_error(400, "Transfer-Encoding is not supported")
                return

            content_type = self.headers.get("Content-Type", "")
            if content_type.split(";", 1)[0].strip().lower() != "application/json":
                self.send_error(415, "Content-Type must be application/json")
                return

            # Read request body (guard against oversized payloads)
            try:
                content_length = _parse_content_length(self.headers.get("Content-Length"))
            except OverflowError as exc:
                self.send_error(413, str(exc))
                return
            except ValueError as exc:
                self.send_error(400, str(exc))
                return
            body = self.rfile.read(content_length).decode("utf-8")

            if not body:
                self.send_error(400, "Empty request body")
                return

            # Parse JSON payload
            try:
                data = json.loads(body)
            except json.JSONDecodeError as e:
                self.send_error(400, f"Invalid JSON: {e}")
                return

            try:
                research_state = normalize_research_state_payload(data)
            except ValueError as e:
                self.send_error(400, str(e))
                return

            # Connect to database and import
            try:
                with closing(sqlite3.connect(_resolved_db_path(), timeout=10)) as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    if data.get("partial") or self.headers.get("If-Match"):
                        current, revision = _state_version(conn)
                        if self.headers.get("If-Match", "").strip('"') != revision:
                            self._json(409, {"message": "資料庫已有更新，請先讀取最新狀態。"})
                            return
                        if data.get("partial"):
                            research_state = _merge_changes(current, research_state)
                    import_research_state_payload(conn, research_state, preserve_review_metadata=True, commit=False)
                    saved = load_ticker_research_states(conn, list(research_state.get("tickers", {}))) if research_state.get("tickers") else {}
                    _, revision = _state_version(conn)
                    conn.commit()

                # Send success response
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Access-Control-Allow-Origin", self._cors_origin())
                self.end_headers()

                response = {
                    "status": "success", "revision": revision,
                    "message": f"Saved research state for {len(research_state.get('tickers', {}))} tickers",
                    "review_metadata": {symbol: {
                        "review_status": state.review_status,
                        "last_reviewed_at": state.last_reviewed_at.isoformat() if state.last_reviewed_at else None,
                    } for symbol, state in saved.items()},
                }
                self.wfile.write(json.dumps(response).encode("utf-8"))

            except (ValueError, TypeError) as exc:
                self.send_error(400, str(exc))
                return
            except Exception:
                print("[API] database update failed", file=sys.stderr)
                self.send_error(500, "Database update failed")
                return

        except Exception:
            print("[API] unexpected request failure", file=sys.stderr)
            self.send_error(500, "Server error")
            return

    def log_message(self, format, *args):
        """Suppress default logging."""
        # Optionally log to file or custom handler
        print(f"[API] {format % args}")


def start_server(host: str = "127.0.0.1", port: int = 8765):
    """Start the API server."""
    # Create and validate the token before accepting requests. Never print it.
    get_or_create_local_api_token()
    init_db(_resolved_db_path()).close()
    server = HTTPServer((host, port), ResearchStateHandler)
    print(f"[OK] Research State API server started at http://{host}:{port}")
    print(f"     DB: {_resolved_db_path()}")
    print("     Press Ctrl+C to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[STOP] Server stopped")
        server.server_close()
        sys.exit(0)


if __name__ == "__main__":
    start_server()
