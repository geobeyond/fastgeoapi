"""Override vanilla openapi module."""

from collections.abc import Iterator
from typing import Any, TypeGuard

import yaml
from openapi_pydantic.v3.v3_0 import (
    DataType,
    MediaType,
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
from pygeoapi.crs import DEFAULT_CRS
from pygeoapi.formats import FORMAT_TYPES
from pygeoapi.openapi import OPENAPI_YAML
from pygeoapi.openapi import (
    generate_openapi_document as _upstream_generate_openapi_document,
)

from fastgeoapi.auth.models import unauthorized
from fastgeoapi.config.logging import create_logger
from fastgeoapi.interfaces.ogc import OGC_CRS_CRS84H
from fastgeoapi.interfaces.providers import (
    EdrCapabilities,
    EdrFormat,
    MapCapabilities,
    MapFormat,
    MapLimits,
)
from fastgeoapi.pygeoapi.models import not_found

logger = create_logger(__name__)


def describe_servers(content: dict) -> None:
    """State each server's audience and environment in the document.

    pygeoapi emits a bare ``url`` plus a generic description, which leaves
    a consumer guessing whether they are looking at a staging box or the
    real thing — and raises OWASP API9:2023 (improper inventory
    management) on both counts.

    ``x-internal`` is set to ``False`` because the surface pygeoapi serves
    is meant for external consumers; an operator running it behind a
    perimeter can override it. The environment is taken from
    ``ENV_STATE`` rather than guessed from the URL, so it says what the
    deployment was configured to be.
    """
    # Imported here rather than at module level. Building fastgeoapi's
    # settings demands a configured fastgeoapi, and this module is
    # reached — through the factory — by `fastgeoapi config edit`, which
    # is meant to work for someone who has only pygeoapi and a document
    # to fix. Nothing the editor calls needs these values; an import at
    # the top would have demanded them all the same.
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
    """Describe what JWT validation actually enforces.

    OWASP API2:2023 asks a scheme declaring ``bearerFormat: JWT`` to say
    what it does about RFC 8725. The tempting move is to write "supports
    RFC 8725" and satisfy the linter, but our conformance is conditional:
    issuer and audience are only checked when configured, and one IdP
    (Cognito) gets its audience back-filled from ``client_id``. Declaring
    flat support would be the same dishonesty as a check that cannot
    fail — a reader would take it as a guarantee.

    So this states the part that always holds (the algorithm comes from
    the provider's key set, never from the token header, which is the
    RFC 8725 §3.1 defence against algorithm confusion) and marks the rest
    as conditional.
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
    """Augment openapi document with security sections."""
    # Imported here rather than at module level. Building fastgeoapi's
    # settings demands a configured fastgeoapi, and this module is
    # reached — through the factory — by `fastgeoapi config edit`, which
    # is meant to work for someone who has only pygeoapi and a document
    # to fix. Nothing the editor calls needs these values; an import at
    # the top would have demanded them all the same.
    from fastgeoapi.config.app import configuration as cfg

    try:
        openapi = OpenAPI.model_validate_json(doc)
    except ValidationError as e:
        logger.error(e)
        raise
    # The served spec must be as honest as the one handed to fastmcp:
    # correct pygeoapi's queryables wrapper here too (Bug 3b).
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
    """Replace pygeoapi's queryables wrapper schema with the real shape.

    Upstream declares ``components.schemas.queryables`` as a wrapper
    object with a required ``queryables`` array
    (``pygeoapi/openapi.py:440-451``, still present in 0.24), but the
    handlers behind ``/collections/{id}/queryables`` (Features Part 3)
    and ``/collections/{id}/schema`` (which reuses the same response
    component) actually return a bare JSON Schema document. Consumers
    that validate responses against the spec — fastmcp's output
    validation on the generated MCP tools — reject every legitimate
    200 with "Output validation error: 'queryables' is a required
    property" (vault: Bug 3b). Rewrite the component to the truthful,
    permissive shape. Remove once fixed upstream in pygeoapi.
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

    pygeoapi references ``responses/LandingPage`` of OGC API - Features
    Part 1 for the landing page, the conformance declaration and the list
    of collections (``pygeoapi/openapi.py:298,347,365``, still in 0.24).
    The landing page schema requires ``links``, and a conformance
    declaration carries only ``conformsTo``, so a client that validates a
    response against the document rejects a correct answer. The MCP tools
    inherit the schema, and on the demo the Claude connector rejected every
    result of ``getConformanceDeclaration``. The same Part 1 document
    defines ``ConformanceDeclaration`` and ``Collections``, so only the
    fragment of the reference changes. Remove once fixed upstream in
    pygeoapi.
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
    """Follow a local ``#/components/...`` reference, or return the node as it is."""
    while isinstance(node, Reference) and node.ref.startswith("#/components/"):
        _, _, section, name = node.ref.split("/", 3)
        entries = getattr(openapi.components, section, None) or {}
        node = entries.get(name.replace("~1", "/").replace("~0", "~"))
    return node


def type_execute_request_maps(openapi: OpenAPI) -> OpenAPI:
    """Declare ``inputs`` and ``outputs`` of an execute request as objects.

    The OGC API - Processes ``execute.yaml`` describes both as maps,
    through ``additionalProperties``, and gives them no ``type``. A JSON
    Schema reader may then accept any value for them, and on the demo the
    Claude connector sent ``inputs`` as a JSON string: pygeoapi answered
    400 ``'str' object has no attribute 'get'``. This runs on the
    document after its remote references are resolved, because before
    that the request body is a single ``$ref`` to the OGC file. A
    property changes only when it has ``additionalProperties`` or
    ``properties`` and no ``type``. Remove once the OGC schema declares
    the type.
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

    The OGC ``featureGeoJSON.yaml`` of Features Part 1 requires a
    ``geometry``, while RFC 7946 section 3.2 allows ``null`` for a feature
    that has no location. pygeoapi returns ``null`` when a request asks
    for ``skipGeometry=true``, and on the demo the Claude connector
    rejected those results against the tool's output schema. FastMCP
    turns ``nullable: true`` next to ``allOf`` into ``anyOf`` with
    ``null`` and drops it next to a bare ``$ref``, so a referenced
    geometry becomes ``allOf: [$ref]`` plus ``nullable: true``.

    The function looks only at ``components.schemas``. The resolver
    moves the schemas of the remote OGC documents there, and in the
    resolved document the feature schema is
    ``ogcapi-features-1__featureGeoJSON``. The call with
    ``skipGeometry=true`` in ``tests/test_mcp_tool_schemas.py`` fails if
    that stops being true. Remove once the OGC schema allows a null
    geometry.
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

    Keys the original does not have come last, in the order of the model.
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
    """The document a model holds, with nothing added and nothing retyped.

    ``exclude_unset`` keeps out the defaults the model would otherwise
    write, ``deprecated: false`` on every operation among them, so only
    what the corrections touched changes. The float fields get their
    integers back, and the document reads ``minimum: 0`` as pygeoapi and
    the OGC schemas write it. The model writes its fields in its own
    order, ``name`` and ``in`` last in a parameter, so ``like`` is the
    document to take the order of the keys from.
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
    """Every ``$ref`` under a node, whether the node is a model or plain data.

    openapi-pydantic has no visitor of its own. Iterating a model yields
    its fields and its extra members alike, and a reference can sit in
    either.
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

    Every MCP server built from our document (runtime, reload, editor
    preview) calls this on the output of ``resolve_external_refs``, so the
    three agree on the tool schemas. The document goes through the
    openapi-pydantic model once: validated, corrected, dumped.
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

    The name is resolved the way pygeoapi's ``load_plugin`` does: a short
    name through the plugin registry, anything else as a dotted path. A
    class that is not in ``CQL2_FILTERING_PROVIDERS`` still counts when
    one of its bases is, so a subclass of the SQL provider keeps the
    operation. The known classes are matched by name, without importing
    their modules and the database drivers they need.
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
    """The provider pygeoapi uses for the items of a collection.

    ``get_oas_30`` takes the first ``record`` provider when there is one,
    otherwise the first ``feature`` provider.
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
    """Describe the CQL2 operation only where the provider filters.

    pygeoapi writes ``POST /collections/{id}/items`` with a CQL2 JSON body
    for every feature and record collection (``api/itemtypes.py``, 0.24).
    Providers that do not use ``filterq``, CSV and GeoJSON among them,
    answer that request with the whole collection, and an MCP agent that
    calls the generated tool takes the result as filtered. This removes
    the operation for those collections. An editable provider keeps it,
    because the same ``POST`` adds a feature. Remove once pygeoapi writes
    the operation according to what the provider supports.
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
    """Write in the tileset description the server already answers.

    `GET /collections/{collectionId}/tiles/{tileMatrixSetId}` is the
    tileset resource. pygeoapi routes it (`starlette_app.py:195-203`) and
    answers it — measured against the demo on 2026-09-16, 200 with the
    tileset document — while `api/tiles.py` writes only the list at
    `…/tiles` (line 471) and the tile data path (line 499). Nothing in
    between, for any collection.

    OGC API - Tiles states it with the verb it reserves for requirements:
    `/req/tileset/description`, "the tileset endpoint SHALL support
    negotiation of an application/json response". So the document
    understates a server that conforms, and since the MCP tools are
    generated from the document, an agent has no way to describe a
    tileset it can already fetch tiles from.

    The operation is built from the list beside it rather than written
    from scratch: same tags, same error responses, same parameter
    references, so the addition reads like the rest of the document
    instead of like a patch. Remove once fixed upstream in pygeoapi.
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
        _build_crs_parameter("crs", "The CRS of coords and of the answer.", crs, default),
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
        _build_crs_parameter(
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
        return _build_crs_parameter(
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


def _build_crs_parameter(
    name: str, description: str, uris: list[str], default: str | None
) -> Parameter:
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
    """Declare only the tags the document's own operations use.

    Each pygeoapi API module returns a module-level tag object whether or
    not it contributes a path, and the guard meant to drop them
    (``pygeoapi/openapi.py:556``, 0.24) reads ``if not sub_tags and not
    sub_paths`` — a conjunction over a list literal that is never empty,
    so it never fires. Those module tags then go unused even when their
    spec group is active, because operations are tagged with the id of
    the collection or process they serve: on the demo, ``tiles`` and
    ``features`` had no operation while tile and feature collections were
    being served. Measured there on 2026-09-15: fifteen declared tags,
    eight of them with no operation and no description.

    An unused tag is not invalid, it is noise that spreads: a renderer
    draws an empty section for each, and a generator makes an empty group.
    Which is why the rule here is not the registry's — ``active_specs``
    answers what the configuration mounts, and would keep ``tiles``
    anyway — but the document's own: a tag survives if an operation
    claims it. Remove once fixed upstream in pygeoapi.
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
    """Generate the pygeoapi OpenAPI document with fastgeoapi corrections.

    Delegates to upstream ``pygeoapi.openapi.generate_openapi_document``
    and applies the document-level fixes this package owns (currently
    ``fix_queryables_response_schema``, Bug 3b) so that EVERY consumer
    of the generated file — pygeoapi's own /openapi endpoint, the MCP
    tool generation, external readers — inherits the corrections at the
    source instead of patching at each consumption point.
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
