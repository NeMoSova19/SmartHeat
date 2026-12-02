"""Хранилище контроллеров, клиентских привязок и наблюдений SmartHeat."""

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS controllers (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, device_key TEXT UNIQUE NOT NULL,
    claim_key TEXT UNIQUE, owner TEXT, seen_ms INTEGER, snapshot TEXT
);
CREATE TABLE IF NOT EXISTS clients (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL,
    token_hash TEXT UNIQUE NOT NULL, expires_ms INTEGER NOT NULL,
    seen_ms INTEGER NOT NULL, revoked_ms INTEGER
);
CREATE TABLE IF NOT EXISTS samples (
    controller_id TEXT NOT NULL REFERENCES controllers(id),
    observed_ms INTEGER NOT NULL, telemetry TEXT NOT NULL,
    PRIMARY KEY (controller_id, observed_ms)
);
CREATE TABLE IF NOT EXISTS commands (
    client_id TEXT NOT NULL REFERENCES clients(id), request_id TEXT NOT NULL,
    controller_id TEXT NOT NULL REFERENCES controllers(id), created_ms INTEGER NOT NULL,
    outcome TEXT NOT NULL, PRIMARY KEY (client_id, request_id)
);
"""


def digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class Store:
    def __init__(self, path):
        self.path = Path(path)
        with self.open() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def open(self):
        db = sqlite3.connect(self.path, timeout=2)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            with db:
                yield db
        finally:
            db.close()

    def save_snapshot(self, controller, observed_ms, snapshot):
        payload = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        with self.open() as db:
            db.execute(
                "UPDATE controllers SET seen_ms=?, snapshot=? WHERE id=?",
                (observed_ms, payload, controller),
            )
            previous = db.execute(
                "SELECT max(observed_ms) FROM samples WHERE controller_id=?", (controller,),
            ).fetchone()[0]
            if previous is None or observed_ms >= previous + 30_000:
                db.execute("INSERT INTO samples VALUES (?, ?, ?)", (controller, observed_ms, payload))
                db.execute(
                    "DELETE FROM samples WHERE controller_id=? AND observed_ms < ?",
                    (controller, observed_ms - 30 * 86_400_000),
                )
