"""Локальный журнал и общий график температур спутников."""

from datetime import datetime
from math import ceil, floor
from pathlib import Path
import sqlite3
import time
import tkinter as tk
from tkinter import ttk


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
COLORS = ("#1468a0", "#b44a2f", "#26845e", "#7659ab")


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

    def record(self, sensors, observed_ms):
        samples = [
            (sensor["node_id"].upper(), observed_ms - sensor["age_ms"],
             sensor["sequence"], sensor["temperature_centi_c"])
            for sensor in sensors if sensor["status"] == "fresh"
        ]
        if not samples:
            return False
        with self.connection:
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


class TemperatureChart(ttk.Frame):
    def __init__(self, parent, history, names):
        super().__init__(parent)
        self.history = history
        self.names = names
        self.node_ids = dict.fromkeys(names)
        self.last_draw_ms = 0
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        ttk.Label(self, text="История температуры", font=("Segoe UI", 11, "bold")).grid(
            row=0, column=0, sticky="w"
        )
        self.period = tk.StringVar(value="1 ч")
        periods = ttk.Combobox(self, values=tuple(PERIODS), state="readonly",
                               width=8, textvariable=self.period)
        periods.grid(row=0, column=1, sticky="e")
        periods.bind("<<ComboboxSelected>>", self.draw)
        self.canvas = tk.Canvas(self, height=200, background="#fafbfd", highlightthickness=1,
                                highlightbackground="#d6dde4")
        self.canvas.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(5, 0))
        self.canvas.bind("<Configure>", self.draw)

        self.status = tk.StringVar(value="История недоступна" if history is None else "")
        ttk.Label(self, textvariable=self.status, foreground="#9c2a24").grid(
            row=2, column=0, columnspan=2, sticky="w"
        )

    def update_history(self, sensors, observed_ms):
        if self.history is None:
            return
        try:
            changed = self.history.record(sensors, observed_ms)
        except sqlite3.Error:
            self.status.set("Не удалось записать историю")
            return
        self.status.set("")
        for sensor in sensors:
            self.node_ids.setdefault(sensor["node_id"].upper())
        if changed or observed_ms - self.last_draw_ms >= 15_000:
            self.draw()

    def draw(self, _event=None):
        canvas = self.canvas
        width, height = canvas.winfo_width(), canvas.winfo_height()
        if width < 220 or height < 120:
            return
        canvas.delete("all")
        end_ms = self.last_draw_ms = time.time_ns() // 1_000_000
        start_ms = end_ms - PERIODS[self.period.get()]
        try:
            series = {} if self.history is None else self.history.series(self.node_ids, start_ms, end_ms)
        except sqlite3.Error:
            self.status.set("Не удалось прочитать историю")
            return
        temperatures = [value / 100 for points in series.values() for _, value in points]
        if not temperatures:
            canvas.create_text(width / 2, height / 2, fill="#53606c",
                               text="Нет измерений за выбранный период")
            return

        low, high = floor(min(temperatures)), ceil(max(temperatures))
        if high - low < 2:
            midpoint = (low + high) / 2
            low, high = midpoint - 1, midpoint + 1
        left, top, right, bottom = 50, 32, width - 26, height - 26
        for i in range(5):
            fraction = i / 4
            y = bottom - fraction * (bottom - top)
            x = left + fraction * (right - left)
            timestamp = datetime.fromtimestamp((start_ms + fraction * (end_ms - start_ms)) / 1000)
            canvas.create_line(left, y, right, y, fill="#dce4ec")
            canvas.create_text(left - 7, y, text=f"{low + fraction * (high - low):.1f}°".replace(".", ","),
                               anchor="e", fill="#45525e")
            canvas.create_text(x, bottom + 8, text=timestamp.strftime("%H:%M"), anchor="n", fill="#45525e")

        legend_x = left
        for index, (node_id, points) in enumerate(series.items()):
            if not points:
                continue
            color = COLORS[index % len(COLORS)]
            name = self.names.get(node_id, node_id)
            canvas.create_line(legend_x, 15, legend_x + 13, 15, fill=color, width=2)
            label = canvas.create_text(legend_x + 18, 15, text=name, anchor="w", fill="#202c37")
            legend_x = canvas.bbox(label)[2] + 18

            segment = []
            previous = None
            for received_ms, value in points:
                x = left + (received_ms - start_ms) / (end_ms - start_ms) * (right - left)
                y = bottom - (value / 100 - low) / (high - low) * (bottom - top)
                if previous is not None and received_ms - previous > MAX_GAP_MS:
                    self.draw_segment(segment, color)
                    segment = []
                segment.extend((x, y))
                previous = received_ms
            self.draw_segment(segment, color)

    def draw_segment(self, points, color):
        if len(points) == 2:
            x, y = points
            self.canvas.create_oval(x - 2, y - 2, x + 2, y + 2, fill=color, outline="")
        elif points:
            self.canvas.create_line(points, fill=color, width=2)
