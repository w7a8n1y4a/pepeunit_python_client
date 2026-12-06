import json
import os
import re
import shutil
import stat
import tarfile
import tempfile
import zipfile
from collections.abc import Iterator
from itertools import islice
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any


class FileManager:
    @staticmethod
    def parse_env(content: str) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for line_number, line in enumerate(content.split("\n"), start=1):
            if not line or line.startswith("#"):
                continue
            name, separator, value = line.partition("=")
            if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise ValueError(f"Invalid environment variable on line {line_number}")
            if name in values:
                raise ValueError(f"Duplicate environment variable on line {line_number}")
            try:
                values[name] = FileManager.parse_env_value(value)
            except ValueError:
                raise ValueError(f"Invalid environment value on line {line_number}") from None
        return values

    @staticmethod
    def parse_env_value(value: str) -> Any:
        if value.startswith('"'):
            return json.loads(value)
        if value.startswith("'") and value.endswith("'"):
            content = re.sub(r"\\(['\\])", r"\1", value[1:-1])
            decoded = json.loads(content)
            if not isinstance(decoded, (dict, list)):
                raise ValueError("Expected a JSON object or array")
            return decoded
        if not re.fullmatch(r"[\w@%+:,./=-]*", value):
            raise ValueError("Invalid unquoted environment value")
        try:
            return json.loads(value)
        except ValueError:
            return value

    @staticmethod
    def read_env(file_path: str | Path) -> dict[str, Any]:
        return FileManager.parse_env(Path(file_path).read_text(encoding="utf-8"))

    @staticmethod
    def extract_pepeunit_archive(file_path: str, extract_path: str) -> None:
        if zipfile.is_zipfile(file_path):
            with zipfile.ZipFile(file_path) as archive:
                for entry in archive.infolist():
                    FileManager._check_archive_path(entry.filename)
                    kind = stat.S_IFMT(entry.external_attr >> 16)
                    if kind not in (0, stat.S_IFREG, stat.S_IFDIR):
                        raise ValueError("Firmware ZIP requires regular files or directories")
                for entry in archive.infolist():
                    extracted = Path(archive.extract(entry, extract_path))
                    permissions = (entry.external_attr >> 16) & 0o777
                    if permissions and not entry.is_dir():
                        extracted.chmod(permissions)
            return
        with tarfile.open(file_path, "r:*") as archive:
            members = archive.getmembers()
            for entry in members:
                FileManager._check_archive_path(entry.name)
                if not entry.isfile() and not entry.isdir():
                    raise ValueError("Firmware tar requires regular files or directories")
            archive.fileobj.seek(0, os.SEEK_END)
            archive.extractall(extract_path, members=members, filter="data")

    @staticmethod
    def _check_archive_path(name: str) -> None:
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or "\\" in name or PureWindowsPath(name).drive:
            raise ValueError("Firmware archive entry is outside the installation directory")

    @staticmethod
    def copy_directory_contents(source_path: str, destination_path: str) -> None:
        source = Path(source_path)
        destination = Path(destination_path)
        destination.mkdir(parents=True, exist_ok=True)
        for item in source.iterdir():
            target = destination / item.name
            if item.is_dir():
                if target.is_symlink() or (target.exists() and not target.is_dir()):
                    raise ValueError(f"Installation path is not a directory: {target}")
                FileManager.copy_directory_contents(str(item), str(target))
            elif item.is_file():
                with tempfile.NamedTemporaryFile(dir=destination, delete=False) as file:
                    pending = Path(file.name)
                try:
                    shutil.copy2(item, pending)
                    pending.replace(target)
                finally:
                    pending.unlink(missing_ok=True)
            else:
                raise ValueError(f"Unsupported firmware entry: {item}")

    @staticmethod
    def append_ndjson_with_limit(file_path: str, item: dict[str, Any], max_lines: int) -> None:
        path = Path(file_path)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as log:
                log.write(json.dumps(item, ensure_ascii=False) + "\n")
            if max_lines > 0:
                FileManager._trim_ndjson(path, max_lines)
        except (OSError, UnicodeError):
            return

    @staticmethod
    def iter_ndjson(file_path: str) -> Iterator[dict[str, Any]]:
        try:
            with open(file_path, encoding="utf-8") as log:
                for line in log:
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(entry, dict):
                        yield entry
        except (OSError, UnicodeDecodeError):
            return

    @staticmethod
    def _trim_ndjson(path: Path, max_lines: int) -> None:
        pending = None
        try:
            with path.open(encoding="utf-8") as source:
                to_skip = sum(1 for _ in source) - max_lines
                if to_skip <= 0:
                    return
                source.seek(0)
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=path.parent, delete=False
                ) as target:
                    pending = Path(target.name)
                    target.writelines(islice(source, to_skip, None))
            shutil.copymode(path, pending)
            pending.replace(path)
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)
