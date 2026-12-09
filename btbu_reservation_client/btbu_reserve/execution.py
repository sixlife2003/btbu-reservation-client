"""Orchestrate reservation jobs for desktop and command-line callers."""
from __future__ import annotations

from threading import Event
from typing import Sequence

from .client import ReservationClient
from .clock import ServerClock
from .models import AppConfig, ReservationRequest, UserConfig, validate_request
from .runner import DualUserRunner, ReservationRunner, RunSummary


def run_reservations(
    config: AppConfig,
    tasks: Sequence[tuple[UserConfig, ReservationRequest]],
    stop_event: Event,
    *,
    timed: bool,
    logger,
    on_result=None,
    on_seat_switch=None,
    on_tick=None,
    on_clock=None,
    prewarm_immediate: bool = True,
) -> dict[str, RunSummary]:
    """Report attempts and seat changes by account, returning no summaries if stopped before launch."""
    if len(tasks) not in (1, 2) or len({request.user_key for _, request in tasks}) != len(tasks):
        raise ValueError("请选择一个账号或两个不同账号")
    for user, request in tasks:
        user.validate_credentials(require_device=False)
        validate_request(request)

    user, request = tasks[0]
    if timed and not request.target_time:
        raise ValueError("定时预约必须填写目标发送时间")
    if stop_event.is_set():
        return {}

    client = ReservationClient(config, logger=logger)
    try:
        if timed:
            clock = ServerClock(client.session, config.base_url, timeout=client.timeout, logger=logger)
            if on_clock:
                def report_clock(message):
                    logger(message)
                    if clock.samples:
                        on_clock(clock.offset_seconds, min(sample.rtt_seconds for sample in clock.samples))

                clock.logger = report_clock
            if not clock.coordinate_timed_launch(
                request.target_time, request.advance_seconds, lambda: client.prewarm(user), stop_event,
                sample_count=config.clock_samples, resync_lead_seconds=config.resync_lead_seconds,
                prewarm_lead_seconds=config.prewarm_lead_seconds, on_tick=on_tick,
            ):
                return {}
        elif prewarm_immediate:
            client.prewarm(user)

        if stop_event.is_set():
            return {}
        if on_tick:
            on_tick(0, "正在预约", 0)
        if len(tasks) == 2:
            runner = DualUserRunner(config, client_factory=lambda _key: ReservationClient(config, logger=logger))
            return runner.run(tasks, stop_event, on_result, on_seat_switch).summaries

        key = request.user_key
        summary = ReservationRunner(client).run(
            user, request, stop_event,
            (lambda attempt, result: on_result(key, attempt, result)) if on_result else None,
            (lambda previous, following: on_seat_switch(key, previous, following)) if on_seat_switch else None,
        )
        return {key: summary}
    finally:
        client.close()
