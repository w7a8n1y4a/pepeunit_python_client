import datetime
import json
import time
from collections import deque
from collections.abc import Callable, Iterator
from itertools import islice
from threading import Lock
from typing import TYPE_CHECKING, Any

from .enums import LogLevel
from .file_manager import FileManager

if TYPE_CHECKING:
    from .settings import Settings


class Logger:
    def __init__(
        self,
        log_file_path: str,
        settings: "Settings",
        ff_console_log_enable: bool = True,
    ):
        self.log_file_path = log_file_path
        self.publish_log: Callable[[str], Any] | None = None
        self.settings = settings
        self.ff_console_log_enable = ff_console_log_enable
        self._started_at = time.monotonic_ns()
        self._file_lock = Lock()
        self._sending = False
        self._pending: deque[dict[str, str]] = deque()

    def _should_log(self, level: LogLevel) -> bool:
        try:
            minimal_level = LogLevel(self.settings.PU_MIN_LOG_LEVEL)
        except ValueError:
            minimal_level = LogLevel.INFO
        return level.get_int_level() >= minimal_level.get_int_level()

    def _log(
        self,
        level: LogLevel,
        message: str,
        file_only: bool = False,
        *,
        component: str = "app",
        defer: bool = False,
    ) -> None:
        if not self._should_log(level):
            return

        log_entry = {
            "level": level.value,
            "text": f"{component}: {message}".encode("utf-8", errors="replace")[
                :4096
            ].decode("utf-8", errors="ignore"),
            "create_datetime": datetime.datetime.now(datetime.UTC).isoformat(),
        }

        if self.ff_console_log_enable:
            elapsed = (time.monotonic_ns() - self._started_at) // 1_000_000
            line = log_entry["text"].replace("\r", r"\r").replace("\n", r"\n")
            print(f"{elapsed} ms {level.value.upper()} {line}")

        with self._file_lock:
            maximum = self.settings.PU_MAX_LOG_LENGTH
            FileManager.append_ndjson_with_limit(self.log_file_path, log_entry, maximum)
            if not file_only and self.publish_log is not None and maximum:
                self._pending.append(log_entry)
            self._prune_pending(maximum)

        if not file_only and self.publish_log is not None and not defer:
            if maximum:
                self.flush()
            else:
                self._publish([log_entry])

    def _prune_pending(self, maximum: int) -> None:
        while len(self._pending) > maximum:
            self._pending.popleft()

    def _publish(self, entries: list[dict[str, str]]) -> bool:
        try:
            return (
                self.publish_log(json.dumps(entries, ensure_ascii=False)) is not False
            )
        except Exception:  # noqa: BLE001 - Application transports may raise arbitrary errors.
            return False

    def flush(self) -> None:
        with self._file_lock:
            if self.publish_log is None or self._sending:
                return
            self._sending = True
        while True:
            with self._file_lock:
                self._prune_pending(self.settings.PU_MAX_LOG_LENGTH)
                batch = list(islice(self._pending, 32))
                if not batch:
                    self._sending = False
                    return
            sent = self._publish(batch)
            with self._file_lock:
                if not sent:
                    self._sending = False
                    return
                # A concurrent log or reset can remove the sent prefix.
                for entry in batch:
                    if self._pending and self._pending[0] is entry:
                        self._pending.popleft()

    def debug(self, message: str, file_only: bool = False, **options: Any) -> None:
        self._log(LogLevel.DEBUG, message, file_only, **options)

    def info(self, message: str, file_only: bool = False, **options: Any) -> None:
        self._log(LogLevel.INFO, message, file_only, **options)

    def warning(self, message: str, file_only: bool = False, **options: Any) -> None:
        self._log(LogLevel.WARNING, message, file_only, **options)

    def error(self, message: str, file_only: bool = False, **options: Any) -> None:
        self._log(LogLevel.ERROR, message, file_only, **options)

    def critical(self, message: str, file_only: bool = False, **options: Any) -> None:
        self._log(LogLevel.CRITICAL, message, file_only, **options)

    def get_full_log(self) -> list[dict[str, Any]]:
        return list(self.iter_log())

    def iter_log(self) -> Iterator[dict[str, Any]]:
        if self.settings.PU_MAX_LOG_LENGTH == 0:
            return iter(())
        return FileManager.iter_ndjson(self.log_file_path)

    def reset_log(self) -> None:
        with self._file_lock, open(self.log_file_path, "w", encoding="utf-8"):
            self._pending.clear()
