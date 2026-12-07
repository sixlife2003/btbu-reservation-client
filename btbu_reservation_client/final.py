"""Compatible command-line entry point for the reservation client."""

from __future__ import annotations

import logging
import sys
import threading
import getpass
import json
import re
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Optional
import requests

from reservation_core import (
    AppConfig,
    ConfigStore,
    ReservationClient,
    ReservationRequest,
    ReservationResult,
    ReservationRunner,
    ServerClock,
    UserConfig,
    default_times,
    mask_secret,
    validate_request,
    create_file_logger,
    DualUserRunner,
    FavoriteSeat,
    export_diagnostic_report,
    parse_credential_text,
    redact_sensitive,
)
from btbu_reserve.ui.forms import parse_backup_device_ids


APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "reservation_config.json"
LOG_DIR = APP_DIR / "reservation_logs"


def setup_logger(secrets_provider=None) -> logging.Logger:
    logger = create_file_logger(LOG_DIR, "btbu_reservation_cli", secrets_provider)
    if not any(type(handler) is logging.StreamHandler for handler in logger.handlers):
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(logger.handlers[0].formatter)
        logger.addHandler(stream_handler)
    return logger


def ask(prompt: str, default: str = "") -> str:
    value = input(prompt).strip()
    return value if value else default


def ask_float(prompt: str, default: float) -> float:
    raw = ask(prompt, str(default))
    try:
        return float(raw)
    except ValueError:
        print(f"❌ 请输入数字，已使用默认值 {default}")
        return default


def ask_mode() -> str:
    print("  速度模式: 1.稳定（推荐）  2.快速  3.兼容 ultra（受控单线程）")
    return parse_mode(ask("选择速度 [1]: ", "1"))


def parse_mode(value: str) -> str:
    value = value.strip().lower()
    return {"1": "standard", "2": "fast", "3": "ultra"}.get(value, value if value in ("standard", "fast", "ultra") else "standard")


def parse_backups(value: str) -> tuple[int, ...]:
    return parse_backup_device_ids(value)


def safe_text(config: AppConfig, text: str) -> str:
    return redact_sensitive(str(text), [value for user in config.users.values()
                                      for value in (user.token, user.cookie, str(user.student_id))])


def load_config(store: ConfigStore) -> AppConfig:
    try:
        return store.load()
    except ValueError as exc:
        print(f"⚠️ {exc}")
        print("已使用空白配置；保存用户配置后会重新生成配置文件。")
        return AppConfig()


def configure_user(config: AppConfig, key: str, store: ConfigStore) -> None:
    user = config.users[key]
    print(f"\n配置 {user.name}")
    print(f"  当前 Token: {mask_secret(user.token)}")
    print(f"  当前 Cookie: {mask_secret(user.cookie)}")
    print(f"  当前学号: {mask_secret(str(user.student_id)) if user.student_id else '未设置'}")
    print(f"  当前默认座位: {user.device_id or '未设置'}")
    token = getpass.getpass("新 Token（隐藏输入，回车保留）: ").strip()
    cookie = getpass.getpass("新 Cookie（隐藏输入，回车保留）: ").strip()
    student = ask("新学号（回车保留）: ")
    device = ask("新默认座位（回车保留）: ")
    name = ask(f"显示名称 [当前 {user.name}]: ", user.name)
    backups = parse_backups(ask("默认备选座位（逗号分隔，回车保留）: ", ",".join(map(str, user.backup_device_ids))))

    try:
        if student:
            student_id = int(student)
            if student_id <= 0:
                raise ValueError
        else:
            student_id = user.student_id
        if device:
            device_id = int(device)
            if device_id <= 0:
                raise ValueError
        else:
            device_id = user.device_id
    except ValueError:
        print("❌ 学号和座位号必须是正整数，未保存。")
        return

    config.users[key] = UserConfig(
        name=name,
        token=token or user.token,
        cookie=cookie or user.cookie,
        student_id=student_id,
        device_id=device_id,
        backup_device_ids=list(backups),
    )
    store.save(config)
    print("✅ 用户配置已保存。")


def reservation_parameters(
    config: AppConfig,
    begin_default: str,
    end_default: str,
    target_default: Optional[str] = None,
) -> ReservationRequest:
    user = config.users[config.current_user]
    raw_device = ask(f"座位号 [默认 {user.device_id or '未设置'}]: ")
    if raw_device and (not raw_device.isdecimal() or int(raw_device) <= 0):
        raise ValueError("座位号必须是正整数")
    device_id = int(raw_device) if raw_device.isdigit() else user.device_id
    backups = parse_backups(ask("备选座位队列 [回车使用账号默认]: ", ",".join(map(str, user.backup_device_ids))))
    date_default = begin_default.split()[0]
    date_value = ask(f"预约日期 YYYY-MM-DD [默认 {date_default}]: ", date_default)
    begin_clock = ask(
        f"开始时间 HH:MM:SS [默认 {begin_default.split()[1]}]: ",
        begin_default.split()[1],
    )
    end_clock = ask(
        f"结束时间 HH:MM:SS [默认 {end_default.split()[1]}]: ",
        end_default.split()[1],
    )
    target = None
    advance = 1.5
    if target_default is not None:
        target = ask(f"目标发送时间 [默认 {target_default}]: ", target_default)
        advance = ask_float("提前秒数 [默认1.5]: ", 1.5)
    duration = ask_float("持续秒数 [默认6]: ", 6.0)
    return ReservationRequest(
        user_key=config.current_user,
        device_id=device_id,
        begin_time=f"{date_value} {begin_clock}",
        end_time=f"{date_value} {end_clock}",
        target_time=target,
        advance_seconds=advance,
        duration_seconds=duration,
        mode=ask_mode(),
        backup_device_ids=backups,
    )


def result_line(attempt: int, result: ReservationResult) -> str:
    return (
        f"#{attempt:02d} {result.kind.value}: {result.message} "
        f"({result.elapsed_ms:.0f} ms)"
    )


def execute_reservation(
    config: AppConfig,
    request: ReservationRequest,
    logger: logging.Logger,
    timed: bool,
) -> None:
    user = config.users[request.user_key]
    user.validate_credentials(require_device=False)
    validate_request(request)
    stop_event = threading.Event()
    client = ReservationClient(config, logger=logger.info)
    try:
        if timed:
            if not request.target_time:
                raise ValueError("定时预约必须填写目标发送时间")
            clock = ServerClock(
                client.session,
                config.base_url,
                timeout=client.timeout,
                logger=logger.info,
            )
            logger.info("正在校时，随后等待复校与连接预热，可按 Ctrl+C 取消。")
            if not clock.coordinate_timed_launch(
                request.target_time, request.advance_seconds, lambda: client.prewarm(user),
                stop_event, sample_count=config.clock_samples,
                resync_lead_seconds=config.resync_lead_seconds,
                prewarm_lead_seconds=config.prewarm_lead_seconds,
            ):
                return
        else:
            client.prewarm(user)

        runner = ReservationRunner(client)
        summary = runner.run(
            user,
            request,
            stop_event=stop_event,
            on_result=lambda attempt, result: logger.info(result_line(attempt, result)),
            on_seat_switch=lambda previous, nxt: logger.warning("座位 %s 冲突，立即顺延至 %s", previous, nxt),
        )
        logger.info(
            "发送结束：请求 %d 次，成功 %d 次，停止原因 %s",
            summary.attempts,
            summary.successes,
            summary.stop_reason,
        )
    except KeyboardInterrupt:
        stop_event.set()
        logger.warning("用户已取消。")
    finally:
        client.close()


def test_connection(config: AppConfig, logger: logging.Logger, store: Optional[ConfigStore] = None) -> None:
    user = config.users[config.current_user]
    client = ReservationClient(config, logger=logger.info)
    try:
        report = client.test_connection(user)
        level = logger.info if report.ok else logger.error
        level(f"{report.message}（{report.elapsed_ms:.0f} ms）")
        if report.ok:
            if report.detected_student_id:
                user.student_id = report.detected_student_id
            if report.detected_name and (not user.name or user.name == "新用户" or re.fullmatch(r"用户\d*", user.name)):
                user.name = report.detected_name
            if store:
                store.save(config)
    except ValueError as exc:
        logger.error(str(exc))
    finally:
        client.close()


def import_user_text(config: AppConfig, key: str, raw: str, store: ConfigStore):
    parsed = parse_credential_text(raw)
    user = config.users[key]
    for attribute in ("token", "cookie", "student_id", "device_id"):
        value = getattr(parsed, attribute)
        if value:
            setattr(user, attribute, value)
    if parsed.base_url:
        config.base_url = parsed.base_url
    store.save(config)
    return parsed


def read_pasted_request() -> str:
    print("粘贴 cURL / PowerShell / HTTP 请求头 / JSON；单独输入 END 结束，不执行命令。")
    lines = []
    while True:
        line = input()
        if line.strip() == "END":
            return "\n".join(lines)
        lines.append(line)


def choose_user(config: AppConfig, prompt="选择账号") -> str:
    keys = list(config.users)
    for index, key in enumerate(keys, 1):
        print(safe_text(config, f"  {index}. {key} · {config.users[key].name}"))
    answer = ask(prompt + " [序号或用户标识]: ", config.current_user)
    if answer.isdecimal() and 1 <= int(answer) <= len(keys):
        return keys[int(answer) - 1]
    if answer not in config.users:
        raise ValueError("账号不存在")
    return answer


def user_menu(config: AppConfig, store: ConfigStore, logger: logging.Logger) -> None:
    print("\n账号管理：1 切换  2 新增  3 删除  4 手动配置  5 一键粘贴导入  6 测试并识别学号")
    choice = ask("选择: ")
    if choice == "1":
        config.current_user = choose_user(config)
    elif choice == "2":
        index = 1
        while f"user{index}" in config.users:
            index += 1
        key = f"user{index}"
        config.add_user(key, UserConfig(name=ask("显示名称: ", "新用户")))
        config.current_user = key
    elif choice == "3":
        key = choose_user(config, "删除哪个账号")
        if ask("确认删除本机账号配置？(y/n) [n]: ", "n").lower() == "y":
            config.remove_user(key)
    elif choice == "4":
        configure_user(config, config.current_user, store)
    elif choice == "5":
        parsed = import_user_text(config, config.current_user, read_pasted_request(), store)
        logger.info("已导入 %s 请求；Token %s；Cookie %s；内部学号已隐藏。", parsed.raw_source_kind,
                    mask_secret(parsed.token), mask_secret(parsed.cookie))
    elif choice == "6":
        test_connection(config, logger, store)
    store.save(config)


def health_check(config: AppConfig, store: ConfigStore, logger: logging.Logger) -> None:
    user = config.users[config.current_user]
    if user.token and user.cookie:
        test_connection(config, logger, store)
    else:
        logger.warning("账号未配置凭据，继续进行公共场馆查询与校时。")
    client = ReservationClient(config, logger=logger.info)
    try:
        clock = ServerClock(client.session, config.base_url, timeout=client.timeout, logger=logger.info)
        try:
            clock.synchronize(config.clock_samples)
        except (ConnectionError, ValueError) as exc:
            logger.warning("校时不可用：%s", safe_text(config, str(exc)))
        menu = client.fetch_seat_menu()
        for campus in menu:
            count = sum(len(floor.get("children", [])) for floor in campus.get("children", []))
            print(f"{campus['name']}：{count} 个阅览室")
    finally:
        client.close()


def seat_center(config: AppConfig, store: ConfigStore, logger: logging.Logger) -> None:
    print("\n选座中心：1 浏览公共场馆并查询座位  2 查看收藏并应用  3 新增收藏  4 删除收藏  5 收藏加入备选")
    choice = ask("选择: ")
    if choice == "1":
        client = ReservationClient(config, logger=logger.info)
        try:
            menu = client.fetch_seat_menu()
            rooms = []
            for campus in menu:
                for floor in campus.get("children", []):
                    for room in floor.get("children", []):
                        rooms.append((campus, room))
                        print(f"{len(rooms)}. {campus['name']} / {floor['name']} / {room['name']} ({room['remainCount']}/{room['totalCount']})")
            answer = ask("输入房间序号查询座位，回车返回: ")
            if not answer:
                return
            if not answer.isdecimal() or not 1 <= int(answer) <= len(rooms):
                raise ValueError("房间序号无效")
            campus, room = rooms[int(answer) - 1]
            date = ask("日期 YYYY-MM-DD: ", default_times()[0].split()[0])
            user = config.users[config.current_user]
            user.validate_credentials(require_device=False, require_student_id=False)
            seats = client.fetch_room_seats(user, room["id"], date)
            for seat in seats:
                print(f"{seat['dev_id']} · {seat['dev_name']} · {'可预约' if seat['available_for_window'] else '占用 / 不可用'}")
            device = ask("输入 devId 设为主选；回车返回: ")
            if device:
                if not any(str(seat["dev_id"]) == device for seat in seats):
                    raise ValueError("请选择查询结果中的 devId")
                user.device_id = int(device)
                if ask("同时收藏？(y/n) [n]: ", "n").lower() == "y":
                    selected = next(seat for seat in seats if str(seat["dev_id"]) == device)
                    add_favorite(config, FavoriteSeat(int(device), selected["dev_name"], room["id"], room["name"], campus["name"]))
        finally:
            client.close()
    elif choice in ("2", "4", "5"):
        for index, seat in enumerate(config.favorites, 1):
            print(f"{index}. {seat.name} · {seat.device_id} · {seat.campus_name}/{seat.room_name}")
        index = int(ask("收藏序号: ", "0")) - 1
        if not 0 <= index < len(config.favorites):
            raise ValueError("收藏序号无效")
        seat = config.favorites[index]
        user = config.users[config.current_user]
        if choice == "2":
            user.device_id = seat.device_id
        elif choice == "5":
            user.backup_device_ids = list(dict.fromkeys([*user.backup_device_ids, seat.device_id]))
        else:
            config.favorites.pop(index)
    elif choice == "3":
        device = int(ask("devId: ", "0"))
        add_favorite(config, FavoriteSeat(device, ask("收藏名称: ", "常用座位")))
    store.save(config)


def add_favorite(config: AppConfig, seat: FavoriteSeat):
    if seat.device_id <= 0:
        raise ValueError("收藏座位号必须是正整数")
    config.favorites = [item for item in config.favorites if item.device_id != seat.device_id] + [seat]


def execute_dual(config: AppConfig, tasks, logger: logging.Logger, timed=False):
    for user, request in tasks:
        user.validate_credentials(require_device=False)
        validate_request(request)
    stop_event = threading.Event()
    coordinator = ReservationClient(config, logger=logger.info)
    try:
        if timed:
            request = tasks[0][1]
            if not request.target_time:
                raise ValueError("定时预约必须填写目标发送时间")
            clock = ServerClock(coordinator.session, config.base_url, timeout=coordinator.timeout, logger=logger.info)
            if not clock.coordinate_timed_launch(request.target_time, request.advance_seconds,
                lambda: coordinator.prewarm(tasks[0][0]), stop_event, config.clock_samples,
                config.resync_lead_seconds, config.prewarm_lead_seconds):
                return None
        result = DualUserRunner(config, client_factory=lambda _key: ReservationClient(config, logger=logger.info)).run(
            tasks, stop_event, lambda key, attempt, response: logger.info("%s %s", key, result_line(attempt, response)),
            lambda key, previous, nxt: logger.warning("%s 座位 %s 冲突，顺延至 %s", key, previous, nxt))
        for key, summary in result.summaries.items():
            logger.info("%s 请求 %d 次；成功 %d；最终座位 %s；停止原因 %s", key, summary.attempts,
                        summary.successes, summary.final_device_id, summary.stop_reason)
        return result
    except KeyboardInterrupt:
        stop_event.set()
        logger.warning("已请求停止双用户任务。")
    finally:
        coordinator.close()


def dual_menu(config: AppConfig, logger: logging.Logger):
    if len(config.users) < 2:
        raise ValueError("请先添加至少两个账号")
    first = choose_user(config, "用户 A")
    second = choose_user(config, "用户 B")
    if first == second:
        raise ValueError("双人协同必须选择两个不同账号")
    timed = ask("定时执行？(y/n) [n]: ", "n").lower() == "y"
    begin, end, target = default_times()
    old = config.current_user
    try:
        config.current_user = first
        request = reservation_parameters(config, begin, end, target if timed else None)
        user = config.users[second]
        raw_device = ask(f"用户 B 主选座位 [{user.device_id}]: ", str(user.device_id))
        backups = parse_backups(ask("用户 B 备选队列: ", ",".join(map(str, user.backup_device_ids))))
        other = replace(request, user_key=second, device_id=int(raw_device), backup_device_ids=backups)
        if ask("确认按上述参数发送两个账号的预约？(y/n) [n]: ", "n").lower() == "y":
            execute_dual(config, [(config.users[first], request), (user, other)], logger, timed)
    finally:
        config.current_user = old


def reservations_menu(config: AppConfig, logger: logging.Logger):
    user = config.users[config.current_user]
    user.validate_credentials(require_device=False, require_student_id=False)
    today = datetime.now().date()
    begin = ask("查询开始日期: ", today.isoformat())
    end = ask("查询结束日期: ", today.fromordinal(today.toordinal() + 7).isoformat())
    client = ReservationClient(config, logger=logger.info)
    try:
        reservations = client.fetch_my_reservations(user, begin, end)
        for index, item in enumerate(reservations, 1):
            print(safe_text(config, f"{index}. {item.get('devName')} · {item.get('resvBeginTime')} ~ {item.get('resvEndTime')} · 状态 {item.get('resvStatus')} · UUID {item.get('uuid')}"))
        print(safe_text(config, "违约 / 信用：" + json.dumps(client.fetch_punish_info(user), ensure_ascii=False)))
        choice = ask("操作：1 取消预约  2 提前结束  回车返回: ")
        if choice not in ("1", "2"):
            return
        index = int(ask("预约序号: ", "0")) - 1
        if not 0 <= index < len(reservations):
            raise ValueError("预约序号无效")
        reservation_id = reservations[index].get("uuid")
        if not reservation_id:
            raise ValueError("预约缺少 UUID，无法操作")
        if ask("确认修改该预约的服务器记录？(y/n) [n]: ", "n").lower() != "y":
            return
        result = client.cancel_reservation(user, reservation_id) if choice == "1" else client.end_reservation_ahead(user, reservation_id)
        logger.info(result.message)
    finally:
        client.close()


def main() -> None:
    store = ConfigStore(CONFIG_PATH)
    config = load_config(store)
    logger = setup_logger(lambda: [value for user in config.users.values()
                                  for value in (user.token, user.cookie, str(user.student_id))])
    while True:
        print(safe_text(config, f"\n北京工商大学图书馆预约系统 v2.0 | 当前账号 {config.users[config.current_user].name}"))
        print("1 用户管理（切换/新增/删除/配置/粘贴导入/自动识别）")
        print("2 连接体检与服务器校时    3 选座中心与收藏夹")
        print("4 立即发送预约            5 定时预约")
        print("6 双人协同预约            7 我的预约与违约记录")
        print("8 导出脱敏诊断（含只读网站探测）    0 退出")
        choice = ask("请选择: ", "0")
        try:
            if choice == "0":
                return
            if choice == "1":
                user_menu(config, store, logger)
            elif choice == "2":
                health_check(config, store, logger)
            elif choice == "3":
                seat_center(config, store, logger)
            elif choice in ("4", "5"):
                begin, end, target = default_times()
                timed = choice == "5"
                request = reservation_parameters(config, begin, end, target if timed else None)
                if ask("确认发送预约？(y/n) [n]: ", "n").lower() == "y":
                    execute_reservation(config, request, logger, timed)
            elif choice == "6":
                dual_menu(config, logger)
            elif choice == "7":
                reservations_menu(config, logger)
            elif choice == "8":
                logger.info("脱敏诊断已导出：%s", export_diagnostic_report(config, LOG_DIR, live_probe=True))
            else:
                print("无效选择")
        except (ValueError, KeyError, OSError, requests.RequestException) as exc:
            logger.error(safe_text(config, str(exc)))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已退出。")
        sys.exit(130)


