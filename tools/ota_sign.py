"""Подписывает app-образ для настроенного удалённого контроллера."""

import argparse
import hashlib
import json
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec


def signed_message(url, key, digest):
    return b"SmartHeat OTA v1\0" + url.encode("ascii") + b"\0" + key.encode("ascii") + b"\0" + digest


def sign_image(image, config, key_path):
    configuration = json.loads(config.read_text(encoding="utf-8-sig"))
    url, key = configuration.get("remote_url"), configuration.get("remote_key")
    if not url or not key:
        return
    with image.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").digest()
    private_key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    signature = private_key.sign(signed_message(url, key, digest), ec.ECDSA(hashes.SHA256()))
    image.with_suffix(image.suffix + ".sig").write_text(signature.hex() + "\n", encoding="ascii")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    parser.add_argument("config", type=Path)
    parser.add_argument("key", type=Path)
    args = parser.parse_args()
    sign_image(args.image, args.config, args.key)
