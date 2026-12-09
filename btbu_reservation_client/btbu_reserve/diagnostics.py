"""Redacted local diagnostics; optional probes never mutate reservations."""
import json
import logging
import platform
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional
import requests
from . import __version__
from .models import AppConfig
from .security import mask_secret, redact_sensitive, is_dpapi_available
from .client import ReservationClient


class _RedactingFormatter(logging.Formatter):
    def __init__(self, provider):
        super().__init__("%(asctime)s %(levelname)s %(message)s")
        self.provider = provider

    def format(self, record):
        return redact_sensitive(super().format(record), self.provider())


def create_file_logger(log_dir: Path, name: str,
                       secrets_provider: Optional[Callable[[], Iterable[str]]] = None) -> logging.Logger:
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(f"{name}.{log_dir.resolve()}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    provider = secrets_provider or (lambda: ())
    if not logger.handlers:
        path = log_dir / f"reservation_{datetime.now():%Y%m%d_%H%M%S}.log"
        logger.addHandler(logging.FileHandler(path, encoding="utf-8"))
    for handler in logger.handlers:
        handler.setFormatter(_RedactingFormatter(provider))
    return logger


def export_diagnostic_report(config: AppConfig, output_dir: Path,
        recent_logs: Iterable[str] = (), live_probe: bool = False,
        client: Optional[ReservationClient] = None) -> Path:
    secrets = [item for user in config.users.values()
               for item in (user.token, user.cookie, str(user.student_id) if user.student_id else "")]
    report = {"app_version": __version__, "platform": platform.platform(),
        "base_url": config.base_url, "dpapi_available": is_dpapi_available(),
        "encrypt_credentials": config.encrypt_credentials,
        "users": {key: {"name": user.name, "token": mask_secret(user.token),
                          "cookie": mask_secret(user.cookie), "student_id": "***",
                          "device_id": user.device_id} for key, user in config.users.items()},
        "recent_logs": list(recent_logs)}
    if live_probe:
        # A fresh, unauthenticated session prevents accidental credential replay.
        session = requests.Session()
        try:
            probes = []
            for method, path in (("HEAD", "/"), ("GET", "/ic-web/seatMenu")):
                started = time.monotonic()
                try:
                    response = session.request(method, config.base_url.rstrip("/") + path,
                        headers={"lan": "1"} if path.startswith("/ic-web/") else {},
                        timeout=(config.connect_timeout, config.read_timeout), allow_redirects=False)
                    probe = {"method": method, "path": path, "status": response.status_code}
                except requests.RequestException:
                    probe = {"method": method, "path": path, "error": "网络请求失败"}
                probe["elapsed_ms"] = (time.monotonic() - started) * 1000
                probes.append(probe)
            report["live_probe"] = probes
        finally:
            session.close()
    def redact(value):
        if isinstance(value, str):
            return redact_sensitive(value, secrets)
        if isinstance(value, list):
            return [redact(item) for item in value]
        if isinstance(value, dict):
            return {redact(str(key)): redact(item) for key, item in value.items()}
        return value
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f"diagnostic_{datetime.now():%Y%m%d_%H%M%S}.json"
    path.write_text(json.dumps(redact(report), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path
