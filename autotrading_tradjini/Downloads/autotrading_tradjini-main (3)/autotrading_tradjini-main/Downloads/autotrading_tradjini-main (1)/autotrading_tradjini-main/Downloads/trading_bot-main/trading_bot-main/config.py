import datetime
import re
import pytz

# ─────────────────────────────────────────────────────────────
# Tradejini (CubePlus) Platform Configuration
#
# API_KEY has been removed.  The platform now uses a BYOK model:
# every user supplies their own Tradejini API key when they
# connect their broker via the /connect-broker endpoint.
# That key is stored per-user in broker_sessions.api_key and
# used exclusively for that user's requests.
# ─────────────────────────────────────────────────────────────

INDEX              = "NIFTY"
LOT_SIZE           = 65
MAX_TRADES_PER_DAY = 5
TIMEZONE           = pytz.timezone('Asia/Kolkata')
LIVE_LTP_MAX_AGE_SECONDS = 5.0
OPTION_MIN_PREMIUM = 180.0
OPTION_MAX_PREMIUM = 250.0

_IST_TS_PREFIX_RE = re.compile(r"^\[\d{2}-\d{2}-\d{4} \d{2}:\d{2}:\d{2}\.\d{3} IST\]")


def now_ist() -> datetime.datetime:
    """Return current timezone-aware Asia/Kolkata datetime."""
    return datetime.datetime.now(TIMEZONE)


def to_ist_datetime(dt_val=None) -> datetime.datetime:
    """Convert a datetime/epoch/Timestamp to timezone-aware Asia/Kolkata datetime."""
    if dt_val is None:
        return now_ist()
    if hasattr(dt_val, "to_pydatetime"):
        dt_val = dt_val.to_pydatetime()
    if isinstance(dt_val, (int, float)):
        return datetime.datetime.fromtimestamp(float(dt_val), tz=datetime.timezone.utc).astimezone(TIMEZONE)
    if isinstance(dt_val, datetime.datetime):
        if dt_val.tzinfo is None:
            return TIMEZONE.localize(dt_val)
        return dt_val.astimezone(TIMEZONE)
    return now_ist()


def format_ist_timestamp(dt_val=None) -> str:
    """Format event timestamp as [DD-MM-YYYY HH:MM:SS.mmm IST]."""
    dt_ist = to_ist_datetime(dt_val)
    ms = int(dt_ist.microsecond // 1000)
    return f"[{dt_ist.strftime('%d-%m-%Y %H:%M:%S')}.{ms:03d} IST]"


def format_ist_hms_ms(dt_val=None) -> str:
    """Format time-of-day with milliseconds in IST: HH:MM:SS.mmm."""
    dt_ist = to_ist_datetime(dt_val)
    ms = int(dt_ist.microsecond // 1000)
    return f"{dt_ist.strftime('%H:%M:%S')}.{ms:03d}"


def has_ist_timestamp_prefix(message: str) -> bool:
    return bool(_IST_TS_PREFIX_RE.match(str(message or "").lstrip()))


def ensure_ist_timestamp(message: str, event_dt=None) -> str:
    """Prefix `message` with [DD-MM-YYYY HH:MM:SS.mmm IST] if not already present."""
    text = str(message or "")
    if has_ist_timestamp_prefix(text):
        return text
    sep = "\n" if "\n" in text else " "
    return f"{format_ist_timestamp(event_dt)}{sep}{text}"


def format_candle_window_ist(candle_ts, timeframe_minutes: int = 5) -> str:
    """Format candle start–end window in IST: HH:MM:SS - HH:MM:SS IST."""
    start_dt = to_ist_datetime(candle_ts)
    end_dt = start_dt + datetime.timedelta(minutes=timeframe_minutes)
    return f"{start_dt.strftime('%H:%M:%S')} - {end_dt.strftime('%H:%M:%S')} IST"
