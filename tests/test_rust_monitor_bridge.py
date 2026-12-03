from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from tools.rust_monitor_bridge import ControllerError, Session


CONTROLLER = "a" * 32
OTHER = "b" * 32


class RustMonitorBridgeTest(unittest.TestCase):
    def setUp(self):
        self.session = Session()
        self.client = Mock()
        self.session.remote = self.client
        self.args = {"controller": CONTROLLER}
        self.snapshot = {
            "id": CONTROLLER, "online": True, "full_api": True, "observed_ms": 1,
            "telemetry": {"satellites": [], "heating": {
                "enabled": False, "mode": "relay_auto", "setpoint_centi_c": 2175, "hysteresis_centi_c": 35,
            }},
        }
        self.client.call.return_value = self.snapshot
        self.session.poll(self.args)

    def test_enable_requires_confirmation_for_both_firmware_versions(self):
        for full_api in (False, True):
            with self.subTest(full_api=full_api):
                self.snapshot["full_api"] = full_api
                with self.assertRaisesRegex(ControllerError, "confirmation_required"):
                    self.session.heat({**self.args, "enabled": True}, "heat_toggle")
        self.client.controller_request.assert_not_called()
        self.client.set_enabled.assert_not_called()

    def test_toggle_uses_fresh_settings_and_checks_controller_response(self):
        self.snapshot["telemetry"]["heating"]["setpoint_centi_c"] = 2300
        settings = {"enabled": False, "setpoint_centi_c": 2300, "hysteresis_centi_c": 35}
        self.client.controller_request.return_value = settings
        self.assertEqual(self.session.heat({**self.args, "enabled": False}, "heat_toggle"), settings)
        self.client.controller_request.assert_called_once_with(CONTROLLER, "heating", "PUT", settings)
        self.client.controller_request.return_value = {**settings, "enabled": True}
        with self.assertRaises(ValueError):
            self.session.heat({**self.args, "enabled": False}, "heat_toggle")

    def test_switching_target_or_disconnection_blocks_write(self):
        with self.assertRaisesRegex(ControllerError, "controller_offline"):
            self.session.heat({"controller": OTHER, "enabled": False}, "heat_toggle")
        self.client.call.return_value = {**self.snapshot, "online": False}
        with self.assertRaisesRegex(ControllerError, "controller_offline"):
            self.session.heat({**self.args, "enabled": False}, "heat_toggle")
        self.client.controller_request.assert_not_called()

    def test_ota_uses_validated_bytes_and_requires_confirmation(self):
        status = {"online": True, "device": {"ready": True}, "job": None}
        self.client.call.side_effect = lambda endpoint: status if endpoint.endswith("/ota") else self.snapshot
        with TemporaryDirectory() as directory:
            path = Path(directory) / "controller.bin"
            original = b"\xe9" + bytes(300)
            path.write_bytes(original)
            path.with_suffix(".bin.sig").write_text("12" * 8, encoding="ascii")
            prepared = self.session.ota({**self.args, "path": str(path)}, "ota_prepare", Mock())
            self.assertEqual(prepared["size"], len(original))
            path.write_bytes(b"changed")
            with patch("tools.rust_monitor_bridge.send_image") as send:
                with self.assertRaisesRegex(ControllerError, "confirmation_required"):
                    self.session.ota(self.args, "ota_start", Mock())
                send.assert_not_called()
                self.session.ota({**self.args, "confirmed": True}, "ota_start", Mock())
                self.assertEqual(send.call_args.args[2], original)
                self.assertEqual(send.call_args.args[3]["sha256"], prepared["sha256"])
                with self.assertRaisesRegex(ControllerError, "confirmation_required"):
                    self.session.ota({**self.args, "confirmed": True}, "ota_start", Mock())
                send.assert_called_once()

    def test_server_history_preserves_age_and_nullable_readings(self):
        sensor = {"node_id": "SATELLITE", "status": "waiting", "temperature_centi_c": 2000,
                  "humidity_centi_pct": None, "age_ms": None, "sequence": 0}
        self.client.call.return_value = [{"observed_ms": 101, "telemetry": {"satellites": [sensor]}}]
        result = self.session.run("day", {**self.args, "cursor": 100}, Mock())
        self.assertEqual(result, {"rows": [(101, "SATELLITE", None, 2000, None)], "cursor": 101, "more": False})
        with self.assertRaises(ValueError):
            self.session.run("day", {**self.args, "cursor": 101}, Mock())

    def test_busy_controller_retries_reads_only(self):
        busy = ControllerError(409, "controller_busy")
        self.client.controller_request.side_effect = [busy, {"pid": True}]
        with patch("tools.rust_monitor_bridge.time.sleep"):
            self.assertEqual(self.session.request(CONTROLLER, "regulation"), {"pid": True})
        self.assertEqual(self.client.controller_request.call_count, 2)
        self.client.controller_request.reset_mock(side_effect=True)
        self.client.controller_request.side_effect = busy
        with self.assertRaisesRegex(ControllerError, "controller_busy"):
            self.session.request(CONTROLLER, "regulation", {"pid": True})
        self.client.controller_request.assert_called_once()
