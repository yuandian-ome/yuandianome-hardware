"""Small RFC 6455 WebSocket client using only the Python standard library.

The board runs Python 3.11 without pip packages.  This implements the subset
the cloud-vision plugin needs: HTTP Upgrade, TLS, text/binary messages,
fragmented messages, ping/pong and close.
"""
from __future__ import annotations

import base64
import hashlib
import os
import socket
import ssl
import struct
import threading
from typing import Any
from urllib.parse import urlsplit

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WebSocketError(RuntimeError):
    pass


class WebSocketTimeout(TimeoutError):
    pass


class WebSocketClosed(WebSocketError):
    pass


class WebSocketClient:
    def __init__(self, url: str, headers: dict[str, str] | None = None,
                 timeout_s: float = 10.0, verify_tls: bool = True):
        u = urlsplit(url)
        if u.scheme not in ("ws", "wss"):
            raise ValueError("websocket url must start with ws:// or wss://")
        if not u.hostname:
            raise ValueError("websocket url has no host")
        self.url = url
        self.scheme = u.scheme
        self.host = u.hostname
        self.port = u.port or (443 if self.scheme == "wss" else 80)
        self.path = (u.path or "/") + (("?" + u.query) if u.query else "")
        self.headers = {str(k): str(v) for k, v in (headers or {}).items()}
        self.timeout_s = float(timeout_s)
        self.verify_tls = bool(verify_tls)
        self.sock: ssl.SSLSocket | socket.socket | None = None
        self._buf = bytearray()
        self._send_lock = threading.Lock()
        self._fragment_type: int | None = None
        self._fragment_data = bytearray()
        self._closed = False

    @property
    def connected(self) -> bool:
        return self.sock is not None and not self._closed

    def connect(self) -> "WebSocketClient":
        raw = socket.create_connection((self.host, self.port), timeout=self.timeout_s)
        if self.scheme == "wss":
            ctx = ssl.create_default_context()
            if not self.verify_tls:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            raw = ctx.wrap_socket(raw, server_hostname=self.host)
        raw.settimeout(self.timeout_s)
        self.sock = raw
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        default_port = 443 if self.scheme == "wss" else 80
        host_header = self.host if self.port == default_port else "%s:%d" % (self.host, self.port)
        lines = [
            "GET %s HTTP/1.1" % self.path,
            "Host: %s" % host_header,
            "Upgrade: websocket",
            "Connection: Upgrade",
            "Sec-WebSocket-Key: %s" % key,
            "Sec-WebSocket-Version: 13",
        ]
        for k, v in self.headers.items():
            lines.append("%s: %s" % (k, v))
        raw.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))
        head = bytearray()
        while b"\r\n\r\n" not in head:
            try:
                chunk = raw.recv(4096)
            except socket.timeout as exc:
                raise WebSocketTimeout("websocket handshake timed out") from exc
            if not chunk:
                raise WebSocketError("server closed during websocket handshake")
            head.extend(chunk)
            if len(head) > 65536:
                raise WebSocketError("websocket handshake headers too large")
        header, rest = bytes(head).split(b"\r\n\r\n", 1)
        self._buf = bytearray(rest)
        lines = header.decode("latin-1").split("\r\n")
        status = lines[0].split()
        if len(status) < 2 or status[1] != "101":
            raise WebSocketError("websocket upgrade failed: %s" % lines[0][:200])
        resp_headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                resp_headers[k.strip().lower()] = v.strip()
        expect = base64.b64encode(hashlib.sha1((key + _GUID).encode("ascii")).digest()).decode("ascii")
        if resp_headers.get("sec-websocket-accept") != expect:
            raise WebSocketError("websocket accept header mismatch")
        return self

    def _fill(self, n: int, timeout: float | None) -> None:
        """Ensure the receive buffer has at least n bytes, preserving data on timeout."""
        if self.sock is None:
            raise WebSocketClosed("websocket not connected")
        if timeout is not None:
            self.sock.settimeout(timeout)
        while len(self._buf) < n:
            try:
                chunk = self.sock.recv(max(4096, min(65536, n - len(self._buf))))
            except socket.timeout as exc:
                raise WebSocketTimeout("websocket receive timed out") from exc
            except OSError as exc:
                raise WebSocketClosed("websocket receive failed: %s" % exc) from exc
            if not chunk:
                self._closed = True
                raise WebSocketClosed("websocket connection closed")
            self._buf.extend(chunk)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self.sock is None or self._closed:
            raise WebSocketClosed("websocket not connected")
        mask = os.urandom(4)
        n = len(payload)
        if n < 126:
            lo = bytes([0x80 | n])
        elif n < 65536:
            lo = bytes([0x80 | 126]) + struct.pack("!H", n)
        else:
            lo = bytes([0x80 | 127]) + struct.pack("!Q", n)
        if payload:
            # XOR the whole payload in C instead of a per-byte Python loop:
            # 624 KB observe videos used to spend ~2.5 s just masking here.
            repeat = mask * (n // 4 + (1 if n % 4 else 0))
            if len(repeat) > n:
                repeat = repeat[:n]
            masked = (int.from_bytes(payload, "big") ^
                      int.from_bytes(repeat, "big")).to_bytes(n, "big")
        else:
            masked = b""
        frame = bytes([0x80 | opcode]) + lo + mask + masked
        with self._send_lock:
            self.sock.sendall(frame)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def send_binary(self, data: bytes) -> None:
        self._send_frame(0x2, data)

    def send_json(self, obj: Any) -> None:
        import json
        self.send_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))

    def recv(self, timeout: float | None = None) -> tuple[str, Any]:
        """Return ("text", str) / ("binary", bytes); raise WebSocketTimeout."""
        while True:
            # Parse only from complete buffered frames.  If a timeout happens
            # half-way through a frame, bytes stay in self._buf and the next
            # recv() resumes the same frame instead of desynchronising.
            self._fill(2, timeout)
            b1, b2 = self._buf[0], self._buf[1]
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            if masked:
                raise WebSocketError("server frame must not be masked")
            n = b2 & 0x7F
            header = 2
            if n == 126:
                self._fill(4, timeout)
                n = struct.unpack("!H", bytes(self._buf[2:4]))[0]
                header = 4
            elif n == 127:
                self._fill(10, timeout)
                n = struct.unpack("!Q", bytes(self._buf[2:10]))[0]
                header = 10
            total = header + n
            self._fill(total, timeout)
            payload = bytes(self._buf[header:total])
            del self._buf[:total]

            if opcode == 0x8:  # close
                code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else 1000
                try:
                    self._send_frame(0x8, struct.pack("!H", 1000))
                except Exception:
                    pass
                self._closed = True
                raise WebSocketClosed("server closed websocket code=%s reason=%s" % (
                    code, payload[2:].decode("utf-8", "replace")))
            if opcode == 0x9:  # ping
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode in (0x1, 0x2):
                if fin:
                    return ("text", payload.decode("utf-8")) if opcode == 0x1 else ("binary", payload)
                self._fragment_type = opcode
                self._fragment_data = bytearray(payload)
                continue
            if opcode == 0x0 and self._fragment_type is not None:
                self._fragment_data.extend(payload)
                if fin:
                    full = bytes(self._fragment_data)
                    op = self._fragment_type
                    self._fragment_type = None
                    self._fragment_data = bytearray()
                    return ("text", full.decode("utf-8")) if op == 0x1 else ("binary", full)
                continue
            raise WebSocketError("unsupported websocket opcode %s" % opcode)

    def close(self, code: int = 1000) -> None:
        sock, self.sock = self.sock, None
        if sock is not None:
            try:
                if not self._closed:
                    self._send_frame(0x8, struct.pack("!H", code))
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
        self._closed = True
