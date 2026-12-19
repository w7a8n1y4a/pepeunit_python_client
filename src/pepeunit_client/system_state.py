import math
import os
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address, ip_address
from pathlib import Path
from typing import Any

try:
    import psutil
except ImportError:
    psutil = None

_IPAddress = IPv4Address | IPv6Address


@dataclass(frozen=True)
class _Route:
    family: socket.AddressFamily
    gateway: _IPAddress | None
    interface: str | None = None
    source: IPv4Address | None = None
    host_addresses: frozenset[IPv6Address] | None = None


def collect_system_state(
    tag_version: str, env_path: Path, started_at_ns: int
) -> dict[str, Any]:
    state_time = {}
    uptime = (time.monotonic_ns() - started_at_ns) // 1_000_000
    if uptime >= 0:
        state_time["uptime"] = uptime
    current_datetime = time.time_ns() // 1_000_000
    if current_datetime >= 0:
        state_time["current_datetime"] = current_datetime
    state: dict[str, Any] = {"pu_tag_version": tag_version}
    if state_time:
        state["time"] = state_time
    memory: dict[str, int] = {}
    try:
        storage = shutil.disk_usage(env_path.parent)
    except (OSError, NotImplementedError):
        pass
    else:
        if storage.total > 0 and 0 <= storage.free <= storage.total:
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
            if frequency:
                hertz = frequency.current * 1_000_000
                if math.isfinite(hertz) and hertz >= 1:
                    cpu["frequency"] = round(hertz)

        network = _network_state()
        if network:
            state["network"] = network

    if memory:
        state["memory"] = memory
    if cpu:
        state["cpu"] = cpu
    return state


def _linux_route(family: socket.AddressFamily) -> _Route | None:
    path = "/proc/net/route" if family == socket.AF_INET else "/proc/net/ipv6_route"
    try:
        lines = Path(path).read_text(encoding="ascii", errors="replace").splitlines()
    except OSError:
        return None
    routes = []
    for line in lines:
        fields = line.split()
        try:
            if family == socket.AF_INET:
                interface, destination, gateway, flags, _, _, metric, mask, *_ = fields
                if destination != mask or destination != "00000000":
                    continue
                address = IPv4Address(int(gateway, 16).to_bytes(4, sys.byteorder))
                priority = int(metric)
            else:
                (
                    destination,
                    prefix,
                    _,
                    source_prefix,
                    gateway,
                    metric,
                    _,
                    _,
                    flags,
                    interface,
                ) = fields
                if prefix != "00" or source_prefix != "00" or int(destination, 16):
                    continue
                address = IPv6Address(int(gateway, 16))
                priority = int(metric, 16)
            route_flags = int(flags, 16)
        except (ValueError, OverflowError):
            continue
        # Linux marks default reject/fallback entries even with no usable route.
        if route_flags & 1 and not route_flags & 0x200:
            routes.append((priority, _Route(family, address, interface)))
    return min(routes, key=lambda entry: entry[0])[1] if routes else None


def _read_routes(command: list[str]) -> str:
    try:
        return subprocess.check_output(
            command,
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
            timeout=0.5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return ""


def _bsd_route(family: socket.AddressFamily) -> _Route | None:
    flag = "-inet" if family == socket.AF_INET else "-inet6"
    fields = dict(
        line.strip().split(":", 1)
        for line in _read_routes(
            ["/sbin/route", "-n", "get", flag, "default"]
        ).splitlines()
        if ":" in line
    )
    interface = fields.get("interface", "").strip()
    if not interface:
        return None
    return _Route(family, _ip(fields.get("gateway", "").strip()), interface)


def _windows_route() -> _Route | None:
    executable = (
        Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "route.exe"
    )
    routes = []
    for line in _read_routes([str(executable), "PRINT", "-4"]).splitlines():
        fields = line.split()
        if len(fields) < 5 or fields[:2] != ["0.0.0.0", "0.0.0.0"]:
            continue
        source = _ip(fields[-2])
        if not isinstance(source, IPv4Address) or source.is_unspecified:
            continue
        try:
            priority = int(fields[-1])
        except ValueError:
            continue
        gateway = _ip(fields[2])
        routes.append((priority, _Route(socket.AF_INET, gateway, source=source)))
    if routes:
        return min(routes, key=lambda entry: entry[0])[1]
    return _windows_ipv6_route(executable)


def _windows_ipv6_route(executable: Path) -> _Route | None:
    routes = []
    host_addresses: dict[str, set[IPv6Address]] = {}
    for line in _read_routes([str(executable), "PRINT", "-6"]).splitlines():
        fields = line.split()
        if len(fields) < 4 or not fields[0].isdecimal() or not fields[1].isdecimal():
            continue
        index, metric, destination, next_hop, *_ = fields
        gateway = _ip(next_hop)
        if destination == "::/0":
            routes.append((int(metric), index, gateway))
        elif destination.endswith("/128") and gateway is None:
            address = _ip(destination.removesuffix("/128"))
            if isinstance(address, IPv6Address):
                host_addresses.setdefault(index, set()).add(address)
    if not routes:
        return None
    _, index, gateway = min(routes, key=lambda entry: entry[0])
    return _Route(
        socket.AF_INET6,
        gateway,
        host_addresses=frozenset(host_addresses.get(index, ())),
    )


def _default_route() -> _Route | None:
    if sys.platform == "win32":
        return _windows_route()
    if sys.platform == "linux":
        return _linux_route(socket.AF_INET) or _linux_route(socket.AF_INET6)
    if sys.platform.startswith(("darwin", "freebsd", "openbsd", "netbsd")):
        return _bsd_route(socket.AF_INET) or _bsd_route(socket.AF_INET6)
    return None


def _ip(value: str | None) -> _IPAddress | None:
    if value:
        try:
            return ip_address(value.split("%", 1)[0])
        except ValueError:
            pass
    return None


def _network_state() -> dict[str, str]:
    route = _default_route()
    gateway = route.gateway if route else None
    network = {}
    if gateway is not None and not gateway.is_unspecified:
        network["gateway"] = str(gateway)
    if route and route.source is not None:
        network["ip"] = str(route.source)
    try:
        interfaces = psutil.net_if_addrs()
        if not route:
            active = psutil.net_if_stats()
            interfaces = {
                name: addresses
                for name, addresses in interfaces.items()
                if name in active and active[name].isup
            }
        elif route.interface is not None:
            interfaces = {route.interface: interfaces.get(route.interface, ())}
    except (OSError, NotImplementedError, psutil.Error):
        return network

    families = (route.family,) if route else (socket.AF_INET, socket.AF_INET6)
    for family in families:
        addresses = []
        for interface in interfaces.values():
            for address in interface:
                if address.family != family:
                    continue
                ip = _ip(address.address)
                if ip is None or ip.is_loopback or ip.is_unspecified or ip.is_multicast:
                    continue
                if route and route.source is not None and ip != route.source:
                    continue
                if (
                    route
                    and route.host_addresses is not None
                    and ip not in route.host_addresses
                ):
                    continue
                mask = _ip(address.netmask)
                addresses.append(
                    (ip, mask if mask and ip.version == mask.version else None)
                )

        if len(addresses) > 1 and family == socket.AF_INET6:
            non_local = [(ip, mask) for ip, mask in addresses if not ip.is_link_local]
            addresses = non_local or addresses
        if len(addresses) > 1 and gateway is not None:
            subnet = [
                (ip, mask)
                for ip, mask in addresses
                if mask is not None
                and ip.version == gateway.version
                and (int(ip) & int(mask)) == (int(gateway) & int(mask))
            ]
            addresses = subnet or addresses
        if len(addresses) == 1:
            ip, mask = addresses[0]
            network["ip"] = str(ip)
            if mask is not None:
                network["netmask"] = str(mask)
            break
    return network
