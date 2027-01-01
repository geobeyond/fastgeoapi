"""ROOT_PATH reaches the requests without FastAPI's deprecated root_path."""

import warnings
from unittest.mock import patch

from fastapi import Request
from fastapi.exceptions import FastAPIDeprecationWarning
from fastapi.testclient import TestClient


def _build_app(root_path):
    # Imported here: other tests purge fastgeoapi from sys.modules.
    from fastgeoapi import main

    with patch.multiple(main.cfg, ROOT_PATH=root_path, FASTGEOAPI_ROOT_DOCS=True):
        app = main.create_app()

    @app.get("/root-path")
    def read_root_path(request: Request) -> str:
        return request.scope["root_path"]

    return app


def test_a_root_path_builds_without_a_deprecation_warning():
    with warnings.catch_warnings():
        warnings.simplefilter("error", FastAPIDeprecationWarning)
        _build_app("/proxy")


def test_the_root_path_reaches_the_request():
    client = TestClient(_build_app("/proxy"))

    assert client.get("/root-path").json() == "/proxy"


def test_the_openapi_servers_carry_the_root_path():
    client = TestClient(_build_app("/proxy"))

    assert client.get("/openapi.json").json()["servers"] == [{"url": "/proxy"}]


def test_without_a_root_path_the_scope_is_left_alone():
    client = TestClient(_build_app(None), root_path="/outer")

    assert client.get("/root-path").json() == "/outer"
