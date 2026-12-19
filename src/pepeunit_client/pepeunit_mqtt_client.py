from collections.abc import Callable
from concurrent.futures import Future
from queue import Empty, Full, Queue
from ssl import SSLContext
from threading import Condition, Event, RLock, Thread
from time import monotonic
from typing import TYPE_CHECKING, Any

from paho.mqtt import client as mqtt_client_paho

from .abstract_clients import AbstractPepeunitMqttClient

if TYPE_CHECKING:
    from .logger import Logger
    from .settings import Settings


class PepeunitMqttClient(AbstractPepeunitMqttClient):
    """Paho transport with broker-acknowledged subscription changes."""

    def __init__(
        self, settings: "Settings", logger: "Logger", *, timeout: float = 8.0,
        tls: SSLContext | None = None,
    ):
        super().__init__(settings, logger)
        self._client: mqtt_client_paho.Client | None = None
        self._timeout = timeout
        self._tls = tls
        self._input_handler: Callable | None = None
        self._reconnect_handler: Callable[[], None] | None = None
        self._subscriptions: dict[str, int] = {}
        self._state = Condition(RLock())
        self._operations = RLock()
        self._pending: dict[int, tuple[list[int] | None, Future[None]]] = {}
        self._initial_subscription: int | None = None
        self._initial_ack_deadline: float | None = None
        self._active = False
        self._ready = False
        self._replay_logs = False
        self._error: Exception | None = None
        self._session = 0
        self._has_connected = False
        self._use_preloaded_subscriptions = False
        self._refresh_session: int | None = None
        self._retry_subscription_at: float | None = None
        self._messages: Queue | None = None
        self._stop_worker: Event | None = None

    def _get_client(self) -> mqtt_client_paho.Client:
        client = mqtt_client_paho.Client(
            mqtt_client_paho.CallbackAPIVersion.VERSION2,
            client_id=self.settings.unit_uuid,
            clean_session=True,
        )
        client.username_pw_set(self.settings.PU_AUTH_TOKEN, "")
        if self._tls is not None:
            client.tls_set_context(self._tls)
        client.reconnect_delay_set(min_delay=1, max_delay=16)
        client.on_connect = self._on_connect
        client.on_connect_fail = self._on_connect_fail
        client.on_disconnect = self._on_disconnect
        client.on_subscribe = self._on_subscribe
        client.on_unsubscribe = self._on_unsubscribe
        client.on_message = self._on_message
        return client

    def connect(self) -> None:
        with self._operations:
            if self._active:
                return
            self._messages = Queue(maxsize=128)
            self._stop_worker = Event()
            self._active = True
            try:
                self._open_transport()
            except Exception:
                self._active = False
                self._close_transport()
                raise
            Thread(
                target=self._dispatch, args=(self._messages, self._stop_worker),
                name="pepeunit-mqtt-dispatch", daemon=True,
            ).start()

    def disconnect(self) -> None:
        with self._operations:
            self._active = False
            if self._stop_worker is not None:
                self._stop_worker.set()
            self._close_transport()

    def reconfigure(self, topics: dict[str, int]) -> None:
        with self._operations:
            if not self._active:
                self._subscriptions = dict(topics)
                return
            self._open_transport(topics)
            if not self.wait_ready(self._timeout):
                raise TimeoutError("Timed out connecting to the configured MQTT broker")

    def wait_ready(self, timeout: float | None = None) -> bool:
        with self._state:
            self._state.wait_for(
                lambda: self._ready or self._error is not None or not self._active,
                timeout=timeout,
            )
            if self._error is not None:
                raise self._error
            return self._ready

    @property
    def is_ready(self) -> bool:
        with self._state:
            return self._ready

    def _open_transport(self, topics: dict[str, int] | None = None) -> None:
        self._close_transport()
        client = self._get_client()
        with self._state:
            if topics is not None:
                self._subscriptions = dict(topics)
            self._use_preloaded_subscriptions = topics is not None
            self._client = client
            self._error = None
        # Paho sends its pings at the advertised keepalive interval.
        keepalive = min(self.settings.PU_MQTT_KEEPALIVE, self.settings.PU_MQTT_PING_INTERVAL)
        client.connect_async(self.settings.PU_MQTT_HOST, self.settings.PU_MQTT_PORT, keepalive)
        if client.loop_start() != mqtt_client_paho.MQTT_ERR_SUCCESS:
            raise ConnectionError("Unable to start the MQTT network loop")

    def _close_transport(self) -> None:
        with self._state:
            client = self._client
            self._client = None
            self._clear_session()
        if client is not None:
            client.disconnect()
            client.loop_stop()

    def _clear_session(self) -> None:
        self._session += 1
        self._ready = False
        self._replay_logs = False
        self._error = None
        self._refresh_session = None
        self._retry_subscription_at = None
        self._initial_subscription = None
        self._initial_ack_deadline = None
        for _, pending in self._pending.values():
            pending.set_exception(ConnectionError("MQTT connection closed before acknowledgement"))
        self._pending.clear()
        self._state.notify_all()

    def _on_connect(self, client, userdata, flags, reason_code, properties) -> None:
        with self._state:
            if client is not self._client:
                return
            self._clear_session()
            if reason_code.is_failure:
                self._error = ConnectionError(f"MQTT connection rejected: {reason_code}")
                self._state.notify_all()
                self.logger.error("connection rejected", component="mqtt", defer=True)
                return
            if self._has_connected and self._reconnect_handler is not None:
                self._refresh_session = self._session
                if not self._use_preloaded_subscriptions:
                    # The broker can reject addresses removed while the device was offline.
                    return
            self._use_preloaded_subscriptions = False
            self._subscribe_on_connect()

    def _subscribe_on_connect(self) -> None:
        if not self._subscriptions:
            self._set_ready()
            return
        try:
            self._initial_subscription, _ = self._request_ack(self._client, self._subscriptions)
            self._initial_ack_deadline = monotonic() + self._timeout
        except ConnectionError as error:
            self._on_initial_subscription_failure(error)

    def _on_initial_subscription_failure(self, error: Exception) -> None:
        self._error = error
        self._retry_subscription_at = monotonic() + 2
        self._state.notify_all()
        self.logger.error("subscription failed; retrying", component="mqtt", defer=True)

    def _set_ready(self) -> None:
        reconnected = self._has_connected
        self._ready = True
        self._replay_logs = True
        self._error = None
        self._retry_subscription_at = None
        self._has_connected = True
        self._state.notify_all()
        self.logger.info(
            "connection restored" if reconnected else "connected", component="mqtt", defer=True
        )

    def _on_connect_fail(self, client, userdata) -> None:
        self.logger.debug("broker unavailable; retrying", component="mqtt", defer=True)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties) -> None:
        with self._state:
            if client is self._client:
                was_ready = self._ready
                self._clear_session()
                if was_ready:
                    self.logger.error("connection lost; retrying", component="mqtt", defer=True)

    def _on_subscribe(self, client, userdata, mid, reason_codes, properties) -> None:
        self._complete_ack(client, mid, reason_codes)

    def _on_unsubscribe(self, client, userdata, mid, reason_codes, properties) -> None:
        self._complete_ack(client, mid, reason_codes)

    def _complete_ack(self, client, mid, reason_codes) -> None:
        with self._state:
            if client is not self._client or mid not in self._pending:
                return
            expected, pending = self._pending.pop(mid)
            accepted = all(not code.is_failure for code in reason_codes)
            if expected is not None:
                accepted = accepted and [code.value for code in reason_codes] == expected
            error = None if accepted else ConnectionError("MQTT broker rejected a subscription change")
            if error is None:
                pending.set_result(None)
            else:
                pending.set_exception(error)
            if mid == self._initial_subscription:
                self._initial_subscription = None
                self._initial_ack_deadline = None
                if error is None:
                    self._set_ready()
                else:
                    self._on_initial_subscription_failure(error)

    def _request_ack(self, client, topics: dict[str, int] | list[str]) -> tuple[int, Future[None]]:
        if isinstance(topics, dict):
            rc, mid = client.subscribe(list(topics.items()))
            expected = list(topics.values())
        else:
            rc, mid = client.unsubscribe(topics)
            expected = None  # MQTT 3.1.1 UNSUBACK has no per-topic reason codes.
        if rc != mqtt_client_paho.MQTT_ERR_SUCCESS:
            raise ConnectionError(f"MQTT subscription request failed: {rc}")
        pending: Future[None] = Future()
        self._pending[mid] = (expected, pending)
        return mid, pending

    def _on_message(self, client, userdata, msg) -> None:
        with self._state:
            if client is not self._client or self._messages is None:
                return
            try:
                self._messages.put_nowait((self._session, msg))
            except Full:
                self.logger.error("input queue full", component="mqtt", defer=True)

    def _dispatch(self, messages: Queue, stop: Event) -> None:
        refresh_at = 0.0
        while not stop.is_set():
            with self._state:
                now = monotonic()
                if self._initial_ack_deadline is not None and now >= self._initial_ack_deadline:
                    self._pending.pop(self._initial_subscription, None)
                    self._initial_subscription = None
                    self._initial_ack_deadline = None
                    self._on_initial_subscription_failure(TimeoutError("Timed out waiting for MQTT SUBACK"))
                if self._retry_subscription_at is not None and now >= self._retry_subscription_at:
                    self._retry_subscription_at = None
                    self._subscribe_on_connect()
                refresh_session = self._refresh_session
            if refresh_session is not None and now >= refresh_at:
                try:
                    if self._reconnect_handler is not None:
                        self._reconnect_handler()
                except Exception:  # noqa: BLE001 - Keep the dispatch worker alive when a callback fails.
                    self.logger.warning("topic refresh failed; retrying", component="mqtt", defer=True)
                    with self._state:
                        if (
                            self._session == refresh_session
                            and not self._ready
                            and self._initial_subscription is None
                            and self._retry_subscription_at is None
                        ):
                            self._subscribe_on_connect()
                    refresh_at = monotonic() + 2
                else:
                    with self._state:
                        if self._refresh_session == refresh_session:
                            self._refresh_session = None
                    refresh_at = 0.0
            with self._state:
                replay_logs = self._replay_logs and self._ready and self._refresh_session is None
                if replay_logs:
                    self._replay_logs = False
            if replay_logs:
                self.logger.flush()
            try:
                session, message = messages.get(timeout=0.2)
            except Empty:
                continue
            if stop.is_set():
                break
            with self._state:
                current = self._session == session
            if current and self._input_handler is not None:
                try:
                    self._input_handler(message)
                except Exception:  # noqa: BLE001 - Keep the dispatch worker alive when a callback fails.
                    self.logger.error("input handler failed", component="mqtt")

    def set_input_handler(self, handler: Callable) -> None:
        self._input_handler = handler

    def set_reconnect_handler(self, handler: Callable[[], None]) -> None:
        self._reconnect_handler = handler

    def request_topic_refresh(self) -> None:
        with self._state:
            if self._ready:
                self._refresh_session = self._session

    def set_subscriptions(self, topics: dict[str, int]) -> None:
        with self._operations:
            try:
                self._apply_subscriptions(topics)
            except (ConnectionError, TimeoutError):
                # Clean sessions clear any changes the broker did apply.
                if self._active:
                    self._open_transport()
                raise

    def _apply_subscriptions(self, topics: dict[str, int]) -> None:
        with self._state:
            client = self._client
            if client is None or not client.is_connected():
                self._subscriptions = dict(topics)
                return
            session = self._session
            new = {
                topic: qos for topic, qos in topics.items()
                if not self._ready or self._subscriptions.get(topic) != qos
            }
            removed = list(self._subscriptions.keys() - topics.keys())
            self._initial_subscription = None
            self._initial_ack_deadline = None
            self._retry_subscription_at = None
            pending = [self._request_ack(client, change)[1] for change in (new, removed) if change]
        for ack in pending:
            ack.result(timeout=self._timeout)
        with self._state:
            self._subscriptions = dict(topics)
            if self._session == session and not self._ready:
                self._set_ready()

    def publish(self, topic: str, message: Any, qos: int = 0) -> Any:
        with self._state:
            if self._ready and self._client is not None:
                return self._client.publish(topic, message, qos=qos, retain=False)
            return None
