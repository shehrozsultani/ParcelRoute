import hashlib
import threading
import time


class LoginRateLimiter:
    def __init__(self, max_failures=5, window_seconds=15 * 60,
                 block_seconds=15 * 60, max_entries=10_000):
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self.block_seconds = block_seconds
        self.max_entries = max_entries
        self._entries = {}
        self._lock = threading.Lock()

    def is_blocked(self, username, remote_addr):
        key = self._key(username, remote_addr)
        now = time.monotonic()
        with self._lock:
            self._remove_expired(now)
            entry = self._entries.get(key)
            return bool(entry and entry[1] is not None)

    def record_failure(self, username, remote_addr):
        key = self._key(username, remote_addr)
        now = time.monotonic()
        with self._lock:
            self._remove_expired(now)
            failures, blocked_until = self._entries.get(key, ([], None))
            if blocked_until is not None:
                return
            failures = [
                failed_at for failed_at in failures
                if now - failed_at < self.window_seconds
            ]
            failures.append(now)
            if len(failures) >= self.max_failures:
                blocked_until = now + self.block_seconds
            if key not in self._entries and len(self._entries) >= self.max_entries:
                self._evict_oldest()
            self._entries[key] = (failures, blocked_until)

    def clear(self, username, remote_addr):
        key = self._key(username, remote_addr)
        with self._lock:
            self._entries.pop(key, None)

    def reset(self):
        with self._lock:
            self._entries.clear()

    def _remove_expired(self, now):
        for key, (failures, blocked_until) in list(self._entries.items()):
            if blocked_until is not None:
                if now >= blocked_until:
                    del self._entries[key]
                continue

            active_failures = [
                failed_at for failed_at in failures
                if now - failed_at < self.window_seconds
            ]
            if active_failures:
                self._entries[key] = (active_failures, None)
            else:
                del self._entries[key]

    def _evict_oldest(self):
        oldest_key = next(iter(self._entries))
        eviction_key = next(
            (
                key
                for key, (_, blocked_until) in self._entries.items()
                if blocked_until is None
            ),
            oldest_key,
        )
        del self._entries[eviction_key]

    @staticmethod
    def _key(username, remote_addr):
        normalized_username = username.strip().casefold().encode("utf-8")
        username_hash = hashlib.sha256(normalized_username).digest()
        return username_hash, remote_addr or ""


class TrackingRateLimiter:
    def __init__(self, max_requests=30, window_seconds=10 * 60,
                 max_entries=10_000):
        if max_requests < 1:
            raise ValueError("max_requests must be at least 1")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.max_entries = max_entries
        self._entries = {}
        self._lock = threading.Lock()

    def allow(self, remote_addr):
        now = time.monotonic()
        key = remote_addr or ""
        with self._lock:
            self._remove_expired(now)
            requests = self._entries.get(key, [])
            if len(requests) >= self.max_requests:
                return False
            if key not in self._entries and len(self._entries) >= self.max_entries:
                oldest_key = min(
                    self._entries,
                    key=lambda addr: self._entries[addr][0],
                )
                del self._entries[oldest_key]
            self._entries[key] = [*requests, now]
            return True

    def reset(self):
        with self._lock:
            self._entries.clear()

    def _remove_expired(self, now):
        for key, requests in list(self._entries.items()):
            active_requests = [
                requested_at for requested_at in requests
                if now - requested_at < self.window_seconds
            ]
            if active_requests:
                self._entries[key] = active_requests
            else:
                del self._entries[key]


# In-memory limits reset on restart and are not shared between workers.
login_rate_limiter = LoginRateLimiter()
tracking_rate_limiter = TrackingRateLimiter()