"""Small read-only JSON-RPC client for Codex's local Unix WebSocket endpoint."""

import base64
import hashlib
import json
import os
import socket
import struct
import time


class AppServerClient:
    MAX_MESSAGE = 32 * 1024 * 1024

    def __init__(self, path, timeout=3):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.timeout = timeout
        self.sock.settimeout(timeout)
        self.buffer = b""
        self.next_id = 0
        try:
            self.sock.connect(str(path))
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            self.sock.sendall((
                "GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
                "Connection: Upgrade\r\nSec-WebSocket-Key: " + key +
                "\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode("ascii"))
            while b"\r\n\r\n" not in self.buffer:
                self.buffer += self._receive()
                if len(self.buffer) > 65536:
                    raise ValueError("WebSocket handshake too large")
            header, self.buffer = self.buffer.split(b"\r\n\r\n", 1)
            lines = header.decode("ascii").split("\r\n")
            fields = {key.lower(): value for key, value in
                      (line.split(":", 1) for line in lines[1:] if ":" in line)}
            expected = base64.b64encode(hashlib.sha1(
                (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")
            ).digest()).decode("ascii")
            if " 101 " not in lines[0] or fields.get("sec-websocket-accept", "").strip() != expected:
                raise ValueError("Invalid WebSocket handshake")
            self.info = self.request("initialize", {
                "clientInfo": {"name": "codex_status_monitor", "version": "1.0.0"},
                "capabilities": {"experimentalApi": True},
            })
            self._send_json({"method": "initialized"})
        except Exception:
            self.close()
            raise

    def _receive(self):
        data = self.sock.recv(65536)
        if not data:
            raise ConnectionError("Codex connection closed")
        return data

    def _read(self, count):
        while len(self.buffer) < count:
            self.buffer += self._receive()
        data, self.buffer = self.buffer[:count], self.buffer[count:]
        return data

    def _send_frame(self, opcode, data):
        size = len(data)
        header = bytes([0x80 | opcode])
        if size < 126:
            header += bytes([0x80 | size])
        elif size < 65536:
            header += bytes([0xFE]) + struct.pack("!H", size)
        else:
            header += bytes([0xFF]) + struct.pack("!Q", size)
        mask = os.urandom(4)
        masked = bytes(value ^ mask[i % 4] for i, value in enumerate(data))
        self.sock.sendall(header + mask + masked)

    def _send_json(self, message):
        self._send_frame(1, json.dumps(message).encode("utf-8"))

    def _message(self, deadline):
        fragments = bytearray()
        started = False
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Codex response timed out")
            self.sock.settimeout(remaining)
            first, second = self._read(2)
            opcode, final = first & 15, bool(first & 0x80)
            size = second & 127
            if size == 126:
                size = struct.unpack("!H", self._read(2))[0]
            elif size == 127:
                size = struct.unpack("!Q", self._read(8))[0]
            if size > self.MAX_MESSAGE or len(fragments) + size > self.MAX_MESSAGE:
                raise ValueError("Codex response too large")
            if second & 0x80:
                raise ValueError("Unexpected masked server frame")
            data = self._read(size)
            if opcode == 8:
                raise ConnectionError("Codex closed WebSocket")
            if opcode == 9:
                self._send_frame(10, data)
                continue
            if opcode == 10:
                continue
            if opcode == 1 and not started:
                started = True
            elif opcode != 0 or not started:
                raise ValueError("Unexpected WebSocket frame")
            fragments.extend(data)
            if final:
                message = json.loads(fragments)
                if not isinstance(message, dict):
                    raise ValueError("Invalid Codex response")
                return message

    def request(self, method, params=None):
        # Explicit allowlist prevents the monitor from controlling conversations.
        if method not in ("initialize", "thread/loaded/list", "thread/read"):
            raise ValueError("Monitor only permits read-only RPCs")
        self.sock.settimeout(self.timeout)
        self.next_id += 1
        request_id = self.next_id
        self._send_json({"id": request_id, "method": method, "params": params or {}})
        deadline = time.monotonic() + self.timeout
        while True:
            message = self._message(deadline)
            if message.get("id") != request_id:
                continue
            if "error" in message:
                raise RuntimeError(str(message["error"]))
            return message.get("result", {})

    def close(self):
        self.sock.close()
