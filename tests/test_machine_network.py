import ipaddress
import socket
import unittest

from unittest.mock import patch

from app.machine_network import (
    LanDiscoveryResponder,
    discover_server_ip,
    is_lan_ipv4,
    mac_for_ipv4,
    normalize_mac,
    resolve_saved_machine_ip,
)


def _free_udp_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


class MacNormalizationTests(unittest.TestCase):
    def test_accepts_standard_formats_and_normalizes_uppercase_colons(self):
        self.assertEqual(normalize_mac("b8:9a:2a:12:ad:9f"), "B8:9A:2A:12:AD:9F")
        self.assertEqual(normalize_mac("cc-f4-11-5f-82-fb"), "CC:F4:11:5F:82:FB")
        self.assertEqual(normalize_mac("001122334455"), "00:11:22:33:44:55")
        self.assertEqual(normalize_mac(" 0011.2233.4455 "), "00:11:22:33:44:55")

    def test_rejects_invalid_broadcast_zero_and_multicast_macs(self):
        for bad in (
            None,
            "",
            123,
            "00:00:00:00:00:00",
            "ff:ff:ff:ff:ff:ff",
            "01:00:5e:00:00:01",  # multicast bit set
            "GG:9A:2A:12:AD:9F",
            "AA:BB:CC",
            "A:BCDEF:123456",
        ):
            self.assertIsNone(normalize_mac(bad), repr(bad))


class LanIpv4Tests(unittest.TestCase):
    def test_distinguishes_lan_unicast_from_loopback_and_special(self):
        self.assertTrue(is_lan_ipv4("192.168.4.25"))
        self.assertTrue(is_lan_ipv4("10.0.0.5"))
        self.assertTrue(is_lan_ipv4("169.254.10.20"))
        for bad in ("127.0.0.1", "0.0.0.0", "255.255.255.255", "224.0.0.1", "not-an-ip", ""):
            self.assertFalse(is_lan_ipv4(bad), repr(bad))


class SavedMachineIpResolutionTests(unittest.TestCase):
    def test_prefers_arp_match_before_last_ip_and_discovery(self):
        record = {
            "mac": "B8:9A:2A:12:AD:9F",
            "ip": "192.168.4.10",
            "port": 28903,
            "machine_id": "windows:abc",
        }
        discovered_called = []
        ip, method = resolve_saved_machine_ip(
            record,
            arp_lookup=lambda mac: ["192.168.4.99", "192.168.4.25"],
            mac_lookup=lambda candidate: "B8:9A:2A:12:AD:9F" if candidate == "192.168.4.25" else None,
            discover=lambda *a, **kw: discovered_called.append(True) or None,
        )
        self.assertEqual((ip, method), ("192.168.4.25", "arp"))
        self.assertFalse(discovered_called)

    def test_ignores_legacy_ip_and_resolves_only_via_mac_arp_or_lan_discovery(self):
        record = {"mac": "B8:9A:2A:12:AD:9F", "ip": "192.168.4.10", "port": 28903}

        self.assertEqual(
            resolve_saved_machine_ip(
                record,
                arp_lookup=lambda mac: [],
                mac_lookup=lambda candidate: "B8:9A:2A:12:AD:9F" if candidate == "192.168.4.10" else None,
                discover=lambda *a, **kw: None,
            ),
            (None, "unresolved"),
        )
        self.assertEqual(
            resolve_saved_machine_ip(
                record,
                arp_lookup=lambda mac: [],
                mac_lookup=lambda candidate: None,
                discover=lambda mac, port, machine_id=None: "192.168.4.77",
            ),
            ("192.168.4.77", "lan_discovery"),
        )
        self.assertEqual(
            resolve_saved_machine_ip(
                {"mac": "B8:9A:2A:12:AD:9F"},
                arp_lookup=lambda mac: [],
                discover=lambda *a, **kw: None,
            ),
            (None, "unresolved"),
        )

    def test_prefers_active_local_subnet_arp_candidate_first(self):
        checked = []

        def fake_mac(candidate):
            checked.append(candidate)
            return "B8:9A:2A:12:AD:9F" if candidate == "192.168.86.44" else None

        record = {"mac": "B8:9A:2A:12:AD:9F", "port": 28903}
        ip, method = resolve_saved_machine_ip(
            record,
            arp_lookup=lambda mac: ["192.168.4.40", "192.168.86.44"],
            mac_lookup=fake_mac,
            discover=lambda *a, **kw: None,
            local_adapters=lambda: [{
                "ip": "192.168.86.208",
                "mask": "255.255.255.0",
                "mac": "00:11:22:33:44:55",
                "network": ipaddress.IPv4Network("192.168.86.0/24"),
            }],
        )
        self.assertEqual((ip, method), ("192.168.86.44", "arp"))
        self.assertEqual(checked, ["192.168.86.44"])

    def test_mac_for_ipv4_prefers_arp_cache_without_blocking_sendarp(self):
        with (
            patch("app.machine_network.os.name", "nt"),
            patch("app.machine_network.cached_mac_for_ipv4", return_value="C4:CB:76:9D:F4:9D"),
            patch("app.machine_network._iphlpapi", side_effect=AssertionError("SendARP should not run on cache hit")),
        ):
            self.assertEqual(mac_for_ipv4("192.168.4.40"), "C4:CB:76:9D:F4:9D")


class LanDiscoveryRoundtripTests(unittest.TestCase):
    def test_responder_answers_matching_hash_and_pauses_cleanly(self):
        udp_port = _free_udp_port()
        responder = LanDiscoveryResponder(
            udp_port,
            server_port=28903,
            get_mac=lambda: "B8:9A:2A:12:AD:9F",
            get_machine_id=lambda: "windows:server-123",
            host="127.0.0.1",
        )
        self.assertTrue(responder.start())
        try:
            self.assertEqual(
                discover_server_ip(
                    "B8:9A:2A:12:AD:9F",
                    28903,
                    discovery_port=udp_port,
                    timeout=0.35,
                    target_host="127.0.0.1",
                    allow_loopback=True,
                ),
                "127.0.0.1",
            )
            self.assertIsNone(
                discover_server_ip(
                    "CC:F4:11:5F:82:FB",
                    28903,
                    discovery_port=udp_port,
                    timeout=0.15,
                    target_host="127.0.0.1",
                    allow_loopback=True,
                )
            )
            self.assertEqual(
                discover_server_ip(
                    None,
                    28903,
                    machine_id="windows:server-123",
                    discovery_port=udp_port,
                    timeout=0.35,
                    target_host="127.0.0.1",
                    allow_loopback=True,
                ),
                "127.0.0.1",
            )

            responder.pause()
            # Port should now be free so native UDP video can claim it exclusively.
            probe_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                probe_sock.bind(("127.0.0.1", udp_port))
            finally:
                probe_sock.close()

            self.assertTrue(responder.resume())
            self.assertEqual(
                discover_server_ip(
                    "B8:9A:2A:12:AD:9F",
                    28903,
                    discovery_port=udp_port,
                    timeout=0.35,
                    target_host="127.0.0.1",
                    allow_loopback=True,
                ),
                "127.0.0.1",
            )
        finally:
            responder.stop()
            # Late resume after stop() must stay a no-op.
            self.assertFalse(responder.resume())

    def test_responder_matches_any_local_adapter_mac(self):
        udp_port = _free_udp_port()
        responder = LanDiscoveryResponder(
            udp_port,
            server_port=28903,
            get_macs=lambda: ["AA:BB:CC:DD:EE:01", "B8:9A:2A:12:AD:9F"],
            get_machine_id=lambda: "windows:server-123",
            host="127.0.0.1",
        )
        self.assertTrue(responder.start())
        try:
            self.assertEqual(
                discover_server_ip(
                    "AA:BB:CC:DD:EE:01",
                    28903,
                    discovery_port=udp_port,
                    timeout=0.35,
                    target_host="127.0.0.1",
                    allow_loopback=True,
                ),
                "127.0.0.1",
            )
            self.assertEqual(
                discover_server_ip(
                    "B8:9A:2A:12:AD:9F",
                    28903,
                    discovery_port=udp_port,
                    timeout=0.35,
                    target_host="127.0.0.1",
                    allow_loopback=True,
                ),
                "127.0.0.1",
            )
        finally:
            responder.stop()


if __name__ == "__main__":
    unittest.main()
