"""Read the two tick statistics exposed by the local Minecraft console."""

import re
import socket
import struct
from pathlib import Path

COLOR_CODE = re.compile(r"§.")
NUMBER = r"\d+(?:[.,]\d+)?"
TPS = re.compile(rf"TPS[^:\n]*:\s*\*?({NUMBER})", re.IGNORECASE)
MSPT = re.compile(rf"({NUMBER})\s*/\s*{NUMBER}\s*/\s*{NUMBER}")


def _exchange(connection: socket.socket, request_id: int, kind: int, command: str) -> str:
    payload = struct.pack("<ii", request_id, kind) + command.encode("utf-8") + b"\0\0"
    connection.sendall(struct.pack("<i", len(payload)) + payload)
    # Some RCON implementations send an empty packet before the auth result.
    for _ in range(2):
        size = struct.unpack("<i", _receive(connection, 4))[0]
        if not 10 <= size <= 65536:
            raise ValueError("Invalid RCON packet size")
        response = _receive(connection, size)
        response_id, response_kind = struct.unpack("<ii", response[:8])
        if response_id == -1:
            raise PermissionError("RCON authentication failed")
        if response_id == request_id and (kind != 3 or response_kind == 2):
            return response[8:-2].decode("utf-8", errors="replace")
    raise ValueError("Unexpected RCON reply")


def _receive(connection: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = connection.recv(size - len(data))
        if not chunk:
            raise EOFError("RCON disconnected")
        data.extend(chunk)
    return bytes(data)


def tick_metrics(directory: Path) -> tuple[str | None, str | None]:
    try:
        properties = {}
        for line in (directory / "server.properties").read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            properties[key.strip()] = value.strip()
        password = properties.get("rcon.password")
        if properties.get("enable-rcon") != "true" or not password:
            return None, None

        port = int(properties.get("rcon.port", "25575"))
        with socket.create_connection(("127.0.0.1", port), timeout=2) as connection:
            _exchange(connection, 1, 3, password)
            tps = TPS.search(COLOR_CODE.sub("", _exchange(connection, 2, 2, "tps")))
            mspt = MSPT.search(COLOR_CODE.sub("", _exchange(connection, 3, 2, "mspt")))
    except (OSError, ValueError, EOFError, OverflowError):
        return None, None
    return tps[1] if tps else None, mspt[1] if mspt else None
