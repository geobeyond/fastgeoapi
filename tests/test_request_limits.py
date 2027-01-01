"""The application bounds request bodies and keeps its own docs pages off."""

from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError


def _build_client(**settings: Any):
    # Imported here: other tests purge fastgeoapi from sys.modules.
    from fastgeoapi import main

    settings |= dict.fromkeys(("API_KEY_ENABLED", "JWKS_ENABLED", "OPA_ENABLED"), False)
    with patch.multiple(main.cfg, **settings):
        return TestClient(main.create_app())


def _stream(size):
    for _ in range(size // 10):
        yield b"x" * 10


ITEMS = "/geoapi/collections/obs/items"


@pytest.mark.parametrize("body", [b"x" * 200, _stream], ids=["declared", "chunked"])
def test_a_body_over_the_limit_answers_413(body):
    client = _build_client(FASTGEOAPI_MAX_BODY_SIZE=100)

    response = client.post(ITEMS, content=body(200) if callable(body) else body)

    assert response.status_code == 413


def test_a_body_at_the_limit_reaches_pygeoapi():
    client = _build_client(FASTGEOAPI_MAX_BODY_SIZE=100)

    assert client.post(ITEMS, content=b"x" * 100).status_code == 400


def test_zero_removes_the_limit():
    client = _build_client(FASTGEOAPI_MAX_BODY_SIZE=0)

    assert client.post(ITEMS, content=b"x" * 200).status_code == 400


def test_the_limits_have_defaults_and_refuse_negative_sizes(monkeypatch):
    from fastgeoapi.config.app import DevConfig

    for name in ("FASTGEOAPI_MAX_BODY_SIZE", "FASTGEOAPI_MCP_TOKEN_MAX_BODY_SIZE"):
        monkeypatch.delenv(f"DEV_{name}", raising=False)
    settings = DevConfig()

    assert settings.FASTGEOAPI_MAX_BODY_SIZE == 10 * 1024 * 1024
    assert settings.FASTGEOAPI_MCP_TOKEN_MAX_BODY_SIZE == 64 * 1024
    for name in ("FASTGEOAPI_MAX_BODY_SIZE", "FASTGEOAPI_MCP_TOKEN_MAX_BODY_SIZE"):
        with monkeypatch.context() as patched, pytest.raises(ValidationError, match=name):
            patched.setenv(f"DEV_{name}", "-1")
            DevConfig()


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
@pytest.mark.parametrize(("enabled", "status"), [(False, 404), (True, 200)])
def test_the_root_docs_answer_only_when_switched_on(path, enabled, status):
    client = _build_client(FASTGEOAPI_ROOT_DOCS=enabled)

    assert client.get(path).status_code == status


def test_the_root_docs_are_off_by_default(monkeypatch):
    from fastgeoapi.config.app import DevConfig

    monkeypatch.delenv("DEV_FASTGEOAPI_ROOT_DOCS", raising=False)

    assert DevConfig().FASTGEOAPI_ROOT_DOCS is False


def test_the_api_document_stays_when_the_root_docs_are_off():
    client = _build_client(FASTGEOAPI_ROOT_DOCS=False)

    assert client.get("/geoapi/openapi", params={"f": "json"}).status_code == 200
