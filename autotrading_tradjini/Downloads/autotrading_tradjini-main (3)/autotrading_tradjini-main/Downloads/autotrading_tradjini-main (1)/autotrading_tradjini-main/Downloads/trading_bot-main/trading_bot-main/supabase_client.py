import logging
import re
import time
import threading
import httpx
from supabase import create_client, Client, ClientOptions

SUPABASE_URL = "https://facixicwwdoxrrowlosy.supabase.co"
SUPABASE_KEY = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6ImZhY2l4aWN3d2RveHJyb3dsb3N5Iiwicm9sZSI6ImFub24iLCJpYXQiOjE3NzU5MDI4MDYsImV4cCI6MjA5MTQ3ODgwNn0.i7XKXBjOxKZ8eJ1vr3ietK6qNEe9PkNRNhCOqnVmg2I"

SUPABASE_CONNECT_TIMEOUT = 3.0
SUPABASE_READ_TIMEOUT = 6.0
SUPABASE_WRITE_TIMEOUT = 6.0
SUPABASE_POOL_TIMEOUT = 3.0

_client_lock = threading.Lock()
_http_client: httpx.Client | None = None


def _build_supabase_client() -> tuple[Client, httpx.Client]:
    """Create a Supabase client with bounded HTTP/1.1 timeouts and pool limits."""
    http_client = httpx.Client(
        timeout=httpx.Timeout(
            connect=SUPABASE_CONNECT_TIMEOUT,
            read=SUPABASE_READ_TIMEOUT,
            write=SUPABASE_WRITE_TIMEOUT,
            pool=SUPABASE_POOL_TIMEOUT,
        ),
        limits=httpx.Limits(
            max_connections=20,
            max_keepalive_connections=5,
            keepalive_expiry=15.0,
        ),
        http2=False,
    )
    options = ClientOptions(
        postgrest_client_timeout=int(SUPABASE_READ_TIMEOUT),
        storage_client_timeout=10,
        function_client_timeout=5,
        httpx_client=http_client,
    )
    return create_client(SUPABASE_URL, SUPABASE_KEY, options=options), http_client


_current_client: Client
_current_client, _http_client = _build_supabase_client()


class _SupabaseProxy:
    """
    Thread-safe proxy so all modules importing `from supabase_client import supabase`
    automatically pick up the refreshed Client after `reset_supabase_client()`.
    """

    def __getattr__(self, name: str):
        return getattr(_current_client, name)


supabase: Client = _SupabaseProxy()  # type: ignore[assignment]


def get_supabase() -> Client:
    return _current_client


def reset_supabase_client() -> None:
    """Recreate the Supabase client without closing in-flight sibling requests."""
    global _current_client, _http_client
    with _client_lock:
        if not isinstance(supabase, _SupabaseProxy):
            return
        try:
            _current_client, _http_client = _build_supabase_client()
            logging.warning("[SUPABASE] Recreated Supabase HTTP client after transport failure.")
        except Exception as exc:
            logging.error(f"[SUPABASE] Failed recreating client: {exc}")


_MISSING_COLUMNS_CACHE: dict[str, set[str]] = {}
_missing_cols_lock = threading.Lock()

_RETRYABLE_ERROR_TOKENS = (
    "connectionterminated",
    "remoteprotocolerror",
    "server disconnected",
    "remotedisconnected",
    "connection reset",
    "connection refused",
    "broken pipe",
    "readtimeout",
    "connecttimeout",
    "pooltimeout",
    "timeout",
)

# ── Retry wrapper for all Supabase operations ────────────────

def supabase_retry(operation, *args, retries=2, **kwargs):
    """
    Execute a Supabase operation with bounded retry + client pool reset.
    Total attempts: 3 (Initial attempt + max 2 retries).
    Delays: 0.5s after 1st attempt, 1.0s after 2nd attempt.
    """
    import datetime
    delays = [0.5, 1.0]
    last_exc = None
    total_attempts = 1 + retries
    op_name = getattr(operation, '__name__', 'anonymous_callable')
    if op_name == '<lambda>':
        op_name = "lambda_operation"

    for attempt in range(1, total_attempts + 1):
        try:
            result = operation(*args, **kwargs)
            if attempt > 1:
                logging.info(f"[SUPABASE RECOVERED] {op_name} succeeded on attempt {attempt}")
            return result
        except Exception as e:
            err_str = str(e)
            err_low = err_str.lower()
            timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
            retry_count = attempt - 1
            logging.warning(
                f"[SUPABASE ERROR] Operation: {op_name} | Error: {err_str} | Timestamp: {timestamp} | Retry Count: {retry_count}"
            )

            # Check if retryable transport/timeout error
            if any(token in err_low for token in _RETRYABLE_ERROR_TOKENS):
                last_exc = e
                if attempt < total_attempts:
                    reset_supabase_client()
                    sleep_time = delays[attempt - 1]
                    logging.info(f"[SUPABASE RETRY] Sleeping {sleep_time}s before retry {attempt}...")
                    time.sleep(sleep_time)
                else:
                    logging.error(
                        f"[SUPABASE FAILED] Operation {op_name} permanently failed after {total_attempts} attempts: {err_str[:200]}"
                    )
                    raise
            else:
                raise
    raise last_exc


def _extract_missing_column(err_str: str) -> str | None:
    """Parse PostgREST / Postgres missing-column error messages."""
    patterns = (
        r"Could not find the '([^']+)' column",
        r'column "([^"]+)" of relation "[^"]+" does not exist',
        r"column [a-zA-Z0-9_]+\.([a-zA-Z0-9_]+) does not exist",
        r"column ([a-zA-Z0-9_]+) does not exist",
    )
    for pat in patterns:
        m = re.search(pat, err_str)
        if m:
            return m.group(1)
    return None


def filter_known_columns(table_name: str, payload: dict) -> dict:
    """Return a copy of payload with any previously detected missing DB columns removed."""
    with _missing_cols_lock:
        missing = set(_MISSING_COLUMNS_CACHE.get(table_name, set()))
    if not missing:
        return dict(payload)
    return {k: v for k, v in payload.items() if k not in missing}


def _record_missing_column(table_name: str, col: str) -> None:
    with _missing_cols_lock:
        cols = _MISSING_COLUMNS_CACHE.setdefault(table_name, set())
        first_time = col not in cols
        cols.add(col)
    if first_time:
        logging.warning(
            f"[SUPABASE SCHEMA] Column '{table_name}.{col}' not found in live DB. "
            f"Run db/migrations/001_buyer_seller_and_sync.sql in Supabase SQL Editor."
        )


def safe_write_row(table_name: str, operation_fn, payload: dict):
    """
    Execute a Supabase insert/update/upsert built by `operation_fn(filtered_payload)`.
    If PostgREST reports a missing column (before migration SQL is run), records it
    and retries without that column so trading never crashes.
    """
    current = filter_known_columns(table_name, payload)
    max_strips = max(len(current), 1)
    for _ in range(max_strips + 1):
        try:
            return supabase_retry(lambda p=current: operation_fn(p))
        except Exception as exc:
            missing_col = _extract_missing_column(str(exc))
            if missing_col and missing_col in current:
                _record_missing_column(table_name, missing_col)
                current = {k: v for k, v in current.items() if k != missing_col}
                continue
            raise
    return None

