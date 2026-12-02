"""Консольный монитор локальной телеметрии SmartHeat."""

import argparse
from datetime import datetime
from http.client import HTTPConnection, HTTPException
from ipaddress import IPv4Address
import json
import sys
import time


STATUSES = {
    "waiting": "ожидание",
    "fresh": "актуально",
    "stale": "устарело",
    "sensor_error": "ошибка датчика",
}
RELAY_EVENT_CODES = ("RELAY_ON", "RELAY_OFF")


class ControllerError(ValueError):
    def __init__(self, status, code=None):
        super().__init__(f"HTTP {status}" + (f" ({code})" if code else ""))
        self.status = status
        self.code = code


def request_json(controller, resource, method="GET", payload=None):
    connection = HTTPConnection(controller, timeout=3)
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    try:
        connection.request(method, f"/api/v1/{resource}",
                           body=json.dumps(payload) if payload is not None else None,
                           headers=headers)
        with connection.getresponse() as response:
            if response.status != 200:
                code = None
                if response.headers.get_content_type() == "application/json":
                    try:
                        code = json.load(response).get("error")
                    except (ValueError, AttributeError):
                        pass
                raise ControllerError(response.status, code)
            return json.load(response)
    finally:
        connection.close()


def fetch_telemetry(controller):
    return request_json(str(controller), "telemetry")


def save_heating(controller, settings):
    return request_json(str(controller), "heating", "PUT", settings)


def fetch_heat_transitions(controller):
    return request_json(str(controller), "heating/transitions")


def fetch_sample_history(controller, cursor, *, request=None):
    return fetch_history_page(controller, cursor, "history", lambda row: row["temperature_centi_c"] is not None,
                              request=request)


def fetch_event_history(controller, cursor, *, request=None):
    return fetch_history_page(controller, cursor, "events", lambda row: row["code"] in RELAY_EVENT_CODES,
                              request=request)


def fetch_history_page(controller, cursor, resource, needs_time, *, request=None):
    if request is None:
        def request(endpoint):
            return request_json(str(controller), endpoint)
    position = cursor[1] if cursor is not None else 0
    page = request(f"{resource}?from={position}")
    if cursor is not None and page["boot_id"] != cursor[0] and position > page["oldest"]:
        page = request(f"{resource}?from=0")

    boot_ms = None
    if any(row["utc_s"] is None and needs_time(row) for row in page["records"]):
        reference = next((row for row in page["records"] if row["utc_s"] is not None), None)
        if reference is not None:
            boot_ms = (reference["utc_s"] - reference["uptime_s"]) * 1000
        else:
            uptime_ms = request("heating/transitions")["uptime_ms"]
            boot_ms = time.time_ns() // 1_000_000 - uptime_ms
            # Ответ с монотонным временем мог прийти уже после перезапуска ESP32.
            current = request(f"{resource}?from={page['next']}")
            if current["boot_id"] != page["boot_id"]:
                raise ValueError("controller restarted during history import")
    return page, boot_ms


def fetch(controller):
    return fetch_telemetry(controller)["satellites"]


def display(satellites):
    print(f"\n{datetime.now():%H:%M:%S}")
    if not satellites:
        print("У контроллера нет зарегистрированных спутников.", flush=True)
        return
    print(f"{'ID спутника':17}  {'Темп., °C':>9}  {'Влажн., %':>9}  {'Возраст, с':>10}  Состояние")
    for sensor in satellites:
        temperature = sensor["temperature_centi_c"]
        humidity = sensor["humidity_centi_pct"]
        age = sensor["age_ms"]
        temperature = "-" if temperature is None else f"{temperature / 100:.2f}"
        humidity = "-" if humidity is None else f"{humidity / 100:.2f}"
        age = "-" if age is None else f"{age / 1000:.1f}"
        status = STATUSES[sensor["status"]]
        print(f"{sensor.get('name', sensor['node_id']):17}  {temperature:>9}  {humidity:>9}  {age:>10}  {status}")
    sys.stdout.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("controller", type=IPv4Address, help="IPv4-адрес ESP32-S3 в домашней сети")
    parser.add_argument("--once", action="store_true", help="показать один снимок и завершиться")
    args = parser.parse_args()

    previous = None
    last_error = None
    try:
        while True:
            try:
                satellites = fetch(args.controller)
                current = [
                    (s["node_id"], s["sequence"], s["status"],
                     s["temperature_centi_c"], s["humidity_centi_pct"])
                    for s in satellites
                ]
                if current != previous:
                    display(satellites)
                previous = current
                last_error = None
            except (OSError, HTTPException, ValueError, KeyError, TypeError) as error:
                message = f"Нет данных от {args.controller}: {error}"
                if message != last_error:
                    print(message, file=sys.stderr, flush=True)
                previous = None
                last_error = message
                if args.once:
                    return 1
            else:
                if args.once:
                    return 0
            time.sleep(1)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
