"""One EDR collection, ``under_test``, served by each native EDR provider.

Every test of this folder runs once per entry of :data:`PROVIDERS`. An
entry builds the definition of a provider over a small Zarr grid written
by :func:`tests.zarr_fixtures.write_grid`, and the tests ask the served
collection what any client may ask. A new native EDR provider joins the
suite with one entry.

``fastgeoapi.*`` is imported inside the functions, nowhere else.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient
from zarr.storage import WrapperStore

from tests.test_tiles_async_route import _collection, _config
from tests.zarr_fixtures import write_grid

CRS84 = "http://www.opengis.net/def/crs/OGC/1.3/CRS84"
TEMPERATURE = {"label": "Temperature", "unit": "K", "standard_name": "air_temperature"}


def _geozarr(grid: Path, **options: Any) -> dict:
    return {
        "type": "edr",
        "name": "fastgeoapi.provider.geozarr.GeoZarrEdrProvider",
        "data": str(grid),
        "options": {"parameters": {"t2m": TEMPERATURE}, **options},
    }


def _xpublish(grid: Path, **options: Any) -> dict:
    # The provider needs the edr-xpublish extra; without it its cases skip.
    pytest.importorskip("xpublish_edr")
    return {
        **_geozarr(grid, **options),
        "name": "fastgeoapi.provider.xpublish_edr.XpublishEdrProvider",
    }


PROVIDERS: dict[str, Callable[..., dict]] = {
    # zarr-python reading the grid through obstore.
    "geozarr": _geozarr,
    # xpublish-edr selecting from the grid opened with xarray.
    "xpublish": _xpublish,
}


class CountingStore(WrapperStore):
    """A Zarr store that keeps the key of every read, and may act on one.

    Attributes
    ----------
    reads
        The keys read, oldest first.
    on_read
        Called with the key before each read; None to do nothing.
    most_in_flight
        The most ``get`` calls under way at the same time.
    """

    def __init__(self, store: Any, on_read: Callable[[str], None] | None = None) -> None:
        super().__init__(store)
        self.reads: list[str] = []
        self.on_read = on_read
        self.most_in_flight = 0
        self._in_flight = 0

    def _record(self, key: str) -> None:
        self.reads.append(key)
        if self.on_read is not None:
            self.on_read(key)

    async def get(self, key, prototype, byte_range=None):
        self._record(key)
        self._in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self._in_flight)
        try:
            # Let the other reads start before this one goes on.
            await asyncio.sleep(0)
            return await super().get(key, prototype, byte_range)
        finally:
            self._in_flight -= 1

    async def get_partial_values(self, prototype, key_ranges):
        key_ranges = list(key_ranges)
        for key, _ in key_ranges:
            self._record(key)
        return await super().get_partial_values(prototype, key_ranges)

    def get_ranges(self, key, byte_ranges, **kwargs):
        self._record(key)
        return super().get_ranges(key, byte_ranges, **kwargs)


@dataclass
class Contract:
    """The collection ``under_test`` and the provider that serves it.

    Attributes
    ----------
    name
        The entry of :data:`PROVIDERS` under test.
    folder
        The test's own folder.
    grid
        The Zarr group the collection serves.
    definition
        The provider definition of the client opened last.
    client
        A client over the sub-app of that definition, with the HTTP cache on.
    """

    name: str
    folder: Path
    grid: Path
    definition: dict = field(default_factory=dict)
    client: TestClient | None = None
    _stack: ExitStack = field(default_factory=ExitStack)

    @property
    def provider(self) -> Any:
        """The provider instance the route awaits, from the plugin cache."""
        from pygeoapi import plugin

        return plugin.load_plugin("provider", self.definition)

    def build_definition(self, **options: Any) -> dict:
        """Build the entry's definition over the grid.

        Parameters
        ----------
        **options
            The provider options beside the parameters, such as ``max_values``.

        Returns
        -------
        dict
            The provider definition.
        """
        return PROVIDERS[self.name](self.grid, **options)

    def open_client(self, definition: dict) -> TestClient:
        """Open a client over one collection served by ``definition``.

        The client and the definition become the current ones.

        Parameters
        ----------
        definition
            The provider definition of the collection ``under_test``.

        Returns
        -------
        TestClient
            The client, open until :meth:`close`.
        """
        from fastgeoapi.pygeoapi.api_async.caching import HttpCache
        from fastgeoapi.pygeoapi.factory import build_openapi, build_pygeoapi_subapp

        config = _config({"under_test": _collection("Under test", [definition])})
        app = build_pygeoapi_subapp(
            config,
            build_openapi(config),
            http_cache=HttpCache(max_age=300, protected=False, code="contract"),
        )
        client = self._stack.enter_context(TestClient(app, raise_server_exceptions=False))
        self.client, self.definition = client, definition
        return client

    def count_reads(self, on_read: Callable[[str], None] | None = None) -> CountingStore:
        """Route the provider's Zarr reads through a :class:`CountingStore`.

        Parameters
        ----------
        on_read
            Called with the key before each read.

        Returns
        -------
        CountingStore
            The store, whose ``reads`` grow with each read.
        """
        provider = self.provider
        opened = provider.open_zarr_store()
        counting = CountingStore(opened, on_read)
        provider.open_zarr_store = lambda: counting
        return counting

    def build_query(self, kind: str, coords: str, **fields: Any) -> Any:
        """Build a checked query, as the route would hand it to the provider.

        Parameters
        ----------
        kind
            ``position`` or ``area``.
        coords
            The place, as WKT.
        **fields
            The fields to set beside the defaults: ``parameter_names``,
            ``datetime_`` and ``max_values``.

        Returns
        -------
        PositionQuery or AreaQuery
            The query.
        """
        from shapely import wkt

        from fastgeoapi.interfaces.providers import AreaQuery, EdrFormat, PositionQuery

        common = {
            "coords": wkt.loads(coords),
            "parameter_names": (),
            "datetime_": None,
            "crs": CRS84,
            "format_": EdrFormat.COVERAGEJSON.value,
            "max_values": 1_000_000,
            "vendor_params": {},
            **fields,
        }
        if kind == "position":
            return PositionQuery(**common)
        return AreaQuery(**common, resolution_x=None, resolution_y=None)

    def retrieve(self, query: Any) -> Any:
        """Await the provider's ``aretrieve_data`` on the client's event loop.

        Parameters
        ----------
        query
            The checked query.

        Returns
        -------
        RetrievedData or NoDataFound or NotRetrievedData or DataTooLarge
            What the provider returns.
        """
        return self.client.portal.call(self.provider.aretrieve_data, query)

    def get_version(self, query: Any) -> str | None:
        """Await the provider's ``aget_version`` on the client's event loop.

        Parameters
        ----------
        query
            The checked query.

        Returns
        -------
        str or None
            The version of the data.
        """
        return self.client.portal.call(self.provider.aget_version, query)

    def close(self) -> None:
        """Close the clients this contract opened."""
        self._stack.close()


@pytest.fixture(params=list(PROVIDERS))
def contract(request, tmp_path):
    """Serve the collection ``under_test`` with one entry of :data:`PROVIDERS`.

    Parameters
    ----------
    request
        The pytest request, whose ``param`` names the entry.
    tmp_path
        The test's folder, where the grid is written.

    Yields
    ------
    Contract
        The contract, closed after the test.
    """
    contract = Contract(request.param, tmp_path, write_grid(tmp_path / "grid.zarr"))
    contract.open_client(contract.build_definition())
    try:
        yield contract
    finally:
        contract.close()
