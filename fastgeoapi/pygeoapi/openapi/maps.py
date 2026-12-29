"""Correct the map operations pygeoapi writes in the OpenAPI document."""

from typing import Any

from openapi_pydantic.v3.v3_0 import (
    DataType,
    MediaType,
    OpenAPI,
    Operation,
    Parameter,
    ParameterLocation,
    PathItem,
    Reference,
    Response,
    Schema,
)
from pygeoapi.crs import DEFAULT_CRS

from fastgeoapi.interfaces.ogc import OGC_CRS_CRS84H
from fastgeoapi.interfaces.providers import (
    MapCapabilities,
    MapFormat,
    MapLimits,
)
from fastgeoapi.pygeoapi.openapi.parameters import build_crs_parameter


def fix_map_operations(
    openapi: OpenAPI,
    config: dict,
    limits: dict[str, MapLimits],
    capabilities: dict[str, MapCapabilities],
) -> OpenAPI:
    """Give each map path its own id, an image response, its parameters and its styled path.

    Each map operation gets an ``operationId`` of the ``get<Collection>Features``
    form, a 200 response with the provider's format, and, for a provider with
    ``options.styles``, the path ``/collections/{id}/styles/{styleId}/map``.
    pygeoapi 0.24 writes ``getMap`` for every collection, ``application/json``
    for the image and no styled path (``api/maps.py``, ``get_oas_30``); each fix
    goes once pygeoapi makes it.

    For a native map provider, both paths also publish the parameters the
    route applies: ``width`` and ``height`` from 1 to the collection's limits,
    ``bbox`` with four numbers, ``bbox-crs`` with CRS84 and the CRSs the
    provider draws, ``crs`` with those CRSs, ``f`` with its formats,
    ``datetime`` only with a temporal extent, and ``subset`` only with an
    extent beyond ``spatial`` and ``temporal``.

    Parameters
    ----------
    openapi
        The document to correct.
    config
        The pygeoapi configuration the document was generated from.
    limits
        The limits of each native map provider, by collection name.
    capabilities
        The capabilities of each native map provider, by collection name.

    Returns
    -------
    OpenAPI
        The same document.
    """
    paths = openapi.paths or {}
    for name, resource in (config.get("resources") or {}).items():
        item = paths.get(f"/collections/{name}/map")
        provider = _find_map_provider(resource)
        if item is None or item.get is None or provider is None:
            continue
        operation = item.get
        operation.operationId = f"get{name.capitalize()}Map"
        if name in capabilities:
            _publish_map_parameters(operation, resource, capabilities[name])
        if name in limits:
            _publish_map_sizes(operation, limits[name])
        if name not in capabilities:
            _publish_configured_map_media_type(operation, provider)
        _add_styled_map_path(paths, name, operation, provider)
    return openapi


def _find_map_provider(resource: Any) -> dict | None:
    """Find the map provider of a resource.

    Parameters
    ----------
    resource
        The configuration of the resource.

    Returns
    -------
    dict or None
        The first provider of type ``map``, or None.
    """
    providers = (resource.get("providers") or []) if isinstance(resource, dict) else []
    return next((p for p in providers if isinstance(p, dict) and p.get("type") == "map"), None)


def _publish_configured_map_media_type(operation: Operation, provider: dict) -> None:
    """Publish in the map's 200 response the media type the configuration gives.

    A provider without ``format.mimetype`` draws ``image/png``.

    Parameters
    ----------
    operation
        The map operation, changed in place.
    provider
        The configuration of the map provider.
    """
    ok = operation.responses.get("200")
    if isinstance(ok, Response):
        mimetype = (provider.get("format") or {}).get("mimetype", "image/png")
        ok.content = {mimetype: MediaType()}


def _add_styled_map_path(
    paths: dict[str, PathItem], name: str, operation: Operation, provider: dict
) -> None:
    """Add the styled map path of a collection whose provider has styles.

    The operation copies the map's tags, description, parameters and
    responses, with ``styleId`` first among the parameters. A provider
    without ``options.styles``, or a document that has the path already,
    is left as it is.

    Parameters
    ----------
    paths
        The paths of the document, changed in place.
    name
        The name of the collection.
    operation
        The map operation of the collection.
    provider
        The configuration of the map provider.
    """
    styles = ((provider.get("options") or {}).get("styles")) or {}
    target = f"/collections/{name}/styles/{{styleId}}/map"
    if not styles or target in paths:
        return
    paths[target] = PathItem(
        get=Operation(
            tags=list(operation.tags or []),
            summary="Get a styled map",
            description=operation.description or "",
            operationId=f"get{name.capitalize()}StyledMap",
            parameters=[
                Parameter(
                    name="styleId",
                    param_in=ParameterLocation.PATH,
                    required=True,
                    param_schema=Schema(type=DataType.STRING, enum=sorted(styles)),
                ),
                *(operation.parameters or []),
            ],
            responses=dict(operation.responses),
        )
    )


def _publish_map_media_types(operation: Operation, capabilities: MapCapabilities) -> None:
    """List the media type of every format the provider draws in the map's 200 response.

    Parameters
    ----------
    operation
        The map operation of a collection.
    capabilities
        The capabilities of its native map provider.
    """
    ok = (operation.responses or {}).get("200")
    if isinstance(ok, Response):
        ok.content = {
            MapFormat(format_).media_type: MediaType() for format_ in capabilities.formats
        }


def _publish_map_parameters(
    operation: Operation,
    resource: dict,
    capabilities: MapCapabilities,
) -> None:
    """Publish the parameters of a collection's map from its provider's capabilities.

    The ``crs`` parameter takes the provider's ``default_crs`` as its
    default and lists it first (/req/crs/crs-definition).

    Parameters
    ----------
    operation
        The map operation of the collection; changed in place.
    resource
        The collection's configuration.
    capabilities
        The capabilities of its native map provider.
    """
    extents = resource.get("extents") or {}
    has_other_extents = bool(set(extents) - {"spatial", "temporal"})
    published: list[Parameter | Reference] = []
    for parameter in operation.parameters or []:
        if isinstance(parameter, Reference):
            replacement = _replace_map_parameter_reference(
                parameter, capabilities, has_other_extents
            )
            if replacement is not None:
                published.append(replacement)
            continue
        _restrict_map_formats(parameter, capabilities)
        published.append(parameter)
    published.append(
        build_crs_parameter(
            "crs",
            "The CRS the map is drawn in.",
            _list_map_crs_default_first(capabilities),
            capabilities.default_crs,
        )
    )
    _publish_map_media_types(operation, capabilities)
    if "temporal" in extents:
        published.append(
            Parameter(
                name="datetime",
                param_in=ParameterLocation.QUERY,
                description=(
                    "The time or the interval of the map, within the collection's temporal extent."
                ),
                required=False,
                style="form",
                explode=False,
                param_schema=Schema(type=DataType.STRING),
            )
        )
    operation.parameters = published


def _replace_map_parameter_reference(
    reference: Reference, capabilities: MapCapabilities, has_other_extents: bool
) -> Parameter | Reference | None:
    """Replace a referenced map parameter with the one the route applies.

    ``bbox`` and ``bbox-crs-epsg`` become inline parameters. ``subset`` is
    dropped unless the collection has an extent beyond ``spatial`` and
    ``temporal``. The other references stay.

    Parameters
    ----------
    reference
        A parameter of the map operation, as pygeoapi refers to it.
    capabilities
        The capabilities of the native map provider.
    has_other_extents
        Whether the collection has an extent beyond ``spatial`` and
        ``temporal``.

    Returns
    -------
    Parameter or Reference or None
        The parameter to publish, or None to drop it.
    """
    target = reference.ref.rsplit("/", 1)[-1]
    if target == "bbox":
        return _build_bbox_parameter()
    if target == "bbox-crs-epsg":
        return build_crs_parameter(
            "bbox-crs",
            "The CRS of the bbox coordinates. If you leave it out, a bbox "
            "of four numbers is read as CRS84 and one of six as CRS84h.",
            _list_bbox_crs(capabilities),
            None,
        )
    if target != "subset" or has_other_extents:
        return reference
    return None


def _list_bbox_crs(capabilities: MapCapabilities) -> list[str]:
    """List the CRSs a map's bbox can be given in.

    Parameters
    ----------
    capabilities
        The capabilities of the native map provider.

    Returns
    -------
    list of str
        CRS84 and CRS84h, then the provider's other CRSs in its order.
    """
    return [
        DEFAULT_CRS,
        OGC_CRS_CRS84H,
        *(
            c
            for c in capabilities.crs
            if c.lower() not in (DEFAULT_CRS.lower(), OGC_CRS_CRS84H.lower())
        ),
    ]


def _restrict_map_formats(parameter: Parameter, capabilities: MapCapabilities) -> None:
    """Limit the map's ``f`` to the formats the provider draws.

    A default the provider does not draw becomes its first format. Any
    other parameter is left as it is.

    Parameters
    ----------
    parameter
        A parameter of the map operation, changed in place.
    capabilities
        The capabilities of the native map provider.
    """
    if parameter.name != "f" or not isinstance(parameter.param_schema, Schema):
        return
    parameter.param_schema.enum = list(capabilities.formats)
    if parameter.param_schema.default not in capabilities.formats:
        parameter.param_schema.default = capabilities.formats[0]


def _build_bbox_parameter() -> Parameter:
    return Parameter(
        name="bbox",
        param_in=ParameterLocation.QUERY,
        description=(
            "The area of the map, in the CRS of bbox-crs: minx,miny,maxx,maxy, or "
            "minx,miny,minz,maxx,maxy,maxz with the heights in CRS84h."
        ),
        required=False,
        style="form",
        explode=False,
        param_schema=Schema(
            type=DataType.ARRAY,
            oneOf=[Schema(minItems=4, maxItems=4), Schema(minItems=6, maxItems=6)],
            items=Schema(type=DataType.NUMBER),
        ),
    )


def _list_map_crs_default_first(capabilities: MapCapabilities) -> list[str]:
    """List the CRSs of a map provider's capabilities with its default CRS first.

    Parameters
    ----------
    capabilities
        The capabilities of the provider.

    Returns
    -------
    list of str
        ``default_crs``, then the other ``crs`` in the provider's order.
    """
    default = capabilities.default_crs
    return [default, *(crs for crs in capabilities.crs if crs != default)]


def _publish_map_sizes(operation: Operation, limits: MapLimits) -> None:
    largest = {"width": limits.max_width, "height": limits.max_height}
    for parameter in operation.parameters or []:
        if not isinstance(parameter, Parameter) or parameter.name not in largest:
            continue
        if isinstance(parameter.param_schema, Schema):
            parameter.param_schema.minimum = 1
            parameter.param_schema.maximum = largest[parameter.name]


def publish_server_map_limits(
    openapi: OpenAPI, max_width: int, max_height: int, max_pixels: int | None
) -> OpenAPI:
    """Publish the server's largest map as ``x-OGC-limits.maps`` in the ``info``.

    /rec/scaling/max-width-height names the keys.

    Parameters
    ----------
    openapi
        The document to publish it in.
    max_width
        The largest ``width``, in pixels.
    max_height
        The largest ``height``, in pixels.
    max_pixels
        The largest ``width * height``; None leaves ``maxPixels`` out.

    Returns
    -------
    OpenAPI
        The same document.
    """
    maps: dict[str, int] = {"maxWidth": max_width, "maxHeight": max_height}
    if max_pixels is not None:
        maps["maxPixels"] = max_pixels
    setattr(openapi.info, "x-OGC-limits", {"maps": maps})
    return openapi
