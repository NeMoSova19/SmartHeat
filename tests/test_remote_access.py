import json
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
import jwt

from server.main import Identity, create_app
from server.ota import CHUNK_SIZE, ELF_OFFSET, MIN_IMAGE
from server.storage import Store, digest


class RemoteAccessTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name) / "smartheat.sqlite3")
        self.identity = Identity("https://identity.example", "smartheat-api", {"smartheat-desktop"})
        self.addCleanup(patch.stopall)
        patch.object(self.identity.keys, "get_signing_key_from_jwt",
                     return_value=SimpleNamespace(key=self.key.public_key())).start()
        self.api = self.enterContext(TestClient(create_app(self.store, self.identity)))
        self.device_id = uuid4().hex
        self.device_key = "virtual-device-key"
        self.claim_code = "one-time-virtual-controller-code"
        with self.store.open() as db:
            db.execute("INSERT INTO controllers (id,name,device_key,claim_key) VALUES (?,?,?,?)",
                       (self.device_id, "Staging ESP32", digest(self.device_key), digest(self.claim_code)))

    def oidc(self, subject, **changes):
        now = int(time.time())
        claims = {
            "azp": "smartheat-desktop", "aud": "smartheat-api", "typ": "Bearer", "sub": subject,
            "iss": self.identity.issuer, "iat": now, "exp": now + 300,
        }
        claims.update(changes)
        return jwt.encode(claims, self.key, algorithm="RS256")

    def login(self, subject, name):
        response = self.api.post("/api/v1/clients", json={"name": name},
                                 headers={"Authorization": f"Bearer {self.oidc(subject)}"})
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        return data["id"], {"Authorization": f"Bearer {data['token']}"}

    def claim(self, headers):
        return self.api.post("/api/v1/controllers/claim", headers=headers, json={"code": self.claim_code})

    def test_untrusted_or_unrelated_tokens(self):
        self.assertEqual(self.api.get("/api/v1/controllers").status_code, 401)
        for claims in ({"aud": "other"}, {"azp": "unrelated"}, {"typ": "ID"},
                       {"exp": 0}, {"iss": "https://unrelated.example"}):
            token = self.oidc("owner", **claims)
            response = self.api.post("/api/v1/clients", json={"name": "PC"},
                                     headers={"Authorization": f"Bearer {token}"})
            self.assertEqual(response.status_code, 401, response.text)

    def test_link_once_and_revoke_one_client(self):
        _, main = self.login("owner", "PC")
        second_id, second = self.login("owner", "Laptop")
        _, unrelated = self.login("unrelated", "Other PC")
        self.assertEqual(self.api.get("/api/v1/controllers", headers=main).json(), [])
        self.assertEqual(self.claim(main).json()["id"], self.device_id)
        self.assertEqual(self.claim(unrelated).status_code, 404)
        path = f"/api/v1/controllers/{self.device_id}/telemetry"
        self.assertEqual(self.api.get(path, headers=unrelated).status_code, 404)
        self.assertEqual(self.api.get(path, headers=second).status_code, 200)
        reply = self.api.delete(f"/api/v1/clients/{second_id}", headers=unrelated)
        self.assertEqual(reply.status_code, 204)
        self.assertEqual(self.api.get(path, headers=second).status_code, 200)
        self.assertEqual(self.api.delete(f"/api/v1/clients/{second_id}", headers=main).status_code, 204)
        self.assertEqual(self.api.get(path, headers=second).status_code, 401)
        self.assertEqual(self.api.get(path, headers=main).status_code, 200)

    def test_device_telemetry_command_confirmation_and_disconnect(self):
        _, credentials = self.login("owner", "PC")
        self.assertEqual(self.claim(credentials).status_code, 200)
        path = f"/api/v1/controllers/{self.device_id}"
        command = {"request_id": uuid4().hex, "setpoint_centi_c": 2230}
        self.assertEqual(self.api.put(path + "/override", json=command, headers=credentials).status_code, 503)

        with self.api.websocket_connect("/ws/device", headers={"Authorization": f"Bearer {self.device_key}"}) as ws:
            ws.send_json({"type": "telemetry", "data": {"satellites": [{"temperature_centi_c": 2100}]}})
            deadline = time.monotonic() + 2
            while not self.api.get(path + "/telemetry", headers=credentials).json()["online"]:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)
            history = self.api.get(path + "/history", headers=credentials).json()
            self.assertEqual(history[0]["telemetry"]["satellites"][0]["temperature_centi_c"], 2100)

            responses = []
            action = Thread(target=lambda: responses.append(
                self.api.put(path + "/override", json=command, headers=credentials)))
            action.start()
            incoming = json.loads(ws.receive_text())
            self.assertGreater(incoming["expires_utc_ms"], int(time.time() * 1000))
            self.assertEqual(incoming["setpoint_centi_c"], 2230)
            self.assertTrue(action.is_alive())
            ws.send_json({"type": "result", "id": incoming["id"], "result": "applied"})
            action.join(timeout=3)
            self.assertEqual(responses[0].json(), {"request_id": command["request_id"], "result": "applied"})
            self.assertEqual(self.api.put(path + "/override", json=command, headers=credentials).status_code, 409)

        snapshot = self.api.get(path + "/telemetry", headers=credentials).json()
        self.assertFalse(snapshot["online"])
        self.assertIsNotNone(snapshot["observed_ms"])
        self.assertEqual(self.api.put(path + "/override", json=command, headers=credentials).status_code, 503)

    def test_full_api_passes_ring_and_authenticated_settings(self):
        _, owner = self.login("owner", "Monitor")
        _, outsider = self.login("outsider", "External monitor")
        self.assertEqual(self.claim(owner).status_code, 200)
        path = f"/api/v1/controllers/{self.device_id}"
        self.assertEqual(self.api.get(path + "/full/events").status_code, 401)
        self.assertEqual(self.api.get(path + "/full/events", headers=outsider).status_code, 404)
        self.assertEqual(self.api.get(path + "/full/ota", headers=owner).status_code, 422)
        tuning = {"request_id": uuid4().hex, "payload": {"setpoint_centi_c": 2230, "enabled": False}}

        with self.api.websocket_connect("/ws/device", headers={"Authorization": f"Bearer {self.device_key}"}) as ws:
            ws.send_json({"type": "telemetry", "data": {"satellites": []}})
            limit = time.monotonic() + 2
            while not self.api.get(path + "/telemetry", headers=owner).json()["online"]:
                self.assertLess(time.monotonic(), limit)
                time.sleep(0.01)
            self.assertEqual(self.api.get(path + "/full/events", headers=owner).json()["detail"],
                             "firmware_upgrade_required")
            ws.send_json({"type": "telemetry", "full_api": True, "data": {"satellites": []}})
            limit = time.monotonic() + 2
            while not self.api.get(path + "/telemetry", headers=owner).json()["full_api"]:
                self.assertLess(time.monotonic(), limit)
                time.sleep(0.01)

            responses = []
            action = Thread(target=lambda: responses.append(self.api.get(path + "/full/events?from=7", headers=owner)))
            action.start()
            incoming = ws.receive_json()
            self.assertEqual((incoming["operation"], incoming["cursor"]), ("get_events", 7))
            page = {"boot_id": 12, "next": 9, "records": [{"code": "RELAY_ON"}, {"code": "RELAY_OFF"}]}
            ws.send_json({"type": "result", "id": incoming["id"], "result": "applied", "data": page})
            action.join(timeout=3)
            self.assertEqual(responses.pop().json(), page)

            self.assertEqual(self.api.put(path + "/full/heating", json=tuning, headers=outsider).status_code, 404)
            action = Thread(target=lambda: responses.append(self.api.put(path + "/full/heating", json=tuning,
                                                                         headers=owner)))
            action.start()
            incoming = ws.receive_json()
            self.assertEqual((incoming["operation"], incoming["payload"]), ("set_heating", tuning["payload"]))
            ws.send_json({"type": "result", "id": incoming["id"], "result": "applied", "data": tuning["payload"]})
            action.join(timeout=3)
            self.assertEqual(responses.pop().json(), tuning["payload"])
            self.assertEqual(self.api.put(path + "/full/heating", json=tuning, headers=owner).json()["detail"],
                             "duplicate_request")

    def test_signed_ota_is_private_and_waits_for_confirmed_new_boot(self):
        _, owner = self.login("owner", "Monitor")
        _, another_installation = self.login("owner", "Other monitor")
        _, outsider = self.login("outsider", "External monitor")
        self.assertEqual(self.claim(owner).status_code, 200)
        path = f"/api/v1/controllers/{self.device_id}/ota"
        device = {"Authorization": f"Bearer {self.device_key}"}
        old_elf, new_elf = "01" * 32, "ab" * 32
        data = bytearray(CHUNK_SIZE + MIN_IMAGE)
        data[0] = 0xE9
        data[ELF_OFFSET:ELF_OFFSET + 32] = bytes.fromhex(new_elf)
        image = bytes(data)
        manifest = {"size": len(image), "sha256": sha256(image).hexdigest(), "signature": "30" * 12}
        self.assertEqual(self.api.post(path, headers=outsider, json=manifest).status_code, 404)

        def telemetry(ws, elf, verifying=False):
            ws.send_json({"type": "telemetry", "full_api": True, "data": {
                "satellites": [], "ota": {"elf_sha256": elf, "ready": not verifying, "pending_verify": verifying},
            }})

        def wait_until(predicate):
            end = time.monotonic() + 2
            while not predicate(self.api.get(path, headers=owner).json()):
                self.assertLess(time.monotonic(), end)
                time.sleep(0.01)

        with self.api.websocket_connect("/ws/device", headers=device) as ws:
            telemetry(ws, old_elf)
            wait_until(lambda value: value["online"])
            job = self.api.post(path, headers=owner, json=manifest).json()
            job_path = f"{path}/{job['id']}"
            upload = job_path + "/image"
            download = f"/api/v1/ota/images/{job['id']}"
            self.assertEqual(self.api.get(download, headers=device).status_code, 404)
            self.assertEqual(self.api.put(upload + "?offset=0", headers=another_installation,
                                          content=image[:CHUNK_SIZE]).status_code, 404)
            self.assertEqual(self.api.put(upload + "?offset=1", headers=owner, content=b"x").status_code, 409)
            self.assertEqual(self.api.put(upload + "?offset=0", headers=owner, content=image).status_code, 413)
            for offset, chunk in ((0, image[:CHUNK_SIZE]), (0, image[:CHUNK_SIZE]),
                                  (CHUNK_SIZE, image[CHUNK_SIZE:])):
                response = self.api.put(f"{upload}?offset={offset}", headers=owner, content=chunk)
                self.assertEqual(response.json()["uploaded"], offset + len(chunk))

            responses = []
            action = Thread(target=lambda: responses.append(self.api.post(job_path + "/start", headers=owner)))
            action.start()
            command = ws.receive_json()
            self.assertEqual(command["type"], "start_ota")
            self.assertEqual(command["sha256"], manifest["sha256"])
            self.assertEqual(command["signature"], manifest["signature"])
            self.assertEqual(self.api.get(download, headers=owner).status_code, 401)
            self.assertEqual(self.api.get(download, headers=device).content, image)
            self.assertEqual(self.api.get(download, headers=device).status_code, 404)
            ws.send_json({"type": "result", "id": command["id"], "result": "applied"})
            action.join(timeout=3)
            self.assertEqual(responses[0].status_code, 202)
            self.assertEqual(responses[0].json()["phase"], "downloading")

        with self.api.websocket_connect("/ws/device", headers=device) as ws:
            telemetry(ws, new_elf, verifying=True)
            wait_until(lambda value: value["job"]["phase"] == "restarting")
            telemetry(ws, new_elf)
            wait_until(lambda value: value["job"]["phase"] == "installed")


if __name__ == "__main__":
    unittest.main()
