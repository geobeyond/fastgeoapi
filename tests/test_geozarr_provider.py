"""The GeoZarr EDR provider: the grids it refuses, and the ones it reads another way."""

import asyncio
import base64
import json
import struct
import threading
from datetime import UTC, datetime

import numpy as np
import pytest
import zarr
from pygeoapi.provider.base import ProviderGenericError
from shapely import wkt
from zarr.abc.store import RangeByteRequest
from zarr.core.array import AsyncArray
from zarr.core.buffer import default_buffer_prototype
from zarr.storage import MemoryStore

from fastgeoapi.interfaces.providers import PositionQuery, RetrievedData
from fastgeoapi.provider import geozarr
from fastgeoapi.provider.geozarr import GeoZarrEdrProvider, GridAxes, LimitedStore
from tests.zarr_fixtures import compute_value, find_cell_centre, write_grid

CRS84 = "http://www.opengis.net/def/crs/OGC/1.3/CRS84"
POINT = "POINT(10.27 40.13)"


def _provider(grid, **options) -> GeoZarrEdrProvider:
    return GeoZarrEdrProvider(
        {
            "type": "edr",
            "name": "fastgeoapi.provider.geozarr.GeoZarrEdrProvider",
            "data": str(grid),
            "options": {"parameters": {"t2m": {"label": "Temperature", "unit": "K"}}, **options},
        }
    )


def _build_query(point: str = POINT) -> PositionQuery:
    return PositionQuery(
        coords=wkt.loads(point),
        parameter_names=(),
        datetime_=None,
        crs=CRS84,
        format_="CoverageJSON",
        max_values=1_000,
        vendor_params={},
    )


def _retrieve(provider: GeoZarrEdrProvider, point: str = POINT):
    return asyncio.run(provider.aretrieve_data(_build_query(point)))


def _change_attributes(grid, name: str = "", **attributes) -> None:
    metadata = grid / name / "zarr.json"
    document = json.loads(metadata.read_text())
    for key, value in attributes.items():
        if value is None:
            document["attributes"].pop(key, None)
        else:
            document["attributes"][key] = value
    metadata.write_text(json.dumps(document))


@pytest.fixture
def grid(tmp_path):
    return write_grid(tmp_path / "grid.zarr")


@pytest.mark.parametrize(
    ("name", "attributes", "message"),
    [
        ("", {"proj:code": "EPSG:3857"}, "not in EPSG:4326"),
        ("", {"spatial:transform": [0.1, 0.01, 10.0, 0.0, -0.1, 40.4]}, "not a regular grid"),
        ("t", {"calendar": "noleap"}, "noleap calendar"),
        ("t", {"units": "months since 2026-01-01"}, "units"),
        ("t2m", {"scale_factor": "0.01"}, "scale_factor of t2m"),
    ],
)
def test_a_grid_it_cannot_read_is_refused_on_the_first_query(grid, name, attributes, message):
    provider = _provider(grid)
    _change_attributes(grid, name, **attributes)

    with pytest.raises(ProviderGenericError, match=message):
        _retrieve(provider)


def test_a_parameter_missing_from_the_group_is_refused(grid):
    provider = _provider(grid, parameters={"d2m": {"label": "Dew point", "unit": "K"}})

    with pytest.raises(ProviderGenericError, match="no array d2m"):
        _retrieve(provider)


def test_the_coordinate_arrays_give_the_grid_without_a_transform(grid):
    _change_attributes(grid, **{"spatial:transform": None})

    # Near the north-west corner of the cell of row 2 and column 2.
    retrieved = _retrieve(_provider(grid), "POINT(10.21 40.19)")

    assert isinstance(retrieved, RetrievedData)
    coverage = json.loads(retrieved.content)
    assert coverage["ranges"]["t2m"]["values"] == [compute_value(t, 2, 2) for t in range(3)]
    assert coverage["domain"]["axes"]["x"]["values"] == [pytest.approx(find_cell_centre(2, 2)[0])]


def test_a_numeric_fill_value_is_null_and_a_text_one_is_ignored(grid):
    _change_attributes(grid, "t2m", _FillValue=compute_value(1, 2, 2))
    assert json.loads(_retrieve(_provider(grid)).content)["ranges"]["t2m"]["values"] == [
        compute_value(0, 2, 2),
        None,
        compute_value(2, 2, 2),
    ]
    # xarray writes the NaN fill of a float array as base64 text.
    _change_attributes(grid, "t2m", _FillValue="AAAAAAAA+H8=")
    values = json.loads(_retrieve(_provider(grid)).content)["ranges"]["t2m"]["values"]
    assert None not in values


def test_a_base64_fill_value_written_by_xarray_is_null(grid):
    fill = base64.standard_b64encode(struct.pack("<d", compute_value(1, 2, 2))).decode()
    _change_attributes(grid, "t2m", _FillValue=fill)

    values = json.loads(_retrieve(_provider(grid)).content)["ranges"]["t2m"]["values"]

    assert values == [compute_value(0, 2, 2), None, compute_value(2, 2, 2)]


@pytest.mark.parametrize(
    "options",
    [
        {"parameters": {}},
        {"parameters": {"t2m": {"label": "Temperature"}}},
        {"max_values": 0},
    ],
)
def test_options_it_cannot_use_are_refused_when_it_is_built(grid, options):
    with pytest.raises(ValueError):
        _provider(grid, **options)


def test_the_capabilities_come_from_the_options_without_reading_the_data(tmp_path):
    provider = _provider(tmp_path / "missing.zarr", max_values=10)

    assert [p.name for p in provider.capabilities.parameters] == ["t2m"]
    assert provider.limits.max_values == 10


def test_the_coverage_is_encoded_in_a_worker_thread(grid, monkeypatch):
    provider = _provider(grid)
    original = provider.run_sync
    calls = []

    async def recording(fn, /, *args, **kwargs):
        def traced(*args, **kwargs):
            calls.append((fn.__name__, threading.get_ident()))
            return fn(*args, **kwargs)

        return await original(traced, *args, **kwargs)

    monkeypatch.setattr(provider, "run_sync", recording)

    assert isinstance(_retrieve(provider), RetrievedData)
    assert [name for name, _ in calls] == ["encode_coverage"]
    assert calls[0][1] != threading.get_ident()


def test_float32_values_keep_their_float32_digits(grid):
    t2m = zarr.open_group(str(grid), mode="r+")["t2m"]
    assert isinstance(t2m, zarr.Array)
    t2m[0, 2, 2] = 8.081421

    content = _retrieve(_provider(grid)).content

    assert b"8.081421," in content
    assert b"8.0814208984375" not in content


def _count_opens(provider: GeoZarrEdrProvider, monkeypatch) -> list[int]:
    opened = []
    original = provider.open_zarr_store

    def counting():
        opened.append(1)
        return original()

    monkeypatch.setattr(provider, "open_zarr_store", counting)
    return opened


def test_an_unversioned_grid_is_opened_again_after_its_ttl(grid, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(geozarr, "monotonic", lambda: clock[0])
    provider = _provider(grid, metadata_ttl_seconds=300)

    async def read_no_version(query):
        return None

    monkeypatch.setattr(provider, "aget_version", read_no_version)
    opened = _count_opens(provider, monkeypatch)

    _retrieve(provider)
    clock[0] += 300
    _retrieve(provider)
    assert len(opened) == 1
    clock[0] += 1
    _retrieve(provider)
    assert len(opened) == 2


def test_a_versioned_grid_is_opened_again_after_its_ttl(grid, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(geozarr, "monotonic", lambda: clock[0])
    provider = _provider(grid, metadata_ttl_seconds=300)
    # The first query learns the coordinate arrays the version covers.
    _retrieve(provider)
    opened = _count_opens(provider, monkeypatch)

    _retrieve(provider)
    clock[0] += 300
    _retrieve(provider)
    assert len(opened) == 1
    clock[0] += 1
    _retrieve(provider)
    assert len(opened) == 2


def _read_version(provider: GeoZarrEdrProvider) -> str | None:
    return asyncio.run(provider.aget_version(_build_query()))


def test_a_changed_parameter_definition_changes_the_version(grid):
    original = _read_version(_provider(grid))

    changed = GeoZarrEdrProvider(
        {
            "type": "edr",
            "name": "fastgeoapi.provider.geozarr.GeoZarrEdrProvider",
            "data": str(grid),
            "options": {"parameters": {"t2m": {"label": "Air temperature", "unit": "K"}}},
        }
    )

    assert _read_version(changed) != original


def test_a_changed_time_array_changes_the_version_once_the_group_is_open(grid):
    provider = _provider(grid)
    _retrieve(provider)
    opened = _read_version(provider)

    _change_attributes(grid, "t", units="hours since 2026-01-01")

    assert _read_version(provider) != opened


def test_the_version_covers_the_coordinate_arrays_from_the_second_query(grid, monkeypatch):
    provider = _provider(grid)
    opened = _count_opens(provider, monkeypatch)

    first = _retrieve(provider)
    second = _retrieve(provider)
    third = _retrieve(provider)

    assert first.version is None
    assert len(opened) == 2
    assert second.version is not None
    assert second.version == third.version


def test_a_group_rewritten_while_it_opens_again_has_no_version(grid, monkeypatch):
    provider = _provider(grid)
    _retrieve(provider)
    _retrieve(provider)
    # A new title changes the version, so the next query opens the group again.
    _change_attributes(grid, title="Rewritten")
    original = provider._aread_grid

    async def rewrite_after_reading(version):
        opened = await original(version)
        _change_attributes(grid, "t", units="hours since 2026-01-01")
        return opened

    monkeypatch.setattr(provider, "_aread_grid", rewrite_after_reading)
    during = _retrieve(provider)
    monkeypatch.setattr(provider, "_aread_grid", original)
    opened = _count_opens(provider, monkeypatch)
    after = _retrieve(provider)

    assert during.version is None
    assert len(opened) == 1
    assert after.version is not None
    # The steps are now hours, not days.
    times = json.loads(after.content)["domain"]["axes"]["t"]["values"]
    assert times[1] == "2026-01-01T01:00:00Z"


@pytest.mark.parametrize("options", [{"max_concurrent_reads": 0}, {"metadata_ttl_seconds": -1}])
def test_read_options_it_cannot_use_are_refused(grid, options):
    with pytest.raises(ValueError):
        _provider(grid, **options)


def test_points_select_only_their_cells_at_each_step(tmp_path, monkeypatch):
    grid = write_grid(tmp_path / "grid.zarr", cell_chunks=(1, 1))
    shapes = []
    for method in ("get_orthogonal_selection", "get_coordinate_selection"):
        original = getattr(AsyncArray, method)

        async def recording(self, *args, _original=original, **kwargs):
            selected = await _original(self, *args, **kwargs)
            shapes.append(np.asarray(selected).shape)
            return selected

        monkeypatch.setattr(AsyncArray, method, recording)
    # Three points in two cells, at opposite corners of the grid.
    points = "MULTIPOINT((10.07 40.38),(10.41 40.02),(10.08 40.37))"

    retrieved = _retrieve(_provider(grid), points)

    assert isinstance(retrieved, RetrievedData)
    assert shapes == [(3, 2)]


class SlowStore(MemoryStore):
    """A memory store that counts the reads under way at once."""

    def __init__(self) -> None:
        super().__init__()
        self.in_flight = 0
        self.peak = 0

    async def get(self, key, prototype=None, byte_range=None):
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            await asyncio.sleep(0.01)
            return await super().get(key, prototype, byte_range)
        finally:
            self.in_flight -= 1


def test_each_range_of_one_key_waits_for_the_semaphore():
    async def read_ranges() -> int:
        store = SlowStore()
        await store.set("shard", default_buffer_prototype().buffer.from_bytes(bytes(1000)))
        semaphore = asyncio.Semaphore(2)
        limited = LimitedStore(store, lambda: semaphore)
        ranges = [RangeByteRequest(start, start + 1) for start in range(0, 1000, 50)]
        async for _ in limited.get_ranges(
            "shard", ranges, prototype=default_buffer_prototype(), max_gap_bytes=0
        ):
            pass
        return store.peak

    assert asyncio.run(read_ranges()) == 2


def test_returned_times_keep_their_fractional_seconds():
    axes = GridAxes(
        version=None,
        transform=(0.1, 0.0, 10.0, 0.0, -0.1, 40.4),
        height=1,
        width=1,
        times=(datetime(2026, 1, 1, 0, 0, 0, 500000, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC)),
        coordinates=("t", "y", "x"),
        opened_at=0.0,
    )

    assert axes.encode_times([0, 1]) == ["2026-01-01T00:00:00.500000Z", "2026-01-01T00:00:00Z"]
