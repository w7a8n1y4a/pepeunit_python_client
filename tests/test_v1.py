import base64
import json
import socket
import socketserver
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import httpx

from pepeunit_client import PepeunitClient, RestartMode
from pepeunit_client.file_manager import FileManager
from pepeunit_client.io_topics import IOTopic, IOTopics
from pepeunit_client.pepeunit_rest_client import PepeunitRestClient
from pepeunit_client.settings import Settings


def address(index: int) -> str:
    return f"example.test/00000000-0000-4000-8000-{index:012d}"


def topic_map(index: int, qos: int) -> IOTopics:
    return IOTopics(
        input={
            "env_update": IOTopic(address(1), 1),
            "io_topics_update": IOTopic(address(2), 1),
            "set_value": IOTopic(address(index), qos),
        },
        output={"value": IOTopic(address(index + 1), qos), "log": IOTopic(address(99), 1)},
    )


def env(port: int = 1883, interval: int = 60, tag: str = "installed") -> str:
    claims = {"type": "Unit", "uuid": "00000000-0000-4000-8000-000000000090"}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')
    return (
        f"PU_MQTT_HOST=127.0.0.1\nPU_MQTT_PORT={port}\nPU_AUTH_TOKEN=header.{payload}.signature\n"
        f"PU_DOMAIN=example.test\nPU_STATE_SEND_INTERVAL={interval}\nPU_TAG_VERSION={tag}\n"
    )


class FakeRest(PepeunitRestClient):
    def __init__(self, settings: Settings, topics: IOTopics, content: str):
        super().__init__(settings)
        self.topics = topics
        self.content = content
        self.topic_failures = 0

    def get_io_topics(self) -> IOTopics:
        if self.topic_failures:
            self.topic_failures -= 1
            raise httpx.ConnectError('simulated temporary REST failure')
        return self.topics

    def download_env(self, file_path: str) -> None:
        Path(file_path).write_text(self.content, encoding='utf-8')


def mqtt_string(raw: str) -> bytes:
    data = raw.encode()
    return len(data).to_bytes(2, 'big') + data


def packet(kind: int, payload: bytes) -> bytes:
    if len(payload) >= 128:
        raise ValueError("The test broker only sends short packets")
    return bytes((kind, len(payload))) + payload


def read_packet(source) -> tuple[int, bytes]:
    first = source.read(1)
    if not first:
        raise EOFError
    length, factor = 0, 1
    while True:
        length_byte = source.read(1)[0]
        length += (length_byte & 127) * factor
        factor *= 128
        if not length_byte & 128:
            break
    return first[0], source.read(length)


def read_topic(data: bytes) -> tuple[str, bytes]:
    size = int.from_bytes(data[:2], 'big')
    return data[2:2 + size].decode(), data[2 + size:]


class BrokerHandler(socketserver.StreamRequestHandler):
    def handle(self):
        broker = self.server
        subscribed = {}
        try:
            while True:
                header, payload = read_packet(self.rfile)
                kind = header >> 4
                if kind == 1:
                    with broker.lock:
                        broker.peer = self.request
                        broker.subscribed = subscribed
                    if broker.refuse_connections:
                        broker.send(0x20, b'\x00\x05')
                        return
                    broker.send(0x20, b'\0\0')
                elif kind == 8:
                    mid, data = payload[:2], payload[2:]
                    granted = bytearray()
                    while data:
                        name, data = read_topic(data)
                        qos, data = data[0], data[1:]
                        with broker.lock:
                            broker.subscription_attempts.append(name)
                            accepted = name not in broker.denied_topics
                            if accepted:
                                subscribed[name] = qos
                        granted.append(qos if accepted else 0x80)
                    broker.send(0x90, mid + granted)
                elif kind == 10:
                    mid, data = payload[:2], payload[2:]
                    while data:
                        name, data = read_topic(data)
                        with broker.lock:
                            subscribed.pop(name, None)
                    broker.send(0xB0, mid)
                elif kind == 3:
                    name, data = read_topic(payload)
                    qos = (header >> 1) & 3
                    if qos == 1:
                        broker.send(0x40, data[:2])
                        data = data[2:]
                    with broker.lock:
                        broker.publications.append((name, data, qos))
                elif kind == 12:
                    broker.send(0xD0, b'')
                elif kind == 14:
                    return
        except (OSError, EOFError):
            return


class Broker(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self):
        self.lock = threading.Lock()
        self.peer: socket.socket | None = None
        self.subscribed: dict[str, int] = {}
        self.denied_topics: set[str] = set()
        self.subscription_attempts: list[str] = []
        self.refuse_connections = False
        self.publications: list[tuple[str, bytes, int]] = []
        super().__init__(('127.0.0.1', 0), BrokerHandler)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def port(self) -> int:
        return self.server_address[1]

    def send(self, kind: int, payload: bytes) -> None:
        with self.lock:
            self.peer.sendall(packet(kind, payload))

    def command(self, index: int, command: str) -> None:
        self.send(0x30, mqtt_string(address(index)) + json.dumps({'command': command}).encode())

    def drop_connection(self) -> None:
        with self.lock:
            self.peer.shutdown(socket.SHUT_RDWR)

    def close(self) -> None:
        self.shutdown()
        self.server_close()


def wait_for(predicate, timeout: float = 8) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("timed out waiting for the device")
        time.sleep(0.02)


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name)
        self.env_path = self.path / '.env'
        self.env_path.write_text(env(), encoding='utf-8')

    def test_dotenv_and_yaml(self):
        values = FileManager.parse_env('NAME="true"\nSENSOR=1.25\nENABLE=false\n')
        self.assertEqual(values, {'NAME': 'true', 'SENSOR': 1.25, 'ENABLE': False})
        document = f'version: 1\ninput: {{}}\noutput:\n  metric:\n    topic: {address(10)}\n    qos: 1\n'
        self.assertEqual(IOTopics.from_yaml(document.encode()).output['metric'].qos, 1)
        with self.assertRaises(ValueError):
            IOTopics.from_yaml(document.replace('version: 1', 'version: 2').encode())

    def test_asset_redirect_removes_authorization_and_checks_rest_paths(self):
        rest = PepeunitRestClient(Settings(str(self.env_path)))
        requests = []

        def handle(request):
            requests.append(request)
            if request.url.path.endswith('/env/max-size'):
                return httpx.Response(200, json={'max_chars': 512})
            if request.url.path.endswith('/firmware'):
                return httpx.Response(200, json={'uuid': 'tag-id', 'tag_name': 'selected'})
            if request.url.host == 'example.test':
                return httpx.Response(307, headers={'location': 'https://git.example.test/binary'})
            return httpx.Response(200, content=b'firmware')

        with httpx.Client(transport=httpx.MockTransport(handle)) as http:
            rest._httpx_client = http
            self.assertEqual(rest.get_env_max_size(), 512)
            self.assertEqual(rest.get_selected_firmware()['tag_name'], 'selected')
            output = self.path / 'asset'
            rest.download_update(str(output), asset_url='https://example.test/asset')
        self.assertEqual(output.read_bytes(), b'firmware')
        self.assertIn('x-auth-token', requests[0].headers)
        self.assertTrue(requests[-2].headers['authorization'].startswith('Bearer '))
        self.assertNotIn('authorization', requests[-1].headers)
        self.assertNotIn('x-auth-token', requests[-1].headers)

    def test_archive_installation_rolls_back_on_replace_failure(self):
        stage = self.path / 'stage'
        program = stage / 'program'
        program.mkdir(parents=True)
        original = self.path / 'a.py'
        original.write_text('old')
        (program / 'a.py').write_text('new')
        (program / 'b.py').write_text('new file')
        new_env = stage / 'new-env'
        new_env.write_text(env(tag='candidate'))
        real_replace = Path.replace

        def replace(source, target):
            if source == program / 'b.py':
                raise OSError('simulated disk failure')
            return real_replace(source, target)

        with patch.object(Path, 'replace', replace), self.assertRaisesRegex(OSError, 'disk failure'):
            FileManager.install_program(program, self.env_path, new_env)
        self.assertEqual(original.read_text(), 'old')
        self.assertFalse((self.path / 'b.py').exists())
        self.assertEqual(FileManager.read_env(self.env_path)['PU_TAG_VERSION'], 'installed')

    def test_reset_handler_hands_control_to_application(self):
        client = PepeunitClient(
            str(self.env_path), str(self.path / 'log'), ff_console_log_enable=False,
        )
        called = []
        client.set_reset_handler(called.append)
        client._handle_reset()
        self.assertEqual(called, [client])

    def test_update_checks_selected_tag_and_reports_running_version(self):
        rest = FakeRest(Settings(str(self.env_path)), topic_map(10, 0), env(tag='other'))
        client = PepeunitClient(
            str(self.env_path), str(self.path / 'log'), enable_rest=True, rest_client=rest,
            restart_mode=RestartMode.ENV_TOPICS_ONLY, ff_console_log_enable=False,
        )
        archive = self.path / 'asset.zip'
        with zipfile.ZipFile(archive, 'w') as package:
            package.writestr('program.py', 'new program')
            package.writestr('.env', 'PU_TAG_VERSION=from_archive\n')
        with self.assertRaisesRegex(ValueError, 'selected tag changed'):
            client.update_device_program(str(archive), tag_name='target')
        self.assertFalse((self.path / 'program.py').exists())

        rest.content = env(interval=12, tag='target')
        client.update_device_program(str(archive), tag_name='target')
        self.assertEqual((self.path / 'program.py').read_text(), 'new program')
        self.assertEqual(FileManager.read_env(self.env_path)['PU_TAG_VERSION'], 'target')
        self.assertEqual(client.get_system_state()['pu_tag_version'], 'installed')
        self.assertEqual(client.settings.PU_STATE_SEND_INTERVAL, 12)

    def test_state_topic_publishes_running_tag_and_collected_telemetry(self):
        broker = Broker()
        self.addCleanup(broker.close)
        self.env_path.write_text(env(broker.port), encoding='utf-8')
        settings = Settings(str(self.env_path))
        topics = topic_map(10, 0)
        state_topic = address(12)
        topics.output['state'] = IOTopic(state_topic, 1)
        client = PepeunitClient(
            str(self.env_path), str(self.path / 'log'), enable_mqtt=True,
            rest_client=FakeRest(settings, topics, env(broker.port)),
            ff_console_log_enable=False,
        )
        self.addCleanup(client.disconnect)
        client.connect()
        self.assertTrue(client.mqtt_client.wait_ready(4))

        client._base_mqtt_output_handler()
        wait_for(
            lambda: any(topic == state_topic for topic, _, _ in broker.publications)
        )
        _, payload, qos = next(
            item for item in broker.publications if item[0] == state_topic
        )
        state = json.loads(payload)
        self.assertEqual(qos, 1)
        self.assertEqual(state['pu_tag_version'], 'installed')
        self.assertGreaterEqual(state['time']['uptime'], 0)
        self.assertGreater(state['time']['current_datetime'], 0)

    def test_reconnect_refresh_and_live_commands(self):
        broker = Broker()
        self.addCleanup(broker.close)
        updated_broker = Broker()
        self.addCleanup(updated_broker.close)
        self.env_path.write_text(env(broker.port), encoding='utf-8')
        rest = FakeRest(Settings(str(self.env_path)), topic_map(10, 0), env(broker.port))
        client = PepeunitClient(
            str(self.env_path), str(self.path / 'log'), enable_mqtt=True, rest_client=rest,
            restart_mode=RestartMode.NO_RESTART, ff_console_log_enable=False,
        )
        self.addCleanup(client.disconnect)
        applied = threading.Event()
        client.set_env_update_handler(lambda _: applied.set())
        client.connect()
        self.assertTrue(client.mqtt_client.wait_ready(4))
        self.assertEqual(broker.subscribed[address(10)], 0)

        rest.topics = topic_map(20, 1)
        broker.denied_topics.add(address(10))
        broker.drop_connection()
        wait_for(lambda: not client.mqtt_client.is_ready)
        client.logger.info("queued while offline")
        wait_for(lambda: client.io_topics.input['set_value'].topic == address(20))
        self.assertNotIn(address(10), broker.subscribed)
        self.assertEqual(broker.subscription_attempts.count(address(10)), 1)
        self.assertEqual(broker.subscribed[address(20)], 1)
        wait_for(lambda: any(
            topic == address(99) and b'app: queued while offline' in payload
            for topic, payload, _ in broker.publications
        ))

        rest.topics = topic_map(30, 1)
        rest.topic_failures = 1
        broker.command(2, 'IOTopicsUpdate')
        wait_for(lambda: client.io_topics.input['set_value'].topic == address(30))
        self.assertNotIn(address(20), broker.subscribed)
        self.assertEqual(broker.subscribed[address(30)], 1)
        client.publish_to_topics('value', True, codec='json')
        wait_for(lambda: (address(31), b'true', 1) in broker.publications)

        rest.content = env(updated_broker.port, interval=17, tag='selected')
        broker.command(1, 'EnvUpdate')
        self.assertTrue(applied.wait(8))
        self.assertEqual(client.settings.PU_STATE_SEND_INTERVAL, 17)
        self.assertEqual(client.settings.PU_TAG_VERSION, 'installed')
        self.assertEqual(FileManager.read_env(self.env_path)['PU_TAG_VERSION'], 'installed')
        self.assertEqual(updated_broker.subscribed[address(30)], 1)
        client.publish_to_topics('value', b'switched')
        wait_for(lambda: (address(31), b'switched', 1) in updated_broker.publications)

        saved = self.env_path.read_bytes()
        rest.content = env(updated_broker.port).replace('INTERVAL=60', 'INTERVAL=true')
        with self.assertRaises(ValueError):
            client.download_env(str(self.env_path))
        self.assertEqual(self.env_path.read_bytes(), saved)
        self.assertEqual(client.settings.PU_STATE_SEND_INTERVAL, 17)

        broker.refuse_connections = True
        rest.content = env(broker.port, interval=25, tag='selected')
        with self.assertRaisesRegex(ConnectionError, 'connection rejected'):
            client.download_env(str(self.env_path))
        self.assertEqual(self.env_path.read_bytes(), saved)
        self.assertEqual(client.settings.PU_MQTT_PORT, updated_broker.port)
        self.assertTrue(client.mqtt_client.is_ready)
        self.assertEqual(updated_broker.subscribed[address(30)], 1)


if __name__ == '__main__':
    unittest.main()
