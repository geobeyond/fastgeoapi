"""The PMTiles provider reads a remote archive through the range cache."""

import dataclasses
import gzip

import pytest

from tests.loop_guard import loop_guard
from tests.pmtiles_fixtures import TILE_BYTES, leafy_archive, write_archive
from tests.range_cache_fixtures import BrokenStore, Clock, CountingStore, memory_store, range_cache

DATA = "s3://bucket/tiles/roads.pmtiles"
KEY = "roads.pmtiles"


def _archive(path, tiles):
    return write_archive(path, tiles).read_bytes()


def _provider(origin, cache, zoom=(0, 1)):
    from fastgeoapi.provider.pmtiles import PMTilesProvider
    from fastgeoapi.provider.storage import CachedRanges

    provider = PMTilesProvider(
        {
            "type": "tile",
            "name": "fastgeoapi.provider.pmtiles.PMTilesProvider",
            "data": DATA,
            "options": {"zoom": {"min": zoom[0], "max": zoom[1]}, "schemes": ["WebMercatorQuad"]},
            "format": {"name": "pbf", "mimetype": "application/vnd.mapbox-vector-tile"},
        }
    )
    provider.cached_ranges = CachedRanges(origin, KEY, cache, source=DATA)
    return provider


@pytest.fixture
def origin(tmp_path):
    store = CountingStore(memory_store())
    store.put(KEY, _archive(tmp_path / "v1.pmtiles", {(0, 0, 0): TILE_BYTES(0, 0, 0)}))
    return store


@pytest.mark.asyncio
async def test_a_restarted_provider_serves_its_tiles_without_reading_the_archive(origin):
    cache_store = memory_store()
    first_cache, second_cache = range_cache(cache_store), range_cache(cache_store)

    assert await _provider(origin, first_cache).aget_tiles(z=0, x=0, y=0) == b"tile 0/0/0"
    reads = len(origin.range_reads)
    # A new process: nothing in memory, the same cache on disk.
    assert await _provider(origin, second_cache).aget_tiles(z=0, x=0, y=0) == b"tile 0/0/0"

    assert len(origin.range_reads) == reads
    await first_cache.drain()
    await second_cache.drain()


def test_the_sync_face_reads_through_the_cache_too(origin):
    cache_store = memory_store()

    assert _provider(origin, range_cache(cache_store)).get_tiles(z=0, x=0, y=0) == b"tile 0/0/0"
    reads = len(origin.range_reads)
    assert _provider(origin, range_cache(cache_store)).get_tiles(z=0, x=0, y=0) == b"tile 0/0/0"

    assert len(origin.range_reads) == reads


def test_two_threads_open_one_version_once(origin):
    import threading
    import time
    from unittest.mock import patch

    from fastgeoapi.provider import pmtiles

    provider = _provider(origin, range_cache(memory_store()))
    opened = []
    real = pmtiles.open_archive

    def slow_open(leaves):
        opened.append(threading.get_ident())
        time.sleep(0.2)  # long enough for the other thread to reach the check
        return real(leaves)

    start = threading.Barrier(2)
    tiles = []

    def find_first_tile():
        start.wait()
        tiles.append(provider.get_tiles(z=0, x=0, y=0))

    with patch.object(pmtiles, "open_archive", side_effect=slow_open):
        threads = [threading.Thread(target=find_first_tile) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert tiles == [b"tile 0/0/0", b"tile 0/0/0"]
    assert len(opened) == 1


@pytest.mark.asyncio
async def test_an_archive_rewritten_in_place_is_opened_again(origin, tmp_path):
    clock = Clock()
    cache = range_cache(memory_store(), clock=clock)
    provider = _provider(origin, cache)
    assert await provider.aget_tiles(z=0, x=0, y=0) == b"tile 0/0/0"

    origin.put(KEY, _archive(tmp_path / "v2.pmtiles", {(0, 0, 0): gzip.compress(b"new 0/0/0")}))
    clock.now += 301

    assert await provider.aget_tiles(z=0, x=0, y=0) == b"new 0/0/0"
    await cache.drain()


class NoEtag(CountingStore):
    """A store without ETags, like some HTTP servers."""

    def head(self, path):
        return dataclasses.replace(super().head(path), etag=None)

    async def ahead(self, path):
        return dataclasses.replace(await super().ahead(path), etag=None)


@pytest.mark.asyncio
async def test_an_archive_without_etag_rewritten_in_place_is_opened_again(tmp_path):
    origin = NoEtag(memory_store())
    origin.put(KEY, _archive(tmp_path / "v1.pmtiles", {(0, 0, 0): TILE_BYTES(0, 0, 0)}))
    clock = Clock()
    cache = range_cache(memory_store(), clock=clock)
    provider = _provider(origin, cache)
    assert await provider.aget_tiles(z=0, x=0, y=0) == b"tile 0/0/0"
    assert provider.get_tiles(z=0, x=0, y=0) == b"tile 0/0/0"

    # Other offsets and a tile that only the new archive has.
    v2 = {
        (0, 0, 0): gzip.compress(b"a longer new tile 0/0/0"),
        (1, 0, 0): TILE_BYTES(1, 0, 0),
        (1, 1, 1): TILE_BYTES(1, 1, 1),
    }
    origin.put(KEY, _archive(tmp_path / "v2.pmtiles", v2))
    clock.now += 301

    assert await provider.aget_tiles(z=0, x=0, y=0) == b"a longer new tile 0/0/0"
    assert provider.get_tiles(z=1, x=1, y=1) == b"tile 1/1/1"
    await cache.drain()


@pytest.mark.asyncio
async def test_a_read_that_finds_the_archive_changed_is_tried_again_on_the_new_one(tmp_path):
    origin = CountingStore(memory_store())
    tiles = {(1, 0, 0): TILE_BYTES(1, 0, 0), (1, 1, 0): TILE_BYTES(1, 1, 0)}
    origin.put(KEY, _archive(tmp_path / "v1.pmtiles", tiles))
    cache = range_cache(memory_store())
    provider = _provider(origin, cache)
    assert await provider.aget_tiles(z=1, x=0, y=0) == b"tile 1/0/0"

    newer = {(1, 0, 0): gzip.compress(b"new 1/0/0"), (1, 1, 0): gzip.compress(b"new 1/1/0")}
    origin.put(KEY, _archive(tmp_path / "v2.pmtiles", newer))

    # Within the TTL the old version is still trusted: the tile not read yet misses,
    # its read finds the archive changed, and the provider opens the new one.
    assert await provider.aget_tiles(z=1, x=1, y=0) == b"new 1/1/0"
    await cache.drain()


@pytest.mark.asyncio
async def test_a_broken_cache_store_still_serves_the_tiles(origin):
    provider = _provider(origin, range_cache(BrokenStore()))

    assert await provider.aget_tiles(z=0, x=0, y=0) == b"tile 0/0/0"


@pytest.mark.asyncio
async def test_a_cold_tile_under_a_leaf_blocks_nothing_on_the_loop(tmp_path):
    """Opening the archive, reading a leaf and the tile, and filling the cache are all awaited."""
    from loguru import logger

    from fastgeoapi.provider.storage import RangeCache, load_store

    (tmp_path / "origin").mkdir()
    leafy_archive(tmp_path / "origin" / KEY)
    cache = RangeCache.at(str(tmp_path / "ranges"), max_bytes=16 << 20)
    provider = _provider(load_store(str(tmp_path / "origin")), cache, zoom=(0, 8))
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(str(message)), level="WARNING")
    try:
        with loop_guard():
            tile = await provider.aget_tiles(z=8, x=10, y=70)
            content = await provider.source.acontent()
            await cache.drain()
    finally:
        logger.remove(sink)

    assert tile == b"tile 8/10/70"
    assert (content.min_zoom, content.max_zoom) == (8, 8)
    # The cache turns its own store's errors into warnings, a blocking call included.
    assert [message for message in messages if "range cache" in message] == []
