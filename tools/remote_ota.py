"""Отправка подписанного образа ESP32 из настольного монитора."""

import hashlib
from http.client import HTTPException
from pathlib import Path
from queue import Empty, SimpleQueue
import re
from threading import Thread
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from ota import ELF_HASH_OFFSET
from telemetry import ControllerError


CHUNK_SIZE = 128 * 1024
MAX_IMAGE = 6 * 1024 * 1024
MIN_IMAGE = 24 + 8 + 256
ACTIVE = {"staging", "starting", "downloading", "installing", "restarting"}
PHASES = {
    "staging": "Образ загружается на сервер", "starting": "Ожидаем ответ ESP32",
    "downloading": "ESP32 загружает образ", "installing": "ESP32 устанавливает образ",
    "restarting": "Ожидаем перезапуск и самопроверку", "installed": "ESP32 подтвердила новый образ",
    "failed": "Обновление завершилось ошибкой", "expired": "Время загрузки истекло",
    "unconfirmed": "Загрузка нового образа не подтверждена. Проверьте текущую версию.",
}
ERRORS = {
    "ota_invalid_signature": "Подпись не подходит этому контроллеру.",
    "ota_invalid_image": "Образ не прошёл проверку.",
    "ota_busy": "Контроллер занят другим обновлением или самопроверкой.",
    "ota_already_installed": "Этот образ уже запущен.",
    "ota_download_failed": "ESP32 не удалось получить образ по HTTPS.",
    "ota_hash_mismatch": "Хеш загруженного образа не совпал.",
    "ota_write_failed": "ESP32 не удалось записать образ.",
    "ota_firmware_required": "Сначала установите прошивку с поддержкой удалённого OTA по локальному HTTPS.",
    "controller_offline": "Контроллер не на связи.",
}


def load_image(path):
    with path.open("rb") as source:
        image = source.read(MAX_IMAGE + 1)
    if not MIN_IMAGE <= len(image) <= MAX_IMAGE or image[0] != 0xE9:
        raise ValueError("Выберите app-образ ESP32 размером до 6 МиБ.")
    try:
        signature = path.with_suffix(path.suffix + ".sig").read_text(encoding="ascii").strip()
    except OSError as error:
        raise ValueError("Рядом с образом нужен файл подписи .bin.sig из той же сборки.") from error
    if not re.fullmatch(r"(?:[0-9a-f]{2}){8,72}", signature):
        raise ValueError("Файл подписи имеет неверный формат.")
    return image, {"size": len(image), "sha256": hashlib.sha256(image).hexdigest(), "signature": signature}


def send_image(client, resource, image, manifest, progress):
    token = client.token
    created = client.call(resource, "POST", manifest, token=token)
    job_url = f"{resource}/{created['id']}"
    starting = False
    try:
        for offset in range(0, len(image), CHUNK_SIZE):
            block = image[offset:offset + CHUNK_SIZE]
            url = f"{job_url}/image?offset={offset}"
            try:
                client.call(url, "PUT", block, token=token)
            except (OSError, HTTPException):
                client.call(url, "PUT", block, token=token)
            progress(min(offset + len(block), len(image)))
        for attempt in range(4):
            starting = True
            try:
                return client.call(job_url + "/start", "POST", token=token)
            except ControllerError as error:
                if error.code == "controller_busy" and attempt < 3:
                    time.sleep(0.5)
                    continue
                starting = error.status >= 500
                raise
    finally:
        if not starting:
            try:
                client.call(job_url, "DELETE", token=token)
            except (OSError, HTTPException, ValueError):
                pass


class RemoteOtaWindow(tk.Toplevel):
    def __init__(self, parent, client, controller_id):
        super().__init__(parent)
        self.client = client
        self.resource = f"controllers/{controller_id}/ota"
        self.responses = SimpleQueue()
        self.busy = False
        self.choosing = False
        self.after_id = None
        self.total = 1
        self.next_poll = 0
        self.device = None
        self.online = False
        self.job_status = tk.StringVar(value="Подключение…")
        self.version = tk.StringVar()
        self.title("SmartHeat · Обновление ESP32")
        self.transient(parent)
        self.resizable(False, False)
        panel = ttk.Frame(self, padding=16)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, textvariable=self.version, width=54).pack(anchor="w")
        ttk.Label(panel, textvariable=self.job_status, wraplength=440).pack(anchor="w", pady=(6, 8))
        self.progress = ttk.Progressbar(panel, mode="determinate", maximum=1)
        self.progress.pack(fill="x", pady=(0, 10))
        self.choose = ttk.Button(panel, text="Выбрать подписанный образ…", command=self.select_image, state="disabled")
        self.choose.pack(anchor="e")
        self.tick()

    def run(self, action, callback):
        self.busy = True
        self.choose.state(["disabled"])

        def worker():
            try:
                self.responses.put((callback, action(), None))
            except (OSError, HTTPException, ValueError, KeyError) as error:
                self.responses.put((callback, None, error))

        Thread(target=worker, daemon=True).start()

    def tick(self):
        self.after_id = None
        while True:
            try:
                value = self.responses.get_nowait()
            except Empty:
                break
            if isinstance(value, int):
                self.progress.configure(value=value)
                self.job_status.set(f"Загружено {value * 100 // self.total} %")
                continue
            callback, result, error = value
            self.busy = False
            self.next_poll = time.monotonic() + 2
            if error is None:
                callback(result)
            else:
                self.job_status.set(ERRORS.get(getattr(error, "code", None), str(error)))
        if not self.busy and not self.choosing and time.monotonic() >= self.next_poll:
            self.run(lambda: self.client.call(self.resource), self.show_status)
        self.after_id = self.after(125, self.tick)

    def destroy(self):
        if self.after_id is not None:
            self.after_cancel(self.after_id)
        super().destroy()

    def show_status(self, result):
        self.device, self.online = result["device"], result["online"]
        device = self.device or {}
        self.version.set(f"Прошивка {device['version']} · {device['slot']}" if device else "Прошивка ESP32")
        job = result["job"]
        if job is not None:
            self.show_job(job)
        elif not self.online:
            self.job_status.set("Контроллер не на связи")
        elif not device:
            self.job_status.set(ERRORS["ota_firmware_required"])
        else:
            self.job_status.set("Можно выбрать образ")
        ready = self.online and device.get("ready") and (job is None or job["phase"] not in ACTIVE)
        self.choose.state(["!disabled" if ready else "disabled"])

    def show_job(self, job):
        phase = job["phase"]
        self.job_status.set(ERRORS.get(job.get("error"), PHASES.get(phase, phase)))
        self.progress.configure(maximum=job["size"], value=job["uploaded"])

    def select_image(self):
        if self.busy or not self.online or not self.device:
            return
        self.choosing = True
        try:
            self.choose_image()
        finally:
            self.choosing = False

    def choose_image(self):
        name = filedialog.askopenfilename(parent=self, title="Подписанный app-образ ESP32",
                                          filetypes=[("Прошивка ESP32", "*.bin")])
        if not name or self.busy:
            return
        try:
            image, manifest = load_image(Path(name))
            if image[ELF_HASH_OFFSET:ELF_HASH_OFFSET + 32].hex() == self.device.get("elf_sha256"):
                raise ValueError(ERRORS["ota_already_installed"])
        except (OSError, ValueError) as error:
            messagebox.showwarning("Обновление ESP32", str(error), parent=self)
            return
        if not messagebox.askyesno("Обновить ESP32", "Реле будет выключено на время обновления. "
                                  "После перезапуска автоматику нужно включить вручную.", parent=self):
            return
        if self.busy or not self.online:
            return
        self.total = len(image)
        self.progress.configure(value=0, maximum=self.total)
        self.run(lambda: send_image(self.client, self.resource, image, manifest, self.responses.put), self.show_job)
