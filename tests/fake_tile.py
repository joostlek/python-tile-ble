"""A simulated Tile that speaks the TOA protocol as described by node-tile."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import hmac
import os
from typing import Any

from tile_ble.const import TILE_ID_CHAR_UUID, TOA_CMD_CHAR_UUID, TOA_RSP_CHAR_UUID

from .const import TILE_ID

FAKE_MIC = b"\x00\x00\x00\x00"


def _hmac32(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data[:32].ljust(32, b"\x00"), hashlib.sha256).digest()


class FakeTile:  # pylint: disable=too-few-public-methods
    """The Tile side of the protocol."""

    def __init__(
        self,
        auth_key: bytes,
        *,
        cid: int = 3,
        song_response: int = 0x02,
        song_error: bool = False,
        respond: bool = True,
        truncate_open_channel: bool = False,
        send_noise: bool = False,
        tile_id: bytes = TILE_ID,
        private_id: bool = False,
        tdi_available: int = 0x0F,
        tdi_error: bool = False,
        corrupt_response_mic: bool = False,
        truncate_song_response: bool = False,
    ) -> None:
        """Initialize the fake Tile."""
        self.auth_key = auth_key
        self.cid = cid
        self.song_response = song_response
        self.song_error = song_error
        self.respond = respond
        self.truncate_open_channel = truncate_open_channel
        self.send_noise = send_noise
        self.tile_id = tile_id
        self.private_id = private_id
        self.tdi_available = tdi_available
        self.tdi_error = tdi_error
        self.session_key: bytes | None = None
        self.nonce = 0
        self.response_nonce = 0
        self.corrupt_response_mic = corrupt_response_mic
        self.truncate_song_response = truncate_song_response
        self.songs: list[bytes] = []
        self.closed_by_client = False

    def handle(self, frame: bytes) -> list[bytes]:
        """Handle a frame written by the client and return the notifications."""
        if not self.respond:
            return []
        if self.send_noise:
            # Responses addressed to another client must be ignored.
            return [b"\x00\xff\xff\xff\x00\x15", *self._handle(frame)]
        return self._handle(frame)

    def _handle(self, frame: bytes) -> list[bytes]:
        if frame[0] == 0:
            return self._handle_connectionless(frame[1:5], frame[5], frame[6:])
        assert frame[0] == self.cid
        assert self.session_key is not None
        message, mic = frame[1:-4], frame[-4:]
        self.nonce += 1
        expected = _hmac32(
            self.session_key,
            self.nonce.to_bytes(8, "little") + bytes([1, len(message)]) + message,
        )[:4]
        if mic != expected:
            return [self._signed_response(bytes([0x13, 0x01]) + mic + expected)]
        return self._handle_message(message)

    def _signed_response(self, message: bytes) -> bytes:
        """Sign a Tile-to-client notification with its independent TX nonce."""
        assert self.session_key is not None
        self.response_nonce += 1
        mic = _hmac32(
            self.session_key,
            self.response_nonce.to_bytes(8, "little")
            + bytes([0, len(message)])
            + message,
        )[:4]
        if self.corrupt_response_mic:
            mic = bytes([mic[0] ^ 1]) + mic[1:]
        return bytes([self.cid]) + message + mic

    def _handle_message(self, message: bytes) -> list[bytes]:
        if message[0] == 0x12:
            features = b"\x0f\xff\x01"
            self.response_nonce += 1  # READY consumes nonce 1 in Android.
            responses = [
                bytes([self.cid, 0x01, 14]) + features + b"\x01\x00\x00\x00" + FAKE_MIC
            ]
            if self.send_noise:
                # A correctly signed keep-alive that no request waits for.
                responses.append(self._signed_response(b"\x0a\x01"))
            return responses
        if message[0] == 0x05 and self.song_error:
            return [self._signed_response(b"\x05\x05\x05")]
        if message[0] == 0x05:
            self.songs.append(message[1:])
            if self.truncate_song_response:
                return [bytes([self.cid, 0x07])]
            return [self._signed_response(bytes([0x07, self.song_response]))]
        if message[0] == 0x11:
            self.closed_by_client = True
            return [self._signed_response(b"\x13\x00")]
        return [self._signed_response(bytes([0x05, 0x02, message[0]]))]

    def _handle_connectionless(
        self, token: bytes, command: int, payload: bytes
    ) -> list[bytes]:
        if command == 0x14:
            rand_t = os.urandom(10)
            sres = hmac.new(
                self.auth_key,
                payload.ljust(16, b"\x00") + rand_t.ljust(16, b"\x00"),
                hashlib.sha256,
            ).digest()[4:8]
            return [b"\x00" + token + b"\x15" + rand_t + sres]
        if command == 0x10 and self.truncate_open_channel:
            return [b"\x00" + token + b"\x12"]
        if command == 0x10:
            rand_t = os.urandom(13)
            self.session_key = _hmac32(
                self.auth_key, payload + rand_t + bytes([self.cid]) + token
            )[:16]
            return [b"\x00" + token + bytes([0x12, self.cid]) + rand_t]
        if command == 0x13:
            return [b"\x00" + token + b"\x14" + self._handle_tdi(payload)]
        return []

    def _handle_tdi(self, payload: bytes) -> bytes:
        if self.tdi_error:
            return b"\x20\x01"
        if payload == b"\x01":
            return bytes([0x01, self.tdi_available, 0x00])
        assert payload == b"\x02"
        return b"\x02" + self.tile_id


@dataclass
class FakeServices:
    """The GATT services of a FakeTile."""

    tile: FakeTile

    def get_characteristic(self, uuid: str) -> str | None:
        """Return the characteristic if the Tile has it."""
        if uuid == TILE_ID_CHAR_UUID and self.tile.private_id:
            return uuid
        return None


class FakeBleakClient:
    """A BleakClient connected to a FakeTile."""

    def __init__(self, tile: FakeTile) -> None:
        """Initialize the fake client."""
        self.tile = tile
        self.services = FakeServices(tile)
        self.callback: Callable[[Any, bytearray], None] | None = None
        self.disconnected = False

    async def start_notify(
        self, uuid: str, callback: Callable[[Any, bytearray], None]
    ) -> None:
        """Register for notifications."""
        assert uuid == TOA_RSP_CHAR_UUID
        self.callback = callback

    async def write_gatt_char(
        self, uuid: str, data: bytes, *, response: bool = False
    ) -> None:
        """Deliver a frame to the Tile and schedule its notifications."""
        assert uuid == TOA_CMD_CHAR_UUID
        assert response is False
        assert self.callback is not None
        loop = asyncio.get_running_loop()
        for notification in self.tile.handle(bytes(data)):
            loop.call_soon(self.callback, None, bytearray(notification))

    async def read_gatt_char(self, uuid: str) -> bytearray:
        """Read a characteristic."""
        assert uuid == TILE_ID_CHAR_UUID
        return bytearray(self.tile.tile_id)

    async def disconnect(self) -> bool:
        """Disconnect."""
        self.disconnected = True
        return True
