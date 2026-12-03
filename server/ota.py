"""Временная передача подписанного app-образа одному контроллеру."""

from dataclasses import dataclass, field
from hashlib import sha256
from uuid import uuid4

from fastapi import HTTPException


MAX_IMAGE = 6 * 1024 * 1024
CHUNK_SIZE = 128 * 1024
ELF_OFFSET = 24 + 8 + 144
MIN_IMAGE = 24 + 8 + 256
UPLOAD_MS = 5 * 60_000
INSTALL_MS = 5 * 60_000
RETAIN_MS = 15 * 60_000
INSTALLING = {"starting", "downloading", "installing", "restarting"}
OTA_ERRORS = {"ota_busy", "ota_unavailable", "ota_invalid_signature", "ota_invalid_image", "ota_download_failed",
              "ota_write_failed", "ota_hash_mismatch"}


@dataclass
class Update:
    controller_id: str
    client_id: str
    size: int
    sha256: str
    signature: str
    deadline: int
    id: str = field(default_factory=lambda: uuid4().hex)
    image: bytearray = field(default_factory=bytearray)
    phase: str = "staging"
    elf: str | None = None
    error: str | None = None

    def report(self):
        return {"id": self.id, "phase": self.phase, "size": self.size,
                "uploaded": len(self.image) if self.phase == "staging" else self.size, "error": self.error}

    def append(self, offset, data):
        if self.phase != "staging":
            raise HTTPException(409, "ota_not_staging")
        end = offset + len(data)
        if end > self.size or offset > len(self.image):
            raise HTTPException(409, "ota_wrong_offset")
        if offset != len(self.image):
            if end > len(self.image) or self.image[offset:end] != data:
                raise HTTPException(409, "ota_wrong_offset")
        else:
            self.image.extend(data)

    def prepare(self, current_elf, now):
        if len(self.image) != self.size:
            raise HTTPException(409, "ota_incomplete_image")
        if self.image[0] != 0xE9 or sha256(self.image).hexdigest() != self.sha256:
            raise HTTPException(422, "ota_invalid_image")
        self.elf = self.image[ELF_OFFSET:ELF_OFFSET + 32].hex()
        if self.elf == current_elf:
            raise HTTPException(409, "ota_already_installed")
        self.phase, self.deadline = "starting", now + INSTALL_MS

    def finish(self, phase, now, error=None):
        self.phase, self.error, self.deadline = phase, error, now + RETAIN_MS
        self.image.clear()

    def observe(self, status, now):
        if self.phase not in INSTALLING or not isinstance(status, dict):
            return
        if self.elf == status.get("elf_sha256"):
            if status.get("pending_verify") is False:
                self.finish("installed", now)
            else:
                self.phase = "restarting"
        elif status.get("job_id") == self.id:
            phase = status.get("phase")
            if phase in ("downloading", "installing", "restarting"):
                self.phase = phase
            elif isinstance(phase, str) and phase in OTA_ERRORS:
                self.finish("failed", now, phase)


class Updates:
    def __init__(self):
        self.active = {}

    def expire(self, now):
        for controller, job in list(self.active.items()):
            if now < job.deadline:
                continue
            if job.phase in INSTALLING:
                job.finish("unconfirmed", now, "ota_no_boot_confirmation")
            elif job.phase == "staging":
                job.finish("expired", now, "ota_upload_expired")
            else:
                del self.active[controller]

    def create(self, controller, client, size, digest, signature, now):
        self.expire(now)
        existing = self.active.get(controller)
        if existing and existing.phase in INSTALLING | {"staging"}:
            raise HTTPException(409, "ota_busy")
        if sum(job.phase in INSTALLING | {"staging"} for job in self.active.values()) >= 4:
            raise HTTPException(503, "ota_capacity")
        job = Update(controller, client, size, digest, signature, now + UPLOAD_MS)
        self.active[controller] = job
        return job
