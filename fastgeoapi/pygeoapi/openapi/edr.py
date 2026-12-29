"""Correct the EDR query operations pygeoapi writes in the OpenAPI document."""

from openapi_pydantic.v3.v3_0 import (
    DataType,
    MediaType,
    OpenAPI,
    Operation,
    Parameter,
    ParameterLocation,
    Reference,
    Response,
    Schema,
)
from pygeoapi.openapi import OPENAPI_YAML

from fastgeoapi.interfaces.providers import (
    EdrCapabilities,
    EdrFormat,
)
from fastgeoapi.pygeoapi.openapi.parameters import build_crs_parameter


def fix_edr_operations(
    openapi: OpenAPI,
    config: dict,
    capabilities: dict[str, EdrCapabilities],
    limits: dict[str, int],
) -> OpenAPI:
    """Publish for each native EDR collection the queries and parameters its provider offers.

    pygeoapi writes the paths of an EDR collection from the provider's query
    types and refers every parameter to the standard's shared definitions.
    For a native provider this keeps only the paths of the query types in its
    capabilities, and replaces the parameters of each by inline ones:
    ``coords`` as required, ``parameter-name`` with the provider's parameters,
    ``datetime``, ``crs`` and ``f`` with their values and defaults. ``z`` is
    left out: the collections have no vertical axis, so there is nothing to select. The
    description of each query states the most values it may return.

    Parameters
    ----------
    openapi
        The document to correct.
    config
        The pygeoapi configuration the document was generated from.
    capabilities
        The capabilities of each native EDR provider, by collection name.
    limits
        The most values a query of each native EDR provider returns, by
        collection name.

    Returns
    -------
    OpenAPI
        The same document.
    """
    paths = openapi.paths or {}
    for name in config.get("resources") or {}:
        if name not in capabilities:
            continue
        offered = capabilities[name]
        for query_type in _EDR_QUERY_TYPES:
            path = f"/collections/{name}/{query_type}"
            item = paths.get(path)
            if item is None:
                continue
            if query_type not in offered.query_types:
                del paths[path]
                continue
            if item.get is not None:
                _publish_edr_parameters(item.get, query_type, offered, limits.get(name))
    return openapi


_EDR_QUERY_TYPES = ("position", "radius", "area", "cube", "trajectory", "corridor")
"""The query types pygeoapi writes a path for."""

_EDR_COORDS = {
    "position": "A point or a multipoint as WKT, such as POINT(10 40), in the CRS of crs.",
    "area": "A polygon or a multipolygon as WKT, in the CRS of crs.",
}


def _publish_edr_parameters(
    operation: Operation,
    query_type: str,
    capabilities: EdrCapabilities,
    limit: int | None,
) -> None:
    """Replace the parameters of one query operation with those the route applies.

    The 200 response lists the media type of each format the provider
    offers, with the CoverageJSON schema of OGC API - EDR.

    Parameters
    ----------
    operation
        The operation of the query, changed in place.
    query_type
        The query type of the path.
    capabilities
        The capabilities of the collection's native EDR provider.
    limit
        The most values the query may return; None when it is unknown.
    """
    default = capabilities.default_crs
    crs = [default, *(uri for uri in capabilities.crs if uri != default)]
    published: list[Parameter | Reference] = [
        Parameter(
            name="coords",
            param_in=ParameterLocation.QUERY,
            description=_EDR_COORDS.get(query_type, "The geometry of the query, as WKT."),
            required=True,
            param_schema=Schema(type=DataType.STRING),
        )
    ]
    # The datetime parameter is kept as pygeoapi refers to it.
    datetime = _find_datetime_reference(operation)
    if datetime is not None:
        published.append(datetime)
    published += [
        _build_parameter_name_parameter(capabilities),
        build_crs_parameter("crs", "The CRS of coords and of the answer.", crs, default),
        _build_edr_format_parameter(capabilities),
    ]
    operation.parameters = published
    if limit is not None:
        note = f"A query returns at most {limit} values, counted over parameters, times and places."
        operation.description = f"{operation.description} {note}" if operation.description else note
    _publish_edr_media_types(operation, capabilities)


def _find_datetime_reference(operation: Operation) -> Reference | None:
    """Find the reference to the shared ``datetime`` parameter.

    Parameters
    ----------
    operation
        An EDR query operation as pygeoapi writes it.

    Returns
    -------
    Reference or None
        The first reference that ends in ``/parameters/datetime``, or None.
    """
    return next(
        (
            p
            for p in operation.parameters or []
            if isinstance(p, Reference) and p.ref.endswith("/parameters/datetime")
        ),
        None,
    )


def _build_parameter_name_parameter(capabilities: EdrCapabilities) -> Parameter:
    """Build the ``parameter-name`` parameter with the provider's parameters.

    Parameters
    ----------
    capabilities
        The capabilities of the native EDR provider.

    Returns
    -------
    Parameter
        An optional list of names separated by commas, each one of the
        provider's parameters.
    """
    return Parameter(
        name="parameter-name",
        param_in=ParameterLocation.QUERY,
        description="The parameters to return, separated by commas. All when left out.",
        required=False,
        style="form",
        explode=False,
        param_schema=Schema(
            type=DataType.ARRAY,
            items=Schema(
                type=DataType.STRING,
                enum=[parameter.name for parameter in capabilities.parameters],
            ),
        ),
    )


def _build_edr_format_parameter(capabilities: EdrCapabilities) -> Parameter:
    """Build the ``f`` parameter of an EDR query.

    Parameters
    ----------
    capabilities
        The capabilities of the native EDR provider.

    Returns
    -------
    Parameter
        An optional choice among the provider's formats, the first one by
        default.
    """
    formats = [str(format_) for format_ in capabilities.formats]
    return Parameter(
        name="f",
        param_in=ParameterLocation.QUERY,
        description="The format of the answer.",
        required=False,
        style="form",
        explode=False,
        param_schema=Schema(type=DataType.STRING, enum=formats, default=formats[0]),
    )


def _publish_edr_media_types(operation: Operation, capabilities: EdrCapabilities) -> None:
    """List the media type of every format in the 200 response of an EDR query.

    Each media type has the CoverageJSON schema of OGC API - EDR.

    Parameters
    ----------
    operation
        The query operation, changed in place.
    capabilities
        The capabilities of the native EDR provider.
    """
    success_response = (operation.responses or {}).get("200")
    if isinstance(success_response, Response):
        schema = Reference(ref=f"{OPENAPI_YAML['oaedr']}/schemas/coverageJSON.yaml")
        success_response.content = {
            EdrFormat(format_).media_type: MediaType(media_type_schema=schema)
            for format_ in capabilities.formats
        }
