"""Correct the pygeoapi OpenAPI document and secure its operations."""

from collections.abc import Iterator
from typing import Any, TypeGuard

import yaml
from openapi_pydantic.v3.v3_0 import (
    DataType,
    OpenAPI,
    Operation,
    Parameter,
    ParameterLocation,
    PathItem,
    Reference,
    RequestBody,
    Response,
    Schema,
    SecurityScheme,
)
from pydantic import BaseModel
from pydantic_core import ValidationError
from pygeoapi.formats import FORMAT_TYPES
from pygeoapi.openapi import OPENAPI_YAML
from pygeoapi.openapi import (
    generate_openapi_document as _upstream_generate_openapi_document,
)

from fastgeoapi.auth.models import unauthorized
from fastgeoapi.config.logging import create_logger
from fastgeoapi.pygeoapi.models import not_found

logger = create_logger(__name__)


def describe_servers(content: dict) -> None:
    """Mark each server as external and name its environment.

    A server without ``x-internal`` gets ``x-internal: false``. Its
    description, or ``pygeoapi`` when it has none, gets the environment
    appended, as in ``pygeoapi — local environment``. The environment is
    ``production`` when ``ENV_STATE`` starts with ``prod`` and ``local``
    otherwise. A description that already contains the environment name
    keeps its text. OWASP API9:2023 asks for both.

    Parameters
    ----------
    content
        The OpenAPI document as a mapping, changed in place.
    """
    # Imported here: `fastgeoapi config edit` reaches this module through
    # the factory without a configured fastgeoapi, which the settings need.
    from fastgeoapi.config.app import configuration as cfg

    servers = content.get("servers")
    if not servers:
        return
    environment = "production" if str(cfg.ENV_STATE).lower().startswith("prod") else "local"
    for server in servers:
        server.setdefault("x-internal", False)
        description = server.get("description") or "pygeoapi"
        if environment not in description:
            server["description"] = f"{description} — {environment} environment"


def describe_jwt_validation(content: dict) -> None:
    """Describe what the validation checks on each bearer JWT scheme.

    Only a scheme with ``bearerFormat: JWT`` and no description is touched.
    The text it gets, which OWASP API2:2023 asks for, says the algorithm
    comes from the provider's key set and never from the token header (RFC
    8725, section 3.1). Issuer and audience are checked only when
    ``OAUTH2_EXPECTED_ISSUER`` and ``OAUTH2_EXPECTED_AUDIENCE`` are set.

    Parameters
    ----------
    content
        The OpenAPI document as a mapping, changed in place.
    """
    schemes = (content.get("components") or {}).get("securitySchemes") or {}
    for scheme in schemes.values():
        if not isinstance(scheme, dict) or scheme.get("bearerFormat") != "JWT":
            continue
        scheme.setdefault(
            "description",
            "Bearer JWT verified against the identity provider's published JWKS. "
            "The signing algorithm is taken from that key set and never from the "
            "token header, which is the RFC8725 section 3.1 defence against "
            "algorithm confusion. Issuer and audience are enforced as essential "
            "claims when OAUTH2_EXPECTED_ISSUER and OAUTH2_EXPECTED_AUDIENCE are "
            "configured; without them those claims are not checked.",
        )


def augment_security(doc: str, security_schemes: list[SecurityScheme]) -> OpenAPI:
    """Secure the operations of a pygeoapi document with the auth mode's scheme.

    On every path outside ``/openapi``, the ``get``, ``post``, ``options``
    and ``delete`` operations require the scheme, and those with responses
    declare a 401. The queryables schema is fixed on the way, and the
    servers and the JWT validation are described.

    Parameters
    ----------
    doc
        The OpenAPI document as JSON.
    security_schemes
        The schemes of the auth mode. Only the last one is declared, under
        ``pygeoapi <PYGEOAPI_SECURITY_SCHEME>``, and none when one of them
        has a type OpenAPI 3.0 does not define.

    Returns
    -------
    OpenAPI
        The secured document.

    Raises
    ------
    ValidationError
        If ``doc`` is not a valid OpenAPI 3.0 document.
    """
    # Imported here: `fastgeoapi config edit` reaches this module through
    # the factory without a configured fastgeoapi, which the settings need.
    from fastgeoapi.config.app import configuration as cfg

    try:
        openapi = OpenAPI.model_validate_json(doc)
    except ValidationError as e:
        logger.error(e)
        raise
    # The served document gets the queryables schema the MCP tools get.
    fix_queryables_response_schema(openapi)
    key = f"pygeoapi {cfg.PYGEOAPI_SECURITY_SCHEME}"
    content = openapi.model_dump(by_alias=True, exclude_none=True)
    components = content.get("components")
    if components:
        components["securitySchemes"] = _dump_security_schemes(security_schemes, key)
    content["components"] = components
    describe_servers(content)
    describe_jwt_validation(content)
    paths = openapi.paths or {}
    for path, item in paths.items():
        if not path.startswith(_PUBLIC_PATH):
            _secure_path(item, key)
    if paths:
        content["paths"] = paths
    return OpenAPI(**content)


#: The path prefix the auth middleware lets through without credentials.
_PUBLIC_PATH = "/openapi"


#: The scheme types an OpenAPI 3.0 document can declare.
_SCHEME_TYPES = ("http", "apiKey", "oauth2", "openIdConnect")

#: The methods whose operations are secured.
_SECURED_METHODS = ("get", "post", "options", "delete")


def _dump_security_schemes(security_schemes: list[SecurityScheme], key: str) -> dict[str, dict]:
    """Dump the security schemes to declare under one key.

    Parameters
    ----------
    security_schemes
        The schemes of the auth mode.
    key
        The name the operations use for the scheme.

    Returns
    -------
    dict of str to dict
        The last scheme under ``key``. An empty mapping when there is no
        scheme or when a scheme has a type OpenAPI 3.0 does not define.
    """
    if not all(scheme.type in _SCHEME_TYPES for scheme in security_schemes):
        return {}
    if not security_schemes:
        return {}
    return {key: security_schemes[-1].model_dump(by_alias=True, exclude_none=True)}


def _secure_path(item: PathItem, key: str) -> None:
    """Require the scheme on the operations of a path and declare their 401.

    An ``OPTIONS`` operation also declares a 404, which pygeoapi leaves out.
    An operation without responses gets the requirement only.

    Parameters
    ----------
    item
        The path, changed in place.
    key
        The name of the scheme.
    """
    for method in _SECURED_METHODS:
        operation = getattr(item, method)
        if operation is None:
            continue
        operation.security = [{key: []}]
        if operation.responses:
            operation.responses.update(unauthorized)
            if method == "options":
                operation.responses.update(not_found)


def fix_queryables_response_schema(openapi: OpenAPI) -> OpenAPI:
    """Describe the queryables response as the JSON Schema the routes return.

    pygeoapi wraps the schema in an object with a required ``queryables``
    array, while the queryables and schema routes answer with the bare
    JSON Schema. The replacement is a permissive object with the usual
    JSON Schema keys.

    Parameters
    ----------
    openapi
        The document, changed in place.

    Returns
    -------
    OpenAPI
        The same document.
    """
    schemas = openapi.components.schemas if openapi.components else None
    if schemas and "queryables" in schemas:
        schemas["queryables"] = Schema(
            type=DataType.OBJECT,
            description=(
                "A JSON Schema document describing the queryable/"
                "returnable properties of the collection "
                "(OGC API - Features Part 3 / Part 5)."
            ),
            properties={
                "$schema": Schema(type=DataType.STRING),
                "$id": Schema(type=DataType.STRING),
                "type": Schema(type=DataType.STRING),
                "title": Schema(type=DataType.STRING),
                "properties": Schema(type=DataType.OBJECT),
            },
            additionalProperties=True,
        )
    return openapi


def fix_conformance_and_collections_responses(openapi: OpenAPI) -> OpenAPI:
    """Point /conformance and /collections at their own Part 1 responses.

    pygeoapi refers both to the landing page response of Features Part 1.
    That schema requires ``links``, and a conformance declaration has
    none. The reference stays in the same OGC document and moves to
    ``ConformanceDeclaration`` or ``Collections``.

    Parameters
    ----------
    openapi
        The document, changed in place.

    Returns
    -------
    OpenAPI
        The same document.
    """
    own_response = {
        "/conformance": "ConformanceDeclaration",
        "/collections": "Collections",
    }
    for path, name in own_response.items():
        item = (openapi.paths or {}).get(path)
        response = item.get.responses.get("200") if item and item.get else None
        if isinstance(response, Reference) and response.ref.endswith(
            "#/components/responses/LandingPage"
        ):
            response.ref = f"{response.ref.split('#')[0]}#/components/responses/{name}"
    return openapi


def _dereference(openapi: OpenAPI, node):
    """Follow the local ``#/components/...`` references from a node.

    Parameters
    ----------
    openapi
        The document whose components the references point at.
    node
        A model, a reference or any other value.

    Returns
    -------
    Any
        The target of the last reference, None when a target is missing, or
        the node itself when it is not a local reference.
    """
    while isinstance(node, Reference) and node.ref.startswith("#/components/"):
        _, _, section, name = node.ref.split("/", 3)
        entries = getattr(openapi.components, section, None) or {}
        node = entries.get(name.replace("~1", "/").replace("~0", "~"))
    return node


def type_execute_request_maps(openapi: OpenAPI) -> OpenAPI:
    """Declare ``inputs`` and ``outputs`` of an execute request as objects.

    ``execute.yaml`` of OGC API - Processes gives both maps
    ``additionalProperties`` and no ``type``, so a JSON string passes too.
    Only a property with ``additionalProperties`` or ``properties`` and no
    ``type`` changes.

    Parameters
    ----------
    openapi
        The document with its remote references resolved, changed in place.
        Before that, the request body is a single ``$ref`` to the OGC file.

    Returns
    -------
    OpenAPI
        The same document.
    """
    for path, item in (openapi.paths or {}).items():
        if not path.endswith("/execution") or item.post is None:
            continue
        schema = _find_execute_schema(openapi, item.post)
        if schema is None:
            continue
        for name in ("inputs", "outputs"):
            prop = _dereference(openapi, schema.properties.get(name))
            if _is_untyped_map(prop):
                prop.type = DataType.OBJECT
    return openapi


def _find_execute_schema(openapi: OpenAPI, operation: Operation) -> Schema | None:
    """Find the schema of the JSON body of an execute request.

    Parameters
    ----------
    openapi
        The document, for the references to follow.
    operation
        The ``POST`` of an execution path.

    Returns
    -------
    Schema or None
        The schema, when it has properties; None otherwise.
    """
    body = _dereference(openapi, operation.requestBody)
    if not isinstance(body, RequestBody):
        return None
    media = body.content.get("application/json")
    schema = _dereference(openapi, media.media_type_schema if media else None)
    if isinstance(schema, Schema) and schema.properties:
        return schema
    return None


def _is_untyped_map(node: Any) -> TypeGuard[Schema]:
    """Say whether a schema describes a map or an object and declares no type.

    Parameters
    ----------
    node
        A property of the execute request.

    Returns
    -------
    bool
        True for a schema with ``additionalProperties`` or ``properties``
        and no ``type``.
    """
    return (
        isinstance(node, Schema)
        and node.type is None
        and (node.additionalProperties is not None or bool(node.properties))
    )


def allow_unlocated_features(openapi: OpenAPI) -> OpenAPI:
    """Let the geometry of a GeoJSON feature be ``null``.

    Features Part 1 requires ``geometry`` in ``featureGeoJSON.yaml``. RFC
    7946, section 3.2, allows ``null``, and pygeoapi sends it for
    ``skipGeometry=true``. Each schema in ``components.schemas`` whose
    ``type`` property is limited to ``Feature`` gets a nullable geometry. A
    ``$ref`` is wrapped in ``allOf`` first, since FastMCP ignores
    ``nullable`` beside a bare reference.

    Parameters
    ----------
    openapi
        The document with its remote references resolved, changed in place.
        The resolver moves the schemas of the remote OGC documents into
        ``components.schemas``.

    Returns
    -------
    OpenAPI
        The same document.
    """
    schemas = openapi.components.schemas if openapi.components else None
    for schema in (schemas or {}).values():
        if not isinstance(schema, Schema) or not schema.properties:
            continue
        kind = schema.properties.get("type")
        if not (isinstance(kind, Schema) and kind.enum == ["Feature"]):
            continue
        geometry = schema.properties.get("geometry")
        if isinstance(geometry, Reference):
            schema.properties["geometry"] = Schema(allOf=[geometry], nullable=True)
        elif isinstance(geometry, Schema):
            geometry.nullable = True
    return openapi


#: The ``Schema`` fields openapi-pydantic types as ``float``, which turns
#: the ``0`` pygeoapi writes into ``0.0``.
_FLOAT_FIELDS = ("minimum", "maximum", "multipleOf")


_HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")


def _is_json_media_type(media_type: str) -> bool:
    """Say whether a media type is JSON, parameters and case aside.

    Parameters
    ----------
    media_type
        The media type as the response declares it.

    Returns
    -------
    bool
        True for ``application/json`` and for any ``+json`` type.
    """
    bare = media_type.split(";")[0].strip().lower()
    return bare == "application/json" or bare.endswith("+json")


def _iterate_operations(openapi: OpenAPI) -> Iterator[Operation]:
    """Yield the operations of the document, path by path.

    Parameters
    ----------
    openapi
        The document.

    Yields
    ------
    Operation
        Each operation, in the order of the paths and then of
        ``_HTTP_METHODS``.
    """
    for item in (openapi.paths or {}).values():
        for method in _HTTP_METHODS:
            operation = getattr(item, method)
            if operation is not None:
                yield operation


def _collect_responses(openapi: OpenAPI) -> list[Response | Reference]:
    """Collect the responses of ``components.responses`` and of every operation.

    Parameters
    ----------
    openapi
        The document.

    Returns
    -------
    list of Response or Reference
        The shared responses first, then those of the operations.
    """
    responses = list((openapi.components.responses or {}).values()) if openapi.components else []
    for operation in _iterate_operations(openapi):
        responses.extend((operation.responses or {}).values())
    return responses


def keep_json_bodies(openapi: OpenAPI) -> OpenAPI:
    """Drop the other media types of a response that declares a JSON one.

    Responses without a JSON media type keep all of theirs. Covers the
    responses of the operations and those in ``components.responses``.

    Parameters
    ----------
    openapi
        The document to correct.

    Returns
    -------
    OpenAPI
        The same document.
    """
    for response in _collect_responses(openapi):
        if not isinstance(response, Response) or not response.content:
            continue
        json_types = {
            name: media for name, media in response.content.items() if _is_json_media_type(name)
        }
        if json_types:
            response.content = json_types
    return openapi


def _answers_only_json(openapi: OpenAPI, operation: Operation) -> bool:
    """Say whether every success response with a body is JSON only.

    Parameters
    ----------
    openapi
        The document, for the responses the operation references.
    operation
        The operation to look at.

    Returns
    -------
    bool
        True when at least one success response has a body and none of
        them declares a media type other than JSON.
    """
    bodies = []
    for status, response in (operation.responses or {}).items():
        response = _dereference(openapi, response)
        if status.startswith("2") and isinstance(response, Response) and response.content:
            bodies.append(response.content)
    return bool(bodies) and all(_is_json_media_type(name) for content in bodies for name in content)


def keep_json_formats(openapi: OpenAPI) -> OpenAPI:
    """Keep the JSON values of ``f`` on the operations that answer only JSON.

    A value stays when pygeoapi maps it to a JSON media type. Each changed
    operation gets its own copy of the parameter, and the shared entry in
    ``components.parameters`` keeps every value.

    Parameters
    ----------
    openapi
        The document to correct.

    Returns
    -------
    OpenAPI
        The same document.
    """
    for operation in _iterate_operations(openapi):
        if _answers_only_json(openapi, operation):
            _keep_json_format_values(openapi, operation)
    return openapi


def _read_format_values(node: Any) -> list | None:
    """Read the values of the query parameter ``f``.

    Parameters
    ----------
    node
        A parameter of an operation, references followed.

    Returns
    -------
    list or None
        The ``enum`` of a query parameter named ``f``, or None for any
        other parameter and for an ``f`` without values.
    """
    if (
        isinstance(node, Parameter)
        and node.name == "f"
        and node.param_in == ParameterLocation.QUERY
        and isinstance(node.param_schema, Schema)
        and node.param_schema.enum
    ):
        return node.param_schema.enum
    return None


def _keep_json_format_values(openapi: OpenAPI, operation: Operation) -> None:
    """Keep in the operation's ``f`` the values pygeoapi maps to JSON.

    The operation gets a copy of the parameter, so a shared one keeps
    every value. A parameter with no JSON value, or only JSON values, is
    left as it is.

    Parameters
    ----------
    openapi
        The document, for the references to follow.
    operation
        The operation, changed in place.
    """
    parameters = operation.parameters or []
    for index, entry in enumerate(parameters):
        parameter = _dereference(openapi, entry)
        enum = _read_format_values(parameter)
        if enum is None:
            continue
        kept = [value for value in enum if _is_json_media_type(FORMAT_TYPES.get(value, ""))]
        if kept and kept != enum:
            copy = parameter.model_copy(deep=True)
            copy.param_schema.enum = kept
            parameters[index] = copy


def _restore_whole_numbers(node) -> None:
    """Give the float fields of every schema under a node their integers back."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key in _FLOAT_FIELDS and isinstance(value, float) and value.is_integer():
                node[key] = int(value)
            else:
                _restore_whole_numbers(value)
    elif isinstance(node, list):
        for value in node:
            _restore_whole_numbers(value)


def _order_like(node, original):
    """Put the keys of every mapping in the order the original has them.

    Keys missing from the original go last, in the model's order. A list
    is walked item by item only when its length matches.

    Parameters
    ----------
    node
        The data to order.
    original
        The data to take the order from.

    Returns
    -------
    Any
        The ordered data, or the node itself when the shapes differ.
    """
    if isinstance(node, dict) and isinstance(original, dict):
        return _order_mapping_like(node, original)
    if isinstance(node, list) and isinstance(original, list) and len(node) == len(original):
        return [_order_like(value, before) for value, before in zip(node, original, strict=True)]
    return node


def _order_mapping_like(node: dict, original: dict) -> dict:
    """Order the keys of a mapping as the original has them, at every level.

    Parameters
    ----------
    node
        The mapping to order.
    original
        The mapping to take the order from.

    Returns
    -------
    dict
        The keys the original has, in its order, then the others.
    """
    keys = [key for key in original if key in node]
    keys += [key for key in node if key not in original]
    return {key: _order_like(node[key], original.get(key)) for key in keys}


def dump_openapi(openapi: OpenAPI, like: dict | None = None) -> dict:
    """Dump the fields the model holds, with whole numbers kept as integers.

    Defaults the model would add stay out, ``deprecated: false`` on each
    operation for one. Float fields get back the integers pygeoapi wrote,
    so ``minimum: 0`` does not turn into ``0.0``.

    Parameters
    ----------
    openapi
        The document.
    like
        A document to take the order of the keys from, or None for the
        model's order, which puts ``name`` and ``in`` last in a parameter.

    Returns
    -------
    dict
        The document as JSON data.
    """
    doc = openapi.model_dump(mode="json", by_alias=True, exclude_unset=True)
    _restore_whole_numbers(doc)
    return doc if like is None else _order_like(doc, like)


def _unset(model: BaseModel, field: str) -> None:
    """Remove a field from a model so that the dump leaves it out.

    Setting it to ``None`` alone would write ``null``: the field stays
    among the ones set, and ``exclude_unset`` keeps it.
    """
    setattr(model, field, None)
    model.model_fields_set.discard(field)


def _find_references(node):
    """Yield every ``$ref`` under a node, in a model or in plain data.

    A model yields its fields and its extra members when iterated, and
    either can hold a reference.

    Parameters
    ----------
    node
        A model, a mapping, a list or any other value.

    Yields
    ------
    str
        The target of each reference.
    """
    if isinstance(node, Reference):
        yield node.ref
    elif isinstance(node, BaseModel):
        for _, value in node:
            yield from _find_references(value)
    elif isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str):
                yield value
            else:
                yield from _find_references(value)
    elif isinstance(node, list):
        for value in node:
            yield from _find_references(value)


def fix_resolved_document(doc: dict) -> dict:
    """Apply the corrections that need the remote references resolved.

    Runs ``type_execute_request_maps``, ``allow_unlocated_features``,
    ``keep_json_bodies`` and ``keep_json_formats`` in that order.
    Every MCP server built from the document goes through here after
    ``resolve_external_refs``: at startup, after a reload and in the
    editor preview.

    Parameters
    ----------
    doc
        The document with its remote references resolved.

    Returns
    -------
    dict
        The corrected document, dumped with ``dump_openapi``.
    """
    openapi = OpenAPI.model_validate(doc)
    type_execute_request_maps(openapi)
    allow_unlocated_features(openapi)
    keep_json_bodies(openapi)
    keep_json_formats(openapi)
    return dump_openapi(openapi)


#: Provider classes whose ``query`` applies the CQL2 filter it receives
#: as ``filterq``, checked against pygeoapi 0.24. The other bundled
#: providers accept the argument and ignore it.
CQL2_FILTERING_PROVIDERS = frozenset(
    {
        "pygeoapi.provider.sql.GenericSQLProvider",
        "pygeoapi.provider.sql.PostgreSQLProvider",
        "pygeoapi.provider.sql.MySQLProvider",
        "pygeoapi.provider.elasticsearch_.ElasticsearchProvider",
        "pygeoapi.provider.elasticsearch_.ElasticsearchCatalogueProvider",
        "pygeoapi.provider.opensearch_.OpenSearchProvider",
        "pygeoapi.provider.opensearch_.OpenSearchCatalogueProvider",
        "pygeoapi.provider.oracle.OracleProvider",
        "fastgeoapi.provider.geoparquet.GeoParquetProvider",
    }
)


def _does_provider_filter_cql2(name: str) -> bool:
    """Say whether the configured provider applies a CQL2 filter.

    Short names go through the plugin registry and anything else is a dotted
    path, as in pygeoapi's ``load_plugin``. A subclass of a listed class
    counts too, so a provider built on the SQL one keeps the operation.
    Known classes match by name, so their modules and database drivers are
    never imported.

    Parameters
    ----------
    name
        The ``name`` of the provider in the configuration.

    Returns
    -------
    bool
        False also when the class cannot be resolved.
    """
    from pygeoapi.plugin import PLUGINS

    from fastgeoapi.pygeoapi.plugin import resolve_provider_class

    dotted = PLUGINS["provider"].get(name, name)
    if dotted in CQL2_FILTERING_PROVIDERS:
        return True
    cls = resolve_provider_class(dotted)
    if cls is None:
        return False
    return any(
        f"{base.__module__}.{base.__qualname__}" in CQL2_FILTERING_PROVIDERS
        for base in getattr(cls, "__mro__", ())
    )


def _find_items_provider(resource: dict) -> dict | None:
    """Find the provider pygeoapi uses for the items of a collection.

    Parameters
    ----------
    resource
        The configuration of the collection.

    Returns
    -------
    dict or None
        The first ``record`` provider, otherwise the first ``feature``
        provider, as ``get_oas_30`` takes it. None when there is neither.
    """
    providers = resource.get("providers") or []
    for provider_type in ("record", "feature"):
        for provider in providers:
            if isinstance(provider, dict) and provider.get("type") == provider_type:
                return provider
    return None


def _iterate_collections(config: dict) -> Iterator[tuple[str, dict]]:
    """Yield the collections of a pygeoapi configuration.

    Parameters
    ----------
    config
        The pygeoapi configuration.

    Yields
    ------
    tuple of str and dict
        The name and the configuration of each resource of type
        ``collection``.
    """
    for name, resource in (config.get("resources") or {}).items():
        if isinstance(resource, dict) and resource.get("type") == "collection":
            yield name, resource


def _do_items_filter_cql2(resource: dict) -> bool:
    """Say whether the provider of a collection's items applies a CQL2 filter.

    Parameters
    ----------
    resource
        The configuration of the collection.

    Returns
    -------
    bool
        False also when the collection has no provider of items.
    """
    provider = _find_items_provider(resource)
    return provider is not None and _does_provider_filter_cql2(str(provider.get("name", "")))


def drop_unfiltered_cql2_operations(openapi: OpenAPI, config: dict) -> OpenAPI:
    """Remove the CQL2 operation where the provider ignores the filter.

    pygeoapi writes ``POST /collections/{id}/items`` with a CQL2 body for
    every feature and record collection. Providers that ignore ``filterq``,
    CSV and GeoJSON for instance, answer with everything. Editable
    providers keep the operation, since that ``POST`` also adds a feature,
    and so do collections without an items provider.

    Parameters
    ----------
    openapi
        The document, changed in place.
    config
        The pygeoapi configuration.

    Returns
    -------
    OpenAPI
        The same document.
    """
    paths = openapi.paths or {}
    for name, resource in _iterate_collections(config):
        item = paths.get(f"/collections/{name}/items")
        if item is None or item.post is None:
            continue
        provider = _find_items_provider(resource)
        if provider is None or provider.get("editable", False):
            continue
        if not _does_provider_filter_cql2(str(provider.get("name", ""))):
            _unset(item, "post")
    return openapi


def _filter_parameters() -> list[Parameter]:
    """Build the query parameters that filter the items.

    Returns
    -------
    list[Parameter]
        ``filter``, ``filter-lang`` and ``filter-crs``, in this order, all
        optional (/req/features-filter/filter-param,
        /req/features-filter/filter-lang-param,
        /req/features-filter/filter-crs-param).
    """
    return [
        Parameter(
            name="filter",
            param_in=ParameterLocation.QUERY,
            required=False,
            description="A CQL2 expression the items must match, written in filter-lang.",
            param_schema=Schema(type=DataType.STRING),
        ),
        Parameter(
            name="filter-lang",
            param_in=ParameterLocation.QUERY,
            required=False,
            description="The encoding of filter: CQL2 text or CQL2 JSON.",
            param_schema=Schema(
                type=DataType.STRING, enum=["cql2-text", "cql2-json"], default="cql2-text"
            ),
        ),
        Parameter(
            name="filter-crs",
            param_in=ParameterLocation.QUERY,
            required=False,
            description="The CRS of the geometries in filter. CRS84 when omitted.",
            param_schema=Schema(type=DataType.STRING, schema_format="uri"),
        ),
    ]


def _parameter_name(parameter: Parameter | Reference) -> str:
    """Get the name of a parameter or of the one it references.

    Parameters
    ----------
    parameter
        A parameter of an operation, written out or as a ``$ref``.

    Returns
    -------
    str
        The ``name`` of the parameter, or the last segment of the reference
        without ``.yaml``.
    """
    if isinstance(parameter, Reference):
        return parameter.ref.rsplit("/", 1)[-1].removesuffix(".yaml")
    return parameter.name


def describe_filter_parameters(openapi: OpenAPI, config: dict) -> OpenAPI:
    """Add the filter parameters to the items of the collections that filter.

    The ``GET`` on ``/collections/{id}/items`` gets ``filter``,
    ``filter-lang`` and ``filter-crs`` when the provider of the items applies
    a CQL2 filter. A parameter the operation already has, by name or by the
    last segment of its reference, is kept as it is. The other collections
    are left unchanged.

    Parameters
    ----------
    openapi
        The document, changed in place.
    config
        The pygeoapi configuration the document was generated from.

    Returns
    -------
    OpenAPI
        ``openapi``.

    Notes
    -----
    pygeoapi 0.24 reads the three parameters on the items but does not
    describe them in the document (``api/itemtypes.py``).
    """
    paths = openapi.paths or {}
    for name, resource in _iterate_collections(config):
        item = paths.get(f"/collections/{name}/items")
        if item is None or item.get is None or not _do_items_filter_cql2(resource):
            continue
        parameters = list(item.get.parameters or [])
        described = {_parameter_name(parameter) for parameter in parameters}
        parameters += [p for p in _filter_parameters() if p.name not in described]
        item.get.parameters = parameters
    return openapi


def describe_tilesets(openapi: OpenAPI) -> OpenAPI:
    """Add the tileset path pygeoapi serves and leaves out of the document.

    Every ``/tiles`` path with a ``GET`` gets ``/tiles/{tileMatrixSetId}``
    next to it, unless the document has it already
    (/req/tileset/description). The operation copies the list's tags,
    description, parameters and responses, puts ``tileMatrixSetId`` first
    and answers 200 with the OGC tileset response.

    Parameters
    ----------
    openapi
        The document, changed in place.

    Returns
    -------
    OpenAPI
        The same document.
    """
    tiles_openapi = OPENAPI_YAML["oapit"]
    tile_set_response = f"{tiles_openapi.rsplit('/', 1)[0]}/responses/tiles-core/rTileSet.yaml"

    paths = openapi.paths or {}
    for path in list(paths):
        if not path.endswith("/tiles"):
            continue
        target = f"{path}/{{tileMatrixSetId}}"
        listing = paths[path].get
        if target in paths or listing is None:
            continue

        responses = dict(listing.responses)
        responses["200"] = Reference(ref=tile_set_response)

        paths[target] = PathItem(
            get=Operation(
                tags=list(listing.tags or []),
                summary="Describe a tileset of this collection",
                description=listing.description or "",
                operationId=(listing.operationId or "").replace("getTileSetsList", "getTileSet"),
                parameters=[
                    Reference(ref=f"{tiles_openapi}#/components/parameters/tileMatrixSetId"),
                    *(listing.parameters or []),
                ],
                responses=responses,
            )
        )
    return openapi


def fix_tileset_list_response(openapi: OpenAPI) -> OpenAPI:
    """Describe the tileset list with the response OGC API - Tiles gives it.

    The 200 of ``GET /collections/{collectionId}/tiles`` points at
    ``responses/tiles-core/rTileSetsList.yaml`` of the OGC document, which
    requires only ``tilesets``, as the answer gives it. The draft components
    are removed once nothing refers to them.

    Current pygeoapi's version points the 200 at a local schema from an earlier
    draft that requires ``tileMatrixSetLinks``, a field that doesn't have an
    answer, so a client that checks results against the schema drops them all.
    The fix goes away once pygeoapi makes it.

    Parameters
    ----------
    openapi
        The document to correct.

    Returns
    -------
    OpenAPI
        The same document.
    """
    tiles_openapi = OPENAPI_YAML["oapit"]
    tile_sets_list = f"{tiles_openapi.rsplit('/', 1)[0]}/responses/tiles-core/rTileSetsList.yaml"

    for path, item in (openapi.paths or {}).items():
        if not path.endswith("/tiles") or item.get is None:
            continue
        response = item.get.responses.get("200")
        if isinstance(response, Reference) and response.ref == "#/components/responses/Tiles":
            item.get.responses["200"] = Reference(ref=tile_sets_list)
    _drop_unreferenced_tile_components(openapi)
    return openapi


def _drop_unreferenced_tile_components(openapi: OpenAPI) -> None:
    """Remove the draft tile components nothing refers to.

    Parameters
    ----------
    openapi
        The document, changed in place.
    """
    # In this order: each component is the only user of the next one.
    for section, name in (
        ("responses", "Tiles"),
        ("schemas", "tiles"),
        ("schemas", "tilematrixsetlink"),
    ):
        entries = getattr(openapi.components, section, None) if openapi.components else None
        pointer = f"#/components/{section}/{name}"
        if entries and name in entries and pointer not in set(_find_references(openapi)):
            del entries[name]


def drop_unused_tags(openapi: OpenAPI) -> OpenAPI:
    """Keep only the tags an operation of the document uses.

    pygeoapi adds one tag per API module, used or not, while operations
    carry the id of their collection or process. Module tags such as
    ``tiles`` and ``features`` can then end up with no operation.

    Parameters
    ----------
    openapi
        The document, changed in place.

    Returns
    -------
    OpenAPI
        The same document.
    """
    if not openapi.tags:
        return openapi
    used = {
        tag
        for item in (openapi.paths or {}).values()
        for _, operation in item
        # A path item also holds `parameters`, `servers`, `summary` and
        # may hold a `$ref`: only the operations carry tags.
        if isinstance(operation, Operation)
        for tag in operation.tags or []
    }
    openapi.tags = [tag for tag in openapi.tags if tag.name in used]
    return openapi


def generate_openapi_document(cfg_file, output_format="yaml"):
    """Generate the pygeoapi OpenAPI document with the queryables schema fixed.

    Wraps pygeoapi's own ``generate_openapi_document`` with
    ``fix_queryables_response_schema``. The generated file is the one
    pygeoapi serves at ``/openapi``, so the fix reaches that reader too.
    Keys keep pygeoapi's order.

    Parameters
    ----------
    cfg_file
        The pygeoapi configuration, as pygeoapi's function takes it.
    output_format
        ``yaml`` or ``json``.

    Returns
    -------
    str
        The document in ``output_format``.
    """
    raw = _upstream_generate_openapi_document(cfg_file, output_format=output_format)
    if output_format == "json":
        import json

        generated = json.loads(raw)
        openapi = fix_queryables_response_schema(OpenAPI.model_validate(generated))
        return json.dumps(dump_openapi(openapi, like=generated), default=str)
    generated = yaml.safe_load(raw)
    openapi = fix_queryables_response_schema(OpenAPI.model_validate(generated))
    return yaml.safe_dump(dump_openapi(openapi, like=generated), sort_keys=False)
