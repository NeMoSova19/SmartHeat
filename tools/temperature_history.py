"""Локальный журнал и общий график температур спутников."""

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

from monitor_theme import ACCENT, CONTROL, EDGE, MUTED, SURFACE, TEXT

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


class TemperatureHistory:
    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path, timeout=0.25)
        self.connection.execute("""
            CREATE TABLE IF NOT EXISTS temperatures (
                node_id TEXT NOT NULL,
                received_ms INTEGER NOT NULL,
                sequence INTEGER NOT NULL,
                temperature_centi_c INTEGER NOT NULL,
                PRIMARY KEY (node_id, received_ms)
            )
        """)
        self.connection.execute("""
            CREATE TABLE IF NOT EXISTS sample_history_cursors (
                controller TEXT PRIMARY KEY,
                boot_id INTEGER NOT NULL,
                next_sequence INTEGER NOT NULL
            )
        """)

    def record(self, sensors, observed_ms):
        samples = [
            (sensor["node_id"].upper(), observed_ms - sensor["age_ms"],
             sensor["sequence"], sensor["temperature_centi_c"])
            for sensor in sensors if sensor["status"] == "fresh"
        ]
        if not samples:
            return False
        with self.connection:
            return self._insert_samples(samples)

    def _insert_samples(self, samples):
        cursor = self.connection.executemany("""
            INSERT OR IGNORE INTO temperatures
            SELECT :node_id, :received_ms, :sequence, :temperature
            WHERE NOT EXISTS (
                SELECT 1 FROM temperatures
                WHERE node_id = :node_id AND sequence = :sequence
                  AND received_ms BETWEEN :received_ms - 3000 AND :received_ms + 3000
            )
        """, [dict(zip(("node_id", "received_ms", "sequence", "temperature"), sample))
              for sample in samples])
        return cursor.rowcount > 0

    def controller_cursor(self, controller):
        return self.connection.execute("""
            SELECT boot_id, next_sequence FROM sample_history_cursors WHERE controller = ?
        """, (controller,)).fetchone()

    def import_page(self, controller, cursor, page, boot_ms):
        rows = page["records"]
        start = page["next"] - len(rows)
        position = cursor[1] if cursor is not None and cursor[0] == page["boot_id"] else 0
        if not (0 <= page["oldest"] <= start <= page["next"] <= page["head"] and
                start == min(max(position, page["oldest"]), page["head"]) and
                (rows or page["next"] == page["head"]) and
                all(row["sequence"] == start + index for index, row in enumerate(rows))):
            raise ValueError("invalid sample history page")
        samples = [
            (row["node_id"].upper(),
             row["utc_s"] * 1000 if row["utc_s"] is not None else boot_ms + row["uptime_s"] * 1000,
             row["packet_sequence"], row["temperature_centi_c"])
            for row in rows if row["temperature_centi_c"] is not None
        ]
        next_cursor = (page["boot_id"], page["next"])
        if next_cursor == cursor:
            return False
        with self.connection:
            # Второе окно могло сохранить ту же страницу, пока шёл запрос.
            self.connection.execute("""
                INSERT OR IGNORE INTO sample_history_cursors VALUES (?, ?, ?)
            """, (controller, -1, 0))
            existing = self.controller_cursor(controller)
            if existing != (cursor if cursor is not None else (-1, 0)):
                return False
            changed = self._insert_samples(samples)
            self.connection.execute("""
                UPDATE sample_history_cursors SET boot_id = ?, next_sequence = ? WHERE controller = ?
            """, (*next_cursor, controller))
        return changed

    def series(self, node_ids, start_ms, end_ms):
        return {
            node_id: self.connection.execute("""
                SELECT received_ms, temperature_centi_c
                FROM temperatures WHERE node_id = ? AND received_ms BETWEEN ? AND ?
                ORDER BY received_ms
            """, (node_id, start_ms, end_ms)).fetchall()
            for node_id in node_ids
        }

    def close(self):
        self.connection.close()

    def known_nodes(self):
        return [row[0] for row in self.connection.execute(
            "SELECT DISTINCT node_id FROM temperatures ORDER BY node_id")]


class TemperatureChart(ttk.Frame):
    def __init__(self, parent, history, names):
        super().__init__(parent, style="Surface.TFrame", padding=(12, 10))
        self.history = history
        self.names = names
        self.node_ids = dict.fromkeys(history.known_nodes() if history else ())
        self.node_ids.update(dict.fromkeys(names))
        self.last_draw_ms = 0
        self.visible_series = {}
        self.hidden = set()
        self.legend_items = {}
        self.hover_at = None
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        ttk.Label(self, text="История температуры", style="Heading.TLabel",
                  background=SURFACE).grid(row=0, column=0, sticky="w")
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
            series = {} if self.history is None else self.history.series(self.node_ids, start_ms, end_ms)
        except sqlite3.Error:
            self.status.set("Не удалось прочитать историю")
            return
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
        if not any(series.values()):
            axes.set_axis_off()
            message = "История недоступна" if self.history is None else "За этот период пока нет измерений"
            axes.text(0.5, 0.5, message, ha="center", va="center", color=MUTED, transform=axes.transAxes)
            self.canvas.draw_idle()
            return

        axes.set_axis_on()
        axes.set_ylabel("°C", color=MUTED)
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
            timestamps, temperatures = [], []
            previous = None
            for received_ms, value in points:
                timestamp = self.date_number(received_ms)
                if previous is not None and received_ms - previous > MAX_GAP_MS:
                    timestamps.append(timestamp)
                    temperatures.append(math.nan)
                timestamps.append(timestamp)
                temperatures.append(value / 100)
                previous = received_ms
            visible = node_id not in self.hidden
            line, = axes.plot(timestamps, temperatures, color=COLORS[index % len(COLORS)], linewidth=1.6,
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
        if event.inaxes != self.axes or event.xdata is None or not self.visible_series:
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
        if nearest is None:
            self.clear_hover()
            return
        _, node_id, received_ms, timestamp, value = nearest
        if self.hover_at == (node_id, received_ms):
            return
        self.hover_at = (node_id, received_ms)
        self.cursor.set_xdata([timestamp, timestamp])
        self.cursor.set_visible(True)
        self.annotation.xy = (timestamp, value / 100)
        stamp = datetime.fromtimestamp(received_ms / 1000).strftime("%d.%m %H:%M:%S")
        temperature = f"{value / 100:.2f}".replace(".", ",")
        self.annotation.set_text(f"{self.names.get(node_id, node_id)}\n{stamp}  ·  {temperature} °C")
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
