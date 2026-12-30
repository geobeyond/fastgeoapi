"""Test the security headers every response carries."""

import pytest
from fastapi.testclient import TestClient


@pytest.mark.parametrize("path", ["/geoapi/collections?f=json", "/geoapi/?f=html", "/healthz"])
def test_a_response_forbids_content_sniffing(unprotected_app, path) -> None:
    """The browser takes the declared Content-Type and never guesses another."""
    response = TestClient(unprotected_app).get(path)
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("path", ["/geoapi/collections?f=json", "/geoapi/?f=html"])
def test_a_response_hides_the_server_version(unprotected_app, path) -> None:
    """No response tells a scanner which pygeoapi release runs behind it."""
    response = TestClient(unprotected_app).get(path)
    assert "x-powered-by" not in response.headers
