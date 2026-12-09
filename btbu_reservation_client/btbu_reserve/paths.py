"""Keep user data outside a bundled application's temporary files."""
import os
import sys
from pathlib import Path


APP_DIR = Path(__file__).resolve().parents[1]
CONFIG_FILENAME = "reservation_config.json"
LOG_DIRECTORY = "reservation_logs"
CONFIG_PATH = APP_DIR / CONFIG_FILENAME
LOG_DIR = APP_DIR / LOG_DIRECTORY


def desktop_data_dir() -> Path:
    if not getattr(sys, "frozen", False):
        return APP_DIR
    local_app_data = os.environ.get("LOCALAPPDATA")
    base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
    return base / "BTBUReservationClient"
