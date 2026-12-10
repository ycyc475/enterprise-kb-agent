"""Lightweight in-memory sliding-window rate limiter for auth and chat endpoints."""

import time
from collections import deque

from app.core.errors import ApiError


class SlidingWindowLimiter:
    def __init__(self):
        self._buckets: dict[str, deque[float]] = {}

    def check(self, key: str, limit: int, *, window_seconds: float = 60.0) -> None:
        now_ts = time.monotonic()
        cutoff = now_ts - window_seconds
        bucket = self._buckets.setdefault(key, deque())
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            raise ApiError(429, "RATE_LIMITED", "请求过于频繁，请稍后重试")
        bucket.append(now_ts)
