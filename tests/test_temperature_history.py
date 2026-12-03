import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from matplotlib.figure import Figure

from telemetry import fetch_event_history, fetch_sample_history
from temperature_history import MINUTE_MS, TemperatureChart, TemperatureHistory, smooth_points


NODE = "02:00:00:00:00:01"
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

    def test_remote_chart_keeps_local_relay_history_without_duplicates(self):
        on = {"sequence": 0, "uptime_s": 30, "utc_s": BASE_UTC_S, "code": "RELAY_ON", "reason": "pid_pulse"}
        off = {**on, "sequence": 1, "utc_s": BASE_UTC_S + 10, "code": "RELAY_OFF", "reason": "pid_idle"}
        self.history.import_page("192.0.2.10", None, page(1, 0, 0, 1, [on]), None, "events")
        self.history.import_page("remote-esp", None, page(1, 0, 0, 2, [on, off]), None, "events")
        self.assertEqual(self.history.relay_events("remote-esp", 0, (BASE_UTC_S + 12) * 1000,
                                                  legacy_controller="192.0.2.10"),
                         [(BASE_UTC_S * 1000, "RELAY_ON", "pid_pulse"),
                          ((BASE_UTC_S + 10) * 1000, "RELAY_OFF", "pid_idle")])

    def test_estimates_include_overlapping_ranges_and_yield_to_exact_history(self):
        stamp = BASE_UTC_S * 1000
        on = (stamp - 10_000, stamp + 10_000, "RELAY_ON", stamp)
        off = (stamp + 20_000, stamp + 60_000, "RELAY_OFF", None)
        self.history.save_relay_estimates("remote-esp", [on, off])
        self.history.save_relay_estimates("remote-esp", [on, off])
        self.assertEqual(self.history.oldest_timestamp("remote-esp", []), on[0])
        self.assertEqual(self.history.relay_events("remote-esp", on[0], off[1]), [])
        self.assertEqual(self.history.relay_estimates("remote-esp", on[0], off[1]), [on, off])
        self.assertEqual(self.history.relay_estimates("remote-esp", stamp + 40_000, stamp + 45_000), [off])
        self.assertEqual(self.history.relay_estimates("other-esp", on[0], off[1]), [])

        recorded_off = {"sequence": 0, "uptime_s": 30, "utc_s": BASE_UTC_S + 30,
                        "code": "RELAY_OFF", "reason": "setpoint_met"}
        self.history.import_page("192.0.2.10", None, page(1, 0, 0, 1, [recorded_off]), None, "events")
        self.assertEqual(self.history.relay_estimates("remote-esp", on[0], off[1],
                                                     legacy_controller="192.0.2.10"), [on])

    def test_plot_draws_estimated_range_without_inventing_a_timestamp(self):
        stamp = BASE_UTC_S * 1000
        axes = Figure().add_subplot()
        legend = []
        chart = SimpleNamespace(axes=axes, date_number=lambda ms: ms - stamp, estimates=[
            (stamp, stamp + 30_000, "RELAY_ON", stamp + 25_000),
            (stamp + 60_000, stamp + 90_000, "RELAY_OFF", None),
        ])
        TemperatureChart.draw_relay_estimates(chart, legend)
        self.assertEqual([entry[1] for entry in legend], ["Оценка ВКЛ", "Оценка ВЫКЛ"])
        self.assertEqual(len(axes.patches), 2)
        self.assertEqual(len(axes.lines), 1)
        self.assertEqual(list(axes.lines[0].get_xdata()), [25_000])

    def test_cutoff_preserves_boundary_and_prevents_reimport(self):
        cutoff_ms = BASE_UTC_S * 1000
        samples = [sample(0, 10, BASE_UTC_S - 1), sample(1, 11, BASE_UTC_S), sample(2, 41, BASE_UTC_S + 30)]
        events = [{**row, "code": "RELAY_ON", "reason": "pid_pulse"} for row in samples]
        self.history.import_page("esp", None, page(1, 0, 0, 3, samples), None)
        self.history.import_page("esp", None, page(1, 0, 0, 3, events), None, "events")
        old_estimate = (cutoff_ms - 1000, cutoff_ms + 500, "RELAY_OFF", None)
        new_estimate = (cutoff_ms, cutoff_ms + 10_000, "RELAY_OFF", None)
        self.history.save_relay_estimates("esp", [old_estimate, new_estimate])
        self.assertEqual(self.history.discard_before(cutoff_ms), (1, 2))

        reopened = TemperatureHistory(self.path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.cutoff_ms(), cutoff_ms)
        self.assertFalse(reopened.import_page("esp", (1, 3), page(2, 0, 0, 1, samples[:1]), None))
        self.assertFalse(reopened.import_page("esp", (1, 3), page(2, 0, 0, 1, events[:1]), None, "events"))
        live = {"node_id": NODE, "sequence": 101, "status": "fresh", "age_ms": 1000,
                "temperature_centi_c": 2210, "humidity_centi_pct": 5500}
        self.assertFalse(reopened.record([live], cutoff_ms))
        self.assertEqual(reopened.series([NODE], 0, cutoff_ms + MINUTE_MS)[NODE],
                         [(cutoff_ms, 2210), (cutoff_ms + 30_000, 2210)])
        self.assertEqual(reopened.series([NODE], 0, cutoff_ms + MINUTE_MS, "humidity")[NODE], [])
        relay = reopened.relay_events("esp", 0, cutoff_ms + MINUTE_MS)
        self.assertEqual([row[0] for row in relay], [cutoff_ms, cutoff_ms + 30_000])
        reopened.save_relay_estimates("esp", [old_estimate])
        self.assertEqual(reopened.relay_estimates("esp", 0, cutoff_ms + MINUTE_MS), [new_estimate])

    def test_plot_interpolates_between_humidity_samples_outside_view(self):
        rows = [
            {**sample(0, 0, BASE_UTC_S), "humidity_centi_pct": 3300},
            sample(1, 60, BASE_UTC_S + 60),
            {**sample(2, 300, BASE_UTC_S + 300), "humidity_centi_pct": 4300},
        ]
        self.history.import_page("esp", None, page(1, 0, 0, 3, rows), None)
        start, end = (BASE_UTC_S + 120) * 1000, (BASE_UTC_S + 180) * 1000
        self.assertEqual(self.history.series([NODE], start, end, "humidity")[NODE], [])
        points = self.history.series([NODE], start, end, "humidity", chart_padding_ms=0)[NODE]
        self.assertEqual(points, [(BASE_UTC_S * 1000, 3300), ((BASE_UTC_S + 300) * 1000, 4300)])

        axes = Figure().add_subplot()
        axes.set_xlim(start, end)
        chart = SimpleNamespace(visible_series={}, date_number=lambda stamp: stamp)
        key, values = ("humidity", NODE, "raw"), []
        TemperatureChart.draw_series(chart, axes, key, points, "Датчик", "green", "-", values)
        self.assertEqual(axes.collections[0].get_segments()[0].tolist(),
                         [[BASE_UTC_S * 1000, 33], [(BASE_UTC_S + 300) * 1000, 43]])
        self.assertEqual(values, [37, 39])
        self.assertEqual(chart.visible_series[key][2], [])

    def test_chart_scales_each_measurement_independently_on_shared_time_axis(self):
        axes = Figure().add_subplot()
        axes.set_xlim(0, 100)
        chart = SimpleNamespace(axes=axes, hidden=set(), visible_series={}, series_axes={},
                                date_number=lambda stamp: stamp, names={NODE: "Комната"},
                                configure_series_axis=TemperatureChart.configure_series_axis)
        chart.draw_series = TemperatureChart.draw_series.__get__(chart)
        nodes = [NODE, "02:00:00:00:00:02"]
        legend = []
        TemperatureChart.draw_metric(chart, "temperature", {nodes[0]: [(0, 2200), (100, 2300)],
                                                               nodes[1]: [(0, 5600), (100, 6200)]}, 0, {}, legend)
        TemperatureChart.draw_metric(chart, "humidity", {nodes[0]: [(0, 4100), (100, 4300)],
                                                            nodes[1]: []}, 0, {}, legend)

        room, radiator, humidity = chart.series_axes.values()
        self.assertEqual([axis.get_xlim() for axis in (room, radiator, humidity)], [axes.get_xlim()] * 3)
        self.assertLess(room.get_ylim()[1], humidity.get_ylim()[0])
        self.assertLess(humidity.get_ylim()[1], radiator.get_ylim()[0])
        self.assertEqual(room.yaxis.get_ticks_position(), "left")
        self.assertEqual(humidity.yaxis.get_ticks_position(), "right")
        colors = [axis.lines[0].get_color() for axis in (room, radiator, humidity)]
        self.assertEqual(len(set(colors)), 3)
        self.assertEqual([entry[2] for entry in legend[:3]], colors)
        self.assertNotIn(("humidity", nodes[1]), chart.series_axes)

    def test_smoothing_uses_time_windows_and_restarts_after_gap(self):
        points = [(0, 2100), (30_000, 2500), (90_000, 2200), (150_000, 2300), (250_000, 1900)]
        self.assertEqual(list(smooth_points(points, 2 * MINUTE_MS)),
                         [(0, 2100), (30_000, 2300), (90_000, 6800 / 3), (150_000, 7000 / 3), (250_000, 1900)])
        self.assertEqual(list(smooth_points(points, 5 * MINUTE_MS, method="median")),
                         [(0, 2100), (30_000, 2300), (90_000, 2200), (150_000, 2250), (250_000, 1900)])
        self.assertEqual(list(smooth_points(points, 150_000, method="median", start_ms=90_000)),
                         [(90_000, 2200), (150_000, 2250), (250_000, 1900)])

    def test_gaussian_filter_gives_recent_measurements_more_weight(self):
        points = [(0, 2000), (MINUTE_MS, 2600), (3 * MINUTE_MS, 2300)]
        result = list(smooth_points(points, MINUTE_MS, method="gaussian"))
        self.assertEqual(result[0], (0, 2000))
        self.assertGreater(result[1][1], 2590)
        self.assertLess(result[1][1], 2600)
        self.assertEqual(result[2], (3 * MINUTE_MS, 2300))

    def test_local_regression_preserves_linear_trend_at_uneven_intervals(self):
        points = [(0, 2000), (30_000, 2030), (75_000, 2075), (180_000, 2300)]
        result = list(smooth_points(points, 2 * MINUTE_MS, method="linear"))
        for (stamp, actual), (expected_stamp, expected) in zip(result, points, strict=True):
            self.assertEqual(stamp, expected_stamp)
            self.assertAlmostEqual(actual, expected)

    def test_hampel_filter_replaces_an_isolated_spike(self):
        points = [(index * 30_000, value) for index, value in enumerate((2000, 2001, 1999, 2000, 2900, 2002))]
        points.append((300_000, 2900))
        result = list(smooth_points(points, 2 * MINUTE_MS, method="hampel"))
        self.assertEqual(result[:4], points[:4])
        self.assertEqual(result[4], (120_000, 2000))
        self.assertEqual(result[5:], points[5:])


if __name__ == "__main__":
    unittest.main()
