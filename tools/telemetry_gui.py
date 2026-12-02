"""Оконный монитор локальной телеметрии SmartHeat."""

import argparse
from datetime import datetime
from http.client import HTTPException
from ipaddress import IPv4Address
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import sqlite3
from threading import Thread
import time
import tkinter as tk
from tkinter import ttk

from telemetry import STATUSES, fetch_telemetry
from temperature_history import TemperatureChart, TemperatureHistory


HEAT_REASONS = {
    "unconfigured": "Комнатный датчик не настроен",
    "disabled": "Автоматика выключена",
    "waiting_for_sample": "Ожидание комнатного датчика",
    "sensor_error": "Ошибка комнатного датчика",
    "stale": "Показание комнатного датчика устарело",
    "setpoint_met": "Уставка достигнута",
    "hysteresis": "Температура в пределах гистерезиса",
    "minimum_off": "Минимальная пауза",
    "below_setpoint": "Температура ниже уставки",
}


def format_heating(heating):
    if heating is None:
        return "Нет данных о запросе"
    requested = "ВКЛ" if heating["requested"] else "ВЫКЛ"
    setpoint = format_value(heating["setpoint_centi_c"], 100, 2)
    reason = HEAT_REASONS.get(heating["reason"], heating["reason"])
    if heating["reason"] == "minimum_off" and "minimum_off_remaining_ms" in heating:
        seconds = (heating["minimum_off_remaining_ms"] + 999) // 1000
        reason = f"{reason} ({seconds} с)"
    if heating.get("mode") == "relay_auto":
        relay = "ВКЛ" if heating["relay_commanded"] else "ВЫКЛ"
        mode = f"Команда реле {relay}"
    else:
        mode = "Симуляция"
    return f"Уставка {setpoint} °C  ·  Запрос {requested}  ·  {mode}\n{reason}"


def format_value(value, scale, decimals):
    if value is None:
        return "—"
    return f"{value / scale:.{decimals}f}".replace(".", ",")


def show_monitor(controller, names):
    window = tk.Tk()
    window.title("SmartHeat · Монитор датчиков")
    window.minsize(680, 495)
    window.columnconfigure(0, weight=1)
    window.rowconfigure(0, weight=1)

    panel = ttk.Frame(window, padding=(20, 16))
    panel.grid(sticky="nsew")
    panel.columnconfigure(0, weight=1)
    panel.rowconfigure(3, weight=1)
    ttk.Label(panel, text="Показания датчиков", font=("Segoe UI", 15, "bold")).grid(
        row=0, column=0, columnspan=2, sticky="w", pady=(0, 12)
    )

    style = ttk.Style(window)
    style.configure("Telemetry.Treeview", rowheight=30)
    table = ttk.Treeview(
        panel, columns=("name", "temperature", "humidity", "age", "status"),
        show="headings", height=3, style="Telemetry.Treeview", selectmode="none",
    )
    for key, label, width, anchor in (
        ("name", "Спутник", 180, "w"),
        ("temperature", "Темп., °C", 85, "center"),
        ("humidity", "Влажн., %", 85, "center"),
        ("age", "Возраст, с", 82, "center"),
        ("status", "Состояние", 128, "w"),
    ):
        table.heading(key, text=label, anchor=anchor)
        table.column(key, width=width, minwidth=width, anchor=anchor, stretch=key == "name")
    table.tag_configure("muted", foreground="#5a626c")
    table.tag_configure("error", foreground="#a12d26")
    table.grid(row=1, column=0, sticky="nsew")
    scrollbar = ttk.Scrollbar(panel, orient="vertical", command=table.yview)
    table.configure(yscrollcommand=scrollbar.set)
    scrollbar.grid(row=1, column=1, sticky="ns")

    heating_status = tk.StringVar(value="Нет данных о запросе")
    heating_panel = ttk.LabelFrame(panel, text="Отопление", padding=(10, 5))
    heating_panel.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(10, 0))
    ttk.Label(heating_panel, textvariable=heating_status).grid(sticky="w")

    history_path = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "SmartHeat" / "temperature-history.sqlite3"
    try:
        history = TemperatureHistory(history_path)
    except (OSError, sqlite3.Error):
        history = None
    chart = TemperatureChart(panel, history, names)
    chart.grid(row=3, column=0, columnspan=2, sticky="nsew", pady=(10, 0))

    connection_status = tk.StringVar(value=f"Подключение к {controller}…")
    ttk.Label(panel, textvariable=connection_status).grid(
        row=4, column=0, columnspan=2, sticky="w", pady=(10, 0)
    )

    row_status = {"sensor_error": "error", "stale": "muted", "waiting": "muted"}
    responses = SimpleQueue()

    def read_snapshot():
        try:
            snapshot = fetch_telemetry(controller)
            observed_ms = time.time_ns() // 1_000_000
            rows = {}
            for sensor in snapshot["satellites"]:
                node_id = sensor["node_id"].upper()
                status = sensor["status"]
                rows[node_id] = (
                    (
                        names.get(node_id, node_id),
                        format_value(sensor["temperature_centi_c"], 100, 2),
                        format_value(sensor["humidity_centi_pct"], 100, 2),
                        format_value(sensor["age_ms"], 1000, 1),
                        STATUSES[status],
                    ),
                    row_status.get(status, ""),
                )
            responses.put((rows, format_heating(snapshot.get("heating")), snapshot["satellites"], observed_ms))
        except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError):
            responses.put((None, "Нет связи с контроллером", (), time.time_ns() // 1_000_000))

    def update_rows(rows):
        for node_id in table.get_children():
            if node_id not in rows:
                table.delete(node_id)
        for node_id, (values, tag) in rows.items():
            tags = (tag,) if tag else ()
            if table.exists(node_id):
                table.item(node_id, values=values, tags=tags)
            else:
                table.insert("", "end", iid=node_id, values=values, tags=tags)

    def collect_snapshot():
        try:
            rows, heating, sensors, observed_ms = responses.get_nowait()
        except Empty:
            window.after(100, collect_snapshot)
            return
        if rows is None:
            connection_status.set(f"Нет связи с {controller}")
            rows = {
                node_id: ((table.item(node_id, "values")[0], "—", "—", "—", "нет связи"), "muted")
                for node_id in table.get_children()
            }
        elif rows:
            connection_status.set(f"{controller} · Обновлено в {datetime.now():%H:%M:%S}")
        else:
            connection_status.set(f"{controller} · Нет зарегистрированных спутников")
        update_rows(rows)
        heating_status.set(heating)
        chart.update_history(sensors, observed_ms)
        window.after(1000, request_snapshot)

    def request_snapshot():
        Thread(target=read_snapshot, daemon=True).start()
        window.after(100, collect_snapshot)

    update_rows({
        node_id: ((name, "—", "—", "—", STATUSES["waiting"]), "muted")
        for node_id, name in names.items()
    })
    request_snapshot()
    try:
        window.mainloop()
    finally:
        if history is not None:
            history.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("controller", type=IPv4Address, help="IPv4-адрес ESP32-S3")
    parser.add_argument("--name", nargs=2, action="append", default=[], metavar=("NODE_ID", "NAME"),
                        help="название спутника в окне, параметр можно повторить")
    args = parser.parse_args()
    show_monitor(args.controller, {node_id.upper(): name for node_id, name in args.name})


if __name__ == "__main__":
    main()
