from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from ota_credentials import provision_signing_key
from ota_sign import sign_image
from remote_ota import load_image
from server.ota import INSTALL_MS, MIN_IMAGE, Updates


class SignedImageTest(unittest.TestCase):
    def test_build_signature_covers_image_and_controller_profile(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            provision_signing_key(path)
            image = path / "smartheat_controller.bin"
            image.write_bytes(b"\xe9" + bytes(MIN_IMAGE - 1))
            config = path / "config.json"
            url, device = "wss://smartheat.example/service/ws/device", "example-controller-key"
            config.write_text(json.dumps({"remote_url": url, "remote_key": device}), encoding="utf-8-sig")
            sign_image(image, config, path / "ota-signing-key.pem")
            data, manifest = load_image(image)
            key = serialization.load_pem_public_key((path / "ota-signing-public.pem").read_bytes())
            message = b"SmartHeat OTA v1\0" + url.encode() + b"\0" + device.encode() + b"\0" + sha256(data).digest()
            signature = bytes.fromhex(manifest["signature"])
            key.verify(signature, message, ec.ECDSA(hashes.SHA256()))
            with self.assertRaises(InvalidSignature):
                key.verify(signature, message.replace(device.encode(), b"different-device"), ec.ECDSA(hashes.SHA256()))

    def test_expired_installation_drops_the_private_image(self):
        updates = Updates()
        image = b"\xe9" + bytes(MIN_IMAGE - 1)
        initial = 1_000
        job = updates.create("esp", "monitor", len(image), sha256(image).hexdigest(), "signature", initial)
        job.append(0, image)
        job.prepare(None, initial)
        updates.expire(initial + INSTALL_MS)
        self.assertEqual(job.phase, "unconfirmed")
        self.assertFalse(job.image)
