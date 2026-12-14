from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any

import httpx

from .abstract_clients import AbstractPepeunitRestClient
from .file_manager import FileManager
from .io_topics import IOTopic, IOTopics

if TYPE_CHECKING:
    from .settings import Settings


class PepeunitRestClient(AbstractPepeunitRestClient):
    def __init__(self, settings: 'Settings', *, max_config_bytes: int = 8 * 1024 * 1024):
        super().__init__(settings)
        self._httpx_client = httpx
        self._max_config_bytes = max_config_bytes

    @staticmethod
    def _check_asset_url(url: httpx.URL) -> None:
        if url.scheme not in ('http', 'https') or not url.host or url.username or url.password:
            raise ValueError("Firmware asset URL must be an HTTP(S) URL without credentials")

    @staticmethod
    def _origin(url: httpx.URL) -> tuple:
        return url.scheme, url.host, url.port

    def _request_parameters(
        self, path: str, *, unit: bool = False, accept: str | None = None,
    ) -> tuple[str, dict[str, str]]:
        with self.settings._configuration_lock:
            base = self._get_base_url()
            headers = self._get_auth_headers()
            if unit:
                base = f"{base}/units/{self.settings.unit_uuid}"
            if accept is not None:
                headers['accept'] = accept
            return base + path, headers

    def download_update(self, file_path: str, *, asset_url: str) -> None:
        url = httpx.URL(asset_url)
        with self.settings._configuration_lock:
            api = httpx.URL(self._get_base_url())
            headers = {"accept": "application/octet-stream"}
            if self._origin(url) == self._origin(api):
                headers["authorization"] = f"Bearer {self.settings.PU_AUTH_TOKEN}"
        destination = Path(file_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        pending = None
        try:
            for _ in range(11):
                self._check_asset_url(url)
                with self._httpx_client.stream(
                    "GET", url, headers=headers, follow_redirects=False, timeout=30.0,
                ) as response:
                    if response.has_redirect_location:
                        url = url.join(response.headers['location'])
                        if self._origin(url) != self._origin(api):
                            headers.pop('authorization', None)
                        continue
                    response.raise_for_status()
                    with NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
                        pending = Path(temporary.name)
                        for chunk in response.iter_bytes():
                            temporary.write(chunk)
                pending.replace(destination)
                return
            raise ValueError("Too many firmware asset redirects")
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)

    def download_env(self, file_path: str) -> None:
        url, headers = self._request_parameters('/env', unit=True, accept='text/plain')
        content = self._read_configuration(url, headers)
        FileManager.parse_env(content.decode("utf-8"))
        destination = Path(file_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temp_path = None
        try:
            with NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
                temp_path = Path(temporary.name)
                temporary.write(content)
            temp_path.replace(destination)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
    
    def get_io_topics(self) -> IOTopics:
        url, headers = self._request_parameters('/topics', unit=True, accept='application/yaml')
        return IOTopics.from_yaml(self._read_configuration(url, headers))

    def _read_configuration(self, url: str, headers: dict[str, str]) -> bytes:
        content = bytearray()
        with self._httpx_client.stream('GET', url, headers=headers, timeout=10.0) as response:
            response.raise_for_status()
            for chunk in response.iter_bytes():
                if len(content) + len(chunk) > self._max_config_bytes:
                    raise ValueError("The Unit configuration exceeds the size limit")
                content.extend(chunk)
        return bytes(content)

    def get_env_max_size(self) -> int:
        url, headers = self._request_parameters('/env/max-size', unit=True)
        response = self._httpx_client.get(url, headers=headers)
        response.raise_for_status()
        size = response.json()['max_chars']
        if type(size) is not int or size < 0:
            raise ValueError("Expected a nonnegative max_chars value")
        return size

    def get_selected_firmware(self) -> dict[str, str]:
        url, headers = self._request_parameters('/firmware', unit=True)
        response = self._httpx_client.get(url, headers=headers)
        response.raise_for_status()
        return response.json()

    def set_state_storage(self, state: str) -> None:
        url, headers = self._request_parameters('/storage', unit=True)

        response = self._httpx_client.put(url, headers=headers, json={"state": state})
        response.raise_for_status()
    
    def get_state_storage(self) -> str:
        url, headers = self._request_parameters('/storage', unit=True)
        
        response = self._httpx_client.get(url, headers=headers)
        response.raise_for_status()
        
        state = response.json()
        if not isinstance(state, str):
            raise TypeError("Expected a JSON string from Pepeunit Unit Storage")
        return state
    
    def get_input_by_output(self, topic: str, limit: int = 100, offset: int = 0) -> dict[str, Any]:
        output_uuid = IOTopic.uuid_from_topic(topic)
        url, headers = self._request_parameters('/unit-io')
        
        params = [
            ('order_by_create_date', 'desc'),
            ('output_uuid', output_uuid),
            ('limit', str(limit)),
            ('offset', str(offset)),
        ]
        
        response = self._httpx_client.get(url, headers=headers, params=params)
        response.raise_for_status()
        
        return response.json()
    
    def get_units_by_ios(self, unit_io_uuids: list[str], limit: int = 100, offset: int = 0) -> dict[str, Any]:
        if not unit_io_uuids:
            return {'count': 0, 'units': []}
        
        url, headers = self._request_parameters('/units')
        
        params = [
            ('is_include_output_unit_ios', 'true'),
            ('order_by_unit_name', 'asc'),
            ('order_by_create_date', 'desc'),
            ('order_by_last_update', 'desc'),
            ('limit', str(limit)),
            ('offset', str(offset)),
        ]
        
        for uuid in unit_io_uuids:
            params.append(('unit_io_uuids', uuid))
        
        response = self._httpx_client.get(url, headers=headers, params=params)
        response.raise_for_status()
        
        return response.json()
