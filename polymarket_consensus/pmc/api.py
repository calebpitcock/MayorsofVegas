"""Read-only HTTP client with a shared rate limiter and retry/backoff.
Never sends credentials; only GET requests to public endpoints."""
import threading
import time
import requests

from .config import MAX_REQ_PER_SEC


class RateLimiter:
    def __init__(self, per_sec):
        self.interval = 1.0 / per_sec
        self.lock = threading.Lock()
        self.next_at = 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            t = max(now, self.next_at)
            self.next_at = t + self.interval
        if t > now:
            time.sleep(t - now)


_limiter = RateLimiter(MAX_REQ_PER_SEC)
_local = threading.local()


def _session():
    s = getattr(_local, "s", None)
    if s is None:
        s = requests.Session()
        s.headers["User-Agent"] = "pmc-research/0.1 (read-only)"
        _local.s = s
    return s


def get(url, params=None, retries=6):
    """GET JSON. Retries on 429/5xx/network errors honoring Retry-After."""
    delay = 2.0
    for attempt in range(retries):
        _limiter.wait()
        try:
            r = _session().get(url, params=params, timeout=60)
        except requests.RequestException:
            if attempt == retries - 1:
                raise
            time.sleep(delay); delay *= 2
            continue
        if r.status_code == 200:
            return r.json()
        if r.status_code == 429 or r.status_code >= 500:
            ra = r.headers.get("Retry-After")
            time.sleep(float(ra) if ra and ra.replace('.', '', 1).isdigit() else delay)
            delay *= 2
            continue
        r.raise_for_status()
    raise RuntimeError(f"giving up on {url} {params}")
