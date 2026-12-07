from __future__ import annotations
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional
from .security import mask_secret

DEFAULT_BASE_URL = "http://libreservation.btbu.edu.cn"
RESERVE_PATH = "/ic-web/reserve"
DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"


@dataclass(frozen=True)
class SendProfile:
    """A bounded request profile; names preserve compatibility with the old CLI."""

    interval_seconds: float
    max_attempts: int


DEFAULT_PROFILES: Dict[str, SendProfile] = {
    "standard": SendProfile(interval_seconds=0.50, max_attempts=20),
    "fast": SendProfile(interval_seconds=0.25, max_attempts=30),
    # Legacy mode name. It is intentionally bounded and single-threaded.
    "ultra": SendProfile(interval_seconds=0.20, max_attempts=40),
}


@dataclass
class UserConfig:
    name: str = "用户1"
    token: str = ""
    cookie: str = ""
    student_id: int = 0
    device_id: int = 0
    backup_device_ids: List[int] = field(default_factory=list)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "UserConfig":
        return cls(
            name=str(value.get("name", "用户")),
            token=str(value.get("token", "")),
            cookie=str(value.get("cookie", "")),
            student_id=int(value.get("student_id", 0) or 0),
            device_id=int(value.get("device_id", 0) or 0),
            backup_device_ids=[int(item) for item in value.get("backup_device_ids", [])],
        )

    def request_headers(self, base_url: str) -> Dict[str, str]:
        cookie = self.cookie.strip()
        if cookie and "=" not in cookie:
            cookie = f"ic-cookie={cookie}"
        return {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip, deflate",
            "Content-Type": "application/json;charset=utf-8",
            "Origin": base_url.rstrip("/"),
            "Referer": f"{base_url.rstrip('/')}/",
            "X-Requested-With": "XMLHttpRequest",
            "Connection": "keep-alive",
            "lan": "1",
            "token": self.token.strip(),
            "Cookie": cookie,
        }

    def validate_credentials(self, require_device: bool = True, require_student_id: bool = True) -> None:
        if not self.token.strip():
            raise ValueError("Token 不能为空")
        if not self.cookie.strip():
            raise ValueError("Cookie 不能为空")
        if require_student_id and self.student_id <= 0:
            raise ValueError("学号必须是正整数")
        if require_device and self.device_id <= 0:
            raise ValueError("默认座位号必须是正整数")


def default_users() -> Dict[str, UserConfig]:
    return {
        "user1": UserConfig(name="用户1"),
        "user2": UserConfig(name="用户2"),
    }


@dataclass
class FavoriteSeat:
    device_id: int
    name: str
    room_id: int = 0
    room_name: str = ""
    campus_name: str = ""

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "FavoriteSeat":
        return cls(int(value.get("device_id", 0)), str(value.get("name", "")),
                   int(value.get("room_id", 0)), str(value.get("room_name", "")),
                   str(value.get("campus_name", "")))

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class AppConfig:
    base_url: str = DEFAULT_BASE_URL
    current_user: str = "user1"
    users: Dict[str, UserConfig] = field(default_factory=default_users)
    connect_timeout: float = 1.5
    read_timeout: float = 2.5
    clock_samples: int = 5
    favorites: List[FavoriteSeat] = field(default_factory=list)
    encrypt_credentials: bool = True
    prewarm_lead_seconds: float = 8.0
    resync_lead_seconds: float = 25.0

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "AppConfig":
        raw_users = value.get("users") or {}
        users = {
            str(key): UserConfig.from_dict(user)
            for key, user in raw_users.items()
            if isinstance(user, Mapping)
        }
        if not users:
            users = default_users()
        current_user = str(value.get("current_user", "user1"))
        if current_user not in users:
            current_user = next(iter(users))
        return cls(
            base_url=str(value.get("base_url", DEFAULT_BASE_URL)).rstrip("/"),
            current_user=current_user,
            users=users,
            connect_timeout=float(value.get("connect_timeout", 1.5)),
            read_timeout=float(value.get("read_timeout", 2.5)),
            clock_samples=max(1, min(9, int(value.get("clock_samples", 5)))),
            favorites=[FavoriteSeat.from_dict(item) for item in value.get("favorites", [])],
            encrypt_credentials=bool(value.get("encrypt_credentials", True)),
            prewarm_lead_seconds=float(value.get("prewarm_lead_seconds", 8.0)),
            resync_lead_seconds=float(value.get("resync_lead_seconds", 25.0)),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "base_url": self.base_url.rstrip("/"),
            "current_user": self.current_user,
            "connect_timeout": self.connect_timeout,
            "read_timeout": self.read_timeout,
            "clock_samples": self.clock_samples,
            "users": {key: asdict(user) for key, user in self.users.items()},
            "favorites": [seat.to_dict() for seat in self.favorites],
            "encrypt_credentials": self.encrypt_credentials,
            "prewarm_lead_seconds": self.prewarm_lead_seconds,
            "resync_lead_seconds": self.resync_lead_seconds,
        }

    def add_user(self, key: str, user: UserConfig) -> None:
        if not key:
            raise ValueError("用户标识不能为空")
        self.users[key] = user
        if self.current_user not in self.users:
            self.current_user = key

    def remove_user(self, key: str) -> None:
        if key not in self.users:
            raise KeyError(key)
        if len(self.users) <= 1:
            raise ValueError("不能删除最后一个用户")
        del self.users[key]
        if self.current_user == key:
            self.current_user = next(iter(self.users))


@dataclass(frozen=True)
class ReservationRequest:
    user_key: str
    device_id: int
    begin_time: str
    end_time: str
    target_time: Optional[str] = None
    advance_seconds: float = 1.5
    duration_seconds: float = 5.0
    mode: str = "standard"
    backup_device_ids: tuple[int, ...] = ()

    def candidate_devices(self) -> List[int]:
        return list(dict.fromkeys([self.device_id, *self.backup_device_ids]))


def parse_local_datetime(value: str) -> datetime:
    try:
        return datetime.strptime(value, DATETIME_FORMAT)
    except ValueError as exc:
        raise ValueError(f"时间格式应为 YYYY-MM-DD HH:MM:SS: {value}") from exc


def validate_request(
    request: ReservationRequest,
    profiles: Mapping[str, SendProfile] = DEFAULT_PROFILES,
) -> None:
    begin = parse_local_datetime(request.begin_time)
    end = parse_local_datetime(request.end_time)
    if end <= begin:
        raise ValueError("结束时间必须晚于开始时间")
    if request.target_time:
        parse_local_datetime(request.target_time)
    if type(request.device_id) is not int or request.device_id <= 0:
        raise ValueError("座位号必须是正整数")
    if any(type(item) is not int or item <= 0 for item in request.backup_device_ids):
        raise ValueError("备用座位号必须是正整数")
    if request.mode not in profiles:
        raise ValueError("发送模式无效")
    if not 0 < float(request.duration_seconds) <= 60:
        raise ValueError("持续时间必须大于 0 且不超过 60 秒")
    if not 0 <= float(request.advance_seconds) <= 60:
        raise ValueError("提前秒数必须在 0 到 60 秒之间")


def default_times(now: Optional[datetime] = None) -> tuple[str, str, str]:
    current = now or datetime.now()
    tomorrow = current.date().fromordinal(current.date().toordinal() + 1)
    return (
        f"{tomorrow.isoformat()} 10:00:00",
        f"{tomorrow.isoformat()} 20:00:00",
        f"{current.date().isoformat()} 23:09:59",
    )
