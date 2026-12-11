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
    "fallback_model": "fallback-small",  # Part B4: dùng khi primary bị breaker mở / lỗi liên tục
    "max_attempts": 2,               # 1 lần thử gốc + 1 lần retry mỗi model
    "request_timeout_s": 10.0,       # per provider call
    "max_inflight": 16,               # đệm cho biến động Poisson ở tải bình thường (8 r/s, capacity ~15 r/s), vẫn chặn sớm trước khi hàng đợi phình ở quá tải nặng (Phần D)
    "tenant_rate_per_s": 12.0,       # tren muc dung hop le cao nhat: baseline/chaos shop=8 r/s, ramp moi tenant toi ~9.3 r/s (28/3); van cat duoc noisy (30 r/s)
    "tenant_burst": 18,              # ~1,5s du phong o rate 12/s, du hap thu bung phat Poisson
    "breaker_failure_threshold": 5,  # consecutive failures that open the breaker (B)
    "breaker_reset_s": 2.0,          # how long the breaker stays open (B)
}

# Backoff tunables (giải thích trong REPORT.md B1/B3)
BACKOFF_BASE_S = 0.05     # delay cơ sở cho exponential backoff
BACKOFF_CAP_S = 0.4       # trần delay khi KHÔNG có retry-after (SLO TTFT p95 = 800ms)
RETRY_AFTER_CAP_S = 1.0   # trần khi tôn trọng retry-after của 429, để không chờ quá lâu

# Phải khớp submission/slo.json (không được nới ở đây để né should_shed; đây chỉ là tín hiệu nội bộ)
SLO_TTFT_MS = 800.0


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    Tôn trọng `retry-after` của provider khi có (429), nhưng chặn trần ở
    RETRY_AFTER_CAP_S để một lần chờ không tự nuốt hết ngân sách TTFT SLO.
    Khi không có retry-after (503/502/504): exponential backoff + full jitter
    (AWS: sleep = U(0, min(cap, base * 2^(attempt-1)))), trần ở BACKOFF_CAP_S.
    """
    if retry_after_s is not None:
        return min(max(retry_after_s, 0.0), RETRY_AFTER_CAP_S)
    cap = min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2 ** (attempt - 1)))
    return rng.uniform(0.0, cap)


def is_retryable(status: int) -> bool:
    """Chỉ retry lỗi TẠM THỜI: 429 (rate limit, có retry-after), 502/503/504
    (lỗi tầng mạng/provider tạm thời). KHÔNG retry 400 (request sai — thử lại
    vẫn sai, chỉ tốn thêm 1 provider call) hay 401 (sai API key — thử lại vẫn
    sai key, có thể bị coi là brute-force). Retry những lỗi này chỉ khuếch
    đại tải (amplification) mà không tăng success_rate.
    """
    return status in (429, 502, 503, 504)


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """closed -> open sau N lỗi liên tiếp -> half-open sau reset_s (cho đúng
    1 probe đi qua) -> closed nếu probe thành công, ngược lại quay lại open.
    Mục đích: khi model chết hẳn (outage), ngừng dội request vào nó (giảm
    amplification), chuyển sang fallback ngay thay vì chờ timeout từng lần.
    """

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"
        self._consecutive_failures = 0
        self._opened_at: float | None = None
        self._half_open_inflight = False
        self._lock = threading.Lock()

    def allow(self) -> bool:
        with self._lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if self._opened_at is not None and time.monotonic() - self._opened_at >= self.reset_s:
                    self.state = "half_open"
                    self._half_open_inflight = True
                    return True
                return False
            # half_open: chỉ cho đúng 1 probe đang bay
            if self._half_open_inflight:
                return False
            self._half_open_inflight = True
            return True

    def record(self, success: bool) -> None:
        with self._lock:
            if self.state == "half_open":
                self._half_open_inflight = False
                if success:
                    self.state = "closed"
                    self._consecutive_failures = 0
                else:
                    self.state = "open"
                    self._opened_at = time.monotonic()
                return
            if success:
                self._consecutive_failures = 0
                return
            self._consecutive_failures += 1
            if self._consecutive_failures >= self.failure_threshold:
                self.state = "open"
                self._opened_at = time.monotonic()
                self._consecutive_failures = 0


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Requests-per-second limit for one tenant: nạp rate_per_s token/giây,
    tối đa burst; mỗi request lấy 1 token. Thread-safe bằng lock riêng từng
    instance (gateway tạo 1 TokenBucket/tenant, xem Gateway.bucket())."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = rate_per_s
        self.burst = burst
        self.tokens = float(burst)
        self.ts = time.monotonic()
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            now = time.monotonic()
            self.tokens = min(self.burst, self.tokens + (now - self.ts) * self.rate_per_s)
            self.ts = now
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Từ chối sớm (503) khi: (a) đã vượt max_inflight — hàng đợi chắc chắn
    làm TTFT vỡ SLO; hoặc (b) 50 request gần nhất đã có p95 TTFT > SLO — hệ
    thống đang quá tải, nhận thêm request mới chỉ làm goodput giảm tiếp
    (đầu gối, Phần D), tốt hơn là chặn sớm để các request đang xử lý còn
    cơ hội đạt SLO."""
    if inflight >= CONFIG["max_inflight"]:
        return True
    if recent_p95_ttft_ms is not None and recent_p95_ttft_ms > SLO_TTFT_MS:
        return True
    return False


def now() -> float:
    return time.monotonic()
