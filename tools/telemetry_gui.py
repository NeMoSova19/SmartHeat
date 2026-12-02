"""Оконный монитор SmartHeat."""

import argparse
from datetime import datetime
from decimal import Decimal, InvalidOperation
from http.client import HTTPException
from ipaddress import IPv4Address
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import sqlite3
from threading import Thread
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

from history_export import DATE_FORMAT, export_history, parse_export_time
from monitor_theme import ERROR, MUTED, SURFACE, WARNING, configure_theme
from regulation_gui import RegulationWindow
from telemetry import (
    ControllerError, STATUSES, fetch_event_history, fetch_heat_transitions, fetch_sample_history, fetch_telemetry,
    save_heating,
)


HEAT_REASONS = {
    "unconfigured": "Комнатный датчик не настроен",
    "disabled": "Автоматика выключена",
    "waiting_for_sample": "Ожидание комнатного датчика",
    "sensor_error": "Ошибка комнатного датчика",
    "stale": "Показание комнатного датчика устарело",
    "setpoint_met": "Уставка достигнута",
    "hysteresis": "Температура в пределах гистерезиса",
    "startup_delay": "Пауза после запуска",
    "minimum_off": "Минимальная пауза",
    "minimum_on": "Уставка достигнута · Выключение через",
    "maximum_on": "Достигнут лимит времени ВКЛ",
    "below_setpoint": "Температура ниже уставки",
    "pid_pulse": "Импульс PID",
    "pid_idle": "Пауза между импульсами PID",
    "maintenance": "Обслуживание контроллера",
}
SETTINGS_FIELDS = ("enabled", "setpoint_centi_c", "hysteresis_centi_c")
HEAT_MODES = {"relay_auto": "Управление котлом", "simulation": "Симуляция"}
TIMING_FIELDS = (
    ("startup_delay_s", "Пауза после запуска", 0, 3600),
    ("minimum_off_s", "Мин. время ВЫКЛ", 0, 3600),
    ("minimum_on_s", "Мин. время ВКЛ", 0, 3600),
    ("maximum_on_s", "Макс. время ВКЛ", 0, 3600),
    ("freshness_s", "Свежесть данных", 30, 600),
)
REMAINING_FIELDS = {
    "startup_delay": "startup_delay_remaining_ms",
    "minimum_off": "minimum_off_remaining_ms",
    "minimum_on": "minimum_on_remaining_ms",
}
CONNECTION_ERRORS = (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError)
HISTORY_SOURCES = {
    "history": (fetch_sample_history, "замеров"),
    "events": (fetch_event_history, "переключений"),
}


def format_value(value, scale, decimals):
    return "—" if value is None else f"{value / scale:.{decimals}f}".replace(".", ",")


def temperature_input(value, lower, upper, label):
    try:
        number = Decimal(value.strip().replace(",", "."))
        if number.is_finite() and lower <= number <= upper:
            rounded = number.quantize(Decimal("0.01"))
            if number == rounded:
                return int(rounded * 100)
    except InvalidOperation:
        pass
    raise ValueError(f"{label}: введите число от {lower} до {upper} °C с точностью до сотых.")


def seconds_input(value, label, lower, upper):
    value = value.strip()
    if len(value) <= len(str(upper)) and value.isdecimal() and lower <= int(value) <= upper:
        return int(value)
    raise ValueError(f"{label}: введите целое число от {lower} до {upper} секунд.")


class HeatingPanel(ttk.Frame):
    def __init__(self, parent, names, on_save, on_open_log, on_open_regulation):
        super().__init__(parent, style="Surface.TFrame", padding=(14, 10))
        self.names = names
        self.on_save = on_save
        self.current = None
        self.applied = None
        self.dirty = False
        self.loading_fields = False
        self.saving = False
        self.awaiting_confirmation = None
        self.columnconfigure(1, weight=1)

        ttk.Label(self, text="Отопление", style="Heading.TLabel", background=SURFACE).grid(
            row=0, column=0, sticky="w")
        self.mode = tk.StringVar()
        actions = ttk.Frame(self, style="Surface.TFrame")
        actions.grid(row=0, column=1, sticky="e")
        ttk.Label(actions, textvariable=self.mode, style="Muted.Surface.TLabel").pack(side="left", padx=(0, 10))
        ttk.Button(actions, text="Регулятор", command=on_open_regulation).pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="Журнал переключений", command=on_open_log).pack(side="left")
        self.summary = tk.StringVar(value="Ожидание данных")
        ttk.Label(self, textvariable=self.summary, style="Surface.TLabel").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.reason = ttk.Label(self, style="Muted.Surface.TLabel")
        self.reason.grid(row=2, column=0, columnspan=2, sticky="w", pady=(0, 8))

        controls = ttk.Frame(self, style="Surface.TFrame")
        controls.grid(row=3, column=0, columnspan=2, sticky="ew")
        self.enabled = tk.BooleanVar()
        self.setpoint = tk.StringVar()
        self.hysteresis = tk.StringVar()
        self.toggle = ttk.Checkbutton(controls, text="Автоматика", variable=self.enabled,
                                      style="Surface.TCheckbutton")
        self.toggle.grid(row=0, column=0, rowspan=2, sticky="w", padx=(0, 16))
        self.entries = []
        for column, (label, variable) in enumerate(
                (("Уставка, °C", self.setpoint), ("Гистерезис, °C", self.hysteresis)), start=1):
            ttk.Label(controls, text=label, style="Muted.Surface.TLabel").grid(row=0, column=column, sticky="w")
            entry = ttk.Entry(controls, textvariable=variable, width=12)
            entry.grid(row=1, column=column, sticky="ew", padx=(0, 10))
            entry.bind("<Return>", lambda _event: self.apply())
            self.entries.append(entry)
        self.apply_button = ttk.Button(controls, text="Применить", style="Accent.TButton", command=self.apply)
        self.apply_button.grid(row=1, column=3, padx=(0, 6))
        self.reset_button = ttk.Button(controls, text="Сбросить правки", command=self.restore)
        self.reset_button.grid(row=1, column=4, padx=(0, 6))
        self.off_button = ttk.Button(controls, text="Выключить автоматику", command=self.turn_off)
        self.off_button.grid(row=1, column=5)
        self.mode_choice = ttk.Combobox(controls, values=list(HEAT_MODES.values()), width=22, state="disabled")
        self.mode_choice.grid(row=1, column=6, padx=(10, 0))
        self.mode_choice.bind("<<ComboboxSelected>>", self.select_mode)
        timing_controls = ttk.Frame(self, style="Surface.TFrame")
        timing_controls.grid(row=4, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self.timing_values = {key: tk.StringVar() for key, *_ in TIMING_FIELDS}
        self.timing_entries = {}
        for column, (key, label, _, _) in enumerate(TIMING_FIELDS):
            ttk.Label(timing_controls, text=f"{label}, с", style="Muted.Surface.TLabel").grid(
                row=0, column=column, sticky="w", padx=(0, 14))
            entry = ttk.Entry(timing_controls, textvariable=self.timing_values[key], width=12)
            entry.grid(row=1, column=column, sticky="ew", padx=(0, 14))
            entry.bind("<Return>", lambda _event: self.apply())
            self.timing_entries[key] = entry
        self.timing_status = ttk.Label(timing_controls, style="Muted.Surface.TLabel")
        self.timing_status.grid(row=1, column=len(TIMING_FIELDS), sticky="w")
        self.feedback = ttk.Label(self, text=" ", style="Muted.Surface.TLabel")
        self.feedback.grid(row=5, column=0, columnspan=2, sticky="w", pady=(6, 0))
        for variable in (self.enabled, self.setpoint, self.hysteresis, *self.timing_values.values()):
            variable.trace_add("write", self.on_edit)
        self.update_controls()

    def on_edit(self, *_):
        if not self.loading_fields:
            self.dirty = True
            self.set_feedback("Есть неприменённые изменения")
            self.update_controls()

    def set_feedback(self, text, style="Muted"):
        self.feedback.configure(text=text or " ", style=f"{style}.Surface.TLabel")

    def select_mode(self, _event):
        self.enabled.set(False)

    def update_controls(self):
        editable = self.current is not None and self.applied is not None and not self.saving
        for widget in (self.toggle, *self.entries):
            widget.state(["!disabled" if editable else "disabled"])
        self.mode_choice.configure(state="readonly" if editable and "mode" in self.applied else "disabled")
        timings_available = self.applied is not None and all(key in self.applied for key in self.timing_values)
        for key, widget in self.timing_entries.items():
            widget.state(["!disabled" if editable and key in self.applied else "disabled"])
        older_firmware = self.current is not None and self.applied is not None and not timings_available
        self.timing_status.configure(text="Нужна новая прошивка" if older_firmware else "")
        for widget, active in ((self.apply_button, editable and self.dirty),
                               (self.reset_button, editable and self.dirty),
                               (self.off_button, editable and self.applied["enabled"])):
            widget.state(["!disabled" if active else "disabled"])

    def restore(self, clear_feedback=True):
        settings = self.applied
        if settings is None:
            return
        self.loading_fields = True
        self.enabled.set(settings["enabled"])
        self.mode_choice.set(HEAT_MODES.get(settings.get("mode"), ""))
        self.setpoint.set(format_value(settings["setpoint_centi_c"], 100, 2))
        self.hysteresis.set(format_value(settings["hysteresis_centi_c"], 100, 2))
        for key, variable in self.timing_values.items():
            variable.set(str(settings.get(key, "")))
        self.loading_fields = False
        self.dirty = False
        if clear_feedback:
            self.set_feedback("")
        self.update_controls()

    def update_heating(self, heating):
        self.current = heating
        if heating is None:
            self.mode.set("")
            self.summary.set("Нет актуальных данных об отоплении")
            self.reason.configure(text="")
        else:
            automatic = heating.get("mode") == "relay_auto"
            self.mode.set(HEAT_MODES.get(heating.get("mode"), ""))
            node_id = heating.get("node_id")
            name = self.names.get(node_id, node_id) if node_id else "Температура комнат"
            requested = "ВКЛ" if heating.get("requested") else "ВЫКЛ"
            relay = ""
            if automatic:
                relay = "  ·  Команда реле " + ("ВКЛ" if heating.get("relay_commanded") else "ВЫКЛ")
            setpoint = format_value(heating.get("effective_setpoint_centi_c", heating.get("setpoint_centi_c")), 100, 2)
            self.summary.set(f"{name}  ·  Уставка {setpoint} °C  ·  Запрос {requested}{relay}")
            code = heating.get("reason", "")
            reason = HEAT_REASONS.get(code, code)
            remaining = heating.get(REMAINING_FIELDS.get(code), 0)
            if remaining > 0:
                seconds = (remaining + 999) // 1000
                reason += f" {seconds} с" if code == "minimum_on" else f" ({seconds} с)"
            startup_remaining = heating.get("startup_delay_remaining_ms", 0)
            if code != "startup_delay" and startup_remaining > 0:
                reason += f" · Пауза после запуска ({(startup_remaining + 999) // 1000} с)"
            maximum_remaining = heating.get("maximum_on_remaining_ms", 0)
            if maximum_remaining > 0:
                reason += f" · До лимита ВКЛ {(maximum_remaining + 999) // 1000} с"
            style = "Warning" if code in {"stale", "sensor_error", "maximum_on"} else "Muted"
            self.reason.configure(text=reason, style=f"{style}.Surface.TLabel")
            writable = all(key in heating for key in SETTINGS_FIELDS) and heating["setpoint_centi_c"] is not None
            previous = self.applied
            self.applied = {key: heating[key] for key in SETTINGS_FIELDS} if writable else None
            if writable and heating.get("mode_selectable") and heating.get("mode") in HEAT_MODES:
                self.applied["mode"] = heating["mode"]
            if writable:
                self.applied.update((key, heating[key]) for key in self.timing_values if key in heating)
            if self.applied is None and not self.saving:
                note = "Эта версия прошивки поддерживает только просмотр" if node_id else "Настройка недоступна"
                self.set_feedback(note)
            elif self.applied != previous and not self.dirty and not self.saving:
                self.restore(clear_feedback=previous is None)
            if self.awaiting_confirmation is not None:
                settings, self.awaiting_confirmation = self.awaiting_confirmation, None
                self.show_save_result(settings)
        self.update_controls()

    def apply(self):
        if self.apply_button.instate(["disabled"]):
            return
        try:
            settings = {
                "enabled": self.enabled.get(),
                "setpoint_centi_c": temperature_input(self.setpoint.get(), 15, 35, "Уставка"),
                "hysteresis_centi_c": temperature_input(self.hysteresis.get(), 0, 1, "Гистерезис"),
            }
            settings.update((key, seconds_input(self.timing_values[key].get(), label, lower, upper))
                            for key, label, lower, upper in TIMING_FIELDS if key in self.applied)
            if settings.get("maximum_on_s") and settings["maximum_on_s"] < settings.get("minimum_on_s", 0):
                raise ValueError("Макс. время ВКЛ должно быть не меньше мин. времени ВКЛ.")
        except ValueError as error:
            self.set_feedback(str(error), "Error")
            return
        mode = self.current.get("mode")
        if "mode" in self.applied:
            selected = self.mode_choice.get()
            settings["mode"] = next((key for key, name in HEAT_MODES.items() if name == selected), None)
            if settings["mode"] is None:
                self.set_feedback("Выберите режим отопления", "Warning")
                return
            if settings["mode"] != mode and settings["enabled"]:
                self.set_feedback("Примените смену режима при выключенной автоматике", "Warning")
                return
        if mode == "relay_auto" and settings["enabled"] and not self.applied["enabled"]:
            if not messagebox.askyesno("Включить автоматику", "Контроллер сможет подавать запрос отопления на котёл.",
                                      parent=self.winfo_toplevel()):
                return
            if self.current is None or self.current.get("mode") != "relay_auto":
                return
        self.submit(settings)

    def turn_off(self):
        if not self.off_button.instate(["disabled"]):
            self.submit({**{key: self.applied[key] for key in SETTINGS_FIELDS}, "enabled": False})

    def submit(self, settings):
        self.saving = True
        self.set_feedback("Применение настроек…")
        self.update_controls()
        self.on_save(settings)

    def finish_save(self, settings, heating, error):
        self.saving = False
        if error is not None:
            if isinstance(error, ControllerError):
                self.set_feedback(f"Контроллер отклонил настройки ({error})", "Error")
                self.update_controls()
            else:
                self.awaiting_confirmation = settings
                self.update_heating(None)
                self.set_feedback("Ответ потерян. Проверяем состояние контроллера…", "Warning")
            return
        self.dirty = False
        self.update_heating(heating)
        self.restore(clear_feedback=False)
        self.show_save_result(settings)

    def show_save_result(self, settings):
        if self.applied is not None and all(self.applied.get(key) == value for key, value in settings.items()):
            self.restore(clear_feedback=False)
            self.set_feedback("Настройки применены", "Good")
        else:
            self.set_feedback("Настройки отличаются от отправленных", "Warning")


class TransitionWindow(tk.Toplevel):
    def __init__(self, parent, controller, cutoff_ms=None):
        super().__init__(parent)
        self.controller = controller
        self.cutoff_ms = cutoff_ms
        self.responses = SimpleQueue()
        self.last_entries = None
        self.title("SmartHeat · Журнал переключений")
        self.geometry("680x380")
        self.minsize(640, 250)
        self.transient(parent)
        self.configure(background=parent.cget("background"))
        self.protocol("WM_DELETE_WINDOW", self.close)

        panel = ttk.Frame(self, padding=12)
        panel.pack(fill="both", expand=True)
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(0, weight=1)
        self.table = ttk.Treeview(panel, columns=("time", "state", "temperature", "reason"), show="headings")
        for key, label, width in (("time", "Время ПК", 155), ("state", "Запрос", 70),
                                  ("temperature", "Темп., °C", 112), ("reason", "Причина", 260)):
            anchor = "w" if key in ("time", "reason") else "center"
            self.table.heading(key, text=label, anchor=anchor)
            self.table.column(key, width=width, minwidth=width, anchor=anchor, stretch=key == "reason")
        self.table.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(panel, orient="vertical", command=self.table.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.table.configure(yscrollcommand=scroll.set)
        self.status = ttk.Label(panel, text="Загрузка…", style="Muted.TLabel")
        self.status.grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.request()

    def close(self):
        self.after_cancel(self.next_action)
        self.destroy()

    def request(self):
        Thread(target=self.fetch, daemon=True).start()
        self.next_action = self.after(80, self.receive)

    def fetch(self):
        try:
            data = fetch_heat_transitions(self.controller)
            observed_ms = time.time_ns() // 1_000_000
            uptime_ms = data["uptime_ms"]
            entries = data["transitions"]
            if not isinstance(entries, list) or not all(0 <= entry["uptime_ms"] <= uptime_ms for entry in entries):
                raise ValueError("unexpected transition response")
            boot_ms = observed_ms - uptime_ms
            entries = [entry for entry in entries
                       if self.cutoff_ms is None or boot_ms + entry["uptime_ms"] >= self.cutoff_ms]
            rows = []
            for entry in reversed(entries):
                stamp = datetime.fromtimestamp((boot_ms + entry["uptime_ms"]) / 1000)
                temperature = format_value(entry["temperature_centi_c"], 100, 2)
                if entry["temperature_status"] == "stale":
                    temperature += " (устар.)"
                rows.append((stamp.strftime("%d.%m.%Y %H:%M:%S"), "ВКЛ" if entry["requested"] else "ВЫКЛ",
                             temperature, HEAT_REASONS.get(entry["reason"], entry["reason"])))
            mode = HEAT_MODES.get(data["mode"], data["mode"])
            self.responses.put((entries, rows, mode if rows else f"{mode} · Переходов пока нет"))
        except CONNECTION_ERRORS as error:
            unsupported = isinstance(error, ControllerError) and error.status == 404
            status = "Журнал недоступен в этой прошивке" if unsupported else "Не удалось обновить журнал"
            self.responses.put((None, [], status))

    def receive(self):
        try:
            entries, rows, status = self.responses.get_nowait()
        except Empty:
            self.next_action = self.after(80, self.receive)
            return
        if entries is not None and entries != self.last_entries:
            self.table.delete(*self.table.get_children())
            for row in rows:
                self.table.insert("", "end", values=row)
            self.last_entries = entries
        self.status.configure(text=status, style="Muted.TLabel" if entries is not None else "Warning.TLabel")
        self.next_action = self.after(2000, self.request)


class ExportWindow(tk.Toplevel):
    def __init__(self, parent, database, names, oldest_ms):
        super().__init__(parent)
        self.database = database
        self.names = dict(names)
        self.responses = SimpleQueue()
        now = datetime.now()
        self.scope = tk.StringVar(self, value="all")
        first = datetime.fromtimestamp(oldest_ms / 1000) if oldest_ms is not None else now
        self.first = tk.StringVar(self, value=first.strftime(DATE_FORMAT))
        self.last = tk.StringVar(self, value=now.strftime(DATE_FORMAT))
        self.title("SmartHeat · Экспорт в Excel")
        self.transient(parent)
        self.resizable(False, False)
        self.configure(background=parent.cget("background"))
        self.bind("<Escape>", lambda _event: self.destroy())

        panel = ttk.Frame(self, padding=16)
        panel.grid(sticky="nsew")
        for row, (value, label) in enumerate((("all", "Вся история"), ("range", "Диапазон времени"))):
            ttk.Radiobutton(panel, text=label, variable=self.scope, value=value, command=self.update_scope).grid(
                row=row, column=0, columnspan=2, sticky="w", pady=(0, 5))
        self.entries = []
        for row, (label, value) in enumerate((("С", self.first), ("По", self.last)), start=2):
            ttk.Label(panel, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8))
            entry = ttk.Entry(panel, textvariable=value, width=25)
            entry.grid(row=row, column=1, sticky="ew", pady=2)
            self.entries.append(entry)
        self.feedback = ttk.Label(panel, wraplength=310, style="Muted.TLabel")
        self.feedback.grid(row=4, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.save_button = ttk.Button(panel, text="Сохранить .xlsx…", command=self.save, style="Accent.TButton")
        self.save_button.grid(row=5, column=0, columnspan=2, sticky="e", pady=(8, 0))
        self.update_scope()

    def update_scope(self):
        for entry in self.entries:
            entry.state(["!disabled" if self.scope.get() == "range" else "disabled"])

    def save(self):
        start, end = None, None
        if self.scope.get() == "range":
            try:
                start = parse_export_time(self.first.get())
                end = parse_export_time(self.last.get(), end=True)
                if start > end:
                    raise ValueError("Начало периода должно быть раньше его окончания.")
            except (ValueError, OverflowError, OSError) as error:
                self.feedback.configure(text=str(error), style="Error.TLabel")
                return
        path = filedialog.asksaveasfilename(
            parent=self, title="Экспорт истории SmartHeat",
            initialfile=f"SmartHeat-{datetime.now():%Y-%m-%d}.xlsx",
            defaultextension=".xlsx", filetypes=(("Книга Excel", "*.xlsx"),),
        )
        if not path:
            return
        self.save_button.state(["disabled"])
        self.feedback.configure(text="Экспорт…", style="Muted.TLabel")
        Thread(target=self.write, args=(path, start, end)).start()
        self.after(100, self.receive)

    def write(self, path, start, end):
        try:
            counts = export_history(self.database, path, self.names, HEAT_REASONS, start, end)
        except ModuleNotFoundError:
            self.responses.put((None, "Установите openpyxl из tools/requirements-monitor.txt."))
        except (OSError, sqlite3.Error, ValueError) as error:
            self.responses.put((None, f"Не удалось сохранить книгу Excel. {error}"))
        else:
            self.responses.put((counts, None))

    def receive(self):
        try:
            counts, error = self.responses.get_nowait()
        except Empty:
            self.after(100, self.receive)
            return
        self.save_button.state(["!disabled"])
        if error:
            self.feedback.configure(text=error, style="Error.TLabel")
        else:
            samples, events = counts
            self.feedback.configure(text=f"Сохранено замеров: {samples}. Переключений: {events}.", style="Good.TLabel")


class Monitor:
    def __init__(self, window, controller, names, history, chart_type):
        self.window = window
        self.controller = controller
        self.names = names
        self.shortcut_names = dict(names)
        self.responses = SimpleQueue()
        self.pending = None
        self.in_flight = False
        self.next_poll = 0
        self.history_responses = SimpleQueue()
        self.history_in_flight = False
        self.next_history_poll = dict.fromkeys(HISTORY_SOURCES, 0)
        self.history_status = dict.fromkeys(HISTORY_SOURCES, "")
        self.history_dirty = False
        self.names_rows = dict(names)
        self.transition_window = None
        self.regulation_window = None
        self.export_window = None
        self.satellites = []

        window.title("SmartHeat · Монитор датчиков")
        window.geometry("1030x820")
        window.minsize(790, 720)
        if window.tk.call("tk", "windowingsystem") == "x11":
            window.attributes("-zoomed", True)
        else:
            window.state("zoomed")
        configure_theme(window)
        panel = ttk.Frame(window, padding=(18, 13))
        panel.pack(fill="both", expand=True)
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(3, weight=1)

        header = ttk.Frame(panel)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text="SmartHeat", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        self.connection = ttk.Label(header, text=f"{controller} · Подключение…", style="Muted.TLabel")
        self.connection.grid(row=0, column=1, sticky="e")
        export_button = ttk.Button(header, text="Экспорт в Excel", command=self.open_export)
        export_button.grid(row=0, column=2, padx=(12, 0))
        if history is None:
            export_button.state(["disabled"])
        self.remote_url = os.getenv("SMARTHEAT_REMOTE_URL", "")
        self.remote_window = None
        ttk.Button(header, text="Удалённый доступ", command=self.open_remote).grid(row=0, column=3, padx=(8, 0))

        sensors = ttk.Frame(panel, style="Surface.TFrame", padding=(12, 7))
        sensors.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        sensors.columnconfigure(0, weight=1)
        ttk.Label(sensors, text="Спутники", style="Heading.TLabel", background=SURFACE).grid(
            row=0, column=0, sticky="w", pady=(0, 4))
        self.table = ttk.Treeview(sensors, columns=("name", "temperature", "humidity", "age", "status"),
                                  show="headings", height=2, selectmode="browse")
        for key, label, width, anchor in (
            ("name", "Название", 170, "w"), ("temperature", "Темп., °C", 89, "center"),
            ("humidity", "Влажн., %", 92, "center"), ("age", "Возраст, с", 90, "center"),
            ("status", "Состояние", 133, "w"),
        ):
            self.table.heading(key, text=label, anchor=anchor)
            self.table.column(key, width=width, minwidth=width, anchor=anchor, stretch=key == "name")
        for status, color in (("stale", WARNING), ("sensor_error", ERROR), ("waiting", MUTED), ("offline", MUTED)):
            self.table.tag_configure(status, foreground=color)
        self.table.grid(row=1, column=0, sticky="ew")
        scrollbar = ttk.Scrollbar(sensors, orient="vertical", command=self.table.yview)
        scrollbar.grid(row=1, column=1, sticky="ns")
        self.table.configure(yscrollcommand=scrollbar.set)
        self.sensor_id = ttk.Label(sensors, style="Muted.Surface.TLabel")
        self.sensor_id.grid(row=0, column=0, sticky="e", padx=(0, 4))
        self.table.bind("<<TreeviewSelect>>", self.show_sensor_id)

        self.heating = HeatingPanel(panel, names, self.queue_save, self.open_transitions, self.open_regulation)
        self.heating.grid(row=2, column=0, sticky="ew", pady=(0, 10))
        self.chart = chart_type(panel, history, names, controller, HEAT_REASONS)
        self.chart.grid(row=3, column=0, sticky="nsew")
        self.update_rows(None, waiting=True)
        self.tick()

    def open_remote(self):
        if self.remote_window is not None and self.remote_window.winfo_exists():
            self.remote_window.lift()
            return
        from remote_monitor import open_remote
        address = simpledialog.askstring("Удалённый доступ", "HTTPS-адрес сервера SmartHeat",
                                         initialvalue=self.remote_url, parent=self.window)
        if address:
            self.remote_url = address.strip()
            self.remote_window = tk.Toplevel(self.window)
            open_remote(self.remote_window, self.remote_url)

    def show_sensor_id(self, _event=None):
        selected = self.table.selection()
        self.sensor_id.configure(text=f"ID {selected[0]}" if selected else "")

    def open_export(self):
        if self.export_window is not None and self.export_window.winfo_exists():
            self.export_window.lift()
            return
        history = self.chart.history
        try:
            oldest = history.oldest_timestamp(str(self.controller), self.chart.node_ids)
        except sqlite3.Error:
            messagebox.showerror("SmartHeat", "Не удалось прочитать локальную историю.", parent=self.window)
            return
        self.export_window = ExportWindow(self.window, history.path, self.names, oldest)

    def open_transitions(self):
        if self.transition_window is None or not self.transition_window.winfo_exists():
            try:
                history = self.chart.history
                cutoff_ms = history.cutoff_ms() if history is not None else None
            except sqlite3.Error:
                messagebox.showerror("SmartHeat", "Не удалось прочитать границу истории.", parent=self.window)
                return
            self.transition_window = TransitionWindow(self.window, self.controller, cutoff_ms)
        else:
            self.transition_window.lift()

    def open_regulation(self):
        if self.regulation_window is None or not self.regulation_window.winfo_exists():
            self.regulation_window = RegulationWindow(self.window, self.controller, self.satellites, self.names)
        else:
            self.regulation_window.lift()

    def update_rows(self, sensors, waiting=False):
        if sensors is not None:
            self.satellites = sensors
            for sensor in sensors:
                node_id, name = sensor["node_id"].upper(), sensor.get("name")
                if name:
                    self.names[node_id] = self.shortcut_names.get(node_id, node_id) if name == node_id else name
            self.names_rows = {s["node_id"].upper(): self.names.get(s["node_id"].upper(), s["node_id"])
                               for s in sensors}
        rows = {}
        for sensor in sensors or ():
            node_id = sensor["node_id"].upper()
            status = sensor["status"]
            rows[node_id] = ((self.names_rows[node_id], format_value(sensor["temperature_centi_c"], 100, 2),
                              format_value(sensor["humidity_centi_pct"], 100, 2),
                              format_value(sensor["age_ms"], 1000, 1), STATUSES.get(status, status)), status)
        if sensors is None:
            label = STATUSES["waiting"] if waiting else "нет связи"
            rows = {node_id: ((name, "—", "—", "—", label), "waiting" if waiting else "offline")
                    for node_id, name in self.names_rows.items()}
        for node_id in self.table.get_children():
            if node_id not in rows:
                self.table.delete(node_id)
        for node_id, (values, tag) in rows.items():
            if self.table.exists(node_id):
                self.table.item(node_id, values=values, tags=(tag,))
            else:
                self.table.insert("", "end", iid=node_id, values=values, tags=(tag,))
        self.show_sensor_id()

    def queue_save(self, settings):
        self.pending = settings

    def network(self, settings):
        try:
            data = fetch_telemetry(self.controller) if settings is None else save_heating(self.controller, settings)
            if not isinstance(data, dict):
                raise ValueError("unexpected API response")
            if settings is None:
                sensors = data["satellites"]
                if not isinstance(sensors, list) or any(
                        not isinstance(s.get("node_id"), str) or
                        not {"status", "temperature_centi_c", "humidity_centi_pct", "age_ms", "sequence"} <= s.keys()
                        for s in sensors):
                    raise ValueError("unexpected satellite response")
            self.responses.put((settings, data, None, time.time_ns() // 1_000_000))
        except CONNECTION_ERRORS as error:
            self.responses.put((settings, None, error, time.time_ns() // 1_000_000))

    def fetch_history(self, resource, cursor):
        fetch_page, _ = HISTORY_SOURCES[resource]
        try:
            page, boot_ms = fetch_page(self.controller, cursor)
        except CONNECTION_ERRORS as error:
            self.history_responses.put((resource, cursor, None, None, error))
        else:
            self.history_responses.put((resource, cursor, page, boot_ms, None))

    def show_history_status(self, resource, status):
        self.history_status[resource] = status
        self.chart.sync_status.set(" · ".join(filter(None, self.history_status.values())))

    def sync_history(self):
        history = self.chart.history
        if history is None:
            return
        controller = str(self.controller)
        now = time.monotonic()
        try:
            resource, cursor, page, boot_ms, error = self.history_responses.get_nowait()
        except Empty:
            pass
        else:
            self.history_in_flight = False
            _, label = HISTORY_SOURCES[resource]
            if error is None:
                try:
                    self.history_dirty |= history.import_page(controller, cursor, page, boot_ms, resource)
                except (ValueError, KeyError, TypeError, AttributeError, sqlite3.Error) as import_error:
                    error = import_error
            if error is None:
                remaining = page["head"] - page["next"]
                self.next_history_poll[resource] = now if remaining else now + 5
                self.show_history_status(resource, f"Осталось {label}: {remaining}" if remaining else "")
                chart_age_ms = time.time_ns() // 1_000_000 - self.chart.last_draw_ms
                if self.history_dirty and (not remaining or chart_age_ms >= 1000):
                    self.chart.history_imported()
                    self.history_dirty = False
            else:
                self.next_history_poll[resource] = now + 10
                unsupported = isinstance(error, ControllerError) and error.status == 404
                status = f"История {label} недоступна" if unsupported else f"Ошибка загрузки {label}"
                self.show_history_status(resource, status)

        resource = min(self.next_history_poll, key=self.next_history_poll.get)
        if not self.history_in_flight and now >= self.next_history_poll[resource]:
            try:
                cursor = history.controller_cursor(controller, resource)
            except sqlite3.Error:
                self.next_history_poll[resource] = now + 5
                self.show_history_status(resource, "Не удалось прочитать позицию загрузки")
                return
            self.history_in_flight = True
            Thread(target=self.fetch_history, args=(resource, cursor), daemon=True).start()

    def tick(self):
        try:
            settings, data, error, observed_ms = self.responses.get_nowait()
        except Empty:
            pass
        else:
            self.in_flight = False
            self.next_poll = time.monotonic() + (1 if settings is None else 0)
            if settings is not None:
                self.heating.finish_save(settings, data, error)
            else:
                self.update_snapshot(data, observed_ms)

        if not self.in_flight and (self.pending is not None or time.monotonic() >= self.next_poll):
            settings, self.pending = self.pending, None
            self.in_flight = True
            Thread(target=self.network, args=(settings,), daemon=True).start()
        self.sync_history()
        self.window.after(80, self.tick)

    def update_snapshot(self, data, observed_ms):
        if data is None:
            self.connection.configure(text=f"{self.controller} · Нет связи", style="Warning.TLabel")
        else:
            stamp = datetime.fromtimestamp(observed_ms / 1000).strftime("%H:%M:%S")
            status = f"Обновлено в {stamp}" if data["satellites"] else "Нет зарегистрированных спутников"
            if data.get("clock", {}).get("time_valid") is False:
                status += " · Часы ESP32 не синхронизированы"
            self.connection.configure(text=f"{self.controller} · {status}", style="Good.TLabel")
        self.update_rows(data["satellites"] if data is not None else None)
        self.heating.update_heating(data.get("heating") if data is not None else None)
        self.chart.update_history(data["satellites"] if data is not None else (), observed_ms)


def show_monitor(controller, names):
    window = tk.Tk()
    try:
        from temperature_history import TemperatureChart, TemperatureHistory
    except ModuleNotFoundError as error:
        window.withdraw()
        messagebox.showerror("SmartHeat", f"Модуль {error.name} недоступен.\n"
                             "Установите зависимости: python -m pip install -r tools/requirements-monitor.txt",
                             parent=window)
        window.destroy()
        return
    history_path = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "SmartHeat" / "temperature-history.sqlite3"
    try:
        history = TemperatureHistory(history_path)
    except (OSError, sqlite3.Error):
        history = None
    try:
        Monitor(window, controller, names, history, TemperatureChart)
        window.mainloop()
    finally:
        if history is not None:
            history.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("controller", nargs="?", type=IPv4Address, help="IPv4-адрес ESP32-S3")
    parser.add_argument("--remote", metavar="HTTPS_URL", help="адрес сервера удалённого доступа")
    parser.add_argument("--name", nargs=2, action="append", default=[], metavar=("NODE_ID", "NAME"),
                        help="название спутника в окне, параметр можно повторить")
    args = parser.parse_args()
    if args.remote and args.controller is None:
        from remote_monitor import open_remote
        window = tk.Tk()
        if open_remote(window, args.remote):
            window.mainloop()
    elif args.controller is not None and not args.remote:
        show_monitor(args.controller, {node_id.upper(): name for node_id, name in args.name})
    else:
        parser.error("укажи IPv4-адрес или --remote HTTPS_URL")


if __name__ == "__main__":
    main()
