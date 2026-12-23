"""Multi-provider object storage behind a structural Protocol (ADR-0003).

Re-exports the public surface: the contracts (``ObjectStore``,
``ObjectMeta``, ``ByteRanges``), the ``ObjectChangedError`` of a
conditional read, the ``RangeCache`` of byte ranges and the
``CachedRanges`` of one object through it, the sync/async
``StorageBridge``, the obstore backend, the ``ObjectRanges`` adapter
and the ``load_store``/``split_source``/``is_remote`` factory helpers.
"""

from __future__ import annotations

from fastgeoapi.provider.storage.base import ObjectChangedError, ObjectMeta, ObjectStore
from fastgeoapi.provider.storage.bridge import StorageBridge
from fastgeoapi.provider.storage.cache import CachedRanges, RangeCache
from fastgeoapi.provider.storage.factory import is_remote, load_store, split_source
from fastgeoapi.provider.storage.obstore_ import ObstoreStore
from fastgeoapi.provider.storage.ranges import ByteRanges, ObjectRanges, SingleFlightRanges

__all__ = [
    "ByteRanges",
    "CachedRanges",
    "ObjectChangedError",
    "ObjectMeta",
    "ObjectRanges",
    "ObjectStore",
    "ObstoreStore",
    "RangeCache",
    "SingleFlightRanges",
    "StorageBridge",
    "is_remote",
    "load_store",
    "split_source",
]
