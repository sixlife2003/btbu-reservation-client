from __future__ import annotations
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, Optional
from urllib.parse import urljoin, urlsplit
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from .models import AppConfig, UserConfig, ReservationRequest, RESERVE_PATH
from .protocol import (ConnectionReport, ReservationResult, ResponseKind, classify_response,
                       _response_data, _numeric_code, _message_from_data, AUTH_WORDS)
from .security import redact_sensitive

class ReservationClient:
    """HTTP client with connection reuse and no automatic POST replay."""

    def __init__(
        self,
        config: AppConfig,
        session: Optional[requests.Session] = None,
        logger: Optional[Callable[[str], None]] = None,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.config = config
        self.session = session or self._build_session()
        sink = logger or (lambda _message: None)
        self.logger = lambda message: sink(self._redact(message))
        self.monotonic = monotonic

    @staticmethod
    def _build_session() -> requests.Session:
        session = requests.Session()
        safe_retry = Retry(
            total=2,
            connect=2,
            read=1,
            status=2,
            backoff_factor=0.2,
            status_forcelist=(500, 502, 503, 504),
            allowed_methods=frozenset({"GET", "HEAD"}),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(
            pool_connections=4,
            pool_maxsize=4,
            max_retries=safe_retry,
            pool_block=True,
        )
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session

    @property
    def timeout(self) -> tuple[float, float]:
        return (self.config.connect_timeout, self.config.read_timeout)

    def _url(self, path: str) -> str:
        return urljoin(f"{self.config.base_url.rstrip('/')}/", path.lstrip("/"))

    @staticmethod
    def _payload(user: UserConfig, request: ReservationRequest) -> Dict[str, Any]:
        return {
            "sysKind": 8,
            "memberKind": 1,
            "testName": "",
            "captcha": "",
            "resvProperty": 0,
            "memo": "",
            "appAccNo": user.student_id,
            "resvMember": [user.student_id],
            "resvBeginTime": request.begin_time,
            "resvEndTime": request.end_time,
            "resvDev": [request.device_id],
        }

    def test_connection(self, user: UserConfig) -> ConnectionReport:
        user.validate_credentials(require_device=False, require_student_id=False)
        started = self.monotonic()
        try:
            response = self.session.get(
                self._url("/ic-web/auth/userInfo"),
                headers=user.request_headers(self.config.base_url),
                timeout=self.timeout,
            )
            if response.status_code == 404:
                response = self.session.get(self._url("/ic-web/user/current"),
                    headers=user.request_headers(self.config.base_url), timeout=self.timeout)
            elapsed = (self.monotonic() - started) * 1000
            if response.status_code == 200:
                data = _response_data(response)
                code, msg = _numeric_code(data), _message_from_data(data)
                msg = self._redact(msg, user)
                if code in (300, -2, 401, 403) or any(word in msg.lower() for word in AUTH_WORDS):
                    return ConnectionReport(False, msg or "认证失效，请更新 Token/Cookie", elapsed)
                raw_code = data.get("code") if isinstance(data, Mapping) else None
                if code not in (0, 200, None) or code is None and raw_code is not None:
                    return ConnectionReport(False, msg or f"认证失败（code={code}）", elapsed)
                details = data.get("data", {}) if isinstance(data, Mapping) else {}
                details = details if isinstance(details, Mapping) else {}
                try:
                    student_id = int(details["accNo"])
                except (ValueError, TypeError, KeyError):
                    student_id = None
                name = str(details.get("trueName") or details.get("logonName") or "")
                return ConnectionReport(True, "连接成功，凭据可用", elapsed, student_id, name)
            if response.status_code in (401, 403):
                return ConnectionReport(False, "认证失效，请更新 Token/Cookie", elapsed)
            return ConnectionReport(False, f"连接失败：HTTP {response.status_code}", elapsed)
        except requests.RequestException as exc:
            elapsed = (self.monotonic() - started) * 1000
            return ConnectionReport(False, self._redact(f"网络异常：{exc}", user), elapsed)

    def prewarm(self, user: UserConfig) -> None:
        try:
            self.session.get(
                self._url("/ic-web/seatMenu"),
                headers=user.request_headers(self.config.base_url),
                timeout=(min(1.2, self.config.connect_timeout), min(1.5, self.config.read_timeout)),
            )
            self.logger("连接预热完成")
        except requests.RequestException:
            self.logger("连接预热未完成，将直接尝试预约")

    def send_once(
        self, user: UserConfig, request: ReservationRequest, attempt: int,
        device_id: Optional[int] = None,
    ) -> ReservationResult:
        started = self.monotonic()
        try:
            payload = self._payload(user, request)
            payload["resvDev"] = [device_id if device_id is not None else request.device_id]
            response = self.session.post(
                self._url(RESERVE_PATH),
                json=payload,
                headers=user.request_headers(self.config.base_url),
                timeout=self.timeout,
            )
            elapsed = (self.monotonic() - started) * 1000
            return self._safe_result(classify_response(response, elapsed), user)
        except requests.Timeout:
            elapsed = (self.monotonic() - started) * 1000
            return ReservationResult(
                ResponseKind.RETRYABLE,
                0,
                "请求超时，结果未确认；将按受控策略重试",
                elapsed,
            )
        except requests.RequestException as exc:
            elapsed = (self.monotonic() - started) * 1000
            return ReservationResult(
                ResponseKind.RETRYABLE,
                0,
                self._redact(f"网络异常：{exc}", user),
                elapsed,
            )

    def close(self) -> None:
        self.session.close()

    def _redact(self, message: str, user: Optional[UserConfig] = None) -> str:
        users = list(self.config.users.values()) + ([user] if user else [])
        return redact_sensitive(message, [item for account in users
                                         for item in (account.token, account.cookie, str(account.student_id))])

    def _safe_result(self, result: ReservationResult, user: Optional[UserConfig] = None) -> ReservationResult:
        from dataclasses import replace
        return replace(result, message=self._redact(result.message, user))

    def _get_data(self, path: str, user: Optional[UserConfig] = None, params=None):
        response = self.session.get(self._url(path), params=params,
            headers=user.request_headers(self.config.base_url) if user else {"lan": "1"},
            timeout=self.timeout)
        result = classify_response(response, 0)
        if result.kind is ResponseKind.AUTH_ERROR:
            raise PermissionError(self._redact(result.message, user))
        if response.status_code != 200 or _numeric_code(result.data) not in (0, 200):
            raise ValueError(self._redact(result.message, user))
        return result.data.get("data")

    def fetch_seat_menu(self) -> List[Dict[str, Any]]:
        data = self._get_data("/ic-web/seatMenu")
        def normalize(node):
            return {"id": node.get("id", 0), "name": node.get("name", ""),
                    "totalCount": node.get("totalCount", 0), "remainCount": node.get("remainCount", 0),
                    "children": [normalize(child) for child in node.get("children", []) or []]}
        return [normalize(node) for node in data or []]

    def fetch_room_seats(self, user: UserConfig, room_id: int, date_str: str,
                         begin_clock: str = "", end_clock: str = "") -> List[Dict[str, Any]]:
        data = self._get_data("/ic-web/reserve", user,
            {"roomIds": str(room_id), "resvDates": date_str.replace("-", ""), "sysKind": "8"})
        def seconds(value):
            if isinstance(value, (int, float)):
                return datetime.fromtimestamp(value / 1000 if value > 1e11 else value).strftime("%H:%M:%S")
            value = str(value).split("T")[-1].split(" ")[-1][:8]
            return value + ":00" if len(value) == 5 else value
        seats = []
        for seat in data or []:
            info = seat.get("resvInfo") or []
            available = not info and not seat.get("resvStatus")
            if begin_clock and end_clock:
                begin, end = seconds(begin_clock), seconds(end_clock)
                available = True
                for reservation in info:
                    start = reservation.get("resvBeginTime", reservation.get("beginTime", reservation.get("startTime")))
                    finish = reservation.get("resvEndTime", reservation.get("endTime"))
                    if start is None or finish is None or seconds(start) < end and seconds(finish) > begin:
                        available = False
                open_start, open_end = seat.get("openStart"), seat.get("openEnd")
                if open_start and begin < seconds(open_start) or open_end and end > seconds(open_end):
                    available = False
            seats.append({"dev_id": seat.get("devId"), "dev_name": seat.get("devName", ""),
                "room_name": seat.get("roomName") or seat.get("labName", ""),
                "open_start": seat.get("openStart"), "open_end": seat.get("openEnd"),
                "resv_status": seat.get("resvStatus"), "resv_info": info,
                "coordinate": seat.get("coordinate"),
                "available_for_window": available})
        return seats

    def fetch_room_floorplan(self, user: UserConfig, room_id: int) -> bytes:
        data = self._get_data("/ic-web/sysInfo", user,
                              {"sysType": 2, "sysValue": room_id, "sysKind": 16})
        content = data.get("content") if isinstance(data, Mapping) else None
        if not isinstance(content, str) or not content.strip():
            raise ValueError("官网暂未提供该阅览室的平面图")
        path = urlsplit(content.strip())
        if path.scheme or path.netloc or "\\" in path.path:
            raise ValueError("官网平面图地址无效")
        asset = urljoin(self._url("/ic-web/"), content.strip().lstrip("/"))
        if not urlsplit(asset).path.startswith(urlsplit(self._url("/ic-web/")).path):
            raise ValueError("官网平面图地址无效")
        with self.session.get(asset, headers=user.request_headers(self.config.base_url),
                              timeout=self.timeout, stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                raise ValueError("官网平面图下载失败")
            image = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                image.extend(chunk)
                if len(image) > 12 * 1024 * 1024:
                    raise ValueError("官网平面图超过大小限制")
            return bytes(image)

    def fetch_my_reservations(self, user: UserConfig, begin_date: str, end_date: str) -> List[Dict[str, Any]]:
        data = self._get_data("/ic-web/reserve/resvInfo", user, {"beginDate": begin_date,
            "endDate": end_date, "needStatus": 6, "page": 1, "pageNum": 20,
            "orderKey": "gmt_create", "orderModel": "desc"})
        if isinstance(data, Mapping):
            return data.get("records", data.get("list", []))
        return data or []

    def fetch_punish_info(self, user: UserConfig) -> Dict[str, Any]:
        return self._get_data("/ic-web/reserve/punishInfo", user) or {}

    def _reservation_action(self, user: UserConfig, uuid: str, path: str) -> ReservationResult:
        started = self.monotonic()
        try:
            response = self.session.post(self._url(path), params={"uuid": uuid},
                headers=user.request_headers(self.config.base_url), timeout=self.timeout)
            return self._safe_result(classify_response(response, (self.monotonic() - started) * 1000), user)
        except requests.RequestException:
            return ReservationResult(ResponseKind.RETRYABLE, 0, "网络异常，操作结果未确认",
                                     (self.monotonic() - started) * 1000)

    def cancel_reservation(self, user: UserConfig, uuid: str) -> ReservationResult:
        return self._reservation_action(user, uuid, "/ic-web/reserve/delete")

    def end_reservation_ahead(self, user: UserConfig, uuid: str) -> ReservationResult:
        return self._reservation_action(user, uuid, "/ic-web/reserve/endAhaed")


