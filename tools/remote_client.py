"""Вход Sova ID и HTTPS API удалённого монитора."""

import base64
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4
import webbrowser

from telemetry import ControllerError


CLIENT_ID = "smartheat-desktop"
CALLBACK_PATH = "/smartheat"
CALLBACK_PORT = 49155
KEYRING_SERVICE = "SmartHeat Remote"
CONTROLLER_RESOURCES = {
    "heating": "heating", "heating/transitions": "transitions", "regulation": "regulation",
    "regulation/override": "override", "satellites": "satellites", "history": "history", "events": "events",
}


def configured_server():
    address = os.getenv("SMARTHEAT_REMOTE_URL", "").strip()
    if address:
        return address
    profile = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "SmartHeat" / "controller.remote.json"
    try:
        configuration = json.loads(profile.read_text(encoding="utf-8-sig"))
        address = urlsplit(configuration["remote_url"])
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return None
    if (address.scheme == "wss" and address.hostname and address.username is None and not address.query
            and not address.fragment and address.path.endswith("/ws/device")):
        return urlunsplit(("https", address.netloc, address.path.removesuffix("/ws/device"), "", ""))
    return None


class RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request(url, method="GET", token=None, data=None, form=False):
    headers = {"Accept": "application/json"}
    if data is not None:
        if isinstance(data, bytes):
            headers["Content-Type"] = "application/octet-stream"
        else:
            headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
            data = (urlencode(data) if form else json.dumps(data)).encode("utf-8")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with build_opener(RejectRedirects()).open(Request(url, data, headers, method=method), timeout=12) as result:
            return None if result.status == 204 else json.load(result)
    except HTTPError as error:
        with error:
            try:
                code = json.load(error).get("detail")
            except (ValueError, AttributeError):
                code = None
        raise ControllerError(error.code, code if isinstance(code, str) else None) from None


def browser_login(issuer):
    issuer = issuer.rstrip("/")
    parts = urlsplit(issuer)
    if parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.query or parts.fragment:
        raise ValueError("Ожидался HTTPS-адрес Sova ID")
    metadata = request(issuer + "/.well-known/openid-configuration")
    auth_url = metadata["authorization_endpoint"]
    token_url = metadata["token_endpoint"]
    if (metadata.get("issuer") != issuer or not auth_url.startswith(issuer + "/")
            or not token_url.startswith(issuer + "/")):
        raise ValueError("Ответ Sova ID содержит неожиданный адрес входа")

    verifier, state = secrets.token_urlsafe(48), secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    redirect = f"http://127.0.0.1:{CALLBACK_PORT}{CALLBACK_PATH}"
    callback = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, _format, *args):
            pass

        def do_GET(self):
            path = urlsplit(self.path)
            fields = parse_qs(path.query)
            valid = path.path == CALLBACK_PATH and fields.get("state") == [state]
            if valid:
                callback.update(fields)
            body = ("Вернись в монитор SmartHeat." if valid else "Неверный ответ входа.").encode("utf-8")
            self.send_response(200 if valid else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    parameters = {
        "client_id": CLIENT_ID, "response_type": "code", "redirect_uri": redirect, "scope": "openid",
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
    }
    with HTTPServer(("127.0.0.1", CALLBACK_PORT), Callback) as receiver:
        receiver.timeout = 0.5
        if not webbrowser.open(auth_url + "?" + urlencode(parameters)):
            raise ValueError("Не удалось открыть браузер для входа")
        deadline = monotonic() + 180
        while not callback and monotonic() < deadline:
            receiver.handle_request()

    codes = callback.get("code", [])
    if len(codes) != 1:
        raise ValueError("Вход в Sova ID отменён или истекло время ожидания")
    result = request(token_url, "POST", data={
        "grant_type": "authorization_code", "client_id": CLIENT_ID, "redirect_uri": redirect,
        "code": codes[0], "code_verifier": verifier,
    }, form=True)
    return result["access_token"]


class RemoteClient:
    def __init__(self, base, credentials):
        parts = urlsplit(base)
        if parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.query or parts.fragment:
            raise ValueError("Укажи HTTPS-адрес сервера SmartHeat")
        self.base = base.rstrip("/")
        self.credentials = credentials
        self.token = credentials.get_password(KEYRING_SERVICE, self.base)

    def call(self, endpoint, method="GET", payload=None, token=None):
        return request(self.base + "/api/v1/" + endpoint, method, token or self.token, payload)

    def login(self, name):
        metadata = self.call("auth")
        token = browser_login(metadata["issuer"])
        session = self.call("clients", "POST", {"name": name}, token=token)
        self.token = session["token"]
        self.credentials.set_password(KEYRING_SERVICE, self.base, self.token)

    def revoke(self, client):
        self.call("clients/" + client["id"], "DELETE")
        if client["current"]:
            self.credentials.delete_password(KEYRING_SERVICE, self.base)
            self.token = None

    def set_enabled(self, controller, enabled, *, token=None):
        return self.call(f"controllers/{controller}/enabled", "PUT", {
            "request_id": uuid4().hex, "enabled": enabled,
        }, token=token)

    def override(self, controller, setpoint, *, token=None):
        return self.call(f"controllers/{controller}/override", "PUT", {
            "request_id": uuid4().hex, "setpoint_centi_c": setpoint,
        }, token=token)

    def controller_request(self, controller, resource, method="GET", payload=None, *, token=None):
        resource, separator, query = resource.partition("?")
        endpoint = f"controllers/{controller}/full/{CONTROLLER_RESOURCES[resource]}{separator}{query}"
        body = None if payload is None else {"request_id": uuid4().hex, "payload": payload}
        return self.call(endpoint, method, body, token=token)
