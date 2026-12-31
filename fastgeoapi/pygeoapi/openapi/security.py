"""Secure the operations of the pygeoapi OpenAPI document."""

from openapi_pydantic.v3.v3_0 import OpenAPI, PathItem, SecurityScheme
from pydantic_core import ValidationError

from fastgeoapi.auth.models import unauthorized
from fastgeoapi.config.logging import create_logger
from fastgeoapi.pygeoapi.models import not_found
from fastgeoapi.pygeoapi.openapi.overrides import fix_queryables_response_schema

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
    """Describe what the validation checks on each scheme that carries a JWT.

    A scheme of type ``oauth2`` or with ``bearerFormat: JWT`` gets a
    description when it has none. The tokens of both go through the same
    validation. The text, which OWASP API2:2023 asks for, says the
    algorithm comes from the provider's key set and never from the token
    header (RFC 8725, section 3.1). Issuer and audience are checked only
    when ``OAUTH2_EXPECTED_ISSUER`` and ``OAUTH2_EXPECTED_AUDIENCE`` are
    set.

    Parameters
    ----------
    content
        The OpenAPI document as a mapping, changed in place.
    """
    schemes = (content.get("components") or {}).get("securitySchemes") or {}
    for scheme in schemes.values():
        if not isinstance(scheme, dict):
            continue
        if scheme.get("type") != "oauth2" and scheme.get("bearerFormat") != "JWT":
            continue
        scheme.setdefault(
            "description",
            "Bearer JWT verified against the identity provider's published JWKS. "
            "The signing algorithm is taken from that key set and never from the "
            "token header, which is the RFC8725 section 3.1 defence against "
            "algorithm confusion. A token without exp is refused. Issuer and "
            "audience are enforced as essential "
            "claims when OAUTH2_EXPECTED_ISSUER and OAUTH2_EXPECTED_AUDIENCE are "
            "configured; without them those claims are not checked.",
        )


def augment_security(doc: str, security_schemes: list[SecurityScheme]) -> OpenAPI:
    """Secure the operations of a pygeoapi document with the auth mode's schemes.

    On every path outside ``/openapi``, the ``get``, ``post``, ``options``
    and ``delete`` operations accept any of the declared schemes, and those
    with responses declare a 401. Without a declared scheme the operations
    stay as pygeoapi wrote them. The queryables schema is fixed on the way,
    and the servers and the JWT validation are described.

    Parameters
    ----------
    doc
        The OpenAPI document as JSON.
    security_schemes
        The schemes of the auth mode. Each one is declared under
        ``pygeoapi <type>``, as in ``pygeoapi oauth2``, and none when one
        of them has a type OpenAPI 3.0 does not define.

    Returns
    -------
    OpenAPI
        The secured document.

    Raises
    ------
    ValidationError
        If ``doc`` is not a valid OpenAPI 3.0 document.
    """
    try:
        openapi = OpenAPI.model_validate_json(doc)
    except ValidationError as e:
        logger.error(e)
        raise
    # The served document gets the queryables schema the MCP tools get.
    fix_queryables_response_schema(openapi)
    declared = _dump_security_schemes(security_schemes)
    content = openapi.model_dump(by_alias=True, exclude_none=True)
    components = content.get("components")
    if components:
        components["securitySchemes"] = declared
    content["components"] = components
    describe_servers(content)
    describe_jwt_validation(content)
    paths = openapi.paths or {}
    for path, item in paths.items():
        if declared and not path.startswith(_PUBLIC_PATH):
            _secure_path(item, list(declared))
    if paths:
        content["paths"] = paths
    return OpenAPI(**content)


#: The path prefix the auth middleware lets through without credentials.
_PUBLIC_PATH = "/openapi"


#: The scheme types an OpenAPI 3.0 document can declare.
_SCHEME_TYPES = ("http", "apiKey", "oauth2", "openIdConnect")

#: The methods whose operations are secured.
_SECURED_METHODS = ("get", "post", "options", "delete")


def _dump_security_schemes(security_schemes: list[SecurityScheme]) -> dict[str, dict]:
    """Dump the security schemes to declare, each under its type.

    Parameters
    ----------
    security_schemes
        The schemes of the auth mode.

    Returns
    -------
    dict of str to dict
        Each scheme under ``pygeoapi <type>``, in the given order. Of two
        schemes with the same type the last one is kept. An empty mapping
        when a scheme has a type OpenAPI 3.0 does not define.
    """
    if not all(scheme.type in _SCHEME_TYPES for scheme in security_schemes):
        return {}
    return {
        f"pygeoapi {scheme.type}": scheme.model_dump(by_alias=True, exclude_none=True)
        for scheme in security_schemes
    }


def _secure_path(item: PathItem, keys: list[str]) -> None:
    """Require one of the schemes on the operations of a path and declare their 401.

    An ``OPTIONS`` operation also declares a 404, which pygeoapi leaves out.
    An operation without responses gets the requirement only.

    Parameters
    ----------
    item
        The path, changed in place.
    keys
        The names of the schemes, any of which grants access.
    """
    for method in _SECURED_METHODS:
        operation = getattr(item, method)
        if operation is None:
            continue
        operation.security = [{key: []} for key in keys]
        if operation.responses:
            operation.responses.update(unauthorized)
            if method == "options":
                operation.responses.update(not_found)
