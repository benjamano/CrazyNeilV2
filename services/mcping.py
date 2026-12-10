import asyncio
import json
import struct

# Minecraft Java Edition "Server List Ping" (the same request the multiplayer
# menu sends). Works without RCON or any server-side plugin.

PROTOCOL_VERSION = 775  # any value works for a status request


def _varint(n: int) -> bytes:
    out = b""
    while True:
        b = n & 0x7F
        n >>= 7
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


async def _read_varint(reader: asyncio.StreamReader) -> int:
    n = 0
    for i in range(5):
        b = (await reader.readexactly(1))[0]
        n |= (b & 0x7F) << (7 * i)
        if not b & 0x80:
            return n
    raise ValueError("VarInt too long")


async def ping_server(host: str, port: int = 25565, timeout: float = 5.0) -> dict:
    """Return the server's status JSON. Raises on timeout / refused / bad data."""

    async def _ping() -> dict:
        reader, writer = await asyncio.open_connection(host, port)
        try:
            handshake = (
                _varint(0)
                + _varint(PROTOCOL_VERSION)
                + _varint(len(host.encode()))
                + host.encode()
                + struct.pack(">H", port)
                + _varint(1)
            )
            writer.write(_varint(len(handshake)) + handshake)
            writer.write(b"\x01\x00")  # status request
            await writer.drain()

            await _read_varint(reader)  # packet length
            await _read_varint(reader)  # packet id
            length = await _read_varint(reader)
            data = await reader.readexactly(length)
            return json.loads(data)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    return await asyncio.wait_for(_ping(), timeout)
