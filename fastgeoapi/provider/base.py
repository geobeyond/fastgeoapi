"""The async surface fastgeoapi adds beside pygeoapi's provider contract (ADR-0010).

pygeoapi's contract is synchronous and lives in its root classes
(``BaseProvider``, ``BaseTileProvider``): the API layer reads attributes
off the instance and calls the sync methods from a threadpool. This
module does not import pygeoapi. It adds the async part only, and the
concrete provider pairs the two::

    class TilesProvider(AsyncProviderMixin, StorageBackedMixin, BaseTileProvider):
        native_async = True

The mixin must come FIRST in the bases: pygeoapi's roots never call
``super().__init__``, so placed after them its ``__init__`` would not run
and ``provider_def`` would never be captured.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable, Coroutine
from datetime import timedelta
from functools import cached_property
from typing import Any, ClassVar

from fastgeoapi.provider.storage import (
    CachedRanges,
    ObjectRanges,
    ObjectStore,
    RangeCache,
    is_remote,
    load_store,
    split_source,
)
from fastgeoapi.provider.storage import cache as range_caches


class AsyncProviderMixin:
    """The async part, and nothing else.

    ``native_async`` is a declaration, never an inspection: a provider
    that awaits its I/O for real sets it to ``True`` and writes the async
    twins (``a`` + the sync method's name: ``aget_tiles``, ``aquery``).
    Everyone else keeps the default and is served through a thread by
    :func:`async_view`.
    """

    native_async: ClassVar[bool] = False

    def __init__(self, provider_def: dict, *args: Any, **kwargs: Any) -> None:
        self.provider_def = provider_def
        # Cooperative by design: the next class in the MRO is the pygeoapi
        # root, which takes `provider_def`. ty only sees `object` here.
        super().__init__(provider_def, *args, **kwargs)  # ty: ignore[too-many-positional-arguments]

    async def run_sync(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        """Run a blocking callable in the default executor and await its result."""
        return await asyncio.to_thread(fn, *args, **kwargs)


class AsyncView:
    """An awaitable face over any provider, native or not.

    ``await async_view(p).get_tiles(...)`` resolves to ``p.aget_tiles``
    when ``p`` declares ``native_async`` and has the twin, and to
    ``asyncio.to_thread(p.get_tiles, ...)`` otherwise. Signatures are the
    synchronous ones, one to one. Works on providers that never saw the
    mixin: ``native_async`` is read with a default.
    """

    def __init__(self, provider: Any) -> None:
        self._provider = provider

    @property
    def native(self) -> bool:
        """Whether the provider declared itself natively asynchronous."""
        return bool(getattr(self._provider, "native_async", False))

    def __getattr__(self, name: str) -> Callable[..., Coroutine[Any, Any, Any]]:
        """The coroutine for ``name``: the provider's twin, or its sync method in a thread."""
        if name.startswith("_"):
            raise AttributeError(name)
        if self.native:
            twin = getattr(self._provider, f"a{name}", None)
            if twin is not None:
                return twin
        sync = getattr(self._provider, name)

        async def call(*args: Any, **kwargs: Any) -> Any:
            return await asyncio.to_thread(sync, *args, **kwargs)

        call.__name__ = f"a{name}"
        return call


def async_view(provider: Any) -> AsyncView:
    """The awaitable face of ``provider``; see :class:`AsyncView`."""
    return AsyncView(provider)


class StorageBackedMixin:
    """A store and byte ranges for the provider's ``data`` URL, via the storage layer.

    Reads ``data`` and ``store_options`` from the ``provider_def`` that
    :class:`AsyncProviderMixin` captured: pygeoapi's roots do not keep the
    definition, and ``store_options`` is not one of the attributes they
    set. No provider imports obstore (ADR-0003).
    """

    @cached_property
    def store(self) -> ObjectStore:
        """The object store for the directory or bucket prefix holding ``data``."""
        provider_def = self._captured_provider_def()
        base, _ = split_source(provider_def["data"])
        return load_store(base, provider_def.get("store_options"))

    def byte_ranges(self) -> ObjectRanges:
        """Ranged reads over the ``data`` object itself."""
        return ObjectRanges(self.store, self.object_key)

    def range_cache(self) -> RangeCache | None:
        """Cache for ranged reads of ``data``; None for local data or ``range_cache: false``."""
        provider_def = self._captured_provider_def()
        options = provider_def.get("options") or {}
        if not options.get("range_cache", True) or not is_remote(provider_def["data"]):
            return None
        return range_caches.default_range_cache()

    @cached_property
    def cached_ranges(self) -> CachedRanges | None:
        """Cached, versioned ranged reads of ``data``, when the range cache applies."""
        cache = self.range_cache()
        if cache is None:
            return None
        data = self._captured_provider_def()["data"]
        return CachedRanges(self.store, self.object_key, cache, source=data)

    @property
    def native_store(self) -> Any:
        """The library-level store object, for libraries that read through obstore themselves.

        async-tiff is the model: it takes an obstore store and the key of
        the object and performs its own ranged reads. When the backend
        exposes no such object the store itself is returned.
        """
        return getattr(self.store, "backend", self.store)

    @property
    def object_key(self) -> str:
        """The key of the ``data`` object within :attr:`store`."""
        _, key = split_source(self._captured_provider_def()["data"])
        return key

    def signed_url(self, expires_in: timedelta) -> str:
        """A presigned URL of the ``data`` object, for a reader outside this process.

        The reader fetches the object over HTTP with the URL alone, and the
        credentials stay with the store.
        """
        sign = getattr(self.store, "sign", None)
        if sign is None:
            raise TypeError(f"{type(self.store).__name__} cannot sign URLs")
        return sign(self.object_key, expires_in)

    def definition_digest(self) -> str:
        """A digest of the provider's definition: any option that shapes the output changes it.

        The definition may carry credentials in ``store_options``; only the
        digest leaves this method.
        """
        definition = json.dumps(self._captured_provider_def(), sort_keys=True, default=str)
        return hashlib.sha256(definition.encode()).hexdigest()[:16]

    async def adata_version(self) -> str | None:
        """The version of the ``data`` object, the same in every process; None when unknown.

        A remote object read through the range cache has the ETag the cache
        knows, checked again behind the request once its TTL has passed. A
        remote object read without the cache has none: a HEAD for every
        request would cost more than the cache saves. A local file has its
        size and modification time, since its ETag names the inode, which
        differs from machine to machine.
        """
        cached = self.cached_ranges
        if cached is not None:
            return (await cached.ameta_without_waiting()).etag
        if is_remote(self._captured_provider_def()["data"]):
            return None
        meta = await self.store.ahead(self.object_key)
        modified = meta.last_modified.isoformat() if meta.last_modified is not None else ""
        return f"{meta.size}:{modified}"

    def _captured_provider_def(self) -> dict:
        provider_def = getattr(self, "provider_def", None)
        if provider_def is None:
            raise TypeError(
                f"{type(self).__name__}: provider_def was not captured. Put AsyncProviderMixin "
                "first in the bases, before the pygeoapi root class, which does not call "
                "super().__init__()."
            )
        return provider_def
