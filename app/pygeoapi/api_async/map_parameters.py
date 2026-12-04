"""Decode and check the parameters of one map request, the same way for every provider.

A request reaches a native map provider in one of two ways: through the
async map route, or through pygeoapi's synchronous route, which calls the
provider's ``query`` with keyword arguments. Each way has its own decoder,
and both share :func:`check_map_parameters`, which holds the decoded
parameters to what the provider declares. A parameter that cannot be
decoded or that the provider does not declare is refused with 400, a style
it does not declare with 404, and a map above its limits with 413, before
the provider draws anything.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

import pygeoapi.api.maps as maps_api
from pygeoapi.api import APIRequest, validate_subset
from pygeoapi.crs import DEFAULT_CRS, get_uri, transform_bbox
from pygeoapi.util import get_choice_from_headers
from pyproj.exceptions import CRSError

from app.interfaces.ogc import OGC_CRS_CRS84H, OGC_CRS_WEB_MERCATOR
from app.interfaces.providers import (
    AsyncMapProvider,
    MapCapabilities,
    MapFormat,
    MapLimits,
    MapParameters,
)
from app.maps.web_mercator import clip_web_mercator_bbox, is_outside_web_mercator
from app.provider.maps import (
    MapNotAcceptableError,
    MapParameterError,
    MapStyleNotFoundError,
    MapTooLargeError,
)
from app.pygeoapi.map_limits import clamp_provider_map_limits, get_server_map_limits
from app.schemas.temporal import TimeInterval, parse_ogc_datetime

if TYPE_CHECKING:
    from app.config.app import DevConfig, ProdConfig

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

DEFAULT_MAP_WIDTH = 500
"""The width of a map whose request includes none, in pixels."""

DEFAULT_MAP_HEIGHT = 300
"""The height of a map whose request includes none, in pixels."""


@dataclass(frozen=True)
class DecodedMapRequestParameters:
    """The decoded parameters of one map request, before they are checked.

    A decoder produces it, and :func:`check_map_parameters` turns it into
    the ``MapParameters`` a provider receives. A value of None means that
    the parameter is not part of the request.

    Attributes
    ----------
    style
        Name of the style of the map (/req/styled-map/map-operation).
    bbox
        Bounding box of the map, as ``(xmin, ymin, xmax, ymax)``;
        ``xmin > xmax`` denotes a box that crosses the antimeridian.
    vertical_extent
        Minimum and maximum heights of the map, in metres above the
        WGS 84 ellipsoid.
    width
        Width of the map in pixels.
    height
        Height of the map in pixels.
    crs
        URI of the CRS of the map.
    transparent
        Whether the background of the map is transparent.
    format_
        Name of the format to encode the map in.
    datetime_
        Instant, or interval of the map; an open end of the interval
        is None.
    subsets
        The values of ``subset``, by name of the additional dimension, as in
        ``{"h": [1, 5]}``.
    vendor_params
        Additional query parameters not defined by OGC API - Maps.
    """

    style: str | None
    bbox: tuple[float, float, float, float]
    vertical_extent: tuple[float, float] | None
    width: int | None
    height: int | None
    crs: str
    transparent: bool | None
    format_: str | None
    datetime_: datetime | TimeInterval | None
    subsets: dict[str, list[Any]] | None
    vendor_params: Mapping[str, str]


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
    according to the formats declared by the provider. The CRS must be one
    the provider declares. ``width`` and ``height`` are positive integers,
    and ``datetime`` is expressed in UTC. The extents of the collection
    bound ``datetime`` and ``subset``. The style, the value of ``f`` and the
    size of the map are left to :func:`check_map_parameters`.

    Parameters
    ----------
    request
        The input request.
    collection
        The configuration of the collection, whose ``extents`` bound the map.
    capabilities
        The capabilities declared by the map provider.
    style
        The style to be used for rendering the map, or None when the
        request includes no style.

    Returns
    -------
    DecodedMapRequestParameters or MapOutsideCrs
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


def decode_pygeoapi_map_arguments(arguments: Mapping[str, Any]) -> DecodedMapRequestParameters:
    """Decode the keyword arguments that pygeoapi passes to a map provider's ``query``.

    ``bbox`` must already be expressed in ``crs``, and is not clipped to the
    bounds of ``crs``. The format ``html`` is decoded as None, because
    pygeoapi responds to ``f=html`` with the map image itself. A
    ``transparent`` given as text is decoded as a boolean from ``true`` or
    ``false`` in any letter case, and ``datetime_`` is parsed into a
    ``datetime`` or a ``TimeInterval``. ``bbox-crs`` and ``select_properties``
    are ignored, and ``vendor_params`` is always empty.

    Parameters
    ----------
    arguments
        The keyword arguments of ``query``.

    Returns
    -------
    DecodedMapRequestParameters
        The decoded parameters.

    Raises
    ------
    MapParameterError
        When ``bbox`` or ``crs`` is absent, when ``bbox`` does not hold four
        numbers, or when ``transparent`` or ``datetime_`` cannot be decoded.
    """
    bbox, crs = arguments.get("bbox"), arguments.get("crs")
    if bbox is None or crs is None:
        raise MapParameterError(user_msg="the map request has no bbox or no crs")
    try:
        xmin, ymin, xmax, ymax = (float(value) for value in bbox)
    except (TypeError, ValueError):
        raise MapParameterError(user_msg="bbox values should be minx,miny,maxx,maxy") from None

    transparent = arguments.get("transparent")
    if isinstance(transparent, str):
        if transparent.lower() not in ("true", "false"):
            raise MapParameterError(user_msg="transparent must be either true or false")
        transparent = transparent.lower() == "true"

    format_ = arguments.get("format_")
    try:
        datetime_ = (
            None
            if arguments.get("datetime_") is None
            else parse_ogc_datetime(arguments["datetime_"])
        )
    except ValueError as error:
        raise MapParameterError(user_msg=str(error)) from None
    return DecodedMapRequestParameters(
        style=arguments.get("style"),
        bbox=(xmin, ymin, xmax, ymax),
        vertical_extent=None,
        width=arguments.get("width"),
        height=arguments.get("height"),
        crs=crs,
        transparent=transparent,
        format_=None if format_ == "html" else format_,
        datetime_=datetime_,
        subsets=arguments.get("subsets"),
        vendor_params={},
    )


def check_map_parameters(
    parameters: DecodedMapRequestParameters,
    capabilities: MapCapabilities,
    limits: MapLimits,
) -> MapParameters:
    """Check decoded map parameters against what the provider declares.

    A parameter that is not part of the request takes its default: a map of
    ``DEFAULT_MAP_WIDTH`` by ``DEFAULT_MAP_HEIGHT`` pixels, with a
    transparent background, in the first declared format.

    Parameters
    ----------
    parameters
        The decoded parameters of the map request.
    capabilities
        The capabilities declared by the map provider.
    limits
        The limits of the map, already clamped to the server's.

    Returns
    -------
    MapParameters
        The parameters the provider receives.

    Raises
    ------
    MapStyleNotFoundError
        For a style the provider does not declare; the response status is
        404.
    MapTooLargeError
        For a map above the limits; the response status is 413.
    MapParameterError
        For a width or a height that is not a positive integer, or a CRS or a
        format the provider does not declare; the response status is 400.
    """
    if parameters.style is not None and parameters.style not in capabilities.styles:
        raise MapStyleNotFoundError(user_msg=f"style {parameters.style} not found")
    width = DEFAULT_MAP_WIDTH if parameters.width is None else parameters.width
    height = DEFAULT_MAP_HEIGHT if parameters.height is None else parameters.height
    if width < 1 or height < 1:
        raise MapParameterError(user_msg="width and height must be positive integers")
    if width > limits.max_width or height > limits.max_height:
        largest = f"width must be at most {limits.max_width}"
        raise MapTooLargeError(user_msg=f"{largest} and height at most {limits.max_height}")
    if limits.max_pixels is not None and width * height > limits.max_pixels:
        raise MapTooLargeError(user_msg=f"width * height must be at most {limits.max_pixels}")
    crs = _match_declared_crs(parameters.crs, capabilities.crs, capabilities.default_crs, "crs")
    format_ = capabilities.formats[0] if parameters.format_ is None else parameters.format_
    if format_ not in capabilities.formats:
        raise MapParameterError(user_msg=f"maps are drawn as {', '.join(capabilities.formats)}")
    return MapParameters(
        style=parameters.style,
        bbox=parameters.bbox,
        vertical_extent=parameters.vertical_extent,
        width=width,
        height=height,
        crs=crs,
        transparent=True if parameters.transparent is None else parameters.transparent,
        format_=format_,
        datetime_=parameters.datetime_,
        subsets=parameters.subsets,
        vendor_params=parameters.vendor_params,
    )


def check_pygeoapi_map_arguments(
    arguments: Mapping[str, Any],
    provider: AsyncMapProvider,
    settings: DevConfig | ProdConfig | None = None,
) -> MapParameters:
    """Decode and check the keyword arguments that pygeoapi passes to a provider's ``query``.

    The map is held to the smaller of the server's limits and the
    provider's, as on the async map route.

    Parameters
    ----------
    arguments
        The keyword arguments of ``query``.
    provider
        The map provider whose ``query`` was called.
    settings
        fastgeoapi's settings, which hold the server's map limits; None
        takes those of the running server, or their defaults when they
        cannot be built.

    Returns
    -------
    MapParameters
        The parameters that ``arender_map`` takes.

    Raises
    ------
    MapStyleNotFoundError
        For a style the provider does not declare.
    MapTooLargeError
        For a map above the limits.
    MapParameterError
        For any other parameter that cannot be decoded, or that the provider
        does not declare.
    """
    limits = clamp_provider_map_limits(provider.limits, *get_server_map_limits(settings))
    decoded = decode_pygeoapi_map_arguments(arguments)
    return check_map_parameters(decoded, provider.capabilities, limits)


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
