"""Time helpers. Everything internal is UTC epoch seconds."""
from datetime import datetime, timezone


def parse_ts(s):
    """Parse Gamma timestamps like '2026-12-01 00:30:00+00' or '2026-12-01T00:30:00Z'."""
    if s is None or s == "":
        return None
    s = str(s).strip().replace("Z", "+00:00")
    if s.endswith("+00"):
        s += ":00"
    s = s.replace("+00:00:00", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def month_start(ts):
    """Epoch of the first instant of the UTC month containing ts."""
    d = datetime.fromtimestamp(ts, timezone.utc)
    return int(datetime(d.year, d.month, 1, tzinfo=timezone.utc).timestamp())


def add_months(ms, n):
    d = datetime.fromtimestamp(ms, timezone.utc)
    y, m = d.year, d.month - 1 + n
    y += m // 12
    m = m % 12 + 1
    return int(datetime(y, m, 1, tzinfo=timezone.utc).timestamp())


def month_label(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m")
