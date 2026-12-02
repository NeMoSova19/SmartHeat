"""Экспорт локальной истории SmartHeat в Excel."""

from contextlib import closing
from datetime import datetime
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile


DATE_FORMAT = "%d.%m.%Y %H:%M:%S"
MAX_DATA_ROWS = 1_048_575


def parse_export_time(text, end=False):
    for date_format, unit_ms in ((DATE_FORMAT, 1000), ("%d.%m.%Y %H:%M", 60_000)):
        try:
            stamp = datetime.strptime(text.strip(), date_format)
        except ValueError:
            continue
        return int(stamp.timestamp() * 1000) + (unit_ms - 1 if end else 0)
    raise ValueError("Введите дату и время в формате ДД.ММ.ГГГГ ЧЧ:ММ или ЧЧ:ММ:СС.")


def export_history(database, destination, names, reasons, start_ms=None, end_ms=None):
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    destination = Path(destination)
    if destination.suffix.lower() != ".xlsx" or destination.resolve() == Path(database).resolve():
        raise ValueError("Выберите отдельный файл с расширением .xlsx.")
    workbook = Workbook(write_only=True)
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="38534D")

    def local_time(stamp_ms):
        return datetime.fromtimestamp(stamp_ms / 1000)

    def write_sheet(title, headers, widths, rows):
        def page(page_number):
            worksheet = workbook.create_sheet(title if page_number == 1 else f"{title} {page_number}")
            worksheet.freeze_panes = "A2"
            for column, width in enumerate(widths, start=1):
                worksheet.column_dimensions[get_column_letter(column)].width = width
            cells = [WriteOnlyCell(worksheet, value) for value in headers]
            for cell in cells:
                cell.font = header_font
                cell.fill = header_fill
            worksheet.append(cells)
            return worksheet

        def finish(worksheet, count):
            worksheet.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{count + 1}"
            worksheet.close()

        worksheet = page(1)
        count = 0
        for row in rows:
            if count and count % MAX_DATA_ROWS == 0:
                finish(worksheet, MAX_DATA_ROWS)
                worksheet = page(count // MAX_DATA_ROWS + 1)
            cells = [WriteOnlyCell(worksheet, value) for value in row]
            for cell in cells:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
                elif isinstance(cell.value, datetime):
                    cell.number_format = "dd.mm.yyyy hh:mm:ss.000"
                elif isinstance(cell.value, float):
                    cell.number_format = "0.00"
            worksheet.append(cells)
            count += 1
        finish(worksheet, (count - 1) % MAX_DATA_ROWS + 1 if count else 0)
        return count

    uri = Path(database).resolve().as_uri() + "?mode=ro"
    start = -2**63 if start_ms is None else start_ms
    end = 2**63 - 1 if end_ms is None else end_ms
    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as connection:
        connection.execute("BEGIN")
        samples = connection.execute("""
            SELECT received_ms, node_id, temperature_centi_c, humidity_centi_pct FROM temperatures
            WHERE received_ms BETWEEN ? AND ? ORDER BY received_ms, node_id
        """, (start, end)).fetchall()
        events = connection.execute("""
            SELECT occurred_ms, code, reason, controller FROM relay_events
            WHERE occurred_ms BETWEEN ? AND ? ORDER BY occurred_ms, controller, boot_id, sequence
        """, (start, end)).fetchall()

    samples_written = write_sheet(
        "Измерения", ("Местное время", "Спутник", "ID спутника", "Температура, °C", "Влажность, %"),
        (26, 25, 23, 21, 18),
        ((local_time(stamp), names.get(node, node), node, temp / 100, hum / 100 if hum is not None else None)
         for stamp, node, temp, hum in samples),
    )
    events_written = write_sheet(
        "Переключения", ("Местное время", "Запрос", "Причина", "Код причины", "Контроллер"), (26, 14, 45, 27, 21),
        ((local_time(stamp), "ВКЛ" if code == "RELAY_ON" else "ВЫКЛ", reasons.get(reason, reason), reason, controller)
         for stamp, code, reason, controller in events),
    )

    with NamedTemporaryFile(dir=destination.parent, suffix=".xlsx", delete=False) as temp:
        temporary_path = Path(temp.name)
    try:
        workbook.save(temporary_path)
        os.replace(temporary_path, destination)
    finally:
        temporary_path.unlink(missing_ok=True)
    return samples_written, events_written
