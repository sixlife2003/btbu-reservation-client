import tempfile
import unittest
from pathlib import Path

from reservation_core import (
    AppConfig,
    ClockSample,
    ConfigStore,
    ReservationRequest,
    ReservationResult,
    ReservationRunner,
    ResponseKind,
    SendProfile,
    UserConfig,
    calculate_offset,
    classify_response,
    mask_secret,
    parse_http_date,
    validate_request,
)


class FakeResponse:
    def __init__(self, status_code, data=None, headers=None, content=True):
        self.status_code = status_code
        self._data = data
        self.headers = headers or {}
        self.content = b"x" if content else b""

    def json(self):
        if isinstance(self._data, Exception):
            raise self._data
        return self._data


def valid_request(**changes):
    values = {
        "user_key": "user1",
        "device_id": 101,
        "begin_time": "2026-07-23 10:00:00",
        "end_time": "2026-07-23 20:00:00",
        "target_time": "2026-07-22 23:09:59",
        "advance_seconds": 1.5,
        "duration_seconds": 5.0,
        "mode": "standard",
    }
    values.update(changes)
    return ReservationRequest(**values)


class ValidationTests(unittest.TestCase):
    def test_valid_request_is_accepted(self):
        validate_request(valid_request())

    def test_rejects_end_before_begin(self):
        with self.assertRaisesRegex(ValueError, "结束时间"):
            validate_request(valid_request(end_time="2026-07-23 09:00:00"))

    def test_rejects_invalid_device(self):
        with self.assertRaisesRegex(ValueError, "座位号"):
            validate_request(valid_request(device_id=0))

    def test_rejects_excessive_duration(self):
        with self.assertRaisesRegex(ValueError, "持续时间"):
            validate_request(valid_request(duration_seconds=61))

    def test_rejects_unknown_mode(self):
        with self.assertRaisesRegex(ValueError, "发送模式"):
            validate_request(valid_request(mode="unbounded"))


class ClockTests(unittest.TestCase):
    def test_http_date_is_parsed_as_utc(self):
        self.assertEqual(
            parse_http_date("Wed, 21 Oct 2015 07:28:00 GMT"),
            1445412480.0,
        )

    def test_clock_uses_median_of_fast_samples(self):
        offset = calculate_offset(
            [
                ClockSample(rtt_seconds=0.010, offset_seconds=1.0),
                ClockSample(rtt_seconds=0.020, offset_seconds=1.2),
                ClockSample(rtt_seconds=1.000, offset_seconds=20.0),
            ],
            fastest_count=2,
        )
        self.assertAlmostEqual(offset, 1.1)

    def test_clock_rejects_empty_samples(self):
        with self.assertRaisesRegex(ValueError, "校时样本"):
            calculate_offset([])


class ResponseTests(unittest.TestCase):
    def test_classifies_success(self):
        result = classify_response(
            FakeResponse(200, {"code": 200, "message": "ok"}), 12.0
        )
        self.assertEqual(result.kind, ResponseKind.SUCCESS)
        self.assertTrue(result.success)

    def test_classifies_authentication_failure(self):
        result = classify_response(FakeResponse(401, {"message": "expired"}), 1.0)
        self.assertEqual(result.kind, ResponseKind.AUTH_ERROR)

    def test_classifies_rate_limit_and_retry_after(self):
        result = classify_response(
            FakeResponse(429, {"message": "too many"}, {"Retry-After": "3"}),
            2.0,
        )
        self.assertEqual(result.kind, ResponseKind.RATE_LIMITED)
        self.assertEqual(result.retry_after, 3.0)

    def test_classifies_server_error_as_retryable(self):
        result = classify_response(FakeResponse(503, {}), 4.0)
        self.assertEqual(result.kind, ResponseKind.RETRYABLE)

    def test_classifies_business_failure_as_terminal(self):
        result = classify_response(
            FakeResponse(200, {"code": 400, "message": "该座位已被预约"}), 5.0
        )
        self.assertEqual(result.kind, ResponseKind.TERMINAL_FAILURE)


class ConfigTests(unittest.TestCase):
    def test_mask_secret_never_returns_complete_value(self):
        self.assertEqual(mask_secret("abcdefghijkl"), "abcd…ijkl")
        self.assertEqual(mask_secret("abc"), "***")
        self.assertEqual(mask_secret(""), "未设置")

    def test_config_round_trip(self):
        config = AppConfig(
            current_user="user1",
            users={
                "user1": UserConfig(
                    name="测试用户",
                    token="secret-token",
                    cookie="secret-cookie",
                    student_id=123,
                    device_id=456,
                )
            },
        )
        with tempfile.TemporaryDirectory() as directory:
            store = ConfigStore(Path(directory) / "config.json")
            store.save(config)
            loaded = store.load()

        self.assertEqual(loaded, config)


class FakeClient:
    def __init__(self, results):
        self.results = list(results)
        self.calls = 0

    def send_once(self, user, request, attempt):
        del user, request, attempt
        self.calls += 1
        return self.results.pop(0)


class FakeTime:
    def __init__(self):
        self.now = 0.0
        self.waits = []

    def monotonic(self):
        return self.now

    def wait(self, seconds):
        self.waits.append(seconds)
        self.now += seconds
        return False


def result(kind, retry_after=None):
    return ReservationResult(
        kind=kind,
        status_code=200,
        message=kind.value,
        elapsed_ms=1.0,
        retry_after=retry_after,
    )


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.user = UserConfig("用户", "token", "cookie", 1, 2)
        self.profile = {"standard": SendProfile(interval_seconds=0.1, max_attempts=5)}

    def make_runner(self, results):
        fake_time = FakeTime()
        runner = ReservationRunner(
            FakeClient(results),
            profiles=self.profile,
            monotonic=fake_time.monotonic,
            waiter=fake_time.wait,
        )
        return runner, fake_time

    def test_runner_stops_after_success(self):
        runner, _ = self.make_runner(
            [result(ResponseKind.SUCCESS), result(ResponseKind.SUCCESS)]
        )
        summary = runner.run(self.user, valid_request())
        self.assertEqual(summary.attempts, 1)
        self.assertEqual(summary.stop_reason, "success")

    def test_runner_stops_after_auth_error(self):
        runner, _ = self.make_runner(
            [result(ResponseKind.AUTH_ERROR), result(ResponseKind.SUCCESS)]
        )
        summary = runner.run(self.user, valid_request())
        self.assertEqual(summary.attempts, 1)
        self.assertEqual(summary.stop_reason, "auth_error")

    def test_runner_respects_retry_after_then_can_succeed(self):
        runner, fake_time = self.make_runner(
            [
                result(ResponseKind.RATE_LIMITED, retry_after=2.0),
                result(ResponseKind.SUCCESS),
            ]
        )
        summary = runner.run(self.user, valid_request(duration_seconds=5.0))
        self.assertEqual(summary.attempts, 2)
        self.assertEqual(fake_time.waits[0], 2.0)
        self.assertEqual(summary.stop_reason, "success")

    def test_runner_stops_after_terminal_business_failure(self):
        runner, _ = self.make_runner(
            [result(ResponseKind.TERMINAL_FAILURE), result(ResponseKind.SUCCESS)]
        )
        summary = runner.run(self.user, valid_request())
        self.assertEqual(summary.attempts, 1)
        self.assertEqual(summary.stop_reason, "terminal_failure")


if __name__ == "__main__":
    unittest.main()
