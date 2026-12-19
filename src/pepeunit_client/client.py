import json
import os
import ssl
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .abstract_clients import AbstractPepeunitMqttClient, AbstractPepeunitRestClient
from .enums import (
    BackendTopicCommand,
    BackendTopicCommandKey,
    BaseInputTopicType,
    BaseOutputTopicType,
    RestartMode,
)
from .file_manager import FileManager
from .io_topics import IOTopics
from .logger import Logger
from .pepeunit_mqtt_client import PepeunitMqttClient
from .pepeunit_rest_client import PepeunitRestClient
from .settings import Settings
from .system_state import collect_system_state


class PepeunitClient:
    def __init__(
        self,
        env_file_path: str,
        log_file_path: str,
        enable_mqtt: bool = False,
        enable_rest: bool = False,
        mqtt_client: AbstractPepeunitMqttClient | None = None,
        rest_client: AbstractPepeunitRestClient | None = None,
        cycle_speed: float = 0.1,
        restart_mode: RestartMode = RestartMode.RESTART_EXEC,
        ff_console_log_enable: bool = True,
        mqtt_tls: ssl.SSLContext | None = None,
    ):
        self._started_at_ns = time.monotonic_ns()
        self.env_file_path = env_file_path
        self.cycle_speed = cycle_speed
        self.restart_mode = restart_mode

        self.settings = Settings(env_file_path)
        self._configuration_lock = self.settings._configuration_lock
        self.io_topics = IOTopics()
        self.logger = Logger(log_file_path, self.settings, ff_console_log_enable)
        self.mqtt_client: AbstractPepeunitMqttClient | None = None
        self.rest_client: AbstractPepeunitRestClient | None = None
        if enable_mqtt:
            self.mqtt_client = mqtt_client or PepeunitMqttClient(
                self.settings, self.logger, tls=mqtt_tls
            )
            self.mqtt_client.settings = self.settings
        if enable_mqtt or enable_rest:
            self.rest_client = rest_client or PepeunitRestClient(self.settings)
            self.rest_client.settings = self.settings

        self.mqtt_input_handler: Callable | None = None
        self.mqtt_output_handler: Callable | None = None
        self.custom_update_handler: Callable | None = None
        self._env_update_handler: Callable | None = None
        self._reset_handler: Callable | None = None

        self._running = False
        self._installed_tag: str | None = None
        self._last_state_send: float | None = None
        if self.mqtt_client is not None:
            self.mqtt_client.set_input_handler(self._dispatch_mqtt_input)
            self.mqtt_client.set_reconnect_handler(self._refresh_after_reconnect)
            self.logger.publish_log = self._publish_log_batch

    def get_system_state(self) -> dict[str, Any]:
        return collect_system_state(
            self.settings.PU_TAG_VERSION, Path(self.env_file_path), self._started_at_ns
        )

    def connect(self) -> None:
        if not self.mqtt_client:
            raise RuntimeError("MQTT client is not available")
        self.refresh_io_topics()
        self.mqtt_client.connect()

    def disconnect(self) -> None:
        if self.mqtt_client is not None:
            self.mqtt_client.disconnect()

    def set_mqtt_input_handler(self, handler: Callable) -> None:
        if not self.mqtt_client:
            raise RuntimeError("MQTT client is not available")
        self.mqtt_input_handler = handler

    def _dispatch_mqtt_input(self, msg) -> None:
        with self._configuration_lock:
            name = self.io_topics.input_name(msg.topic)
            if name is None:
                return
            self.logger.debug(f"input {name} ({len(msg.payload)} bytes)", component="mqtt")
            self._base_mqtt_input_func(msg)
            if self.mqtt_input_handler:
                self.mqtt_input_handler(self, msg)

    def _base_mqtt_input_func(self, msg) -> None:
        try:
            topic = BaseInputTopicType(self.io_topics.input_name(msg.topic))
        except ValueError:
            return

        command = BackendTopicCommand[topic.name]
        try:
            payload = json.loads(msg.payload)
            if not isinstance(payload, dict):
                raise TypeError("Expected a JSON object for a base MQTT command")

            if payload.get(BackendTopicCommandKey.COMMAND) != command.value:
                raise ValueError(
                    f"Expected command {command.value!r} on {topic.value}"
                )

            allowed_fields = {BackendTopicCommandKey.COMMAND}
            if command is BackendTopicCommand.UPDATE:
                allowed_fields.update({
                    BackendTopicCommandKey.TAG_VERSION,
                    BackendTopicCommandKey.ASSET_URL,
                    BackendTopicCommandKey.ASSET_NAME,
                })
            if unexpected_fields := payload.keys() - allowed_fields:
                fields = ", ".join(sorted(unexpected_fields))
                raise ValueError(f"Unexpected fields for {command.value}: {fields}")

            self.logger.info(f"{command.value} started", component="mqtt")
            if command is BackendTopicCommand.ENV_UPDATE:
                self.download_env(self.env_file_path)
            elif command is BackendTopicCommand.IO_TOPICS_UPDATE:
                self.refresh_io_topics()
            elif command is BackendTopicCommand.UPDATE:
                self._handle_update(payload)
            elif command is BackendTopicCommand.LOG_SYNC:
                self._handle_log_sync()
            elif command is BackendTopicCommand.RESET:
                self._handle_reset()
        except Exception:  # noqa: BLE001 - Unit command handlers may be application callbacks.
            self.logger.error(f"{command.value} failed", component="mqtt")
            if topic is BaseInputTopicType.IO_TOPICS_UPDATE and self.mqtt_client is not None:
                self.mqtt_client.request_topic_refresh()
        else:
            self.logger.info(f"{command.value} completed", component="mqtt")

    def download_env(self, file_path: str) -> None:
        if not self.rest_client:
            raise RuntimeError("REST client is not available")
        env_path = Path(self.env_file_path)
        with self._configuration_lock:
            if Path(file_path).resolve() == env_path.resolve():
                env_path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(dir=env_path.parent) as directory:
                    downloaded = Path(directory) / env_path.name
                    self.rest_client.download_env(str(downloaded))
                    values = self.settings.prepare_env_update(downloaded)
                    self._apply_runtime_settings(values, downloaded=downloaded)
            else:
                self.rest_client.download_env(file_path)

    def _apply_runtime_settings(self, values: dict[str, Any], *, downloaded: Path | None = None) -> None:
        previous = self.settings.snapshot()
        previous_transport = self.settings.transport_configuration()
        mqtt = self.mqtt_client
        previous_topics = self.io_topics
        reconnect_attempted = False
        self.settings._apply_values(values)
        try:
            transport = self.settings.transport_configuration()
            topics = previous_topics
            if mqtt is not None and transport != previous_transport:
                if transport[:3] != previous_transport[:3]:
                    topics = self.rest_client.get_io_topics()
                reconnect_attempted = True
                mqtt.reconfigure(self._subscriptions_for(topics))
            if downloaded is not None:
                downloaded.replace(self.env_file_path)
            self.io_topics = topics
        except Exception as error:
            self.settings._apply_values(previous)
            if reconnect_attempted:
                try:
                    mqtt.reconfigure(self._subscriptions_for(previous_topics))
                except Exception as rollback_error:
                    error.add_note(f"Could not restore MQTT transport: {rollback_error}")
            raise
        self._last_state_send = None
        if self._env_update_handler is not None:
            self._env_update_handler(self)

    @staticmethod
    def _subscriptions_for(topics: IOTopics) -> dict[str, int]:
        return {io.topic: io.qos for io in topics.input.values()}

    def refresh_io_topics(self) -> None:
        if not self.rest_client:
            raise RuntimeError("REST client is not available")
        with self._configuration_lock:
            topics = self.rest_client.get_io_topics()
            if self.mqtt_client:
                self.mqtt_client.set_subscriptions(self._subscriptions_for(topics))
            self.io_topics = topics

    def _refresh_after_reconnect(self) -> None:
        self.refresh_io_topics()
        self._last_state_send = None

    def set_state_storage(self, state: str) -> None:
        if not self.rest_client:
            raise RuntimeError("REST client is not available")
        
        self.rest_client.set_state_storage(state)
    
    def get_state_storage(self) -> str:
        if not self.rest_client:
            raise RuntimeError("REST client is not available")
        
        return self.rest_client.get_state_storage()

    def _handle_update(self, payload: dict[str, Any]) -> None:
        if not self.rest_client:
            raise RuntimeError("REST client is not available")

        tag_name = payload.get(BackendTopicCommandKey.TAG_VERSION)
        asset_url = payload.get(BackendTopicCommandKey.ASSET_URL)
        asset_name = payload.get(BackendTopicCommandKey.ASSET_NAME)
        if not all(isinstance(value, str) and value for value in (tag_name, asset_url, asset_name)):
            raise ValueError("Update requires pu_tag_version, asset_url, and asset_name")
        fields = ((tag_name, 4096), (asset_url, 2048), (asset_name, 4096))
        if any(len(value.encode('utf-8')) > maximum for value, maximum in fields):
            raise ValueError("Update field exceeds the V1 size limit")

        if tag_name in (self.settings.PU_TAG_VERSION, self._installed_tag):
            self._last_state_send = None
            return
        if self.custom_update_handler:
            self.custom_update_handler(self, payload)
            self._installed_tag = tag_name
            return

        with tempfile.TemporaryDirectory() as directory:
            archive = str(Path(directory) / "firmware")
            self.rest_client.download_update(archive, asset_url=asset_url)
            self.update_device_program(archive, tag_name=tag_name)

    def update_device_program(self, archive_path: str, *, tag_name: str) -> None:
        with self._configuration_lock:
            self._install_update(archive_path, tag_name)

    def _install_update(self, archive_path: str, tag_name: str) -> None:
        if not self.rest_client:
            raise RuntimeError("REST client is not available")
        env_path = Path(self.env_file_path).absolute()
        env_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=env_path.parent) as directory:
            stage = Path(directory)
            program = stage / "program"
            program.mkdir()
            FileManager.extract_pepeunit_archive(archive_path, str(program))
            for name in {".env", env_path.name, "io_topics.yml"}:
                reserved = program / name
                if reserved.is_dir():
                    raise ValueError(f"Firmware includes a directory reserved for {name}")
                reserved.unlink(missing_ok=True)
            if not any(program.iterdir()):
                raise ValueError("Firmware archive is empty")
            pending_env = stage / "env"
            self.rest_client.download_env(str(pending_env))
            values = FileManager.read_env(pending_env)
            self.settings.validate_download(values)
            if values.get("PU_TAG_VERSION") != tag_name:
                raise ValueError("The selected tag changed during the update")
            FileManager.install_program(program, env_path, pending_env)
            self._installed_tag = tag_name

        if self.restart_mode == RestartMode.RESTART_EXEC:
            self.logger.info("Update staged", component="mqtt")
            self._restart_program()
        elif self.restart_mode == RestartMode.ENV_TOPICS_ONLY:
            self._reload_after_update()

    def _reload_after_update(self) -> None:
        with self._configuration_lock:
            values = FileManager.read_env(self.env_file_path)
            self.settings.validate_download(values)
            # This mode leaves the running program in place until its next restart.
            values['PU_TAG_VERSION'] = self.settings.PU_TAG_VERSION
            self._apply_runtime_settings(values)
            self.refresh_io_topics()

    def _handle_reset(self) -> None:
        if self._reset_handler is not None:
            self._reset_handler(self)
        else:
            self._restart_program()

    def _restart_program(self) -> None:
        self.logger.critical("restarting", component="process")
        self.stop_main_cycle()
        self.disconnect()
        os.execv(sys.executable, [sys.executable] + sys.argv)

    def _handle_log_sync(self) -> None:
        entries = self.logger.get_full_log()
        for index in range(0, len(entries), 32):
            if not self._publish_log_batch(json.dumps(entries[index:index + 32], ensure_ascii=False)):
                raise ConnectionError("Log publication is unavailable")

    def _publish_log_batch(self, message: str) -> bool:
        name = BaseOutputTopicType.LOG.value
        with self._configuration_lock:
            if self.mqtt_client is None or name not in self.io_topics.output:
                return False
            result = self.publish_to_topics(name, message)
        if isinstance(self.mqtt_client, PepeunitMqttClient):
            if result is None:
                return False
            result.wait_for_publish(timeout=2)
            return result.is_published()
        return result is not False

    def publish_to_topics(self, topic_key: str, message: Any, *, codec: str | None = None) -> Any:
        if not self.mqtt_client:
            raise RuntimeError("MQTT client is not available")
        if codec == 'json':
            message = json.dumps(message, ensure_ascii=False, allow_nan=False)
        elif codec == 'utf8' and not isinstance(message, str):
            raise TypeError("The utf8 codec requires a string")
        elif codec == 'raw' and not isinstance(message, (bytes, bytearray)):
            raise TypeError("The raw codec requires bytes")
        elif codec not in (None, 'utf8', 'raw'):
            raise ValueError(f"Unsupported MQTT codec: {codec}")
        with self._configuration_lock:
            output = self.io_topics.output.get(topic_key)
            if output is not None:
                return self.mqtt_client.publish(output.topic, message, qos=output.qos)
            return None

    def _base_mqtt_output_handler(self) -> None:
        name = BaseOutputTopicType.STATE.value
        if not self.mqtt_client or name not in self.io_topics.output:
            return
        if isinstance(self.mqtt_client, PepeunitMqttClient) and not self.mqtt_client.is_ready:
            return

        current_time = time.monotonic()
        if (
            self._last_state_send is None
            or current_time - self._last_state_send >= self.settings.PU_STATE_SEND_INTERVAL
        ):
            self.publish_to_topics(name, json.dumps(self.get_system_state()))
            self._last_state_send = current_time

    def run_main_cycle(self) -> None:
        self._running = True
        try:
            while self._running:
                self._base_mqtt_output_handler()
                
                if self.mqtt_output_handler:
                    self.mqtt_output_handler(self)
                
                time.sleep(self.cycle_speed)
                
        except Exception:  # noqa: BLE001 - The output handler is application code.
            self.logger.error("main cycle failed", component="process")
        finally:
            self._running = False
    
    def set_output_handler(self, output_handler: Callable) -> None:
        self.mqtt_output_handler = output_handler

    def set_custom_update_handler(self, custom_update_handler: Callable) -> None:
        self.custom_update_handler = custom_update_handler

    def set_env_update_handler(self, handler: Callable) -> None:
        """Invoke handler(client) after the new environment has been applied."""
        self._env_update_handler = handler

    def set_reset_handler(self, handler: Callable) -> None:
        """Invoke handler(client) for Reset instead of replacing the process."""
        self._reset_handler = handler

    def stop_main_cycle(self) -> None:
        self._running = False
