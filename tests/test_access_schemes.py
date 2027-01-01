"""The configuration picks the access schemes and the chain keeps the document public."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from fastgeoapi.auth.access import (
    build_access_schemes,
    describe_access_schemes,
    protect_with_schemes,
)
from fastgeoapi.auth.schemes.api_key import ApiKeyScheme

MODES = ("OPA_ENABLED", "JWKS_ENABLED", "API_KEY_ENABLED")


def _settings(**values: object) -> SimpleNamespace:
    defaults: dict[str, object] = dict.fromkeys(MODES, False)
    defaults |= {
        "PYGEOAPI_KEY_GLOBAL": "secret",
        "OIDC_WELL_KNOWN_ENDPOINT": "https://idp/.well-known",
        "OIDC_CLIENT_ID": "client",
        "OIDC_CLIENT_SECRET": "client-secret",
        "APP_URI": "https://geo.example",
        "OPA_URL": "https://opa",
        "OAUTH2_JWKS_ENDPOINT": "https://idp/jwks",
        "OAUTH2_TOKEN_ENDPOINT": "https://idp/token",
        "OAUTH2_EXPECTED_AUDIENCE": "aud",
        "OAUTH2_EXPECTED_ISSUER": "https://idp",
    }
    return SimpleNamespace(**(defaults | values))


async def _answer(request: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


def _client(context: str) -> TestClient:
    served = Starlette(routes=[Route("/{path:path}", _answer)])
    return TestClient(protect_with_schemes(served, [ApiKeyScheme("k")], context))


def test_no_mode_builds_no_scheme():
    assert build_access_schemes(_settings()) == []


@pytest.mark.parametrize(
    "enabled",
    [
        ("OPA_ENABLED", "JWKS_ENABLED"),
        ("OPA_ENABLED", "API_KEY_ENABLED"),
        ("JWKS_ENABLED", "API_KEY_ENABLED"),
        MODES,
    ],
)
def test_two_modes_are_refused(enabled):
    with pytest.raises(ValueError, match="mutually exclusive"):
        build_access_schemes(_settings(**dict.fromkeys(enabled, True)))


def test_the_api_key_mode_builds_the_api_key_scheme():
    schemes = build_access_schemes(_settings(API_KEY_ENABLED=True))

    assert [type(scheme) for scheme in schemes] == [ApiKeyScheme]


@pytest.mark.parametrize(
    ("mode", "declared"),
    [
        ("OPA_ENABLED", [("openIdConnect", None)]),
        ("JWKS_ENABLED", [("oauth2", "pygeoapi"), ("http", "pygeoapi")]),
        ("API_KEY_ENABLED", [("apiKey", "X-API-KEY")]),
    ],
)
def test_each_mode_declares_its_schemes(mode, declared):
    schemes = describe_access_schemes(build_access_schemes(_settings(**{mode: True})))

    assert [(scheme.type, scheme.name) for scheme in schemes] == declared


def test_describing_the_opa_scheme_calls_no_identity_provider():
    with patch("fastapi_opa.auth.OIDCAuthentication") as client:
        describe_access_schemes(build_access_schemes(_settings(OPA_ENABLED=True)))

    client.assert_not_called()


def test_the_opa_client_is_built_once_for_both_mounts():
    schemes = build_access_schemes(_settings(OPA_ENABLED=True))
    with patch("fastapi_opa.auth.OIDCAuthentication") as client:
        api = protect_with_schemes(Starlette(), schemes, "/geoapi")
        admin = protect_with_schemes(Starlette(), schemes, "/geoapi")

    client.assert_called_once()
    (config,) = client.call_args.args
    assert (config.well_known_endpoint, config.app_uri, config.client_id, config.client_secret) == (
        "https://idp/.well-known",
        "https://geo.example",
        "client",
        "client-secret",
    )
    assert api.config is admin.config
    assert api.config.opa_url == "https://opa/v1/data/httpapi/authz"


def _opa_client(context: str) -> TestClient:
    """Protect the stand-in app with OPA, for a visitor who has not logged in."""
    served = Starlette(routes=[Route("/{path:path}", _answer)])
    schemes = build_access_schemes(_settings(OPA_ENABLED=True))
    with patch("fastapi_opa.auth.OIDCAuthentication") as oidc:
        oidc.return_value.authenticate.return_value = RedirectResponse("https://idp/login")
        protected = protect_with_schemes(served, schemes, context)
    return TestClient(protected, follow_redirects=False)


@pytest.mark.parametrize(
    ("context", "public"),
    [("/geoapi", "/geoapi/openapi"), ("/geoapi", "/geoapi/openapi/"), ("", "/openapi")],
)
def test_the_openapi_document_needs_no_login_with_opa(context, public):
    assert _opa_client(context).get(public, params={"f": "json"}).status_code == 200


@pytest.mark.parametrize(
    "path",
    [
        "/geo.api/collections",
        "/geo.api/openapi.json",
        "/geo.api/openapiX",
        "/geo.api/openapi/extra",
        "/geoXapi/openapi",
        "/docs",
        "/x/geo.api/openapi",
    ],
)
def test_other_paths_need_the_login_with_opa(path):
    response = _opa_client("/geo.api").get(path)

    assert (response.status_code, response.headers["location"]) == (307, "https://idp/login")


@pytest.mark.parametrize(
    "path", ["/geoapi/openapi.json", "/geoapi/docs", "/geoapi/redoc", "/geoapi/openapiX"]
)
def test_only_the_openapi_document_is_public_with_bearer_tokens(path):
    served = Starlette(routes=[Route("/{path:path}", _answer)])
    schemes = build_access_schemes(_settings(JWKS_ENABLED=True))
    client = TestClient(protect_with_schemes(served, schemes, "/geoapi"))

    assert client.get(path).status_code == 401
    assert client.get("/geoapi/openapi").status_code == 200


@pytest.mark.parametrize(
    ("context", "public"),
    [
        ("/geoapi", "/geoapi/openapi"),
        ("/geoapi", "/geoapi/openapi/"),
        ("", "/openapi"),
        ("/", "/openapi"),
    ],
)
def test_the_openapi_document_stays_public(context, public):
    assert _client(context).get(public, params={"f": "json"}).status_code == 200


@pytest.mark.parametrize(
    "path", ["/geoapi/openapi.evil", "/geoapi/openapix", "/geoapi/openapi/extra", "/geoapi/"]
)
def test_other_paths_need_the_key(path):
    assert _client("/geoapi").get(path).status_code == 401
