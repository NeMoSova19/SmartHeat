from ipaddress import IPv4Address
import json
import os
from pathlib import Path
from queue import SimpleQueue
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from remote_client import configured_server
from telemetry_gui import Monitor, main


class DesktopConnectionTest(unittest.TestCase):
    def test_existing_shortcut_uses_provisioned_server(self):
        with TemporaryDirectory() as directory:
            profile = Path(directory) / "SmartHeat" / "controller.remote.json"
            profile.parent.mkdir()
            profile.write_text(json.dumps({
                "remote_url": "wss://smartheat.example/service/ws/device",
                "remote_key": "synthetic-controller-key",
            }), encoding="utf-8-sig")
            with patch.dict(os.environ, {"LOCALAPPDATA": directory, "SMARTHEAT_REMOTE_URL": ""}), \
                    patch.object(sys, "argv", ["telemetry_gui.py", "192.0.2.10", "--name", "aa", "Room"]), \
                    patch("telemetry_gui.show_monitor") as show:
                main()
        show.assert_called_once_with(IPv4Address("192.0.2.10"), {"AA": "Room"},
                                     "https://smartheat.example/service", allow_remote=True)

    def test_local_switch_keeps_lan_monitor(self):
        with patch.object(sys, "argv", ["telemetry_gui.py", "--local", "192.0.2.10"]), \
                patch("telemetry_gui.configured_server") as profile, patch("telemetry_gui.show_monitor") as show:
            main()
        profile.assert_not_called()
        show.assert_called_once_with(IPv4Address("192.0.2.10"), {}, None, allow_remote=False)

    def test_profile_requires_wss_device_endpoint(self):
        with TemporaryDirectory() as directory:
            profile = Path(directory) / "SmartHeat" / "controller.remote.json"
            profile.parent.mkdir()
            profile.write_text('{"remote_url": "wss://smartheat.example/other"}', encoding="utf-8")
            with patch.dict(os.environ, {"LOCALAPPDATA": directory, "SMARTHEAT_REMOTE_URL": ""}):
                self.assertIsNone(configured_server())

    def test_remote_commands_require_controller_confirmation(self):
        remote = Mock()
        remote.set_enabled.return_value = {"result": "applied"}
        remote.override.return_value = {"result": "pending"}
        monitor = SimpleNamespace(remote=remote, responses=SimpleQueue())

        Monitor.remote_network(monitor, "device", {"enabled": False}, "session")
        self.assertIsNone(monitor.responses.get_nowait()[-1])
        remote.set_enabled.assert_called_once_with("device", False, token="session")

        Monitor.remote_network(monitor, "device", {"setpoint_centi_c": None}, "session")
        self.assertIsInstance(monitor.responses.get_nowait()[-1], ValueError)
        remote.override.assert_called_once_with("device", None, token="session")
