from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

from history_export import export_history, parse_export_time
from temperature_history import TemperatureHistory


class HistoryExportTest(unittest.TestCase):
    def test_export_preserves_types_and_includes_boundary_rows(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / "history.sqlite3"
            destination = Path(directory) / "SmartHeat.xlsx"
            history = TemperatureHistory(database)
            start = parse_export_time("02.12.2026 04:00")
            end = parse_export_time("02.12.2026 04:00", end=True)
            try:
                for index, stamp in enumerate((start - 1, start, end, end + 1)):
                    history.record([{
                        "status": "fresh", "node_id": "A", "age_ms": 0, "sequence": index,
                        "temperature_centi_c": 2249, "humidity_centi_pct": None if stamp == end else 5424,
                    }], stamp)
                rows = [{"sequence": 0, "utc_s": start // 1000, "uptime_s": 10,
                         "code": "RELAY_ON", "reason": "pid_pulse"}]
                history.import_page("esp", None, {"boot_id": 1, "oldest": 0, "head": 1,
                                                  "next": 1, "records": rows}, None, "events")
                counts = export_history(database, destination, {"A": "=1+1"}, {}, start, end)
                self.assertEqual(counts, (2, 1))
                book = load_workbook(destination)
                try:
                    samples = list(book["Измерения"].values)
                    self.assertEqual(samples[1], (datetime.fromtimestamp(start / 1000), "=1+1", "A", 22.49, 54.24))
                    self.assertEqual(samples[2], (datetime.fromtimestamp(end / 1000), "=1+1", "A", 22.49, None))
                    self.assertEqual(book["Измерения"]["B2"].data_type, "s")
                    self.assertEqual(book["Переключения"]["B2"].value, "ВКЛ")
                finally:
                    book.close()

                with patch("history_export.MAX_DATA_ROWS", 3):
                    self.assertEqual(export_history(database, destination, {}, {}), (4, 1))
                book = load_workbook(destination)
                try:
                    self.assertEqual(book.sheetnames, ["Измерения", "Измерения 2", "Переключения"])
                    self.assertEqual(book["Измерения 2"].max_row, 2)
                finally:
                    book.close()
            finally:
                history.close()


if __name__ == "__main__":
    unittest.main()
