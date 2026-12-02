"""Обновление контроллера SmartHeat по локальному HTTPS."""

import argparse
import hashlib
from http.client import HTTPConnection, HTTPException
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import ssl
import time


OTA_PATH = "/api/v1/ota"
OTA_HOSTNAME = "smartheat-ota.local"
# Заголовок ESP32 + заголовок первого сегмента + смещение поля в esp_app_desc_t.
ELF_HASH_OFFSET = 24 + 8 + 144


class OtaConnection(HTTPConnection):
    def __init__(self, address, context, timeout):
        super().__init__(str(address), 8443, timeout=timeout)
        self.context = context

    def connect(self):
        super().connect()
        self.sock = self.context.wrap_socket(self.sock, server_hostname=OTA_HOSTNAME)


class Controller:
    def __init__(self, address, credentials):
        self.address = address
        self.token = (credentials / "ota-token.txt").read_text(encoding="ascii").strip()
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.context.load_verify_locations(cafile=str(credentials / "ota-cert.pem"))

    def request(self, method, path=OTA_PATH, body=None, headers=None, timeout=5):
        connection = OtaConnection(self.address, self.context, timeout)
        try:
            connection.request(method, path, body=body,
                               headers={"Authorization": f"Bearer {self.token}", **(headers or {})})
            with connection.getresponse() as response:
                data = json.load(response)
                if response.status >= 300:
                    raise ValueError(f"HTTP {response.status}: {data.get('error', 'unexpected_response')}")
                return data
        finally:
            connection.close()

    def wait_for_boot(self, expected_slot):
        deadline = time.monotonic() + 75
        last_seen = None
        while time.monotonic() < deadline:
            time.sleep(2)
            try:
                data = self.request("GET", timeout=3)
            except (OSError, HTTPException):
                continue
            if data["pending_verify"]:
                continue
            last_seen = data
            if data["slot"] == expected_slot:
                return data
        if last_seen is not None:
            raise ValueError(f"Ожидался {expected_slot}. Контроллер работает из {last_seen['slot']}.")
        raise ValueError("Состояние после перезапуска не удалось подтвердить.")


def update(controller, path, status, target):
    with path.open("rb") as image:
        size = os.fstat(image.fileno()).st_size
        if not ELF_HASH_OFFSET + 32 <= size <= 6 * 1024 * 1024:
            raise ValueError("Выберите app-образ SmartHeat размером до 6 МиБ.")
        image.seek(ELF_HASH_OFFSET)
        elf_sha = image.read(32).hex()
        image.seek(0)
        digest = hashlib.file_digest(image, "sha256").hexdigest()
        image.seek(0)
        if status["elf_sha256"] == elf_sha:
            raise ValueError("Этот образ уже запущен. Для проверки OTA соберите отличающийся образ.")
        controller.request("PUT", body=image, headers={
            "Content-Type": "application/octet-stream",
            "Content-Length": str(size),
            "X-Firmware-SHA256": digest,
        }, timeout=125)
    result = controller.wait_for_boot(target)
    if result["elf_sha256"] != elf_sha:
        raise ValueError("Запущенный образ отличается от переданного.")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("address", type=IPv4Address)
    parser.add_argument("--credentials", type=Path,
                        default=Path(os.environ.get("LOCALAPPDATA", Path.home())) / "SmartHeat" / "ota")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("status")
    upload = actions.add_parser("upload")
    upload.add_argument("image", type=Path)
    actions.add_parser("rollback")
    args = parser.parse_args()
    try:
        controller = Controller(args.address, args.credentials)
        status = controller.request("GET")
        if args.action != "status":
            if status["pending_verify"]:
                raise ValueError("Дождитесь завершения самопроверки.")
            target = {"ota_0": "ota_1", "ota_1": "ota_0"}[status["slot"]]
            if args.action == "upload":
                status = update(controller, args.image, status, target)
            else:
                if not status["rollback_available"]:
                    raise ValueError("Предыдущего пригодного образа нет.")
                controller.request("POST", f"{OTA_PATH}/rollback")
                status = controller.wait_for_boot(target)
        print(json.dumps(status, ensure_ascii=False, indent=2))
    except (HTTPException, OSError, ValueError, KeyError) as error:
        parser.exit(1, f"OTA: {error}\n")


if __name__ == "__main__":
    main()
