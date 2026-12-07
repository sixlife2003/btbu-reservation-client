"""Public BTBU reservation v2 API (Python 3.9+)."""
__version__ = "2.0.0"

from .security import mask_secret, is_dpapi_available, protect_secret, unprotect_secret, redact_sensitive
from .models import (DEFAULT_BASE_URL, RESERVE_PATH, DATETIME_FORMAT, DEFAULT_PROFILES,
                     SendProfile, FavoriteSeat, UserConfig, AppConfig, ReservationRequest,
                     default_users, parse_local_datetime, validate_request, default_times)
from .config import ConfigStore
from .parser import ParsedCredentials, parse_credential_text
from .protocol import ResponseKind, ReservationResult, ConnectionReport, classify_response
from .clock import ClockSample, parse_http_date, calculate_offset, ServerClock
from .client import ReservationClient
from .runner import RunSummary, ReservationRunner, DualUserResult, DualUserRunner
from .diagnostics import create_file_logger, export_diagnostic_report

__all__ = ["__version__", "mask_secret", "is_dpapi_available", "protect_secret", "unprotect_secret",
    "redact_sensitive", "DEFAULT_BASE_URL", "RESERVE_PATH", "DATETIME_FORMAT", "DEFAULT_PROFILES",
    "SendProfile", "FavoriteSeat", "UserConfig", "AppConfig", "ReservationRequest", "default_users",
    "parse_local_datetime", "validate_request", "default_times", "ConfigStore", "ParsedCredentials",
    "parse_credential_text", "ResponseKind", "ReservationResult", "ConnectionReport", "classify_response",
    "ClockSample", "parse_http_date", "calculate_offset", "ServerClock", "ReservationClient",
    "RunSummary", "ReservationRunner", "DualUserResult", "DualUserRunner", "create_file_logger",
    "export_diagnostic_report"]
