"""Окно удалённого доступа SmartHeat."""

from datetime import datetime
import json
from pathlib import Path
import platform
from queue import Empty, SimpleQueue
from threading import Thread
from time import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

from monitor_theme import configure_theme
from regulation_gui import field_value
from remote_client import RemoteClient
from telemetry import ControllerError, STATUSES


ERRORS = {
    "controller_offline": "Контроллер недоступен. Команда не отправлена.",
    "unknown": "Ответ ESP32 потерян. Проверь текущую уставку перед повтором.",
    "schedule_unavailable": "Для временной уставки нужно настроенное расписание и время ESP32.",
    "invalid_claim": "Код привязки недействителен или уже использован.",
    "expired": "Срок команды истёк. ESP32 отклонила её.",
}


def stamp(milliseconds):
    return datetime.fromtimestamp(milliseconds / 1000).strftime("%d.%m %H:%M:%S") if milliseconds else "—"


def number(value):
    return "—" if value is None else f"{value / 100:.2f}"


class RemoteMonitor:
    def __init__(self, window, client):
        self.window, self.client = window, client
        self.responses = SimpleQueue()
        self.busy = False
        self.next_poll = 0
        self.online = False
        self.enabled = None
        self.ids = {}
        window.title("SmartHeat · Удалённый доступ")
        window.geometry("860x520")
        window.minsize(720, 420)
        configure_theme(window)
        container = ttk.Frame(window, padding=16)
        container.pack(fill="both", expand=True)
        actions = ttk.Frame(container)
        actions.pack(fill="x")
        ttk.Label(actions, text="Удалённый доступ", style="Title.TLabel").pack(side="left")
        self.login_button = ttk.Button(actions, text="Войти через Sova ID", command=self.login)
        self.login_button.pack(side="right")
        self.clients_button = ttk.Button(actions, text="Клиенты", command=self.list_clients)
        self.clients_button.pack(side="right", padx=8)

        selection = ttk.Frame(container)
        selection.pack(fill="x", pady=12)
        self.controller = ttk.Combobox(selection, state="readonly", width=39)
        self.controller.pack(side="left")
        self.controller.bind("<<ComboboxSelected>>", self.switch_controller)
        ttk.Button(selection, text="Привязать контроллер", command=self.claim).pack(side="left", padx=8)
        ttk.Button(selection, text="История за сутки", command=self.history).pack(side="right")

        self.table = ttk.Treeview(container, columns=("sensor", "temp", "humidity", "status"), show="headings")
        self.table.pack(fill="both", expand=True)
        for key, title, size in (("sensor", "Спутник", 220), ("temp", "Темп., °C", 110),
                                 ("humidity", "Влажность, %", 120), ("status", "Состояние", 180)):
            self.table.heading(key, text=title)
            self.table.column(key, width=size)
        control = ttk.Frame(container)
        control.pack(fill="x", pady=(12, 4))
        self.heat = ttk.Label(control)
        self.heat.pack(side="left")
        self.enabled_button = ttk.Button(control, text="Автоматика", command=self.change_enabled)
        self.enabled_button.pack(side="left", padx=8)
        self.setpoint = ttk.Entry(control, width=8)
        self.setpoint.pack(side="right", padx=6)
        self.set_button = ttk.Button(control, text="Применить до смены профиля", command=self.set_override)
        self.set_button.pack(side="right")
        self.clear_button = ttk.Button(control, text="Сбросить", command=lambda: self.set_override(True))
        self.clear_button.pack(side="right", padx=8)
        self.status = ttk.Label(container, text="Войди через Sova ID, чтобы подключиться.")
        self.status.pack(anchor="w")
        self.sync_buttons()
        if self.client.token:
            self.run(self.controllers, self.show_controllers)
        self.tick()

    def sync_buttons(self):
        for button, allowed in ((self.login_button, not self.client.token),
                                (self.clients_button, self.client.token),
                                (self.set_button, self.online), (self.clear_button, self.online),
                                (self.enabled_button, self.online and self.enabled is not None)):
            button.state(["!disabled" if allowed and not self.busy else "disabled"])

    def run(self, action, callback):
        if self.busy:
            return
        self.busy = True
        self.sync_buttons()

        def work():
            try:
                self.responses.put((callback, action(), None))
            except Exception as error:
                self.responses.put((callback, None, error))

        Thread(target=work, daemon=True).start()

    def tick(self):
        try:
            callback, result, error = self.responses.get_nowait()
        except Empty:
            pass
        else:
            self.busy = False
            if error is None:
                callback(result)
            else:
                self.online = False
                if isinstance(error, ControllerError) and error.status == 401 and error.code == "invalid_client":
                    self.client.token = None
                    self.status.configure(text="Сеанс истёк или отозван. Войди снова.")
                else:
                    self.status.configure(text=ERRORS.get(getattr(error, "code", None), str(error)))
            self.sync_buttons()
        controller = self.ids.get(self.controller.get())
        if self.client.token and controller and not self.busy and time() >= self.next_poll:
            self.next_poll = time() + 5
            self.run(lambda: self.client.call(f"controllers/{controller}/telemetry"), self.show_snapshot)
        self.window.after(150, self.tick)

    def login(self):
        self.status.configure(text="Подтверди вход в браузере.")
        def login():
            self.client.login((f"Python-монитор · {platform.node()}")[:80])
            return self.controllers()
        self.run(login, self.show_controllers)

    def controllers(self):
        return self.client.call("controllers")

    def show_controllers(self, rows):
        previous = self.controller.get()
        self.ids = {f"{row['name']} · {row['id'][:8]}": row["id"] for row in rows}
        self.controller.configure(values=list(self.ids))
        self.controller.set(previous if previous in self.ids else next(iter(self.ids), ""))
        self.switch_controller()
        if not rows:
            self.status.configure(text="Вход выполнен. Привяжи контроллер по коду.")

    def switch_controller(self, _event=None):
        self.online = False
        self.enabled = None
        self.next_poll = 0
        self.table.delete(*self.table.get_children())
        self.heat.configure(text="")
        self.sync_buttons()

    def claim(self):
        if not self.client.token or self.busy:
            return
        action = messagebox.askyesnocancel(
            "Привязать контроллер", "Загрузить одноразовый код из файла? Выбери «Нет», чтобы ввести его вручную.",
            parent=self.window,
        )
        if action is None:
            return
        if action:
            path = filedialog.askopenfilename(parent=self.window, title="Файл кода привязки",
                                              filetypes=[("Конфигурация SmartHeat", "*.json")])
            if not path:
                return
            try:
                code = json.loads(Path(path).read_text(encoding="utf-8"))["claim_code"]
                if not isinstance(code, str):
                    raise ValueError("invalid code")
            except (OSError, KeyError, TypeError, ValueError):
                messagebox.showwarning("SmartHeat", "В файле отсутствует код привязки.", parent=self.window)
                return
        else:
            code = simpledialog.askstring("Привязать контроллер", "Одноразовый код", show="•", parent=self.window)
        if code:
            def claim():
                self.client.call("controllers/claim", "POST", {"code": code.strip()})
                return self.controllers()
            self.run(claim, self.show_controllers)

    def show_snapshot(self, snapshot):
        if snapshot["id"] != self.ids.get(self.controller.get()):
            return
        self.online = snapshot["online"]
        self.table.delete(*self.table.get_children())
        data = snapshot["telemetry"] or {}
        for reading in data.get("satellites", []):
            self.table.insert("", "end", values=(
                reading.get("name") or reading["node_id"], number(reading.get("temperature_centi_c")),
                number(reading.get("humidity_centi_pct")),
                STATUSES.get(reading.get("status"), "—") if self.online else "Последнее показание",
            ))
        heating = data.get("heating", {})
        self.enabled = heating.get("enabled")
        self.enabled_button.configure(text="Выключить автоматику" if self.enabled else "Включить автоматику")
        setpoint = number(heating.get("effective_setpoint_centi_c"))
        self.heat.configure(text=f"Действующая уставка {setpoint} °C")
        link = "На связи" if self.online else "Нет связи"
        self.status.configure(text=f"{link} · Получено {stamp(snapshot['observed_ms'])}")

    def change_enabled(self):
        if not self.online or self.busy or self.enabled is None:
            return
        enabled = not self.enabled
        if enabled and not messagebox.askyesno(
            "Включить автоматику", "Разрешить ESP32 управлять отоплением по текущим настройкам?",
            parent=self.window,
        ):
            return
        controller = self.ids[self.controller.get()]

        def applied(_result):
            self.enabled = enabled
            self.status.configure(text="ESP32 подтвердила изменение режима автоматики.")
            self.next_poll = time() + 1

        self.run(lambda: self.client.set_enabled(controller, enabled), applied)

    def set_override(self, clear=False):
        if not self.online or self.busy:
            return
        try:
            value = None if clear else field_value(self.setpoint.get(), 100, 1500, 3500)
        except ValueError as error:
            messagebox.showwarning("Временная уставка", str(error), parent=self.window)
            return
        controller = self.ids[self.controller.get()]

        def applied(_result):
            self.status.configure(text="ESP32 подтвердила изменение временной уставки.")
            self.next_poll = time() + 1

        self.run(lambda: self.client.override(controller, value), applied)

    def list_clients(self):
        self.run(lambda: self.client.call("clients"), self.show_clients)

    def show_clients(self, clients):
        dialog = tk.Toplevel(self.window)
        dialog.title("Клиенты SmartHeat")
        table = ttk.Treeview(dialog, columns=("name", "last"), show="headings", selectmode="browse")
        table.heading("name", text="Клиент")
        table.heading("last", text="Последняя активность")
        table.pack(fill="both", expand=True, padx=12, pady=12)
        for client in clients:
            label = client["name"] + (" · этот клиент" if client["current"] else "")
            table.insert("", "end", iid=client["id"], values=(label, stamp(client["seen_ms"])))

        def revoke():
            selection = table.selection()
            if not selection:
                return
            client = next(item for item in clients if item["id"] == selection[0])
            if not messagebox.askyesno("Отозвать доступ", f"Отозвать доступ «{client['name']}»?", parent=dialog):
                return

            def done(_result):
                if dialog.winfo_exists():
                    table.delete(client["id"])
                if client["current"]:
                    self.show_controllers([])
                    self.status.configure(text="Сеанс завершён.")

            self.run(lambda: self.client.revoke(client), done)

        ttk.Button(dialog, text="Отозвать доступ", command=revoke).pack(pady=(0, 12))

    def history(self):
        controller = self.ids.get(self.controller.get())
        if not self.client.token or not controller or self.busy:
            return

        def load():
            cursor = int((time() - 86400) * 1000)
            rows = []
            while True:
                page = self.client.call(f"controllers/{controller}/history?after_ms={cursor}")
                rows.extend(page)
                if len(page) < 256:
                    return rows
                cursor = page[-1]["observed_ms"]

        self.status.configure(text="Загрузка истории…")
        self.run(load, self.show_history)

    def show_history(self, rows):
        dialog = tk.Toplevel(self.window)
        dialog.title("История за последние сутки")
        dialog.geometry("750x540")
        table = ttk.Treeview(dialog, columns=("time", "sensor", "temp", "humidity"), show="headings")
        scrollbar = ttk.Scrollbar(dialog, orient="vertical", command=table.yview)
        scrollbar.pack(side="right", fill="y")
        table.configure(yscrollcommand=scrollbar.set)
        table.pack(fill="both", expand=True)
        for key, label in (("time", "Получено"), ("sensor", "Спутник"), ("temp", "Темп., °C"),
                           ("humidity", "Влажность, %")):
            table.heading(key, text=label)
        for row in reversed(rows):
            for sensor in row["telemetry"].get("satellites", []):
                table.insert("", "end", values=(stamp(row["observed_ms"]), sensor.get("name") or sensor["node_id"],
                                                 number(sensor.get("temperature_centi_c")),
                                                 number(sensor.get("humidity_centi_pct"))))
        self.status.configure(text=f"Получено снимков истории: {len(rows)}")


def open_remote(window, server):
    try:
        import keyring
        client = RemoteClient(server, keyring)
    except Exception as error:
        messagebox.showerror("SmartHeat", str(error), parent=window)
        window.destroy()
        return False
    RemoteMonitor(window, client)
    return True
