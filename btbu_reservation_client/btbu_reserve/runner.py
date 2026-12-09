from __future__ import annotations
import inspect
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Dict, Mapping, Optional
from .models import DEFAULT_PROFILES, AppConfig, UserConfig, ReservationRequest, SendProfile, validate_request
from .protocol import ReservationResult, ResponseKind
from .client import ReservationClient

@dataclass(frozen=True)
class RunSummary:
    attempts: int
    successes: int
    stop_reason: str
    elapsed_seconds: float
    last_result: Optional[ReservationResult] = None
    final_device_id: Optional[int] = None
    switched_seats: tuple[int, ...] = ()


class ReservationRunner:
    """Run a finite, cancellable series of requests with terminal stop rules."""

    def __init__(
        self,
        client: Any,
        profiles: Mapping[str, SendProfile] = DEFAULT_PROFILES,
        monotonic: Callable[[], float] = time.monotonic,
        waiter: Callable[[float], Any] = time.sleep,
    ):
        self.client = client
        self.profiles = profiles
        self.monotonic = monotonic
        self.waiter = waiter

    def run(
        self,
        user: UserConfig,
        request: ReservationRequest,
        stop_event: Optional[threading.Event] = None,
        on_result: Optional[Callable[[int, ReservationResult], None]] = None,
        on_seat_switch: Optional[Callable[[int, int], None]] = None,
    ) -> RunSummary:
        validate_request(request, self.profiles)
        profile = self.profiles[request.mode]
        started = self.monotonic()
        deadline = started + request.duration_seconds
        attempts = 0
        successes = 0
        rate_limit_count = 0
        last_result: Optional[ReservationResult] = None
        stop_reason = "duration"
        candidates = request.candidate_devices()
        seat_index = 0
        switched_seats = []
        parameters = inspect.signature(self.client.send_once).parameters.values()
        accepts_device = any(p.name == "device_id" or p.kind == p.VAR_KEYWORD for p in parameters)

        def cancelled() -> bool:
            return bool(stop_event and stop_event.is_set())

        def wait(delay: float) -> bool:
            if stop_event:
                return stop_event.wait(delay)
            return bool(self.waiter(delay))

        while attempts < profile.max_attempts and self.monotonic() < deadline:
            if cancelled():
                stop_reason = "cancelled"
                break
            attempts += 1
            if accepts_device:
                last_result = self.client.send_once(user, request, attempts, device_id=candidates[seat_index])
            else:
                from dataclasses import replace
                last_result = self.client.send_once(user, replace(request, device_id=candidates[seat_index]), attempts)
            if on_result:
                on_result(attempts, last_result)

            if last_result.kind is ResponseKind.SUCCESS:
                successes = 1
                stop_reason = "success"
                break
            if last_result.kind is ResponseKind.AUTH_ERROR:
                stop_reason = "auth_error"
                break
            if last_result.kind is ResponseKind.TERMINAL_FAILURE:
                if last_result.seat_conflict and seat_index + 1 < len(candidates):
                    previous = candidates[seat_index]
                    seat_index += 1
                    switched_seats.append(candidates[seat_index])
                    if on_seat_switch:
                        on_seat_switch(previous, candidates[seat_index])
                    continue
                stop_reason = "terminal_failure"
                break

            if last_result.kind is ResponseKind.RATE_LIMITED:
                rate_limit_count += 1
                if rate_limit_count >= 3:
                    stop_reason = "rate_limited"
                    break
                delay = last_result.retry_after
                if delay is None:
                    delay = min(8.0, 1.0 * (2 ** (rate_limit_count - 1)))
                delay = max(0.0, delay)
            else:
                rate_limit_count = 0
                delay = profile.interval_seconds

            if wait(min(delay, max(0.0, deadline - self.monotonic()))):
                stop_reason = "cancelled"
                break
        else:
            if attempts >= profile.max_attempts:
                stop_reason = "attempt_limit"

        return RunSummary(
            attempts=attempts,
            successes=successes,
            stop_reason=stop_reason,
            elapsed_seconds=max(0.0, self.monotonic() - started),
            last_result=last_result,
            final_device_id=candidates[seat_index],
            switched_seats=tuple(switched_seats),
        )


@dataclass(frozen=True)
class DualUserResult:
    summaries: Dict[str, RunSummary]

    def __getitem__(self, user_key: str) -> RunSummary:
        return self.summaries[user_key]


class DualUserRunner:
    """Each worker owns and closes a separate HTTP client and cookie jar."""
    def __init__(self, config: Optional[AppConfig] = None, client_factory=None, **runner_options):
        self.config = config or AppConfig()
        self.client_factory = client_factory or (lambda _key: ReservationClient(self.config))
        self.runner_options = runner_options

    def run(self, tasks, stop_event: Optional[threading.Event] = None,
            on_result=None, on_seat_switch=None) -> DualUserResult:
        tasks = list(tasks)
        if len(tasks) != 2 or len({request.user_key for _, request in tasks}) != 2:
            raise ValueError("双用户任务必须包含两个不同用户")
        stop_event = stop_event if stop_event is not None else threading.Event()

        def execute(task):
            user, request = task
            client = self.client_factory(request.user_key)
            try:
                return ReservationRunner(client, **self.runner_options).run(user, request, stop_event,
                    (lambda attempt, result: on_result(request.user_key, attempt, result)) if on_result else None,
                    (lambda prev, nxt: on_seat_switch(request.user_key, prev, nxt)) if on_seat_switch else None)
            finally:
                client.close()

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [(request.user_key, executor.submit(execute, (user, request))) for user, request in tasks]
            try:
                return DualUserResult({key: future.result() for key, future in futures})
            except BaseException:
                stop_event.set()
                raise


