import logging
import re
import time
import threading
from supabase import create_client, Client

SUPABASE_URL = "https://facixicwwdoxrrowlosy.supabase.co"
SUPABASE_KEY = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6ImZhY2l4aWN3d2RveHJyb3dsb3N5Iiwicm9sZSI6ImFub24iLCJpYXQiOjE3NzU5MDI4MDYsImV4cCI6MjA5MTQ3ODgwNn0.i7XKXBjOxKZ8eJ1vr3ietK6qNEe9PkNRNhCOqnVmg2I"

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

_MISSING_COLUMNS_CACHE: dict[str, set[str]] = {}
_missing_cols_lock = threading.Lock()

# ── Retry wrapper for all Supabase operations ────────────────

def supabase_retry(operation, *args, retries=2, **kwargs):
    """
    Execute a Supabase operation with retry logic.
    Total attempts: 3 (Initial attempt + max 2 retries).
    Delays: 2s after 1st attempt, 5s after 2nd attempt.
    """
    import datetime
    delays = [2, 5]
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
            timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
            retry_count = attempt - 1
            logging.warning(
                f"[SUPABASE ERROR] Operation: {op_name} | Error: {err_str} | Timestamp: {timestamp} | Retry Count: {retry_count}"
            )

            # Check if retryable error
            if any(token in err_str for token in (
                "ConnectionTerminated",
                "RemoteProtocolError",
                "Server disconnected",
                "connection reset",
                "connection refused",
                "timeout",
            )):
                last_exc = e
                if attempt < total_attempts:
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

