import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from telemetry import fetch_sample_history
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


if __name__ == "__main__":
    unittest.main()
