"""Atomic JSON configuration with transparent legacy credential migration."""
import json
import os
from pathlib import Path
from typing import Mapping
from .models import AppConfig
from .security import is_dpapi_available, protect_secret, unprotect_secret


class ConfigStore:
    def __init__(self, path: Path):
        self.path = Path(path)

    def load(self) -> AppConfig:
        if not self.path.exists():
            return AppConfig()
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError("配置文件读取失败") from exc
        if not isinstance(value, Mapping):
            raise ValueError("配置文件顶层必须是 JSON 对象")
        for user in (value.get("users") or {}).values():
            if isinstance(user, dict):
                for field in ("token", "cookie"):
                    user[field] = unprotect_secret(str(user.get(field, "")))
        return AppConfig.from_dict(value)

    def save(self, config: AppConfig) -> None:
        value = config.to_dict()
        if config.encrypt_credentials and is_dpapi_available():
            for user in value["users"].values():
                for field in ("token", "cookie"):
                    user[field] = protect_secret(user[field])
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        try:
            with temporary.open("w", encoding="utf-8", newline="\n") as handle:
                try:
                    os.chmod(temporary, 0o600)
                except OSError:
                    pass
                json.dump(value, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        finally:
            if temporary.exists():
                temporary.unlink()
