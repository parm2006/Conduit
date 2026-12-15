import unittest
from types import SimpleNamespace

from app.browser_handoff.endpoint import BrowserHandoffEndpoint


class FakeDesktop:
    def __init__(self):
        self.on_capability = None
        self.on_result = None
        self.requests = []

    def submit_receiver_request(self, browser_instance_id, request):
        self.requests.append((browser_instance_id, dict(request)))
        return browser_instance_id == "browser-1"


class BrowserHandoffEndpointTests(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.desktop = FakeDesktop()
        self.endpoint = BrowserHandoffEndpoint(
            machine_id="client-1", desktop=self.desktop,
            send_control=lambda message: self.sent.append(dict(message)) or True,
        )

    def test_announces_only_opaque_capability_and_forwards_authorized_receiver_request(self):
        self.desktop.on_capability("browser-1", "epoch-1")

        self.assertEqual(self.sent, [{
            "type": "browser_handoff_capabilities", "browser_instance_id": "browser-1",
            "receiver_epoch": "epoch-1",
        }])
        self.assertTrue(self.endpoint.on_control_message({
            "type": "browser_handoff_request", "browser_instance_id": "browser-1",
            "request": {"request_id": "a" * 32},
        }))
        self.assertEqual(self.desktop.requests, [("browser-1", {"request_id": "a" * 32})])

    def test_forwards_only_result_from_live_extension_and_rejects_unknown_messages(self):
        self.desktop.on_result("browser-1", {
            "type": "browser_handoff_result", "request_id": "a" * 32,
            "route_ticket": "ticket", "receiver_epoch": "epoch-1",
            "status": "complete", "opened_count": 1, "total_count": 1, "entries": [],
        })

        self.assertEqual(self.sent[0]["type"], "browser_handoff_result")
        self.assertNotIn("url", str(self.sent[0]))
        self.assertFalse(self.endpoint.on_control_message({"type": "browser_handoff_result"}))
        self.assertFalse(self.endpoint.on_control_message({"type": "other"}))

    def test_reannounces_live_capability_after_control_lane_becomes_ready(self):
        self.desktop.on_capability("browser-1", "epoch-1")
        self.sent.clear()

        self.assertTrue(self.endpoint.announce_all())
        self.assertEqual(self.sent[0]["browser_instance_id"], "browser-1")

    def test_delivery_diagnostics_distinguish_control_and_bridge_acceptance(self):
        with self.assertLogs("app.browser_handoff.endpoint", level="INFO") as captured:
            self.desktop.on_capability("browser-1", "epoch-1")
            self.endpoint.on_control_message({
                "type": "browser_handoff_request", "browser_instance_id": "browser-1",
                "request": {"request_id": "a" * 32, "entries": [{"url": "https://private.example/"}]},
            })
            self.desktop.on_result("browser-1", {
                "type": "browser_handoff_result", "request_id": "a" * 32,
                "status": "complete", "opened_count": 1,
            })
        logs = "\n".join(captured.output)
        self.assertIn("stage=capability_sent", logs)
        self.assertIn("stage=receiver_request_received", logs)
        self.assertIn("bridge_accepted=True", logs)
        self.assertIn("stage=receiver_result_sent", logs)
        self.assertNotIn("private.example", logs)

    def test_failed_control_send_is_explicit(self):
        self.endpoint.send_control = lambda message: False
        with self.assertLogs("app.browser_handoff.endpoint", level="INFO") as captured:
            self.assertFalse(self.desktop.on_capability("browser-1", "epoch-1"))
        self.assertIn("sent=False", "\n".join(captured.output))

    def test_source_result_is_reported_not_treated_as_an_open_request(self):
        from app.server import ConduitServer
        message = {
            "type": "browser_handoff_result", "request_id": "a" * 32,
            "route_ticket": "ticket", "receiver_epoch": "epoch-1",
            "status": "complete", "opened_count": 2, "total_count": 2, "entries": [],
        }
        server = SimpleNamespace(server_machine_id="server", browser_handoff_desktop=self.desktop)
        with self.assertLogs("app.browser_handoff.endpoint", level="INFO") as captured:
            self.assertTrue(ConduitServer._send_browser_control(server, "server", message))
            self.assertTrue(self.endpoint.on_control_message(message))
        self.assertEqual(self.desktop.requests, [])
        logs = "\n".join(captured.output)
        self.assertIn("stage=transfer_result", logs)
        self.assertIn("status=complete opened=2 total=2", logs)

    def test_disconnect_revokes_capability_or_reannounces_survivor(self):
        self.desktop.on_capability("browser-1", "epoch-1")
        self.desktop.on_capability("browser-2", "epoch-2")
        self.sent.clear()

        self.desktop.on_disconnect("browser-1", "epoch-1")
        self.assertEqual(self.sent, [{
            "type": "browser_handoff_capabilities",
            "browser_instance_id": "browser-2",
            "receiver_epoch": "epoch-2",
        }])
        self.sent.clear()

        self.desktop.on_disconnect("browser-2", "epoch-2")
        self.assertEqual(self.sent, [{
            "type": "browser_handoff_capabilities_revoked",
            "browser_instance_id": "browser-2",
            "receiver_epoch": "epoch-2",
        }])

    def test_wake_message_launches_when_disconnected_or_reannounces_when_connected(self):
        woke = []
        endpoint = BrowserHandoffEndpoint(
            machine_id="client-1",
            desktop=self.desktop,
            send_control=lambda message: self.sent.append(dict(message)) or True,
            wake_browser=lambda: woke.append(True) or True,
        )
        self.desktop.has_connections = False
        self.assertTrue(endpoint.on_control_message({"type": "browser_handoff_wake"}))
        self.assertEqual(woke, [True])

        self.desktop.on_capability("browser-1", "epoch-1")
        self.desktop.has_connections = True
        self.sent.clear()
        self.assertTrue(endpoint.on_control_message({"type": "browser_handoff_wake"}))
        self.assertEqual(len(woke), 1)
        self.assertEqual(self.sent, [{
            "type": "browser_handoff_capabilities",
            "browser_instance_id": "browser-1",
            "receiver_epoch": "epoch-1",
        }])
