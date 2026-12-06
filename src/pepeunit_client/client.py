import json
import os
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

try:
    import psutil
except ImportError:
    psutil = None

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
    ):
        self.env_file_path = env_file_path
        self.cycle_speed = cycle_speed
        self.restart_mode = restart_mode

        self.settings = Settings(env_file_path)
        self.io_topics = IOTopics()
        self.logger = Logger(log_file_path, self.settings, ff_console_log_enable)
        self.mqtt_client: AbstractPepeunitMqttClient | None = None
        self.rest_client: AbstractPepeunitRestClient | None = None
        if enable_mqtt:
            self.mqtt_client = mqtt_client or PepeunitMqttClient(self.settings, self.logger)
        if enable_mqtt or enable_rest:
            self.rest_client = rest_client or PepeunitRestClient(self.settings)

        self.mqtt_input_handler: Callable | None = None
        self.mqtt_output_handler: Callable | None = None
        self.custom_update_handler: Callable | None = None

        self._running = False
        self._last_state_send = 0
        if self.mqtt_client is not None:
            self.mqtt_client.set_input_handler(self._dispatch_mqtt_input)
            self.logger.publish_log = lambda message: self.publish_to_topics(BaseOutputTopicType.LOG.value, message)
        
    def get_system_state(self) -> dict[str, Any]:
        if psutil is not None:
            try:
                memory_info = psutil.virtual_memory()
                
                try:
                    cpu_freq = psutil.cpu_freq()
                    freq = cpu_freq.current * 1_000_000 if cpu_freq else 0
                except (AttributeError, OSError):
                    freq = 0
                
                return {
                    'millis': round(time.time() * 1000),
                    'mem_free': memory_info.available,
                    'mem_alloc': memory_info.total - memory_info.available,
                    'freq': freq,
                    'pu_tag_version': self.settings.PU_TAG_VERSION,
                }
            except Exception:
                pass
        
        return {
            'millis': round(time.time() * 1000),
            'mem_free': 0,
            'mem_alloc': 0,
            'freq': 0,
            'pu_tag_version': self.settings.PU_TAG_VERSION,
        }
    
    def connect(self) -> None:
        if not self.mqtt_client:
            raise RuntimeError("MQTT client is not available")
        self.refresh_io_topics()
        self.mqtt_client.connect()

    def set_mqtt_input_handler(self, handler: Callable) -> None:
        if not self.mqtt_client:
            raise RuntimeError("MQTT client is not available")
        self.mqtt_input_handler = handler

    def _dispatch_mqtt_input(self, msg) -> None:
        self._base_mqtt_input_func(msg)
        if self.mqtt_input_handler:
            self.mqtt_input_handler(self, msg)

    def _base_mqtt_input_func(self, msg) -> None:
        try:
            topic = BaseInputTopicType(self.io_topics.input_name(msg.topic))
        except ValueError:
            return

        try:
            payload = json.loads(msg.payload)
            if not isinstance(payload, dict):
                raise TypeError("Expected a JSON object for a base MQTT command")

            command = BackendTopicCommand[topic.name]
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
        except Exception as error:
            self.logger.error(f"Error in standard MQTT input handler: {error}")

    def download_env(self, file_path: str) -> None:
        if not self.rest_client:
            raise RuntimeError("REST client is not available")
        env_path = Path(self.env_file_path)
        if Path(file_path).resolve() == env_path.resolve():
            env_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=env_path.parent) as directory:
                downloaded = Path(directory) / env_path.name
                self.rest_client.download_env(str(downloaded))
                self.settings.apply_env_update(downloaded)
        else:
            self.rest_client.download_env(file_path)
        self.logger.info("Updated environment settings")

    def refresh_io_topics(self) -> None:
        if not self.rest_client:
            raise RuntimeError("REST client is not available")
        topics = self.rest_client.get_io_topics()
        if self.mqtt_client:
            self.mqtt_client.set_subscriptions({io.topic: io.qos for io in topics.input.values()})
        self.io_topics = topics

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

        if self.custom_update_handler:
            self.custom_update_handler(self, payload)
            return

        with tempfile.TemporaryDirectory() as directory:
            archive = str(Path(directory) / "firmware")
            self.rest_client.download_update(archive, asset_url=asset_url)
            self.update_device_program(archive, tag_name=tag_name)
        self.logger.info(f"Installed firmware asset {asset_name}")

    def update_device_program(self, archive_path: str, *, tag_name: str) -> None:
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
            if FileManager.read_env(pending_env).get("PU_TAG_VERSION") != tag_name:
                raise ValueError("The selected tag changed during the update")
            FileManager.copy_directory_contents(str(program), str(env_path.parent))
            pending_env.replace(env_path)

        if self.restart_mode == RestartMode.RESTART_EXEC:
            self._restart_program()
        elif self.restart_mode == RestartMode.ENV_TOPICS_ONLY:
            self._reload_after_update()

    def _reload_after_update(self) -> None:
        self.settings.load_from_file()
        self.refresh_io_topics()
        self._last_state_send = 0

    def _handle_reset(self) -> None:
        self.logger.info('Reset command received, restarting program')
        self._restart_program()

    def _restart_program(self) -> None:
        self.stop_main_cycle()
        self.logger.info("Replacing current process")
        os.execv(sys.executable, [sys.executable] + sys.argv)

    def _handle_log_sync(self) -> None:
        entries = self.logger.get_full_log()
        if entries:
            self.publish_to_topics(BaseOutputTopicType.LOG.value, json.dumps(entries))

    def publish_to_topics(self, topic_key: str, message: Any) -> Any:
        if not self.mqtt_client:
            raise RuntimeError("MQTT client is not available")
        output = self.io_topics.output.get(topic_key)
        if output is not None:
            return self.mqtt_client.publish(output.topic, message, qos=output.qos)
        return None

    def _base_mqtt_output_handler(self) -> None:
        current_time = time.time()
        name = BaseOutputTopicType.STATE.value
        if self.mqtt_client and name in self.io_topics.output:
            if current_time - self._last_state_send >= self.settings.PU_STATE_SEND_INTERVAL:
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
                
        except Exception as e:
            self.logger.error(f"Error in main cycle: {str(e)}")
        finally:
            self._running = False
    
    def set_output_handler(self, output_handler: Callable) -> None:
        self.mqtt_output_handler = output_handler

    def set_custom_update_handler(self, custom_update_handler: Callable) -> None:
        self.custom_update_handler = custom_update_handler

    def stop_main_cycle(self) -> None:
        self.logger.info("Main cycle stopped")
        self._running = False
