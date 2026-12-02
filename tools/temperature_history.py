"""Локальная история замеров спутников и команд реле."""

from bisect import bisect_left
from datetime import datetime, timezone
import math
from pathlib import Path
import sqlite3
import time
import tkinter as tk
from tkinter import ttk

from matplotlib import dates, ticker
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure

from monitor_theme import ACCENT, CONTROL, EDGE, ERROR, MUTED, SURFACE, TEXT
from telemetry import RELAY_EVENT_CODES

MINUTE_MS = 60_000
HOUR_MS = 60 * MINUTE_MS
MAX_GAP_MS = 90_000
PERIODS = {
    "5 мин": 5 * MINUTE_MS,
    "10 мин": 10 * MINUTE_MS,
    "30 мин": 30 * MINUTE_MS,
    "1 ч": HOUR_MS,
    "6 ч": 6 * HOUR_MS,
    "24 ч": 24 * HOUR_MS,
}
COLORS = (ACCENT, "#f2a17e", "#a9baff", "#efcb73", "#e7a5db", "#83d8f0")
METRICS = {
    "temperature": ("Температура", "°C", "temperature_centi_c"),
    "humidity": ("Влажность", "%", "humidity_centi_pct"),
}
RELAY_STYLES = {
    "RELAY_ON": ("Запрос ВКЛ", ACCENT, "^", "--"),
    "RELAY_OFF": ("Запрос ВЫКЛ", ERROR, "v", ":"),
}
RELAY_MARKER_Y = 0.05


class TemperatureHistory:
    def __init__(self, path):
        path = Path(path)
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

    def relay_events(self, controller, start_ms, end_ms):
        return self.connection.execute("""
            SELECT occurred_ms, code, reason FROM relay_events
            WHERE controller = ? AND occurred_ms BETWEEN ? AND ?
            ORDER BY occurred_ms, boot_id, sequence
        """, (controller, start_ms, end_ms)).fetchall()

    def series(self, node_ids, start_ms, end_ms, metric="temperature"):
        column = METRICS[metric][2]
        return {
            node_id: self.connection.execute(f"""
                SELECT received_ms, {column}
                FROM temperatures WHERE node_id = ? AND received_ms BETWEEN ? AND ?
                    AND {column} IS NOT NULL
                ORDER BY received_ms
            """, (node_id, start_ms, end_ms)).fetchall()
            for node_id in node_ids
        }

    def close(self):
        self.connection.close()

    def known_nodes(self):
        return [row[0] for row in self.connection.execute(
            "SELECT DISTINCT node_id FROM temperatures ORDER BY node_id")]


def history_time_ms(row, boot_ms):
    return row["utc_s"] * 1000 if row["utc_s"] is not None else boot_ms + row["uptime_s"] * 1000


class TemperatureChart(ttk.Frame):
    def __init__(self, parent, history, names, controller, heat_reasons):
        super().__init__(parent, style="Surface.TFrame", padding=(12, 10))
        self.history = history
        self.names = names
        self.controller = str(controller)
        self.heat_reasons = heat_reasons
        self.metric = "temperature"
        self.node_ids = dict.fromkeys(history.known_nodes() if history else ())
        self.node_ids.update(dict.fromkeys(names))
        self.last_draw_ms = 0
        self.visible_series = {}
        self.hidden = set()
        self.legend_items = {}
        self.hover_at = None
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        metrics = ttk.Frame(self, style="Surface.TFrame")
        metrics.grid(row=0, column=0, sticky="w")
        self.metric_buttons = {}
        for metric, (label, _unit, _column) in METRICS.items():
            button = ttk.Button(metrics, text=label, padding=(8, 4),
                                command=lambda value=metric: self.select_metric(value))
            button.pack(side="left", padx=(0, 2))
            self.metric_buttons[metric] = button
        self.metric_buttons[self.metric].state(["selected"])
        selector = ttk.Frame(self, style="Surface.TFrame")
        selector.grid(row=0, column=1, sticky="e")
        self.period = "1 ч"
        self.period_buttons = {}
        for period in PERIODS:
            button = ttk.Button(selector, text=period, command=lambda value=period: self.select_period(value),
                                width=7, padding=(8, 4))
            button.pack(side="left", padx=(2, 0))
            self.period_buttons[period] = button

        figure = Figure(figsize=(7, 2.5), facecolor=SURFACE, layout="constrained")
        self.axes = figure.add_subplot()
        self.canvas = FigureCanvasTkAgg(figure, master=self)
        self.canvas.get_tk_widget().grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(5, 0))
        self.canvas.mpl_connect("motion_notify_event", self.hover)
        self.canvas.mpl_connect("figure_leave_event", self.clear_hover)
        self.canvas.mpl_connect("pick_event", self.toggle_series)
        self.status = tk.StringVar()
        ttk.Label(self, textvariable=self.status, style="Error.Surface.TLabel").grid(
            row=2, column=0, sticky="w")
        self.sync_status = tk.StringVar()
        ttk.Label(self, textvariable=self.sync_status, style="Muted.Surface.TLabel").grid(
            row=2, column=1, sticky="e")
        self.select_period(self.period)

    def select_metric(self, metric):
        self.metric_buttons[self.metric].state(["!selected"])
        self.metric = metric
        self.metric_buttons[metric].state(["selected"])
        self.draw()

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
        if changed or len(self.node_ids) != previous_count or observed_ms - self.last_draw_ms >= 15_000:
            self.draw()

    def history_imported(self):
        self.node_ids.update(dict.fromkeys(self.history.known_nodes()))
        self.draw()

    def draw(self):
        end_ms = self.last_draw_ms = time.time_ns() // 1_000_000
        start_ms = end_ms - PERIODS[self.period]
        try:
            series, events = {}, []
            if self.history is not None:
                series = self.history.series(self.node_ids, start_ms, end_ms, self.metric)
                events = self.history.relay_events(self.controller, start_ms, end_ms)
        except sqlite3.Error:
            self.status.set("Не удалось прочитать историю")
            return
        self.events = events
        self.event_times = [self.date_number(stamp) for stamp, _, _ in events]
        self.status.set("")
        axes = self.axes
        axes.clear()
        self.legend_items.clear()
        self.visible_series.clear()
        self.hover_at = None
        axes.set_facecolor(SURFACE)
        axes.tick_params(colors=MUTED, labelsize=9, length=0, pad=7)
        for spine in axes.spines.values():
            spine.set_visible(False)
        axes.set_xlim(self.date_number(start_ms), self.date_number(end_ms))
        have_samples = any(series.values())
        if not have_samples:
            message = "История недоступна" if self.history is None else "За этот период пока нет измерений"
            axes.text(0.5, 0.5, message, ha="center", va="center", color=MUTED, transform=axes.transAxes)
        if not have_samples and not self.events:
            axes.set_axis_off()
            self.canvas.draw_idle()
            return

        axes.set_axis_on()
        if have_samples:
            axes.set_ylabel(METRICS[self.metric][1], color=MUTED)
        axes.grid(axis="y", color=EDGE, linewidth=0.7)
        axes.set_axisbelow(True)
        locator = dates.AutoDateLocator(minticks=4, maxticks=7, tz=datetime.now().astimezone().tzinfo)
        axes.xaxis.set_major_locator(locator)
        axes.xaxis.set_major_formatter(ticker.FuncFormatter(
            lambda value, _position: dates.num2date(value, timezone.utc).astimezone().strftime("%H:%M")))
        axes.yaxis.set_major_locator(ticker.MaxNLocator(nbins=5))
        axes.yaxis.set_major_formatter(ticker.FuncFormatter(
            lambda value, _position: f"{value:.2f}".rstrip("0").rstrip(".").replace(".", ",")))
        handles, ids, values = [], [], []
        for index, (node_id, points) in enumerate(series.items()):
            if not points:
                continue
            timestamps, measurements = [], []
            previous = None
            for received_ms, value in points:
                timestamp = self.date_number(received_ms)
                if previous is not None and received_ms - previous > MAX_GAP_MS:
                    timestamps.append(timestamp)
                    measurements.append(math.nan)
                timestamps.append(timestamp)
                measurements.append(value / 100)
                previous = received_ms
            visible = node_id not in self.hidden
            line, = axes.plot(timestamps, measurements, color=COLORS[index % len(COLORS)], linewidth=1.6,
                              marker=".", markersize=4, label=self.names.get(node_id, node_id), visible=visible)
            handles.append(line)
            ids.append(node_id)
            if visible:
                values.extend(value / 100 for _, value in points)
                self.visible_series[node_id] = ([self.date_number(ms) for ms, _ in points], points)

        if values:
            low, high = min(values), max(values)
            margin = max(0.15, (high - low) * 0.10)
            axes.set_ylim(low - margin, high + margin)
        else:
            axes.set_yticks([])
        transform = axes.get_xaxis_transform()
        for code, (label, color, marker, linestyle) in RELAY_STYLES.items():
            timestamps = [stamp for stamp, (_, event_code, _) in zip(self.event_times, self.events)
                          if event_code == code]
            if timestamps:
                axes.vlines(timestamps, 0, 1, color=color, linestyle=linestyle, linewidth=1,
                            alpha=0.65, transform=transform, zorder=1.5)
                markers, = axes.plot(timestamps, [RELAY_MARKER_Y] * len(timestamps), linestyle="none", marker=marker,
                                     markersize=5, color=color, label=label, transform=transform)
                handles.append(markers)
        legend = axes.legend(handles=handles, loc="upper left", fontsize=8, ncols=min(3, len(handles)),
                             facecolor=CONTROL, edgecolor=EDGE, labelcolor=TEXT, framealpha=0.95)
        for node_id, line, label in zip(ids, legend.get_lines(), legend.get_texts()):
            for artist in (line, label):
                artist.set_picker(True)
                artist.set_alpha(0.4 if node_id in self.hidden else 1)
                self.legend_items[artist] = node_id
        self.cursor = axes.axvline(0, color=MUTED, linewidth=0.8, linestyle="--", visible=False)
        self.annotation = axes.annotate(
            "", (0, 0), xytext=(10, 12), textcoords="offset points", color=TEXT, fontsize=9,
            bbox={"facecolor": CONTROL, "edgecolor": EDGE, "boxstyle": "square,pad=0.5"}, visible=False)
        self.canvas.draw_idle()

    @staticmethod
    def date_number(milliseconds):
        # Matplotlib по умолчанию использует эпоху Unix.
        return milliseconds / 86_400_000

    def toggle_series(self, event):
        node_id = self.legend_items.get(event.artist)
        if node_id is not None:
            self.hidden.symmetric_difference_update((node_id,))
            self.draw()

    def hover(self, event):
        if event.inaxes != self.axes or event.xdata is None or event.ydata is None:
            self.clear_hover()
            return
        nearest = None
        for node_id, (times, points) in self.visible_series.items():
            index = bisect_left(times, event.xdata)
            for i in range(max(0, index - 1), min(len(times), index + 1)):
                timestamp = times[i]
                received_ms, value = points[i]
                x, y = self.axes.transData.transform((timestamp, value / 100))
                if abs(x - event.x) > 14 or abs(y - event.y) > 22:
                    continue
                distance = (x - event.x) ** 2 + (y - event.y) ** 2
                if nearest is None or distance < nearest[0]:
                    nearest = (distance, node_id, received_ms, timestamp, value)
        index = bisect_left(self.event_times, event.xdata)
        candidates = range(max(0, index - 1), min(len(self.events), index + 1))
        nearest_event = min(candidates, key=lambda i: abs(self.event_times[i] - event.xdata), default=None)
        if nearest_event is not None:
            timestamp = self.event_times[nearest_event]
            x, y = self.axes.get_xaxis_transform().transform((timestamp, RELAY_MARKER_Y))
            if abs(x - event.x) <= 6 and (abs(y - event.y) <= 10 or nearest is None):
                occurred_ms, code, reason = self.events[nearest_event]
                stamp = datetime.fromtimestamp(occurred_ms / 1000).strftime("%d.%m %H:%M:%S")
                text = f"{RELAY_STYLES[code][0]}  ·  {stamp}\n{self.heat_reasons.get(reason, reason)}"
                self.show_hover(("relay", nearest_event), timestamp, event.ydata, text, event)
                return

        if nearest is None:
            self.clear_hover()
        else:
            _, node_id, received_ms, timestamp, value = nearest
            stamp = datetime.fromtimestamp(received_ms / 1000).strftime("%d.%m %H:%M:%S")
            formatted = f"{value / 100:.2f}".replace(".", ",")
            text = f"{self.names.get(node_id, node_id)}\n{stamp}  ·  {formatted} {METRICS[self.metric][1]}"
            self.show_hover((node_id, received_ms), timestamp, value / 100, text, event)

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
