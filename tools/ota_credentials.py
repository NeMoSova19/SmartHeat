"""Создаёт локальные учётные данные контроллера для HTTPS OTA."""

import argparse
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import secrets

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def provision(directory):
    directory.mkdir(parents=True, exist_ok=True)
    cert, key, token = (directory / name for name in ("ota-cert.pem", "ota-key.pem", "ota-token.txt"))
    if all(path.is_file() for path in (cert, key, token)):
        return
    if any(path.exists() for path in (cert, key, token)):
        raise ValueError("Набор учётных данных OTA неполный. Восстановите его из резервной копии.")
    private_key = ec.generate_private_key(ec.SECP256R1())
    host = "smartheat-ota.local"
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(private_key, hashes.SHA256())
    )
    for path, data in (
        (key, private_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption())),
        (cert, certificate.public_bytes(serialization.Encoding.PEM)),
        (token, secrets.token_hex(32).encode("ascii")),
    ):
        with path.open("xb") as output:
            output.write(data)


def provision_signing_key(directory):
    private = directory / "ota-signing-key.pem"
    public = directory / "ota-signing-public.pem"
    if private.is_file():
        key = serialization.load_pem_private_key(private.read_bytes(), password=None)
    elif public.exists():
        raise ValueError("Восстановите закрытый ключ подписи OTA из резервной копии.")
    else:
        key = ec.generate_private_key(ec.SECP256R1())
        descriptor = os.open(private, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            output.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    pem = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    if public.exists() and public.read_bytes() != pem:
        raise ValueError("Ключи подписи OTA не совпадают.")
    if not public.exists():
        public.write_bytes(pem)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    directory = parser.parse_args().directory
    provision(directory)
    provision_signing_key(directory)
