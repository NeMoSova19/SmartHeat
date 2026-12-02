"""Регистрирует контроллер и сохраняет локальный файл первичной настройки."""

import argparse
import json
import os
from pathlib import Path
import secrets
from urllib.parse import urlsplit
from uuid import uuid4

from .storage import Store, digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--url", required=True, help="Публичный WSS-адрес /ws/device")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    address = urlsplit(args.url)
    if (address.scheme != "wss" or not address.hostname or address.username is not None
            or address.query or address.fragment or not address.path.endswith("/ws/device")):
        parser.error("Нужен корректный WSS-адрес контроллера")

    device_key, code = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
    configuration = {"remote_url": args.url, "remote_key": device_key, "claim_code": code}
    store = Store(args.db)
    descriptor = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            with store.open() as db:
                db.execute(
                    "INSERT INTO controllers (id,name,device_key,claim_key) VALUES (?,?,?,?)",
                    (uuid4().hex, args.name, digest(device_key), digest(code)),
                )
                json.dump(configuration, file, ensure_ascii=False, indent=2)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
    except BaseException:
        args.output.unlink(missing_ok=True)
        raise
    print("Контроллер зарегистрирован. Конфигурация сохранена в закрытый файл.")


if __name__ == "__main__":
    main()
