from __future__ import annotations
import statistics
import threading
import time
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Iterable, List, Optional
import requests
from .models import parse_local_datetime

@dataclass(frozen=True)
class ClockSample:
    rtt_seconds: float
    offset_seconds: float


def parse_http_date(value: str) -> float:
    parsed = parsedate_to_datetime(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).timestamp()


def calculate_offset(
    samples: Iterable[ClockSample], fastest_count: int = 3
) -> float:
    values = list(samples)
    if not values:
        raise ValueError("没有可用的校时样本")
    count = max(1, min(int(fastest_count), len(values)))
    fastest = sorted(values, key=lambda sample: sample.rtt_seconds)[:count]
    return float(statistics.median(sample.offset_seconds for sample in fastest))


class ServerClock:
    """Estimate server clock offset and map waits to a monotonic clock."""

    def __init__(
        self,
        session: requests.Session,
        base_url: str,
        timeout: tuple[float, float] = (1.5, 2.5),
        wall_clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        waiter: Callable[[float], Any] = time.sleep,
        logger: Optional[Callable[[str], None]] = None,
    ):
        self.session = session
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.wall_clock = wall_clock
        self.monotonic = monotonic
        self.waiter = waiter
        self.logger = logger or (lambda _message: None)
        self.offset_seconds = 0.0
        self.samples: List[ClockSample] = []

    def synchronize(self, sample_count: int = 5) -> float:
        samples: List[ClockSample] = []
        sample_count = max(1, min(9, int(sample_count)))
        for index in range(sample_count):
            wall_start = self.wall_clock()
            mono_start = self.monotonic()
            try:
                try:
                    response = self.session.head(self.base_url, timeout=self.timeout)
                    if response.status_code >= 400 or not response.headers.get("Date"):
                        raise ValueError("HEAD 未返回有效时间头")
                    parse_http_date(response.headers["Date"])
                except (requests.RequestException, ValueError, TypeError, OverflowError):
                    wall_start = self.wall_clock()
                    mono_start = self.monotonic()
                    response = self.session.get(self.base_url + "/ic-web/seatMenu",
                                                headers={"lan": "1"}, timeout=self.timeout)
                if response.status_code != 200:
                    raise ValueError("校时端点不可用")
                rtt = max(0.0, self.monotonic() - mono_start)
                date_value = response.headers.get("Date", "")
                if date_value:
                    server_time = parse_http_date(date_value)
                    samples.append(
                        ClockSample(
                            rtt_seconds=rtt,
                            offset_seconds=server_time - (wall_start + rtt / 2),
                        )
                    )
            except (requests.RequestException, ValueError, TypeError, OverflowError):
                self.logger(f"校时样本 {index + 1} 失败")
            if index + 1 < sample_count:
                self.waiter(0.05)
        if not samples:
            raise ConnectionError("服务器未返回可用的 Date 时间头")
        self.samples = samples
        self.offset_seconds = calculate_offset(samples, fastest_count=min(3, len(samples)))
        best_rtt = min(sample.rtt_seconds for sample in samples)
        self.logger(
            f"校时完成：有效样本 {len(samples)}，最低 RTT {best_rtt * 1000:.0f} ms，"
            f"时钟偏移 {self.offset_seconds * 1000:+.0f} ms"
        )
        return self.offset_seconds

    def server_now(self) -> float:
        return self.wall_clock() + self.offset_seconds

    def wait_until(
        self,
        target_time: str,
        advance_seconds: float = 0.0,
        stop_event: Optional[threading.Event] = None,
        on_tick: Optional[Callable[[float], None]] = None,
    ) -> bool:
        target_epoch = parse_local_datetime(target_time).timestamp() - advance_seconds
        remaining = target_epoch - self.server_now()
        if stop_event and stop_event.is_set():
            return False
        if remaining <= 0:
            if on_tick:
                on_tick(0.0)
            return True
        deadline = self.monotonic() + remaining
        while True:
            if stop_event and stop_event.is_set():
                return False
            remaining = deadline - self.monotonic()
            if on_tick:
                on_tick(max(0.0, remaining))
            if remaining <= 0:
                return True
            delay = min(remaining, 0.25 if remaining > 0.05 else 0.005)
            if stop_event:
                if stop_event.wait(delay):
                    return False
            else:
                self.waiter(delay)

    def coordinate_timed_launch(
        self, target_time: str, advance_seconds: float,
        prewarm_fn: Callable[[], Any], stop_event: Optional[threading.Event] = None,
        sample_count: int = 5, resync_lead_seconds: float = 25.0,
        prewarm_lead_seconds: float = 8.0,
        on_tick: Optional[Callable[[float, str, float], None]] = None,
    ) -> bool:
        target = parse_local_datetime(target_time).timestamp() - advance_seconds

        def sync():
            try:
                self.synchronize(sample_count)
            except (ConnectionError, requests.RequestException, ValueError):
                self.logger("服务器校时不可用，沿用当前时钟")

        def wait_stage(lead: float, stage: str) -> bool:
            return self.wait_until(target_time, advance_seconds + lead, stop_event,
                lambda remaining: on_tick(remaining + lead, stage, self.offset_seconds) if on_tick else None)

        if stop_event and stop_event.is_set():
            return False
        sync()
        remaining = target - self.server_now()
        if on_tick:
            on_tick(max(0.0, remaining), "同步完成", self.offset_seconds)
        if remaining > resync_lead_seconds + 10.0:
            if not wait_stage(resync_lead_seconds, "等待复校"):
                return False
            try:
                self.synchronize(min(3, sample_count))
            except (ConnectionError, requests.RequestException, ValueError):
                self.logger("发射前复校失败，沿用当前时钟")
        if target - self.server_now() > prewarm_lead_seconds:
            if not wait_stage(prewarm_lead_seconds, "等待预热"):
                return False
        if stop_event and stop_event.is_set():
            return False
        if target - self.server_now() > 0.5:
            if on_tick:
                on_tick(target - self.server_now(), "连接预热", self.offset_seconds)
            try:
                prewarm_fn()
            except Exception:
                self.logger("连接预热失败，将在计划时刻继续")
        return wait_stage(0.0, "等待发射")


