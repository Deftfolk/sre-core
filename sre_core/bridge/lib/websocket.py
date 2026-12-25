"""A minimal RFC 6455 client (text messages, ping/pong, fragmentation, a size cap; stdlib only)."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import os
import socket
import ssl
import struct
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable


class WSClosed(Exception):
    """The WebSocket is gone (closed, EOF, protocol error); reconnect."""


class WebSocket:
    """A minimal RFC 6455 client (text messages, ping/pong, fragmentation; stdlib only)."""

    GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    def __init__(self, sock: Any, max_message: int = 1 << 20) -> None:
        self.sock, self.max, self.buf = sock, max_message, b""
        self.frames = 0                        # every frame received (pongs too): liveness
        self.send_lock = threading.Lock()

    @classmethod
    def connect(cls, url: str, timeout: float = 30, connector: Callable[..., Any] | None = None,
                headers: dict[str, str] | None = None) -> WebSocket:
        u = urllib.parse.urlsplit(url)
        tls = u.scheme in ("wss", "https")
        host, port = u.hostname or "", u.port or (443 if tls else 80)
        sock = (connector or socket.create_connection)((host, port), timeout)
        if tls:
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode()
        extra = "".join(f"{k}: {v}\r\n" for k, v in (headers or {}).items())
        sock.sendall((f"GET {u.path or '/'} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                      f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                      f"{extra}\r\n").encode())
        ws = cls(sock)
        while b"\r\n\r\n" not in ws.buf:
            if len(ws.buf) > 16_384:
                raise WSClosed("handshake response too large")
            ws._fill()
        head, ws.buf = ws.buf.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        if len(lines[0].split()) < 2 or lines[0].split()[1] != "101":
            raise WSClosed(f"handshake refused: {lines[0][:40]}")
        got = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:])}
        want = base64.b64encode(hashlib.sha1((key + cls.GUID).encode()).digest()).decode()  # noqa: S324 — RFC 6455
        if got.get("sec-websocket-accept") != want:
            raise WSClosed("handshake: bad Sec-WebSocket-Accept")
        return ws

    def _fill(self) -> None:
        chunk = self.sock.recv(65_536)
        if not chunk:
            raise WSClosed("eof")
        self.buf += chunk

    def _take(self, n: int) -> bytes:
        while len(self.buf) < n:
            self._fill()
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, opcode: int, payload: bytes) -> None:
        n = len(payload)
        head = bytes([0x80 | opcode])
        head += (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack("!H", n) if n < 65_536
                 else bytes([0x80 | 127]) + struct.pack("!Q", n))
        mask = os.urandom(4)
        with self.send_lock:
            self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def send_text(self, text: str) -> None:
        self.send(0x1, text.encode())

    def recv(self) -> str:
        """The next text message. socket.timeout only between frames (safe to retry)."""
        parts: list[bytes] = []
        while True:
            b0, b1 = self._take(2)             # a timeout here leaves the buffer intact
            try:
                n = b1 & 0x7F
                if n == 126:
                    n = struct.unpack("!H", self._take(2))[0]
                elif n == 127:
                    n = struct.unpack("!Q", self._take(8))[0]
                if n > self.max or sum(map(len, parts)) + n > self.max:
                    raise WSClosed("message too large")
                mask = self._take(4) if b1 & 0x80 else b""
                data = self._take(n)
            except (socket.timeout, TimeoutError) as exc:
                raise WSClosed("timeout inside a frame") from exc
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            self.frames += 1
            op = b0 & 0x0F
            if op == 0x9:
                self.send(0xA, data)
            elif op == 0x8:
                with contextlib.suppress(OSError):
                    self.send(0x8, data[:2])
                raise WSClosed("closed by the server")
            elif op in (0x0, 0x1, 0x2):
                parts = [data] if op else parts + [data]
                if b0 & 0x80:
                    return b"".join(parts).decode("utf-8", "replace")

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.send(0x8, struct.pack("!H", 1000))
        with contextlib.suppress(OSError):
            self.sock.close()
