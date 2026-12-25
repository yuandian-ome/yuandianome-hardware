"""Streaming HTTP upload helper (stdlib only).

The uploader sends a file as an HTTP/1.1 ``Transfer-Encoding: chunked`` body.
It never loads the whole file in memory, so this is a true streaming upload
in the HTTP sense.  It is a transport helper; queue/retry policy lives in the
event plugin.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import http.client
import ssl
import time
from urllib.parse import urlsplit


class UploadError(RuntimeError):
    """Network or HTTP-status error while uploading."""


@dataclass
class UploadResult:
    status: int
    bytes_sent: int
    chunks: int
    elapsed_s: float
    response: str


class ChunkedHttpUploader:
    """POST a file to one URL using a streaming chunked request body."""

    def __init__(self, url: str, *, headers: dict | None = None,
                 timeout_s: float = 30.0, chunk_bytes: int = 65536,
                 verify_tls: bool = True, method: str = "POST",
                 content_type: str = "video/mp4"):
        parsed = urlsplit(str(url).strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("upload URL must be an absolute http(s) URL")
        self.url = str(url).strip()
        self.scheme = parsed.scheme
        self.host = parsed.hostname
        self.port = parsed.port
        self.target = parsed.path or "/"
        if parsed.query:
            self.target += "?" + parsed.query
        self.headers = dict(headers or {})
        self.timeout_s = float(timeout_s)
        self.chunk_bytes = max(1024, int(chunk_bytes))
        self.verify_tls = bool(verify_tls)
        self.method = str(method or "POST").upper()
        self.content_type = content_type

    def upload_file(self, path: str | Path,
                    extra_headers: dict | None = None) -> UploadResult:
        path = Path(path)
        size = path.stat().st_size
        if size <= 0:
            raise UploadError("refusing to upload empty file: %s" % path)
        started = time.monotonic()
        if self.scheme == "https":
            context = ssl.create_default_context()
            if not self.verify_tls:
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
            conn = http.client.HTTPSConnection(
                self.host, self.port, timeout=self.timeout_s, context=context)
        else:
            conn = http.client.HTTPConnection(
                self.host, self.port, timeout=self.timeout_s)
        bytes_sent = 0
        chunks = 0
        try:
            conn.putrequest(self.method, self.target, skip_accept_encoding=True)
            supplied = set(k.lower() for k in (self.headers or {}))
            supplied.update(k.lower() for k in (extra_headers or {}))
            defaults = [
                ("User-Agent", "yuandianome/1.0"),
                ("Content-Type", self.content_type),
                ("Transfer-Encoding", "chunked"),
            ]
            for name, value in defaults:
                if name.lower() not in supplied:
                    conn.putheader(name, value)
            for name, value in list((self.headers or {}).items()) + \
                    list((extra_headers or {}).items()):
                conn.putheader(str(name), str(value))
            conn.endheaders()
            with open(path, "rb") as fh:
                while True:
                    chunk = fh.read(self.chunk_bytes)
                    if not chunk:
                        break
                    conn.send(("%x\r\n" % len(chunk)).encode("ascii"))
                    conn.send(chunk)
                    conn.send(b"\r\n")
                    bytes_sent += len(chunk)
                    chunks += 1
            conn.send(b"0\r\n\r\n")
            resp = conn.getresponse()
            # Do not risk hanging on an unexpectedly huge response body.
            body = resp.read(1024).decode("utf-8", "replace")
            if not 200 <= resp.status < 300:
                raise UploadError("upload HTTP status %s: %s" %
                                  (resp.status, body[:300].replace("\n", " ")))
            return UploadResult(resp.status, bytes_sent, chunks,
                                time.monotonic() - started,
                                body[:300])
        except UploadError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise UploadError("%s: %s" % (type(exc).__name__, exc)) from exc
        finally:
            conn.close()
