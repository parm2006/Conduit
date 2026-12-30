import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app.configured_networks import (
    ConfiguredMember,
    ConfiguredNetwork,
    ConfiguredNetworkStore,
    build_announce_packet,
    build_challenge_packet,
    build_confirm_packet,
    deserialize_topology_for_network,
    generate_network_id,
    generate_network_key,
    generate_signing_keypair,
    serialize_topology_for_network,
    sign_auth_client,
    sign_auth_server,
    sign_enroll_bundle,
    sign_enroll_pop,
    sign_topology_sync,
    verify_announce_packet,
    verify_auth_client,
    verify_auth_server,
    verify_challenge_packet,
    verify_confirm_packet,
    verify_enroll_bundle,
    verify_enroll_pop,
    verify_topology_sync,
)
from app.display_topology import Display, DraftTopology, MachineDisplayGroup, NativeRect, PlacedMachine
from app.network_watcher import (
    ConfiguredNetworkPresenceEngine,
    discover_configured_network_server,
)
from app.server import ConduitServer
from app.machine_network import LanDiscoveryResponder
from app.self_test import _NoopClipboard, _NoopHotkeyMonitor, _NoopInputHandler
from app.network_watcher import run_network_watcher


class _MemoryProtector:
    def protect(self, data):
        return b"ENC:" + bytes(b ^ 0x5A for b in data)

    def unprotect(self, data):
        if not data.startswith(b"ENC:"):
            raise ValueError("corrupt blob")
        return bytes(b ^ 0x5A for b in data[4:])


def _free_udp_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def _make_pair(tmp_dir, port=28903):
    srv_store = ConfiguredNetworkStore(Path(tmp_dir) / "srv", protector=_MemoryProtector())
    cli_store = ConfiguredNetworkStore(Path(tmp_dir) / "cli", protector=_MemoryProtector())
    srv_priv, srv_pub = srv_store.load_or_create_signing_key()
    cli_priv, cli_pub = cli_store.load_or_create_signing_key()
    srv_fp = "a1" * 32
    cli_fp = "b2" * 32
    network = ConfiguredNetwork(
        network_id=generate_network_id(),
        name="Lab Pair",
        network_key=generate_network_key(),
        port=port,
        members=(
            ConfiguredMember("windows:srv", "DeskPC", "server", srv_pub, srv_fp, mac="AA:BB:CC:DD:EE:01"),
            ConfiguredMember("windows:cli", "Laptop", "client", cli_pub, cli_fp, mac="AA:BB:CC:DD:EE:02"),
        ),
    )
    srv_store.upsert_network(network)
    cli_store.upsert_network(network)
    return (srv_store, srv_priv, srv_pub), (cli_store, cli_priv, cli_pub), network


class ConfiguredNetworkModelAndStoreTests(unittest.TestCase):
    def test_validation_rejects_invalid_member_counts_and_roles(self):
        _, srv_pub = generate_signing_keypair()
        _, cli_pub = generate_signing_keypair()
        _, cli2_pub = generate_signing_keypair()
        _, cli3_pub = generate_signing_keypair()
        m_srv = ConfiguredMember("windows:s", "S", "server", srv_pub, "aa" * 32)
        m_c1 = ConfiguredMember("windows:c1", "C1", "client", cli_pub, "bb" * 32)
        m_c2 = ConfiguredMember("windows:c2", "C2", "client", cli2_pub, "cc" * 32)
        m_c3 = ConfiguredMember("windows:c3", "C3", "client", cli3_pub, "dd" * 32)

        valid = ConfiguredNetwork(
            network_id=generate_network_id(),
            name="Studio",
            network_key=generate_network_key(),
            port=28903,
            members=(m_srv, m_c1, m_c2),
        )
        self.assertEqual(len(valid.client_members()), 2)
        self.assertEqual(valid.local_role("windows:s"), "server")
        self.assertEqual(valid.local_role("windows:c1"), "client")
        self.assertIsNone(valid.local_role("windows:unknown"))

        # Only 1 member, 2 servers, 4 members, duplicate IDs, bad port
        for bad_kwargs in (
            dict(members=(m_srv,)),
            dict(members=(m_srv, ConfiguredMember("windows:s2", "S2", "server", cli_pub, "bb" * 32))),
            dict(members=(m_srv, m_c1, m_c2, m_c3)),
            dict(members=(m_srv, m_srv)),
            dict(port=65533),
            dict(port=0),
        ):
            kwargs = dict(
                network_id=generate_network_id(),
                name="Bad",
                network_key=generate_network_key(),
                port=28903,
                members=(m_srv, m_c1),
            )
            kwargs.update(bad_kwargs)
            with self.assertRaises(ValueError):
                ConfiguredNetwork(**kwargs)

    def test_store_roundtrip_upsert_dedup_topology_and_trigger(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfiguredNetworkStore(tmp, protector=_MemoryProtector())
            _priv, pub = store.load_or_create_signing_key()
            _priv2, pub2 = store.load_or_create_signing_key()
            self.assertEqual(pub, pub2)

            srv = MachineDisplayGroup("windows:s", "S", (Display("d1", NativeRect(0, 0, 1920, 1080), 100, 0, True),))
            cli = MachineDisplayGroup("windows:c", "C", (Display("d2", NativeRect(0, 0, 1920, 1080), 100, 0, True),))
            topo = DraftTopology(
                server_id="windows:s",
                machines=(PlacedMachine(srv, 0, 0), PlacedMachine(cli, 1, 0)),
            ).validate().validated.activate(version=3)
            topo_dict = serialize_topology_for_network(topo)

            net = ConfiguredNetwork(
                network_id=generate_network_id(),
                name="Desk",
                network_key=generate_network_key(),
                port=28903,
                members=(
                    ConfiguredMember("windows:s", "S", "server", pub, "aa" * 32),
                    ConfiguredMember("windows:c", "C", "client", generate_signing_keypair()[1], "bb" * 32),
                ),
                topology=topo_dict,
            )
            saved = store.upsert_network(net)
            raw_bytes = store.networks_path.read_bytes()
            self.assertNotIn(b"Desk", raw_bytes)
            self.assertNotIn(net.network_key.encode(), raw_bytes)

            loaded = store.load_networks()
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].network_id, saved.network_id)
            self.assertEqual(deserialize_topology_for_network(loaded[0].topology).server_id, "windows:s")

            # Upserting same server + members with a new network_id deduplicates cleanly.
            replacement = ConfiguredNetwork(
                network_id=generate_network_id(),
                name="Desk Updated",
                network_key=generate_network_key(),
                port=28903,
                members=net.members,
            )
            store.upsert_network(replacement)
            self.assertEqual(len(store.load_networks()), 1)
            self.assertEqual(store.load_networks()[0].name, "Desk Updated")

            # Role swap (same member_id_set, reversed server/client roles) also deduplicates.
            swapped_members = (
                ConfiguredMember("windows:c", "C", "server", net.members[1].public_key, net.members[1].cert_fingerprint),
                ConfiguredMember("windows:s", "S", "client", net.members[0].public_key, net.members[0].cert_fingerprint),
            )
            swapped = ConfiguredNetwork(
                network_id=generate_network_id(),
                name="Desk Swapped",
                network_key=replacement.network_key,
                port=28903,
                members=swapped_members,
            )
            store.upsert_network(swapped)
            self.assertEqual(len(store.load_networks()), 1)
            self.assertEqual(store.load_networks()[0].server_member().machine_id, "windows:c")

            # Restore original server role for subset & metadata tests.
            store.upsert_network(replacement)

            self.assertTrue(store.set_auto_connect(replacement.network_id, False))
            self.assertFalse(store.find_network(replacement.network_id).auto_connect)
            self.assertTrue(store.rename_network(replacement.network_id, "Work"))
            self.assertEqual(store.find_network(replacement.network_id).name, "Work")
            self.assertTrue(store.update_member_name(replacement.network_id, "windows:c", "NewLaptop"))
            self.assertEqual(store.find_network(replacement.network_id).member_by_id("windows:c").windows_name, "NewLaptop")
            self.assertTrue(
                store.update_member_metadata(
                    replacement.network_id,
                    "windows:c",
                    windows_name="RenamedLaptop",
                    mac="02-22-33-44-55-66",
                )
            )
            updated_member = store.find_network(replacement.network_id).member_by_id("windows:c")
            self.assertEqual(updated_member.windows_name, "RenamedLaptop")
            self.assertEqual(updated_member.mac, "02:22:33:44:55:66")
            self.assertFalse(
                store.update_member_metadata(
                    replacement.network_id,
                    "windows:c",
                    windows_name="RenamedLaptop",
                    mac="02:22:33:44:55:66",
                )
            )
            # find_subset_network matches exact and superset (up to 3 total machines)
            self.assertEqual(
                store.find_subset_network("windows:s", ["windows:c"], port=28903).network_id,
                replacement.network_id,
            )
            self.assertEqual(
                store.find_subset_network("windows:s", ["windows:c", "windows:c2"], port=28903).network_id,
                replacement.network_id,
            )
            self.assertIsNone(
                store.find_subset_network("windows:s", ["windows:c", "windows:c2", "windows:c3"], port=28903)
            )
            self.assertIsNone(store.find_subset_network("windows:c", ["windows:s"], port=28903))

            # Trigger is single-use and rejects stale entries.
            store.write_autostart_trigger(
                network_id=replacement.network_id,
                role="client",
                port=28903,
                peer_ip="192.168.1.55",
            )
            trigger = store.consume_autostart_trigger()
            self.assertEqual(trigger["role"], "client")
            self.assertEqual(trigger["peer_ip"], "192.168.1.55")
            self.assertIsNone(store.consume_autostart_trigger())

            store.write_autostart_trigger(
                network_id=replacement.network_id,
                role="server",
                port=28903,
                created_at=time.time() - 120.0,
            )
            self.assertIsNone(store.consume_autostart_trigger())
            self.assertTrue(store.remove_network(replacement.network_id))
            self.assertEqual(store.load_networks(), [])

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI test")
    def test_real_dpapi_store_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfiguredNetworkStore(tmp)
            _priv, pub = store.load_or_create_signing_key()
            self.assertEqual(len(pub), 64)
            net = ConfiguredNetwork(
                network_id=generate_network_id(),
                name="DPAPI Test",
                network_key=generate_network_key(),
                port=28903,
                members=(
                    ConfiguredMember("windows:s", "S", "server", pub, "11" * 32),
                    ConfiguredMember("windows:c", "C", "client", generate_signing_keypair()[1], "22" * 32),
                ),
            )
            store.upsert_network(net)
            self.assertNotIn(net.network_key.encode(), store.networks_path.read_bytes())
            self.assertEqual(store.load_networks()[0].network_id, net.network_id)


class ConfiguredNetworkCryptoAndPresenceTests(unittest.TestCase):
    def test_enrollment_and_auth_signatures_reject_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            (_srv_store, srv_priv, srv_pub), (_cli_store, cli_priv, cli_pub), network = _make_pair(tmp)
            attacker_priv, _attacker_pub = generate_signing_keypair()

            pop = sign_enroll_pop(
                cli_priv,
                enroll_id="e1",
                client_machine_id="windows:cli",
                client_public_key=cli_pub,
                client_cert_fp="b2" * 32,
            )
            self.assertTrue(verify_enroll_pop(
                enroll_id="e1", client_machine_id="windows:cli",
                client_public_key=cli_pub, client_cert_fp="b2" * 32, signature_b64=pop,
            ))
            self.assertFalse(verify_enroll_pop(
                enroll_id="e1", client_machine_id="windows:cli",
                client_public_key=cli_pub, client_cert_fp="cc" * 32, signature_b64=pop,
            ))

            bundle_sig = sign_enroll_bundle(srv_priv, enroll_id="e1", network=network)
            self.assertTrue(verify_enroll_bundle(
                srv_pub, enroll_id="e1", network_dict=network.to_dict(), signature_b64=bundle_sig,
            ))
            tampered = network.to_dict()
            tampered["port"] = 29000
            self.assertFalse(verify_enroll_bundle(
                srv_pub, enroll_id="e1", network_dict=tampered, signature_b64=bundle_sig,
            ))

            s_sig = sign_auth_server(
                srv_priv, network_id=network.network_id, server_cert_fp="a1" * 32,
                server_machine_id="windows:srv", client_machine_id="windows:cli",
                client_nonce="01" * 16, server_nonce="02" * 16,
            )
            self.assertTrue(verify_auth_server(
                srv_pub, s_sig, network_id=network.network_id, server_cert_fp="a1" * 32,
                server_machine_id="windows:srv", client_machine_id="windows:cli",
                client_nonce="01" * 16, server_nonce="02" * 16,
            ))
            self.assertFalse(verify_auth_server(
                srv_pub, s_sig, network_id=network.network_id, server_cert_fp="ff" * 32,
                server_machine_id="windows:srv", client_machine_id="windows:cli",
                client_nonce="01" * 16, server_nonce="02" * 16,
            ))

            bad_c_sig = sign_auth_client(
                attacker_priv, network_id=network.network_id, server_cert_fp="a1" * 32,
                server_machine_id="windows:srv", client_machine_id="windows:cli",
                client_nonce="01" * 16, server_nonce="02" * 16,
            )
            self.assertFalse(verify_auth_client(
                cli_pub, bad_c_sig, network_id=network.network_id, server_cert_fp="a1" * 32,
                server_machine_id="windows:srv", client_machine_id="windows:cli",
                client_nonce="01" * 16, server_nonce="02" * 16,
            ))

            srv = MachineDisplayGroup("windows:srv", "DeskPC", (Display("d1", NativeRect(0, 0, 1920, 1080), 100, 0, True),))
            cli = MachineDisplayGroup("windows:cli", "Laptop", (Display("d2", NativeRect(0, 0, 1920, 1080), 100, 0, True),))
            topo = DraftTopology(
                server_id="windows:srv",
                machines=(PlacedMachine(srv, 0, 0), PlacedMachine(cli, 1, 0)),
            ).validate().validated.activate(version=1)
            topo_dict = serialize_topology_for_network(topo)
            sync_sig = sign_topology_sync(
                srv_priv, network_id=network.network_id, topology_dict=topo_dict, updated_at=1234.567
            )
            self.assertTrue(
                verify_topology_sync(
                    srv_pub, network_id=network.network_id, topology_dict=topo_dict,
                    updated_at=1234.567, signature_b64=sync_sig,
                )
            )
            self.assertFalse(
                verify_topology_sync(
                    srv_pub, network_id=network.network_id, topology_dict=topo_dict,
                    updated_at=1234.568, signature_b64=sync_sig,
                )
            )
            self.assertFalse(
                verify_topology_sync(
                    cli_pub, network_id=network.network_id, topology_dict=topo_dict,
                    updated_at=1234.567, signature_b64=sync_sig,
                )
            )

    def test_udp_packets_hide_identifiers_and_block_spoofing_and_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            (srv_store, srv_priv, _srv_pub), (cli_store, cli_priv, _cli_pub), network = _make_pair(tmp)
            attacker_priv, _attacker_pub = generate_signing_keypair()

            announce, a_nonce = build_announce_packet(network, "windows:cli")
            self.assertNotIn(b"Laptop", announce)
            self.assertNotIn(b"DeskPC", announce)
            self.assertNotIn(b"AA:BB:CC", announce)
            self.assertNotIn(network.network_id.encode(), announce)
            self.assertLessEqual(len(announce), 512)

            matched = verify_announce_packet(announce, [network], "windows:srv")
            self.assertIsNotNone(matched)
            self.assertEqual(matched[1].machine_id, "windows:cli")

            challenge, c_nonce = build_challenge_packet(network, "windows:srv", srv_priv, peer_nonce=a_nonce, ready=True)
            self.assertLessEqual(len(challenge), 512)
            bad_challenge, _ = build_challenge_packet(network, "windows:srv", attacker_priv, peer_nonce=a_nonce, ready=True)
            self.assertIsNone(verify_challenge_packet(bad_challenge, network, a_nonce, "windows:cli"))
            verified_c = verify_challenge_packet(challenge, network, a_nonce, "windows:cli")
            self.assertIsNotNone(verified_c)
            self.assertTrue(verified_c[2])

            confirm, _ = build_confirm_packet(network, "windows:cli", cli_priv, peer_nonce=c_nonce)
            bad_confirm, _ = build_confirm_packet(network, "windows:cli", attacker_priv, peer_nonce=c_nonce)
            self.assertTrue(verify_confirm_packet(confirm, network, c_nonce, network.member_by_id("windows:cli")))
            self.assertFalse(verify_confirm_packet(bad_confirm, network, c_nonce, network.member_by_id("windows:cli")))

            # Replay of the exact same announce packet is dropped silently by the engine.
            replies = []
            engine = ConfiguredNetworkPresenceEngine(
                store=srv_store,
                local_machine_id="windows:srv",
                allow_loopback=True,
                enable_system_monitors=False,
            )
            self.assertTrue(engine.handle_datagram(
                announce, ("127.0.0.1", 50000), reply_send=lambda p, a: replies.append((p, a))
            ))
            self.assertEqual(len(replies), 1)
            self.assertFalse(engine.handle_datagram(
                announce, ("127.0.0.1", 50000), reply_send=lambda p, a: replies.append((p, a))
            ))
            self.assertEqual(len(replies), 1)

            # Stranger packet gets 0 bytes back.
            self.assertFalse(engine.handle_datagram(
                b'{"t":"conduit_cn_announce","n":"' + b"a" * 32 + b'","nt":"' + b"0" * 32 + b'","mt":"' + b"0" * 32 + b'","p":28903}',
                ("127.0.0.1", 50000),
                reply_send=lambda p, a: replies.append((p, a)),
            ))
            self.assertEqual(len(replies), 1)

    def test_presence_engine_zero_spam_offline_and_symmetric_wake(self):
        with tempfile.TemporaryDirectory() as tmp:
            (srv_store, _sp, _spu), (cli_store, _cp, _cpu), network = _make_pair(tmp)
            srv_port = _free_udp_port()
            cli_port = _free_udp_port()

            srv_verified = threading.Event()
            cli_verified = threading.Event()
            srv_results = []
            cli_results = []

            srv_engine = ConfiguredNetworkPresenceEngine(
                store=srv_store,
                local_machine_id="windows:srv",
                on_peer_verified=lambda n, m, ip, peer_ready=False: (
                    srv_results.append((n.network_id, m.machine_id, ip, peer_ready)),
                    srv_verified.set(),
                ),
                bind_host="127.0.0.1",
                bind_port_override=srv_port,
                peer_port_override=cli_port,
                target_host="127.0.0.1",
                allow_loopback=True,
                enable_system_monitors=False,
                burst_offsets=(0.0, 0.05, 0.1),
            )
            cli_engine = ConfiguredNetworkPresenceEngine(
                store=cli_store,
                local_machine_id="windows:cli",
                on_peer_verified=lambda n, m, ip, peer_ready=False: (
                    cli_results.append((n.network_id, m.machine_id, ip, peer_ready)),
                    cli_verified.set(),
                ),
                bind_host="127.0.0.1",
                bind_port_override=cli_port,
                peer_port_override=srv_port,
                target_host="127.0.0.1",
                allow_loopback=True,
                enable_system_monitors=False,
                burst_offsets=(0.0, 0.05, 0.1),
            )

            try:
                # Server comes online alone: burst finishes quickly and stops spamming.
                self.assertTrue(srv_engine.start(send_initial_burst=True, reason="test"))
                time.sleep(0.3)
                self.assertFalse(srv_verified.is_set())
                self.assertEqual(srv_results, [])
                # Verify burst threads exited (0 background polling).
                self.assertTrue(all(not t.is_alive() for t in srv_engine._burst_threads))

                # Later, Client arrives and sends its arrival burst -> BOTH verify mutually!
                self.assertTrue(cli_engine.start(send_initial_burst=True, reason="client_arrive"))
                self.assertTrue(srv_verified.wait(timeout=2.0))
                self.assertTrue(cli_verified.wait(timeout=2.0))
                self.assertEqual(srv_results[0][0], network.network_id)
                self.assertEqual(srv_results[0][1], "windows:cli")
                self.assertEqual(cli_results[0][0], network.network_id)
                self.assertEqual(cli_results[0][1], "windows:srv")
            finally:
                srv_engine.stop()
                cli_engine.stop()

    def test_watcher_yields_while_gui_running_and_resumes_immediately_on_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            (srv_store, _sp, _spu), _cli, network = _make_pair(tmp)
            stop = threading.Event()
            gui_state = {"running": True}
            launches = []
            started_args = []

            class FakeEngine:
                def __init__(self, **_kw):
                    self.running = False
                    self.suppressed = []

                def suppress_network(self, nid, secs):
                    self.suppressed.append((nid, secs))

                def start(self, *, send_initial_burst=True, reason=""):
                    self.running = True
                    started_args.append((send_initial_burst, reason))
                    return True

                def stop(self):
                    self.running = False

            fake_holder = {}

            def _factory(**kw):
                eng = FakeEngine(**kw)
                fake_holder["eng"] = eng
                return eng

            with (
                patch("app.startup.acquire_watcher_marker", return_value=(123, False)),
                patch("app.startup.release_watcher_marker"),
                patch("app.network_watcher.ConfiguredNetworkPresenceEngine", side_effect=_factory),
            ):
                t = threading.Thread(
                    target=run_network_watcher,
                    kwargs=dict(
                        store=srv_store,
                        local_machine_id="windows:srv",
                        launch_gui=lambda: launches.append(True),
                        is_gui_running=lambda: gui_state["running"],
                        stop_event=stop,
                        poll_interval=0.05,
                    ),
                )
                t.start()
                time.sleep(0.1)
                self.assertEqual(started_args, [])
                gui_state["running"] = False
                time.sleep(0.15)
                stop.set()
                t.join(timeout=2.0)

            self.assertEqual(started_args, [(False, "gui_closed")])
            self.assertEqual(fake_holder["eng"].suppressed, [])
            self.assertEqual(launches, [])

    def test_client_ignores_other_client_and_server_ready_handles_multiple_clients_and_ip_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srv_store = ConfiguredNetworkStore(root / "srv", protector=_MemoryProtector())
            c1_store = ConfiguredNetworkStore(root / "c1", protector=_MemoryProtector())
            c2_store = ConfiguredNetworkStore(root / "c2", protector=_MemoryProtector())
            _sp, srv_pub = srv_store.load_or_create_signing_key()
            c1_priv, c1_pub = c1_store.load_or_create_signing_key()
            _c2p, c2_pub = c2_store.load_or_create_signing_key()
            network = ConfiguredNetwork(
                network_id=generate_network_id(),
                name="Three PCs",
                network_key=generate_network_key(),
                port=28903,
                auto_connect=False,
                members=(
                    ConfiguredMember("windows:srv", "Desk", "server", srv_pub, "a1" * 32),
                    ConfiguredMember("windows:c1", "Lap1", "client", c1_pub, "b2" * 32),
                    ConfiguredMember("windows:c2", "Lap2", "client", c2_pub, "c3" * 32),
                ),
            )
            srv_store.upsert_network(network)
            c1_store.upsert_network(network)
            c2_store.upsert_network(network)

            # Client 1 announce must be silently ignored by Client 2.
            c1_announce, c1_nonce = build_announce_packet(network, "windows:c1")
            c2_announce, c2_nonce = build_announce_packet(network, "windows:c2")
            self.assertIsNone(verify_announce_packet(c1_announce, [network], "windows:c2"))
            self.assertIsNotNone(verify_announce_packet(c1_announce, [network], "windows:srv"))
            c2_replies = []
            c2_engine = ConfiguredNetworkPresenceEngine(
                store=c2_store,
                local_machine_id="windows:c2",
                allow_loopback=True,
                enable_system_monitors=False,
            )
            self.assertFalse(
                c2_engine.handle_datagram(
                    c1_announce, ("192.168.1.20", 40000),
                    reply_send=lambda p, a: c2_replies.append((p, a)),
                    include_disabled=True,
                )
            )
            self.assertEqual(c2_replies, [])

            # Server challenge packet must also be ignored if impersonating peer client role.
            srv_engine = ConfiguredNetworkPresenceEngine(
                store=srv_store,
                local_machine_id="windows:srv",
                allow_loopback=True,
                enable_system_monitors=False,
            )
            fake_c1_challenge, _ = build_challenge_packet(
                network, "windows:c1", c1_priv, peer_nonce=c2_nonce, ready=False
            )
            self.assertIsNone(verify_challenge_packet(fake_c1_challenge, network, c2_nonce, "windows:c2"))

            # Running Server with active_network_id answers BOTH Client 1 and Client 2
            # even when auto_connect=False and back-to-back without cooldown blocking Client 2.
            handler = srv_engine.build_server_packet_handler(28903, active_network_id=network.network_id)
            srv_replies = []
            handler(c1_announce, ("192.168.1.21", 40001), lambda p, a: srv_replies.append((p, a)))
            handler(c2_announce, ("192.168.1.22", 40002), lambda p, a: srv_replies.append((p, a)))
            self.assertEqual(len(srv_replies), 2)
            c1_verified = verify_challenge_packet(srv_replies[0][0], network, c1_nonce, "windows:c1")
            c2_verified = verify_challenge_packet(srv_replies[1][0], network, c2_nonce, "windows:c2")
            self.assertIsNotNone(c1_verified)
            self.assertIsNotNone(c2_verified)
            self.assertTrue(c1_verified[2])
            self.assertTrue(c2_verified[2])

            # Confirm sent from a DIFFERENT IP than the challenged IP must be rejected.
            c1_challenge_nonce = c1_verified[1]
            c1_confirm, _ = build_confirm_packet(network, "windows:c1", c1_priv, peer_nonce=c1_challenge_nonce)
            self.assertFalse(
                srv_engine.handle_datagram(
                    c1_confirm,
                    ("192.168.1.99", 40001),
                    reply_send=lambda _p, _a: None,
                    server_ready=True,
                    server_network_ids={network.network_id},
                    include_disabled=True,
                )
            )
            self.assertTrue(
                srv_engine.handle_datagram(
                    c1_confirm,
                    ("192.168.1.21", 40001),
                    reply_send=lambda _p, _a: None,
                    server_ready=True,
                    server_network_ids={network.network_id},
                    include_disabled=True,
                )
            )

    def test_manual_disconnect_persists_per_boot_and_network_and_keeps_listener_alive(self):
        with tempfile.TemporaryDirectory() as tmp:
            (srv_store, _sp, _spu), (cli_store, _cp, _cpu), network = _make_pair(tmp)
            # Persists across store instances for identical boot_epoch & network_sig.
            srv_store.mark_manual_disconnect(network.network_id, boot_epoch=1000.0, network_sig="sig-home", marked_at=5000.0)
            reloaded = ConfiguredNetworkStore(srv_store.root, protector=_MemoryProtector())
            self.assertTrue(reloaded.is_manually_disconnected(network.network_id, boot_epoch=1005.0, network_sig="sig-home"))
            # Wi-Fi / adapter signature change automatically clears it.
            self.assertFalse(reloaded.is_manually_disconnected(network.network_id, boot_epoch=1005.0, network_sig="sig-work"))
            self.assertFalse(reloaded.manual_disconnect_path.exists())
            # Reboot (boot_epoch change > 60s) automatically clears it.
            reloaded.mark_manual_disconnect(network.network_id, boot_epoch=1000.0, network_sig="sig-home", marked_at=5000.0)
            self.assertFalse(reloaded.is_manually_disconnected(network.network_id, boot_epoch=2000.0, network_sig="sig-home"))
            # min_age_seconds keeps fresh marks intact during immediate interface churn, clears older ones.
            reloaded.mark_manual_disconnect(network.network_id, boot_epoch=1000.0, network_sig="sig-home", marked_at=5000.0)
            self.assertFalse(reloaded.clear_manual_disconnect(min_age_seconds=1.5, now=5000.5))
            self.assertTrue(reloaded.clear_manual_disconnect(min_age_seconds=1.5, now=5002.0))

            # Presence engine still binds UDP listener when all networks are manually disconnected,
            # stays silent while paused, and resumes immediately after clear_manual_disconnect().
            srv_port = _free_udp_port()
            cli_port = _free_udp_port()
            srv_verified = threading.Event()
            cli_verified = threading.Event()
            with patch("app.configured_networks.system_boot_epoch", return_value=1000.0), \
                    patch("app.configured_networks.local_network_signature", return_value="sig-home"):
                cli_store.mark_manual_disconnect(network.network_id)
                cli_engine = ConfiguredNetworkPresenceEngine(
                    store=cli_store,
                    local_machine_id="windows:cli",
                    on_peer_verified=lambda *_a, **_kw: cli_verified.set(),
                    bind_host="127.0.0.1",
                    bind_port_override=cli_port,
                    peer_port_override=srv_port,
                    target_host="127.0.0.1",
                    allow_loopback=True,
                    enable_system_monitors=False,
                    burst_offsets=(0.0,),
                )
                srv_engine = ConfiguredNetworkPresenceEngine(
                    store=srv_store,
                    local_machine_id="windows:srv",
                    on_peer_verified=lambda *_a, **_kw: srv_verified.set(),
                    bind_host="127.0.0.1",
                    bind_port_override=srv_port,
                    peer_port_override=cli_port,
                    target_host="127.0.0.1",
                    allow_loopback=True,
                    enable_system_monitors=False,
                    burst_offsets=(0.0,),
                )
                try:
                    self.assertTrue(cli_engine.start(send_initial_burst=True, reason="paused_start"))
                    self.assertTrue(srv_engine.start(send_initial_burst=True, reason="srv_ping"))
                    time.sleep(0.2)
                    self.assertFalse(cli_verified.is_set())
                    self.assertFalse(srv_verified.is_set())

                    cli_store.clear_manual_disconnect(network.network_id)
                    cli_engine.trigger_announce_burst(reason="wifi_joined")
                    self.assertTrue(cli_verified.wait(timeout=2.0))
                    self.assertTrue(srv_verified.wait(timeout=2.0))
                finally:
                    cli_engine.stop()
                    srv_engine.stop()

    def test_server_external_announce_wakes_multiple_clients_and_discover_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srv_store = ConfiguredNetworkStore(root / "srv", protector=_MemoryProtector())
            c1_store = ConfiguredNetworkStore(root / "c1", protector=_MemoryProtector())
            c2_store = ConfiguredNetworkStore(root / "c2", protector=_MemoryProtector())
            _sp, srv_pub = srv_store.load_or_create_signing_key()
            _c1p, c1_pub = c1_store.load_or_create_signing_key()
            _c2p, c2_pub = c2_store.load_or_create_signing_key()
            network = ConfiguredNetwork(
                network_id=generate_network_id(),
                name="Three PCs",
                network_key=generate_network_key(),
                port=28903,
                members=(
                    ConfiguredMember("windows:srv", "Desk", "server", srv_pub, "a1" * 32),
                    ConfiguredMember("windows:c1", "Lap1", "client", c1_pub, "b2" * 32),
                    ConfiguredMember("windows:c2", "Lap2", "client", c2_pub, "c3" * 32),
                ),
            )
            srv_store.upsert_network(network)
            c1_store.upsert_network(network)
            c2_store.upsert_network(network)

            srv_udp_port = _free_udp_port()
            c1_udp_port = _free_udp_port()
            c2_udp_port = _free_udp_port()
            c1_verified = threading.Event()
            c2_verified = threading.Event()
            c1_engine = ConfiguredNetworkPresenceEngine(
                store=c1_store,
                local_machine_id="windows:c1",
                on_peer_verified=lambda *_a, **_kw: c1_verified.set(),
                bind_host="127.0.0.1",
                bind_port_override=c1_udp_port,
                peer_port_override=srv_udp_port,
                target_host="127.0.0.1",
                allow_loopback=True,
                enable_system_monitors=False,
                burst_offsets=(0.0,),
            )
            c2_engine = ConfiguredNetworkPresenceEngine(
                store=c2_store,
                local_machine_id="windows:c2",
                on_peer_verified=lambda *_a, **_kw: c2_verified.set(),
                bind_host="127.0.0.1",
                bind_port_override=c2_udp_port,
                peer_port_override=srv_udp_port,
                target_host="127.0.0.1",
                allow_loopback=True,
                enable_system_monitors=False,
                burst_offsets=(0.0,),
            )
            srv_engine = ConfiguredNetworkPresenceEngine(
                store=srv_store,
                local_machine_id="windows:srv",
                target_host="127.0.0.1",
                allow_loopback=True,
                enable_system_monitors=False,
                burst_offsets=(0.0,),
            )
            responder = LanDiscoveryResponder(
                srv_udp_port,
                server_port=28903,
                get_machine_id=lambda: "windows:srv",
                extra_packet_handler=srv_engine.build_server_packet_handler(
                    28903, active_network_id=network.network_id
                ),
                allow_legacy_discovery=False,
                host="127.0.0.1",
            )
            stop_ev = threading.Event()
            try:
                self.assertTrue(c1_engine.start(send_initial_burst=False, reason="idle"))
                self.assertTrue(c2_engine.start(send_initial_burst=False, reason="idle"))
                self.assertTrue(responder.start())

                def _fan_out(payload, _addr):
                    responder.send_datagram(payload, ("127.0.0.1", c1_udp_port))
                    responder.send_datagram(payload, ("127.0.0.1", c2_udp_port))

                self.assertTrue(
                    srv_engine.trigger_external_announce_burst(
                        [network], _fan_out, reason="server_start", stop_event=stop_ev
                    )
                )
                self.assertTrue(c1_verified.wait(timeout=2.0))
                self.assertTrue(c2_verified.wait(timeout=2.0))

                # Client discovery finds Configured-Network-only Server (allow_legacy_discovery=False)
                ip, ready = discover_configured_network_server(
                    c1_store,
                    network,
                    "windows:c1",
                    timeout=2.0,
                    bind_host="127.0.0.1",
                    target_host="127.0.0.1",
                    peer_port_override=srv_udp_port,
                    allow_loopback=True,
                )
                self.assertEqual(ip, "127.0.0.1")
                self.assertTrue(ready)
            finally:
                stop_ev.set()
                srv_engine.stop()
                responder.stop()
                c1_engine.stop()
                c2_engine.stop()

    def test_conduit_server_start_broadcasts_configured_network_announce(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Find a free consecutive 4-port block so ConduitServer binds cleanly.
            base_port = None
            for candidate in range(36000, 38000):
                sockets = []
                try:
                    for offset in (0, 1, 2):
                        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                        s.bind(("0.0.0.0", candidate + offset))
                        sockets.append(s)
                    u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    u.bind(("0.0.0.0", candidate + 3))
                    sockets.append(u)
                    base_port = candidate
                    break
                except OSError:
                    continue
                finally:
                    for s in sockets:
                        s.close()
            self.assertIsNotNone(base_port)

            (srv_store, _sp, _spu), (cli_store, _cp, _cpu), network = _make_pair(tmp, port=base_port)
            cli_udp_port = _free_udp_port()
            cli_verified = threading.Event()
            cli_engine = ConfiguredNetworkPresenceEngine(
                store=cli_store,
                local_machine_id="windows:cli",
                on_peer_verified=lambda *_a, **_kw: cli_verified.set(),
                bind_host="127.0.0.1",
                bind_port_override=cli_udp_port,
                peer_port_override=base_port + 3,
                target_host="127.0.0.1",
                allow_loopback=True,
                enable_system_monitors=False,
                burst_offsets=(0.0,),
            )
            server = None
            with patch("app.server.windows_machine_id", return_value="windows:srv"):
                server = ConduitServer(
                    password=None,
                    port=base_port,
                    allow_password_auth=False,
                    configured_network_store=srv_store,
                    configured_network_id=network.network_id,
                )
            server._enable_cn_system_monitors = False
            server.clipboard = _NoopClipboard()
            server.input_handler = _NoopInputHandler()
            server.global_hotkey_monitor = _NoopHotkeyMonitor()
            # Route Server's broadcast onto loopback Client listener for deterministic test.
            cn_engine = server._get_cn_presence_engine()
            cn_engine.target_host = "127.0.0.1"
            cn_engine.peer_port_override = cli_udp_port
            cn_engine.allow_loopback = True
            cn_engine.burst_offsets = (0.0,)
            try:
                self.assertTrue(cli_engine.start(send_initial_burst=False, reason="idle"))
                self.assertTrue(server.start())
                self.assertTrue(cli_verified.wait(timeout=2.0))
            finally:
                if server is not None:
                    server.stop()
                cli_engine.stop()


if __name__ == "__main__":
    unittest.main()
