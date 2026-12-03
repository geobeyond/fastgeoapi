"""EDR position and area queries over a GeoZarr group, read with zarr-python through obstore.

The group holds one array per parameter on ``[time, y, x]``, a regular
longitude/latitude grid in EPSG:4326 described by the ``spatial:transform``
attribute or by its ``x`` and ``y`` coordinate arrays, and a time array with
CF ``units`` and ``calendar``. Answers are CoverageJSON.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import weakref
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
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
"""How long the grid of a store without a version is kept, by default."""

_UNITS = re.compile(r"^\s*(days|hours|minutes|seconds)\s+since\s+(.+?)\s*$")
_REFERENCING = [
    {"coordinates": ["x", "y"], "system": {"type": "GeographicCRS", "id": OGC_CRS_CRS84}},
    {"coordinates": ["t"], "system": {"type": "TemporalRS", "calendar": "Gregorian"}},
]


@dataclass(frozen=True)
class _Grid:
    """The opened group: its arrays, the affine grid and the decoded time steps.

    Attributes
    ----------
    version
        The version of ``zarr.json`` the group was opened at.
    arrays
        The array of each parameter, by name.
    transform
        The affine coefficients ``a, b, c, d, e, f``, with
        ``x = a * column + c`` and ``y = e * row + f``.
    height
        The number of rows.
    width
        The number of columns.
    times
        The time steps, in UTC, in the order of the time axis.
    fills
        The CF fill values of each parameter, read as missing.
    opened_at
        The ``time.monotonic`` of the opening.
    """

    version: str | None
    arrays: Mapping[str, Any]
    transform: tuple[float, float, float, float, float, float]
    height: int
    width: int
    times: tuple[datetime, ...]
    fills: Mapping[str, tuple[float, ...]]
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


class GeoZarrEdrProvider(AsyncProviderMixin, StorageBackedMixin, BaseEDRProvider):
    """EDR position and area queries over a GeoZarr group.

    ``data`` names the folder or the bucket prefix of the group. The
    capabilities come from ``options`` alone, so the start-up checks never
    read the data. The group is opened on the first query and opened again
    when its ``zarr.json`` changes.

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
    ``options.metadata_ttl_seconds`` is how long the opened group of a
    store without a version is kept (300 by default).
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
        self._grid: _Grid | None = None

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
        """Get the version of the group's ``zarr.json``, without reading any array.

        Parameters
        ----------
        query
            The checked query. Every query gets the same version.

        Returns
        -------
        str or None
            The ETag of a remote ``zarr.json``, None when the server sends
            none, or the size and the modification time of a local one.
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
        before = await self.aget_version(query)
        grid = await self._aopen_grid(before)
        names = query.parameter_names or tuple(p.name for p in self._parameters)
        steps = grid.select_steps(query.datetime_)
        match query:
            case PositionQuery():
                read = await self._aread_points(grid, query, names, steps)
            case AreaQuery():
                read = await self._aread_area(grid, query, names, steps)
            case _:
                assert_never(query)
        if not isinstance(read, _Read):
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

    async def _aread_version(self) -> str | None:
        meta = await self.store.ahead(METADATA_KEY)
        if is_remote(self._captured_provider_def()["data"]):
            # A server that sends no ETag gives no version: its size alone
            # would not tell a rewritten group from the old one.
            return meta.etag
        modified = meta.last_modified.isoformat() if meta.last_modified is not None else ""
        return f"{meta.size}:{modified}"

    async def _aopen_grid(self, version: str | None) -> _Grid:
        grid = self._grid
        expired = (
            grid is not None
            and grid.version is None
            and monotonic() - grid.opened_at > self._metadata_ttl
        )
        if grid is None or grid.version != version or expired:
            grid = await self._aread_grid(version)
            self._grid = grid
        return grid

    async def _aread_grid(self, version: str | None) -> _Grid:
        opened_at = monotonic()
        store = _LimitedStore(self.open_zarr_store(), self._get_semaphore)
        group = await open_group(store=store, mode="r", zarr_format=3)
        attributes = dict(group.attrs)
        code = attributes.get("proj:code")
        if code not in GEOGRAPHIC_CODES:
            raise ProviderGenericError(user_msg=f"the grid is in {code}, not in EPSG:4326")
        arrays = {}
        for parameter in self._parameters:
            try:
                arrays[parameter.name] = await group.getitem(parameter.name)
            except KeyError:
                raise ProviderGenericError(
                    user_msg=f"the group has no array {parameter.name}"
                ) from None
        first = next(iter(arrays.values()))
        dimensions = first.metadata.dimension_names
        if first.ndim != 3 or dimensions is None:
            raise ProviderGenericError(user_msg="the arrays are not on named [time, y, x] axes")
        shape = first.shape
        for name, array in arrays.items():
            if array.shape != shape or array.metadata.dimension_names != dimensions:
                raise ProviderGenericError(user_msg=f"the array {name} is not on the same grid")
        time_name, y_name, x_name = dimensions
        transform = attributes.get("spatial:transform")
        if transform is None:
            transform = await _aread_transform(group, x_name, y_name)
        transform = _check_transform(transform)
        times = await _aread_times(group, time_name)
        if len(times) != shape[0]:
            raise ProviderGenericError(user_msg=f"the array {time_name} does not match the arrays")
        return _Grid(
            version=version,
            arrays=arrays,
            transform=transform,
            height=shape[1],
            width=shape[2],
            times=times,
            fills={name: _read_fill_values(array) for name, array in arrays.items()},
            opened_at=opened_at,
        )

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

    async def _aread_points(
        self, grid: _Grid, query: PositionQuery, names: Sequence[str], steps: list[int]
    ) -> _Read | NoDataFound | DataTooLarge:
        multiple = isinstance(query.coords, MultiPoint)
        points = list(query.coords.geoms) if multiple else [query.coords]
        cells = [cell for cell in map(grid.find_cell, points) if cell is not None]
        count = len(cells) * len(steps) * len(names)
        if count > query.max_values:
            return DataTooLarge(values=count, limit=query.max_values)
        if count == 0:
            return NoDataFound()
        # One selection per parameter over the rows and columns of every
        # point: each chunk is read once, however many points fall in it.
        rows = sorted({row for row, _ in cells})
        columns = sorted({column for _, column in cells})
        selection = (_select_contiguous(steps), rows, columns)
        blocks = await asyncio.gather(
            *(grid.arrays[name].get_orthogonal_selection(selection) for name in names)
        )
        x_centres, y_centres = grid.compute_centres()
        places = []
        for row, column in cells:
            i, j = rows.index(row), columns.index(column)
            places.append(
                (
                    [_round(x_centres[column])],
                    [_round(y_centres[row])],
                    {
                        name: np.asarray(block)[:, i, j]
                        for name, block in zip(names, blocks, strict=True)
                    },
                )
            )
        return _Read(
            domain_type="PointSeries",
            collection=multiple,
            times=_encode_times(grid, steps),
            parameters=self._describe_parameters(names),
            fills={name: grid.fills[name] for name in names},
            places=places,
            keep=None,
        )

    async def _aread_area(
        self, grid: _Grid, query: AreaQuery, names: Sequence[str], steps: list[int]
    ) -> _Read | NoDataFound | DataTooLarge:
        west, south, east, north = query.coords.bounds
        x_centres, y_centres = grid.compute_centres()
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
        window = (
            _select_contiguous(steps),
            slice(int(rows[0]), int(rows[-1]) + 1),
            slice(int(columns[0]), int(columns[-1]) + 1),
        )
        blocks = await asyncio.gather(
            *(grid.arrays[name].get_orthogonal_selection(window) for name in names)
        )
        shape = (len(steps), len(rows), len(columns))
        return _Read(
            domain_type="Grid",
            collection=False,
            times=_encode_times(grid, steps),
            parameters=self._describe_parameters(names),
            fills={name: grid.fills[name] for name in names},
            places=[
                (
                    [_round(x) for x in x_centres[columns]],
                    [_round(y) for y in y_centres[rows]],
                    {
                        name: np.asarray(block).reshape(shape)
                        for name, block in zip(names, blocks, strict=True)
                    },
                )
            ],
            keep=inside,
        )

    def _describe_parameters(self, names: Sequence[str]) -> dict:
        by_name = {parameter.name: parameter for parameter in self._parameters}
        described = {}
        for name in names:
            parameter = by_name[name]
            observed: dict[str, Any] = {"label": {"en": parameter.label}}
            if parameter.standard_name:
                observed["id"] = f"http://vocab.nerc.ac.uk/standard_name/{parameter.standard_name}/"
            if parameter.description:
                observed["description"] = {"en": parameter.description}
            described[name] = {
                "type": "Parameter",
                "observedProperty": observed,
                "unit": {"symbol": parameter.unit},
            }
        return described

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


def _check_transform(value: Any) -> tuple[float, float, float, float, float, float]:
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


async def _aread_transform(group: Any, x_name: str, y_name: str) -> list[float]:
    """Derive the affine transform from the cell centres of the ``x`` and ``y`` arrays.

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
    spacings = []
    for name in (x_name, y_name):
        try:
            centres = np.asarray(await (await group.getitem(name)).getitem(slice(None)), float)
        except KeyError:
            raise ProviderGenericError(user_msg=f"the grid has no {name} coordinates") from None
        steps = np.diff(centres)
        if len(centres) < 2 or not np.allclose(steps, steps[0]):
            raise ProviderGenericError(user_msg=f"the {name} coordinates are not evenly spaced")
        spacings.append((float(steps[0]), float(centres[0] - steps[0] / 2)))
    (a, c), (e, f) = spacings
    return [a, 0.0, c, 0.0, e, f]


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


def _encode_times(grid: _Grid, steps: list[int]) -> list[str]:
    return [grid.times[i].strftime("%Y-%m-%dT%H:%M:%SZ") for i in steps]


def _read_fill_values(array: Any) -> tuple[float, ...]:
    """Read the CF fill values of an array.

    A fill value that is not a number is left out: xarray writes the NaN
    fill of a float array as base64 text, and NaN is missing already.

    Parameters
    ----------
    array
        The array, whose ``_FillValue`` and ``missing_value`` attributes
        are read.

    Returns
    -------
    tuple of float
        The numeric fill values.
    """
    attributes = dict(array.attrs)
    fills: list[float] = []
    for name in ("_FillValue", "missing_value"):
        value = attributes.get(name)
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, int | float) and not isinstance(item, bool):
                fills.append(float(item))
    return tuple(fills)


@dataclass(frozen=True)
class _Read:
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
    fills
        The fill values of each parameter.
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
    fills: Mapping[str, tuple[float, ...]]
    places: list[tuple[list[float], list[float], dict[str, np.ndarray]]]
    keep: np.ndarray | None


def encode_coverage(read: _Read) -> bytes:
    """Encode the values of a query as a CoverageJSON document.

    Parameters
    ----------
    read
        The values and their domain.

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
                "values": _encode_values(block, read.fills[name], keep),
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


def _encode_values(
    values: np.ndarray, fills: tuple[float, ...], keep: np.ndarray | None
) -> list[float | None]:
    """Flatten values in row-major order, with null for NaN, the fill values and cells not kept.

    Values of a float32 or float16 array keep the digits of their own
    precision, so 8.081421 is not written as 8.0814208984375.

    Parameters
    ----------
    values
        The values read.
    fills
        The fill values of their parameter.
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
    if fills:
        missing |= np.isin(numbers, np.asarray(fills, dtype="float64"))
    if keep is not None:
        missing |= ~keep
    if np.asarray(values).dtype in (np.float32, np.float16):
        # The shortest text of each value at its own precision.
        encoded = [float(text) for text in np.asarray(values).ravel().astype(str)]
    else:
        encoded = numbers.ravel().tolist()
    return [None if gone else value for value, gone in zip(encoded, missing.ravel(), strict=True)]


def _round(value: float) -> float:
    return round(float(value), 10)


class _LimitedStore(WrapperStore):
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
        """Read ranges of one key once the semaphore lets it.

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
            The batches of ranges, as the wrapped store yields them.
        """
        async with self._get_semaphore():
            async for batch in super().get_ranges(key, byte_ranges, **kwargs):
                yield batch
