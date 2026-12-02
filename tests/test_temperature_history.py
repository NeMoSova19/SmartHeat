import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from telemetry import fetch_event_history, fetch_sample_history
from temperature_history import TemperatureHistory


NODE = "50:F8:AD:00:00:01"
BASE_UTC_S = 1_796_175_000


def sample(sequence, uptime_s, utc_s, temperature=2210):
    return {
        "node_id": NODE, "sequence": sequence, "packet_sequence": sequence + 100,
        "uptime_s": uptime_s, "utc_s": utc_s, "temperature_centi_c": temperature,
    }


def page(boot_id, oldest, start, head, records):
    return {"boot_id": boot_id, "oldest": oldest, "next": start + len(records), "head": head, "records": records}


class TemperatureHistoryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "history.sqlite3"
        self.history = TemperatureHistory(self.path)
        self.addCleanup(self.history.close)

    def test_backfill_without_duplicate_live_points(self):
        latest_ms = (BASE_UTC_S + 60) * 1000
        self.history.record([{"node_id": NODE, "sequence": 102, "status": "fresh",
                              "age_ms": 200, "temperature_centi_c": 2210}], latest_ms + 700)
        initial = page(1, 0, 0, 3, [sample(0, 0, None), sample(1, 30, BASE_UTC_S + 30, None)])
        later = page(1, 0, 2, 3, [sample(2, 60, BASE_UTC_S + 60)])
        self.assertTrue(self.history.import_page("esp", None, initial, BASE_UTC_S * 1000))
        self.assertFalse(self.history.import_page("esp", (1, 2), later, None))
        self.assertFalse(self.history.import_page("esp", (1, 2), later, None))
        reopened = TemperatureHistory(self.path)
        try:
            self.assertEqual(reopened.controller_cursor("esp"), (1, 3))
            self.assertEqual(reopened.series([NODE], 0, latest_ms + 1000)[NODE],
                             [(BASE_UTC_S * 1000, 2210), (latest_ms + 500, 2210)])
        finally:
            reopened.close()

    def test_boot_change_reads_oldest_available_record(self):
        initial = page(1, 0, 0, 1, [sample(0, 1, BASE_UTC_S)])
        self.history.import_page("esp", None, initial, None)
        self.history.import_page("esp", (1, 1), page(1, 0, 1, 2, [sample(1, 2, BASE_UTC_S + 1)]), None)
        result = page(2, 1, 1, 2, [sample(1, 60, BASE_UTC_S + 120)])
        with patch("telemetry.request_json", side_effect=[page(2, 1, 2, 2, []), result]) as request:
            self.assertEqual(fetch_sample_history("esp", (1, 2)), (result, None))
            self.assertEqual(request.call_args.args, ("esp", "history?from=0"))
        self.assertTrue(self.history.import_page("esp", (1, 2), result, None))
        self.assertEqual(self.history.controller_cursor("esp"), (2, 2))
        self.assertEqual(len(self.history.series([NODE], 0, (BASE_UTC_S + 200) * 1000)[NODE]), 3)

    def test_unsynced_sample_uses_matching_boot_uptime(self):
        result = page(1, 0, 0, 1, [sample(0, 5, None)])
        with patch("telemetry.request_json", side_effect=[result, {"uptime_ms": 30_000}, result]), \
                patch("telemetry.time.time_ns", return_value=(BASE_UTC_S + 30) * 1_000_000_000):
            self.assertEqual(fetch_sample_history("esp", None), (result, BASE_UTC_S * 1000))
        with patch("telemetry.request_json", side_effect=[result, {"uptime_ms": 30_000}, {"boot_id": 2}]):
            with self.assertRaises(ValueError):
                fetch_sample_history("esp", None)

    def test_invalid_page_keeps_cursor(self):
        with self.assertRaises(ValueError):
            self.history.import_page("esp", None, page(1, 0, 0, 2, [sample(1, 15, BASE_UTC_S)]), None)
        self.assertIsNone(self.history.controller_cursor("esp"))

    def test_backfills_humidity_in_old_database_without_losing_temperatures(self):
        old_path = self.path.with_name("old_history.sqlite3")
        existing_ms = BASE_UTC_S * 1000 + 500
        with sqlite3.connect(old_path) as old:
            old.execute("CREATE TABLE temperatures (node_id TEXT, received_ms INTEGER, sequence INTEGER, "
                        "temperature_centi_c INTEGER, PRIMARY KEY (node_id, received_ms))")
            old.execute("INSERT INTO temperatures VALUES (?, ?, ?, ?)", (NODE, existing_ms, 100, 2210))
            old.execute("INSERT INTO temperatures VALUES (?, ?, ?, ?)", (NODE, existing_ms - 30_000, 99, 2200))
            old.execute("CREATE TABLE sample_history_cursors (controller TEXT, boot_id INTEGER, next_sequence INTEGER)")
            old.execute("INSERT INTO sample_history_cursors VALUES ('esp', 1, 1)")
        old.close()

        migrated = TemperatureHistory(old_path)
        self.addCleanup(migrated.close)
        self.assertIsNone(migrated.controller_cursor("esp"))
        history_row = {**sample(0, 20, BASE_UTC_S), "humidity_centi_pct": 5442}
        self.assertTrue(migrated.import_page("esp", None, page(1, 0, 0, 1, [history_row]), None))
        sensor = {"node_id": NODE, "sequence": 101, "status": "fresh", "age_ms": 0,
                  "temperature_centi_c": 2215, "humidity_centi_pct": 0}
        self.assertTrue(migrated.record([sensor], existing_ms + 30_000))
        self.assertFalse(migrated.record([sensor], existing_ms + 31_000))
        self.assertEqual(migrated.series([NODE], 0, existing_ms + 60_000)[NODE],
                         [(existing_ms - 30_000, 2200), (existing_ms, 2210), (existing_ms + 30_000, 2215)])
        self.assertEqual(migrated.series([NODE], 0, existing_ms + 60_000, "humidity")[NODE],
                         [(existing_ms, 5442), (existing_ms + 30_000, 0)])

    def test_imports_relay_edges_across_boots_with_separate_cursor(self):
        rows = [
            {"sequence": 0, "uptime_s": 30, "utc_s": None, "code": "RELAY_ON", "reason": "pid_pulse"},
            {"sequence": 1, "uptime_s": 45, "utc_s": BASE_UTC_S + 45, "code": "CLOCK_SYNC"},
            {"sequence": 2, "uptime_s": 60, "utc_s": BASE_UTC_S + 60, "code": "RELAY_OFF", "reason": "pid_idle"},
        ]
        initial = page(1, 0, 0, 3, rows)
        with patch("telemetry.request_json", return_value=initial) as request:
            self.assertEqual(fetch_event_history("esp", None), (initial, BASE_UTC_S * 1000))
            request.assert_called_once_with("esp", "events?from=0")
        self.assertTrue(self.history.import_page("esp", None, initial, BASE_UTC_S * 1000, "events"))
        self.assertFalse(self.history.import_page("esp", None, initial, BASE_UTC_S * 1000, "events"))
        self.assertIsNone(self.history.controller_cursor("esp"))
        second_boot = page(2, 0, 0, 1, [{**rows[0], "utc_s": BASE_UTC_S + 90}])
        self.assertTrue(self.history.import_page("esp", (1, 3), second_boot, None, "events"))
        self.assertEqual(self.history.relay_events("esp", (BASE_UTC_S + 31) * 1000, (BASE_UTC_S + 100) * 1000),
                         [((BASE_UTC_S + 60) * 1000, "RELAY_OFF", "pid_idle"),
                          ((BASE_UTC_S + 90) * 1000, "RELAY_ON", "pid_pulse")])
        self.assertEqual(self.history.relay_events("another-esp", 0, (BASE_UTC_S + 100) * 1000), [])


if __name__ == "__main__":
    unittest.main()
