"""EDR position and area queries over a GeoZarr group, answered by xpublish-edr over xarray.

The group, the options and the version are those of the GeoZarr provider.
xarray opens the group, the values are counted on the dataset's sizes, and
xpublish-edr selects them. Its CoverageJSON is then converted to the one
the native EDR route answers with. ``xpublish_edr`` and ``xarray`` come
with the ``edr-xpublish`` extra, so they are imported where they are used.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from time import monotonic
from typing import Any, assert_never

import numpy as np
from fastapi import HTTPException
from pygeoapi.provider.base import ProviderGenericError
from pygeoapi.provider.base_edr import BaseEDRProvider
from shapely.geometry import MultiPoint, Point

from app.interfaces.providers import (
    AreaQuery,
    DataTooLarge,
    EdrQuery,
    NoDataFound,
    PositionQuery,
)
from app.provider.geozarr import (
    AreaWindow,
    CoverageValues,
    GridAxes,
    LimitedStore,
    ZarrEdrMixin,
    check_arrays,
    check_geographic,
    check_transform,
    derive_transform,
)

DATASET_CRS = "EPSG:4326"
"""The CRS of the query handed to xpublish-edr.

The grid is in EPSG:4326, and xpublish-edr transforms with longitude
first, so a CRS84 place needs no change. Naming CRS84 itself would make
xpublish-edr reproject the selection to coordinates it names
``longitude`` and ``latitude``.
"""


@dataclass(frozen=True)
class XarrayGrid(GridAxes):
    """The group opened with xarray: its axes and the lazily read dataset.

    Attributes
    ----------
    dataset
        The ``xarray.Dataset``, read without dask, whose time, y and x
        coordinates carry the CF ``axis`` attribute.
    time_name
        The name of the time dimension.
    """

    dataset: Any
    time_name: str


class XpublishEdrProvider(ZarrEdrMixin[XarrayGrid], BaseEDRProvider):
    """EDR position and area queries over a GeoZarr group, selected by xpublish-edr.

    The options, the capabilities, the limits and the version are those of
    :class:`~app.provider.geozarr.ZarrEdrMixin`, as for the GeoZarr
    provider. xarray opens the group, without dask, on the first query and
    again for a new version or once an unversioned group has been kept for
    ``options.metadata_ttl_seconds``. Every xarray and xpublish-edr call
    runs in a worker thread.

    Notes
    -----
    ``options.max_concurrent_reads`` applies to xarray's reads too: its
    store is the same semaphore-bounded wrapper.
    """

    # pygeoapi registers the query types a class defines itself, not those
    # it inherits.
    position = ZarrEdrMixin.position
    area = ZarrEdrMixin.area

    async def _aread_grid(self, version: str | None) -> XarrayGrid:
        """Open the group with xarray and read its axes from the dataset.

        Parameters
        ----------
        version
            The version of ``zarr.json`` the group is opened at.

        Returns
        -------
        XarrayGrid
            The axes and the dataset.
        """
        opened_at = monotonic()
        names = [parameter.name for parameter in self.capabilities.parameters]
        store = self.open_limited_store()
        return await self.run_sync(open_dataset, store, names, version, opened_at)

    async def _aread_values(
        self, grid: XarrayGrid, query: EdrQuery, names: Sequence[str], steps: list[int]
    ) -> CoverageValues | NoDataFound | DataTooLarge:
        """Count the values on the dataset's sizes, then have xpublish-edr select them.

        An empty selection is decided before xpublish-edr runs: no point
        in the grid, no cell centre in the area, or no time step. Points
        outside the grid are left out of a multipoint, which xpublish-edr
        would refuse as a whole. An ``HTTPException`` from xpublish-edr
        becomes ``ProviderGenericError``: the route has checked every
        parameter already, so what is left is a fault of the data.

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

        Raises
        ------
        ProviderGenericError
            When xpublish-edr cannot select from the group. The route
            answers 500.
        """
        window = None
        match query:
            case PositionQuery():
                located = grid.locate_points(query, names, steps)
                if not isinstance(located, list):
                    return located
                inside = [point for point, _ in located]
                geometry = MultiPoint(inside) if isinstance(query.coords, MultiPoint) else inside[0]
            case AreaQuery():
                window = grid.locate_area(query, names, steps)
                if not isinstance(window, AreaWindow):
                    return window
                geometry = query.coords
            case _:
                assert_never(query)
        try:
            # The selection and the read of every chunk.
            coverage = await self.run_sync(run_query, grid, query, geometry, names, steps)
        except (HTTPException, NotImplementedError) as error:
            # prepare_spatial_grid raises NotImplementedError for a grid
            # that is not regular, outside xpublish-edr's own handling.
            detail = error.detail if isinstance(error, HTTPException) else str(error)
            raise ProviderGenericError(user_msg=f"xpublish-edr cannot answer: {detail}") from None
        values = CoverageValues(
            domain_type="PointSeries" if window is None else "Grid",
            collection=isinstance(query.coords, MultiPoint),
            times=grid.encode_times(steps),
            parameters=self.describe_parameters(names),
            # xarray reads the CF fill values as NaN already.
            fills=dict.fromkeys(names, ()),
            places=[],
            keep=None,
        )
        dtypes = {name: grid.dataset[name].dtype for name in names}
        if window is None:
            return await self.run_sync(convert_points, coverage, dtypes, values)
        return await self.run_sync(convert_area, coverage, dtypes, values, grid, window)


def open_dataset(
    store: LimitedStore, names: Sequence[str], version: str | None, opened_at: float
) -> XarrayGrid:
    """Open a Zarr group with xarray, check its grid and mark its time, y and x axes.

    xpublish-edr finds the axes through cf_xarray. The arrays give their
    order, ``[time, y, x]``, but the coordinates may lack the CF
    attributes that name them.

    Parameters
    ----------
    store
        The Zarr store of the group.
    names
        The parameters, which share the grid.
    version
        The version of ``zarr.json`` the group is opened at.
    opened_at
        The ``time.monotonic`` of the opening.

    Returns
    -------
    XarrayGrid
        The axes, sized on the dataset, and the dataset.

    Raises
    ------
    ProviderGenericError
        When the group is not in EPSG:4326, lacks a parameter, has its
        parameters on different or unnamed axes, is not a regular grid, or
        has a time axis xarray does not decode to dates.
    """
    import xarray as xr

    dataset = xr.open_zarr(store, consolidated=False, chunks=None, zarr_format=3)
    check_geographic(dataset.attrs)
    for name in names:
        if name not in dataset.data_vars:
            raise ProviderGenericError(user_msg=f"the group has no array {name}")
    _, (time_name, y_name, x_name) = check_arrays(
        {name: (dataset[name].shape, dataset[name].dims) for name in names}
    )
    transform = dataset.attrs.get("spatial:transform")
    if transform is None:
        missing = [name for name in (x_name, y_name) if name not in dataset.variables]
        if missing:
            raise ProviderGenericError(user_msg=f"the grid has no {missing[0]} coordinates")
        transform = derive_transform({name: dataset[name].values for name in (x_name, y_name)})
    if time_name not in dataset.variables or dataset[time_name].dtype.kind != "M":
        raise ProviderGenericError(user_msg=f"the time axis {time_name} is not decoded to dates")
    for dimension, axis in ((time_name, "T"), (y_name, "Y"), (x_name, "X")):
        if dimension in dataset.variables:
            dataset[dimension].attrs.setdefault("axis", axis)
    times = np.datetime_as_string(dataset[time_name].values, unit="us")
    return XarrayGrid(
        version=version,
        transform=check_transform(transform),
        height=dataset.sizes[y_name],
        width=dataset.sizes[x_name],
        times=tuple(datetime.fromisoformat(str(time)).replace(tzinfo=UTC) for time in times),
        opened_at=opened_at,
        dataset=dataset,
        time_name=time_name,
    )


def run_query(
    grid: XarrayGrid, query: EdrQuery, geometry: Any, names: Sequence[str], steps: list[int]
) -> dict:
    """Build the xpublish-edr query and run it on the selected time steps.

    The steps are selected by index before xpublish-edr runs: for an
    instant it would take the nearest step, where an instant between
    steps has no value.

    Parameters
    ----------
    grid
        The opened group.
    query
        The checked query.
    geometry
        The points inside the grid, or the area.
    names
        The parameters to read.
    steps
        The selected time steps.

    Returns
    -------
    dict
        The CoverageJSON xpublish-edr writes.
    """
    from xpublish_edr.area.query import EDRAreaQueryGet
    from xpublish_edr.position.query import EDRPositionQueryGet

    model = EDRPositionQueryGet if isinstance(query, PositionQuery) else EDRAreaQueryGet
    request = model.model_validate(
        {
            "coords": geometry.wkt,
            "parameter-name": ",".join(names),
            "crs": DATASET_CRS,
            "method": "nearest",
        }
    )
    dataset = grid.dataset.isel({grid.time_name: steps})
    # No format: xpublish-edr writes CoverageJSON by default.
    return request.run_query(dataset, {}, geometry)


def convert_points(
    coverage: dict, dtypes: dict[str, Any], values: CoverageValues
) -> CoverageValues:
    """Convert xpublish-edr's CoverageJSON of a position query into point series.

    xpublish-edr answers one point on ``[t, y, x]`` with one row and one
    column, and several points on ``[t, pts]``. Both become one series per
    point, at the cell centre xpublish-edr names.

    Parameters
    ----------
    coverage
        The CoverageJSON xpublish-edr wrote.
    dtypes
        The data type of each parameter, so values keep their precision.
    values
        The domain and the parameters of the answer, without places.

    Returns
    -------
    CoverageValues
        ``values`` with one place per point.
    """
    axes = coverage["domain"]["axes"]
    blocks = {name: _read_series(coverage["ranges"][name], dtype) for name, dtype in dtypes.items()}
    places = [
        ([x], [y], {name: block[:, i] for name, block in blocks.items()})
        for i, (x, y) in enumerate(zip(axes["x"]["values"], axes["y"]["values"], strict=True))
    ]
    return replace(values, places=places)


def convert_area(
    coverage: dict,
    dtypes: dict[str, Any],
    values: CoverageValues,
    grid: GridAxes,
    window: AreaWindow,
) -> CoverageValues:
    """Convert xpublish-edr's CoverageJSON of an area query into a grid.

    xpublish-edr answers an area with the cells it keeps as points on
    ``[t, pts]``. They are put back in the bounding box of the area, on
    ``[t, y, x]``. A cell is kept when its centre is inside the area, as
    the count decided: xpublish-edr also keeps a centre on the edge.

    Parameters
    ----------
    coverage
        The CoverageJSON xpublish-edr wrote.
    dtypes
        The data type of each parameter, so values keep their precision.
    values
        The domain and the parameters of the answer, without places.
    grid
        The group, which places each point in its cell.
    window
        The rows and the columns of the bounding box.

    Returns
    -------
    CoverageValues
        ``values`` with the grid of the bounding box.

    Raises
    ------
    ProviderGenericError
        When xpublish-edr answers a cell outside the bounding box.
    """
    axes = coverage["domain"]["axes"]
    rows = {int(row): i for i, row in enumerate(window.rows)}
    columns = {int(column): j for j, column in enumerate(window.columns)}
    cells = []
    for x, y in zip(axes["x"]["values"], axes["y"]["values"], strict=True):
        cell = grid.find_cell(Point(x, y))
        if cell is None or cell[0] not in rows or cell[1] not in columns:
            raise ProviderGenericError(user_msg=f"xpublish-edr answered a cell at {x} {y}")
        i, j = rows[cell[0]], columns[cell[1]]
        cells.append((i, j))
    shape = (len(values.times), len(rows), len(columns))
    blocks = {}
    for name, dtype in dtypes.items():
        points = _read_series(coverage["ranges"][name], dtype)
        block = np.full(shape, np.nan, dtype=points.dtype)
        for k, (i, j) in enumerate(cells):
            block[:, i, j] = points[:, k]
        blocks[name] = block
    return replace(values, places=[(*grid.encode_window(window), blocks)], keep=window.inside)


def _read_series(values: dict, dtype: Any) -> np.ndarray:
    """Read a CoverageJSON range as one series per place, with NaN for null.

    Parameters
    ----------
    values
        The range, whose ``values``, ``shape`` and ``axisNames`` are read.
    dtype
        The data type of the parameter, so that a float32 value keeps its
        precision. A type that is not a float reads as float64, which
        holds NaN.

    Returns
    -------
    numpy.ndarray
        The values on ``[t, place]``, the places in the order of the range.
    """
    kind = np.dtype(dtype) if np.dtype(dtype).kind == "f" else np.dtype("float64")
    numbers = [np.nan if value is None else value for value in values["values"]]
    block = np.asarray(numbers, dtype=kind).reshape(values["shape"])
    block = np.moveaxis(block, list(values["axisNames"]).index("t"), 0)
    return block.reshape(block.shape[0], -1)
