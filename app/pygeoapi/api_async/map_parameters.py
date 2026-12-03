"""Decode the parameters of one map request, the same way for every provider.

A parameter that cannot be decoded is refused with 400 before any provider
is called. The bbox is moved into the CRS of the map and clipped to the
bounds of that CRS; when nothing is left to draw, the response status is
204.
"""

from __future__ import annotations

import math
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import pygeoapi.api.maps as maps_api
from pygeoapi.api import APIRequest, validate_subset
from pygeoapi.crs import DEFAULT_CRS, get_uri, transform_bbox
from pygeoapi.util import get_choice_from_headers
from pyproj.exceptions import CRSError

from app.interfaces.ogc import OGC_CRS_CRS84H, OGC_CRS_WEB_MERCATOR
from app.interfaces.providers import DecodedMapRequestParameters, MapCapabilities, MapFormat
from app.maps.web_mercator import clip_web_mercator_bbox, is_outside_web_mercator
from app.provider.maps import MapNotAcceptableError, MapParameterError
from app.schemas.temporal import parse_ogc_datetime

OGC_MAP_PARAMETERS = frozenset(
    {
        "bbox",
        "bbox-crs",
        "bgcolor",
        "center",
        "center-crs",
        "collections",
        "crs",
        "crs-datum",
        "crs-proj-center",
        "crs-proj-method",
        "crs-proj-params",
        "datetime",
        "f",
        "height",
        "lang",
        "mm-per-pixel",
        "orientation",
        "scale-denominator",
        "subset",
        "subset-crs",
        "transparent",
        "void-color",
        "void-transparent",
        "width",
    }
)
"""The query parameters of OGC API - Maps, and pygeoapi's ``lang``.

Whether or not the route reads them, they never reach the provider as
vendor parameters.
"""


@dataclass(frozen=True)
class MapOutsideCrs:
    """Describes a map whose bbox lies entirely outside the bounds of its CRS.

    Such a map has nothing to draw. /req/spatial-subsetting requires the
    response status 204 or 404 when the values fall entirely outside the
    valid range of an axis.

    Attributes
    ----------
    bbox
        The bounding box of the map, as ``(xmin, ymin, xmax, ymax)``.
    crs
        The URI of the CRS of the map.
    """

    bbox: tuple[float, float, float, float]
    crs: str


def decode_map_request(
    request: APIRequest,
    collection: dict[str, Any],
    capabilities: MapCapabilities,
    style: str | None,
) -> DecodedMapRequestParameters | MapOutsideCrs:
    """Decode the parameters of a map request.

    Bbox is projected from ``bbox-crs`` into ``crs`` and clipped to the
    bounds of ``crs``; when the request includes no bbox, the spatial extent
    of the collection is used. A bbox of six numbers supplies the vertical
    extent, in metres above the WGS 84 ellipsoid.
    Without ``f``, the format is negotiated from the ``Accept`` header
    according to the formats supported by the provder.
    ``width`` and ``height`` are positive integers, and ``datetime`` is
    expressed in UTC. The extents of the collection bound ``datetime``
    and ``subset``. The style, the value of ``f``, the size of the map and
    the vendor parameters are decoded but not checked against the
    configuration of the provider.

    Parameters
    ----------
    request
        The input request.
    collection
        collection configuration.
    capabilities
        Capabilities declared by the map provider
    style
        The style to be used for rendering the map, or None when the
        request includes no style.

    Returns
    -------
    MapRequestParameters or MapOutsideCrs
        The decoded parameters, or ``MapOutsideCrs`` when the bbox lies
        entirely outside the bounds of the CRS of the map.

    Raises
    ------
    MapParameterError
        For a parameter that cannot be decoded, a CRS the provider does not
        declare, or a ``datetime`` or ``subset`` outside the extents of the
        collection; the response status is 400.
    MapNotAcceptableError
        For an ``Accept`` header that names no declared format and no
        wildcard; the response status is 406.
    """
    params = request.params
    extents = collection["extents"]
    width = None if "width" not in params else _parse_positive_integer(params["width"], "width")
    height = None if "height" not in params else _parse_positive_integer(params["height"], "height")

    crs = _match_declared_crs(params.get("crs"), capabilities.crs, capabilities.default_crs, "crs")
    bbox, vertical_extent = (
        (None, None) if params.get("bbox") is None else _parse_bbox(params["bbox"])
    )
    # Without bbox-crs, a bbox of six numbers is in CRS84h and one of four in CRS84.
    bbox_crs = _match_declared_crs(
        params.get("bbox-crs"),
        (DEFAULT_CRS, OGC_CRS_CRS84H, *capabilities.crs),
        DEFAULT_CRS if vertical_extent is None else OGC_CRS_CRS84H,
        "bbox-crs",
    )
    if bbox is not None and (vertical_extent is None) == (bbox_crs == OGC_CRS_CRS84H):
        raise MapParameterError(
            user_msg="a bbox of six numbers needs bbox-crs CRS84h, one of four a 2D bbox-crs"
        )

    transparent = None
    if "transparent" in params:
        transparent_text = str(params["transparent"]).lower()
        if transparent_text not in ("true", "false"):
            raise MapParameterError(user_msg="transparent must be either true or false")
        transparent = transparent_text == "true"

    format_ = params.get("f")
    if format_ is None:
        format_ = _negotiate_map_format(request.headers, capabilities.formats)

    if bbox is None:
        # Without a bbox the map covers the collection, in the CRS of its extent.
        spatial = extents.get("spatial") or {}
        bbox, _ = _parse_bbox(",".join(str(value) for value in spatial.get("bbox") or ()))
        bbox_crs = spatial.get("crs") or DEFAULT_CRS
    if bbox[1] > bbox[3]:
        raise MapParameterError(user_msg="the bbox has its minimum y above its maximum y")
    if bbox[0] == bbox[2] or bbox[1] == bbox[3]:
        raise MapParameterError(user_msg="the bbox has no area")
    # The horizontal axes of CRS84h are those of CRS84.
    horizontal_crs = DEFAULT_CRS if bbox_crs == OGC_CRS_CRS84H else bbox_crs
    if horizontal_crs.lower() != crs.lower():
        moved = transform_bbox(list(bbox), horizontal_crs, crs, always_xy=True)
        bbox = (moved[0], moved[1], moved[2], moved[3])
    if crs.lower() == OGC_CRS_WEB_MERCATOR.lower():
        if is_outside_web_mercator(bbox):
            return MapOutsideCrs(bbox=bbox, crs=crs)
        bbox = clip_web_mercator_bbox(bbox)

    try:
        processed_datetime = maps_api.validate_datetime(extents, params.get("datetime"))
        datetime_ = None if processed_datetime is None else parse_ogc_datetime(processed_datetime)
    except ValueError as error:
        raise MapParameterError(user_msg=str(error)) from None

    subsets = _parse_subsets(params, extents)
    if vertical_extent is not None and any(axis.lower() in ("h", "z") for axis in subsets or {}):
        # /req/spatial-subsetting/bbox-definition, B: one axis is subset once.
        raise MapParameterError(user_msg="a bbox of six numbers cannot be used with a subset of h")

    return DecodedMapRequestParameters(
        style=style,
        bbox=bbox,
        vertical_extent=vertical_extent,
        width=width,
        height=height,
        crs=crs,
        transparent=transparent,
        format_=format_,
        datetime_=datetime_,
        subsets=subsets,
        vendor_params=_collect_vendor_params(params),
    )


def format_content_datetime(extents: dict[str, Any]) -> str | None:
    """Format the ``Content-Datetime`` of a map from its collection's temporal extent.

    A native map is not filtered by time, so it covers the whole temporal
    extent (/req/core/map-response).

    Parameters
    ----------
    extents
        The collection's extents.

    Returns
    -------
    str or None
        The instant, or the interval in RFC 3339 with ``..`` for an open
        end; None when the collection has no temporal extent.
    """
    temporal = extents.get("temporal") or {}
    begin, end = _format_instant(temporal.get("begin")), _format_instant(temporal.get("end"))
    if begin is None and end is None:
        return None
    if begin == end:
        return begin
    return f"{begin or '..'}/{end or '..'}"


def _format_instant(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _negotiate_map_format(headers: Any, formats: tuple[str, ...]) -> str | None:
    """Negotiate the format of a map from the ``Accept`` header of a request without ``f``.

    The negotiation follows /req/core/map-op, NOTE 1: the first media type of
    ``Accept``, in order of ``q``, that the provider declares selects its
    format, and ``image/*`` selects the first declared image format. A
    request without ``Accept``, or whose ``Accept`` reaches ``*/*`` first,
    expresses no preference.

    Parameters
    ----------
    headers
        The headers of the request.
    formats
        The formats the provider declares.

    Returns
    -------
    str or None
        The selected format, or None when the request expresses no
        preference.

    Raises
    ------
    MapNotAcceptableError
        For an ``Accept`` header that names no declared format and no
        wildcard; the response status is 406.
    """
    accepted = get_choice_from_headers(headers, "accept", all=True)
    if not accepted:
        return None
    by_media_type = {MapFormat(format_).media_type: format_ for format_ in formats}
    images = [format_ for format_ in formats if MapFormat(format_).media_type.startswith("image/")]
    for media_type in (value.strip().lower() for value in accepted):
        if media_type in by_media_type:
            return by_media_type[media_type]
        if media_type == "*/*":
            return None
        if media_type == "image/*" and images:
            return images[0]
    declared = ", ".join(by_media_type)
    raise MapNotAcceptableError(user_msg=f"maps are drawn as {declared}")


def _parse_positive_integer(value: Any, name: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = 0
    if number < 1:
        raise MapParameterError(user_msg=f"{name} must be a positive integer")
    return number


_OGC_CURIES = {"ogc:crs84h": OGC_CRS_CRS84H}
"""The OGC CURIEs pygeoapi's get_uri does not read, by their lower case."""


def _match_declared_crs(
    value: str | None, declared: tuple[str, ...], default: str, name: str
) -> str:
    """Find the declared URI ``value`` names, in any case and as a URI or a CURIE.

    Parameters
    ----------
    value
        The CRS of the request, as the client wrote it, or None.
    declared
        The URIs of the CRSs the provider declares.
    default
        The URI for a request without the parameter.
    name
        The name of the request parameter, for the error message.

    Returns
    -------
    str
        The declared URI, written as declared, or ``default`` when
        ``value`` is None.

    Raises
    ------
    MapParameterError
        When ``value`` names no declared CRS; the response status is 400.
    """
    if value is None:
        return default
    try:
        uri = get_uri(value)
    except (ValueError, CRSError):
        uri = value
    if not isinstance(uri, str):
        # pygeoapi returns the CRSError of a CURIE it cannot read instead of raising it.
        uri = _OGC_CURIES.get(value.strip("[]").lower(), value)
    for candidate in declared:
        if candidate.lower() == uri.lower():
            return candidate
    raise MapParameterError(user_msg=f"{name} must be one of {', '.join(declared)}")


def _parse_bbox(
    value: str,
) -> tuple[tuple[float, float, float, float], tuple[float, float] | None]:
    """Read a bbox of four numbers, or of six with the heights in third and sixth place.

    Parameters
    ----------
    value
        The comma-separated numbers (/req/spatial-subsetting/bbox-definition).

    Returns
    -------
    tuple
        ``(xmin, ymin, xmax, ymax)``, and ``(minimum, maximum)`` of the
        heights, or None for four numbers.

    Raises
    ------
    MapParameterError
        For a count other than four or six, a value that is not a finite
        number, or heights upside down; the response status is 400.
    """
    parts = value.split(",")
    if len(parts) not in (4, 6):
        raise MapParameterError(
            user_msg="bbox values should be minx,miny,maxx,maxy or minx,miny,minz,maxx,maxy,maxz"
        )
    try:
        numbers = [float(part) for part in parts]
    except ValueError:
        raise MapParameterError(user_msg="bbox values must be numbers") from None
    if not all(math.isfinite(number) for number in numbers):
        raise MapParameterError(user_msg="bbox values must be finite numbers")
    if len(numbers) == 4:
        return (numbers[0], numbers[1], numbers[2], numbers[3]), None
    xmin, ymin, zmin, xmax, ymax, zmax = numbers
    if zmin > zmax:
        raise MapParameterError(user_msg="the bbox has its minimum height above its maximum")
    return (xmin, ymin, xmax, ymax), (zmin, zmax)


def _collect_vendor_params(params: Any) -> dict[str, str]:
    return {name: str(value) for name, value in params.items() if name not in OGC_MAP_PARAMETERS}


def _parse_subsets(params: Any, extents: dict[str, Any]) -> dict[str, list[Any]] | None:
    if "subset" not in params:
        return None
    dimensions = deepcopy(extents)
    dimensions.pop("spatial", None)
    dimensions.pop("temporal", None)
    try:
        subsets = validate_subset(params["subset"] or "")
    except (AttributeError, ValueError) as error:
        raise MapParameterError(user_msg=f"Invalid subset: {error}") from None
    for key in subsets:
        if key not in dimensions:
            raise MapParameterError(user_msg=f"Subset not found; valid values are {dimensions}")
    return subsets
