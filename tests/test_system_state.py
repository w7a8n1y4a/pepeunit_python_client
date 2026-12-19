import socket
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import psutil

from pepeunit_client import system_state


def address(family, ip, mask):
    return SimpleNamespace(family=family, address=ip, netmask=mask)


class SystemStateTests(unittest.TestCase):
    def test_default_state_has_v1_values_and_units(self):
        env_file = Path("data/.env")
        with (
            patch.object(system_state.time, "monotonic_ns", return_value=5_123_000_000),
            patch.object(
                system_state.time, "time_ns", return_value=1_710_000_000_123_000_000
            ),
            patch.object(
                system_state.shutil,
                "disk_usage",
                return_value=SimpleNamespace(total=512, free=128),
            ) as disk_usage,
            patch.object(system_state.os, "cpu_count", return_value=4),
            patch.object(
                psutil,
                "virtual_memory",
                return_value=SimpleNamespace(total=256, available=64),
            ),
            patch.object(
                psutil,
                "cpu_freq",
                return_value=SimpleNamespace(current=1050.5),
                create=True,
            ),
            patch.object(
                system_state, "_network_state", return_value={"ip": "192.0.2.2"}
            ),
        ):
            state = system_state.collect_system_state("v1.6.0", env_file, 5_000_000_000)

        disk_usage.assert_called_once_with(env_file.parent)
        self.assertEqual(
            state,
            {
                "pu_tag_version": "v1.6.0",
                "time": {"uptime": 123, "current_datetime": 1_710_000_000_123},
                "memory": {
                    "ram_free": 64,
                    "ram_size": 256,
                    "flash_free": 128,
                    "flash_size": 512,
                },
                "cpu": {"cores": 4, "frequency": 1_050_500_000},
                "network": {"ip": "192.0.2.2"},
            },
        )

    def test_independent_failures_leave_other_measurements_available(self):
        with (
            patch.object(system_state.time, "monotonic_ns", return_value=1_000_000),
            patch.object(system_state.time, "time_ns", return_value=-1_000_000),
            patch.object(system_state.shutil, "disk_usage", side_effect=OSError),
            patch.object(system_state.os, "cpu_count", return_value=2),
            patch.object(
                psutil,
                "virtual_memory",
                return_value=SimpleNamespace(total=256, available=0),
            ),
            patch.object(
                psutil,
                "cpu_freq",
                return_value=SimpleNamespace(current=float("inf")),
                create=True,
            ),
            patch.object(system_state, "_default_route", return_value=None),
            patch.object(psutil, "net_if_addrs", side_effect=OSError),
        ):
            state = system_state.collect_system_state("installed", Path(".env"), 0)

        self.assertEqual(
            state,
            {
                "pu_tag_version": "installed",
                "time": {"uptime": 1},
                "memory": {"ram_free": 0, "ram_size": 256},
                "cpu": {"cores": 2},
            },
        )

    def test_linux_ipv4_prefers_lowest_metric_and_address_on_gateway_subnet(self):
        gateway = int.from_bytes(socket.inet_aton("192.0.2.1"), sys.byteorder)
        routes = (
            "Iface Destination Gateway Flags RefCnt Use Metric Mask MTU Window IRTT\n"
            "unparseable\n"
            "older 00000000 00000000 0001 0 0 200 00000000 0 0 0\n"
            f"relay 00000000 {gateway:08X} 0003 0 0 100 00000000 0 0 0\n"
        )
        interfaces = {
            "relay": [
                address(socket.AF_INET, "10.42.0.5", "255.255.255.0"),
                address(socket.AF_INET, "192.0.2.42", "255.255.255.0"),
            ]
        }
        with (
            patch.object(system_state.sys, "platform", "linux"),
            patch.object(Path, "read_text", return_value=routes),
            patch.object(psutil, "net_if_addrs", return_value=interfaces),
        ):
            self.assertEqual(
                system_state._network_state(),
                {
                    "ip": "192.0.2.42",
                    "netmask": "255.255.255.0",
                    "gateway": "192.0.2.1",
                },
            )

    def test_linux_ipv6_ignores_reject_route_and_removes_scope_from_ips(self):
        def routes(path, **_):
            if path.name == "route":
                return ""
            zeros = "0" * 32
            return (
                f"{zeros} 00 {zeros} 00 {zeros} ffffffff 0 0 00200200 lo\n"
                f"{zeros} 00 {zeros} 00 fe800000000000000000000000000001 00000100 0 0 00000003 eth0\n"
            )

        interfaces = {
            "eth0": [
                address(socket.AF_INET6, "fe80::2%eth0", "ffff:ffff:ffff:ffff::"),
                address(socket.AF_INET6, "2001:db8::2", "ffff:ffff:ffff:ffff::"),
            ]
        }
        with (
            patch.object(system_state.sys, "platform", "linux"),
            patch.object(Path, "read_text", routes),
            patch.object(psutil, "net_if_addrs", return_value=interfaces),
        ):
            self.assertEqual(
                system_state._network_state(),
                {
                    "ip": "2001:db8::2",
                    "netmask": "ffff:ffff:ffff:ffff::",
                    "gateway": "fe80::1",
                },
            )

    def test_darwin_parses_default_gateway_output(self):
        routes = "   route to: default\n    gateway: 192.0.2.1\n  interface: en0\n"
        interfaces = {"en0": [address(socket.AF_INET, "192.0.2.2", "255.255.255.0")]}
        with (
            patch.object(system_state.sys, "platform", "darwin"),
            patch.object(system_state, "_read_routes", return_value=routes),
            patch.object(psutil, "net_if_addrs", return_value=interfaces),
        ):
            self.assertEqual(
                system_state._network_state(),
                {
                    "ip": "192.0.2.2",
                    "netmask": "255.255.255.0",
                    "gateway": "192.0.2.1",
                },
            )

    def test_windows_uses_the_interface_address_from_the_preferred_active_route(self):
        routes = (
            "0.0.0.0 0.0.0.0 192.0.2.1 192.0.2.2 10\n"
            "0.0.0.0 0.0.0.0 198.51.100.1 198.51.100.2 50\n"
            "0.0.0.0 0.0.0.0 203.0.113.1 1\n"
        )
        interfaces = {
            "Ethernet": [address(socket.AF_INET, "192.0.2.2", "255.255.255.0")],
            "WLAN": [address(socket.AF_INET, "198.51.100.2", "255.255.255.0")],
        }
        with (
            patch.object(system_state.sys, "platform", "win32"),
            patch.object(system_state, "_read_routes", return_value=routes),
            patch.object(psutil, "net_if_addrs", return_value=interfaces),
        ):
            self.assertEqual(
                system_state._network_state(),
                {
                    "ip": "192.0.2.2",
                    "netmask": "255.255.255.0",
                    "gateway": "192.0.2.1",
                },
            )

    def test_windows_ipv6_keeps_addresses_on_the_default_interface(self):
        routes = (
            "17 15 ::/0 fe80::1\n"
            "17 15 2001:db8:17::21/128 On-link\n"
            "19 25 2001:db8:19::21/128 On-link\n"
        )
        interfaces = {
            "Ethernet": [
                address(socket.AF_INET6, "2001:db8:17::21", "ffff:ffff:ffff:ffff::")
            ],
            "WLAN": [
                address(socket.AF_INET6, "2001:db8:19::21", "ffff:ffff:ffff:ffff::")
            ],
        }
        with (
            patch.object(system_state.sys, "platform", "win32"),
            patch.object(system_state, "_read_routes", side_effect=["", routes]),
            patch.object(psutil, "net_if_addrs", return_value=interfaces),
        ):
            self.assertEqual(
                system_state._network_state(),
                {
                    "ip": "2001:db8:17::21",
                    "netmask": "ffff:ffff:ffff:ffff::",
                    "gateway": "fe80::1",
                },
            )

    def test_network_fallback_requires_an_unambiguous_active_address(self):
        interfaces = {
            "lo": [address(socket.AF_INET, "127.0.0.1", "255.0.0.0")],
            "vlan": [address(socket.AF_INET, "192.0.2.2", "255.255.255.0")],
            "eth": [address(socket.AF_INET, "198.51.100.2", "255.255.255.0")],
        }
        statuses = {
            "lo": SimpleNamespace(isup=True),
            "vlan": SimpleNamespace(isup=True),
            "eth": SimpleNamespace(isup=False),
        }
        with (
            patch.object(system_state, "_default_route", return_value=None),
            patch.object(psutil, "net_if_addrs", return_value=interfaces),
            patch.object(psutil, "net_if_stats", return_value=statuses),
        ):
            self.assertEqual(
                system_state._network_state(),
                {
                    "ip": "192.0.2.2",
                    "netmask": "255.255.255.0",
                },
            )
            statuses["eth"].isup = True
            self.assertEqual(system_state._network_state(), {})
