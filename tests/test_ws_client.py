import base64
import hashlib
import re
import socket
import threading
import unittest

from yuandianome.ws_client import WebSocketClient, WebSocketClosed, WebSocketTimeout

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _frame(opcode, payload=b"", fin=True):
    b1 = (0x80 if fin else 0x00) | opcode
    n = len(payload)
    if n < 126:
        return bytes([b1, n]) + payload
    if n < 65536:
        return bytes([b1, 126]) + n.to_bytes(2, "big") + payload
    return bytes([b1, 127]) + n.to_bytes(8, "big") + payload


class WsClientTests(unittest.TestCase):
    def test_handshake_fragmented_text_ping_and_close(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        errors = []

        def server():
            try:
                conn, _ = srv.accept()
                data = b""
                while b"\r\n\r\n" not in data:
                    data += conn.recv(4096)
                m = re.search(br"Sec-WebSocket-Key: ([^\r\n]+)", data)
                accept = base64.b64encode(hashlib.sha1(m.group(1) + _GUID.encode()).digest()).decode()
                conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                              "Connection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n\r\n" % accept).encode())
                conn.sendall(_frame(0x1, b"hel", fin=False))
                conn.sendall(_frame(0x0, b"lo", fin=True))
                conn.sendall(_frame(0x9, b"x"))
                conn.sendall(_frame(0x2, b"\x01\x02"))
                conn.sendall(_frame(0x8, b"\x03\xe8"))
                # let the client consume the close frame before the socket goes away
                conn.settimeout(1.0)
                try:
                    conn.recv(4096)
                except Exception:
                    pass
                conn.close()
            except Exception as exc:  # pragma: no cover - diagnostic only
                errors.append(exc)

        th = threading.Thread(target=server, daemon=True)
        th.start()
        ws = WebSocketClient("ws://127.0.0.1:%d/test?x=1" % port, timeout_s=2).connect()
        try:
            self.assertEqual(ws.recv(timeout=2), ("text", "hello"))
            self.assertEqual(ws.recv(timeout=2), ("binary", b"\x01\x02"))
            with self.assertRaises(WebSocketClosed):
                ws.recv(timeout=2)
        finally:
            ws.close()
            srv.close()
            th.join(timeout=2)
        self.assertEqual(errors, [])

    def test_timeout_mid_frame_resumes_without_desync(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def server():
            conn, _ = srv.accept()
            data = b""
            while b"\r\n\r\n" not in data:
                data += conn.recv(4096)
            m = re.search(br"Sec-WebSocket-Key: ([^\r\n]+)", data)
            accept = base64.b64encode(hashlib.sha1(m.group(1) + _GUID.encode()).digest()).decode()
            conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                          "Connection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n\r\n" % accept).encode())
            frame = _frame(0x1, b"hello-world")
            # split inside the payload so the client times out mid-frame
            conn.sendall(frame[:4])
            import time
            time.sleep(0.3)
            conn.sendall(frame[4:] + _frame(0x2, b"\x01\x02"))
            time.sleep(0.3)
            conn.close()

        th = threading.Thread(target=server, daemon=True)
        th.start()
        ws = WebSocketClient("ws://127.0.0.1:%d/test" % port, timeout_s=2).connect()
        try:
            with self.assertRaises(WebSocketTimeout):
                ws.recv(timeout=0.1)
            self.assertEqual(ws.recv(timeout=2), ("text", "hello-world"))
            self.assertEqual(ws.recv(timeout=2), ("binary", b"\x01\x02"))
        finally:
            ws.close()
            srv.close()
            th.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
