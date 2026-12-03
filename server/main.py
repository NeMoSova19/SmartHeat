"""Сервер доступа к SmartHeat по HTTPS и исходящему WSS контроллера."""

import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
import json
import os
import secrets
import time
from typing import Literal
from uuid import uuid4

from fastapi import FastAPI, Header, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
import jwt
from pydantic import BaseModel, ConfigDict, Field

from .storage import Store, digest
from .ota import CHUNK_SIZE, INSTALLING, MAX_IMAGE, MIN_IMAGE, OTA_ERRORS, Updates


CLIENT_LIFETIME_MS = 30 * 86_400_000
LIVE_WINDOW_MS = 20_000
COMMAND_TIMEOUT_S = 5
ROUTE = "/api/v1"
READ_OPERATIONS = {"regulation": "get_regulation", "transitions": "get_transitions",
                   "history": "get_history", "events": "get_events"}
WRITE_OPERATIONS = {"heating": "set_heating", "regulation": "set_regulation",
                    "override": "set_override", "satellites": "set_satellite"}
DEVICE_RESULTS = {"applied", "clock_unavailable", "storage_failed", "settings_storage_failed", "maintenance",
                  "expired", "schedule_unavailable", "invalid_setpoint", "invalid_settings", "invalid_request",
                  "unsupported_operation", "disable_to_change_mode", "unconfigured", "unknown_satellite",
                  "response_failed", "invalid_json"} | OTA_ERRORS


def now_ms():
    return time.time_ns() // 1_000_000


def bearer(header, maximum=8192):
    if header and header.startswith("Bearer "):
        token = header[7:]
        if token and len(token) <= maximum and not any(char.isspace() for char in token):
            return token
    return None


class Identity:
    def __init__(self, issuer, audience, clients):
        if not issuer.startswith("https://") or not audience or not clients:
            raise ValueError("Требуются HTTPS issuer, audience и допустимые OAuth-клиенты")
        self.issuer = issuer.rstrip("/")
        self.audience = audience
        self.clients = clients
        self.keys = jwt.PyJWKClient(
            self.issuer + "/protocol/openid-connect/certs", timeout=4,
        )

    def owner(self, token):
        if not token:
            raise HTTPException(401, "identity_required")
        try:
            key = self.keys.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token, key.key, algorithms=["RS256"], issuer=self.issuer,
                audience=self.audience, options={"require": ["iss", "aud", "sub", "exp", "iat"]},
            )
        except jwt.PyJWKClientConnectionError as error:
            raise HTTPException(503, "identity_unavailable") from error
        except jwt.PyJWTError as error:
            raise HTTPException(401, "invalid_identity") from error
        if claims.get("typ") != "Bearer" or claims.get("azp") not in self.clients or not claims["sub"]:
            raise HTTPException(401, "invalid_identity")
        return json.dumps((self.issuer, claims["sub"]), separators=(",", ":"))


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class NewClient(StrictModel):
    name: str = Field(min_length=1, max_length=80)


class Claim(StrictModel):
    code: str = Field(min_length=16, max_length=128)


class Command(StrictModel):
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class Override(Command):
    setpoint_centi_c: int | None = Field(strict=True, ge=1500, le=3500)


class Enabled(Command):
    enabled: bool = Field(strict=True)


class ControllerWrite(Command):
    payload: dict[str, int | bool | str | None] = Field(max_length=16)


class ImageManifest(StrictModel):
    size: int = Field(strict=True, ge=MIN_IMAGE, le=MAX_IMAGE)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    signature: str = Field(pattern=r"^(?:[0-9a-f]{2}){8,72}$")


@dataclass
class Device:
    socket: WebSocket
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending_id: str | None = None
    pending: asyncio.Future | None = None
    full_api: bool = False


def create_app(store, identity):
    devices = {}
    updates = Updates()

    async def expire_updates():
        while True:
            updates.expire(now_ms())
            await asyncio.sleep(10)

    @asynccontextmanager
    async def lifespan(_app):
        expiry = asyncio.create_task(expire_updates())
        try:
            yield
        finally:
            expiry.cancel()
            with suppress(asyncio.CancelledError):
                await expiry

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.middleware("http")
    async def disable_caching(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    def client(header):
        token = bearer(header, 128)
        if not token:
            raise HTTPException(401, "client_required")
        current = now_ms()
        with store.open() as db:
            row = db.execute(
                "SELECT * FROM clients WHERE token_hash=? AND revoked_ms IS NULL AND expires_ms>?",
                (digest(token), current),
            ).fetchone()
            if row is None:
                raise HTTPException(401, "invalid_client")
            if current - row["seen_ms"] >= 60_000:
                db.execute("UPDATE clients SET seen_ms=? WHERE id=?", (current, row["id"]))
        return row

    def controller(controller_id, owner):
        with store.open() as db:
            row = db.execute(
                "SELECT * FROM controllers WHERE id=? AND owner=?", (controller_id, owner),
            ).fetchone()
        if row is None:
            raise HTTPException(404, "controller_not_found")
        return row

    def report(row):
        online = bool(
            row["id"] in devices and row["seen_ms"] is not None
            and now_ms() - row["seen_ms"] <= LIVE_WINDOW_MS
        )
        return {
            "id": row["id"], "name": row["name"], "online": online,
            "observed_ms": row["seen_ms"],
        }

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get(ROUTE + "/auth")
    def auth():
        return {"issuer": identity.issuer}

    @app.post(ROUTE + "/clients")
    def register_client(payload: NewClient, authorization: str | None = Header(None)):
        owner = identity.owner(bearer(authorization))
        current = now_ms()
        client_id, token = uuid4().hex, secrets.token_urlsafe(32)
        with store.open() as db:
            db.execute(
                "INSERT INTO clients VALUES (?, ?, ?, ?, ?, ?, NULL)",
                (client_id, owner, payload.name, digest(token), current + CLIENT_LIFETIME_MS, current),
            )
        return {"id": client_id, "token": token, "expires_ms": current + CLIENT_LIFETIME_MS}

    @app.get(ROUTE + "/clients")
    def list_clients(authorization: str | None = Header(None)):
        current = client(authorization)
        with store.open() as db:
            rows = db.execute(
                "SELECT id, name, seen_ms FROM clients WHERE owner=? AND revoked_ms IS NULL"
                " AND expires_ms>? ORDER BY seen_ms DESC, id",
                (current["owner"], now_ms()),
            ).fetchall()
        return [dict(row, current=row["id"] == current["id"]) for row in rows]

    @app.delete(ROUTE + "/clients/{client_id}", status_code=204)
    async def revoke_client(client_id: str, authorization: str | None = Header(None)):
        current = client(authorization)
        with store.open() as db:
            db.execute(
                "UPDATE clients SET revoked_ms=? WHERE owner=? AND id=? AND revoked_ms IS NULL",
                (now_ms(), current["owner"], client_id),
            )
        return Response(status_code=204)

    @app.post(ROUTE + "/controllers/claim")
    def claim_controller(payload: Claim, authorization: str | None = Header(None)):
        current = client(authorization)
        with store.open() as db:
            row = db.execute(
                "UPDATE controllers SET owner=?, claim_key=NULL WHERE claim_key=? AND owner IS NULL"
                " RETURNING id, name",
                (current["owner"], digest(payload.code)),
            ).fetchone()
        if row is None:
            raise HTTPException(404, "invalid_claim")
        return dict(row)

    @app.get(ROUTE + "/controllers")
    def list_controllers(authorization: str | None = Header(None)):
        current = client(authorization)
        with store.open() as db:
            rows = db.execute(
                "SELECT id, name, seen_ms FROM controllers WHERE owner=? ORDER BY name,id",
                (current["owner"],),
            ).fetchall()
        return [report(row) for row in rows]

    @app.get(ROUTE + "/controllers/{controller_id}/telemetry")
    def telemetry(controller_id: str, authorization: str | None = Header(None)):
        row = controller(controller_id, client(authorization)["owner"])
        snapshot = json.loads(row["snapshot"]) if row["snapshot"] else None
        full_api = bool(snapshot and snapshot.pop("full_api", False))
        return dict(report(row), telemetry=snapshot, full_api=full_api)

    @app.get(ROUTE + "/controllers/{controller_id}/history")
    def history(controller_id: str, after_ms: int = 0, authorization: str | None = Header(None)):
        controller(controller_id, client(authorization)["owner"])
        with store.open() as db:
            rows = db.execute(
                "SELECT observed_ms, telemetry FROM samples WHERE controller_id=? AND observed_ms>?"
                " ORDER BY observed_ms LIMIT 256",
                (controller_id, after_ms),
            ).fetchall()
        return [
            {"observed_ms": row["observed_ms"], "telemetry": json.loads(row["telemetry"])}
            for row in rows
        ]

    async def exchange(controller_id, request_id, message, authorization, *, full_api=False):
        current = client(authorization)
        row = controller(controller_id, current["owner"])
        device = devices.get(controller_id)
        if device is None or not report(row)["online"]:
            raise HTTPException(503, "controller_offline")
        if full_api and not device.full_api:
            raise HTTPException(409, "firmware_upgrade_required")
        if device.lock.locked():
            raise HTTPException(409, "controller_busy")
        async with device.lock:
            if request_id is not None:
                with store.open() as db:
                    stored = db.execute(
                        "INSERT OR IGNORE INTO commands VALUES (?, ?, ?, ?, 'pending')",
                        (current["id"], request_id, controller_id, now_ms()),
                    )
                    if not stored.rowcount:
                        raise HTTPException(409, "duplicate_request")
            device.pending_id = uuid4().hex
            device.pending = asyncio.get_running_loop().create_future()
            outcome, data = "unknown", None
            try:
                await asyncio.wait_for(device.socket.send_json({
                    **message, "id": device.pending_id,
                    "expires_utc_ms": now_ms() + COMMAND_TIMEOUT_S * 1000,
                }), timeout=1)
                outcome, data = await asyncio.wait_for(device.pending, timeout=COMMAND_TIMEOUT_S)
            except (TimeoutError, RuntimeError, OSError, WebSocketDisconnect):
                pass
            finally:
                device.pending.cancel()
                device.pending = None
                device.pending_id = None
                if request_id is not None:
                    with store.open() as db:
                        db.execute(
                            "UPDATE commands SET outcome=? WHERE client_id=? AND request_id=?",
                            (outcome, current["id"], request_id),
                        )
        if outcome != "applied":
            status = 504 if outcome in ("unknown", "response_failed") else 409
            raise HTTPException(status, outcome)
        if full_api:
            if not isinstance(data, dict):
                raise HTTPException(504, "response_failed")
            return data
        return {"request_id": request_id, "result": outcome}

    @app.put(ROUTE + "/controllers/{controller_id}/override")
    async def override(controller_id: str, payload: Override, authorization: str | None = Header(None)):
        return await exchange(controller_id, payload.request_id, {
            "type": "set_temporary_setpoint", "setpoint_centi_c": payload.setpoint_centi_c,
        }, authorization)

    @app.put(ROUTE + "/controllers/{controller_id}/enabled")
    async def enabled(controller_id: str, payload: Enabled, authorization: str | None = Header(None)):
        return await exchange(controller_id, payload.request_id, {
            "type": "set_control_enabled", "enabled": payload.enabled,
        }, authorization)

    @app.get(ROUTE + "/controllers/{controller_id}/full/{resource}")
    async def read_controller(controller_id: str, resource: Literal["regulation", "transitions", "history", "events"],
                              cursor: int = Query(0, alias="from", ge=0, le=9_007_199_254_740_991),
                              authorization: str | None = Header(None)):
        return await exchange(controller_id, None, {
            "type": "controller_request", "operation": READ_OPERATIONS[resource], "cursor": cursor,
        }, authorization, full_api=True)

    @app.put(ROUTE + "/controllers/{controller_id}/full/{resource}")
    async def write_controller(controller_id: str, resource: Literal["heating", "regulation", "override", "satellites"],
                               payload: ControllerWrite, authorization: str | None = Header(None)):
        body = json.dumps(payload.payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(body) > 512 or b"\\u0000" in body:
            raise HTTPException(422, "invalid_settings")
        return await exchange(controller_id, payload.request_id, {
            "type": "controller_request", "operation": WRITE_OPERATIONS[resource], "cursor": 0,
            "payload": payload.payload,
        }, authorization, full_api=True)

    def ota_view(row):
        snapshot = json.loads(row["snapshot"]) if row["snapshot"] else {}
        return snapshot.get("ota")

    def available_for_update(row):
        if not report(row)["online"]:
            raise HTTPException(503, "controller_offline")
        metadata = ota_view(row)
        if not isinstance(metadata, dict):
            raise HTTPException(409, "ota_firmware_required")
        if metadata.get("ready") is not True:
            raise HTTPException(409, "ota_busy")
        return metadata

    def owned_job(controller_id, job_id, authorization):
        current = client(authorization)
        row = controller(controller_id, current["owner"])
        updates.expire(now_ms())
        job = updates.active.get(controller_id)
        if job is None or job.id != job_id or job.client_id != current["id"]:
            raise HTTPException(404, "ota_job_not_found")
        return row, job

    @app.get(ROUTE + "/controllers/{controller_id}/ota")
    async def ota_status(controller_id: str, authorization: str | None = Header(None)):
        row = controller(controller_id, client(authorization)["owner"])
        updates.expire(now_ms())
        job = updates.active.get(controller_id)
        return {"online": report(row)["online"], "device": ota_view(row), "job": job.report() if job else None}

    @app.post(ROUTE + "/controllers/{controller_id}/ota", status_code=201)
    async def create_ota(controller_id: str, payload: ImageManifest, authorization: str | None = Header(None)):
        current = client(authorization)
        row = controller(controller_id, current["owner"])
        available_for_update(row)
        return updates.create(controller_id, current["id"], payload.size, payload.sha256,
                              payload.signature, now_ms()).report()

    @app.put(ROUTE + "/controllers/{controller_id}/ota/{job_id}/image")
    async def append_ota(controller_id: str, job_id: str, request: Request,
                         offset: int = Query(ge=0, le=MAX_IMAGE), authorization: str | None = Header(None)):
        _, job = owned_job(controller_id, job_id, authorization)
        data = bytearray()
        async for part in request.stream():
            if len(data) + len(part) > CHUNK_SIZE:
                raise HTTPException(413, "ota_chunk_too_large")
            data.extend(part)
        if not data:
            raise HTTPException(422, "ota_empty_chunk")
        _, job = owned_job(controller_id, job_id, authorization)
        job.append(offset, data)
        return job.report()

    @app.delete(ROUTE + "/controllers/{controller_id}/ota/{job_id}", status_code=204)
    async def cancel_ota(controller_id: str, job_id: str, authorization: str | None = Header(None)):
        _, job = owned_job(controller_id, job_id, authorization)
        if job.phase != "staging":
            raise HTTPException(409, "ota_not_staging")
        del updates.active[controller_id]
        return Response(status_code=204)

    @app.post(ROUTE + "/controllers/{controller_id}/ota/{job_id}/start", status_code=202)
    async def start_ota(controller_id: str, job_id: str, authorization: str | None = Header(None)):
        row, job = owned_job(controller_id, job_id, authorization)
        if job.phase != "staging":
            return job.report()
        metadata = available_for_update(row)
        job.prepare(metadata.get("elf_sha256"), now_ms())
        try:
            await exchange(controller_id, job.id, {
                "type": "start_ota", "job_id": job.id, "size": job.size, "sha256": job.sha256,
                "signature": job.signature,
            }, authorization)
        except HTTPException as error:
            if error.detail == "controller_busy":
                job.phase = "staging"
                raise
            if error.status_code != 504:
                job.finish("failed", now_ms(), error.detail)
        return job.report()

    @app.get(ROUTE + "/ota/images/{job_id}")
    async def download_ota(job_id: str, authorization: str | None = Header(None)):
        token = bearer(authorization, 128)
        if not token:
            raise HTTPException(401, "device_required")
        with store.open() as db:
            row = db.execute("SELECT id FROM controllers WHERE device_key=?", (digest(token),)).fetchone()
        if row is None:
            raise HTTPException(401, "invalid_device")
        updates.expire(now_ms())
        job = updates.active.get(row["id"])
        if job is None or job.id != job_id or job.phase not in INSTALLING or not job.image:
            raise HTTPException(404, "ota_image_not_found")
        image = bytes(job.image)
        job.image.clear()
        job.phase = "downloading"
        return Response(image, media_type="application/octet-stream", headers={"X-Accel-Buffering": "no"})

    @app.websocket("/ws/device")
    async def device_socket(socket: WebSocket):
        token = bearer(socket.headers.get("authorization"), 128)
        if not token:
            await socket.close(code=1008)
            return
        with store.open() as db:
            row = db.execute(
                "SELECT id FROM controllers WHERE device_key=?", (digest(token),),
            ).fetchone()
        if row is None or row["id"] in devices:
            await socket.close(code=1008)
            return
        controller_id = row["id"]
        device = devices[controller_id] = Device(socket)
        try:
            await socket.accept()
            while True:
                text = await asyncio.wait_for(socket.receive_text(), timeout=LIVE_WINDOW_MS / 1000)
                if len(text.encode("utf-8")) > 32_768:
                    await socket.close(code=1009)
                    return
                message = json.loads(text)
                if not isinstance(message, dict):
                    raise ValueError("invalid device message")
                if message.get("type") == "telemetry":
                    snapshot = message.get("data")
                    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("satellites"), list):
                        raise ValueError("invalid telemetry")
                    device.full_api = message.get("full_api") is True
                    if device.full_api:
                        snapshot["full_api"] = True
                    store.save_snapshot(controller_id, now_ms(), snapshot)
                    job = updates.active.get(controller_id)
                    if job:
                        job.observe(snapshot.get("ota"), now_ms())
                elif (message.get("type") == "result" and device.pending is not None
                      and not device.pending.done() and message.get("id") == device.pending_id):
                    result = message.get("result")
                    if isinstance(result, str) and result in DEVICE_RESULTS:
                        device.pending.set_result((result, message.get("data")))
        except WebSocketDisconnect:
            pass
        except (ValueError, TimeoutError, KeyError):
            await socket.close(code=1008)
        finally:
            del devices[controller_id]
            if device.pending is not None and not device.pending.done():
                device.pending.set_result(("unknown", None))

    return app


def app_from_env():
    identity = Identity(
        os.environ["SMARTHEAT_OIDC_ISSUER"], os.environ.get("SMARTHEAT_OIDC_AUDIENCE", "smartheat-api"),
        frozenset(filter(None, os.environ.get("SMARTHEAT_OIDC_CLIENTS", "smartheat-desktop").split(","))),
    )
    return create_app(Store(os.environ["SMARTHEAT_DB"]), identity)
