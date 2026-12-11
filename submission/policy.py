"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. The starter version runs, but it is naive on purpose:
no retry, no circuit breaker, no per-tenant limit, no load shedding. Measure
it first (`make baseline`, `make chaos`), then improve one hook at a time and
measure again. Keep every change you can justify with a number.

Rules: standard library only; do not import from vlab/; keep hook signatures.
"""
from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; justify each value in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",  # outage: main-large down -> serve from here
    "max_attempts": 3,                # 1-0.2^3=0.992 >= 0.97; n=2 gives only 0.96
    "request_timeout_s": 10.0,       # per provider call
    "backoff_base_s": 0.1,           # first retry waits U[0, 0.1s] (B1)
    "backoff_cap_s": 0.5,            # 800 ms SLO - ~125 ms p50 TTFT ≈ 675 ms; keep margin (B1)
    "max_inflight": 12,              # 6 slots busy + 6 queued (~1 service time 0.376 s wait) keeps TTFT < 800 ms (C)
    "tenant_rate_per_s": 9.0,        # > shop peak 8 req/s (chaos); noisy capped at 9 + shop 5 ≈ capacity 6/0.376 ≈ 16 req/s (C)
    "tenant_burst": 15,              # absorbs Poisson bursts of a normal tenant (C)
    "breaker_failure_threshold": 5,  # consecutive failures that open the breaker (B)
    "breaker_reset_s": 2.0,          # how long the breaker stays open (B)
}


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    `retry_after_s` is the provider's `retry-after` header when it sent a 429,
    else None. TODO: exponential backoff with full jitter, honour retry-after,
    and cap the delay so a retry never blows the TTFT SLO on its own.
    """
    # Full jitter (AWS): uniform in [0, base * 2^(attempt-1)], then cap.
    d = min(CONFIG["backoff_cap_s"], rng.uniform(0, CONFIG["backoff_base_s"] * 2 ** (attempt - 1)))
    # retry-after wins over the cap: retrying earlier just earns another 429.
    return max(d, retry_after_s) if retry_after_s is not None else d


def is_retryable(status: int) -> bool:
    """Which provider statuses are worth retrying? TODO: decide and justify."""
    # Transient: rate limit, overload, empty stream, timeout. 4xx (bad request/key/model) fail the same way again.
    return status in (429, 500, 502, 503, 504)


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """TODO: closed -> open after N consecutive failures -> half-open after
    `reset_s` (let one probe through) -> closed on success / open on failure.
    The starter never opens, so every request keeps hammering a dead model."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self.lock = threading.Lock()  # one breaker per model, shared by all gateway threads

    def allow(self) -> bool:
        with self.lock:
            if self.state == "closed":
                return True
            if self.state == "open" and now() - self.opened_at >= self.reset_s:
                self.state = "half_open"  # this caller is the single probe
                return True
            return False  # open, or half-open with the probe still out

    def record(self, success: bool) -> None:
        with self.lock:
            if success:
                self.state, self.failures = "closed", 0
            elif self.state == "half_open":
                self.state, self.opened_at = "open", now()
            elif self.state == "closed":
                self.failures += 1
                if self.failures >= self.failure_threshold:
                    self.state, self.opened_at = "open", now()


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Requests-per-second limit for one tenant. The starter allows everything.
    TODO: refill `rate_per_s` tokens per second up to `burst`; take one per
    request; must be thread-safe (the gateway is multi-threaded)."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = rate_per_s
        self.burst = burst
        self.lock = threading.Lock()
        self.tokens = float(burst)
        self.ts = now()

    def allow(self) -> bool:
        with self.lock:
            t = now()
            self.tokens = min(self.burst, self.tokens + (t - self.ts) * self.rate_per_s)
            self.ts = t
            if self.tokens >= 1:
                self.tokens -= 1
                return True
            return False


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Called before a request is admitted. Return True to answer 503 now
    (fast failure) instead of queueing a request that will miss the SLO anyway.
    `inflight` = requests currently inside the gateway; `recent_p95_ttft_ms` =
    p95 TTFT of the last ~50 completed requests (None until enough data).
    TODO: shed on CONFIG["max_inflight"] and/or on latency."""
    # Inflight only: p95 is fed by successes alone, so shedding on it could lock shedding on forever.
    return inflight >= CONFIG["max_inflight"]


def now() -> float:
    return time.monotonic()
