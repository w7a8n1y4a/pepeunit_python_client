import math
import os
import shutil
import socket
import sys
import time
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from typing import Any

try:
    import psutil
except ImportError:
    psutil = None


def collect_system_state(
    tag_version: str, env_path: Path, started_at_ns: int
) -> dict[str, Any]:
    state_time = {"uptime": (time.monotonic_ns() - started_at_ns) // 1_000_000}
    current_datetime = time.time_ns() // 1_000_000
    if current_datetime >= 0:
        state_time["current_datetime"] = current_datetime
    state: dict[str, Any] = {
        "pu_tag_version": tag_version,
        "time": state_time,
    }
    memory: dict[str, int] = {}
    try:
        storage = shutil.disk_usage(env_path.parent)
    except (OSError, NotImplementedError):
        pass
    else:
        memory.update(flash_free=storage.free, flash_size=storage.total)

    cpu: dict[str, int] = {}
    if cores := os.cpu_count():
        cpu["cores"] = cores

    if psutil is not None:
        try:
            ram = psutil.virtual_memory()
        except (OSError, NotImplementedError, psutil.Error):
            pass
        else:
            if ram.total > 0 and 0 <= ram.available <= ram.total:
                memory.update(ram_free=ram.available, ram_size=ram.total)

        try:
            frequency = psutil.cpu_freq()
        except (AttributeError, OSError, NotImplementedError, psutil.Error):
            pass
        else:
            if frequency and frequency.current > 0 and math.isfinite(frequency.current):
                cpu["frequency"] = round(frequency.current * 1_000_000)

        if sys.platform == "linux":
            try:
                network = _linux_network()
            except (OSError, ValueError, psutil.Error):
                pass
            else:
                if network:
                    state["network"] = network

    if memory:
        state["memory"] = memory
    if cpu:
        state["cpu"] = cpu
    return state


def _linux_network() -> dict[str, str]:
    routes = []
    lines = Path("/proc/net/route").read_text(encoding="ascii").splitlines()
    for line in lines[1:]:
        interface, destination, gateway, flags, _, _, metric, mask, *_ = line.split()
        if destination == mask == "00000000" and int(flags, 16) & 1:
            routes.append((int(metric), interface, gateway))
    if not routes:
        return {}

    _, interface, gateway_hex = min(routes)
    gateway = IPv4Address(int(gateway_hex, 16).to_bytes(4, sys.byteorder))
    addresses = [
        address
        for address in psutil.net_if_addrs().get(interface, ())
        if address.family == socket.AF_INET
    ]
    network = {} if gateway.is_unspecified else {"gateway": str(gateway)}
    if len(addresses) == 1:
        address = addresses[0]
    else:
        address = next(
            (
                address
                for address in addresses
                if address.netmask
                and gateway
                in IPv4Network((address.address, address.netmask), strict=False)
            ),
            None,
        )
    if address is not None:
        network["ip"] = address.address
        if address.netmask:
            network["netmask"] = address.netmask
    return network
