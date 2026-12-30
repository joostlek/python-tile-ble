"""Tests for resolving Tile private IDs from BLE advertisements."""

from __future__ import annotations

import base64
import threading

import pytest

from tile_ble import (
    TileAdvertisement,
    TileAdvertisementResolver,
    TileCloudTile,
    TileConnectionPolicy,
)
from tile_ble.advertisement import _private_id

AUTH_KEY_B64 = base64.b64encode(bytes(range(16))).decode()
TILE_ID = "0011223344556677"
OTHER_TILE_ID = "5176aabbccdd0102"


@pytest.fixture(scope="module")
def resolver() -> TileAdvertisementResolver:
    """Create the lookup table once for the independent Android vectors."""
    return TileAdvertisementResolver(
        {TILE_ID: AUTH_KEY_B64, OTHER_TILE_ID: AUTH_KEY_B64}
    )


async def test_async_from_tiles_uses_cloud_results_off_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Build the lookup from cloud records without blocking Bluetooth scans."""
    calling_thread = threading.get_ident()
    worker_threads: set[int] = set()

    def record_private_id(identity_key: bytes, counter: int) -> bytes:
        worker_threads.add(threading.get_ident())
        return _private_id(identity_key, counter)

    monkeypatch.setattr("tile_ble.advertisement._private_id", record_private_id)
    cloud_tiles = (
        tile
        for tile in (
            TileCloudTile(TILE_ID, "Backpack", AUTH_KEY_B64),
            TileCloudTile(OTHER_TILE_ID, "Missing key", None),
        )
    )
    resolver = await TileAdvertisementResolver.async_from_tiles(cloud_tiles)
    match = resolver.resolve(bytes.fromhex("0200440bf67ac7f07409"))
    assert match is not None
    assert match.tile_id == TILE_ID
    assert worker_threads
    assert calling_thread not in worker_threads
    assert resolver.resolve(bytes.fromhex("0000" + OTHER_TILE_ID)) is None


@pytest.mark.parametrize(
    ("counter", "private_id"),
    [
        pytest.param(0, "440bf67ac7f07409", id="first"),
        pytest.param(1, "04231e9417297687", id="second"),
        pytest.param(255, "f435cc02e75a42b6", id="before_carry"),
        pytest.param(256, "ea66f0ff867ebf9d", id="after_carry"),
        pytest.param(4096, "64120c8a4e4449e4", id="middle"),
        pytest.param(8639, "cc98402f8b551aae", id="end_of_8640_cycle"),
        pytest.param(8640, "1d994d61324e1fff", id="inclusive_last"),
    ],
)
def test_android_v2_private_id_vectors(
    resolver: TileAdvertisementResolver, counter: int, private_id: str
) -> None:
    """Match APK-derived HMAC vectors, including little-endian carry."""
    data = bytes.fromhex("0200" + private_id)
    assert resolver.resolve(data) == TileAdvertisement(
        tile_id=TILE_ID,
        version=2,
        flags=0,
        connection_policy=TileConnectionPolicy.DEFAULT,
        private_id=bytes.fromhex(private_id),
        counter=counter,
    )


def test_distinguishes_tiles_using_same_auth_key(
    resolver: TileAdvertisementResolver,
) -> None:
    """The stable Tile ID is part of the derivation."""
    match = resolver.resolve(bytes.fromhex("020035e60b6c183a1f6a"))
    assert match is not None
    assert match.tile_id == OTHER_TILE_ID
    assert match.counter == 0


def test_static_identity_is_only_accepted_for_owned_tiles(
    resolver: TileAdvertisementResolver,
) -> None:
    """Version-0 advertisements contain the permanent ID directly."""
    match = resolver.resolve(bytes.fromhex("0000" + TILE_ID))
    assert match == TileAdvertisement(
        tile_id=TILE_ID,
        version=0,
        flags=0,
        connection_policy=TileConnectionPolicy.DEFAULT,
        private_id=None,
        counter=None,
    )
    assert resolver.resolve(bytes.fromhex("0000ffffffffffffffff")) is None


@pytest.mark.parametrize(
    ("flags", "policy"),
    [
        pytest.param(0x00, TileConnectionPolicy.DEFAULT, id="default"),
        pytest.param(0x01, TileConnectionPolicy.URGENT, id="urgent"),
        pytest.param(0x31, TileConnectionPolicy.URGENT, id="urgent_precedes_separated"),
        pytest.param(0x30, TileConnectionPolicy.SEPARATED, id="separated"),
        pytest.param(0x02, TileConnectionPolicy.DISCOURAGED, id="discouraged"),
        pytest.param(0x04, TileConnectionPolicy.NEVER, id="never"),
        pytest.param(0x06, TileConnectionPolicy.DEFAULT, id="both_flags"),
    ],
)
def test_android_connection_policy_flags(
    resolver: TileAdvertisementResolver, flags: int, policy: TileConnectionPolicy
) -> None:
    """Connection policy preserves the precedence used by Tile Android."""
    match = resolver.resolve(bytes([0, flags]) + bytes.fromhex(TILE_ID))
    assert match is not None
    assert match.connection_policy is policy
    assert match.flags == flags


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b"\x02", id="short"),
        pytest.param(bytes.fromhex("0200440bf67ac7f074"), id="truncated"),
        pytest.param(bytes.fromhex("0100440bf67ac7f07409"), id="v1"),
        pytest.param(bytes.fromhex("0300440bf67ac7f07409"), id="future_version"),
        pytest.param(bytes.fromhex("02000000000000000000"), id="unknown_private_id"),
    ],
)
def test_rejects_unrecognized_advertisements(
    resolver: TileAdvertisementResolver, data: bytes
) -> None:
    """No guesses for unsupported formats or malformed payloads."""
    assert resolver.resolve(data) is None


def test_extra_service_data_does_not_change_identity(
    resolver: TileAdvertisementResolver,
) -> None:
    """Identity lives in bytes 2..9 regardless of later fields."""
    assert resolver.resolve(bytes.fromhex("0200440bf67ac7f07409ffee")) is not None


def test_empty_account() -> None:
    """No Tile IDs or auth keys means no owned Tiles can match."""
    resolver = TileAdvertisementResolver({})
    assert resolver.resolve(bytes.fromhex("0000" + TILE_ID)) is None
    assert resolver.resolve(bytes.fromhex("0200440bf67ac7f07409")) is None


@pytest.mark.parametrize(
    ("tile_id", "auth_key"),
    [
        pytest.param("not-hex", AUTH_KEY_B64, id="invalid_tile_id"),
        pytest.param("1234", AUTH_KEY_B64, id="short_tile_id"),
        pytest.param(TILE_ID, "not-base64", id="invalid_key"),
        pytest.param(TILE_ID, base64.b64encode(b"short").decode(), id="short_key"),
    ],
)
def test_invalid_owner_credential_data(tile_id: str, auth_key: str) -> None:
    """Invalid identity/key materials are rejected at construction."""
    with pytest.raises(ValueError, match=r"Tile ID|Auth key"):
        TileAdvertisementResolver({tile_id: auth_key})


def test_ambiguous_private_id_collision(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never attribute identical private IDs to different trackers."""
    monkeypatch.setattr(
        "tile_ble.advertisement._private_id",
        lambda _identity_key, _counter: b"\x42" * 8,
    )
    resolver = TileAdvertisementResolver(
        {TILE_ID: AUTH_KEY_B64, OTHER_TILE_ID: AUTH_KEY_B64}
    )
    assert resolver.resolve(b"\x02\x00" + b"\x42" * 8) is None
