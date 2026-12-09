"""Four-tab desktop client. Workers communicate only through a main-thread queue."""
from __future__ import annotations

import copy
import os
import queue
import threading
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk

from .. import (__version__, AppConfig, ConfigStore, FavoriteSeat, ReservationClient,
                ServerClock, UserConfig, create_file_logger, default_times,
                export_diagnostic_report, is_dpapi_available, mask_secret,
                parse_credential_text, redact_sensitive)
from ..execution import run_reservations
from ..paths import CONFIG_FILENAME, LOG_DIRECTORY, desktop_data_dir
from .forms import APP_DIR, CONFIG_PATH, LOG_DIR, build_request_from_values, parse_backup_device_ids
from .floorplan import FloorplanWindow
from .theme import COLORS, LOG_FONT, apply_theme, enable_dpi_awareness


class ReservationGUI:
    def __init__(self, root: tk.Tk, config_path: Path = CONFIG_PATH, log_dir: Path = LOG_DIR):
        self.root, self.log_dir = root, Path(log_dir)
        self.store = ConfigStore(config_path)
        load_error = ""
        try:
            self.config = self.store.load()
        except ValueError:
            self.config, load_error = AppConfig(), "配置读取失败，已使用空白配置；原文件保留。"
        self.stop_event, self.events = threading.Event(), queue.Queue()
        self.worker, self._after_id, self._closed = None, None, False
        self._recent_logs, self._menu, self._room_seats = [], [], []
        self._seat_query_version = 0
        self._floorplan = None
        self._countdown_total = 0.0
        self.logger = create_file_logger(self.log_dir, "btbu_reservation_gui", self._current_secrets)
        self.root.title(f"北京工商大学图书馆预约系统 v{__version__}")
        self.root.geometry("1060x800")
        self.root.minsize(920, 700)
        self.root.resizable(True, True)
        apply_theme(root)
        self._make_variables()
        self._build_layout()
        self._load_selected_user()
        self._refresh_favorites()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.bind("<Destroy>", self._on_destroy, add="+")
        # Flush ttk's theme-change idle work while the interpreter still exists.
        # Otherwise a quickly destroyed withdrawn window can leave Tcl bgerrors.
        self.root.update_idletasks()
        self._after_id = self.root.after(80, self._poll_events)
        if load_error:
            self._emit(load_error, "warn")

    def _make_variables(self):
        begin, end, target = default_times()
        defaults = {"user_key": self.config.current_user, "user_name": "", "token": "", "cookie": "",
            "student": "", "device": "", "backup": "", "default_device": "", "default_backup": "",
            "date": begin.split()[0], "begin": begin.split()[1], "end": end.split()[1],
            "target": target, "advance": "1.5", "duration": "6.0", "mode": "standard",
            "execution": "single", "second_user": "", "second_device": "", "second_backup": "",
            "status": "就绪", "countdown": "--:--:--.-", "active_badge": "", "security_badge": "",
            "clock_badge": "校时偏移: 未同步", "metrics": "尝试次数 0  |  成功数 0  |  最终座位 —  |  停止原因 —",
            "campus": "", "floor": "", "room": "", "seat_search": "", "favorite": "",
            "query_begin": datetime.now().date().isoformat(),
            "query_end": (datetime.now().date() + timedelta(days=7)).isoformat(),
            "punish": "尚未查询违约/信用记录", "base_url": self.config.base_url}
        for name, value in defaults.items():
            setattr(self, name + "_var", tk.StringVar(self.root, value=value))
        self.encrypt_var = tk.BooleanVar(self.root, value=self.config.encrypt_credentials)
        self.free_only_var = tk.BooleanVar(self.root, value=False)
        self.seat_choice_var = tk.StringVar(self.root)
        self.seat_message_var = tk.StringVar(self.root, value="请选择阅览室并查询座位。")

    def _card(self, parent, title):
        return ttk.LabelFrame(parent, text=title, padding=10, style="Card.TLabelframe")

    def _entry(self, parent, label, variable, row, column=0, width=18, show=""):
        ttk.Label(parent, text=label).grid(row=row, column=column, sticky="w", padx=(0, 6), pady=3)
        entry = ttk.Entry(parent, textvariable=variable, width=width, show=show)
        entry.grid(row=row, column=column + 1, sticky="ew", padx=(0, 10), pady=3)
        return entry

    def _buttons(self, parent, choices):
        frame = ttk.Frame(parent)
        for text, command in choices:
            ttk.Button(frame, text=text, command=lambda fn=command: self._safe(fn)).pack(side="left", padx=(0, 5), pady=3)
        return frame

    def _tree(self, parent, columns, height=6):
        frame = ttk.Frame(parent)
        tree = ttk.Treeview(frame, columns=[key for key, _ in columns], show="headings", height=height)
        for key, title in columns:
            tree.heading(key, text=title)
            tree.column(key, width=120, minwidth=65, stretch=True)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        return frame, tree

    def _build_layout(self):
        container = ttk.Frame(self.root, padding=14)
        container.pack(fill="both", expand=True)
        ttk.Label(container, text="北京工商大学图书馆预约系统", style="Title.TLabel").pack(anchor="w")
        ttk.Label(container, text=f"v{__version__} 受控校时 · 备选顺延 · 双人协同 · DPAPI 加密", style="Muted.TLabel").pack(anchor="w", pady=(2, 8))
        badges = ttk.Frame(container)
        badges.pack(fill="x")
        for variable in (self.active_badge_var, self.security_badge_var, self.clock_badge_var):
            ttk.Label(badges, textvariable=variable, style="Badge.TLabel").pack(side="left", padx=(0, 8))
        ttk.Label(badges, textvariable=self.status_var).pack(side="right")
        countdown = ttk.Frame(container)
        countdown.pack(fill="x", pady=(6, 8))
        ttk.Label(countdown, textvariable=self.countdown_var, style="Countdown.TLabel").pack(side="left")
        self.progress = ttk.Progressbar(countdown, maximum=100)
        self.progress.pack(side="left", fill="x", expand=True, padx=(16, 0))
        self.notebook = ttk.Notebook(container)
        self.notebook.pack(fill="both", expand=True)
        self.tabs = [ttk.Frame(self.notebook, padding=10) for _ in range(4)]
        for tab, title in zip(self.tabs, ("🎯 预约控制台", "🗺️ 选座中心与收藏夹", "🔑 账号与一键导入", "📋 我的预约与诊断")):
            self.notebook.add(tab, text=title)
        self._build_console(self.tabs[0])
        self._build_browser(self.tabs[1])
        self._build_accounts(self.tabs[2])
        self._build_diagnostics(self.tabs[3])

    def _build_console(self, tab):
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(5, weight=1)
        mode = ttk.Frame(tab)
        mode.grid(row=0, column=0, sticky="ew")
        for label, value in (("单人预约", "single"), ("双人协同预约", "dual")):
            ttk.Radiobutton(mode, text=label, value=value, variable=self.execution_var).pack(side="left", padx=(0, 16))
        seats = self._card(tab, "主选与备选座位")
        seats.grid(row=1, column=0, sticky="ew", pady=4)
        for col in (1, 3, 5):
            seats.columnconfigure(col, weight=1)
        self.primary_user_combo = ttk.Combobox(seats, textvariable=self.user_key_var, state="readonly", width=12)
        self.primary_user_combo.grid(row=0, column=0, sticky="ew", padx=3)
        self.primary_user_combo.bind("<<ComboboxSelected>>", lambda _: self._load_selected_user())
        self._entry(seats, "主选座位", self.device_var, 0, 2, 14)
        self._entry(seats, "备选队列", self.backup_var, 0, 4, 28)
        self.second_user_combo = ttk.Combobox(seats, textvariable=self.second_user_var, state="readonly", width=12)
        self.second_user_combo.grid(row=1, column=0, sticky="ew", padx=3)
        self.second_user_combo.bind("<<ComboboxSelected>>", lambda _: self._load_second_user())
        self._entry(seats, "协同主选", self.second_device_var, 1, 2, 14)
        self._entry(seats, "协同备选", self.second_backup_var, 1, 4, 28)
        ttk.Label(seats, text="从常用收藏快速填入").grid(row=2, column=0, columnspan=2, sticky="w")
        self.favorite_combo = ttk.Combobox(seats, textvariable=self.favorite_var, state="readonly", width=28)
        self.favorite_combo.grid(row=2, column=2, columnspan=2, sticky="ew")
        self._buttons(seats, [("填入主选", lambda: self._apply_combo_favorite(False)),
                              ("加入备选", lambda: self._apply_combo_favorite(True))]).grid(row=2, column=4, columnspan=2, sticky="w")
        times = self._card(tab, "预约日期与时段")
        times.grid(row=2, column=0, sticky="ew", pady=4)
        for col in (1, 3, 5):
            times.columnconfigure(col, weight=1)
        self._entry(times, "预约日期", self.date_var, 0)
        self._entry(times, "开始时间", self.begin_var, 0, 2)
        self._entry(times, "结束时间", self.end_var, 0, 4)
        presets = ttk.Frame(times)
        presets.grid(row=1, column=0, columnspan=6, sticky="w")
        for label, delta in (("今天", 0), ("明天", 1), ("后天", 2)):
            ttk.Button(presets, text=label, width=5, style="Compact.TButton", command=lambda d=delta: self.date_var.set((datetime.now().date() + timedelta(days=d)).isoformat())).pack(side="left", padx=(0, 4))
        for label, begin, end in (("全天", "10:00", "20:00"), ("上午", "08:00", "12:00"), ("下午", "14:00", "18:00"), ("晚间", "18:30", "22:00"), ("长时段", "08:00", "22:00")):
            ttk.Button(presets, text=f"{label} {begin}-{end}", style="Compact.TButton", command=lambda b=begin, e=end: self._set_slot(b, e)).pack(side="left", padx=2)
        launch = self._card(tab, "定时发送参数")
        launch.grid(row=3, column=0, sticky="ew", pady=4)
        launch.columnconfigure(1, weight=2)
        self._entry(launch, "目标发送时间", self.target_var, 0, width=22)
        ttk.Button(launch, text="重置今晚 23:09:59", command=lambda: self.target_var.set(default_times()[2])).grid(row=0, column=2)
        self._entry(launch, "提前秒数", self.advance_var, 0, 3, 6)
        self._entry(launch, "持续秒数", self.duration_var, 0, 5, 6)
        ttk.Combobox(launch, textvariable=self.mode_var, values=("standard", "fast", "ultra"), state="readonly", width=10).grid(row=0, column=7)
        actions = ttk.Frame(tab)
        actions.grid(row=4, column=0, sticky="ew", pady=4)
        self.immediate_button = ttk.Button(actions, text="立即预约", style="Primary.TButton", command=lambda: self._safe(lambda: self._start(False)))
        self.timed_button = ttk.Button(actions, text="定时预约", command=lambda: self._safe(lambda: self._start(True)))
        self.health_button = ttk.Button(actions, text="校时与连接体检", command=lambda: self._safe(self._health_check))
        self.stop_button = ttk.Button(actions, text="停止任务", state="disabled", command=self._stop)
        for button in (self.immediate_button, self.timed_button, self.health_button, self.stop_button):
            button.pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="清空日志", command=self._clear_log).pack(side="right")
        self.log_box = scrolledtext.ScrolledText(tab, height=6, wrap="word", state="disabled", font=LOG_FONT, borderwidth=1, relief="solid")
        self.log_box.grid(row=5, column=0, sticky="nsew", pady=4)
        for tag, color in (("info", COLORS["text"]), ("success", COLORS["success"]), ("warn", COLORS["warning"]), ("error", COLORS["danger"])):
            self.log_box.tag_configure(tag, foreground=color)
        ttk.Label(tab, textvariable=self.metrics_var, style="Muted.TLabel").grid(row=6, column=0, sticky="w")

    def _build_browser(self, tab):
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(2, weight=1)
        tab.rowconfigure(5, weight=1)
        selectors = self._card(tab, "场馆余位 · 公共免登录查询")
        selectors.grid(row=0, column=0, sticky="ew")
        self.campus_combo = ttk.Combobox(selectors, textvariable=self.campus_var, state="readonly", width=16)
        self.floor_combo = ttk.Combobox(selectors, textvariable=self.floor_var, state="readonly", width=16)
        self.room_combo = ttk.Combobox(selectors, textvariable=self.room_var, state="readonly", width=28)
        for combo in (self.campus_combo, self.floor_combo, self.room_combo):
            combo.pack(side="left", padx=(0, 5))
        self.campus_combo.bind("<<ComboboxSelected>>", lambda _: self._campus_changed())
        self.floor_combo.bind("<<ComboboxSelected>>", lambda _: self._floor_changed())
        ttk.Button(selectors, text="刷新场馆余位（免登录）", command=lambda: self._safe(self._refresh_menu)).pack(side="left")
        filters = self._buttons(tab, [("查询该房间座位状态", self._query_room), ("设为主选座位", lambda: self._apply_selected_seat(False)), ("加入备选队列", lambda: self._apply_selected_seat(True)), ("收藏选中座位", self._favorite_selected_seat)])
        filters.grid(row=1, column=0, sticky="ew", pady=4)
        ttk.Button(filters, text="打开官网平面图", style="Primary.TButton",
                   command=lambda: self._safe(self._open_floorplan)).pack(side="left")
        views = ttk.Notebook(tab)
        views.grid(row=2, column=0, sticky="nsew")
        grid_view = ttk.Frame(views, padding=6)
        views.add(grid_view, text="图形选座")
        ttk.Label(grid_view, text="按查询顺序排列 · 点选座位后可设为主选或备选", style="Muted.TLabel").pack(anchor="w")
        ttk.Label(grid_view, textvariable=self.seat_message_var).pack(anchor="w", pady=(1, 4))
        self.seat_canvas = tk.Canvas(grid_view, height=175, background=COLORS["surface"], highlightthickness=0)
        scroll = ttk.Scrollbar(grid_view, orient="vertical", command=self.seat_canvas.yview)
        scroll.pack(side="right", fill="y")
        self.seat_canvas.pack(side="left", fill="both", expand=True)
        self.seat_canvas.configure(yscrollcommand=scroll.set)
        self.seat_grid = ttk.Frame(self.seat_canvas)
        window = self.seat_canvas.create_window(0, 0, window=self.seat_grid, anchor="nw")
        self.seat_canvas.bind("<Configure>", lambda e: self.seat_canvas.itemconfigure(window, width=e.width))
        self.seat_grid.bind("<Configure>", lambda _: self.seat_canvas.configure(scrollregion=self.seat_canvas.bbox("all")))
        for column in range(6):
            self.seat_grid.columnconfigure(column, weight=1, uniform="seat")
        self.seat_canvas.bind("<MouseWheel>", self._scroll_seat_grid)
        frame, self.seat_tree = self._tree(views, [("name", "座位名称"), ("device", "设备ID"), ("room", "所属阅览室"), ("open", "开放时间"), ("status", "当前时段状态")], 5)
        views.add(frame, text="编号列表")
        self.seat_tree.bind("<<TreeviewSelect>>", self._sync_seat_choice)
        for variable in (self.room_var, self.date_var, self.begin_var, self.end_var):
            variable.trace_add("write", self._invalidate_room_seats)
        search = ttk.Frame(tab)
        search.grid(row=3, column=0, sticky="ew", pady=4)
        ttk.Label(search, text="座位关键词").pack(side="left")
        ttk.Entry(search, textvariable=self.seat_search_var).pack(side="left", padx=6)
        self.seat_search_var.trace_add("write", lambda *_: self._render_seats())
        ttk.Checkbutton(search, text="仅看空闲座位", variable=self.free_only_var, command=self._render_seats).pack(side="left")
        self._buttons(tab, [("常用座位 · 设为主选", lambda: self._apply_tree_favorite(False)), ("加入备选", lambda: self._apply_tree_favorite(True)), ("手动新增收藏", self._manual_favorite), ("删除收藏", self._delete_selected_favorite)]).grid(row=4, column=0, sticky="ew")
        frame, self.favorites_tree = self._tree(tab, [("name", "收藏名称"), ("device", "devId"), ("location", "校区 / 阅览室")], 4)
        frame.grid(row=5, column=0, sticky="nsew", pady=4)

    def _build_accounts(self, tab):
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(2, weight=1)
        profile = self._card(tab, "账号资料 · 凭据仅保存在本机")
        profile.grid(row=0, column=0, sticky="ew")
        for col in (1, 3):
            profile.columnconfigure(col, weight=1)
        self.user_combo = ttk.Combobox(profile, textvariable=self.user_key_var, state="readonly")
        self.user_combo.grid(row=0, column=0, columnspan=2, sticky="ew", padx=(0, 10))
        self.user_combo.bind("<<ComboboxSelected>>", lambda _: self._load_selected_user())
        self._buttons(profile, [("新增账号", self._add_user_dialog), ("删除账号", self._remove_user_dialog)]).grid(row=0, column=2, columnspan=2, sticky="e")
        self._entry(profile, "显示名称", self.user_name_var, 1)
        self._entry(profile, "内部学号 (appAccNo)", self.student_var, 1, 2, show="●")
        self.token_entry = self._entry(profile, "Token", self.token_var, 2, show="●")
        self.cookie_entry = self._entry(profile, "Cookie", self.cookie_var, 2, 2, show="●")
        self._buttons(profile, [("显示/隐藏 Token", lambda: self._toggle_secret(self.token_entry)), ("显示/隐藏 Cookie", lambda: self._toggle_secret(self.cookie_entry))]).grid(row=3, column=0, columnspan=4, sticky="e")
        self._entry(profile, "默认主选座位", self.default_device_var, 4)
        self._entry(profile, "默认备选座位", self.default_backup_var, 4, 2)
        ttk.Checkbutton(profile, text="启用 Windows DPAPI 加密存储", variable=self.encrypt_var, command=self._update_security_badge).grid(row=5, column=0, columnspan=2, sticky="w")
        self._buttons(profile, [("保存账号配置", self._save_user), ("测试连接并自动识别学号", self._test_connection)]).grid(row=5, column=2, columnspan=2, sticky="e")
        self.import_config_button = ttk.Button(profile, text="导入旧版配置",
                                               command=lambda: self._safe(self._import_legacy_config))
        self.import_config_button.grid(row=6, column=0, columnspan=4, sticky="w", pady=(5, 0))
        ttk.Label(tab, text="粘贴 F12 的 cURL（bash/cmd）、PowerShell、原始 HTTP 请求头或 JSON。无需执行复制的命令。", style="Muted.TLabel").grid(row=1, column=0, sticky="w", pady=10)
        self.import_box = scrolledtext.ScrolledText(tab, height=8, wrap="word", font=LOG_FONT)
        self.import_box.grid(row=2, column=0, sticky="nsew")
        self._buttons(tab, [("解析并填入当前账号", lambda: self.import_credentials_text(self.import_box.get("1.0", "end"), True)), ("清空粘贴区", lambda: self.import_box.delete("1.0", "end"))]).grid(row=3, column=0, sticky="w", pady=6)

    def _build_diagnostics(self, tab):
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(1, weight=1)
        query = ttk.Frame(tab)
        query.grid(row=0, column=0, sticky="ew", pady=4)
        self._entry(query, "开始日期", self.query_begin_var, 0, width=14)
        self._entry(query, "结束日期", self.query_end_var, 0, 2, 14)
        ttk.Button(query, text="查询我的预约与违约记录", command=lambda: self._safe(self._query_reservations)).grid(row=0, column=4)
        frame, self.reservations_tree = self._tree(tab, [("uuid", "UUID"), ("seat", "座位"), ("begin", "开始时间"), ("end", "结束时间"), ("status", "状态")], 5)
        frame.grid(row=1, column=0, sticky="nsew")
        self._buttons(tab, [("取消选中预约", lambda: self._reservation_action(False)), ("提前结束预约", lambda: self._reservation_action(True))]).grid(row=2, column=0, sticky="w", pady=4)
        ttk.Label(tab, textvariable=self.punish_var, wraplength=900, style="Muted.TLabel").grid(row=3, column=0, sticky="w", pady=6)
        settings = self._card(tab, "服务设置与脱敏诊断")
        settings.grid(row=4, column=0, sticky="ew", pady=8)
        settings.columnconfigure(1, weight=1)
        self._entry(settings, "服务地址 (base_url)", self.base_url_var, 0, width=40)
        ttk.Button(settings, text="保存服务配置", command=lambda: self._safe(self._save_settings)).grid(row=0, column=2)
        self._buttons(settings, [("导出脱敏诊断报告（含只读网站探测）", self._export_report), ("打开日志目录", self._open_logs)]).grid(row=1, column=0, columnspan=3, sticky="w")
        ttk.Label(tab, text="安全与合规：当前 HTTP 服务不能保护传输机密性。DPAPI 仅保护本机存储，通常仅当前 Windows 账户可解密。每个账户受控单线程发送，429 遵从 Retry-After / 指数退避；不求解或绕过验证码、访问控制与限流。取消和提前结束预约需确认。", wraplength=900, style="Muted.TLabel").grid(row=5, column=0, sticky="ew", pady=8)

    def _current_secrets(self):
        return [value for user in self.config.users.values()
                for value in (user.token, user.cookie, str(user.student_id) if user.student_id else "")]

    def _redact_message(self, message):
        return redact_sensitive(str(message), self._current_secrets())

    def _safe(self, function):
        try:
            return function()
        except (ValueError, KeyError, OSError) as exc:
            self._emit(str(exc), "error")
            messagebox.showerror("操作提示", self._redact_message(str(exc)), parent=self.root)

    def _emit(self, message, level="info"):
        message = self._redact_message(message)
        logger = getattr(self, "logger", None)
        if logger:
            getattr(logger, {"warn": "warning", "error": "error"}.get(level, "info"))(message)
        self.events.put(("log" if level == "info" else "log_" + level, message))

    def _append_log(self, message, level="info"):
        message = self._redact_message(message)
        self._recent_logs.append(message)
        self._recent_logs = self._recent_logs[-200:]
        self.log_box.configure(state="normal")
        self.log_box.insert("end", f"[{datetime.now():%H:%M:%S}] {message}\n", level)
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _clear_log(self):
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")
        self._recent_logs.clear()

    def _poll_events(self):
        self._after_id = None
        if self._closed:
            return
        try:
            for _ in range(250):
                kind, value = self.events.get_nowait()
                if kind.startswith("log"):
                    self._append_log(value, kind[4:] if kind.startswith("log_") else "info")
                elif kind == "callback":
                    self._safe(value)
                elif kind == "error":
                    self._append_log(value, "error")
                    messagebox.showerror("操作失败", self._redact_message(value), parent=self.root)
                elif kind == "tick":
                    self._update_tick(*value)
                elif kind == "clock":
                    offset, rtt = value
                    self.clock_badge_var.set(f"偏移 {offset * 1000:+.0f}ms | RTT {rtt * 1000:.0f}ms")
                elif kind == "metrics":
                    self.metrics_var.set(self._redact_message(value))
                elif kind == "done":
                    self.status_var.set("就绪")
                    self._set_running(False)
        except queue.Empty:
            pass
        if not self._closed:
            self._after_id = self.root.after(80, self._poll_events)

    def _launch_worker(self, function, status="正在查询"):
        if self.worker and self.worker.is_alive():
            raise ValueError("已有任务正在执行，请先停止或等待完成")
        self.stop_event.clear()
        self._countdown_total = 0
        self.status_var.set(status)
        self._set_running(True)
        def guarded():
            try:
                function()
            except Exception as exc:
                message = self._redact_message(str(exc))
                self._emit(message, "error")
                self.events.put(("error", message))
            finally:
                self.events.put(("done", ""))
        self.worker = threading.Thread(target=guarded, daemon=True)
        self.worker.start()

    def _set_running(self, running):
        for button in (self.immediate_button, self.timed_button, self.health_button, self.import_config_button):
            button.configure(state="disabled" if running else "normal")
        self.stop_button.configure(state="normal" if running else "disabled")

    def _stop(self):
        self.stop_event.set()
        self.status_var.set("正在停止")
        self._emit("已请求停止，当前网络调用结束后不会继续发送。", "warn")

    def _cleanup(self):
        if self._closed:
            return
        self._closed = True
        self.stop_event.set()
        if self._after_id is not None:
            try:
                self.root.after_cancel(self._after_id)
            except tk.TclError:
                pass
            self._after_id = None
        for handler in list(self.logger.handlers):
            handler.close()
            self.logger.removeHandler(handler)

    def _on_destroy(self, event):
        if event.widget is self.root:
            self._cleanup()

    def _on_close(self):
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno("确认退出", "任务仍在运行，停止任务并退出吗？", parent=self.root):
                return
        self._cleanup()
        self.root.destroy()

    def _update_security_badge(self):
        self.security_badge_var.set("🔒 DPAPI 本机加密" if self.encrypt_var.get() and is_dpapi_available() else "⚠ 明文存储")

    @staticmethod
    def _toggle_secret(entry):
        entry.configure(show="" if entry.cget("show") else "●")

    def _refresh_users(self):
        keys = list(self.config.users)
        for combo in (self.user_combo, self.primary_user_combo, self.second_user_combo):
            combo.configure(values=keys)
        if self.second_user_var.get() not in keys or self.second_user_var.get() == self.user_key_var.get():
            self.second_user_var.set(next((key for key in keys if key != self.user_key_var.get()), ""))
        self._load_second_user()

    def _load_selected_user(self):
        key = self.user_key_var.get()
        if key not in self.config.users:
            return
        self.config.current_user = key
        user = self.config.users[key]
        for variable, value in ((self.user_name_var, user.name), (self.token_var, user.token),
            (self.cookie_var, user.cookie), (self.student_var, str(user.student_id or "")),
            (self.device_var, str(user.device_id or "")), (self.default_device_var, str(user.device_id or "")),
            (self.backup_var, ", ".join(map(str, user.backup_device_ids))),
            (self.default_backup_var, ", ".join(map(str, user.backup_device_ids)))):
            variable.set(value)
        self.active_badge_var.set(self._redact_message("当前账号: " + user.name))
        self.encrypt_var.set(self.config.encrypt_credentials)
        self._update_security_badge()
        self._refresh_users()

    def _import_legacy_config(self):
        source = filedialog.askopenfilename(parent=self.root, title="选择旧版 reservation_config.json",
                                             filetypes=[("预约配置", "*.json")])
        if not source:
            return
        if self.store.path.exists() and not messagebox.askyesno(
            "替换当前配置", "将用旧版文件替换当前账号、收藏和设置。是否继续？", parent=self.root,
        ):
            return
        try:
            config = self.store.import_legacy(Path(source))
        except OSError as exc:
            raise ValueError("无法保存导入的配置，请检查当前用户数据目录是否可写。") from exc

        self.config = config
        self.base_url_var.set(config.base_url)
        self.user_key_var.set(config.current_user)
        self._load_selected_user()
        self._refresh_favorites()
        self._set_menu([])
        self._set_reservations(([], {}))
        self.punish_var.set("尚未查询违约/信用记录")
        self._emit("已导入旧版账号、收藏和设置。", "success")
        messagebox.showinfo("导入完成", "已导入账号、收藏和设置，原配置文件已保留。", parent=self.root)

    def _load_second_user(self):
        user = self.config.users.get(self.second_user_var.get())
        self.second_device_var.set(str(user.device_id or "") if user else "")
        self.second_backup_var.set(", ".join(map(str, user.backup_device_ids)) if user else "")

    def _read_user(self):
        try:
            student = int(self.student_var.get().strip() or 0)
            device = int(self.default_device_var.get().strip() or 0)
        except ValueError as exc:
            raise ValueError("学号和默认座位号必须是非负整数") from exc
        if student < 0 or device < 0:
            raise ValueError("学号和默认座位号必须是非负整数")
        return UserConfig(self.user_name_var.get().strip() or "用户", self.token_var.get().strip(),
            self.cookie_var.get().strip(), student, device, list(parse_backup_device_ids(self.default_backup_var.get())))

    def _save_user(self, show_message=False):
        user = self._read_user()
        self.config.users[self.user_key_var.get()] = user
        self.config.current_user = self.user_key_var.get()
        self.config.encrypt_credentials = self.encrypt_var.get()
        self.store.save(self.config)
        self.active_badge_var.set(self._redact_message("当前账号: " + user.name))
        self._update_security_badge()
        self._emit("账号配置已保存。")
        if show_message:
            messagebox.showinfo("保存成功", "账号配置已保存。", parent=self.root)
        return True

    def add_user_profile(self, name="新用户"):
        index = 1
        while f"user{index}" in self.config.users:
            index += 1
        key = f"user{index}"
        self.config.add_user(key, UserConfig(name=name or "新用户"))
        self.user_key_var.set(key)
        self.config.current_user = key
        self.store.save(self.config)
        self._load_selected_user()
        return key

    def remove_user_profile(self, key=None):
        self.config.remove_user(key or self.user_key_var.get())
        self.user_key_var.set(self.config.current_user)
        self.store.save(self.config)
        self._load_selected_user()

    def _add_user_dialog(self):
        name = simpledialog.askstring("新增账号", "账号显示名称", parent=self.root)
        if name is not None:
            self.add_user_profile(name)

    def _remove_user_dialog(self):
        if messagebox.askyesno("删除账号", "删除当前账号的本机配置？", parent=self.root):
            self.remove_user_profile()

    def import_credentials_text(self, raw, show_message=False):
        parsed = parse_credential_text(raw)
        if parsed.token:
            self.token_var.set(parsed.token)
        if parsed.cookie:
            self.cookie_var.set(parsed.cookie)
        if parsed.student_id:
            self.student_var.set(str(parsed.student_id))
        if parsed.device_id:
            self.device_var.set(str(parsed.device_id))
            self.default_device_var.set(str(parsed.device_id))
        if parsed.base_url:
            self.base_url_var.set(parsed.base_url)
            self.config.base_url = parsed.base_url
        self._save_user()
        self.import_box.delete("1.0", "end")
        self._emit(f"已从 {parsed.raw_source_kind} 导入；Token {mask_secret(parsed.token)}，Cookie {mask_secret(parsed.cookie)}；内部学号已隐藏。")
        if show_message:
            messagebox.showinfo("导入完成", "已填入并保存当前账号，建议测试连接自动核对内部学号。", parent=self.root)
        return parsed

    def _test_connection(self):
        self._save_user()
        key, user = self.user_key_var.get(), copy.deepcopy(self.config.users[self.user_key_var.get()])
        config = copy.deepcopy(self.config)
        def work():
            client = ReservationClient(config, logger=self._emit)
            try:
                report = client.test_connection(user)
                self._emit(report.message, "success" if report.ok else "error")
                self.events.put(("callback", lambda: self._apply_connection_report(key, report)))
            finally:
                client.close()
        self._launch_worker(work, "测试连接并识别账号")

    def _apply_connection_report(self, key, report):
        if not report.ok or key not in self.config.users:
            return
        user = self.config.users[key]
        if report.detected_student_id:
            user.student_id = report.detected_student_id
        if report.detected_name and self._is_default_name(user.name):
            user.name = report.detected_name
        self.store.save(self.config)
        if key == self.user_key_var.get():
            self.student_var.set(str(user.student_id or ""))
            self.user_name_var.set(user.name)
            self.active_badge_var.set(self._redact_message("当前账号: " + user.name))

    @staticmethod
    def _is_default_name(name):
        import re
        return not name or name == "新用户" or re.fullmatch(r"用户\d*", name) is not None

    def _set_slot(self, begin, end):
        self.begin_var.set(begin + ":00")
        self.end_var.set(end + ":00")

    def _form_values(self):
        return {"device_id": self.device_var.get(), "backup_device_ids": self.backup_var.get(),
            "date": self.date_var.get(), "begin_clock": self.begin_var.get(), "end_clock": self.end_var.get(),
            "target_time": self.target_var.get(), "advance_seconds": self.advance_var.get(),
            "duration_seconds": self.duration_var.get(), "mode": self.mode_var.get()}

    def _start(self, timed):
        self._save_user()
        values = self._form_values()
        request = build_request_from_values(self.user_key_var.get(), values)
        if timed and not request.target_time:
            raise ValueError("定时预约必须填写目标发送时间")
        config = copy.deepcopy(self.config)
        tasks = [(config.users[request.user_key], request)]
        if self.execution_var.get() == "dual":
            key = self.second_user_var.get()
            if key not in config.users or key == request.user_key:
                raise ValueError("请选择两个不同账号")
            other = dict(values, device_id=self.second_device_var.get(), backup_device_ids=self.second_backup_var.get())
            tasks.append((config.users[key], build_request_from_values(key, other)))
        for user, _ in tasks:
            user.validate_credentials(require_device=False)
        if not messagebox.askyesno("确认发送预约", "即将按所填时段发送预约请求，是否继续？", parent=self.root):
            return
        self._launch_worker(lambda: self._reservation_worker(config, tasks, timed), "等待执行" if timed else "正在预约")

    def _clock_log(self, clock, message):
        self._emit(message)
        if clock.samples:
            self.events.put(("clock", (clock.offset_seconds, min(sample.rtt_seconds for sample in clock.samples))))

    def _reservation_worker(self, config, tasks, timed):
        summaries = run_reservations(
            config, tasks, self.stop_event, timed=timed, logger=self._emit,
            on_result=self._show_user_result, on_seat_switch=self._seat_switch,
            on_tick=lambda *values: self.events.put(("tick", values)),
            on_clock=lambda *values: self.events.put(("clock", values)),
        )
        for key, summary in summaries.items():
            self._show_summary(key, summary)

    def _show_user_result(self, key, attempt, result):
        self._emit(f"{key} #{attempt:02d} {result.kind.value}: {result.message} ({result.elapsed_ms:.0f} ms)", "success" if result.success else "info")
        self.events.put(("metrics", f"{key} 尝试次数 {attempt} | 成功数 {int(result.success)} | 正在处理结果"))

    def _seat_switch(self, key, previous, nxt):
        self._emit(f"{key} 座位 {previous} 冲突，立即顺延至 {nxt}", "warn")

    def _show_summary(self, key, summary):
        text = f"{key} 尝试次数 {summary.attempts} | 成功数 {summary.successes} | 最终座位 {summary.final_device_id} | 停止原因 {summary.stop_reason}"
        self.events.put(("metrics", text))
        self._emit(text, "success" if summary.successes else "warn")

    def _update_tick(self, remaining, stage, offset):
        remaining = max(0.0, remaining)
        self._countdown_total = max(self._countdown_total, remaining)
        hours, rest = divmod(remaining, 3600)
        minutes, seconds = divmod(rest, 60)
        self.countdown_var.set(f"{int(hours):02d}:{int(minutes):02d}:{seconds:04.1f}")
        self.status_var.set(stage)
        self.progress["value"] = 100 * (1 - remaining / self._countdown_total) if self._countdown_total else 100

    def _health_check(self):
        self._save_user()
        config = copy.deepcopy(self.config)
        user = config.users[config.current_user]
        def work():
            client = ReservationClient(config, logger=self._emit)
            try:
                if user.token and user.cookie:
                    report = client.test_connection(user)
                    self._emit(report.message, "success" if report.ok else "warn")
                    self.events.put(("callback", lambda: self._apply_connection_report(config.current_user, report)))
                else:
                    self._emit("账号凭据未设置，先执行公共场馆查询与校时。", "warn")
                clock = ServerClock(client.session, config.base_url, timeout=client.timeout)
                clock.logger = lambda msg: self._clock_log(clock, msg)
                clock.synchronize(config.clock_samples)
                menu = client.fetch_seat_menu()
                self._emit(f"公共场馆查询成功，共 {len(menu)} 个校区。", "success")
                self.events.put(("callback", lambda: self._set_menu(menu)))
            finally:
                client.close()
        self._launch_worker(work, "连接体检与校时")

    def _with_client(self, function, callback, status):
        config = copy.deepcopy(self.config)
        def work():
            client = ReservationClient(config, logger=self._emit)
            try:
                result = function(client)
                self.events.put(("callback", lambda: callback(result)))
            finally:
                client.close()
        self._launch_worker(work, status)

    def _refresh_menu(self):
        self._with_client(lambda client: client.fetch_seat_menu(), self._set_menu, "读取公共场馆余位")

    def _set_menu(self, menu):
        self._menu = menu
        self.campus_combo.configure(values=[node["name"] for node in menu])
        self.campus_var.set(menu[0]["name"] if menu else "")
        self._campus_changed()

    def _campus_changed(self):
        campus = next((node for node in self._menu if node["name"] == self.campus_var.get()), {})
        self._floors = campus.get("children", [])
        self.floor_combo.configure(values=[node["name"] for node in self._floors])
        self.floor_var.set(self._floors[0]["name"] if self._floors else "")
        self._floor_changed()

    def _floor_changed(self):
        floor = next((node for node in getattr(self, "_floors", []) if node["name"] == self.floor_var.get()), {})
        self._rooms = floor.get("children", [])
        self.room_combo.configure(values=[self._room_label(node) for node in self._rooms])
        self.room_var.set(self._room_label(self._rooms[0]) if self._rooms else "")

    @staticmethod
    def _room_label(room):
        return f"{room['name']} ({room.get('remainCount', 0)}/{room.get('totalCount', 0)})"

    def _selected_room(self):
        room = next((room for room in getattr(self, "_rooms", []) if self._room_label(room) == self.room_var.get()), None)
        if room is None:
            raise ValueError("请先刷新场馆并选择阅览室")
        return room

    def _query_room(self):
        self._save_user()
        room = self._selected_room()
        user = copy.deepcopy(self.config.users[self.user_key_var.get()])
        user.validate_credentials(require_device=False, require_student_id=False)
        date, begin, end = self.date_var.get(), self.begin_var.get(), self.end_var.get()
        self._invalidate_room_seats()
        version = self._seat_query_version

        def show_if_current(seats):
            if version == self._seat_query_version:
                self._set_seats(seats)

        self._with_client(lambda client: client.fetch_room_seats(user, room["id"], date, begin, end),
                          show_if_current, "查询座位；认证失效请更新账号凭据")

    def _invalidate_room_seats(self, *_):
        self._seat_query_version += 1
        if self._floorplan is not None and self._floorplan.winfo_exists():
            self._floorplan.destroy()
        self._floorplan = None
        if self._room_seats:
            self._set_seats([])

    def _open_floorplan(self):
        if self._floorplan is not None and self._floorplan.winfo_exists():
            self._floorplan.lift()
            return
        room = self._selected_room()
        if not self._room_seats:
            raise ValueError("请先查询该阅览室的座位状态")
        user = copy.deepcopy(self.config.users[self.user_key_var.get()])
        version = self._seat_query_version

        def show(image):
            if version == self._seat_query_version:
                self._floorplan = FloorplanWindow(self, room["name"], image)

        self._with_client(lambda client: client.fetch_room_floorplan(user, room["id"]),
                          show, "正在读取官网平面图")

    def _select_floorplan_seat(self, iid):
        if not self.seat_tree.exists(iid):
            self.free_only_var.set(False)
            self.seat_search_var.set("")
        self._select_seat_tile(iid)

    def _set_seats(self, seats):
        self.seat_tree.selection_remove(*self.seat_tree.selection())
        self._room_seats = seats
        self._render_seats()

    def _render_seats(self):
        selected = self.seat_tree.selection()
        self.seat_tree.delete(*self.seat_tree.get_children())
        for tile in self.seat_grid.winfo_children():
            tile.destroy()
        self.seat_canvas.yview_moveto(0)
        keyword = self.seat_search_var.get().strip().lower()
        visible = 0
        for index, seat in enumerate(self._room_seats):
            free = seat.get("available_for_window", False)
            if self.free_only_var.get() and not free:
                continue
            if keyword and keyword not in f"{seat['dev_name']} {seat['dev_id']} {seat['room_name']}".lower():
                continue
            iid = str(index)
            name = seat["dev_name"] or str(seat["dev_id"])
            status = "可预约" if free else "占用 / 不可用"
            self.seat_tree.insert("", "end", iid=iid, values=(name, seat["dev_id"], seat["room_name"],
                f"{seat.get('open_start', '')}—{seat.get('open_end', '')}", status))
            tile = ttk.Radiobutton(self.seat_grid, text=f"{name}\n{status}", variable=self.seat_choice_var,
                                   value=iid, style="Free.Toolbutton" if free else "Busy.Toolbutton",
                                   command=lambda item=iid: self._select_seat_tile(item))
            row, column = divmod(visible, 6)
            tile.grid(row=row, column=column, sticky="nsew", padx=3, pady=3)
            tile.bind("<MouseWheel>", self._scroll_seat_grid)
            visible += 1
        if selected and self.seat_tree.exists(selected[0]):
            self.seat_tree.selection_set(selected[0])
        self._sync_seat_choice()

    def _scroll_seat_grid(self, event):
        self.seat_canvas.yview_scroll(-int(event.delta / 120), "units")
        return "break"

    def _select_seat_tile(self, iid):
        self.seat_tree.selection_set(iid)
        self.seat_tree.focus(iid)
        self.seat_tree.see(iid)
        self._sync_seat_choice()

    def _sync_seat_choice(self, _event=None):
        selected = self.seat_tree.selection()
        self.seat_choice_var.set(selected[0] if selected else "")
        if selected:
            name, device, _, _, status = self.seat_tree.item(selected[0], "values")
            self.seat_message_var.set(f"已选：{name} · 编号 {device} · {status}")
        elif not self._room_seats:
            self.seat_message_var.set("当前没有座位数据，请查询所选阅览室和时段。")
        elif not self.seat_tree.get_children():
            self.seat_message_var.set("没有符合筛选条件的座位。")
        else:
            self.seat_message_var.set("请选择一个座位。")
        if self._floorplan is not None and self._floorplan.winfo_exists():
            self._floorplan.redraw()

    def _selected_seat(self):
        selected = self.seat_tree.selection()
        if not selected:
            raise ValueError("请先选择一个座位")
        return self._room_seats[int(selected[0])]

    def apply_seat(self, device_id, backup=False):
        if int(device_id) <= 0:
            raise ValueError("座位号必须是正整数")
        if backup:
            values = parse_backup_device_ids(self.backup_var.get())
            self.backup_var.set(", ".join(map(str, dict.fromkeys([*values, int(device_id)]))))
        else:
            self.device_var.set(str(device_id))

    def _apply_selected_seat(self, backup):
        self.apply_seat(self._selected_seat()["dev_id"], backup)

    def _favorite_selected_seat(self):
        seat, room = self._selected_seat(), self._selected_room()
        self.add_favorite_seat(FavoriteSeat(int(seat["dev_id"]), seat["dev_name"], int(room["id"]), room["name"], self.campus_var.get()))

    def add_favorite_seat(self, seat: FavoriteSeat):
        if seat.device_id <= 0:
            raise ValueError("收藏座位号必须是正整数")
        self.config.favorites = [item for item in self.config.favorites if item.device_id != seat.device_id] + [seat]
        self.store.save(self.config)
        self._refresh_favorites()

    def delete_favorite_seat(self, device_id):
        self.config.favorites = [seat for seat in self.config.favorites if seat.device_id != int(device_id)]
        self.store.save(self.config)
        self._refresh_favorites()

    def apply_favorite_seat(self, device_id, backup=False):
        seat = next((seat for seat in self.config.favorites if seat.device_id == int(device_id)), None)
        if seat is None:
            raise ValueError("收藏座位不存在")
        self.apply_seat(seat.device_id, backup)

    def _refresh_favorites(self):
        self.favorites_tree.delete(*self.favorites_tree.get_children())
        for seat in self.config.favorites:
            self.favorites_tree.insert("", "end", iid=str(seat.device_id), values=(seat.name, seat.device_id, f"{seat.campus_name} / {seat.room_name}"))
        labels = [f"{seat.name} · {seat.device_id}" for seat in self.config.favorites]
        self.favorite_combo.configure(values=labels)
        self.favorite_var.set(labels[0] if labels else "")

    def _apply_combo_favorite(self, backup):
        index = self.favorite_combo.current()
        if index < 0:
            raise ValueError("请先添加并选择收藏座位")
        self.apply_favorite_seat(self.config.favorites[index].device_id, backup)

    def _apply_tree_favorite(self, backup):
        selected = self.favorites_tree.selection()
        if not selected:
            raise ValueError("请选择一项收藏")
        self.apply_favorite_seat(int(selected[0]), backup)

    def _delete_selected_favorite(self):
        selected = self.favorites_tree.selection()
        if selected:
            self.delete_favorite_seat(int(selected[0]))

    def _manual_favorite(self):
        name = simpledialog.askstring("新增收藏", "收藏名称", parent=self.root)
        if name is None:
            return
        device = simpledialog.askinteger("新增收藏", "devId（正整数）", minvalue=1, parent=self.root)
        if device:
            self.add_favorite_seat(FavoriteSeat(device, name))

    def _query_reservations(self):
        self._save_user()
        user = copy.deepcopy(self.config.users[self.user_key_var.get()])
        user.validate_credentials(require_device=False, require_student_id=False)
        begin, end = self.query_begin_var.get(), self.query_end_var.get()
        key = self.user_key_var.get()
        self._with_client(lambda client: (client.fetch_my_reservations(user, begin, end), client.fetch_punish_info(user)),
                          lambda result: self._set_reservations(result, key), "查询我的预约与违约记录")

    def _set_reservations(self, result, user_key=None):
        reservations, punish = result
        self._reservation_user_key = user_key or self.user_key_var.get()
        self._reservations = reservations
        self.reservations_tree.delete(*self.reservations_tree.get_children())
        for index, item in enumerate(reservations):
            self.reservations_tree.insert("", "end", iid=str(index), values=(item.get("uuid", ""), item.get("devName", ""),
                item.get("resvBeginTime", ""), item.get("resvEndTime", ""), item.get("resvStatus", "")))
        import json
        self.punish_var.set(self._redact_message("违约 / 信用：" + json.dumps(punish, ensure_ascii=False)))

    def _reservation_action(self, end_early):
        selected = self.reservations_tree.selection()
        if not selected:
            raise ValueError("请选择一条预约")
        if self.user_key_var.get() != self._reservation_user_key:
            raise ValueError("账号已切换，请重新查询当前账号的预约记录")
        item = self._reservations[int(selected[0])]
        action = "提前结束" if end_early else "取消"
        if not messagebox.askyesno("确认" + action, f"确认{action}所选预约？此操作会修改服务器记录。", parent=self.root):
            return
        self._save_user()
        user = copy.deepcopy(self.config.users[self.user_key_var.get()])
        reservation_id = item.get("uuid")
        if not reservation_id:
            raise ValueError("预约缺少 UUID，无法执行操作")
        self._with_client(lambda client: client.end_reservation_ahead(user, reservation_id) if end_early else client.cancel_reservation(user, reservation_id),
            lambda result: self._emit(result.message, "success" if result.success else "warn"), "正在" + action + "预约")

    def _save_settings(self):
        from urllib.parse import urlsplit
        value = self.base_url_var.get().strip().rstrip("/")
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.netloc or parts.username or parts.password:
            raise ValueError("服务地址必须是无内嵌凭据的 HTTP(S) 地址")
        self.config.base_url = value
        self.config.encrypt_credentials = self.encrypt_var.get()
        self.store.save(self.config)
        self._update_security_badge()
        self._emit("服务配置已保存。")

    def _export_report(self):
        config, logs = copy.deepcopy(self.config), tuple(self._recent_logs)
        self._launch_worker(lambda: self._emit("脱敏诊断已导出：" + str(export_diagnostic_report(config, self.log_dir, logs, live_probe=True))), "导出脱敏诊断（只读探测）")

    def _open_logs(self):
        if os.name == "nt":
            os.startfile(str(self.log_dir.resolve()))
        else:
            self._emit("日志目录：" + str(self.log_dir.resolve()))


def main():
    enable_dpi_awareness()
    root = tk.Tk()
    data_dir = desktop_data_dir()
    try:
        ReservationGUI(root, data_dir / CONFIG_FILENAME, data_dir / LOG_DIRECTORY)
    except OSError:
        root.withdraw()
        messagebox.showerror("启动失败", f"无法写入本机数据目录，请检查权限。\n{data_dir}", parent=root)
        root.destroy()
        return
    root.mainloop()
