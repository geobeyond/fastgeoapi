"""EDR position and area queries over a GeoZarr group, read with zarr-python through obstore.

The group holds one array per parameter on ``[time, y, x]``, a regular
longitude/latitude grid in EPSG:4326 described by the ``spatial:transform``
attribute or by its ``x`` and ``y`` coordinate arrays, and a time array with
CF ``units`` and ``calendar``. Answers are CoverageJSON.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import math
import re
import struct
import weakref
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import cached_property
from pathlib import Path
from time import monotonic
from typing import Any, ClassVar, assert_never

import numpy as np
import shapely
from pygeoapi.provider.base import (
    ProviderGenericError,
    ProviderNoDataError,
    ProviderQueryError,
)
from pygeoapi.provider.base_edr import BaseEDRProvider
from shapely.geometry import MultiPoint, Point
from zarr.abc.store import Store
from zarr.api.asynchronous import open_group
from zarr.storage import ObjectStore as ZarrObjectStore
from zarr.storage import WrapperStore

from app.interfaces.ogc import OGC_CRS_CRS84
from app.interfaces.providers import (
    AreaQuery,
    DataTooLarge,
    EdrCapabilities,
    EdrFormat,
    EdrLimits,
    EdrParameter,
    EdrQuery,
    NoDataFound,
    PositionQuery,
    RetrievedData,
)
from app.provider.base import AsyncProviderMixin, StorageBackedMixin
from app.provider.storage import ObjectStore, is_remote, load_store
from app.schemas.temporal import TimeInterval, parse_ogc_datetime

GEOGRAPHIC_CODES = frozenset({"EPSG:4326", "OGC:CRS84"})
CALENDARS = frozenset({"proleptic_gregorian", "standard", "gregorian"})
METADATA_KEY = "zarr.json"
SYNC_MAX_VALUES = 1_000_000
"""The limit of a query pygeoapi serves when the provider sets none."""
MAX_CONCURRENT_READS = 8
"""The most reads of the store under way at once, by default."""
METADATA_TTL_SECONDS = 300
"""How long an opened grid is kept, by default."""

_UNITS = re.compile(r"^\s*(days|hours|minutes|seconds)\s+since\s+(.+?)\s*$")
_REFERENCING = [
    {"coordinates": ["x", "y"], "system": {"type": "GeographicCRS", "id": OGC_CRS_CRS84}},
    {"coordinates": ["t"], "system": {"type": "TemporalRS", "calendar": "Gregorian"}},
]


@dataclass(frozen=True)
class AreaWindow:
    """The cells of the bounding box of an area, and those whose centre is inside it.

    Attributes
    ----------
    rows
        The rows of the bounding box, in grid order.
    columns
        The columns of the bounding box, in grid order.
    inside
        True for each cell, on ``[row, column]``, whose centre is inside
        the area.
    """

    rows: np.ndarray
    columns: np.ndarray
    inside: np.ndarray


@dataclass(frozen=True)
class GridAxes:
    """The axes of an opened group: the affine grid and the decoded time steps.

    Attributes
    ----------
    version
        The version of ``zarr.json`` the group was opened at.
    transform
        The affine coefficients ``a, b, c, d, e, f``, with
        ``x = a * column + c`` and ``y = e * row + f``.
    height
        The number of rows.
    width
        The number of columns.
    times
        The time steps, in UTC, in the order of the time axis.
    coordinates
        The names of the time, y and x dimensions, which are also the names
        of their coordinate arrays.
    opened_at
        The ``time.monotonic`` of the opening.
    """

    version: str | None
    transform: tuple[float, float, float, float, float, float]
    height: int
    width: int
    times: tuple[datetime, ...]
    coordinates: tuple[str, str, str]
    opened_at: float

    def find_cell(self, point: Point) -> tuple[int, int] | None:
        """Find the row and the column of the cell that holds a point.

        Parameters
        ----------
        point
            The point, in CRS84.

        Returns
        -------
        tuple of (int, int) or None
            The row and the column, or None when the point is outside the grid.
        """
        a, _, c, _, e, f = self.transform
        column = math.floor((point.x - c) / a)
        row = math.floor((point.y - f) / e)
        if 0 <= row < self.height and 0 <= column < self.width:
            return row, column
        return None

    def compute_centres(self) -> tuple[np.ndarray, np.ndarray]:
        """Compute the longitude of each column centre and the latitude of each row centre.

        Returns
        -------
        tuple of (numpy.ndarray, numpy.ndarray)
            The longitudes, west to east in column order, and the latitudes,
            in row order.
        """
        a, _, c, _, e, f = self.transform
        return c + a * (np.arange(self.width) + 0.5), f + e * (np.arange(self.height) + 0.5)

    def select_steps(self, datetime_: datetime | TimeInterval | None) -> list[int]:
        """Select the time steps an instant or an interval names.

        Parameters
        ----------
        datetime_
            An instant selects the steps equal to it. An interval selects
            the steps inside it, ends included, and None stands for an open
            end. None selects every step.

        Returns
        -------
        list of int
            The indices of the steps on the time axis, in its order.
        """
        if datetime_ is None:
            return list(range(len(self.times)))
        if isinstance(datetime_, datetime):
            return [i for i, time in enumerate(self.times) if time == datetime_]
        start, end = datetime_
        return [
            i
            for i, time in enumerate(self.times)
            if (start is None or time >= start) and (end is None or time <= end)
        ]

    def locate_points(
        self, query: PositionQuery, names: Sequence[str], steps: list[int]
    ) -> list[tuple[Point, tuple[int, int]]] | NoDataFound | DataTooLarge:
        """Find the cell of each point of a position query, counting the values before any read.

        Parameters
        ----------
        query
            The checked query.
        names
            The parameters to read.
        steps
            The selected time steps.

        Returns
        -------
        list of (Point, (int, int)) or NoDataFound or DataTooLarge
            Each point inside the grid, with the row and the column of its
            cell. ``NoDataFound`` when no point is inside or no step is
            selected. ``DataTooLarge`` when the count is over
            ``query.max_values``.
        """
        points = (
            list(query.coords.geoms) if isinstance(query.coords, MultiPoint) else [query.coords]
        )
        located = [(point, cell) for point in points if (cell := self.find_cell(point)) is not None]
        count = len(located) * len(steps) * len(names)
        if count > query.max_values:
            return DataTooLarge(values=count, limit=query.max_values)
        if count == 0:
            return NoDataFound()
        return located

    def locate_area(
        self, query: AreaQuery, names: Sequence[str], steps: list[int]
    ) -> AreaWindow | NoDataFound | DataTooLarge:
        """Find the cells of an area query, counting the values before any read.

        The count covers every cell whose centre is in the bounding box of
        the area: that window is what gets read.

        Parameters
        ----------
        query
            The checked query.
        names
            The parameters to read.
        steps
            The selected time steps.

        Returns
        -------
        AreaWindow or NoDataFound or DataTooLarge
            The window and the cells whose centre is inside the area.
            ``NoDataFound`` when no cell centre is inside or no step is
            selected. ``DataTooLarge`` when the count is over
            ``query.max_values``.
        """
        west, south, east, north = query.coords.bounds
        x_centres, y_centres = self.compute_centres()
        columns = np.flatnonzero((x_centres >= west) & (x_centres <= east))
        rows = np.flatnonzero((y_centres >= south) & (y_centres <= north))
        count = len(columns) * len(rows) * len(steps) * len(names)
        if count > query.max_values:
            return DataTooLarge(values=count, limit=query.max_values)
        if count == 0:
            return NoDataFound()
        xs, ys = np.meshgrid(x_centres[columns], y_centres[rows])
        inside = shapely.contains_xy(query.coords, xs, ys)
        if not inside.any():
            return NoDataFound()
        return AreaWindow(rows=rows, columns=columns, inside=inside)

    def encode_times(self, steps: Sequence[int]) -> list[str]:
        """Write the selected time steps as ISO 8601 UTC text.

        Parameters
        ----------
        steps
            The indices of the steps.

        Returns
        -------
        list of str
            The steps, ending with ``Z``, with their fraction of a second
            when they have one.
        """
        return [self.times[i].isoformat().replace("+00:00", "Z") for i in steps]

    def encode_window(self, window: AreaWindow) -> tuple[list[float], list[float]]:
        """Write the cell centres of a window as the x and y values of a CoverageJSON grid.

        Parameters
        ----------
        window
            The rows and the columns.

        Returns
        -------
        tuple of (list of float, list of float)
            The longitudes of the columns and the latitudes of the rows.
        """
        x_centres, y_centres = self.compute_centres()
        return (
            [round_coordinate(x) for x in x_centres[window.columns]],
            [round_coordinate(y) for y in y_centres[window.rows]],
        )


@dataclass(frozen=True)
class _Grid(GridAxes):
    """The group opened with zarr-python: its axes, its arrays and how to decode them.

    Attributes
    ----------
    arrays
        The array of each parameter, by name.
    decodings
        The CF fill values and packing of each parameter, by name.
    """

    arrays: Mapping[str, Any]
    decodings: Mapping[str, CfDecoding]


class ZarrEdrMixin[GridT: GridAxes](AsyncProviderMixin, StorageBackedMixin):
    """What the EDR providers over a GeoZarr group share: options, capabilities and versions.

    ``data`` names the folder or the bucket prefix of the group. The
    capabilities come from ``options`` alone, so the start-up checks never
    read the data. The group is opened on the first query, and opened again
    when its version changes or its time to live runs out. The version
    follows the provider's definition and the ``zarr.json`` of the group
    and of each configured parameter, so an append rewrites it even without
    consolidated metadata. Once the group is open, it also follows the
    ``zarr.json`` of the time, y and x arrays. A chunk rewritten in place
    changes no ``zarr.json``, so a writer that does so rewrites the group's
    ``zarr.json`` too. A provider pairs this mixin with
    ``BaseEDRProvider`` and opens and reads the group its own way, in
    :meth:`_aread_grid` and :meth:`_aread_values`.

    Attributes
    ----------
    THREAD_SAFE
        One instance serves the whole process, with one opened group.
    native_async
        The EDR route awaits ``aretrieve_data``.

    Notes
    -----
    ``options.parameters`` maps the name of each array to its ``label``,
    ``unit`` and, optionally, ``description`` and ``standard_name``.
    ``options.max_values`` is the provider's limit on the values of one
    answer. ``options.max_concurrent_reads`` caps the reads of the store
    under way at once on one event loop (8 by default), and
    ``options.metadata_ttl_seconds`` is how long an opened group is kept
    (300 by default).
    """

    THREAD_SAFE: ClassVar[bool] = True
    native_async: ClassVar[bool] = True

    def __init__(self, provider_def: dict) -> None:
        """Check the provider options without reading the data.

        A missing ``options.parameters``, a parameter without a label or a
        unit, a ``max_values`` or ``max_concurrent_reads`` that is not a
        positive integer, or a negative ``metadata_ttl_seconds`` raises
        ``ValueError``. The configuration check reports it with the
        provider's place.

        Parameters
        ----------
        provider_def
            The provider definition.
        """
        super().__init__(provider_def)
        options = provider_def.get("options") or {}
        self._parameters = _read_parameters(options.get("parameters"))
        self._max_values = _read_positive_integer(options.get("max_values"), "max_values")
        self._max_concurrent_reads = _read_positive_integer(
            options.get("max_concurrent_reads", MAX_CONCURRENT_READS), "max_concurrent_reads"
        )
        self._metadata_ttl = _read_ttl(options.get("metadata_ttl_seconds", METADATA_TTL_SECONDS))
        self._semaphores: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, asyncio.Semaphore
        ] = weakref.WeakKeyDictionary()
        self._fields = {
            parameter.name: {
                "type": "number",
                "title": parameter.label,
                "x-ogc-unit": parameter.unit,
                **({"description": parameter.description} if parameter.description else {}),
            }
            for parameter in self._parameters
        }
        self._grid: GridT | None = None

    def __repr__(self) -> str:
        """Name the data this provider serves.

        Returns
        -------
        str
            The class name and ``data``.
        """
        return f"<{type(self).__name__}> {self.data}"

    @cached_property
    def store(self) -> ObjectStore:
        """The object store rooted at the group itself, so that its keys are Zarr keys.

        Returns
        -------
        ObjectStore
            The store over ``data``, with the definition's ``store_options``.
        """
        provider_def = self._captured_provider_def()
        data = str(provider_def["data"]).rstrip("/")
        if "://" not in data:
            data = str(Path(data).resolve())
        return load_store(data, provider_def.get("store_options"))

    def open_zarr_store(self) -> Any:
        """Open the read-only Zarr store over :attr:`store`.

        Returns
        -------
        zarr.storage.ObjectStore
            The store the group is opened from.
        """
        return ZarrObjectStore(self.native_store, read_only=True)

    def open_limited_store(self) -> LimitedStore:
        """Open the Zarr store whose reads wait for ``options.max_concurrent_reads``.

        Returns
        -------
        LimitedStore
            :meth:`open_zarr_store`, with one semaphore per event loop.
        """
        return LimitedStore(self.open_zarr_store(), self._get_semaphore)

    @property
    def limits(self) -> EdrLimits:
        """The limit of ``options.max_values``, None when it is not set."""
        return EdrLimits(max_values=self._max_values)

    @property
    def capabilities(self) -> EdrCapabilities:
        """Position and area queries, in CRS84 and CoverageJSON, on the configured parameters."""
        return EdrCapabilities(
            query_types=("position", "area"),
            crs=(OGC_CRS_CRS84,),
            default_crs=OGC_CRS_CRS84,
            formats=(EdrFormat.COVERAGEJSON,),
            parameters=self._parameters,
        )

    def get_fields(self) -> dict[str, Any]:
        """Describe the parameters as pygeoapi fields.

        Returns
        -------
        dict
            For each parameter, its JSON type, ``title``, ``x-ogc-unit`` and,
            when configured, ``description``.
        """
        return self._fields

    async def aget_version(self, query: EdrQuery) -> str | None:
        """Get the version of the group's metadata, without reading any chunk.

        The ``zarr.json`` of the group and of each configured parameter are
        read with one request each, all at once. Once the group is open, so
        are those of its time, y and x arrays. The digest also covers the
        provider's definition, which sets the labels and units of the
        answer.

        Parameters
        ----------
        query
            The checked query. Every query gets the same version.

        Returns
        -------
        str or None
            A digest of the ETags of remote files, or of the size and the
            modification time of local ones. None when a server sends no
            ETag for one of them.
        """
        return await self._aread_version()

    async def aretrieve_data(self, query: EdrQuery) -> RetrievedData | NoDataFound | DataTooLarge:
        """Read the values of a position or an area query and encode them as CoverageJSON.

        The values are counted before any chunk is read. The version of
        ``zarr.json`` is read before and after the data, and the data has
        no version when the two differ. A group that is not a regular
        EPSG:4326 grid, lacks a parameter or has a time axis it cannot
        decode raises ``ProviderGenericError``.

        Parameters
        ----------
        query
            The checked query.

        Returns
        -------
        RetrievedData or NoDataFound or DataTooLarge
            The coverage and its version. ``NoDataFound`` for a place
            outside the grid, a time between steps or an area without a cell
            centre. ``DataTooLarge`` with the count, when it is over
            ``query.max_values``.
        """
        grid = await self._aopen_grid(await self.aget_version(query))
        # A group opened here has the version that covers its coordinate arrays.
        before = grid.version
        names = query.parameter_names or tuple(p.name for p in self._parameters)
        steps = grid.select_steps(query.datetime_)
        read = await self._aread_values(grid, query, names, steps)
        if not isinstance(read, CoverageValues):
            return read
        after = await self.aget_version(query)
        # Up to a million values: encoded away from the event loop.
        content = await self.run_sync(encode_coverage, read)
        return RetrievedData(content=content, version=before if before == after else None)

    def position(self, **kwargs: Any) -> dict:
        """Answer pygeoapi's position query.

        Parameters
        ----------
        **kwargs
            The keywords of ``BaseEDRProvider.query``. The provider reads
            ``wkt``, ``datetime_`` and ``select_properties``.

        Returns
        -------
        dict
            The CoverageJSON document.

        Notes
        -----
        A query without values raises ``ProviderNoDataError`` (204). An
        unknown parameter, a datetime it cannot read or a query over the
        limit raises ``ProviderQueryError`` (400).
        """
        return self._query_for_pygeoapi("position", kwargs)

    def area(self, **kwargs: Any) -> dict:
        """Answer pygeoapi's area query.

        Parameters
        ----------
        **kwargs
            The keywords of ``BaseEDRProvider.query``. The provider reads
            ``wkt``, ``datetime_`` and ``select_properties``.

        Returns
        -------
        dict
            The CoverageJSON document.

        Notes
        -----
        A query without values raises ``ProviderNoDataError`` (204). An
        unknown parameter, a datetime it cannot read or a query over the
        limit raises ``ProviderQueryError`` (400).
        """
        return self._query_for_pygeoapi("area", kwargs)

    def close(self) -> None:
        """Forget the opened group, so that the next query opens it again."""
        self._grid = None

    def describe_parameters(self, names: Sequence[str]) -> dict:
        """Describe parameters as CoverageJSON parameters, from the configured options.

        Parameters
        ----------
        names
            The parameters, each one of the configured ones.

        Returns
        -------
        dict
            For each name, its ``Parameter`` object.
        """
        by_name = {parameter.name: parameter for parameter in self._parameters}
        described = {}
        for name in names:
            parameter = by_name[name]
            observed: dict[str, Any] = {"label": {"en": parameter.label}}
            if parameter.observed_property_id:
                observed["id"] = parameter.observed_property_id
            if parameter.description:
                observed["description"] = {"en": parameter.description}
            described[name] = {
                "type": "Parameter",
                "observedProperty": observed,
                "unit": {"symbol": parameter.unit},
            }
        return described

    async def _aread_grid(self, version: str | None) -> GridT:
        """Open the group and read its axes.

        Parameters
        ----------
        version
            The version of ``zarr.json`` the group is opened at.

        Returns
        -------
        GridAxes
            The opened group.
        """
        raise NotImplementedError

    async def _aread_values(
        self, grid: GridT, query: EdrQuery, names: Sequence[str], steps: list[int]
    ) -> CoverageValues | NoDataFound | DataTooLarge:
        """Read the values of a query, after counting them on the grid.

        Parameters
        ----------
        grid
            The opened group.
        query
            The checked query.
        names
            The parameters to read.
        steps
            The selected time steps.

        Returns
        -------
        CoverageValues or NoDataFound or DataTooLarge
            The values read. ``NoDataFound`` when the query selects none.
            ``DataTooLarge`` when the count is over ``query.max_values``.
        """
        raise NotImplementedError

    async def _aread_version(self, coordinates: Sequence[str] | None = None) -> str | None:
        if coordinates is None:
            coordinates = self._grid.coordinates if self._grid is not None else ()
        names = [*(p.name for p in self._parameters), *coordinates]
        keys = [METADATA_KEY, *(f"{name}/{METADATA_KEY}" for name in names)]
        metas = await asyncio.gather(*(self._ahead_or_none(key) for key in keys))
        remote = is_remote(self._captured_provider_def()["data"])
        parts = [f"definition:{self.definition_digest()}"]
        for key, meta in zip(keys, metas, strict=True):
            if meta is None:
                # A missing parameter is refused when the group is opened.
                parts.append(f"{key}:missing")
            elif remote:
                # A server that sends no ETag gives no version: its size alone
                # would not tell a rewritten file from the old one.
                if meta.etag is None:
                    return None
                parts.append(f"{key}:{meta.etag}")
            else:
                modified = meta.last_modified.isoformat() if meta.last_modified else ""
                parts.append(f"{key}:{meta.size}:{modified}")
        return hashlib.sha256("\n".join(parts).encode()).hexdigest()

    async def _ahead_or_none(self, key: str) -> Any:
        try:
            return await self.store.ahead(key)
        except FileNotFoundError:
            return None

    async def _aopen_grid(self, version: str | None) -> GridT:
        grid = self._grid
        expired = grid is not None and monotonic() - grid.opened_at > self._metadata_ttl
        if grid is None or grid.version != version or expired:
            grid = await self._aread_grid(version)
            if version is not None:
                # The version read before the opening did not know the
                # coordinate arrays, so the next query would open it again.
                complete = await self._aread_version(grid.coordinates)
                grid = replace(grid, version=complete)
            self._grid = grid
        return grid

    def _get_semaphore(self) -> asyncio.Semaphore:
        """Get the semaphore of the running event loop, which caps the reads under way.

        Returns
        -------
        asyncio.Semaphore
            One semaphore per event loop: a semaphore belongs to the loop
            it first waits on.
        """
        loop = asyncio.get_running_loop()
        semaphore = self._semaphores.get(loop)
        if semaphore is None:
            semaphore = asyncio.Semaphore(self._max_concurrent_reads)
            self._semaphores[loop] = semaphore
        return semaphore

    def _query_for_pygeoapi(self, query_type: str, kwargs: Mapping[str, Any]) -> dict:
        known = {parameter.name for parameter in self._parameters}
        names = tuple(kwargs.get("select_properties") or ())
        unknown = [name for name in names if name not in known]
        if unknown:
            raise ProviderQueryError(user_msg=f"unknown parameters: {', '.join(unknown)}")
        datetime_ = kwargs.get("datetime_")
        try:
            when = None if not datetime_ else parse_ogc_datetime(str(datetime_))
        except ValueError as error:
            raise ProviderQueryError(user_msg=str(error)) from None
        common = {
            "coords": kwargs.get("wkt"),
            "parameter_names": names,
            "datetime_": when,
            "crs": OGC_CRS_CRS84,
            "format_": EdrFormat.COVERAGEJSON.value,
            "max_values": self._max_values or SYNC_MAX_VALUES,
            "vendor_params": {},
        }
        if query_type == "position":
            query: EdrQuery = PositionQuery(**common)
        else:
            query = AreaQuery(**common, resolution_x=None, resolution_y=None)
        # pygeoapi calls this in a worker thread, where no event loop runs.
        retrieved = asyncio.run(self.aretrieve_data(query))
        match retrieved:
            case NoDataFound():
                raise ProviderNoDataError()
            case DataTooLarge(values=values, limit=limit):
                raise ProviderQueryError(
                    user_msg=f"the query returns {values} values, above the limit of {limit}"
                )
        return json.loads(retrieved.content)


class GeoZarrEdrProvider(ZarrEdrMixin[_Grid], BaseEDRProvider):
    """EDR position and area queries over a GeoZarr group, read with zarr-python.

    The options, the capabilities and the version are those of
    :class:`ZarrEdrMixin`. Each parameter is read with one selection, so
    each chunk is read once per query. The values are decoded as xarray
    decodes them: the CF fill values are missing, and packed values are
    unpacked with ``scale_factor`` and ``add_offset``.
    """

    # pygeoapi registers the query types a class defines itself, not those
    # it inherits.
    position = ZarrEdrMixin.position
    area = ZarrEdrMixin.area

    async def _aread_grid(self, version: str | None) -> _Grid:
        opened_at = monotonic()
        group = await open_group(store=self.open_limited_store(), mode="r", zarr_format=3)
        attributes = dict(group.attrs)
        check_geographic(attributes)
        arrays = {}
        for parameter in self._parameters:
            try:
                arrays[parameter.name] = await group.getitem(parameter.name)
            except KeyError:
                raise ProviderGenericError(
                    user_msg=f"the group has no array {parameter.name}"
                ) from None
        shape, (time_name, y_name, x_name) = check_arrays(
            {name: (array.shape, array.metadata.dimension_names) for name, array in arrays.items()}
        )
        transform = attributes.get("spatial:transform")
        if transform is None:
            transform = await _aread_transform(group, x_name, y_name)
        times = await _aread_times(group, time_name)
        if len(times) != shape[0]:
            raise ProviderGenericError(user_msg=f"the array {time_name} does not match the arrays")
        return _Grid(
            version=version,
            arrays=arrays,
            transform=check_transform(transform),
            height=shape[1],
            width=shape[2],
            times=times,
            coordinates=(time_name, y_name, x_name),
            decodings={name: read_cf_decoding(array) for name, array in arrays.items()},
            opened_at=opened_at,
        )

    async def _aread_values(
        self, grid: _Grid, query: EdrQuery, names: Sequence[str], steps: list[int]
    ) -> CoverageValues | NoDataFound | DataTooLarge:
        match query:
            case PositionQuery():
                return await self._aread_points(grid, query, names, steps)
            case AreaQuery():
                return await self._aread_area(grid, query, names, steps)
            case _:
                assert_never(query)

    async def _aread_points(
        self, grid: _Grid, query: PositionQuery, names: Sequence[str], steps: list[int]
    ) -> CoverageValues | NoDataFound | DataTooLarge:
        located = grid.locate_points(query, names, steps)
        if not isinstance(located, list):
            return located
        # Each cell once, in the order of its first point.
        cells = {cell: k for k, cell in enumerate(dict.fromkeys(cell for _, cell in located))}
        rows = np.fromiter((row for row, _ in cells), dtype=np.intp, count=len(cells))
        columns = np.fromiter((column for _, column in cells), dtype=np.intp, count=len(cells))
        # One coordinate selection per parameter, on [step, cell]: it holds
        # the steps of each cell and no more, and zarr reads each chunk
        # once, however many points fall in it.
        selection = (np.asarray(steps, dtype=np.intp)[:, None], rows[None, :], columns[None, :])
        blocks = await asyncio.gather(
            *(grid.arrays[name].get_coordinate_selection(selection) for name in names)
        )
        decoded = {
            name: grid.decodings[name].decode(block)
            for name, block in zip(names, blocks, strict=True)
        }
        x_centres, y_centres = grid.compute_centres()
        places = [
            (
                [round_coordinate(x_centres[column])],
                [round_coordinate(y_centres[row])],
                {name: block[:, cells[row, column]] for name, block in decoded.items()},
            )
            for _, (row, column) in located
        ]
        return CoverageValues(
            domain_type="PointSeries",
            collection=isinstance(query.coords, MultiPoint),
            times=grid.encode_times(steps),
            parameters=self.describe_parameters(names),
            places=places,
            keep=None,
        )

    async def _aread_area(
        self, grid: _Grid, query: AreaQuery, names: Sequence[str], steps: list[int]
    ) -> CoverageValues | NoDataFound | DataTooLarge:
        window = grid.locate_area(query, names, steps)
        if not isinstance(window, AreaWindow):
            return window
        rows, columns = window.rows, window.columns
        selection = (
            _select_contiguous(steps),
            slice(int(rows[0]), int(rows[-1]) + 1),
            slice(int(columns[0]), int(columns[-1]) + 1),
        )
        blocks = await asyncio.gather(
            *(grid.arrays[name].get_orthogonal_selection(selection) for name in names)
        )
        shape = (len(steps), len(rows), len(columns))
        return CoverageValues(
            domain_type="Grid",
            collection=False,
            times=grid.encode_times(steps),
            parameters=self.describe_parameters(names),
            places=[
                (
                    *grid.encode_window(window),
                    {
                        name: grid.decodings[name].decode(block).reshape(shape)
                        for name, block in zip(names, blocks, strict=True)
                    },
                )
            ],
            keep=window.inside,
        )


def _read_parameters(value: Any) -> tuple[EdrParameter, ...]:
    """Read ``options.parameters`` into the parameters the provider offers.

    Parameters
    ----------
    value
        The option: a mapping of array names to ``label``, ``unit`` and
        the optional ``description`` and ``standard_name``.

    Returns
    -------
    tuple of EdrParameter
        The parameters, in the order of the option.

    Raises
    ------
    ValueError
        When the option is not a non-empty mapping, or a parameter has no
        label or no unit.
    """
    if not isinstance(value, Mapping) or not value:
        raise ValueError("options.parameters must name at least one array")
    parameters = []
    for name, described in value.items():
        described = described if isinstance(described, Mapping) else {}
        label, unit = described.get("label"), described.get("unit")
        if not isinstance(label, str) or not isinstance(unit, str):
            raise ValueError(f"parameter {name} needs a label and a unit")
        parameters.append(
            EdrParameter(
                str(name),
                label,
                unit,
                description=described.get("description"),
                standard_name=described.get("standard_name"),
            )
        )
    return tuple(parameters)


def _read_positive_integer(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"options.{name} must be a positive integer, not {value!r}")
    return value


def _read_ttl(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        raise ValueError(f"options.metadata_ttl_seconds must be zero or more, not {value!r}")
    return float(value)


def check_transform(value: Any) -> tuple[float, float, float, float, float, float]:
    """Check that an affine transform describes a regular grid without rotation.

    Parameters
    ----------
    value
        The six coefficients ``a, b, c, d, e, f``, in the order of
        rasterio's ``Affine``.

    Returns
    -------
    tuple of six floats
        The coefficients.

    Raises
    ------
    ProviderGenericError
        When there are not six numbers, the grid is rotated or sheared, or
        a cell has no size.
    """
    try:
        a, b, c, d, e, f = (float(coefficient) for coefficient in value)
    except (TypeError, ValueError):
        raise ProviderGenericError(
            user_msg=f"spatial:transform is not six numbers: {value}"
        ) from None
    if b != 0 or d != 0 or a <= 0 or e == 0:
        raise ProviderGenericError(user_msg=f"the grid is not a regular grid: {value}")
    return a, b, c, d, e, f


def check_geographic(attributes: Mapping[str, Any]) -> None:
    """Check that the attributes of a group put its grid in EPSG:4326.

    Parameters
    ----------
    attributes
        The attributes of the group, whose ``proj:code`` is read.

    Raises
    ------
    ProviderGenericError
        When ``proj:code`` names another CRS, or is missing.
    """
    code = attributes.get("proj:code")
    if code not in GEOGRAPHIC_CODES:
        raise ProviderGenericError(user_msg=f"the grid is in {code}, not in EPSG:4326")


def check_arrays(
    described: Mapping[str, tuple[Sequence[int], Sequence[str] | None]],
) -> tuple[tuple[int, ...], tuple[str, str, str]]:
    """Check that the parameters share one grid on named ``[time, y, x]`` axes.

    Parameters
    ----------
    described
        The shape and the dimension names of each parameter's array.

    Returns
    -------
    tuple
        The shape, and the names of the time, y and x dimensions.

    Raises
    ------
    ProviderGenericError
        When the first array is not on three named axes, or another one
        has a different shape or different axes.
    """
    shape, dimensions = next(iter(described.values()))
    if len(shape) != 3 or dimensions is None:
        raise ProviderGenericError(user_msg="the arrays are not on named [time, y, x] axes")
    for name, (other_shape, other_dimensions) in described.items():
        if tuple(other_shape) != tuple(shape) or tuple(other_dimensions or ()) != tuple(dimensions):
            raise ProviderGenericError(user_msg=f"the array {name} is not on the same grid")
    time_name, y_name, x_name = (str(dimension) for dimension in dimensions)
    return tuple(int(size) for size in shape), (time_name, y_name, x_name)


def derive_transform(centres: Mapping[str, Any]) -> list[float]:
    """Derive the affine transform from the cell centres of the x and y axes.

    Parameters
    ----------
    centres
        The centres of the x axis, then those of the y axis, by the name of
        their array.

    Returns
    -------
    list of float
        The coefficients ``a, b, c, d, e, f``, without rotation.

    Raises
    ------
    ProviderGenericError
        When an axis holds fewer than two values, or is not evenly spaced.
    """
    spacings = []
    for name, values in centres.items():
        values = np.asarray(values, float)
        steps = np.diff(values)
        if len(values) < 2 or not np.allclose(steps, steps[0]):
            raise ProviderGenericError(user_msg=f"the {name} coordinates are not evenly spaced")
        spacings.append((float(steps[0]), float(values[0] - steps[0] / 2)))
    (a, c), (e, f) = spacings
    return [a, 0.0, c, 0.0, e, f]


async def _aread_transform(group: Any, x_name: str, y_name: str) -> list[float]:
    """Derive the affine transform from the ``x`` and ``y`` arrays of the group.

    Parameters
    ----------
    group
        The opened group.
    x_name
        The name of the longitude array.
    y_name
        The name of the latitude array.

    Returns
    -------
    list of float
        The coefficients ``a, b, c, d, e, f``, without rotation.

    Raises
    ------
    ProviderGenericError
        When either array is missing, holds fewer than two values, or is
        not evenly spaced.
    """
    centres = {}
    for name in (x_name, y_name):
        try:
            centres[name] = await (await group.getitem(name)).getitem(slice(None))
        except KeyError:
            raise ProviderGenericError(user_msg=f"the grid has no {name} coordinates") from None
    return derive_transform(centres)


async def _aread_times(group: Any, name: str) -> tuple[datetime, ...]:
    """Decode the CF time axis of the group into UTC datetimes.

    Parameters
    ----------
    group
        The opened group.
    name
        The name of the time array.

    Returns
    -------
    tuple of datetime
        The time steps, in the order of the array.

    Raises
    ------
    ProviderGenericError
        When the array is missing, or its ``units`` or ``calendar`` are not
        ones this provider decodes.
    """
    try:
        array = await group.getitem(name)
    except KeyError:
        raise ProviderGenericError(user_msg=f"the group has no time array {name}") from None
    attributes = dict(array.attrs)
    calendar = str(attributes.get("calendar", "standard")).lower()
    if calendar not in CALENDARS:
        raise ProviderGenericError(user_msg=f"the time axis has the {calendar} calendar")
    units = _UNITS.match(str(attributes.get("units", "")))
    if units is None:
        raise ProviderGenericError(
            user_msg=f"the time axis has the units {attributes.get('units')!r}"
        )
    unit, origin = units.groups()
    try:
        epoch = datetime.fromisoformat(origin.replace(" ", "T", 1) if "T" not in origin else origin)
    except ValueError:
        raise ProviderGenericError(user_msg=f"the time axis starts at {origin!r}") from None
    if epoch.tzinfo is None:
        epoch = epoch.replace(tzinfo=UTC)
    offsets = np.asarray(await array.getitem(slice(None)), float)
    return tuple(epoch.astimezone(UTC) + timedelta(**{unit: float(o)}) for o in offsets)


def _select_contiguous(steps: list[int]) -> slice | list[int]:
    if steps == list(range(steps[0], steps[-1] + 1)):
        return slice(steps[0], steps[-1] + 1)
    return steps


@dataclass(frozen=True)
class CfDecoding:
    """The CF attributes that turn the stored values of an array into the values it means.

    Attributes
    ----------
    fills
        The numeric ``_FillValue`` and ``missing_value``, read as missing.
    scale_factor
        The ``scale_factor`` of packed values, or None when there is none.
    add_offset
        The ``add_offset`` of packed values, or None when there is none.
    """

    fills: tuple[float, ...] = ()
    scale_factor: float | None = None
    add_offset: float | None = None

    def decode(self, stored: Any) -> np.ndarray:
        """Decode stored values: the fill values become NaN, packed values are unpacked.

        The fill values are compared with the stored values, before any
        unpacking. Packed values are computed in float64, as xarray does
        with the float attributes of a Zarr array. Values that are not
        packed keep a float type, so float32 values keep their own digits.
        Other types become float64.

        Parameters
        ----------
        stored
            The values as the array stores them.

        Returns
        -------
        numpy.ndarray
            The values, with NaN where missing.
        """
        stored = np.asarray(stored)
        if self.scale_factor is not None or self.add_offset is not None:
            values = stored.astype("float64")
            if self.scale_factor is not None:
                values *= self.scale_factor
            if self.add_offset is not None:
                values += self.add_offset
        elif stored.dtype.kind == "f":
            values = stored
        else:
            values = stored.astype("float64")
        if self.fills:
            values = np.where(np.isin(stored, self.fills), np.nan, values)
        return values


def read_cf_decoding(array: Any) -> CfDecoding:
    """Read the CF fill values and packing of an array.

    xarray keeps the fill value of a float array as base64 text, the bytes
    of a little-endian float64. This function reads it back. NaN fills are
    dropped, because NaN counts as missing anyway, and other text is
    ignored.

    Parameters
    ----------
    array
        The array, whose ``_FillValue``, ``missing_value``,
        ``scale_factor`` and ``add_offset`` attributes are read.

    Returns
    -------
    CfDecoding
        The numeric fill values and the packing.

    Raises
    ------
    ProviderGenericError
        When ``scale_factor`` or ``add_offset`` is not a number.
    """
    attributes = dict(array.attrs)
    fills: list[float] = []
    for name in ("_FillValue", "missing_value"):
        value = attributes.get(name)
        for item in value if isinstance(value, list) else [value]:
            fill = _read_fill_value(item)
            if fill is not None and not math.isnan(fill):
                fills.append(fill)
    packing = {}
    for name in ("scale_factor", "add_offset"):
        value = attributes.get(name)
        if value is not None and not _is_number(value):
            raise ProviderGenericError(user_msg=f"the {name} of {array.basename} is {value!r}")
        packing[name] = None if value is None else float(value)
    return CfDecoding(fills=tuple(fills), **packing)


def _read_fill_value(value: Any) -> float | None:
    if _is_number(value):
        return float(value)
    if isinstance(value, str):
        try:
            packed = base64.b64decode(value, validate=True)
        except binascii.Error:
            return None
        if len(packed) == 8:
            return struct.unpack("<d", packed)[0]
    return None


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


@dataclass(frozen=True)
class CoverageValues:
    """The values a query read, ready to encode as CoverageJSON.

    Attributes
    ----------
    domain_type
        ``PointSeries`` or ``Grid``.
    collection
        Whether the answer is a CoverageCollection of point series.
    times
        The selected time steps, as ISO 8601 UTC text.
    parameters
        The CoverageJSON parameters, by name.
    places
        For each coverage: the x values, the y values and the values of
        each parameter on ``[t]`` or ``[t, y, x]``.
    keep
        For a grid, True for the cells whose centre is inside the area.
        None for point series.
    """

    domain_type: str
    collection: bool
    times: list[str]
    parameters: dict[str, Any]
    places: list[tuple[list[float], list[float], dict[str, np.ndarray]]]
    keep: np.ndarray | None


def encode_coverage(read: CoverageValues) -> bytes:
    """Encode the values of a query as a CoverageJSON document.

    Parameters
    ----------
    read
        The decoded values and their domain.

    Returns
    -------
    bytes
        A Coverage, or a CoverageCollection of point series for several
        points, as compact JSON.
    """
    axis_names = ["t", "y", "x"] if read.domain_type == "Grid" else ["t"]
    coverages = []
    for xs, ys, values in read.places:
        ranges = {}
        for name, block in values.items():
            keep = None if read.keep is None else np.broadcast_to(read.keep, block.shape)
            ranges[name] = {
                "type": "NdArray",
                "dataType": "float",
                "axisNames": axis_names,
                "shape": list(block.shape),
                "values": _encode_values(block, keep),
            }
        coverages.append(
            {
                "type": "Coverage",
                "domain": {
                    "type": "Domain",
                    "domainType": read.domain_type,
                    "axes": {"x": {"values": xs}, "y": {"values": ys}, "t": {"values": read.times}},
                    "referencing": _REFERENCING,
                },
                "parameters": read.parameters,
                "ranges": ranges,
            }
        )
    if read.collection:
        body: dict[str, Any] = {
            "type": "CoverageCollection",
            "domainType": read.domain_type,
            "parameters": read.parameters,
            "referencing": _REFERENCING,
            "coverages": coverages,
        }
    else:
        body = coverages[0]
    return json.dumps(body, separators=(",", ":")).encode()


def _encode_values(values: np.ndarray, keep: np.ndarray | None) -> list[float | None]:
    """Flatten values in row-major order, with null for NaN and for cells not kept.

    Values of a float32 or float16 array keep the digits of their own
    precision, so 8.081421 is not written as 8.0814208984375.

    Parameters
    ----------
    values
        The decoded values, NaN where missing.
    keep
        True for each value to keep, of the shape of ``values``, or None
        to keep them all.

    Returns
    -------
    list of float or None
        The values, null where missing or not kept.
    """
    numbers = np.asarray(values, dtype="float64")
    missing = np.isnan(numbers)
    if keep is not None:
        missing |= ~keep
    if np.asarray(values).dtype in (np.float32, np.float16):
        # The shortest text of each value at its own precision.
        encoded = [float(text) for text in np.asarray(values).ravel().astype(str)]
    else:
        encoded = numbers.ravel().tolist()
    return [None if gone else value for value, gone in zip(encoded, missing.ravel(), strict=True)]


def round_coordinate(value: float) -> float:
    """Round a coordinate to ten decimals, below any grid's precision.

    Parameters
    ----------
    value
        The coordinate.

    Returns
    -------
    float
        The rounded coordinate.
    """
    return round(float(value), 10)


class LimitedStore(WrapperStore):
    """A Zarr store whose reads wait for a semaphore, so that few are under way at once."""

    def __init__(self, store: Any, get_semaphore: Callable[[], asyncio.Semaphore]) -> None:
        super().__init__(store)
        self._get_semaphore = get_semaphore

    async def get(self, key: str, prototype: Any, byte_range: Any = None) -> Any:
        """Read a key once the semaphore lets it.

        Parameters
        ----------
        key
            The key.
        prototype
            The buffer prototype.
        byte_range
            The range to read, or None for the whole value.

        Returns
        -------
        Buffer or None
            The value, or None when the key is missing.
        """
        async with self._get_semaphore():
            return await super().get(key, prototype, byte_range)

    async def get_partial_values(self, prototype: Any, key_ranges: Any) -> list[Any]:
        """Read ranges of several keys once the semaphore lets it.

        Parameters
        ----------
        prototype
            The buffer prototype.
        key_ranges
            The keys and their ranges.

        Returns
        -------
        list of Buffer or None
            The values, in the order of ``key_ranges``.
        """
        async with self._get_semaphore():
            return await super().get_partial_values(prototype, key_ranges)

    async def get_ranges(self, key: str, byte_ranges: Any, **kwargs: Any) -> AsyncIterator[Any]:
        """Read ranges of one key, each merged range once the semaphore lets it.

        The ranges are merged and read through :meth:`get`, as the base
        ``Store`` does, so that every read counts against the semaphore. The
        wrapped store's own ``get_ranges`` would run up to ``max_concurrency``
        reads at once.

        Parameters
        ----------
        key
            The key.
        byte_ranges
            The ranges.
        **kwargs
            The keywords of ``Store.get_ranges``.

        Yields
        ------
        Sequence of tuple of (int, Buffer or None)
            The batches of ranges, in the order the reads complete.
        """
        async for batch in Store.get_ranges(self, key, byte_ranges, **kwargs):
            yield batch
