"""A Zarr store as a native EDR provider of fastgeoapi.

The handler takes the collection's ``data`` asset of type
``application/vnd.zarr`` with ``version=3``, and turns each ``data``
variable of ``cube:variables`` into a parameter with its label, unit and CF
standard name. It serves grids in EPSG:4326 or CRS84. ``proj:code`` says
which, on the collection or on the asset. Without it, the spatial
dimensions do, and a dimension with no ``reference_system`` counts as 4326.
An Icechunk asset next to the Zarr one is ignored. Store options work as
for GeoParquet. An https URL of an S3 bucket becomes an ``s3://`` URL with
its region. An ``s3://`` URL gets its region from an https alternate in the
same bucket, and a ``custom-s3`` entry of ``storage:schemes`` gives the
endpoint.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastgeoapi_portolan.catalog.locations import (
    LOCAL_FROM_REMOTE,
    is_local_from_remote,
    resolve,
)
from fastgeoapi_portolan.geoparquet import (
    read_custom_s3_scheme,
    read_https_alternate_options,
    s3_from_https,
)
from fastgeoapi_portolan.handlers import IngestOptions, ProviderMatch, Refusal
from fastgeoapi_portolan.reader import Collection

PROVIDER = "fastgeoapi.provider.geozarr.GeoZarrEdrProvider"
ZARR = "application/vnd.zarr"
GEOGRAPHIC_CODES = frozenset({"4326", "EPSG:4326", "OGC:CRS84"})
"""Upper-case codes of the grids the provider can read, EPSG:4326 and CRS84."""
_ICECHUNK = "icechunk"


def _read_media_type(value: Any) -> tuple[str, dict[str, str]]:
    """Split a media type into the type and its parameters.

    Parameters
    ----------
    value
        The ``type`` of an asset, such as ``application/vnd.zarr; version=3``.

    Returns
    -------
    tuple of (str, dict of str to str)
        The type in lower case, and the value of each parameter by its name
        in lower case.
    """
    head, *rest = str(value or "").split(";")
    parameters = {}
    for part in rest:
        name, _, setting = part.partition("=")
        if name.strip():
            parameters[name.strip().lower()] = setting.strip().strip('"')
    return head.strip().lower(), parameters


def _is_data(asset: Any) -> bool:
    if not isinstance(asset, Mapping) or not isinstance(asset.get("href"), str):
        return False
    roles = asset.get("roles")
    return isinstance(roles, list) and "data" in roles


def _is_geographic(code: Any) -> bool:
    return str(code).strip().upper() in GEOGRAPHIC_CODES


def _names_geographic_grid(collection: Collection, asset: Mapping[str, Any]) -> bool:
    document: Mapping[str, Any] = collection.document
    for holder in (document, asset):
        code = holder.get("proj:code")
        if code is not None:
            return _is_geographic(code)
    dimensions = document.get("cube:dimensions")
    # In the datacube extension, a spatial dimension without a
    # reference_system is in 4326.
    systems = [
        dimension.get("reference_system", 4326)
        for dimension in (dimensions.values() if isinstance(dimensions, Mapping) else ())
        if isinstance(dimension, Mapping) and dimension.get("type") == "spatial"
    ]
    return bool(systems) and all(_is_geographic(system) for system in systems)


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _read_parameters(
    document: Mapping[str, Any],
) -> tuple[dict[str, dict[str, str]], list[str]] | Refusal:
    """Read the EDR parameters from the ``data`` variables of ``cube:variables``.

    The provider reads all parameters on the same axes, taken in the order
    time, y, x, so a variable becomes a parameter only if it has three
    dimensions in that order. ``cube:dimensions`` may describe each of them:
    the first must then be temporal, the other two spatial, with ``axis``
    y before x. The first such variable fixes the axes. Any other ``data``
    variable, a 2D mask for instance, is skipped. The label is the
    variable's ``description``, or its name. The ``unit`` comes along, and
    so does ``cf:standard_name`` when set.

    Parameters
    ----------
    document
        The collection document.

    Returns
    -------
    tuple of (dict, list of str) or Refusal
        The options of each parameter by variable name, and the names of the
        variables skipped. A refusal if a parameter has no unit, or if no
        ``data`` variable is on time, y and x.
    """
    variables = document.get("cube:variables")
    dimensions = document.get("cube:dimensions")
    described = {
        str(name): dimension
        for name, dimension in (dimensions.items() if isinstance(dimensions, Mapping) else ())
        if isinstance(dimension, Mapping)
    }
    parameters: dict[str, dict[str, str]] = {}
    left_aside: list[str] = []
    axes: list[str] | None = None
    for name, variable in variables.items() if isinstance(variables, Mapping) else ():
        if not isinstance(variable, Mapping) or variable.get("type") != "data":
            continue
        named = variable.get("dimensions")
        on = [str(axis) for axis in named] if isinstance(named, list) else []
        if not _is_on_time_y_x(on, described) or (axes is not None and on != axes):
            left_aside.append(str(name))
            continue
        axes = on
        unit = _text(variable.get("unit"))
        if unit is None:
            return Refusal(f"the variable {name} has no unit")
        parameter = {"label": _text(variable.get("description")) or str(name), "unit": unit}
        standard_name = _text(variable.get("cf:standard_name"))
        if standard_name:
            parameter["standard_name"] = standard_name
        parameters[str(name)] = parameter
    if not parameters:
        return Refusal("cube:variables has no variable of type data on time, y and x")
    return parameters, left_aside


def _is_on_time_y_x(axes: list[str], described: Mapping[str, Mapping[str, Any]]) -> bool:
    if len(axes) != 3:
        return False
    # Each position wants a dimension type and an ``axis``. A dimension
    # that cube:dimensions leaves out, or a field it leaves out, passes.
    expected = (("temporal", None), ("spatial", "y"), ("spatial", "x"))
    for axis, (kind, direction) in zip(axes, expected, strict=True):
        dimension = described.get(axis, {})
        if dimension.get("type", kind) != kind:
            return False
        if direction is not None and dimension.get("axis", direction) != direction:
            return False
    return True


def _find_icechunk(assets: Mapping[str, Any], zarr_key: str) -> str | None:
    """Find the data asset beside the Zarr one that names Icechunk.

    Parameters
    ----------
    assets
        The assets of the collection.
    zarr_key
        The key of the Zarr asset.

    Returns
    -------
    str or None
        The key of the first other data asset whose key or href contains
        ``icechunk``, or None.
    """
    for key, asset in assets.items():
        if key == zarr_key or not _is_data(asset):
            continue
        if _ICECHUNK in key.lower() or _ICECHUNK in asset["href"].lower():
            return str(key)
    return None


async def zarr_provider(
    collection: Collection, ingest_options: IngestOptions
) -> ProviderMatch | Refusal | None:
    """Build the native EDR provider for the Zarr store of a collection.

    The store is the first ``data`` asset of type ``application/vnd.zarr``.

    Parameters
    ----------
    collection
        The collection read from the catalog.
    ingest_options
        The options of the ingest. Their ``store_options`` override the ones
        taken from the catalog.

    Returns
    -------
    ProviderMatch or Refusal or None
        The provider definition and the choices behind it. A refusal for a
        multiscales store, a Zarr version other than 3, a grid outside
        EPSG:4326 and CRS84, a variable without a unit, or local data in a remote
        catalog. None when the collection has no Zarr asset.
    """
    assets = collection.document.get("assets")
    found = [
        (key, asset, parameters)
        for key, asset in (assets.items() if isinstance(assets, Mapping) else ())
        if _is_data(asset)
        for media_type, parameters in [_read_media_type(asset.get("type"))]
        if media_type == ZARR
    ]
    if not found:
        return None
    key, asset, media = found[0]
    if media.get("profile") == "multiscales":
        return Refusal("multiscales Zarr is not served yet")
    if media.get("version") != "3":
        version = media.get("version")
        return Refusal(
            f"Zarr {f'version {version}' if version else 'without a version'} is not served"
        )
    if not _names_geographic_grid(collection, asset):
        return Refusal("only EPSG:4326 or CRS84 grids are served")
    read = _read_parameters(collection.document)
    if isinstance(read, Refusal):
        return read
    parameters, left_aside = read

    data = resolve(collection.href, asset["href"])
    if is_local_from_remote(collection.href, data):
        return Refusal(f"the data {data} {LOCAL_FROM_REMOTE}")
    choices = [f"data: Zarr asset {key}"]
    icechunk = _find_icechunk(assets, key)
    if icechunk is not None:
        choices[0] += f" (Icechunk asset {icechunk} left aside)"
    store_options: dict[str, Any] = {}
    alternate = read_https_alternate_options(asset, data)
    if alternate is not None:
        store_options.update(alternate)
        choices.append("data: s3 options from the https alternate")
    scheme = read_custom_s3_scheme(collection.document, data)
    if scheme is not None:
        store_options.update(scheme[1])
        choices.append(f"data: endpoint from storage:schemes {scheme[0]}")
    rewritten = s3_from_https(data)
    if rewritten is not None:
        data, store_options = rewritten
        choices.append("data: s3 URL from the https one")
    store_options.update(ingest_options.store_options)

    choices.append(f"parameters: {', '.join(parameters)} (cube:variables)")
    if left_aside:
        names = ", ".join(left_aside)
        choices.append(f"parameters: {names} skipped, not on the time, y and x axes")
    provider: dict[str, Any] = {
        "type": "edr",
        "name": PROVIDER,
        "data": data,
        "options": {"parameters": parameters},
    }
    if store_options:
        provider["store_options"] = store_options
    return ProviderMatch(provider, tuple(choices))
