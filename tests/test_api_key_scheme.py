"""The API key scheme compares the key in constant time and names only one key."""

import hmac
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from openapi_pydantic.v3.v3_0 import SecurityScheme
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from fastgeoapi.auth.access import AccessMiddleware
from fastgeoapi.auth.schemes import api_key as api_key_module
from fastgeoapi.auth.schemes.api_key import ApiKeyScheme
from fastgeoapi.interfaces.auth import AccessScheme


def _settings(enabled: bool | None = True, key: str | None = "secret") -> SimpleNamespace:
    return SimpleNamespace(API_KEY_ENABLED=enabled, PYGEOAPI_KEY_GLOBAL=key)


async def _answer(request: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


def _client(scheme: ApiKeyScheme | None = None) -> TestClient:
    served = Starlette(routes=[Route("/{path:path}", _answer)])
    protected = AccessMiddleware(
        served, schemes=[scheme or ApiKeyScheme("secret")], public_paths=set()
    )
    return TestClient(protected)


def test_the_scheme_satisfies_the_protocol():
    assert isinstance(ApiKeyScheme("secret"), AccessScheme)


@pytest.mark.parametrize("enabled", [None, False])
def test_the_scheme_is_off_when_the_mode_is_off(enabled):
    assert ApiKeyScheme.from_settings(_settings(enabled=enabled)) is None


@pytest.mark.parametrize("key", [None, ""])
def test_the_mode_without_a_key_is_refused(key):
    with pytest.raises(ValueError, match="pygeoapi API KEY is missing"):
        ApiKeyScheme.from_settings(_settings(key=key))


def test_the_mode_with_a_key_builds_the_scheme():
    scheme = ApiKeyScheme.from_settings(_settings())

    assert isinstance(scheme, ApiKeyScheme)
    assert _client(scheme).get("/", headers={"X-API-KEY": "secret"}).status_code == 200


def test_the_right_key_passes():
    response = _client().get("/geoapi/", headers={"X-API-KEY": "secret"})

    assert response.status_code == 200
    assert response.text == "ok"


def test_a_missing_header_answers_401_with_a_challenge():
    response = _client().get("/geoapi/")

    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}
    assert response.headers["www-authenticate"] == 'ApiKey realm="http://testserver/"'


@pytest.mark.parametrize("sent", ["wrong", "", "secret ", "sécret"])
def test_a_wrong_key_answers_401(sent):
    response = _client().get("/geoapi/", headers={"X-API-KEY": sent.encode("utf-8")})

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid credentials"}
    assert response.headers["www-authenticate"] == 'ApiKey realm="http://testserver/"'


def test_a_key_outside_ascii_passes_when_it_matches():
    response = _client(ApiKeyScheme("sécret")).get(
        "/geoapi/", headers={"X-API-KEY": "sécret".encode()}
    )

    assert response.status_code == 200


def test_the_comparison_runs_in_constant_time():
    with patch.object(api_key_module.hmac, "compare_digest", wraps=hmac.compare_digest) as compare:
        _client().get("/geoapi/", headers={"X-API-KEY": "wrong"})

    compare.assert_called_once()
    assert all(isinstance(value, bytes) for value in compare.call_args.args)


def test_other_key_variables_are_not_keys(monkeypatch):
    monkeypatch.setenv("PYGEOAPI_KEY_OTHER", "other")

    response = _client().get("/geoapi/", headers={"X-API-KEY": "other"})

    assert response.status_code == 401


def test_ignored_key_variables_are_named_at_startup(monkeypatch):
    monkeypatch.setenv("PYGEOAPI_KEY_OTHER", "hidden-value")
    monkeypatch.setenv("PYGEOAPI_KEY_GLOBAL", "secret")
    logger = MagicMock()

    with patch.dict(ApiKeyScheme.from_settings.__func__.__globals__, {"logger": logger}):
        ApiKeyScheme.from_settings(_settings())

    logger.warning.assert_called_once()
    message = str(logger.warning.call_args)
    assert "PYGEOAPI_KEY_OTHER" in message
    assert "PYGEOAPI_KEY_GLOBAL" not in message
    assert "hidden-value" not in message
    assert "secret" not in message


def test_no_warning_without_ignored_key_variables(monkeypatch):
    for name in [name for name in os.environ if name.startswith("PYGEOAPI_KEY_")]:
        monkeypatch.delenv(name)
    logger = MagicMock()

    with patch.dict(ApiKeyScheme.from_settings.__func__.__globals__, {"logger": logger}):
        ApiKeyScheme.from_settings(_settings())

    logger.warning.assert_not_called()


def test_the_scheme_declares_the_header():
    assert ApiKeyScheme("secret").describe() == [
        SecurityScheme(type="apiKey", name="X-API-KEY", security_scheme_in="header")
    ]
