"""Локальная история замеров спутников и команд реле."""

from bisect import bisect_left
from collections import deque
from datetime import datetime
from decimal import Decimal
import math
from pathlib import Path
import sqlite3
from statistics import linear_regression, median
import time
import tkinter as tk
from tkinter import ttk

from matplotlib import dates, ticker
from matplotlib.backend_bases import MouseButton
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.collections import LineCollection
from matplotlib.figure import Figure

from monitor_theme import ACCENT, CONTROL, EDGE, ERROR, MUTED, SURFACE, TEXT
from telemetry import RELAY_EVENT_CODES

MINUTE_MS = 60_000
HOUR_MS = 60 * MINUTE_MS
MAX_GAP_MS = 90_000
PERIODS = {
    "30 мин": 30 * MINUTE_MS,
    "1 ч": HOUR_MS,
    "2 ч": 2 * HOUR_MS,
    "3 ч": 3 * HOUR_MS,
    "6 ч": 6 * HOUR_MS,
    "12 ч": 12 * HOUR_MS,
    "24 ч": 24 * HOUR_MS,
}
METRICS = {
    "temperature": ("Температура", "°C", "temperature_centi_c"),
    "humidity": ("Влажность", "%", "humidity_centi_pct"),
}
METRIC_COLORS = {
    "temperature": ("#f5cb6b", "#f29369", "#ed829a", "#ffc19a", "#e8e080", "#ce9a64"),
    "humidity": ("#79c8ff", "#a695ff", "#72decb", "#8ca5fc", "#a5dbee", "#c4a4e6"),
}
RELAY_STYLES = {
    "RELAY_ON": ("Запрос ВКЛ", ACCENT, "^", "--"),
    "RELAY_OFF": ("Запрос ВЫКЛ", ERROR, "v", ":"),
}
RELAY_MARKER_Y = 0.05
SMOOTHING = {
    "mean": ("Среднее", 2, "--", "┄"),
    "median": ("Медиана", 5, ":", "⋯"),
    "gaussian": ("Гауссов фильтр", 5, "-.", "┅"),
    "linear": ("Линейная регрессия", 10, (0, (7, 3)), "╌"),
    "hampel": ("Фильтр Хэмпела", 5, (0, (3, 1, 1, 1, 1, 1)), "┈"),
}


class TemperatureHistory:
    def __init__(self, path):
        path = Path(path)
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path, timeout=0.25)
        try:
            self._prepare_storage()
        except sqlite3.Error:
            self.connection.close()
            raise

    def _prepare_storage(self):
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            self.connection.execute("""
                CREATE TABLE IF NOT EXISTS temperatures (
                    node_id TEXT NOT NULL,
                    received_ms INTEGER NOT NULL,
                    sequence INTEGER NOT NULL,
                    temperature_centi_c INTEGER NOT NULL,
                    humidity_centi_pct INTEGER,
                    PRIMARY KEY (node_id, received_ms)
                )
            """)
            columns = self.connection.execute("PRAGMA table_info(temperatures)")
            if "humidity_centi_pct" not in {row[1] for row in columns}:
                self.connection.execute("ALTER TABLE temperatures ADD COLUMN humidity_centi_pct INTEGER")
            # Новый курсор замеров начинается с начала кольца, чтобы дочитать влажность.
            self.connection.execute("""
                CREATE TABLE IF NOT EXISTS history_cursors (
                    controller TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    boot_id INTEGER NOT NULL,
                    next_sequence INTEGER NOT NULL,
                    PRIMARY KEY (controller, resource)
                )
            """)
            self.connection.execute("""
                CREATE TABLE IF NOT EXISTS relay_events (
                    controller TEXT NOT NULL,
                    boot_id INTEGER NOT NULL,
                    sequence INTEGER NOT NULL,
                    occurred_ms INTEGER NOT NULL,
                    code TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    PRIMARY KEY (controller, boot_id, sequence)
                )
            """)
            self.connection.execute("""
                CREATE INDEX IF NOT EXISTS relay_events_time ON relay_events (controller, occurred_ms)
            """)
            self.connection.execute("""
                CREATE TABLE IF NOT EXISTS relay_estimates (
                    controller TEXT NOT NULL,
                    earliest_ms INTEGER NOT NULL,
                    latest_ms INTEGER NOT NULL CHECK (latest_ms > earliest_ms),
                    code TEXT NOT NULL CHECK (code IN ('RELAY_ON', 'RELAY_OFF')),
                    estimate_ms INTEGER CHECK (estimate_ms BETWEEN earliest_ms AND latest_ms),
                    PRIMARY KEY (controller, earliest_ms, code)
                )
            """)
            self.connection.execute("""
                CREATE TABLE IF NOT EXISTS history_cutoff (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    cutoff_ms INTEGER NOT NULL
                )
            """)
            self.connection.execute("""
                CREATE TRIGGER IF NOT EXISTS keep_recent_temperatures BEFORE INSERT ON temperatures
                WHEN NEW.received_ms < (SELECT cutoff_ms FROM history_cutoff WHERE id = 1)
                BEGIN SELECT RAISE(IGNORE); END
            """)
            self.connection.execute("""
                CREATE TRIGGER IF NOT EXISTS keep_recent_relay_events BEFORE INSERT ON relay_events
                WHEN NEW.occurred_ms < (SELECT cutoff_ms FROM history_cutoff WHERE id = 1)
                BEGIN SELECT RAISE(IGNORE); END
            """)
            self.connection.execute("""
                CREATE TRIGGER IF NOT EXISTS keep_recent_relay_estimates BEFORE INSERT ON relay_estimates
                WHEN NEW.earliest_ms < (SELECT cutoff_ms FROM history_cutoff WHERE id = 1)
                BEGIN SELECT RAISE(IGNORE); END
            """)

    def cutoff_ms(self):
        row = self.connection.execute("SELECT cutoff_ms FROM history_cutoff WHERE id = 1").fetchone()
        return row[0] if row else None

    def discard_before(self, cutoff_ms):
        with self.connection:
            self.connection.execute("""
                INSERT INTO history_cutoff VALUES (1, ?)
                ON CONFLICT (id) DO UPDATE SET cutoff_ms = MAX(cutoff_ms, excluded.cutoff_ms)
            """, (cutoff_ms,))
            cutoff_ms = self.cutoff_ms()
            samples = self.connection.execute("DELETE FROM temperatures WHERE received_ms < ?", (cutoff_ms,))
            events = self.connection.execute("DELETE FROM relay_events WHERE occurred_ms < ?", (cutoff_ms,))
            estimates = self.connection.execute("DELETE FROM relay_estimates WHERE earliest_ms < ?", (cutoff_ms,))
        return samples.rowcount, events.rowcount + estimates.rowcount

    def record(self, sensors, observed_ms):
        samples = [
            (sensor["node_id"].upper(), observed_ms - sensor["age_ms"],
             sensor["sequence"], sensor["temperature_centi_c"], sensor.get("humidity_centi_pct"))
            for sensor in sensors if sensor["status"] == "fresh"
        ]
        if not samples:
            return False
        with self.connection:
            return self._insert_samples(samples)

    def _insert_samples(self, samples):
        params = [dict(zip(("node_id", "received_ms", "sequence", "temperature", "humidity"), sample))
                  for sample in samples]
        # У пакета, сохранённого старой версией, та же температура и ещё нет влажности.
        updated = self.connection.executemany("""
            UPDATE temperatures SET humidity_centi_pct = :humidity
            WHERE node_id = :node_id AND sequence = :sequence
              AND received_ms BETWEEN :received_ms - 3000 AND :received_ms + 3000
              AND humidity_centi_pct IS NULL AND :humidity IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM history_cutoff WHERE cutoff_ms > :received_ms)
        """, params)
        inserted = self.connection.executemany("""
            INSERT OR IGNORE INTO temperatures
                (node_id, received_ms, sequence, temperature_centi_c, humidity_centi_pct)
            SELECT :node_id, :received_ms, :sequence, :temperature, :humidity
            WHERE NOT EXISTS (
                SELECT 1 FROM temperatures
                WHERE node_id = :node_id AND sequence = :sequence
                  AND received_ms BETWEEN :received_ms - 3000 AND :received_ms + 3000
            )
        """, params)
        return updated.rowcount > 0 or inserted.rowcount > 0

    def controller_cursor(self, controller, resource="history"):
        return self.connection.execute("""
            SELECT boot_id, next_sequence FROM history_cursors WHERE controller = ? AND resource = ?
        """, (controller, resource)).fetchone()

    def import_page(self, controller, cursor, page, boot_ms, resource="history"):
        rows = page["records"]
        start = page["next"] - len(rows)
        position = cursor[1] if cursor is not None and cursor[0] == page["boot_id"] else 0
        if not (0 <= page["oldest"] <= start <= page["next"] <= page["head"] and
                start == min(max(position, page["oldest"]), page["head"]) and
                (rows or page["next"] == page["head"]) and
                all(row["sequence"] == start + index for index, row in enumerate(rows))):
            raise ValueError("invalid history page")
        next_cursor = (page["boot_id"], page["next"])
        if next_cursor == cursor:
            return False
        with self.connection:
            # Второе окно могло сохранить ту же страницу, пока шёл запрос.
            self.connection.execute("""
                INSERT OR IGNORE INTO history_cursors VALUES (?, ?, ?, ?)
            """, (controller, resource, -1, 0))
            existing = self.controller_cursor(controller, resource)
            if existing != (cursor if cursor is not None else (-1, 0)):
                return False
            if resource == "events":
                changed = self._insert_events(controller, page["boot_id"], rows, boot_ms)
            else:
                changed = self._insert_samples([
                    (row["node_id"].upper(), history_time_ms(row, boot_ms), row["packet_sequence"],
                     row["temperature_centi_c"], row.get("humidity_centi_pct"))
                    for row in rows if row["temperature_centi_c"] is not None
                ])
            self.connection.execute("""
                UPDATE history_cursors SET boot_id = ?, next_sequence = ? WHERE controller = ? AND resource = ?
            """, (*next_cursor, controller, resource))
        return changed

    def _insert_events(self, controller, boot_id, rows, boot_ms):
        inserted = self.connection.executemany("""
            INSERT OR IGNORE INTO relay_events VALUES (?, ?, ?, ?, ?, ?)
        """, [(controller, boot_id, row["sequence"], history_time_ms(row, boot_ms), row["code"], row["reason"])
              for row in rows if row["code"] in RELAY_EVENT_CODES])
        return inserted.rowcount > 0

    def relay_events(self, controller, start_ms, end_ms, *, legacy_controller=None):
        return self.connection.execute("""
            SELECT MIN(occurred_ms) AS occurred_ms, code, reason FROM relay_events
            WHERE controller IN (?, ?) AND occurred_ms BETWEEN ? AND ?
            GROUP BY boot_id, sequence, code, reason
            ORDER BY occurred_ms, boot_id, sequence
        """, (controller, legacy_controller, start_ms, end_ms)).fetchall()

    def save_relay_estimates(self, controller, estimates):
        with self.connection:
            self.connection.executemany("""
                INSERT INTO relay_estimates (controller, earliest_ms, latest_ms, code, estimate_ms)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (controller, earliest_ms, code) DO UPDATE SET
                    latest_ms = excluded.latest_ms, estimate_ms = excluded.estimate_ms
            """, ((controller, *estimate) for estimate in estimates))

    def relay_estimates(self, controller, start_ms, end_ms, *, legacy_controller=None):
        return self.connection.execute("""
            SELECT earliest_ms, latest_ms, code, estimate_ms
            FROM relay_estimates AS estimate
            WHERE controller IN (:controller, :legacy) AND earliest_ms <= :end AND latest_ms >= :start
              AND NOT EXISTS (
                  SELECT 1 FROM relay_events AS event
                  WHERE event.controller IN (:controller, :legacy) AND event.code = estimate.code
                    AND event.occurred_ms BETWEEN estimate.earliest_ms AND estimate.latest_ms
              )
            ORDER BY earliest_ms, code
        """, {"controller": controller, "legacy": legacy_controller, "start": start_ms, "end": end_ms}).fetchall()

    def series(self, node_ids, start_ms, end_ms, metric="temperature", *, chart_padding_ms=None):
        column = METRICS[metric][2]
        start, end = ":start", ":end"
        if chart_padding_ms is not None:
            # Опорные замеры по обе стороны окна нужны при прокрутке внутри пропуска.
            start = f"""COALESCE((SELECT MAX(received_ms) FROM temperatures
                WHERE node_id = :node AND received_ms < :start AND {column} IS NOT NULL), :start) - :padding"""
            end = f"""COALESCE((SELECT MIN(received_ms) FROM temperatures
                WHERE node_id = :node AND received_ms > :end AND {column} IS NOT NULL), :end)"""
        return {
            node_id: self.connection.execute(f"""
                SELECT received_ms, {column}
                FROM temperatures WHERE node_id = :node AND received_ms BETWEEN {start} AND {end}
                    AND {column} IS NOT NULL
                ORDER BY received_ms
            """, {"node": node_id, "start": start_ms, "end": end_ms, "padding": chart_padding_ms}).fetchall()
            for node_id in node_ids
        }

    def close(self):
        self.connection.close()

    def known_nodes(self):
        return [row[0] for row in self.connection.execute(
            "SELECT DISTINCT node_id FROM temperatures ORDER BY node_id")]

    def oldest_timestamp(self, controller, node_ids):
        bounds = [self.connection.execute("SELECT MIN(received_ms) FROM temperatures WHERE node_id = ?",
                                          (node_id,)).fetchone()[0] for node_id in node_ids]
        bounds.append(self.connection.execute("SELECT MIN(occurred_ms) FROM relay_events WHERE controller = ?",
                                              (controller,)).fetchone()[0])
        bounds.append(self.connection.execute("SELECT MIN(earliest_ms) FROM relay_estimates WHERE controller = ?",
                                              (controller,)).fetchone()[0])
        return min((stamp for stamp in bounds if stamp is not None), default=None)


def history_time_ms(row, boot_ms):
    return row["utc_s"] * 1000 if row["utc_s"] is not None else boot_ms + row["uptime_s"] * 1000


def smooth_points(points, window_ms, method="mean", start_ms=None):
    window = deque()
    total = 0
    previous = None
    for stamp, value in points:
        if previous is not None and stamp - previous > MAX_GAP_MS:
            window.clear()
            total = 0
        while window and window[0][0] < stamp - window_ms:
            total -= window.popleft()[1]
        window.append((stamp, value))
        total += value
        if start_ms is None or stamp >= start_ms:
            if len(window) == 1:
                smoothed = value
            else:
                match method:
                    case "mean":
                        smoothed = total / len(window)
                    case "median":
                        smoothed = median(sample for _, sample in window)
                    case "gaussian":
                        smoothed = gaussian_value(window, stamp, window_ms)
                    case "linear":
                        offsets = [(time_ms - stamp) / MINUTE_MS for time_ms, _ in window]
                        _, smoothed = linear_regression(offsets, [sample for _, sample in window])
                    case "hampel":
                        smoothed = hampel_value(window, value)
                    case _:
                        raise ValueError(f"unknown smoothing method: {method}")
            yield stamp, smoothed
        previous = stamp


def gaussian_value(window, stamp, window_ms):
    weighted_sum, total_weight = 0.0, 0.0
    for time_ms, value in window:
        age = (stamp - time_ms) / window_ms * 3
        weight = math.exp(-0.5 * age * age)
        weighted_sum += weight * value
        total_weight += weight
    return weighted_sum / total_weight


def hampel_value(window, value):
    if len(window) < 5:
        return value
    samples = [sample for _, sample in window]
    center = median(samples)
    mad = median(abs(sample - center) for sample in samples)
    return center if abs(value - center) > 3 * 1.4826 * mad else value


class TemperatureChart(ttk.Frame):
    def __init__(self, parent, history, names, controller, heat_reasons):
        super().__init__(parent, style="Surface.TFrame", padding=(12, 10))
        self.history = history
        self.names = names
        self.controller = str(controller)
        self.legacy_controller = None
        self.heat_reasons = heat_reasons
        self.node_ids = dict.fromkeys(history.known_nodes() if history else ())
        self.node_ids.update(dict.fromkeys(names))
        self.smoothing = {}
        self.smoothing_window = None
        self.view_end_ms = None
        self.visible_end_ms = 0
        self.drag_origin = None
        self.drag_redraw = None
        self.drag_moved = False
        self.last_draw_ms = 0
        self.series_axes = {}
        self.visible_series = {}
        self.hidden = set()
        self.legend_entries = []
        self.hover_at = None
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        metrics = ttk.Frame(self, style="Surface.TFrame")
        metrics.grid(row=0, column=0, sticky="w")
        self.metric_enabled = {}
        for metric, (label, _unit, _column) in METRICS.items():
            enabled = self.metric_enabled[metric] = tk.BooleanVar(self, value=metric == "temperature")
            ttk.Checkbutton(metrics, text=label, variable=enabled, command=self.draw,
                            style="Surface.TCheckbutton").pack(side="left", padx=(0, 8))
        selector = ttk.Frame(self, style="Surface.TFrame")
        selector.grid(row=0, column=1, sticky="e")
        self.period = "1 ч"
        self.period_buttons = {}
        for period in PERIODS:
            button = ttk.Button(selector, text=period, command=lambda value=period: self.select_period(value),
                                width=6, padding=(5, 4))
            button.pack(side="left", padx=(2, 0))
            self.period_buttons[period] = button

        plot = ttk.Frame(self, style="Surface.TFrame")
        plot.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(5, 0))
        plot.columnconfigure(0, weight=1)
        plot.rowconfigure(0, weight=1)
        figure = Figure(figsize=(7, 2.5), facecolor=SURFACE, layout="constrained")
        self.axes = figure.add_subplot()
        self.canvas = FigureCanvasTkAgg(figure, master=plot)
        self.canvas.get_tk_widget().grid(row=0, column=0, sticky="nsew")
        self.canvas.mpl_connect("motion_notify_event", self.hover)
        self.canvas.mpl_connect("figure_leave_event", self.clear_hover)
        self.canvas.mpl_connect("button_press_event", self.begin_drag)
        self.canvas.mpl_connect("button_release_event", self.end_drag)
        self.canvas.mpl_connect("resize_event", self.configure_time_axis)

        legend = ttk.Frame(plot, style="Surface.TFrame")
        legend.grid(row=0, column=1, sticky="ns", padx=(6, 0))
        legend.rowconfigure(1, weight=1)
        navigation = ttk.Frame(legend, style="Surface.TFrame")
        navigation.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        self.earlier = ttk.Button(navigation, text="‹", width=2, command=lambda: self.move_by(-1))
        self.latest = ttk.Button(navigation, text="К текущему", command=self.follow_latest)
        self.later = ttk.Button(navigation, text="›", width=2, command=lambda: self.move_by(1))
        self.earlier.pack(side="left")
        self.latest.pack(side="left", fill="x", expand=True, padx=2)
        self.later.pack(side="left")

        self.legend = tk.Listbox(legend, width=29, height=4, font=("Segoe UI", 9), background=SURFACE, foreground=TEXT,
                                 selectbackground=CONTROL, selectforeground=TEXT, borderwidth=0,
                                 highlightthickness=0, exportselection=False, activestyle="none")
        self.legend.grid(row=1, column=0, sticky="ns")
        legend_scroll = ttk.Scrollbar(legend, orient="vertical", command=self.legend.yview)
        legend_scroll.grid(row=1, column=1, sticky="ns")
        legend_horizontal = ttk.Scrollbar(legend, orient="horizontal", command=self.legend.xview)
        legend_horizontal.grid(row=2, column=0, sticky="ew")
        self.legend.configure(yscrollcommand=legend_scroll.set, xscrollcommand=legend_horizontal.set)
        self.legend.bind("<ButtonRelease-1>", self.toggle_legend_item)
        self.legend.bind("<space>", self.toggle_legend_item)
        ttk.Button(legend, text="Сглаживание…", command=self.open_smoothing).grid(
            row=3, column=0, columnspan=2, sticky="ew", pady=(2, 0))

        self.status = tk.StringVar()
        ttk.Label(self, textvariable=self.status, style="Error.Surface.TLabel").grid(
            row=2, column=0, sticky="w")
        self.sync_status = tk.StringVar()
        ttk.Label(self, textvariable=self.sync_status, style="Muted.Surface.TLabel").grid(
            row=2, column=1, sticky="e")
        self.select_period(self.period)

    def open_smoothing(self):
        if self.smoothing_window is not None and self.smoothing_window.winfo_exists():
            self.smoothing_window.lift()
            return
        window = self.smoothing_window = tk.Toplevel(self)
        window.title("SmartHeat · Сглаживание")
        window.transient(self.winfo_toplevel())
        window.resizable(False, False)
        panel = ttk.Frame(window, padding=12)
        panel.pack(fill="both", expand=True)
        fields = {}
        ttk.Label(panel, text="Спутник").grid(row=0, column=0, sticky="w", pady=(0, 6))
        for column, (label, *_style) in enumerate(SMOOTHING.values(), start=1):
            ttk.Label(panel, text=f"{label}, мин", wraplength=118, justify="center").grid(
                row=0, column=column, padx=8, pady=(0, 6))
        if not self.node_ids:
            ttk.Label(panel, text="Нет спутников", style="Muted.TLabel").grid(row=1, column=0, sticky="w")
        for row, node_id in enumerate(self.node_ids, start=1):
            ttk.Label(panel, text=self.names.get(node_id, node_id), wraplength=150).grid(
                row=row, column=0, sticky="w", padx=(0, 12), pady=3)
            for column, (method, (_, default_minutes, _, _)) in enumerate(SMOOTHING.items(), start=1):
                key = (node_id, method)
                active, minutes = self.smoothing.get(key, (False, Decimal(default_minutes)))
                enabled = tk.BooleanVar(window, value=active)
                cell = ttk.Frame(panel)
                cell.grid(row=row, column=column, padx=5, pady=3)
                ttk.Checkbutton(cell, variable=enabled).pack(side="left")
                entry = ttk.Entry(cell, width=7, justify="right")
                entry.insert(0, format(minutes, "f").replace(".", ","))
                entry.pack(side="left")
                fields[key] = (enabled, entry)
        footer = len(self.node_ids) + 2
        feedback = ttk.Label(panel, style="Error.TLabel")
        feedback.grid(row=footer, column=0, columnspan=len(SMOOTHING) + 1, sticky="w", pady=(8, 0))

        def apply_settings(_event=None):
            self.apply_smoothing(window, fields, feedback)

        ttk.Button(panel, text="Применить", command=apply_settings, style="Accent.TButton").grid(
            row=footer + 1, column=0, columnspan=len(SMOOTHING) + 1, sticky="e", pady=(8, 0))
        window.bind("<Return>", apply_settings)
        window.bind("<Escape>", lambda _event: window.destroy())

    def apply_smoothing(self, window, fields, feedback):
        settings = {}
        for key, (enabled, entry) in fields.items():
            text = entry.get().strip().replace(",", ".")
            whole, separator, fraction = text.partition(".")
            valid = whole.isdecimal() and (not separator or fraction.isdecimal())
            minutes = Decimal(text) if valid else 0
            if minutes <= 0:
                feedback.configure(text="Длительность в минутах должна быть больше нуля.")
                entry.focus_set()
                entry.selection_range(0, "end")
                return
            settings[key] = (enabled.get(), minutes)
        self.hidden.difference_update(
            (metric, *key) for metric in METRICS for key, (enabled, _) in settings.items()
            if enabled and not self.smoothing.get(key, (False, 0))[0]
        )
        self.smoothing = settings
        window.destroy()
        self.draw()

    def move_by(self, direction):
        self.view_end_ms = self.visible_end_ms + direction * PERIODS[self.period] // 2
        self.draw()

    def follow_latest(self):
        self.view_end_ms = None
        self.draw()

    def begin_drag(self, event):
        if (event.button == MouseButton.LEFT and event.x is not None and event.y is not None
                and self.axes.bbox.contains(event.x, event.y)):
            self.drag_origin = (event.x, self.visible_end_ms, PERIODS[self.period] / self.axes.bbox.width)
            self.drag_moved = False
            self.clear_hover()

    def drag_to(self, event):
        start_x, end_ms, ms_per_pixel = self.drag_origin
        if abs(event.x - start_x) >= 3 or self.drag_moved:
            self.drag_moved = True
            self.view_end_ms = end_ms - round((event.x - start_x) * ms_per_pixel)
            if self.drag_redraw is None:
                self.drag_redraw = self.after(50, self.redraw_drag)

    def redraw_drag(self):
        self.drag_redraw = None
        self.draw()

    def end_drag(self, event):
        if event.button != MouseButton.LEFT or self.drag_origin is None:
            return
        if event.x is not None:
            self.drag_to(event)
        self.drag_origin = None
        if self.drag_redraw is not None:
            self.after_cancel(self.drag_redraw)
            self.redraw_drag()

    def configure_time_axis(self, _event=None):
        width = self.axes.bbox.width
        max_ticks = max(4, min(10, int(width / 77)))
        local_time = datetime.now().astimezone().tzinfo
        locator = dates.AutoDateLocator(tz=local_time, minticks=3, maxticks=max_ticks)
        formatter = dates.ConciseDateFormatter(
            locator, tz=local_time,
            formats=["%Y", "%m.%Y", "%d.%m", "%H:%M", "%H:%M", "%H:%M:%S"],
            zero_formats=["", "%Y", "%m.%Y", "%d.%m", "%H:%M", "%H:%M:%S"],
            offset_formats=["", "%Y", "%m.%Y", "%d.%m.%Y", "%d.%m.%Y", "%d.%m.%Y"],
        )
        self.axes.xaxis.set_major_locator(locator)
        self.axes.xaxis.set_major_formatter(formatter)
        self.axes.xaxis.get_offset_text().set_color(MUTED)

    def select_period(self, period):
        self.period_buttons[self.period].state(["!selected"])
        self.period = period
        self.period_buttons[period].state(["selected"])
        self.draw()

    def update_history(self, sensors, observed_ms):
        if self.history is None:
            return
        try:
            changed = self.history.record(sensors, observed_ms)
        except sqlite3.Error:
            self.status.set("Не удалось записать историю")
            return
        self.status.set("")
        previous_count = len(self.node_ids)
        for sensor in sensors:
            self.node_ids.setdefault(sensor["node_id"].upper())
        if self.drag_origin is None and (
                changed or len(self.node_ids) != previous_count or observed_ms - self.last_draw_ms >= 15_000):
            self.draw()

    def history_imported(self):
        self.node_ids.update(dict.fromkeys(self.history.known_nodes()))
        if self.drag_origin is None:
            self.draw()

    def draw(self):
        now = self.last_draw_ms = time.time_ns() // 1_000_000
        duration = PERIODS[self.period]
        active_smoothing = {
            key: (minutes, int(minutes * MINUTE_MS))
            for key, (enabled, minutes) in self.smoothing.items() if enabled
        }
        pre_roll_ms = max((window_ms for _, window_ms in active_smoothing.values()), default=0)
        metrics = [metric for metric, enabled in self.metric_enabled.items() if enabled.get()]
        try:
            series, events, estimates = {}, [], []
            oldest = self.history.oldest_timestamp(self.controller, self.node_ids) if self.history else None
            if self.history is not None and self.legacy_controller is not None:
                previous = self.history.oldest_timestamp(self.legacy_controller, self.node_ids)
                if previous is not None:
                    oldest = min(oldest, previous) if oldest is not None else previous
            earliest_end = now if oldest is None else min(now, oldest + duration)
            end_ms = now if self.view_end_ms is None else min(now, max(earliest_end, self.view_end_ms))
            self.view_end_ms = None if end_ms == now else end_ms
            self.visible_end_ms = end_ms
            start_ms = end_ms - duration
            if self.history is not None:
                series = {metric: self.history.series(self.node_ids, start_ms, end_ms, metric,
                                                      chart_padding_ms=pre_roll_ms) for metric in metrics}
                events = self.history.relay_events(self.controller, start_ms, end_ms,
                                                   legacy_controller=self.legacy_controller)
                estimates = self.history.relay_estimates(self.controller, start_ms, end_ms,
                                                         legacy_controller=self.legacy_controller)
        except sqlite3.Error:
            self.status.set("Не удалось прочитать историю")
            return
        self.earlier.state(["!disabled" if end_ms > earliest_end else "disabled"])
        self.later.state(["!disabled" if end_ms < now else "disabled"])
        self.latest.state(["!disabled" if end_ms < now else "disabled"])
        self.events = events
        self.estimates = estimates
        self.event_times = [self.date_number(stamp) for stamp, _, _ in events]
        self.status.set("")
        axes = self.axes
        for series_axis in self.series_axes.values():
            series_axis.remove()
        self.series_axes.clear()
        axes.clear()
        self.visible_series.clear()
        self.hover_at = None
        # Общий слой времени, реле и подсказок остаётся поверх шкал спутников.
        axes.set_zorder(2)
        axes.patch.set_visible(False)
        axes.tick_params(colors=MUTED, labelsize=9, length=0, pad=7)
        for spine in axes.spines.values():
            spine.set_visible(False)
        axes.set_xlim(self.date_number(start_ms), self.date_number(end_ms))
        axes.set_ylim(0, 1)
        axes.set_yticks([])
        axes.grid(axis="x", color=EDGE, linewidth=0.6, alpha=0.65)
        self.configure_time_axis()
        legend = []
        for metric, samples in series.items():
            self.draw_metric(metric, samples, start_ms, active_smoothing, legend)
        if metrics and not self.series_axes:
            message = "История недоступна" if self.history is None else "За этот период нет видимых измерений"
            axes.text(0.5, 0.5, message, ha="center", va="center", color=MUTED, transform=axes.transAxes)
        transform = axes.get_xaxis_transform()
        for code, (label, color, marker, linestyle) in RELAY_STYLES.items():
            timestamps = [stamp for stamp, (_, event_code, _) in zip(self.event_times, self.events)
                          if event_code == code]
            if timestamps:
                axes.vlines(timestamps, 0, 1, color=color, linestyle=linestyle, linewidth=1,
                            alpha=0.65, transform=transform, zorder=1.5)
                axes.plot(timestamps, [RELAY_MARKER_Y] * len(timestamps), linestyle="none", marker=marker,
                          markersize=5, color=color, label=label, transform=transform)
                legend.append((None, label, color, "▲" if marker == "^" else "▼"))
        self.draw_relay_estimates(legend)
        self.update_legend(legend)
        self.cursor = axes.axvline(0, color=MUTED, linewidth=0.8, linestyle="--", visible=False)
        self.annotation = axes.annotate(
            "", (0, 0), xytext=(10, 12), textcoords="offset points", color=TEXT, fontsize=9,
            bbox={"facecolor": CONTROL, "edgecolor": EDGE, "boxstyle": "square,pad=0.5"}, visible=False)
        self.canvas.draw_idle()

    def draw_relay_estimates(self, legend):
        transform = self.axes.get_xaxis_transform()
        codes = set()
        for earliest_ms, latest_ms, code, estimate_ms in self.estimates:
            label, color, marker, _ = RELAY_STYLES[code]
            left, right = self.date_number(earliest_ms), self.date_number(latest_ms)
            self.axes.axvspan(left, right, facecolor=color, edgecolor="none", alpha=0.22, zorder=1)
            self.axes.hlines(RELAY_MARKER_Y, left, right, color=color, linewidth=2, transform=transform)
            if estimate_ms is not None:
                self.axes.plot(self.date_number(estimate_ms), RELAY_MARKER_Y, linestyle="none", marker=marker,
                               markersize=6, markerfacecolor=SURFACE, markeredgecolor=color, transform=transform)
            if code not in codes:
                codes.add(code)
                legend.append((None, f"Оценка {label.removeprefix('Запрос ')}", color, "▧"))

    def draw_metric(self, metric, samples, start_ms, active_smoothing, legend):
        temperature = metric == "temperature"
        unit = METRICS[metric][1]
        colors = METRIC_COLORS[metric]
        offset = 0
        for index, (node_id, points) in enumerate(samples.items()):
            color = colors[index % len(colors)]
            name = f"{self.names.get(node_id, node_id)} · {unit}"
            first = bisect_left(points, start_ms, key=lambda point: point[0])
            visible_points = points[max(0, first - 1):]
            curves = [("raw", name, "-" if temperature else "--", "•" if temperature else "┄", visible_points)]
            for method, (label, _, linestyle, glyph) in SMOOTHING.items():
                settings = active_smoothing.get((node_id, method))
                if settings is not None:
                    minutes, window_ms = settings
                    duration = format(minutes, "f").replace(".", ",")
                    smoothing_start = visible_points[0][0] if visible_points else start_ms
                    smoothed = smooth_points(points, window_ms, method, smoothing_start)
                    curves.append((method, f"{name} · {label} {duration} мин", linestyle, glyph, smoothed))

            axis = None
            values = []
            for curve, label, linestyle, glyph, measurements in curves:
                key = (metric, node_id, curve)
                legend.append((key, label, color, glyph))
                if points and key not in self.hidden:
                    if axis is None:
                        axis = self.axes.twinx()
                    self.draw_series(axis, key, measurements, label, color, linestyle, values)
            if axis is not None:
                if values:
                    self.series_axes[metric, node_id] = axis
                    self.configure_series_axis(axis, "left" if temperature else "right", offset, color, unit, values)
                    offset += 46
                else:
                    axis.remove()

    @staticmethod
    def configure_series_axis(axis, side, offset, color, unit, values):
        axis.set_zorder(1)
        for spine in axis.spines.values():
            spine.set_visible(False)
        spine = axis.spines[side]
        spine.set_visible(True)
        spine.set_position(("outward", offset))
        spine.set_color(color)
        axis.yaxis.set_ticks_position(side)
        axis.tick_params(axis="y", colors=color, labelsize=8, length=3, pad=2)
        axis.yaxis.set_major_locator(ticker.MaxNLocator(nbins=5))
        axis.yaxis.set_major_formatter(ticker.FuncFormatter(
            lambda value, _position: f"{value:.2f}".rstrip("0").rstrip(".").replace(".", ",") + f" {unit}"))
        low, high = min(values), max(values)
        margin = max(0.15, (high - low) * 0.10)
        axis.set_ylim(low - margin, high + margin)

    def draw_series(self, axis, key, points, label, color, linestyle, values):
        timestamps, measurements, gaps = [], [], []
        hover_times, hover_points = [], []
        left, right = axis.get_xlim()
        initial_count = len(values)
        previous = None
        for stamp, value in points:
            number = self.date_number(stamp)
            measurement = value / 100
            if previous is not None:
                previous_stamp, previous_number, previous_value = previous
                if stamp - previous_stamp > MAX_GAP_MS:
                    gaps.append(((previous_number, previous_value), (number, measurement)))
                    timestamps.append(number)
                    measurements.append(math.nan)
                for boundary in (left, right):
                    if previous_number < boundary < number:
                        ratio = (boundary - previous_number) / (number - previous_number)
                        values.append(previous_value + ratio * (measurement - previous_value))
            if left <= number <= right:
                values.append(measurement)
                hover_times.append(number)
                hover_points.append((stamp, value))
            timestamps.append(number)
            measurements.append(measurement)
            previous = (stamp, number, measurement)
        if len(values) == initial_count:
            return
        raw = key[-1] == "raw"
        axis.plot(timestamps, measurements, color=color, linestyle=linestyle, marker="." if raw else None,
                  linewidth=1.25 if raw else 2.1, alpha=0.7 if raw else 1.0, markersize=4, label=label)
        if gaps:
            axis.add_collection(LineCollection(gaps, colors=color, linestyles=(0, (3, 3)),
                                               linewidths=1.0 if raw else 1.5, alpha=0.45), autolim=False)
        self.visible_series[key] = (axis, hover_times, hover_points, label)

    def update_legend(self, entries):
        if entries != self.legend_entries:
            top = self.legend.yview()[0]
            self.legend.delete(0, tk.END)
            for _, label, _, glyph in entries:
                self.legend.insert(tk.END, f"{glyph}  {label}")
            self.legend.yview_moveto(top)
            self.legend_entries = entries
        for index, (key, _, color, _) in enumerate(entries):
            foreground = MUTED if key in self.hidden else color
            self.legend.itemconfigure(index, foreground=foreground, selectforeground=foreground)

    @staticmethod
    def date_number(milliseconds):
        # Matplotlib по умолчанию использует эпоху Unix.
        return milliseconds / 86_400_000

    def toggle_legend_item(self, event):
        if not self.legend_entries:
            return
        index = self.legend.nearest(event.y) if event.num == 1 else self.legend.index(tk.ACTIVE)
        box = self.legend.bbox(index)
        if event.num == 1 and (box is None or event.y >= box[1] + box[3]):
            return
        key = self.legend_entries[index][0]
        if key is not None:
            self.hidden.symmetric_difference_update((key,))
            self.draw()

    def hover(self, event):
        if self.drag_origin is not None:
            if event.x is not None:
                self.drag_to(event)
            return
        if event.x is None or event.y is None or not self.axes.bbox.contains(event.x, event.y):
            self.clear_hover()
            return
        pointer_time, pointer_y = self.axes.transData.inverted().transform((event.x, event.y))
        nearest = None
        for key, (axis, times, points, label) in self.visible_series.items():
            index = bisect_left(times, pointer_time)
            for i in range(max(0, index - 1), min(len(times), index + 1)):
                timestamp = times[i]
                received_ms, value = points[i]
                x, y = axis.transData.transform((timestamp, value / 100))
                if abs(x - event.x) > 14 or abs(y - event.y) > 22:
                    continue
                distance = (x - event.x) ** 2 + (y - event.y) ** 2
                if nearest is None or distance < nearest[0]:
                    nearest = (distance, key, label, received_ms, timestamp, value, y)
        index = bisect_left(self.event_times, pointer_time)
        candidates = range(max(0, index - 1), min(len(self.events), index + 1))
        nearest_event = min(candidates, key=lambda i: abs(self.event_times[i] - pointer_time), default=None)
        if nearest_event is not None:
            timestamp = self.event_times[nearest_event]
            x, y = self.axes.get_xaxis_transform().transform((timestamp, RELAY_MARKER_Y))
            if abs(x - event.x) <= 6 and (abs(y - event.y) <= 10 or nearest is None):
                occurred_ms, code, reason = self.events[nearest_event]
                stamp = datetime.fromtimestamp(occurred_ms / 1000).strftime("%d.%m %H:%M:%S")
                text = f"{RELAY_STYLES[code][0]}  ·  {stamp}\n{self.heat_reasons.get(reason, reason)}"
                self.show_hover(("relay", nearest_event), timestamp, pointer_y, text, event)
                return

        _, marker_y = self.axes.get_xaxis_transform().transform((pointer_time, RELAY_MARKER_Y))
        if (nearest is None or abs(marker_y - event.y) <= 10) and self.hover_relay_estimate(
                event, pointer_time, pointer_y):
            return
        if nearest is None:
            self.clear_hover()
        else:
            _, key, label, received_ms, timestamp, value, y = nearest
            stamp = datetime.fromtimestamp(received_ms / 1000).strftime("%d.%m %H:%M:%S")
            formatted = f"{value / 100:.2f}".replace(".", ",")
            text = f"{label}\n{stamp}  ·  {formatted} {METRICS[key[0]][1]}"
            _, hover_y = self.axes.transAxes.inverted().transform((event.x, y))
            self.show_hover((key, received_ms), timestamp, hover_y, text, event)

    def hover_relay_estimate(self, event, pointer_time, pointer_y):
        transform = self.axes.get_xaxis_transform()
        for earliest_ms, latest_ms, code, estimate_ms in self.estimates:
            left, _ = transform.transform((self.date_number(earliest_ms), 0))
            right, _ = transform.transform((self.date_number(latest_ms), 0))
            if left - 4 <= event.x <= right + 4:
                label = RELAY_STYLES[code][0].removeprefix("Запрос ")
                start = datetime.fromtimestamp(earliest_ms / 1000).strftime("%d.%m %H:%M:%S")
                end = datetime.fromtimestamp(latest_ms / 1000).strftime("%d.%m %H:%M:%S")
                text = f"Оценка {label} по телеметрии\nМежду {start} и {end}"
                if estimate_ms is not None:
                    stamp = datetime.fromtimestamp(estimate_ms / 1000).strftime("%H:%M:%S")
                    text += f"\nОколо {stamp}"
                self.show_hover(("relay_estimate", earliest_ms, code), pointer_time, pointer_y, text, event)
                return True
        return False

    def show_hover(self, key, timestamp, value, text, event):
        if self.hover_at == key:
            return
        self.hover_at = key
        self.cursor.set_xdata([timestamp, timestamp])
        self.cursor.set_visible(True)
        self.annotation.xy = (timestamp, value)
        self.annotation.set_text(text)
        right = event.x > self.axes.bbox.x0 + self.axes.bbox.width / 2
        top = event.y > self.axes.bbox.y0 + self.axes.bbox.height / 2
        self.annotation.set_position((-10 if right else 10, -12 if top else 12))
        self.annotation.set_horizontalalignment("right" if right else "left")
        self.annotation.set_verticalalignment("top" if top else "bottom")
        self.annotation.set_visible(True)
        self.canvas.draw_idle()

    def clear_hover(self, _event=None):
        if self.hover_at is not None:
            self.hover_at = None
            self.cursor.set_visible(False)
            self.annotation.set_visible(False)
            self.canvas.draw_idle()
