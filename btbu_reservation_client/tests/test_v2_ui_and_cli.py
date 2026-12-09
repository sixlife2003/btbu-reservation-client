"""Offline desktop/CLI contracts with real withdrawn Tk windows and isolated storage."""
import importlib
from io import BytesIO
import json
import os
import queue
import tempfile
import threading
import time
import unittest
import uuid
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch
import tkinter as tk
from PIL import Image

import gui
import final
from btbu_reserve import (__version__, AppConfig, ConfigStore, ConnectionReport, FavoriteSeat,
    ReservationClient, ReservationResult, ResponseKind, RunSummary, UserConfig, is_dpapi_available)
from btbu_reserve import execution
from btbu_reserve.paths import desktop_data_dir
from test_reservation_core import FakeResponse, valid_request


def synthetic_user():
    return UserConfig(token=uuid.uuid4().hex, cookie="ic-cookie=" + uuid.uuid4().hex,
                      student_id=uuid.uuid4().int % 10**9 + 10**10, device_id=2)


class FormAndConnectionTests(unittest.TestCase):
    def values(self, backup=""):
        return {"device_id": "2", "date": "2026-12-08", "begin_clock": "10:00:00",
                "end_clock": "20:00:00", "backup_device_ids": backup,
                "advance_seconds": "1.5", "duration_seconds": "6", "mode": "standard"}

    def test_backup_separators_and_ordered_deduplication(self):
        request = gui.build_request_from_values("user1", self.values("3,4，5;6；7  3\n8"))
        self.assertEqual(request.backup_device_ids, (3, 4, 5, 6, 7, 8))

    def test_backup_empty_legacy_inputs_and_invalid_values(self):
        self.assertEqual(gui.build_request_from_values("user1", self.values()).backup_device_ids, ())
        for raw in ("0", "-1", "3,abc", "4.5", "3 +5"):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "备用座位号必须是正整数"):
                gui.build_request_from_values("user1", self.values(raw))

    def test_connection_detects_accno_with_no_student_or_device(self):
        user, session = synthetic_user(), Mock()
        expected = user.student_id
        user.student_id = user.device_id = 0
        session.get.return_value = FakeResponse(200, {"code": 0, "data": {"accNo": str(expected), "trueName": "测试用户"}})
        report = ReservationClient(AppConfig(users={"user1": user}), session).test_connection(user)
        self.assertTrue(report.ok)
        self.assertEqual(report.detected_student_id, expected)

    def test_blank_credentials_raise_before_network(self):
        for field in ("token", "cookie"):
            user, session = synthetic_user(), Mock()
            setattr(user, field, " ")
            with self.assertRaises(ValueError):
                ReservationClient(AppConfig(), session).test_connection(user)
            session.get.assert_not_called()

    def test_default_validation_remains_strict(self):
        user = synthetic_user()
        user.student_id = 0
        with self.assertRaisesRegex(ValueError, "学号"):
            user.validate_credentials(require_device=False)
        user.validate_credentials(require_device=False, require_student_id=False)

    def test_gui_and_ui_imports_have_no_window_or_network_side_effects(self):
        import btbu_reserve.ui as ui
        with patch("tkinter.Tk", side_effect=AssertionError("window created")), patch("requests.Session", side_effect=AssertionError("session created")):
            importlib.reload(ui)
            module = importlib.reload(gui)
        self.assertTrue(callable(module.main))
        self.assertEqual(module.APP_DIR, Path(final.__file__).resolve().parent)
        self.assertTrue(hasattr(module, "LOG_DIR"))

    def test_bundled_app_uses_a_persistent_data_directory(self):
        with tempfile.TemporaryDirectory() as appdata, patch.dict(os.environ, {"LOCALAPPDATA": appdata}), \
                patch("sys.frozen", True, create=True):
            self.assertEqual(desktop_data_dir(), Path(appdata) / "BTBUReservationClient")
        self.assertEqual(desktop_data_dir(), gui.APP_DIR)


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = None
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.root.withdraw()
        self.errors = []
        self.root.report_callback_exception = lambda *args: self.errors.append(args)
        self.addCleanup(self.destroy)
        base = Path(self.directory.name)
        self.config_path, self.log_dir = base / "reservation_config.json", base / "logs"
        self.network_guard = patch("requests.sessions.Session.request", side_effect=AssertionError("Live network forbidden in desktop tests"))
        self.network_guard.start()
        self.addCleanup(self.network_guard.stop)
        self.app = gui.ReservationGUI(self.root, self.config_path, self.log_dir)

    def destroy(self):
        if self.root is not None:
            try:
                if self.root.winfo_exists():
                    self.root.destroy()
            except tk.TclError:
                pass

    def save_user(self, user=None):
        user = user or synthetic_user()
        self.app.token_var.set(user.token)
        self.app.cookie_var.set(user.cookie)
        self.app.student_var.set(str(user.student_id or ""))
        self.app.default_device_var.set(str(user.device_id or ""))
        self.app.device_var.set(str(user.device_id or ""))
        self.app._save_user()
        return user

    def pump(self):
        if self.app.worker:
            self.app.worker.join(timeout=3)
            self.assertFalse(self.app.worker.is_alive())
        deadline = time.monotonic() + 1
        while not self.app.events.empty() and time.monotonic() < deadline:
            self.root.update()
            time.sleep(.01)
        self.assertTrue(self.app.events.empty())
        self.assertEqual(self.errors, [])

    def test_full_four_tab_instantiation_and_callback_cleanup(self):
        self.root.update_idletasks()
        self.assertEqual(len(self.app.notebook.tabs()), 4)
        self.assertEqual(self.root.title(), f"北京工商大学图书馆预约系统 v{__version__}")
        self.assertEqual(self.root.minsize(), (920, 700))
        self.assertIsNotNone(self.app._after_id)
        callback = self.app._after_id
        self.root.destroy()
        self.assertTrue(self.app._closed)
        self.assertIsNone(self.app._after_id)
        self.assertEqual(self.errors, [])
        # Tcl keeps the after command available after destroying the root.
        self.assertNotIn(callback, self.root.tk.call("after", "info"))

    def test_curl_import_fills_fields_and_dpapi_disk_is_encrypted(self):
        user = synthetic_user()
        payload = json.dumps({"appAccNo": user.student_id, "resvDev": [user.device_id]})
        raw = f"curl 'http://libreservation.btbu.edu.cn/ic-web/reserve' -H 'token: {user.token}' -b '{user.cookie}' --data-raw '{payload}'"
        self.app.import_box.insert("1.0", raw)
        parsed = self.app.import_credentials_text(raw, show_message=False)
        self.assertEqual(parsed.student_id, user.student_id)
        for variable, expected in ((self.app.token_var, user.token), (self.app.cookie_var, user.cookie),
                                   (self.app.student_var, str(user.student_id)), (self.app.device_var, str(user.device_id))):
            self.assertEqual(variable.get(), expected)
        self.assertEqual(self.app.base_url_var.get(), "http://libreservation.btbu.edu.cn")
        self.assertEqual(self.app.import_box.get("1.0", "end").strip(), "")
        stored = self.config_path.read_text(encoding="utf-8")
        if is_dpapi_available():
            self.assertNotIn(user.token, stored)
            self.assertNotIn(user.cookie.split("=", 1)[1], stored)
            self.assertTrue(json.loads(stored)["users"]["user1"]["token"].startswith("dpapi:"))
        self.assertEqual(ConfigStore(self.config_path).load().users["user1"].token, user.token)
        self.pump()
        logs = "\n".join(path.read_text(encoding="utf-8") for path in self.log_dir.glob("*.log"))
        screen = self.app.log_box.get("1.0", "end")
        for secret in (user.token, user.cookie.split("=", 1)[1], str(user.student_id)):
            self.assertNotIn(secret, logs)
            self.assertNotIn(secret, screen)

    def test_favorites_add_update_delete_and_apply(self):
        seat = FavoriteSeat(3, "测试收藏", 1, "阅览室", "校区")
        self.app.add_favorite_seat(seat)
        self.app.add_favorite_seat(replace(seat, name="更新收藏"))
        self.assertEqual(len(self.app.config.favorites), 1)
        self.assertEqual(len(self.app.favorites_tree.get_children()), 1)
        self.app.apply_favorite_seat(3)
        self.assertEqual(self.app.device_var.get(), "3")
        self.app.apply_favorite_seat(3, backup=True)
        self.app.apply_favorite_seat(3, backup=True)
        self.assertEqual(self.app.backup_var.get(), "3")
        self.assertEqual(ConfigStore(self.config_path).load().favorites[0].name, "更新收藏")
        self.app.delete_favorite_seat(3)
        self.assertEqual(self.app.config.favorites, [])

    def test_dynamic_users_and_last_user_guard(self):
        key = self.app.add_user_profile(name="第三位用户")
        self.assertEqual(self.app.config.users[key].name, "第三位用户")
        self.assertEqual(self.app.user_key_var.get(), key)
        self.app.remove_user_profile(key)
        self.app.remove_user_profile("user1")
        self.assertEqual(self.app.user_key_var.get(), "user2")
        with self.assertRaises(ValueError):
            self.app.remove_user_profile("user2")

    def test_connection_worker_auto_detects_and_saves_account(self):
        user = self.save_user()
        self.app.student_var.set("")
        expected = user.student_id
        fake = Mock()
        fake.test_connection.return_value = ConnectionReport(True, "连接成功", 1, expected, "自动识别用户")
        with patch("btbu_reserve.ui.app.ReservationClient", return_value=fake):
            self.app._test_connection()
            self.pump()
        self.assertEqual(self.app.student_var.get(), str(expected))
        self.assertEqual(self.app.user_name_var.get(), "自动识别用户")
        self.assertEqual(ConfigStore(self.config_path).load().users["user1"].student_id, expected)
        self.assertEqual(fake.test_connection.call_args.args[0].student_id, 0)
        fake.close.assert_called_once()

    def test_public_menu_cascades_and_seat_filters(self):
        menu = [{"name": "校区", "children": [{"name": "楼层", "children": [{"id": 1, "name": "阅览室", "remainCount": 2, "totalCount": 5}]}]}]
        self.app._set_menu(menu)
        self.assertEqual(self.app.room_var.get(), "阅览室 (2/5)")
        self.app._set_seats([{"dev_id": 2, "dev_name": "A座", "room_name": "阅览室", "available_for_window": True},
                             {"dev_id": 3, "dev_name": "B座", "room_name": "阅览室", "available_for_window": False}])
        self.assertEqual(len(self.app.seat_tree.get_children()), 2)
        free_tile, busy_tile = self.app.seat_grid.winfo_children()
        self.assertIn("A座\n可预约", free_tile.cget("text"))
        self.assertIn("B座\n占用 / 不可用", busy_tile.cget("text"))
        free_tile.invoke()
        self.app._apply_selected_seat(False)
        self.app._apply_selected_seat(True)
        self.assertEqual(self.app.device_var.get(), "2")
        self.assertEqual(self.app.backup_var.get(), "2")
        self.app.seat_tree.selection_set("1")
        self.app._sync_seat_choice()
        self.assertEqual(self.app.seat_choice_var.get(), "1")
        self.app.free_only_var.set(True)
        self.app._render_seats()
        self.assertEqual(len(self.app.seat_tree.get_children()), 1)
        self.assertEqual(len(self.app.seat_grid.winfo_children()), 1)
        self.assertEqual(self.app.seat_choice_var.get(), "")
        self.app.seat_search_var.set("B座")
        self.assertEqual(len(self.app.seat_tree.get_children()), 0)
        self.assertEqual(self.app.seat_grid.winfo_children(), [])
        self.app.seat_search_var.set("")
        self.app.seat_grid.winfo_children()[0].invoke()
        self.app.begin_var.set("10:30:00")
        self.assertEqual(self.app.seat_grid.winfo_children(), [])
        self.assertEqual(self.app.seat_tree.selection(), ())
        self.assertEqual(self.app.device_var.get(), "2")

    def test_public_refresh_runs_off_thread_and_applies_on_main_thread(self):
        fake = Mock()
        threads = []
        def menu():
            threads.append(threading.current_thread())
            return []
        fake.fetch_seat_menu.side_effect = menu
        with patch("btbu_reserve.ui.app.ReservationClient", return_value=fake):
            self.app._refresh_menu()
            self.pump()
        self.assertIsNot(threads[0], threading.current_thread())
        fake.close.assert_called_once()

    def test_official_floorplan_marks_coordinates_and_applies_selected_seat(self):
        self.save_user()
        self.app._set_menu([{"name": "校区", "children": [{"name": "楼层",
                            "children": [{"id": 1, "name": "阅览室"}]}]}])
        self.app._set_seats([
            {"dev_id": 44, "dev_name": "座位44", "room_name": "阅览室",
             "available_for_window": True, "coordinate": "25,60,16"},
            {"dev_id": 45, "dev_name": "座位45", "room_name": "阅览室", "coordinate": None},
        ])
        image = BytesIO()
        Image.new("RGB", (320, 200), "white").save(image, format="JPEG")
        client = Mock()
        client.fetch_room_floorplan.return_value = image.getvalue()
        with patch("btbu_reserve.ui.app.ReservationClient", return_value=client):
            self.app._open_floorplan()
            self.pump()
        plan = self.app._floorplan
        self.root.update_idletasks()
        self.assertEqual(set(plan.points), {"0"})
        marker, = plan.canvas.find_withtag("seat:0")
        x1, y1, x2, y2 = plan.canvas.coords(marker)
        width, height = plan._size
        self.assertAlmostEqual((x1 + x2) / 2, (plan.canvas.winfo_width() - width) / 2 + .25 * width)
        self.assertAlmostEqual((y1 + y2) / 2, (plan.canvas.winfo_height() - height) / 2 + .60 * height)
        x, y = int((x1 + x2) / 2), int((y1 + y2) / 2)
        plan.canvas.event_generate("<Motion>", x=x, y=y)
        plan.canvas.event_generate("<Button-1>", x=x, y=y)
        self.app._apply_selected_seat(False)
        self.assertEqual(self.app.device_var.get(), "44")
        self.assertTrue(plan.canvas.find_withtag("selected"))
        self.app.begin_var.set("10:30:00")
        self.assertFalse(plan.winfo_exists())

    def test_cancel_and_end_actions_require_confirmation(self):
        self.app._set_reservations(([{"uuid": "synthetic", "devName": "座位"}], {}))
        self.app.reservations_tree.selection_set("0")
        with patch("btbu_reserve.ui.app.messagebox.askyesno", return_value=False), patch.object(self.app, "_with_client") as work:
            self.app._reservation_action(False)
            self.app._reservation_action(True)
        work.assert_not_called()

    def test_reservation_actions_reject_rows_from_another_account(self):
        self.app._set_reservations(([{"uuid": "synthetic"}], {}), "user1")
        self.app.reservations_tree.selection_set("0")
        self.app.user_key_var.set("user2")
        with patch.object(self.app, "_with_client") as work, self.assertRaisesRegex(ValueError, "账号已切换"):
            self.app._reservation_action(False)
        work.assert_not_called()

    def test_dual_ui_worker_uses_distinct_sessions_and_keeps_both_results(self):
        users = [synthetic_user(), synthetic_user()]
        config = AppConfig(users=dict(zip(("user1", "user2"), users)))
        tasks = [(users[0], valid_request()), (users[1], valid_request(user_key="user2"))]
        clients, sent = [], []
        barrier = threading.Barrier(2)
        class FakeClient:
            def __init__(self, *args, **kwargs):
                self.session = object()
                self.closed = False
                clients.append(self)
            def prewarm(self, user):
                pass
            def send_once(self, user, request, attempt, device_id=None):
                barrier.wait(timeout=3)
                sent.append((request.user_key, self.session))
                return ReservationResult(ResponseKind.SUCCESS, 200, "新增成功", 1)
            def close(self):
                self.closed = True
        with patch.object(execution, "ReservationClient", FakeClient):
            self.app._launch_worker(lambda: self.app._reservation_worker(config, tasks, False))
            self.pump()
        self.assertEqual({key for key, _ in sent}, {"user1", "user2"})
        self.assertIsNot(sent[0][1], sent[1][1])
        self.assertTrue(all(client.closed for client in clients))
        text = self.app.log_box.get("1.0", "end")
        self.assertIn("user1 尝试次数", text)
        self.assertIn("user2 尝试次数", text)

    @unittest.skipUnless(is_dpapi_available(), "Windows DPAPI required")
    def test_import_legacy_config_confirms_replacement_and_preserves_original(self):
        self.save_user()
        original_destination = self.config_path.read_bytes()
        legacy = self.config_path.with_name("legacy.json")
        user = synthetic_user()
        source_config = AppConfig(current_user="legacy", users={"legacy": user},
                                  favorites=[FavoriteSeat(44, "旧版收藏")], encrypt_credentials=False)
        ConfigStore(legacy).save(source_config)
        original_source = legacy.read_bytes()
        with patch("tkinter.filedialog.askopenfilename", return_value=str(legacy)), \
                patch("tkinter.messagebox.askyesno", side_effect=[False, True]), \
                patch("tkinter.messagebox.showinfo") as finished:
            self.app._import_legacy_config()
            self.assertEqual(self.config_path.read_bytes(), original_destination)
            self.app._import_legacy_config()
        finished.assert_called_once()
        self.assertEqual(legacy.read_bytes(), original_source)
        stored = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertTrue(stored["users"]["legacy"]["token"].startswith("dpapi:"))
        self.assertTrue(stored["users"]["legacy"]["cookie"].startswith("dpapi:"))
        self.assertEqual(ConfigStore(self.config_path).load(), replace(source_config, encrypt_credentials=True))
        self.assertEqual(self.app.user_key_var.get(), "legacy")
        self.assertEqual(self.app.favorites_tree.get_children(), ("44",))

    def test_invalid_legacy_config_keeps_existing_file_and_active_profile(self):
        self.save_user()
        original = self.config_path.read_bytes()
        config = self.app.config
        legacy = self.config_path.with_name("legacy.json")
        legacy.write_text('{"users": []}', encoding="utf-8")
        with patch("tkinter.filedialog.askopenfilename", return_value=str(legacy)), \
                patch("tkinter.messagebox.askyesno", return_value=True):
            with self.assertRaisesRegex(ValueError, "账号列表"):
                self.app._import_legacy_config()
        self.assertEqual(self.config_path.read_bytes(), original)
        self.assertIs(self.app.config, config)

    def test_countdown_progress_and_mask_toggle(self):
        self.app._update_tick(10, "等待预热", 0)
        self.app._update_tick(4.2, "等待发射", 0)
        self.assertEqual(self.app.countdown_var.get(), "00:00:04.2")
        self.assertEqual(self.app.status_var.get(), "等待发射")
        self.assertAlmostEqual(self.app.progress["value"], 58)
        self.app._toggle_secret(self.app.token_entry)
        self.assertEqual(self.app.token_entry.cget("show"), "")
        self.app._toggle_secret(self.app.token_entry)
        self.assertEqual(self.app.token_entry.cget("show"), "●")

    def test_close_cancels_callbacks_and_closes_log_handlers(self):
        self.app._on_close()
        self.assertTrue(self.app._closed)
        self.assertEqual(self.app.logger.handlers, [])
        self.assertIsNone(self.app._after_id)

    def test_invalid_config_uses_blank_state_without_modal_or_overwrite(self):
        self.root.destroy()
        self.config_path.write_text("{", encoding="utf-8")
        self.root = tk.Tk()
        self.root.withdraw()
        with patch("btbu_reserve.ui.app.messagebox.showwarning") as dialog:
            self.app = gui.ReservationGUI(self.root, self.config_path, self.log_dir)
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), "{")
        self.assertEqual(self.app.config.users["user1"].token, "")
        dialog.assert_not_called()


class CliTests(unittest.TestCase):
    def test_import_non_prompting_and_mode_helpers(self):
        with patch("builtins.input", side_effect=AssertionError("unexpected prompt")):
            self.assertTrue(callable(importlib.reload(final).main))
        for raw, expected in (("1", "standard"), ("2", "fast"), ("3", "ultra"), ("fast", "fast"), ("invalid", "standard")):
            self.assertEqual(final.parse_mode(raw), expected)
        with patch.object(final, "ask", return_value="2"), patch("builtins.print"):
            self.assertEqual(final.ask_mode(), "fast")
        self.assertEqual(final.parse_backups("3，4 3;5"), (3, 4, 5))

    def test_config_load_save_and_malformed_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ConfigStore(Path(directory) / "config.json")
            config = AppConfig(users={"user1": synthetic_user()})
            store.save(config)
            self.assertEqual(final.load_config(store), config)
            store.path.write_text("{", encoding="utf-8")
            with patch("builtins.print"):
                self.assertEqual(final.load_config(store), AppConfig())

    def test_pasted_http_preserves_blank_lines_until_end(self):
        with patch("builtins.input", side_effect=["header", "", "body", "END"]), patch("builtins.print"):
            self.assertEqual(final.read_pasted_request(), "header\n\nbody")

    def test_import_helper_saves_encrypted_credentials(self):
        user = synthetic_user()
        raw = json.dumps({"token": user.token, "cookie": user.cookie,
                          "appAccNo": user.student_id, "resvDev": [user.device_id]})
        with tempfile.TemporaryDirectory() as directory:
            store = ConfigStore(Path(directory) / "config.json")
            config = AppConfig()
            final.import_user_text(config, "user1", raw, store)
            self.assertEqual(store.load().users["user1"].student_id, user.student_id)
            if is_dpapi_available():
                self.assertNotIn(user.token, store.path.read_text(encoding="utf-8"))

    def test_cli_connection_auto_detect_and_close(self):
        user = synthetic_user()
        expected = user.student_id
        user.student_id = 0
        client, store = Mock(), Mock()
        client.test_connection.return_value = ConnectionReport(True, "连接成功", 1, expected, "识别用户")
        config = AppConfig(users={"user1": user})
        with patch.object(final, "ReservationClient", return_value=client):
            final.test_connection(config, Mock(), store)
        self.assertEqual(user.student_id, expected)
        store.save.assert_called_once_with(config)
        client.close.assert_called_once()

    def test_execute_reservation_uses_timed_coordinator_and_closes(self):
        client, clock, runner = Mock(), Mock(), Mock()
        client.timeout = (1.5, 2.5)
        clock.coordinate_timed_launch.return_value = True
        runner.run.return_value = RunSummary(1, 1, "success", .1, final_device_id=2)
        config = AppConfig(users={"user1": synthetic_user()})
        with patch.object(execution, "ReservationClient", return_value=client), \
                patch.object(execution, "ServerClock", return_value=clock), \
                patch.object(execution, "ReservationRunner", return_value=runner):
            final.execute_reservation(config, valid_request(), Mock(), timed=True)
        self.assertEqual(clock.coordinate_timed_launch.call_args.kwargs["prewarm_lead_seconds"], 8)
        runner.run.assert_called_once()
        client.close.assert_called_once()

    def test_timed_wait_cancellation_does_not_launch_any_runner(self):
        client, clock = Mock(), Mock()
        clock.coordinate_timed_launch.return_value = False
        user = synthetic_user()
        config = AppConfig(users={"user1": user, "user2": user})
        tasks = [(user, valid_request()), (user, valid_request(user_key="user2"))]
        with patch.object(execution, "ReservationClient", return_value=client), \
                patch.object(execution, "ServerClock", return_value=clock), \
                patch.object(execution, "DualUserRunner") as runner:
            result = execution.run_reservations(config, tasks, threading.Event(), timed=True, logger=Mock())
        self.assertEqual(result, {})
        runner.assert_not_called()
        client.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
