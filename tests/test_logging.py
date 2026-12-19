import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from pepeunit_client.logger import Logger
from pepeunit_client.settings import Settings


class LoggerTests(unittest.TestCase):
    def test_console_and_bounded_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(str(Path(directory) / ".env"))
            settings.PU_MAX_LOG_LENGTH = 2
            logger = Logger(str(Path(directory) / "log.ndjson"), settings)
            received = []
            connected = False

            def publish(message):
                if not connected:
                    return False
                received.extend(json.loads(message))
                return True

            logger.publish_log = publish
            console = io.StringIO()
            with redirect_stdout(console):
                logger.debug("filtered")
                logger.info("first")
                logger.info("second")
                logger.error("connection lost; retrying", component="mqtt", defer=True)
            connected = True
            logger.flush()
            logger.flush()

            self.assertEqual(received, logger.get_full_log())
            self.assertEqual(
                [(entry["level"], entry["text"]) for entry in received],
                [
                    ("Info", "app: second"),
                    ("Error", "mqtt: connection lost; retrying"),
                ],
            )
            lines = console.getvalue().splitlines()
            self.assertEqual(len(lines), 3)
            self.assertTrue(
                all(
                    re.fullmatch(r"\d+ ms (INFO app|ERROR mqtt): .+", line)
                    for line in lines
                )
            )
