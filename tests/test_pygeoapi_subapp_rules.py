"""What the pygeoapi sub-app takes from the server settings of its configuration."""

import copy
from pathlib import Path

import pytest
from pygeoapi.util import yaml_load
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.testclient import TestClient

from fastgeoapi.pygeoapi.factory import build_openapi, build_pygeoapi_subapp

CONTEXT = "/geoapi"
"""Where the server mounts the sub-app, as FASTGEOAPI_CONTEXT does."""


@pytest.fixture(name="config", scope="module")
def load_config() -> dict:
    with Path("tests/data/pygeoapi-config.yml").open() as handle:
        return yaml_load(handle)


def _serve(config: dict, **server) -> TestClient:
    configured = copy.deepcopy(config)
    configured["server"].update(server)
    subapp = build_pygeoapi_subapp(configured, build_openapi(configured), pages=None)
    root = Starlette(routes=[Mount(CONTEXT, app=subapp)])
    return TestClient(root, raise_server_exceptions=False)


def test_the_subapp_keeps_its_api_in_the_state(config):
    subapp = build_pygeoapi_subapp(config, build_openapi(config), pages=None)

    assert subapp.state.api.config is config


def test_strict_slashes_keep_the_landing_page(config):
    client = _serve(config, api_rules={"strict_slashes": True})

    assert client.get(f"{CONTEXT}/", params={"f": "json"}).status_code == 200


def test_a_url_prefix_serves_the_static_files_under_it(config):
    client = _serve(config, api_rules={"url_prefix": "v1"})

    assert client.get(f"{CONTEXT}/v1/static/img/logo.png").status_code == 200
    assert client.get(f"{CONTEXT}/static/img/logo.png").status_code == 200


def test_local_ogc_schemas_are_served(config, tmp_path):
    (tmp_path / "common.json").write_text("{}")
    client = _serve(config, ogc_schemas_location=str(tmp_path))

    assert client.get(f"{CONTEXT}/schemas/common.json").status_code == 200


def test_cors_in_the_configuration_adds_no_header_of_its_own(config):
    client = _serve(config, cors=True)

    response = client.get(
        f"{CONTEXT}/", params={"f": "json"}, headers={"Origin": "https://example.org"}
    )

    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers
