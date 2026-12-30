"""Test the middleware that secures the pygeoapi OpenAPI document."""

import json

import pytest
from httpx import ASGITransport, AsyncClient
from openapi_pydantic.v3.v3_0 import SecurityScheme
from starlette.responses import JSONResponse

from fastgeoapi.middleware.pygeoapi import OpenapiSecurityMiddleware, routes_with_openapi

_ERROR = {"code": "InvalidParameterValue", "description": "Invalid format requested"}


async def _answer_invalid_format(scope, receive, send):
    """Answer like pygeoapi does for an unknown ``f`` value."""
    await JSONResponse(_ERROR, status_code=400)(scope, receive, send)


@pytest.mark.asyncio
async def test_an_error_from_pygeoapi_reaches_the_client_unchanged() -> None:
    """An error pygeoapi returns for the document is passed through as is."""
    app = OpenapiSecurityMiddleware(
        _answer_invalid_format,
        security_schemes=[
            SecurityScheme(type="apiKey", name="X-API-KEY", security_scheme_in="header")
        ],
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(routes_with_openapi[0], params={"f": "xyz"})

    assert response.status_code == 400
    assert json.loads(response.content) == _ERROR
