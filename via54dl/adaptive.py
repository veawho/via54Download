"""自适应并发控制（AIMD + 增益验证）与主机连接数学习。

为什么不是"连接越多越快"：
- aria2 官方实测：50MB 文件 1→16 连接线性提速，但 16 连接已触及链路天花板；
- GitHub 上的 per-server 自适应基准（250MB / 高带宽 CDN）：固定 16 连接因 TCP 窗口
  争用吞吐反而下降 17.4%，而"每次 +1 且要求 ≥5% 提速"的控制器收敛到 2 连接，耗时更短；
- 限速主机（每流 2.5MB/s）则应一路爬到上限 16；
- 脆弱主机（>4 流返回 429）必须乘性退避并锁定安全上限。

因此本项目默认：小步起步 → 增益验证 → 饱和回退 → 429 乘性退避 + Retry-After →
按 host 持久化学习到的安全上限。
"""
from __future__ import annotations
import logging as _dl_logging
_dl_logger = _dl_logging.getLogger(__name__)

import json
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, List, Optional

from . import config


def _host_store_path() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "via54Download", config.HOST_STORE_NAME)


class HostLimitStore:
    """按 host 持久化"安全并发上限"，避免下次又在同一服务器上撞 429。"""

    def __init__(self, path: Optional[str] = None):
        self._path = path or _host_store_path()
        self._lock = threading.Lock()
        self._data: Dict[str, Dict[str, float]] = {}
        self._load()

    def _load(self) -> None:
        try:
            with open(self._path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                for host, rec in raw.items():
                    if isinstance(rec, dict):
                        self._data[str(host)] = {
                            "safe_cap": float(rec.get("safe_cap", 0) or 0),
                            "peak_ok": float(rec.get("peak_ok", 0) or 0),
                            "throttles": float(rec.get("throttles", 0) or 0),
                            "updated": float(rec.get("updated", 0) or 0),
                        }
        except (OSError, ValueError):
            self._data = {}

    def _flush_locked(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            tmp = self._path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, self._path)
        except OSError as exc:
            _dl_logger.debug("ignored: %s", exc)

    def ceiling(self, host: str, wanted: int) -> int:
        """任务开始时的并发上限 = min(用户要求, 该 host 学到的 safe_cap)。"""
        if not config.HOST_LIMIT_ENABLED:
            return wanted
        with self._lock:
            rec = self._data.get(host)
            if not rec:
                return wanted
            cap = int(rec.get("safe_cap") or 0)
            if cap <= 0:
                return wanted
            return max(config.MIN_CONNECTIONS, min(wanted, cap))

    def record_throttle(self, host: str, limit: int) -> None:
        with self._lock:
            rec = self._data.setdefault(host, {"safe_cap": 0.0, "peak_ok": 0.0,
                                               "throttles": 0.0, "updated": 0.0})
            cap = max(config.MIN_CONNECTIONS, int(limit))
            prev = int(rec.get("safe_cap") or 0)
            rec["safe_cap"] = float(cap if prev <= 0 else min(prev, cap))
            rec["throttles"] = float(rec.get("throttles", 0)) + 1
            rec["updated"] = time.time()
            self._flush_locked()

    def record_healthy(self, host: str, limit: int) -> None:
        """确认某并发跑得通：上调 peak_ok，并缓慢放宽 safe_cap。"""
        with self._lock:
            rec = self._data.setdefault(host, {"safe_cap": 0.0, "peak_ok": 0.0,
                                               "throttles": 0.0, "updated": 0.0})
            limit = int(limit)
            rec["peak_ok"] = float(max(int(rec.get("peak_ok") or 0), limit))
            cap = int(rec.get("safe_cap") or 0)
            if cap > 0 and limit >= cap:
                rec["safe_cap"] = float(min(config.MAX_CONNECTIONS, cap + 1))
            rec["updated"] = time.time()
            self._flush_locked()

    def describe(self, host: str) -> Dict[str, float]:
        with self._lock:
            return dict(self._data.get(host) or {})


@dataclass
class AdaptEvent:
    at: float
    action: str          # probe | accept | revert | throttle | reprobe
    old: int
    new: int
    reason: str = ""

    def to_dict(self) -> dict:
        return {"at": round(self.at, 3), "action": self.action,
                "old": self.old, "new": self.new, "reason": self.reason}


@dataclass
class ConcurrencyController:
    """AIMD 控制器：加性增、乘性减，并用"增益 ≥ 阈值"作为加性增的验证条件。"""

    max_limit: int = config.DEFAULT_CONNECTIONS
    min_limit: int = config.MIN_CONNECTIONS
    start: Optional[int] = None
    step: int = config.ADAPTIVE_STEP
    growth: float = 0.5            # 增益显著（>2x 阈值）时按比例放大步长
    gain_threshold: float = config.ADAPT_GAIN_THRESHOLD
    every: float = config.ADAPT_EVERY
    cooldown: float = config.ADAPT_COOLDOWN
    backoff: float = config.ADAPT_BACKOFF
    min_probe_bytes: int = config.ADAPT_MIN_PROBE_BYTES
    enabled: bool = config.ADAPTIVE_ENABLED

    limit: int = field(init=False)
    safe_cap: int = field(init=False)
    state: str = field(default="ramp", init=False)
    cooldown_until: float = field(default=0.0, init=False)
    events: Deque[AdaptEvent] = field(default_factory=lambda: deque(maxlen=32), init=False)

    _pending: Optional[tuple] = field(default=None, init=False)   # (prev_limit, prev_speed)
    _last_speed: float = field(default=0.0, init=False)
    _bytes: int = field(default=0, init=False)
    _window_start: float = field(default=0.0, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)
    throttles: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        self.max_limit = max(self.min_limit, int(self.max_limit))
        self.safe_cap = self.max_limit
        if not self.enabled:
            self.limit = self.max_limit
            self.state = "fixed"
        else:
            base = self.start if self.start is not None else config.ADAPTIVE_START
            self.limit = max(self.min_limit, min(int(base), self.max_limit))
        self._window_start = time.monotonic()
        self._last_gain = 0.0

    # ---------------- 数据输入 ----------------
    def on_bytes(self, n: int) -> None:
        if n > 0:
            self._bytes += n

    def on_throttle(self, status: Optional[int] = None, retry_after: float = 0.0,
                    host: str = "") -> None:
        """429/503 等限流：乘性退避 + 锁定安全上限 + 冷却。"""
        with self._lock:
            old = self.limit
            new = int(old * self.backoff)
            if new >= old and old > self.min_limit:
                new = old - 1
            self.limit = max(self.min_limit, new)
            self.safe_cap = min(self.safe_cap, self.limit) if self.limit < self.safe_cap else self.safe_cap
            self.state = "settled"
            self._pending = None
            self.throttles += 1
            wait = max(self.cooldown, float(retry_after or 0.0))
            self.cooldown_until = time.monotonic() + wait
            self.events.append(AdaptEvent(time.monotonic(), "throttle", old, self.limit,
                                          f"HTTP {status} retry_after={retry_after:.0f}s {host}".strip()))

    # ---------------- 周期性评估 ----------------
    def evaluate(self) -> Optional[AdaptEvent]:
        """由 supervisor 周期调用；返回本次调整事件（无调整则 None）。"""
        if not self.enabled:
            return None
        now = time.monotonic()
        with self._lock:
            elapsed = now - self._window_start
            if elapsed < self.every:
                return None
            nbytes = self._bytes
            self._bytes = 0
            self._window_start = now
            speed = nbytes / elapsed if elapsed > 0 else 0.0
            if nbytes < self.min_probe_bytes and speed <= 0:
                self._last_speed = speed
                return None

            event: Optional[AdaptEvent] = None

            if self._pending is not None:
                prev_limit, prev_speed = self._pending
                self._pending = None
                improved = prev_speed > 0 and speed >= prev_speed * (1.0 + self.gain_threshold)
                if improved:
                    self._last_gain = (speed / prev_speed) - 1.0
                    event = AdaptEvent(now, "accept", prev_limit, self.limit,
                                       f"增益 {self._last_gain * 100:.1f}%")
                    self.state = "ramp"
                    self.cooldown_until = 0.0
                else:
                    old = self.limit
                    self.limit = max(self.min_limit, prev_limit)
                    self.state = "settled"
                    self.cooldown_until = now + self.cooldown
                    gain = ((speed / prev_speed) - 1) * 100 if prev_speed > 0 else 0.0
                    event = AdaptEvent(now, "revert", old, self.limit,
                                       f"增益 {gain:.1f}% < 阈值，判定饱和")
            else:
                ceiling = min(self.safe_cap, self.max_limit)
                if self.state == "settled":
                    if self._last_speed > 0 and speed < self._last_speed * (1 - config.ADAPT_REPROBE_DROP):
                        self.state = "ramp"
                        self.cooldown_until = 0.0
                        self.events.append(AdaptEvent(now, "reprobe", self.limit, self.limit,
                                                      "吞吐明显下跌，链路可能变化"))
                if self.state == "ramp" and now >= self.cooldown_until and self.limit < ceiling:
                    old = self.limit
                    self._pending = (old, speed)
                    inc = self._next_increment(old)
                    self.limit = min(ceiling, old + inc)
                    event = AdaptEvent(now, "probe", old, self.limit, f"尝试 +{inc} 连接")
                elif self.state == "settled" and now >= self.cooldown_until and self.limit < ceiling:
                    # 冷却结束，重新试探
                    old = self.limit
                    self._pending = (old, speed)
                    inc = self._next_increment(old)
                    self.limit = min(ceiling, old + inc)
                    self.state = "ramp"
                    event = AdaptEvent(now, "probe", old, self.limit, f"冷却结束重新试探 +{inc}")

            self._last_speed = speed
            if event is not None:
                self.events.append(event)
            return event

    def _next_increment(self, current: int) -> int:
        """步长策略：增益温和时 +1 精细逼近；增益显著说明单连接被限速，按比例放大快速逼近。"""
        if self._last_gain >= self.gain_threshold * 4:
            return max(self.step, int(round(current * self.growth)))
        if self._last_gain >= self.gain_threshold * 2:
            return max(self.step, min(4, int(round(current * 0.25))))
        return self.step

    # ---------------- 视图 ----------------
    @property
    def speed(self) -> float:
        return self._last_speed

    def snapshot(self) -> dict:
        return {
            "enabled": self.enabled,
            "limit": self.limit,
            "max_limit": self.max_limit,
            "safe_cap": self.safe_cap,
            "state": self.state,
            "last_speed": round(self._last_speed, 2),
            "throttles": self.throttles,
            "events": [e.to_dict() for e in list(self.events)[-8:]],
        }


class ScaleGate:
    """可动态伸缩的并发闸门：limit 调整后立即生效，无需重启线程。"""

    def __init__(self, limit: int):
        self._cv = threading.Condition()
        self._limit = max(1, int(limit))
        self._active = 0
        self._stopped = False

    def set_limit(self, n: int) -> None:
        with self._cv:
            self._limit = max(1, int(n))
            self._cv.notify_all()

    @property
    def limit(self) -> int:
        with self._cv:
            return self._limit

    def acquire(self, timeout: float = 0.5) -> bool:
        with self._cv:
            if self._stopped:
                return False
            if self._active < self._limit:
                self._active += 1
                return True
            self._cv.wait(timeout)
            if self._stopped:
                return False
            if self._active < self._limit:
                self._active += 1
                return True
            return False

    def release(self) -> None:
        with self._cv:
            if self._active > 0:
                self._active -= 1
            self._cv.notify_all()

    def stop(self) -> None:
        with self._cv:
            self._stopped = True
            self._cv.notify_all()

    def active(self) -> int:
        with self._cv:
            return self._active
