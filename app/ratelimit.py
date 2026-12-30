"""Thread-safe per-host minimum-interval rate limiter for polite ATS crawling."""
import threading
import time
from urllib.parse import urlsplit


class HostRateLimiter:
    """Enforces at least `min_interval` seconds between requests to the same host."""

    def __init__(self, min_interval: float = 0.25):
        self.min_interval = max(0.0, float(min_interval))
        self._lock = threading.Lock()
        self._next_allowed: dict[str, float] = {}

    def wait(self, url_or_host: str) -> None:
        if self.min_interval <= 0:
            return
        host = (urlsplit(url_or_host).hostname or url_or_host).lower()
        sleep_for = 0.0
        with self._lock:
            now = time.monotonic()
            target = self._next_allowed.get(host, now)
            if target > now:
                sleep_for = target - now
                self._next_allowed[host] = target + self.min_interval
            else:
                self._next_allowed[host] = now + self.min_interval
        if sleep_for > 0:
            time.sleep(sleep_for)


default_limiter = HostRateLimiter(0.25)
