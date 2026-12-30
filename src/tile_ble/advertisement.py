"""Identify Tile trackers from Bluetooth advertisements with rotating addresses."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import StrEnum
import hashlib
import hmac
from typing import TYPE_CHECKING, Self

from .protocol import decode_auth_key

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from .cloud import TileCloudTile

# The official Tile Android app generates counters 0 through 8640 inclusive.
_PRIVATE_ID_COUNT = 8641


class TileConnectionPolicy(StrEnum):
    """The connection policy announced in Tile FEED service data."""

    DEFAULT = "default"
    URGENT = "urgent"
    SEPARATED = "separated"
    DISCOURAGED = "discouraged"
    NEVER = "never"


@dataclass(frozen=True, slots=True)
class TileAdvertisement:
    """An advertisement matched to an account-owned Tile."""

    tile_id: str
    version: int
    flags: int
    connection_policy: TileConnectionPolicy
    private_id: bytes | None
    counter: int | None


def _connection_policy(flags: int) -> TileConnectionPolicy:
    """Decode the precedence of the official Android connection-policy flags."""
    if flags & 0x01:
        return TileConnectionPolicy.URGENT
    if flags & 0x30 == 0x30:
        return TileConnectionPolicy.SEPARATED
    if flags & 0x06 == 0x02:
        return TileConnectionPolicy.DISCOURAGED
    if flags & 0x06 == 0x04:
        return TileConnectionPolicy.NEVER
    return TileConnectionPolicy.DEFAULT


def _private_id(identity_key: bytes, counter: int) -> bytes:
    """Derive one eight-byte private ID from a four-byte LE counter."""
    data = counter.to_bytes(4, "little").ljust(32, b"\x00")
    return hmac.digest(identity_key, data, hashlib.sha256)[:8]


class TileAdvertisementResolver:
    """Match FEED advertisements to known Tile IDs without using their MACs.

    Construct this resolver once per set of account keys, preferably in a
    worker thread, and reuse it for passive Bluetooth scan callbacks.
    """

    def __init__(self, tiles: Mapping[str, str]) -> None:
        """Index the private IDs advertised by the account's Tiles."""
        self._tile_ids: set[str] = set()
        self._private_ids: dict[bytes, tuple[str, int] | None] = {}
        for tile_id, encoded_auth_key in tiles.items():
            try:
                tile_id_bytes = bytes.fromhex(tile_id)
            except ValueError as err:
                msg = "Tile ID must be eight bytes of hexadecimal"
                raise ValueError(msg) from err
            if len(tile_id_bytes) != 8:
                msg = "Tile ID must be eight bytes of hexadecimal"
                raise ValueError(msg)

            normalized_tile_id = tile_id_bytes.hex()
            self._tile_ids.add(normalized_tile_id)
            auth_key = decode_auth_key(encoded_auth_key)
            identity_data = (tile_id_bytes + b"identity").ljust(32, b"\x00")
            identity_key = hmac.digest(auth_key, identity_data, hashlib.sha256)[:16]

            for counter in range(_PRIVATE_ID_COUNT):
                private_id = _private_id(identity_key, counter)
                if private_id in self._private_ids:
                    # Never attribute a collision to an arbitrary tracker.
                    self._private_ids[private_id] = None
                else:
                    self._private_ids[private_id] = (normalized_tile_id, counter)

    @classmethod
    async def async_from_tiles(cls, tiles: Iterable[TileCloudTile]) -> Self:
        """Build from Tile cloud results without blocking the event loop.

        The lookup is computed once and reused for subsequent scan callbacks.
        Tiles without auth keys cannot be matched by rotating private ID.
        """
        auth_keys = {tile.tile_id: tile.auth_key for tile in tiles if tile.auth_key}
        return await asyncio.to_thread(cls, auth_keys)

    def resolve(self, service_data: bytes) -> TileAdvertisement | None:
        """Match version-0 or version-2 FEED service data to an owned Tile.

        Format: version (one byte), flags (one byte), identity (eight bytes).
        Other versions, unrecognized IDs and collisions are not resolved.
        """
        if len(service_data) < 10:
            return None
        version, flags = service_data[:2]
        advertised_id = service_data[2:10]
        if version == 0:
            tile_id = advertised_id.hex()
            if tile_id not in self._tile_ids:
                return None
            private_id = None
            counter = None
        elif version == 2:
            if (match := self._private_ids.get(advertised_id)) is None:
                return None
            tile_id, counter = match
            private_id = advertised_id
        else:
            return None

        return TileAdvertisement(
            tile_id=tile_id,
            version=version,
            flags=flags,
            connection_policy=_connection_policy(flags),
            private_id=private_id,
            counter=counter,
        )
