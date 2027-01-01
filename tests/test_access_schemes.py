"""The configuration picks the access schemes and the chain keeps the document public."""

import sys
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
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
        "OAUTH2_TOKEN_ENDPOINT": "https://idp/token",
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


def test_describing_the_schemes_builds_no_provider(monkeypatch):
    monkeypatch.delitem(sys.modules, "fastgeoapi.config.auth", raising=False)

    for mode in ("OPA_ENABLED", "JWKS_ENABLED"):
        describe_access_schemes(build_access_schemes(_settings(**{mode: True})))

    assert "fastgeoapi.config.auth" not in sys.modules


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
