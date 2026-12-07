"""BTBU response envelope classification; authentication always wins."""
from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping, Optional
from email.utils import parsedate_to_datetime
import time
import requests

AUTH_WORDS = ("未登录", "重新登录", "请先登录", "token", "登录", "认证", "身份失效", "会话失效", "expired")
RETRY_WORDS = ("未到预约时间", "请在", "后开始预约", "尚未开放", "未开放", "未到开放", "不在预约时间", "正在被预约", "系统繁忙", "稍后", "请重试", "系统异常", "服务异常")
SEAT_WORDS = ("该座位已被预约", "座位已被预约", "设备已被预约", "已被他人预约", "座位已被占用", "该时间段已被预约", "当前时间段已被预约", "设备不可用", "暂停预约")
ACCOUNT_WORDS = ("您已有", "您在", "不能重复预约", "违约", "黑名单", "已有预约")


class ResponseKind(Enum):
    SUCCESS = "success"
    RETRYABLE = "retryable"
    RATE_LIMITED = "rate_limited"
    AUTH_ERROR = "auth_error"
    TERMINAL_FAILURE = "terminal_failure"


@dataclass(frozen=True)
class ReservationResult:
    kind: ResponseKind
    status_code: int
    message: str
    elapsed_ms: float
    data: Any = None
    retry_after: Optional[float] = None
    seat_conflict: bool = False

    @property
    def success(self) -> bool:
        return self.kind is ResponseKind.SUCCESS


@dataclass(frozen=True)
class ConnectionReport:
    ok: bool
    message: str
    elapsed_ms: float
    detected_student_id: Optional[int] = None
    detected_name: str = ""


def _message_from_data(data: Any) -> str:
    if isinstance(data, Mapping):
        return str(next((data[key] for key in ("message", "msg", "error", "errorMessage") if data.get(key)), ""))
    return ""


def _numeric_code(data: Any) -> Optional[int]:
    try:
        return int(data.get("code")) if isinstance(data, Mapping) else None
    except (ValueError, TypeError):
        return None


def _retry_after(headers: Mapping[str, Any]) -> Optional[float]:
    raw = headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except (ValueError, TypeError):
        try:
            return max(0.0, parsedate_to_datetime(raw).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            return None


def _response_data(response):
    try:
        return response.json()
    except ValueError:
        return {}


def classify_response(response: requests.Response, elapsed_ms: float) -> ReservationResult:
    status = int(response.status_code)
    data = _response_data(response)
    code, message = _numeric_code(data), _message_from_data(data)
    lowered = message.lower()
    if status in (401, 403) or code in (300, -2, 401, 403) or any(word in lowered for word in AUTH_WORDS):
        kind, display = ResponseKind.AUTH_ERROR, message or "认证失效，请更新 Token/Cookie"
    elif status == 429 or code == 429 or any(word in lowered for word in ("限流", "频繁", "too many", "rate limit")):
        kind, display = ResponseKind.RATE_LIMITED, message or "服务器限流，已自动降速"
    elif status == 200 and (code in (0, 200) or isinstance(data, Mapping) and data.get("success") is True) and not any(word in message for word in ("失败", "错误", "未登录", "异常")):
        kind, display = ResponseKind.SUCCESS, message or "预约成功"
    elif status in (408, 425) or 500 <= status <= 599 or status == 200 and any(word in message for word in RETRY_WORDS):
        kind, display = ResponseKind.RETRYABLE, message or f"服务器暂时不可用（HTTP {status}）"
    else:
        kind, display = ResponseKind.TERMINAL_FAILURE, message or f"服务器返回失败（HTTP {status}）"
    conflict = (kind is ResponseKind.TERMINAL_FAILURE and any(word in message for word in SEAT_WORDS)
                and not any(word in message for word in ACCOUNT_WORDS))
    return ReservationResult(kind, status, display, float(elapsed_ms), data,
                             _retry_after(getattr(response, "headers", {})), conflict)
