"""Локальный протокол настольного монитора Rust через закрытые каналы процесса."""

import json
from http.client import HTTPException
from ipaddress import IPv4Address
from pathlib import Path
import platform
import sqlite3
import sys
import time

import keyring

from history_export import export_history, parse_export_time
from ota import ELF_HASH_OFFSET
from regulation_gui import FIELDS, STRATEGIES, field_value
from remote_client import RemoteClient, configured_server
from remote_monitor import ERRORS as REMOTE_ERRORS
from remote_ota import ACTIVE, ERRORS as OTA_ERRORS, load_image, send_image
from telemetry import ControllerError, fetch_event_history, fetch_sample_history, fetch_telemetry, request_json
from telemetry_gui import HEAT_MODES, HEAT_REASONS, SETTINGS_FIELDS, TIMING_FIELDS, satellite_rows, seconds_input, temperature_input
from temperature_history import TemperatureHistory


CONTROLLER_ERRORS = {
    **REMOTE_ERRORS, **OTA_ERRORS,
    "invalid_client": "Сеанс истёк или отозван. Войдите через Sova ID.",
    "controller_not_found": "Контроллер больше недоступен.",
    "controller_busy": "Контроллер занят другим запросом. Повторите через несколько секунд.",
    "confirmation_required": "Подтвердите действие после получения актуального состояния.",
}
DAY_MS = 86_400_000
HISTORY_PAGE_SIZE = 256


def now_ms():
    return time.time_ns() // 1_000_000


class Session:
    def __init__(self):
        self.history = None
        self.history_error = None
        self.remote = None
        self.local = None
        self.target = None
        self.snapshot = None
        self.snapshot_cursor = 0
        self.staged = None

    def configure(self, args):
        local = str(IPv4Address(args["local"])) if args.get("local") else None
        server = args.get("server")
        if args.get("auto") and not local and not server:
            server = configured_server()
        remote = RemoteClient(server.strip(), keyring) if server else None
        if self.history is None:
            try:
                self.history = TemperatureHistory(Path(args["archive"]))
                self.history_error = None
            except (OSError, sqlite3.Error) as error:
                self.history_error = str(error)
        self.local = local if remote is None else None
        self.remote = remote
        self.select(None)
        return {"server": remote.base if remote else None, "local": self.local,
                "signed_in": bool(remote and remote.token), "history_error": self.history_error}

    def select(self, controller):
        self.target = controller
        self.snapshot = None
        self.snapshot_cursor = now_ms() - DAY_MS
        self.staged = None

    def client(self):
        if self.remote is None or not self.remote.token:
            raise ControllerError(401, "invalid_client")
        return self.remote

    def controller(self, args):
        controller = args.get("controller")
        if self.local is not None:
            if controller != self.local:
                raise ValueError("Локальный контроллер изменился.")
            return self.local
        self.client()
        if not isinstance(controller, str) or not controller.isascii() or not controller.isalnum():
            raise ValueError("Выберите контроллер.")
        if len(controller) > 64:
            raise ValueError("Неверный идентификатор контроллера.")
        return controller

    def poll(self, args):
        controller = self.controller(args)
        if controller != self.target:
            self.select(controller)
        snapshot, sensors = self.read_snapshot(controller)
        self.snapshot = snapshot
        changed = False
        if sensors is not None and self.history is not None:
            try:
                changed = self.history.record(sensors, snapshot["observed_ms"])
                self.history_error = None
            except sqlite3.Error as error:
                self.history_error = str(error)
        return {**snapshot, "archive_changed": changed, "history_error": self.history_error}

    def read_snapshot(self, controller):
        if self.remote:
            snapshot = self.client().call(f"controllers/{controller}/telemetry")
            if snapshot["id"] != controller or not isinstance(snapshot["online"], bool):
                raise ValueError("Получен ответ другого контроллера.")
        else:
            telemetry = fetch_telemetry(controller)
            snapshot = {"id": controller, "name": controller, "full_api": True,
                        "online": True, "observed_ms": now_ms(), "telemetry": telemetry}
        telemetry = snapshot.get("telemetry")
        sensors = None
        if telemetry is not None:
            sensors = satellite_rows(telemetry)
            if not isinstance(snapshot.get("observed_ms"), int):
                raise ValueError("В снимке отсутствует время.")
        return snapshot, sensors

    def current(self, args, refresh=False):
        controller = self.controller(args)
        if self.target != controller or self.snapshot is None:
            raise ControllerError(409, "controller_offline")
        if refresh:
            self.snapshot = None
            self.snapshot, _ = self.read_snapshot(controller)
        if not self.snapshot["online"]:
            raise ControllerError(409, "controller_offline")
        return controller, self.snapshot

    def request(self, controller, resource, payload=None):
        method = "GET" if payload is None else "PUT"
        if self.remote:
            client = self.client()
            if payload is None:
                # Второй открытый монитор может занять канал запроса ESP32.
                for pause in (0.15, 0.35):
                    try:
                        return client.controller_request(controller, resource, method)
                    except ControllerError as error:
                        if error.status != 409 or error.code != "controller_busy":
                            raise
                        time.sleep(pause)
            return client.controller_request(controller, resource, method, payload)
        return request_json(controller, resource, method, payload)

    def snapshot_page(self, controller, cursor):
        rows = self.client().call(f"controllers/{controller}/history?after_ms={cursor}")
        page = []
        for row in rows:
            stamp = row["observed_ms"]
            if not isinstance(stamp, int) or stamp <= cursor:
                raise ValueError("Неверное время серверного снимка.")
            page.append((stamp, satellite_rows(row["telemetry"])))
            cursor = stamp
        return page, cursor, len(rows) == HISTORY_PAGE_SIZE

    def history_page(self, args):
        if self.history is None:
            return {"changed": False, "more": False}
        controller, snapshot = self.current(args)
        resource = args["resource"]
        if resource == "snapshots":
            page, last_stamp, more = self.snapshot_page(controller, self.snapshot_cursor)
            changed = False
            for stamp, sensors in page:
                changed |= self.history.record(sensors, stamp)
            self.snapshot_cursor = last_stamp
            return {"changed": changed, "more": more}
        if not snapshot.get("full_api"):
            return {"changed": False, "more": False}
        fetch = {"history": fetch_sample_history, "events": fetch_event_history}[resource]
        cursor = self.history.controller_cursor(controller, resource)
        page, boot_ms = fetch(controller, cursor, request=lambda endpoint: self.request(controller, endpoint))
        changed = self.history.import_page(controller, cursor, page, boot_ms, resource)
        return {"changed": changed, "more": page["next"] < page["head"]}

    def heat(self, args, action):
        controller, snapshot = self.current(args, refresh=True)
        current = (snapshot.get("telemetry") or {}).get("heating") or {}
        full = snapshot.get("full_api") is True
        if not isinstance(current.get("enabled"), bool):
            raise ValueError("Нет актуального состояния автоматики.")
        if action == "heat_toggle":
            enabled = args["enabled"]
            if not isinstance(enabled, bool):
                raise ValueError("Неверное состояние автоматики.")
            if enabled and not current["enabled"] and not args.get("confirmed"):
                raise ControllerError(409, "confirmation_required")
            if not full:
                result = self.client().set_enabled(controller, enabled)
                return confirmed_pilot(result)
            settings = {key: current[key] for key in SETTINGS_FIELDS}
            settings["enabled"] = enabled
        else:
            if not full:
                raise ValueError("Расширенные настройки недоступны на этой прошивке.")
            fields = args["fields"]
            settings = {
                "enabled": args["enabled"],
                "setpoint_centi_c": temperature_input(fields["setpoint_centi_c"], 15, 35, "Уставка"),
                "hysteresis_centi_c": temperature_input(fields["hysteresis_centi_c"], 0, 1, "Гистерезис"),
            }
            if not isinstance(settings["enabled"], bool):
                raise ValueError("Неверное состояние автоматики.")
            for key, title, low, high in TIMING_FIELDS:
                if key in current:
                    settings[key] = seconds_input(fields[key], title, low, high)
            if settings.get("maximum_on_s") and settings["maximum_on_s"] < settings.get("minimum_on_s", 0):
                raise ValueError("Макс. время ВКЛ должно быть не меньше мин. времени ВКЛ.")
            if current.get("mode_selectable") and current.get("mode") in HEAT_MODES:
                mode = args["mode"]
                if mode not in HEAT_MODES or (mode != current["mode"] and (current["enabled"] or settings["enabled"])):
                    raise ValueError("Для смены режима сначала выключите автоматику.")
                settings["mode"] = mode
        if settings["enabled"] and not current["enabled"] and not args.get("confirmed"):
            raise ControllerError(409, "confirmation_required")
        result = self.request(controller, "heating", settings)
        if not isinstance(result, dict) or any(result.get(key) != value for key, value in settings.items()):
            raise ValueError("Контроллер вернул другие значения. Проверьте текущее состояние.")
        return result

    def regulation(self, args, action):
        controller, snapshot = self.current(args, refresh=action != "regulation")
        if action == "override":
            setpoint = None if args.get("clear") else temperature_input(args["text"], 15, 35, "Временная уставка")
            if not snapshot.get("full_api"):
                return confirmed_pilot(self.client().override(controller, setpoint))
            result = self.request(controller, "regulation/override", {"setpoint_centi_c": setpoint})
            ensure_values(result, {"override_centi_c": setpoint})
            return result
        if not snapshot.get("full_api"):
            raise ValueError("Регулятор недоступен на этой прошивке.")
        if action == "regulation":
            return self.request(controller, "regulation")
        if action == "regulation_save":
            fields = args["fields"]
            sensors = {node["node_id"]: node for node in snapshot["telemetry"]["satellites"]}
            primary = args.get("primary_node_id") or None
            if primary and not sensors.get(primary, {}).get("room"):
                raise ValueError("Главный датчик должен участвовать в регулировании.")
            if args["strategy"] not in STRATEGIES or not args.get("confirmed"):
                raise ControllerError(409, "confirmation_required")
            settings = {"pid": args["pid"], "strategy": args["strategy"], "primary_node_id": primary,
                        "schedule": args["schedule"]}
            for key, label, scale, low, high in FIELDS:
                try:
                    settings[key] = field_value(fields[key], scale, low, high)
                except ValueError:
                    raise ValueError(f"Проверьте поле «{label}».") from None
            if settings["day_start_min"] == settings["night_start_min"]:
                raise ValueError("Начало дня и ночи должно различаться.")
            result = self.request(controller, "regulation", settings)
            ensure_values(result, settings)
            return result
        node = args["node_id"]
        if node not in {sensor["node_id"] for sensor in snapshot["telemetry"]["satellites"]}:
            raise ValueError("Спутник больше не зарегистрирован.")
        name = args["name"].strip()
        if len(name.encode("utf-8")) > 48 or any(ord(char) < 32 or ord(char) == 127 for char in name):
            raise ValueError("Имя должно занимать до 48 байт UTF-8 без управляющих символов.")
        weight = seconds_input(args["weight"], "Вес", 0, 100)
        settings = {"node_id": node, "name": name, "weight": weight, "room": args["room"]}
        result = self.request(controller, "satellites", settings)
        saved = next((row for row in satellite_rows(result) if row["node_id"] == node), None)
        ensure_values(saved, {**settings, "name": name or node})
        return result

    def ota(self, args, action, progress):
        controller = self.controller(args)
        client = self.client()
        resource = f"controllers/{controller}/ota"
        status = client.call(resource)
        if action == "ota_status":
            return status
        _, snapshot = self.current(args, refresh=action == "ota_start")
        device = status.get("device") or {}
        if not snapshot.get("full_api") or not status.get("online") or not device.get("ready"):
            raise ValueError("Контроллер пока не готов к обновлению.")
        if (status.get("job") or {}).get("phase") in ACTIVE:
            raise ValueError("Уже выполняется обновление.")
        if action == "ota_prepare":
            self.staged = None
            path = Path(args["path"])
            image, manifest = load_image(path)
            elf_hash = image[ELF_HASH_OFFSET:ELF_HASH_OFFSET + 32].hex()
            if elf_hash == device.get("elf_sha256"):
                raise ValueError(OTA_ERRORS["ota_already_installed"])
            self.staged = (controller, image, manifest, elf_hash)
            return {"file": path.name, "size": manifest["size"], "sha256": manifest["sha256"]}
        if not args.get("confirmed") or not self.staged or controller != self.staged[0]:
            raise ControllerError(409, "confirmation_required")
        _, image, manifest, elf_hash = self.staged
        self.staged = None
        if elf_hash == device.get("elf_sha256"):
            raise ValueError(OTA_ERRORS["ota_already_installed"])
        return send_image(client, resource, image, manifest, lambda size: progress(size, len(image)))

    def run(self, action, args, progress):
        if action == "configure":
            return self.configure(args)
        if action == "poll":
            try:
                return self.poll(args)
            except (OSError, HTTPException, ValueError, TypeError, KeyError):
                self.snapshot = None
                raise
        if action == "sync":
            return self.history_page(args)
        if action == "day":
            controller = self.controller(args)
            cursor = args.get("cursor") or now_ms() - DAY_MS
            if not isinstance(cursor, int) or cursor < 0:
                raise ValueError("Неверное время серверного снимка.")
            page, cursor, more = self.snapshot_page(controller, cursor)
            rows = [(stamp, sensor["node_id"], sensor.get("name"), sensor["temperature_centi_c"],
                     sensor["humidity_centi_pct"]) for stamp, sensors in page for sensor in sensors]
            return {"rows": rows, "cursor": cursor, "more": more}
        if action == "login":
            if self.remote is None:
                raise ValueError("Сначала подключитесь к серверу SmartHeat.")
            self.remote.login((f"SmartHeat Rust · {platform.node()}")[:80])
            self.select(None)
            return self.remote.call("controllers")
        if action == "controllers":
            return self.client().call("controllers")
        if action == "claim":
            client = self.client()
            code = args["code"] if "code" in args else json.loads(Path(args["path"]).read_text(encoding="utf-8-sig"))["claim_code"]
            if not isinstance(code, str) or not code.strip():
                raise ValueError("Введите одноразовый код привязки.")
            client.call("controllers/claim", "POST", {"code": code.strip()})
            return client.call("controllers")
        if action == "clients":
            return self.client().call("clients")
        if action == "revoke":
            client = self.client()
            rows = client.call("clients")
            record = next((row for row in rows if row["id"] == args["id"]), None)
            if record is None:
                raise ValueError("Доступ этого клиента уже отозван.")
            client.revoke(record)
            if not client.token:
                self.select(None)
            return {"signed_in": bool(client.token), "clients": [row for row in rows if row["id"] != args["id"]]}
        if action in ("heat_save", "heat_toggle"):
            return self.heat(args, action)
        if action in ("regulation", "regulation_save", "sensor_save", "override"):
            return self.regulation(args, action)
        if action == "transitions":
            controller, _ = self.current(args)
            data = self.request(controller, "heating/transitions")
            cutoff = self.history.cutoff_ms() if self.history else None
            boot = now_ms() - data["uptime_ms"]
            rows = [{**entry, "occurred_ms": boot + entry["uptime_ms"]} for entry in reversed(data["transitions"])
                    if cutoff is None or boot + entry["uptime_ms"] >= cutoff]
            return {"rows": rows, "mode": HEAT_MODES.get(data["mode"], data["mode"])}
        if action in ("ota_status", "ota_prepare", "ota_start"):
            return self.ota(args, action, progress)
        if action == "export":
            start = parse_export_time(args["first"]) if args.get("range") else None
            end = parse_export_time(args["last"], end=True) if args.get("range") else None
            if start is not None and end < start:
                raise ValueError("Начало периода должно быть раньше окончания.")
            samples, events = export_history(args["archive"], args["path"], args["names"], HEAT_REASONS, start, end)
            return {"samples": samples, "events": events}
        raise ValueError("Неизвестный запрос монитора.")


def confirmed_pilot(result):
    if result.get("result") != "applied":
        raise ValueError("Контроллер не подтвердил команду. Проверьте состояние перед повтором.")
    return result


def ensure_values(result, expected):
    if not isinstance(result, dict) or any(result.get(key) != value for key, value in expected.items()):
        raise ValueError("Контроллер вернул другие значения. Проверьте текущее состояние.")


def reply(value):
    sys.stdout.buffer.write(json.dumps(value, ensure_ascii=False).encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


def main():
    session = Session()
    try:
        for line in sys.stdin.buffer:
            try:
                request = json.loads(line)
                data = session.run(request["action"], request["args"],
                                   lambda sent, total: reply({"progress": sent, "total": total}))
            except ControllerError as error:
                if error.status == 401 and session.remote and error.code == "invalid_client":
                    session.remote.token = None
                    session.select(None)
                reply({"error": CONTROLLER_ERRORS.get(error.code, str(error)), "code": error.code})
            except (OSError, ValueError, TypeError, KeyError, AttributeError, HTTPException, sqlite3.Error, keyring.errors.KeyringError) as error:
                reply({"error": str(error)})
            else:
                reply({"data": data})
    except BrokenPipeError:
        pass
    finally:
        if session.history is not None:
            session.history.close()


if __name__ == "__main__":
    main()
