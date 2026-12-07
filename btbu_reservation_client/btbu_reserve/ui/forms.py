"""Pure form parsing shared by desktop and CLI."""
import re
from pathlib import Path
from typing import Mapping
from ..models import ReservationRequest, validate_request

APP_DIR = Path(__file__).resolve().parents[2]
CONFIG_PATH = APP_DIR / "reservation_config.json"
LOG_DIR = APP_DIR / "reservation_logs"


def parse_backup_device_ids(value: str) -> tuple[int, ...]:
    values = []
    for token in re.split(r"[,，;；\s]+", value.strip()):
        if not token:
            continue
        if not token.isdecimal() or int(token) <= 0:
            raise ValueError("备用座位号必须是正整数")
        values.append(int(token))
    return tuple(dict.fromkeys(values))


def build_request_from_values(user_key: str, values: Mapping[str, str]) -> ReservationRequest:
    raw_device = values.get("device_id", "").strip()
    if not raw_device.isdecimal() or int(raw_device) <= 0:
        raise ValueError("座位号必须是正整数")
    try:
        advance = float(values.get("advance_seconds", "1.5"))
        duration = float(values.get("duration_seconds", "6.0"))
    except ValueError as exc:
        raise ValueError("提前秒数和持续秒数必须是数字") from exc
    request = ReservationRequest(user_key, int(raw_device),
        f"{values.get('date', '').strip()} {values.get('begin_clock', '').strip()}",
        f"{values.get('date', '').strip()} {values.get('end_clock', '').strip()}",
        values.get("target_time", "").strip() or None, advance, duration,
        values.get("mode", "standard").strip(), parse_backup_device_ids(values.get("backup_device_ids", "")))
    validate_request(request)
    return request
