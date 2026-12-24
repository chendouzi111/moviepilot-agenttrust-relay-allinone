"""E2E relay connector core (no MoviePilot imports; testable standalone)."""
import base64
import hashlib
import http.client
import json
import os
import secrets
import ssl
import threading
import time
import urllib.parse
from typing import Any, Callable, Dict, Optional

try:
    import websocket  # websocket-client
except Exception:  # pragma: no cover
    websocket = None

from nacl.public import Box, PrivateKey, PublicKey
from nacl.secret import SecretBox


def b64e(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def b64d(text: str) -> bytes:
    return base64.b64decode(text)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fingerprint_of(pubkey_b64: str) -> str:
    raw = b64d(pubkey_b64)
    digest = hashlib.sha256(raw).hexdigest().upper()[:8]
    return digest[:4] + "-" + digest[4:]


def encrypt_box(shared_key: bytes, data: bytes) -> str:
    nonce = os.urandom(24)
    return b64e(nonce + SecretBox(shared_key).encrypt(data, nonce)[24:])


def decrypt_box(shared_key: bytes, blob: str) -> bytes:
    raw = b64d(blob)
    if len(raw) < 24:
        raise ValueError("box too short")
    return SecretBox(shared_key).decrypt(raw[24:], raw[:24])


def shared_key(priv: PrivateKey, peer_pub_b64: str) -> bytes:
    return Box(priv, PublicKey(b64d(peer_pub_b64))).shared_key()


class RelayConnectorCore:
    """Maintains one outbound WSS connection to the Gateway and forwards encrypted requests to local MP."""

    def __init__(
        self,
        gateway_url: str,
        identity: Dict[str, str],
        devices: Dict[str, str],
        local_host: str = "127.0.0.1",
        local_port: int = 3000,
        save_devices: Optional[Callable[[Dict[str, str]], None]] = None,
        on_status: Optional[Callable[[bool, str], None]] = None,
        plugin_id: str = "AgentTrustRelay",
    ):
        self.gateway_url = gateway_url.strip()
        self.plugin_id = (plugin_id or "AgentTrustRelay").strip()[:64]
        self.identity = identity
        self.devices = dict(devices or {})
        self.local_host = local_host
        self.local_port = int(local_port)
        self.save_devices = save_devices
        self.on_status = on_status
        self.priv = PrivateKey(b64d(identity["priv"]))
        self.pub_b64 = identity["pub"]
        self.site_id = identity["site_id"]
        self.secret = identity["secret"]
        self.share_code = fingerprint_of(self.pub_b64)

        self.stop_event = threading.Event()
        self.connected = False
        self.last_error = ""
        self.ws = None
        self.ws_lock = threading.Lock()
        self.send_lock = threading.Lock()
        self.thread: Optional[threading.Thread] = None
        self.cancel_events: Dict[str, threading.Event] = {}
        self.cancel_lock = threading.Lock()

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run, name="AgentTrustRelay", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        with self.ws_lock:
            ws = self.ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        if self.thread:
            self.thread.join(timeout=3)

    def is_alive(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def status(self) -> Dict[str, Any]:
        return {
            "connected": self.connected,
            "site_id": self.site_id,
            "share_code": self.share_code,
            "gateway_url": self.gateway_url,
            "devices": len(self.devices),
            "last_error": self.last_error,
        }

    # ------------------------------------------------------------------ websocket loop
    def _run(self) -> None:
        backoff = 1.0
        while not self.stop_event.is_set():
            try:
                self._connect_once()
                backoff = 1.0
            except Exception as error:  # noqa: BLE001
                self.last_error = str(error)[:200]
                self._set_status(False)
            finally:
                with self.ws_lock:
                    self.ws = None
            if self.stop_event.is_set():
                break
            self.stop_event.wait(backoff)
            backoff = min(30.0, backoff * 2)

    def _set_status(self, connected: bool) -> None:
        self.connected = connected
        if self.on_status:
            try:
                self.on_status(connected, self.last_error)
            except Exception:
                pass

    def _send_json(self, payload: Dict[str, Any]) -> None:
        data = json.dumps(payload, separators=(",", ":"))
        with self.send_lock:
            ws = self.ws
            if ws is None:
                raise ConnectionError("websocket not connected")
            ws.send(data)

    def _connect_once(self) -> None:
        if websocket is None:
            raise RuntimeError("websocket-client not installed")
        url = self.gateway_url
        sslopt = {"cert_reqs": ssl.CERT_REQUIRED}
        ws = websocket.create_connection(url, timeout=12, sslopt=sslopt, enable_multithread=True)
        ws.settimeout(1.0)
        with self.ws_lock:
            self.ws = ws
        hello = {
            "type": "hello",
            "site_id": self.site_id,
            "secret": self.secret,
            "name": self.identity.get("name") or self.site_id,
            "pubkey": self.pub_b64,
            "plugin_id": self.plugin_id,
        }
        self._send_json(hello)
        deadline = time.time() + 10
        ok = False
        while time.time() < deadline:
            try:
                raw = ws.recv()
            except websocket.WebSocketTimeoutException:
                continue
            if not raw:
                continue
            msg = json.loads(raw)
            if msg.get("type") == "hello_ok":
                ok = True
                break
            raise RuntimeError("unexpected hello reply: %s" % msg.get("type"))
        if not ok:
            raise RuntimeError("gateway hello timeout")
        self.last_error = ""
        self._set_status(True)
        last_ping = time.time()
        while not self.stop_event.is_set():
            try:
                raw = ws.recv()
                if not raw:
                    continue
                msg = json.loads(raw)
                self._handle_message(msg)
            except websocket.WebSocketTimeoutException:
                if time.time() - last_ping > 20:
                    try:
                        ws.send(json.dumps({"type": "ping"}))
                    except Exception:
                        raise
                    last_ping = time.time()
            except websocket.WebSocketConnectionClosedException:
                break
        self._set_status(False)

    def _handle_message(self, msg: Dict[str, Any]) -> None:
        mtype = msg.get("type")
        if mtype == "pong":
            return
        if mtype == "unpair_device":
            device_id = str(msg.get("device_id") or "")
            if device_id and device_id in self.devices:
                self.devices.pop(device_id, None)
                if self.save_devices:
                    self.save_devices(dict(self.devices))
            return
        if mtype == "pair_device":
            device_id = str(msg.get("device_id") or "")
            pubkey = str(msg.get("pubkey") or "")
            ok = False
            try:
                if len(b64d(pubkey)) == 32:
                    self.devices[device_id] = pubkey
                    if self.save_devices:
                        self.save_devices(dict(self.devices))
                    ok = True
            except Exception:
                ok = False
            try:
                self._send_json({"type": "pair_ack", "req_id": msg.get("req_id"), "ok": ok})
            except Exception:
                pass
            return
        if mtype == "http_req":
            rid = str(msg.get("rid") or "")
            t = threading.Thread(target=self._handle_http_req, args=(rid, msg), daemon=True)
            t.start()
            return
        if mtype == "http_cancel":
            rid = str(msg.get("rid") or "")
            with self.cancel_lock:
                ev = self.cancel_events.get(rid)
            if ev is not None:
                ev.set()
            return

    # ------------------------------------------------------------------ HTTP forwarding
    def _handle_http_req(self, rid: str, msg: Dict[str, Any]) -> None:
        device_id = str(msg.get("device_id") or "")
        device_pub = self.devices.get(device_id)
        if not device_pub:
            self._send_json({"type": "res_error", "rid": rid, "message": "unknown device"})
            return
        key = None
        is_stream = False
        try:
            key = shared_key(self.priv, device_pub)
            inner = json.loads(decrypt_box(key, msg["box"]))
            method = str(inner.get("method") or "GET").upper()
            path = str(inner.get("path") or "")
            if not path.startswith("/api/") or "://" in path or path.startswith("//"):
                raise ValueError("path not allowed")
            headers = inner.get("headers") or {}
            body = b64d(inner.get("body_b64") or "")
            is_stream = path.split("?", 1)[0] == "/api/v1/message/agent/stream" or "text/event-stream" in str(
                headers.get("Accept") or headers.get("accept") or ""
            )
        except Exception as error:  # noqa: BLE001
            try:
                self._send_json({"type": "res_error", "rid": rid, "message": "bad request: %s" % error})
            except Exception:
                pass
            return

        cancel_event = threading.Event()
        with self.cancel_lock:
            self.cancel_events[rid] = cancel_event
        conn = None
        try:
            send_headers = {}
            for hkey, hval in headers.items():
                lk = str(hkey).lower()
                if lk in ("host", "content-length", "connection", "accept-encoding", "transfer-encoding"):
                    continue
                send_headers[str(hkey)] = str(hval)
            if body:
                send_headers["Content-Length"] = str(len(body))
            send_headers["Accept-Encoding"] = "identity"
            timeout = 300 if is_stream else 90
            conn = http.client.HTTPConnection(self.local_host, self.local_port, timeout=timeout)
            conn.request(method, path, body=body if body else None, headers=send_headers)
            resp = conn.getresponse()
            resp_headers = {}
            for k, v in resp.getheaders():
                if k.lower() in ("transfer-encoding", "connection", "content-length", "keep-alive"):
                    continue
                resp_headers[k] = v
            if not is_stream:
                data = resp.read()
                inner_resp = {
                    "status": resp.status,
                    "headers": resp_headers,
                    "body_b64": b64e(data),
                }
                self._send_json({"type": "http_res", "rid": rid, "box": encrypt_box(key, json.dumps(inner_resp).encode())})
            else:
                header = {"status": resp.status, "headers": resp_headers}
                self._send_json({"type": "res_start", "rid": rid, "box": encrypt_box(key, json.dumps(header).encode())})
                while not cancel_event.is_set():
                    chunk = resp.read(2048)
                    if not chunk:
                        break
                    self._send_json({"type": "res_chunk", "rid": rid, "box": encrypt_box(key, chunk)})
                self._send_json({"type": "res_end", "rid": rid})
        except Exception as error:  # noqa: BLE001
            import traceback
            self.last_error = (str(error) or repr(error))[:200]
            print("RELAY_WORKER_ERROR", traceback.format_exc(), flush=True)
            try:
                if key is None:
                    self._send_json({"type": "res_error", "rid": rid, "message": "relay error: %s" % str(error)[:120]})
                elif is_stream:
                    self._send_json({"type": "res_error", "rid": rid, "message": "local moviepilot error: %s" % str(error)[:120]})
                else:
                    payload = json.dumps({"success": False, "message": "NAS MoviePilot 未响应"}, ensure_ascii=False).encode()
                    inner_resp = {"status": 502, "headers": {"content-type": "application/json"}, "body_b64": b64e(payload)}
                    self._send_json({"type": "http_res", "rid": rid, "box": encrypt_box(key, json.dumps(inner_resp).encode())})
            except Exception:
                pass
        finally:
            with self.cancel_lock:
                self.cancel_events.pop(rid, None)
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
