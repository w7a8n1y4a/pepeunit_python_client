import base64
import json
from pathlib import Path
from threading import RLock
from typing import Any, ClassVar
from uuid import UUID

from .file_manager import FileManager


class Settings:
    DEFAULTS: ClassVar[dict[str, Any]] = {
        "PU_DOMAIN": "",
        "PU_HTTP_TYPE": "https",
        "PU_MQTT_HOST": "",
        "PU_MQTT_PORT": 1883,
        "PU_MQTT_PING_INTERVAL": 20,
        "PU_MQTT_KEEPALIVE": 60,
        "PU_AUTH_TOKEN": "",
        "PU_SECRET_KEY": "",
        "PU_ENCRYPT_KEY": "",
        "PU_STATE_SEND_INTERVAL": 60,
        "PU_MIN_LOG_LEVEL": "Debug",
        "PU_MAX_LOG_LENGTH": 64,
        "PU_TAG_VERSION": "",
    }

    def __init__(self, env_file_path: str) -> None:
        self._env_file = Path(env_file_path)
        self._configuration_lock = RLock()
        self._values: dict[str, Any] = {}
        self.load_from_file()

    def __getattr__(self, name: str) -> Any:
        if name in self._values:
            return self._values[name]
        try:
            return self.DEFAULTS[name]
        except KeyError:
            raise AttributeError(name) from None

    @property
    def unit_uuid(self) -> str:
        return self._unit_uuid(self.PU_AUTH_TOKEN)

    @staticmethod
    def _unit_uuid(token: str) -> str:
        try:
            _, payload, _ = token.split('.')
            payload += '=' * (-len(payload) % 4)
            claims = json.loads(base64.urlsafe_b64decode(payload))
            if not isinstance(claims, dict) or claims.get('type') != 'Unit':
                raise ValueError
            return str(UUID(claims['uuid']))
        except (ValueError, TypeError, KeyError, AttributeError):
            raise ValueError("PU_AUTH_TOKEN must be a Unit JWT with a valid UUID") from None

    @classmethod
    def validate(cls, values: dict[str, Any], *, from_server: bool = False) -> None:
        limits = {
            'PU_DOMAIN': 128, 'PU_MQTT_HOST': 128, 'PU_AUTH_TOKEN': 163,
            'PU_SECRET_KEY': 44, 'PU_ENCRYPT_KEY': 44, 'PU_TAG_VERSION': 1024,
        }
        for name, size in limits.items():
            value = values.get(name, cls.DEFAULTS[name])
            if not isinstance(value, str) or len(value) > size:
                raise ValueError(f"{name} must be a string of at most {size} characters")
        ranges = {
            'PU_MQTT_PORT': (1, 65535), 'PU_MQTT_KEEPALIVE': (1, 600),
            'PU_MQTT_PING_INTERVAL': (1, 600), 'PU_STATE_SEND_INTERVAL': (1, 600),
            'PU_MAX_LOG_LENGTH': (0, 2147483647),
        }
        for name, (minimum, maximum) in ranges.items():
            value = values.get(name, cls.DEFAULTS[name])
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f"{name} must be an integer in {minimum}..{maximum}")
        if values.get('PU_HTTP_TYPE', 'https') not in ('http', 'https'):
            raise ValueError("PU_HTTP_TYPE must be http or https")
        if values.get('PU_MIN_LOG_LEVEL', 'Debug') not in (
            'Debug', 'Info', 'Warning', 'Error', 'Critical',
        ):
            raise ValueError("Invalid PU_MIN_LOG_LEVEL")
        if from_server:
            for name in ('PU_DOMAIN', 'PU_MQTT_HOST', 'PU_AUTH_TOKEN', 'PU_TAG_VERSION'):
                if not values.get(name):
                    raise ValueError(f"Downloaded environment is missing {name}")
        if token := values.get('PU_AUTH_TOKEN'):
            cls._unit_uuid(token)

    def snapshot(self) -> dict[str, Any]:
        return self._values.copy()

    def validate_download(self, values: dict[str, Any]) -> None:
        self.validate(values, from_server=True)
        if self.PU_AUTH_TOKEN and self._unit_uuid(values['PU_AUTH_TOKEN']) != self.unit_uuid:
            raise ValueError("Downloaded environment identifies a different Unit")

    def transport_configuration(self) -> tuple:
        return (
            self.PU_DOMAIN, self.PU_HTTP_TYPE, self.PU_AUTH_TOKEN,
            self.PU_MQTT_HOST, self.PU_MQTT_PORT, self.PU_MQTT_KEEPALIVE,
            self.PU_MQTT_PING_INTERVAL,
        )

    def load_from_file(self) -> None:
        with self._configuration_lock:
            if self._env_file.is_file():
                values = FileManager.read_env(self._env_file)
                self.validate(values)
                self._apply_values(values)

    def prepare_env_update(self, downloaded: Path) -> dict[str, Any]:
        content = downloaded.read_text(encoding="utf-8")
        values = FileManager.parse_env(content)
        self.validate_download(values)
        version_key = "PU_TAG_VERSION"
        try:
            installed_version = FileManager.read_env(self._env_file).get(version_key)
        except (OSError, ValueError):
            installed_version = None
        if not isinstance(installed_version, str):
            installed_version = self.PU_TAG_VERSION

        if values[version_key] != installed_version:
            prefix = f"{version_key}="
            lines = [line for line in content.split("\n") if not line.startswith(prefix)]
            lines.insert(0, prefix + json.dumps(installed_version))
            downloaded.write_text("\n".join(lines), encoding="utf-8")
        values[version_key] = self.PU_TAG_VERSION
        return values

    def apply_env_update(self, downloaded: Path) -> None:
        with self._configuration_lock:
            values = self.prepare_env_update(downloaded)
            downloaded.replace(self._env_file)
            self._apply_values(values)

    def _apply_values(self, values: dict[str, Any]) -> None:
        env_names = self._values.keys() | values.keys()
        self._values = values
        attributes = vars(self)
        for name in env_names & attributes.keys():
            if not name.startswith("_"):
                del attributes[name]
