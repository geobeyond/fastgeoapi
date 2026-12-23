"""Storage layer contracts (ADR-0003): structural Protocol.

Any object with the operations is a valid backend — the Protocol is the
type that circulates in the config loader, providers and tests. Ranged
reads joined the contract with ADR-0010.
"""

import dataclasses
from datetime import UTC, datetime

import pytest

from fastgeoapi.provider.storage.base import ObjectMeta, ObjectStore


class _FakeStore:
    """In-memory backend: satisfies the Protocol by structure, not inheritance."""

    def __init__(self, objects: dict[str, bytes]):
        self._objects = objects

    def get(self, path: str) -> bytes:
        return self._objects[path]

    async def aget(self, path: str) -> bytes:
        return self._objects[path]

    def head(self, path: str) -> ObjectMeta:
        data = self._objects[path]
        return ObjectMeta(
            path=path,
            size=len(data),
            etag=str(hash(data)),
            last_modified=datetime.now(UTC),
        )

    async def ahead(self, path: str) -> ObjectMeta:
        return self.head(path)

    def put(self, path: str, data: bytes) -> None:
        self._objects[path] = data

    async def aput(self, path: str, data: bytes) -> None:
        self._objects[path] = data

    def list_keys(self, prefix: str = "") -> list[str]:
        return [key for key in self._objects if key.startswith(prefix)]

    def list_entries(self, prefix: str = "") -> list[ObjectMeta]:
        return [self.head(key) for key in self.list_keys(prefix)]

    async def alist_entries(self, prefix: str = "") -> list[ObjectMeta]:
        return self.list_entries(prefix)

    def delete(self, path: str) -> None:
        self._objects.pop(path, None)

    async def adelete(self, path: str) -> None:
        self.delete(path)

    def get_range(self, path: str, offset: int, length: int, *, if_match=None) -> bytes:
        return self._objects[path][offset : offset + length]

    async def aget_range(self, path: str, offset: int, length: int, *, if_match=None) -> bytes:
        return self.get_range(path, offset, length)

    def get_ranges(self, path: str, ranges) -> list[bytes]:
        return [self.get_range(path, offset, length) for offset, length in ranges]

    async def aget_ranges(self, path: str, ranges) -> list[bytes]:
        return self.get_ranges(path, ranges)


def test_structural_conformance_is_runtime_checkable():
    store = _FakeStore({"cfg.yml": b"server: {}"})
    assert isinstance(store, ObjectStore)


def test_non_conforming_object_is_rejected():
    assert not isinstance(object(), ObjectStore)


def test_meta_is_immutable():
    meta = ObjectMeta(path="x", size=1, etag=None, last_modified=None)
    with pytest.raises(dataclasses.FrozenInstanceError):
        meta.etag = "nuovo"  # ty: ignore[invalid-assignment]


class _ReaderOnly:
    """Reads only, no write and no listing: NOT a valid backend anymore."""

    def get(self, path: str) -> bytes:
        return b""

    async def aget(self, path: str) -> bytes:
        return b""

    def head(self, path: str) -> ObjectMeta:
        return ObjectMeta(path=path, size=0, etag=None, last_modified=None)

    async def ahead(self, path: str) -> ObjectMeta:
        return self.head(path)


def test_protocol_requires_write_primitives():
    """ADR-0005 follow-up: the openapi artifact needs ``put``/``aput``."""
    assert not isinstance(_ReaderOnly(), ObjectStore)


def test_protocol_requires_delete_and_listing_with_metadata():
    """The range cache deletes its entries and lists them with size and date."""
    older = type(
        "_Older",
        (),
        {
            name: getattr(_FakeStore, name)
            for name in dir(_FakeStore)
            if not name.startswith("_") and name not in {"delete", "adelete", "entries", "aentries"}
        },
    )
    assert not isinstance(older(), ObjectStore)
