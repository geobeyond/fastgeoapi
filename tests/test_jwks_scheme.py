"""The JWKS scheme accepts bearer tokens its engine validates."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import httpx2
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from fastgeoapi.auth.access import AccessMiddleware
from fastgeoapi.auth.auth_jwks import JWKSAuthentication, JWKSConfig
from fastgeoapi.auth.exceptions import Oauth2Error
from fastgeoapi.auth.schemes.jwks import JwksScheme
from fastgeoapi.interfaces.auth import AccessScheme

CLAIMS = {"sub": "alice", "aud": "aud"}


def _settings(enabled: bool | None = True) -> SimpleNamespace:
    return SimpleNamespace(
        JWKS_ENABLED=enabled,
        OAUTH2_JWKS_ENDPOINT="https://idp/jwks",
        OAUTH2_EXPECTED_AUDIENCE="aud",
        OAUTH2_EXPECTED_ISSUER="https://idp",
        OAUTH2_TOKEN_ENDPOINT="https://idp/token",
    )


def _scheme(audience: str | None = "aud") -> JwksScheme:
    engine = JWKSAuthentication(JWKSConfig(jwks_uri="https://idp/jwks", expected_issuer="x"))
    return JwksScheme(engine, token_url="https://idp/token", audience=audience)


async def _answer(request: Request) -> PlainTextResponse:
    return PlainTextResponse(request.scope["state"]["principal"].subject)


def _client(scheme: JwksScheme) -> TestClient:
    served = Starlette(routes=[Route("/{path:path}", _answer)])
    return TestClient(AccessMiddleware(served, schemes=[scheme], public_paths=set()))


def _get(scheme: JwksScheme, outcome: object = None, **headers: str) -> httpx2.Response:
    decode = AsyncMock(side_effect=outcome) if isinstance(outcome, Exception) else None
    decode = decode or AsyncMock(return_value=CLAIMS)
    with patch.object(scheme.engine, "decode_token", decode):
        return _client(scheme).get("/geoapi/", headers=headers)


def test_the_scheme_satisfies_the_protocol():
    assert isinstance(_scheme(), AccessScheme)


@pytest.mark.parametrize("enabled", [None, False])
def test_the_scheme_is_off_when_the_mode_is_off(enabled):
    assert JwksScheme.from_settings(_settings(enabled)) is None


@pytest.mark.parametrize("endpoint", [None, "", "  "])
def test_the_mode_needs_the_key_set_endpoint(endpoint):
    settings = _settings()
    settings.OAUTH2_JWKS_ENDPOINT = endpoint

    with pytest.raises(ValueError, match="OAUTH2_JWKS_ENDPOINT is missing"):
        JwksScheme.from_settings(settings)


def test_the_scheme_reads_the_issuer_settings():
    scheme = JwksScheme.from_settings(_settings())

    assert scheme is not None
    assert scheme.engine.config == JWKSConfig(
        jwks_uri="https://idp/jwks", expected_audience="aud", expected_issuer="https://idp"
    )


def test_a_valid_token_passes_with_its_subject():
    scheme = _scheme()
    decode = AsyncMock(return_value=CLAIMS)
    with patch.object(scheme.engine, "decode_token", decode):
        response = _client(scheme).get("/geoapi/", headers={"Authorization": "Bearer tok"})

    assert (response.status_code, response.text) == (200, "alice")
    decode.assert_awaited_once_with("tok")


@pytest.mark.asyncio
async def test_the_claims_are_read_only():
    scheme = _scheme()
    conn = Request({"type": "http", "headers": [(b"authorization", b"Bearer tok")]})
    with patch.object(scheme.engine, "decode_token", AsyncMock(return_value=CLAIMS)):
        principal = await scheme.authenticate(conn)

    assert principal.claims["sub"] == "alice"
    with pytest.raises(TypeError):
        principal.claims["sub"] = "mallory"  # ty: ignore[invalid-assignment]


def test_the_scheme_name_is_case_insensitive():
    assert _get(_scheme(), Authorization="bearer tok").status_code == 200


def test_a_missing_header_answers_401_without_error():
    scheme = _scheme()
    decode = AsyncMock(return_value=CLAIMS)
    with patch.object(scheme.engine, "decode_token", decode):
        response = _client(scheme).get("/geoapi/")

    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}
    assert response.headers["www-authenticate"] == 'Bearer realm="aud"'
    decode.assert_not_awaited()


def test_another_scheme_is_not_a_bearer_token():
    response = _get(_scheme(), Authorization="Basic dXNlcjpwYXNz")

    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}
    assert "error=" not in response.headers["www-authenticate"]


@pytest.mark.parametrize("header", ["Bearer", "Bearer ", "Bearer    "])
def test_a_bearer_without_a_token_is_refused(header):
    response = _get(_scheme(), Authorization=header)

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid credentials"}
    assert 'error="invalid_token"' in response.headers["www-authenticate"]


def test_a_rejected_token_answers_401_with_invalid_token():
    refusal = Oauth2Error("Invalid audience: expected aud")
    response = _get(_scheme(), refusal, Authorization="Bearer tok")

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid credentials"}
    assert response.headers["www-authenticate"] == 'Bearer realm="aud", error="invalid_token"'


def test_an_unreachable_key_set_answers_401():
    response = _get(_scheme(), httpx.ConnectError("down"), Authorization="Bearer tok")

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid credentials"}


def _log_refusal(error: Exception) -> MagicMock:
    """Record what the engine and the middleware log when the keys raise ``error``."""
    scheme, logger = _scheme(), MagicMock()
    with (
        patch.dict(AccessMiddleware.__call__.__globals__, {"logger": logger}),
        patch.dict(JWKSAuthentication.decode_token.__globals__, {"logger": logger}),
        patch.object(scheme.engine, "get_jwks", AsyncMock(side_effect=error)),
    ):
        response = _client(scheme).get("/geoapi/", headers={"Authorization": "Bearer secret-token"})
    assert response.status_code == 401
    return logger


def test_the_token_never_reaches_the_log():
    logger = _log_refusal(RuntimeError("cannot parse secret-token"))

    assert "RuntimeError" in str(logger.error.mock_calls)
    assert "secret-token" not in str(logger.mock_calls)


def test_a_failed_key_download_names_its_error_in_the_log():
    logger = _log_refusal(httpx.ConnectTimeout(""))

    assert "ConnectTimeout" in str(logger.error.mock_calls)


def test_a_refused_token_is_not_logged_as_an_error():
    logger = _log_refusal(Oauth2Error("Invalid audience: expected aud"))

    logger.error.assert_not_called()
    assert "Invalid audience: expected aud" in str(logger.info.mock_calls)


def test_the_realm_falls_back_to_the_base_url():
    response = _get(_scheme(audience=None))

    assert response.headers["www-authenticate"] == 'Bearer realm="http://testserver/"'


def test_the_scheme_declares_oauth2_and_bearer():
    oauth2, bearer = _scheme().describe()

    assert (oauth2.type, oauth2.name) == ("oauth2", "pygeoapi")
    assert oauth2.flows.clientCredentials.tokenUrl == "https://idp/token"
    assert (bearer.type, bearer.name, bearer.scheme, bearer.bearerFormat) == (
        "http",
        "pygeoapi",
        "bearer",
        "JWT",
    )
