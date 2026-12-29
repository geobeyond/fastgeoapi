"""The HTTP exception handler keeps the headers the exception carries."""

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException

from fastgeoapi.utils.request_exceptions import http_exception_handler


def _build_app() -> FastAPI:
    app = FastAPI()
    app.add_exception_handler(HTTPException, http_exception_handler)

    @app.get("/thing")
    def get_thing() -> dict:
        return {}

    @app.get("/slow")
    def get_slow() -> dict:
        raise HTTPException(503, detail="busy", headers={"Retry-After": "30"})

    return app


def test_a_wrong_method_answers_405_with_the_allowed_methods():
    response = TestClient(_build_app()).post("/thing")

    assert response.status_code == 405
    assert response.headers["allow"] == "GET"
    assert response.json() == {"detail": "Method Not Allowed"}


def test_the_headers_of_a_raised_exception_reach_the_client():
    response = TestClient(_build_app()).get("/slow")

    assert response.status_code == 503
    assert response.headers["retry-after"] == "30"
    assert response.json() == {"detail": "busy"}


def test_an_exception_without_headers_answers_its_detail():
    response = TestClient(_build_app()).get("/missing")

    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}
