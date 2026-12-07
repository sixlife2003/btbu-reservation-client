"""Offline v2 contract tests. Credentials are generated synthetic values only."""
import json
import os
import tempfile
import threading
import unittest
import uuid
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from btbu_reserve import *
from test_reservation_core import FakeResponse, FakeTime, valid_request


def synthetic_user():
    return UserConfig(token=uuid.uuid4().hex, cookie="ic-cookie=" + uuid.uuid4().hex,
                      student_id=1, device_id=2)


class ProtocolV2Tests(unittest.TestCase):
    def test_real_retry_messages(self):
        for message in ("请在23:10后开始预约", "当前设备正在被预约，请稍后重试"):
            with self.subTest(message=message):
                result = classify_response(FakeResponse(200, {"code": 1, "message": message}), 1)
                self.assertIs(result.kind, ResponseKind.RETRYABLE)
                self.assertFalse(result.seat_conflict)

    def test_real_success(self):
        self.assertTrue(classify_response(FakeResponse(200, {"code": 0, "message": "新增成功"}), 1).success)

    def test_authentication_has_priority_over_success(self):
        for code in (0, 200, 300, -2, 401, 403):
            result = classify_response(FakeResponse(200, {"code": code, "message": "用户未登录，请重新登录", "success": True}), 1)
            self.assertIs(result.kind, ResponseKind.AUTH_ERROR)

    def test_success_code_with_error_semantics_is_rejected(self):
        for message in ("新增失败", "请求错误", "业务异常"):
            self.assertFalse(classify_response(FakeResponse(200, {"code": 0, "message": message}), 1).success)

    def test_account_failure_is_not_seat_conflict(self):
        for message in ("您在该时段已有预约", "不能重复预约", "违约", "黑名单", "您已有预约，该座位已被预约"):
            result = classify_response(FakeResponse(200, {"code": 1, "message": message}), 1)
            self.assertIs(result.kind, ResponseKind.TERMINAL_FAILURE)
            self.assertFalse(result.seat_conflict)

    def test_retry_after_http_date(self):
        with patch("btbu_reserve.protocol.time.time", return_value=1445412470):
            result = classify_response(FakeResponse(429, {}, {"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}), 1)
            self.assertEqual(result.retry_after, 10)


class ClientV2Tests(unittest.TestCase):
    def setUp(self):
        self.user = synthetic_user()
        self.config = AppConfig(users={"user1": self.user})
        self.session = Mock()
        self.client = ReservationClient(self.config, self.session)

    def test_connection_rejects_real_code_300(self):
        self.session.get.return_value = FakeResponse(200, {"code": 300, "message": "用户未登录，请重新登录", "data": None})
        self.assertFalse(self.client.test_connection(self.user).ok)
        self.assertTrue(self.session.get.call_args.args[0].endswith("/ic-web/auth/userInfo"))

    def test_connection_detects_account(self):
        self.session.get.return_value = FakeResponse(200, {"code": 0, "data": {"accNo": str(self.user.student_id), "trueName": "测试用户"}})
        report = self.client.test_connection(self.user)
        self.assertTrue(report.ok)
        self.assertEqual(report.detected_student_id, self.user.student_id)
        self.assertEqual(report.detected_name, "测试用户")

    def test_connection_falls_back_only_for_404(self):
        self.session.get.side_effect = [FakeResponse(404, {}), FakeResponse(200, {"code": 200})]
        self.assertTrue(self.client.test_connection(self.user).ok)
        self.assertTrue(self.session.get.call_args.args[0].endswith("/ic-web/user/current"))

    def test_connection_checks_json_business_codes(self):
        for code in (1, 300, -2, 401, 403, "invalid-code"):
            self.session.get.return_value = FakeResponse(200, {"code": code})
            self.assertFalse(self.client.test_connection(self.user).ok)

    def test_connection_empty_body_legacy_compatibility(self):
        self.session.get.return_value = FakeResponse(200, ValueError(), content=False)
        self.assertTrue(self.client.test_connection(self.user).ok)

    def test_prewarm_uses_seat_menu_and_bounded_timeout(self):
        self.client.prewarm(self.user)
        args = self.session.get.call_args
        self.assertTrue(args.args[0].endswith("/ic-web/seatMenu"))
        self.assertEqual(args.kwargs["headers"]["lan"], "1")
        self.assertEqual(args.kwargs["timeout"], (1.2, 1.5))

    def test_seat_menu_public_and_normalized(self):
        self.session.get.return_value = FakeResponse(200, {"code": 0, "data": [{"id": 1, "name": "校区", "children": [{"id": 2, "children": [{"id": 3, "totalCount": 5}]}]}]})
        tree = self.client.fetch_seat_menu()
        self.assertEqual(tree[0]["children"][0]["children"][0]["totalCount"], 5)
        self.assertEqual(self.session.get.call_args.kwargs["headers"], {"lan": "1"})

    def test_room_seat_window_and_query(self):
        self.session.get.return_value = FakeResponse(200, {"code": 0, "data": [
            {"devId": 2, "devName": "座位", "openStart": "08:00", "openEnd": "22:00", "resvInfo": [{"resvBeginTime": "2026-12-08 10:00:00", "resvEndTime": "2026-12-08 11:00:00"}]},
            {"devId": 3, "resvInfo": [], "coordinate": "32.5,47,16"}]})
        seats = self.client.fetch_room_seats(self.user, 1, "2026-12-08", "10:30", "12:00")
        self.assertFalse(seats[0]["available_for_window"])
        self.assertTrue(seats[1]["available_for_window"])
        self.assertEqual(seats[1]["coordinate"], "32.5,47,16")
        self.assertEqual(self.session.get.call_args.kwargs["params"], {"roomIds": "1", "resvDates": "20261208", "sysKind": "8"})
        seats = self.client.fetch_room_seats(self.user, 1, "20261208", "11:00", "12:00")
        self.assertTrue(seats[0]["available_for_window"])

    def test_authenticated_reads_reject_expiry(self):
        self.session.get.return_value = FakeResponse(200, {"code": 300, "message": "用户未登录，请重新登录"})
        with self.assertRaisesRegex(PermissionError, "未登录"):
            self.client.fetch_room_seats(self.user, 1, "20261208")

    def test_floorplan_uses_official_metadata_and_same_host_image(self):
        download = Mock(status_code=200)
        download.iter_content.return_value = [b"room", b" image"]
        download_context = Mock()
        download_context.__enter__ = Mock(return_value=download)
        download_context.__exit__ = Mock(return_value=False)
        self.session.get.side_effect = [
            FakeResponse(200, {"code": 0, "data": {"content": "/upload/room.jpg"}}),
            download_context,
        ]
        self.assertEqual(self.client.fetch_room_floorplan(self.user, 7), b"room image")
        metadata, image = self.session.get.call_args_list
        self.assertTrue(metadata.args[0].endswith("/ic-web/sysInfo"))
        self.assertEqual(metadata.kwargs["params"], {"sysType": 2, "sysValue": 7, "sysKind": 16})
        self.assertTrue(image.args[0].endswith("/ic-web/upload/room.jpg"))
        self.assertFalse(image.kwargs["allow_redirects"])
        self.session.get.side_effect = [
            FakeResponse(200, {"code": 0, "data": {"content": "//example.com/room.jpg"}}),
        ]
        with self.assertRaisesRegex(ValueError, "地址无效"):
            self.client.fetch_room_floorplan(self.user, 7)

    def test_reservation_list_and_punish_endpoints(self):
        self.session.get.return_value = FakeResponse(200, {"code": 0, "data": []})
        self.assertEqual(self.client.fetch_my_reservations(self.user, "2026-12-08", "2026-12-09"), [])
        self.assertEqual(self.session.get.call_args.kwargs["params"]["needStatus"], 6)
        self.session.get.return_value = FakeResponse(200, {"code": 0, "data": {"count": 0}})
        self.assertEqual(self.client.fetch_punish_info(self.user), {"count": 0})

    def test_post_endpoints_and_payload_offline_only(self):
        self.session.post.return_value = FakeResponse(200, {"code": 0})
        self.assertTrue(self.client.send_once(self.user, valid_request(), 1, device_id=3).success)
        self.assertEqual(self.session.post.call_args.kwargs["json"]["resvDev"], [3])
        self.assertEqual(self.session.post.call_args.kwargs["json"]["resvMember"], [self.user.student_id])
        self.assertTrue(self.client.cancel_reservation(self.user, "synthetic-uuid").success)
        self.assertTrue(self.session.post.call_args.args[0].endswith("/reserve/delete"))
        self.assertTrue(self.client.end_reservation_ahead(self.user, "synthetic-uuid").success)
        self.assertTrue(self.session.post.call_args.args[0].endswith("/reserve/endAhaed"))

    def test_session_never_automatically_retries_post(self):
        session = ReservationClient._build_session()
        try:
            retry = session.get_adapter("http://").max_retries
            self.assertEqual(retry.allowed_methods, frozenset({"GET", "HEAD"}))
        finally:
            session.close()

    def test_error_messages_redact_echoed_credentials(self):
        self.session.get.side_effect = requests.ConnectionError(self.user.token)
        self.assertNotIn(self.user.token, self.client.test_connection(self.user).message)

    def test_external_user_credentials_are_redacted_too(self):
        user = synthetic_user()
        self.session.post.return_value = FakeResponse(200, {"code": 1, "message": user.token})
        result = self.client.send_once(user, valid_request(), 1)
        self.assertNotIn(user.token, result.message)


class RunnerV2Tests(unittest.TestCase):
    def run_results(self, messages):
        fake_time, client = FakeTime(), Mock()
        client.send_once.side_effect = [classify_response(FakeResponse(200, data), 1) for data in messages]
        switches = []
        runner = ReservationRunner(client, monotonic=fake_time.monotonic, waiter=fake_time.wait)
        summary = runner.run(synthetic_user(), valid_request(device_id=101742101, backup_device_ids=(101742099,)),
                             on_seat_switch=lambda prev, nxt: switches.append((prev, nxt)))
        return summary, client, fake_time, switches

    def test_backup_seat_switches_without_waiting(self):
        summary, client, timer, switches = self.run_results([{"code": 1, "message": "该座位已被预约"}, {"code": 0, "message": "新增成功"}])
        self.assertEqual(summary.stop_reason, "success")
        self.assertEqual(summary.attempts, 2)
        self.assertEqual(summary.final_device_id, 101742099)
        self.assertEqual(summary.switched_seats, (101742099,))
        self.assertEqual(switches, [(101742101, 101742099)])
        self.assertEqual(timer.waits, [])
        self.assertEqual([call.kwargs["device_id"] for call in client.send_once.call_args_list], [101742101, 101742099])

    def test_account_block_never_tries_backup(self):
        summary, client, _, switches = self.run_results([{"code": 1, "message": "您在该时段已有预约"}])
        self.assertEqual(summary.stop_reason, "terminal_failure")
        self.assertEqual(summary.attempts, 1)
        self.assertEqual(switches, [])

    def test_legacy_three_argument_client_handles_backup(self):
        class LegacyClient:
            def __init__(self):
                self.seats = []
            def send_once(self, user, request, attempt):
                self.seats.append(request.device_id)
                return ReservationResult(ResponseKind.TERMINAL_FAILURE if attempt == 1 else ResponseKind.SUCCESS,
                                         200, "", 1, seat_conflict=attempt == 1)
        client = LegacyClient()
        summary = ReservationRunner(client).run(synthetic_user(), valid_request(backup_device_ids=(2,)))
        self.assertEqual(client.seats, [101, 2])
        self.assertTrue(summary.last_result.success)

    def test_retry_after_beyond_deadline_ends_without_another_request(self):
        fake_time, client = FakeTime(), Mock()
        client.send_once.return_value = ReservationResult(ResponseKind.RATE_LIMITED, 429, "", 1, retry_after=45)
        summary = ReservationRunner(client, monotonic=fake_time.monotonic, waiter=fake_time.wait).run(synthetic_user(), valid_request())
        self.assertEqual(fake_time.waits, [5])
        self.assertEqual(summary.attempts, 1)
        self.assertEqual(summary.stop_reason, "duration")

    def test_dual_user_isolation_and_independent_completion(self):
        barrier, clients = threading.Barrier(2), {}
        class IsolatedClient:
            def __init__(self):
                self.session = requests.Session()
                self.calls = 0
                self.closed = False
            def send_once(self, user, request, attempt, device_id=None):
                self.calls += 1
                barrier.wait(timeout=3)
                self.session.cookies.set("synthetic", request.user_key)
                kind = ResponseKind.SUCCESS if request.user_key == "user1" else ResponseKind.AUTH_ERROR
                return ReservationResult(kind, 200, "", 1)
            def close(self):
                self.closed = True
                self.session.close()
        def factory(key):
            clients[key] = IsolatedClient()
            return clients[key]
        result = DualUserRunner(client_factory=factory).run([(synthetic_user(), valid_request()),
                    (synthetic_user(), valid_request(user_key="user2"))])
        self.assertEqual(result.summaries["user1"].stop_reason, "success")
        self.assertEqual(result["user2"].stop_reason, "auth_error")
        self.assertIsNot(clients["user1"].session, clients["user2"].session)
        for key, client in clients.items():
            self.assertTrue(client.closed)
            self.assertEqual(client.session.cookies.get("synthetic"), key)


class ClockV2Tests(unittest.TestCase):
    def test_offset_uses_request_midpoint(self):
        session, timer = Mock(), FakeTime()
        def head(*args, **kwargs):
            timer.now += .2
            return FakeResponse(200, headers={"Date": "Wed, 21 Oct 2015 07:28:00 GMT"})
        session.head.side_effect = head
        clock = ServerClock(session, DEFAULT_BASE_URL, wall_clock=lambda: 1445412480 + timer.now,
                            monotonic=timer.monotonic, waiter=timer.wait)
        self.assertAlmostEqual(clock.synchronize(1), -.1, places=5)

    def test_head_missing_date_falls_back_to_public_seat_menu(self):
        session = Mock()
        session.head.return_value = FakeResponse(200)
        session.get.return_value = FakeResponse(200, headers={"Date": "Wed, 21 Oct 2015 07:28:00 GMT"})
        clock = ServerClock(session, DEFAULT_BASE_URL, wall_clock=lambda: 1445412479, monotonic=lambda: 0)
        self.assertEqual(clock.synchronize(1), 1)
        self.assertTrue(session.get.call_args.args[0].endswith("/ic-web/seatMenu"))
        self.assertEqual(session.get.call_args.kwargs["headers"], {"lan": "1"})

    def test_head_network_failure_falls_back(self):
        session = Mock()
        session.head.side_effect = requests.Timeout()
        session.get.return_value = FakeResponse(200, headers={"Date": "Wed, 21 Oct 2015 07:28:00 GMT"})
        clock = ServerClock(session, DEFAULT_BASE_URL)
        clock.synchronize(1)
        self.assertEqual(len(clock.samples), 1)

    def test_two_stage_resync_and_prewarm_monotonic_finish(self):
        timer, ticks, warmed, synced = FakeTime(), [], [], []
        epoch = datetime(2026, 12, 7, 12).timestamp()
        # Simulate a wall-clock jump during the final countdown: monotonic still wins.
        clock = ServerClock(Mock(), DEFAULT_BASE_URL, wall_clock=lambda: epoch + timer.now,
                            monotonic=timer.monotonic, waiter=timer.wait)
        def sync(count):
            synced.append((count, timer.now))
            clock.offset_seconds = 0
            return 0
        clock.synchronize = sync
        target = datetime.fromtimestamp(epoch + 100).strftime(DATETIME_FORMAT)
        self.assertTrue(clock.coordinate_timed_launch(target, 1.5, lambda: warmed.append(timer.now),
                        on_tick=lambda *args: ticks.append(args)))
        self.assertEqual(synced, [(5, 0), (3, 73.5)])
        self.assertEqual(warmed, [90.5])
        self.assertAlmostEqual(timer.now, 98.5)
        self.assertEqual(ticks[-1][0], 0)

    def test_wait_until_monotonic_ignores_wall_jump(self):
        timer = FakeTime()
        epoch = datetime(2026, 12, 7, 12).timestamp()
        wall = Mock(side_effect=[epoch, epoch + 3600])
        clock = ServerClock(Mock(), DEFAULT_BASE_URL, wall_clock=wall, monotonic=timer.monotonic, waiter=timer.wait)
        ticks = []
        self.assertTrue(clock.wait_until(datetime.fromtimestamp(epoch + 2).strftime(DATETIME_FORMAT), 0, None, ticks.append))
        self.assertAlmostEqual(timer.now, 2)
        self.assertEqual(wall.call_count, 1)
        self.assertEqual(ticks[-1], 0)

    def test_imminent_launch_skips_blocking_prewarm(self):
        timer = FakeTime()
        epoch = datetime(2026, 12, 7, 12).timestamp()
        clock = ServerClock(Mock(), DEFAULT_BASE_URL, wall_clock=lambda: epoch + timer.now,
                            monotonic=timer.monotonic, waiter=timer.wait)
        clock.synchronize = Mock(return_value=0)
        prewarm = Mock()
        self.assertTrue(clock.coordinate_timed_launch(datetime.fromtimestamp(epoch + 1).strftime(DATETIME_FORMAT), .7, prewarm))
        prewarm.assert_not_called()
        self.assertAlmostEqual(timer.now, .3, places=5)

    def test_sync_failure_falls_back_and_cancellation(self):
        clock = ServerClock(Mock(), DEFAULT_BASE_URL)
        clock.synchronize = Mock(side_effect=ConnectionError())
        past = datetime(2000, 1, 1).strftime(DATETIME_FORMAT)
        self.assertTrue(clock.coordinate_timed_launch(past, 0, Mock()))
        event = threading.Event()
        event.set()
        self.assertFalse(clock.wait_until(past, 0, event))
        self.assertFalse(clock.coordinate_timed_launch(past, 0, Mock(), event))


class ParserV2Tests(unittest.TestCase):
    def setUp(self):
        self.user = synthetic_user()
        self.payload = {"appAccNo": self.user.student_id, "resvDev": [self.user.device_id]}

    def assert_parsed(self, raw, kind=None):
        parsed = parse_credential_text(raw)
        self.assertEqual(parsed.token, self.user.token)
        self.assertEqual(parsed.cookie, self.user.cookie)
        self.assertEqual(parsed.student_id, self.user.student_id)
        self.assertEqual(parsed.device_id, self.user.device_id)
        if kind:
            self.assertEqual(parsed.raw_source_kind, kind)
        return parsed

    def test_json_payload(self):
        self.assert_parsed(json.dumps(dict(self.payload, token=self.user.token, cookie=self.user.cookie)), "json")

    def test_curl_bash(self):
        raw = f"curl 'http://libreservation.btbu.edu.cn/ic-web/reserve' -H 'token: {self.user.token}' -b '{self.user.cookie}' --data-raw '{json.dumps(self.payload)}'"
        self.assertEqual(self.assert_parsed(raw, "curl").base_url, DEFAULT_BASE_URL)

    def test_curl_cmd_caret_escaped_json(self):
        body = json.dumps(self.payload).replace('"', '\\^"')
        raw = f'curl "http://libreservation.btbu.edu.cn/ic-web/reserve" ^\n -H ^"token: {self.user.token}^" ^\n -H ^"Cookie: {self.user.cookie}^" --data-raw ^"{body}^"'
        self.assert_parsed(raw, "curl_cmd")

    def test_powershell_headers_add_and_body(self):
        raw = f'$headers.Add("token", "{self.user.token}")\n$headers.Add("Cookie", "{self.user.cookie}")\nInvoke-WebRequest -Uri "http://libreservation.btbu.edu.cn/ic-web/reserve" -Body \'{json.dumps(self.payload)}\''
        self.assert_parsed(raw, "powershell")

    def test_powershell_websession_cookie(self):
        raw = f'$session = New-Object Microsoft.PowerShell.Commands.WebRequestSession\n$session.Cookies.Add((New-Object System.Net.Cookie("ic-cookie", "{self.user.cookie.split("=", 1)[1]}", "/", "libreservation.btbu.edu.cn")))\nInvoke-WebRequest -Headers @{{"token"="{self.user.token}"}} -Body \'{json.dumps(self.payload)}\''
        self.assert_parsed(raw, "powershell")

    def test_raw_http_headers_and_body(self):
        result = self.assert_parsed(f'POST /ic-web/reserve HTTP/1.1\r\nHost: libreservation.btbu.edu.cn\r\ntoken: {self.user.token}\r\nCookie: other=x; {self.user.cookie}; other2=y\r\n\r\n{json.dumps(self.payload)}', "headers")
        self.assertEqual(result.base_url, DEFAULT_BASE_URL)

    def test_resv_member_and_ic_cookie_json(self):
        payload = {"token": self.user.token, "ic-cookie": self.user.cookie.split("=", 1)[1],
                   "resvMember": [self.user.student_id], "device_id": self.user.device_id}
        self.assert_parsed(json.dumps(payload))

    def test_empty_or_unrecognized_raises(self):
        for text in ("", " ", "nothing useful"):
            with self.assertRaises(ValueError):
                parse_credential_text(text)


class SecurityV2Tests(unittest.TestCase):
    def test_gui_log_queue_redacts_without_creating_a_window(self):
        import queue
        import gui
        user = synthetic_user()
        view = object.__new__(gui.ReservationGUI)
        view.config = AppConfig(users={"user1": user})
        view.events = queue.Queue()
        view._emit(user.token + " " + user.cookie)
        _, message = view.events.get_nowait()
        self.assertNotIn(user.token, message)
        self.assertNotIn(user.cookie.split("=", 1)[1], message)

    def test_cli_logger_redacts_with_current_credentials_provider(self):
        import final
        user = synthetic_user()
        with tempfile.TemporaryDirectory() as directory, patch.object(final, "LOG_DIR", Path(directory)), patch("sys.stderr"):
            logger = final.setup_logger(lambda: [user.token, user.cookie])
            try:
                logger.info("%s %s", user.token, user.cookie)
                for handler in logger.handlers:
                    handler.flush()
                text = next(Path(directory).glob("*.log")).read_text(encoding="utf-8")
                self.assertNotIn(user.token, text)
                self.assertNotIn(user.cookie.split("=", 1)[1], text)
            finally:
                for handler in list(logger.handlers):
                    handler.close()
                    logger.removeHandler(handler)

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI requires Windows")
    def test_real_dpapi_round_trip(self):
        self.assertTrue(is_dpapi_available())
        plain = uuid.uuid4().hex + "中文"
        stored = protect_secret(plain)
        self.assertTrue(stored.startswith("dpapi:"))
        self.assertNotIn(plain, stored)
        self.assertEqual(unprotect_secret(stored), plain)
        self.assertEqual(protect_secret(stored), stored)

    def test_corrupt_dpapi_raises_and_plaintext_passthrough(self):
        self.assertEqual(unprotect_secret(""), "")
        self.assertEqual(protect_secret(""), "")
        plain = uuid.uuid4().hex
        self.assertEqual(unprotect_secret(plain), plain)
        for stored in ("dpapi:", "dpapi:!invalid!", "dpapi:YWJj"):
            with self.assertRaises(ValueError):
                unprotect_secret(stored)

    def test_unavailable_dpapi_falls_back_to_plaintext(self):
        plain = uuid.uuid4().hex
        with patch("btbu_reserve.security.is_dpapi_available", return_value=False):
            self.assertEqual(protect_secret(plain), plain)

    def test_config_legacy_migration_and_no_in_memory_mutation(self):
        user = synthetic_user()
        config = AppConfig(users={"user1": user}, favorites=[FavoriteSeat(2, "测试座位")])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(config.to_dict()), encoding="utf-8")
            store = ConfigStore(path)
            self.assertEqual(store.load(), config)
            original = config.to_dict()
            store.save(config)
            self.assertEqual(config.to_dict(), original)
            self.assertEqual(store.load(), config)
            if is_dpapi_available():
                saved = json.loads(path.read_text(encoding="utf-8"))
                self.assertTrue(saved["users"]["user1"]["token"].startswith("dpapi:"))
                self.assertNotIn(user.token, path.read_text(encoding="utf-8"))

    def test_encryption_opt_out(self):
        config = AppConfig(users={"user1": synthetic_user()}, encrypt_credentials=False)
        with tempfile.TemporaryDirectory() as directory:
            store = ConfigStore(Path(directory) / "config.json")
            store.save(config)
            self.assertEqual(json.loads(store.path.read_text(encoding="utf-8"))["users"]["user1"]["token"], config.users["user1"].token)

    def test_redacts_cookie_prefix_and_bare_cookie(self):
        user = synthetic_user()
        cookie = user.cookie.split("=", 1)[1]
        text = redact_sensitive(f"{user.token} {user.cookie} {cookie}", [user.token, user.cookie])
        for value in (user.token, user.cookie, cookie):
            self.assertNotIn(value, text)

    def test_diagnostic_report_and_file_logs_never_include_raw_credentials(self):
        user = synthetic_user()
        cookie = user.cookie.split("=", 1)[1]
        text = f"{user.token} {user.cookie} {cookie}"
        with tempfile.TemporaryDirectory() as directory:
            path = export_diagnostic_report(AppConfig(users={"user1": user}), Path(directory), [text])
            report = path.read_text(encoding="utf-8")
            logger = create_file_logger(Path(directory), "offline", lambda: [user.token, user.cookie])
            try:
                logger.info("request %s", text)
                try:
                    raise ValueError(text)
                except ValueError:
                    logger.exception("synthetic failure")
                for handler in logger.handlers:
                    handler.flush()
                logs = next(Path(directory).glob("*.log")).read_text(encoding="utf-8")
                for value in (user.token, user.cookie, cookie):
                    self.assertNotIn(value, report)
                    self.assertNotIn(value, logs)
            finally:
                for handler in list(logger.handlers):
                    handler.close()
                    logger.removeHandler(handler)

    def test_diagnostic_live_probe_is_mocked_and_read_only(self):
        session = Mock()
        session.request.return_value = FakeResponse(200)
        with tempfile.TemporaryDirectory() as directory, patch("btbu_reserve.diagnostics.requests.Session", return_value=session):
            path = export_diagnostic_report(AppConfig(), Path(directory), live_probe=True)
            report = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual([call.args[0] for call in session.request.call_args_list], ["HEAD", "GET"])
        self.assertEqual(report["live_probe"][1]["path"], "/ic-web/seatMenu")
        self.assertEqual(session.request.call_args_list[1].kwargs["headers"], {"lan": "1"})
        session.close.assert_called_once()


class ModelV2Tests(unittest.TestCase):
    def test_candidates_deduplicate_and_reject_invalid_backup(self):
        request = valid_request(backup_device_ids=(101, 2, 2, 3))
        self.assertEqual(request.candidate_devices(), [101, 2, 3])
        for value in (0, -1, "2", True):
            with self.assertRaises(ValueError):
                validate_request(replace(request, backup_device_ids=(value,)))

    def test_user_removal_preserves_current_and_last_user(self):
        config = AppConfig()
        config.remove_user("user1")
        self.assertEqual(config.current_user, "user2")
        with self.assertRaises(ValueError):
            config.remove_user("user2")
        config.add_user("new", UserConfig())
        self.assertIn("new", config.users)

    def test_request_headers_and_optional_device_validation(self):
        user = synthetic_user()
        user.cookie = user.cookie.split("=", 1)[1]
        user.device_id = 0
        user.validate_credentials(require_device=False)
        self.assertEqual(user.request_headers(DEFAULT_BASE_URL)["Cookie"], "ic-cookie=" + user.cookie)
        self.assertEqual(user.request_headers(DEFAULT_BASE_URL)["lan"], "1")


if __name__ == "__main__":
    unittest.main()
