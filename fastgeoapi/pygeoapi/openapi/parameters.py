"""The query parameters the map and EDR corrections share."""

from openapi_pydantic.v3.v3_0 import (
    DataType,
    Parameter,
    ParameterLocation,
    Schema,
)


def build_crs_parameter(
    name: str, description: str, uris: list[str], default: str | None
) -> Parameter:
    """Build an optional query parameter that takes one CRS URI.

    Parameters
    ----------
    name
        The name of the parameter.
    description
        The description to publish.
    uris
        The CRS URIs the parameter accepts.
    default
        The URI to publish as the default, or None for no default.

    Returns
    -------
    Parameter
        A form-style query parameter with the URIs as its enum.
    """
    # Passed only when there is one: openapi-pydantic would publish an explicit None as null.
    defaults = {} if default is None else {"default": default}
    return Parameter(
        name=name,
        param_in=ParameterLocation.QUERY,
        description=description,
        required=False,
        style="form",
        explode=False,
        param_schema=Schema(type=DataType.STRING, schema_format="uri", enum=uris, **defaults),
    )
