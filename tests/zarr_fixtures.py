"""A small GeoZarr grid on disk, for the tests of the GeoZarr EDR provider."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import zarr

STEP = 0.1
"""The size of a cell, in degrees."""
WEST = 10.0
"""The longitude of the west edge of the grid."""
NORTH = 40.4
"""The latitude of the north edge of the grid."""
PACKED_SCALE = 0.01
"""The ``scale_factor`` of the packed ``t2m_packed``."""
PACKED_OFFSET = 300.0
"""The ``add_offset`` of the packed ``t2m_packed``."""
PACKED_FILL = -32767
"""The ``_FillValue`` of the packed ``t2m_packed``."""
PACKED_MISSING = (1, 2, 2)
"""The time step, the row and the column ``t2m_packed`` holds no value at."""


def compute_value(time: int, row: int, column: int) -> float:
    """Compute the value of ``t2m`` the grid holds in one cell at one time step.

    Parameters
    ----------
    time
        The index of the time step.
    row
        The row of the cell, counted from the north.
    column
        The column of the cell, counted from the west.

    Returns
    -------
    float
        A value no other cell or time step shares.
    """
    return 270.0 + 100.0 * time + 10.0 * row + column


def find_cell_centre(row: int, column: int) -> tuple[float, float]:
    """Find the longitude and the latitude of the centre of a cell.

    Parameters
    ----------
    row
        The row of the cell, counted from the north.
    column
        The column of the cell, counted from the west.

    Returns
    -------
    tuple of (float, float)
        The longitude and the latitude, rounded to six decimals.
    """
    return round(WEST + STEP * (column + 0.5), 6), round(NORTH - STEP * (row + 0.5), 6)


def compute_packed_value(time: int, row: int, column: int) -> float | None:
    """Compute the value a reader unpacks from ``t2m_packed`` in one cell at one time step.

    Parameters
    ----------
    time
        The index of the time step.
    row
        The row of the cell, counted from the north.
    column
        The column of the cell, counted from the west.

    Returns
    -------
    float or None
        The stored int16 times ``PACKED_SCALE`` plus ``PACKED_OFFSET``, in
        float64 as xarray computes it, or None at ``PACKED_MISSING``.
    """
    if (time, row, column) == PACKED_MISSING:
        return None
    return float(_pack(compute_value(time, row, column)) * PACKED_SCALE + PACKED_OFFSET)


def _pack(value: float) -> np.int16:
    return np.int16(round((value - PACKED_OFFSET) / PACKED_SCALE))


def write_grid(
    folder: Path,
    *,
    times: int = 3,
    height: int = 4,
    width: int = 5,
    cell_chunks: tuple[int, int] | None = None,
    packed: bool = False,
) -> Path:
    """Write a Zarr v3 group with ``t2m`` on ``[t, y, x]`` over a 0.1-degree grid.

    The north-west corner of the grid is at ``WEST``, ``NORTH``. Each time
    step is one chunk, and step ``i`` is ``i`` days after 2026-01-01.

    Parameters
    ----------
    folder
        The folder of the group; created if missing.
    times
        The number of time steps.
    height
        The number of rows.
    width
        The number of columns.
    cell_chunks
        The rows and the columns of a chunk, or None for the whole grid in one.
    packed
        Whether to write ``t2m_packed`` too: ``t2m`` as int16 with CF
        ``scale_factor``, ``add_offset`` and ``_FillValue``, and the fill
        at ``PACKED_MISSING``.

    Returns
    -------
    Path
        ``folder``.
    """
    group = zarr.create_group(
        store=str(folder),
        zarr_format=3,
        attributes={
            "proj:code": "EPSG:4326",
            "spatial:dimensions": ["y", "x"],
            "spatial:transform": [STEP, 0.0, WEST, 0.0, -STEP, NORTH],
        },
    )
    values = np.array(
        [
            [[compute_value(t, row, column) for column in range(width)] for row in range(height)]
            for t in range(times)
        ],
        dtype="float32",
    )
    chunks = (1, *(cell_chunks or (height, width)))
    t2m = group.create_array(
        "t2m",
        shape=values.shape,
        chunks=chunks,
        dtype="float32",
        dimension_names=["t", "y", "x"],
        attributes={"units": "K", "long_name": "2 metre temperature"},
    )
    t2m[...] = values
    if packed:
        stored = np.vectorize(_pack, otypes=["int16"])(values.astype("float64"))
        stored[PACKED_MISSING] = PACKED_FILL
        packed_array = group.create_array(
            "t2m_packed",
            shape=values.shape,
            chunks=chunks,
            dtype="int16",
            fill_value=PACKED_FILL,
            dimension_names=["t", "y", "x"],
            attributes={
                "units": "K",
                "scale_factor": PACKED_SCALE,
                "add_offset": PACKED_OFFSET,
                "_FillValue": PACKED_FILL,
            },
        )
        packed_array[...] = stored
    t = group.create_array("t", shape=(times,), dtype="int64", dimension_names=["t"])
    t[...] = np.arange(times)
    t.attrs.update({"units": "days since 2026-01-01", "calendar": "proleptic_gregorian"})
    y = group.create_array("y", shape=(height,), dtype="float64", dimension_names=["y"])
    y[...] = [find_cell_centre(row, 0)[1] for row in range(height)]
    x = group.create_array("x", shape=(width,), dtype="float64", dimension_names=["x"])
    x[...] = [find_cell_centre(0, column)[0] for column in range(width)]
    return folder
