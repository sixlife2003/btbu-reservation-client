"""Atomic JSON configuration with transparent legacy credential migration."""
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Mapping
from .models import AppConfig
from .security import is_dpapi_available, protect_secret, unprotect_secret


class ConfigStore:
    def __init__(self, path: Path):
        self.path = Path(path)

    def load(self) -> AppConfig:
        return self._load(required=False)

    def _load(self, *, required: bool) -> AppConfig:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            if not required:
                return AppConfig()
            raise ValueError("找不到旧版配置文件，请重新选择。") from exc
        except (OSError, ValueError) as exc:
            raise ValueError("配置文件读取失败") from exc
        if not isinstance(value, Mapping):
            raise ValueError("配置文件顶层必须是 JSON 对象")
        users = value.get("users")
        if users is not None and not isinstance(users, Mapping):
            raise ValueError("配置文件的账号列表格式不正确")
        if required and (not users or any(not isinstance(user, dict) for user in users.values())):
            raise ValueError("配置文件的账号列表格式不正确")
        for user in (users or {}).values():
            if isinstance(user, dict):
                for field in ("token", "cookie"):
                    user[field] = unprotect_secret(str(user.get(field, "")))
        try:
            return AppConfig.from_dict(value)
        except (AttributeError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError("配置文件中的账号、收藏或设置格式不正确") from exc

    def import_legacy(self, source: Path) -> AppConfig:
        source = Path(source)
        if source.resolve() == self.path.resolve() or (self.path.exists() and source.exists() and source.samefile(self.path)):
            raise ValueError("请选择旧版客户端的配置文件。")
        config = ConfigStore(source)._load(required=True)
        if len({seat.device_id for seat in config.favorites}) != len(config.favorites):
            raise ValueError("旧配置含有重复收藏座位，请整理后再导入。")
        config.encrypt_credentials = True
        self.save(config, require_encryption=True)
        return config

    def save(self, config: AppConfig, *, require_encryption: bool = False) -> None:
        value = config.to_dict()
        encrypt = config.encrypt_credentials and is_dpapi_available()
        if require_encryption and not encrypt:
            raise ValueError("Windows DPAPI 当前不可用，无法安全导入旧配置。")
        if encrypt:
            for user in value["users"].values():
                for field in ("token", "cookie"):
                    user[field] = protect_secret(user[field])
                    if require_encryption and user[field] and not user[field].startswith("dpapi:"):
                        raise ValueError("凭据加密失败，旧配置未导入。")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", delete=False,
                                    dir=self.path.parent, prefix=self.path.name + ".", suffix=".tmp") as handle:
                temporary = Path(handle.name)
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
            if temporary is not None:
                temporary.unlink(missing_ok=True)
