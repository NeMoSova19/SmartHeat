"""Настройка регулятора и комнатных спутников."""

from decimal import Decimal, InvalidOperation
from functools import partial
from http.client import HTTPException
from queue import Empty, SimpleQueue
from threading import Thread
import tkinter as tk
from tkinter import messagebox, ttk

from telemetry import request_json


STRATEGIES = {
    "single_room": "Одна комната",
    "coldest_room": "Самая холодная",
    "weighted_average": "Средневзвешенная",
}
FIELDS = (
    ("kp_milli", "Kp", 1000, 0, 5000),
    ("ki_micro", "Ki", 1_000_000, 0, 10_000),
    ("kd_milli", "Kd", 1000, 0, 120_000),
    ("window_s", "Окно, с", 1, 60, 3600),
    ("day_start_min", "Начало дня", 0, 0, 1439),
    ("night_start_min", "Начало ночи", 0, 0, 1439),
    ("day_centi_c", "День, °C", 100, 1500, 3500),
    ("night_centi_c", "Ночь, °C", 100, 1500, 3500),
    ("utc_offset_min", "Смещение UTC, мин", 1, -720, 840),
)


def field_text(value, scale):
    if not scale:
        return f"{value // 60:02d}:{value % 60:02d}"
    return f"{value / scale:.6f}".rstrip("0").rstrip(".").replace(".", ",")


def field_value(text, scale, low, high):
    try:
        if not scale:
            hour, minute = map(int, text.split(":"))
            if not (0 <= hour < 24 and 0 <= minute < 60):
                raise ValueError
            return hour * 60 + minute
        value = Decimal(text.replace(",", ".")) * scale
        if low <= value <= high and value == value.to_integral_value():
            return int(value)
    except (InvalidOperation, ValueError):
        pass
    raise ValueError


class RegulationWindow(tk.Toplevel):
    def __init__(self, parent, controller, satellites, names, *, request=None):
        super().__init__(parent)
        self.title("SmartHeat · Регулятор")
        self.resizable(False, False)
        self.transient(parent)
        self.request = request or partial(request_json, str(controller))
        self.satellites = {item["node_id"]: item for item in satellites}
        self.nodes = list(self.satellites)
        self.names = names
        self.responses = SimpleQueue()
        self.after_id = None
        self.protocol("WM_DELETE_WINDOW", self.close)

        panel = ttk.Frame(self, padding=14)
        panel.pack(fill="both", expand=True)
        tabs = ttk.Notebook(panel)
        tabs.pack(fill="both", expand=True)
        controls = ttk.Frame(tabs, padding=12)
        schedule = ttk.Frame(tabs, padding=12)
        sensors = ttk.Frame(tabs, padding=12)
        for page, title in ((controls, "Регулятор"), (schedule, "День и ночь"), (sensors, "Спутники")):
            tabs.add(page, text=title)
            page.columnconfigure(1, weight=1)

        self.mode = self.choice(controls, 0, "Алгоритм", ("Гистерезис", "PID"))
        self.strategy = self.choice(controls, 1, "Температура", tuple(STRATEGIES.values()))
        self.primary = self.choice(controls, 2, "Главный датчик", ())
        self.schedule = tk.BooleanVar()
        ttk.Checkbutton(schedule, text="Расписание", variable=self.schedule).grid(row=0, column=0, sticky="w")
        self.fields = {}
        for index, (key, label, _, _, _) in enumerate(FIELDS):
            page, row = (controls, index + 3) if index < 4 else (schedule, index - 3)
            self.fields[key] = self.entry(page, row, label)
        self.apply = ttk.Button(controls, text="Сохранить настройки", command=self.save, style="Accent.TButton")
        self.apply.grid(row=7, column=0, columnspan=2, sticky="e", pady=(10, 0))
        self.apply_schedule = ttk.Button(schedule, text="Сохранить настройки", command=self.save, style="Accent.TButton")
        self.apply_schedule.grid(row=6, column=0, columnspan=2, sticky="e", pady=(10, 0))
        self.override = self.entry(schedule, 7, "Временная уставка, °C")
        ttk.Button(schedule, text="Применить до смены профиля", command=self.save_override).grid(
            row=8, column=0, columnspan=2, sticky="e", pady=(6, 0))
        ttk.Button(schedule, text="Отменить временную уставку", command=lambda: self.save_override(clear=True)).grid(
            row=9, column=0, columnspan=2, sticky="e", pady=(6, 0))

        self.sensor = self.choice(sensors, 0, "Спутник", ())
        self.sensor.bind("<<ComboboxSelected>>", self.load_sensor)
        self.sensor_name = self.entry(sensors, 1, "Имя на контроллере")
        self.sensor_weight = self.entry(sensors, 2, "Вес")
        self.room = tk.BooleanVar()
        ttk.Checkbutton(sensors, text="Участвует в регулировании", variable=self.room).grid(
            row=3, column=0, columnspan=2, sticky="w")
        ttk.Button(sensors, text="Сохранить спутник", command=self.save_sensor, style="Accent.TButton").grid(
            row=4, column=0, columnspan=2, sticky="e", pady=(10, 0))
        self.status = ttk.Label(panel, style="Muted.TLabel")
        self.status.pack(anchor="w", pady=(7, 0))
        self.update_choices()
        if self.nodes:
            self.sensor.current(0)
            self.load_sensor()
        self.apply.state(["disabled"])
        self.apply_schedule.state(["disabled"])
        self.run("regulation", self.load_settings)

    def choice(self, page, row, label, values):
        ttk.Label(page, text=label).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=3)
        widget = ttk.Combobox(page, values=values, state="readonly", width=35)
        widget.grid(row=row, column=1, sticky="ew")
        return widget

    def entry(self, page, row, label):
        ttk.Label(page, text=label).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=3)
        value = tk.StringVar()
        ttk.Entry(page, textvariable=value).grid(row=row, column=1, sticky="ew")
        return value

    def close(self):
        if self.after_id is not None:
            self.after_cancel(self.after_id)
        self.destroy()

    def run(self, resource, callback, payload=None):
        if self.after_id is not None:
            return
        self.status.configure(text="Связь с контроллером…", style="Muted.TLabel")

        def worker():
            try:
                result = self.request(resource, "GET" if payload is None else "PUT", payload)
            except (OSError, ValueError, HTTPException) as error:
                self.responses.put((None, error))
            else:
                self.responses.put((result, None))

        def receive():
            try:
                result, error = self.responses.get_nowait()
            except Empty:
                self.after_id = self.after(80, receive)
                return
            self.after_id = None
            if error:
                self.status.configure(text=str(error), style="Error.TLabel")
            else:
                callback(result)
                self.status.configure(text="Сохранено" if payload is not None else "", style="Good.TLabel")

        Thread(target=worker, daemon=True).start()
        self.after_id = self.after(80, receive)

    def update_choices(self):
        primary = self.primary.current()
        selected = self.sensor.current()
        labels = [f"{self.names.get(node, node)} · {node}" for node in self.nodes]
        self.primary.configure(values=["Не выбран", *labels])
        self.sensor.configure(values=labels)
        self.primary.current(max(0, primary))
        if selected >= 0:
            self.sensor.current(selected)

    def load_settings(self, data):
        self.mode.current(int(data["pid"]))
        self.strategy.set(STRATEGIES[data["strategy"]])
        primary = data["primary_node_id"]
        self.primary.current(self.nodes.index(primary) + 1 if primary in self.nodes else 0)
        self.schedule.set(data["schedule"])
        for key, _, scale, _, _ in FIELDS:
            self.fields[key].set(field_text(data[key], scale))
        if data.get("override_centi_c") is not None:
            self.override.set(field_text(data["override_centi_c"], 100))
        else:
            self.override.set("")
        self.apply.state(["!disabled"])
        self.apply_schedule.state(["!disabled"])

    def save(self):
        index = self.primary.current()
        if index > 0 and not self.satellites[self.nodes[index - 1]].get("room"):
            self.status.configure(text="Выбранный спутник должен участвовать в регулировании", style="Error.TLabel")
            return
        settings = {
            "pid": self.mode.current() == 1,
            "strategy": tuple(STRATEGIES)[self.strategy.current()],
            "primary_node_id": self.nodes[index - 1] if index > 0 else None,
            "schedule": self.schedule.get(),
        }
        for key, label, scale, low, high in FIELDS:
            try:
                settings[key] = field_value(self.fields[key].get(), scale, low, high)
            except ValueError:
                self.status.configure(text=f"Проверьте поле «{label}»", style="Error.TLabel")
                return
        if settings["day_start_min"] == settings["night_start_min"]:
            self.status.configure(text="Начало дня и ночи должно различаться", style="Error.TLabel")
            return
        if messagebox.askyesno("Применить настройки", "Новые настройки применятся сразу.", parent=self):
            self.run("regulation", self.load_settings, settings)

    def save_override(self, clear=False):
        try:
            setpoint = None if clear else field_value(self.override.get(), 100, 1500, 3500)
        except ValueError:
            self.status.configure(text="Уставка должна быть от 15 до 35 °C", style="Error.TLabel")
            return
        self.run("regulation/override", self.load_settings, {"setpoint_centi_c": setpoint})

    def load_sensor(self, _event=None):
        index = self.sensor.current()
        if index < 0:
            return
        node = self.nodes[index]
        settings = self.satellites[node]
        name = settings.get("name", node)
        self.sensor_name.set("" if name == node else name)
        self.sensor_weight.set(str(settings.get("weight", 1)))
        self.room.set(settings.get("room", False))

    def save_sensor(self):
        index = self.sensor.current()
        if index < 0:
            return
        node = self.nodes[index]
        name = self.sensor_name.get().strip()
        try:
            weight = field_value(self.sensor_weight.get(), 1, 0, 100)
        except ValueError:
            self.status.configure(text="Вес должен быть целым числом от 0 до 100", style="Error.TLabel")
            return
        if len(name.encode("utf-8")) > 48 or any(ord(char) < 32 or ord(char) == 127 for char in name):
            self.status.configure(text="Имя должно занимать до 48 байт UTF-8", style="Error.TLabel")
            return

        def applied(data):
            self.satellites = {item["node_id"]: item for item in data["satellites"]}
            self.names.update((item["node_id"], item["name"]) for item in data["satellites"])
            self.update_choices()
            self.load_sensor()

        self.run("satellites", applied, {"node_id": node, "name": name, "room": self.room.get(), "weight": weight})
