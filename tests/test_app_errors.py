"""The root app answers errors with the project's JSON bodies."""

from fastapi import HTTPException
from fastapi.testclient import TestClient


def _create_client():
    # Imported here: other tests purge fastgeoapi from sys.modules.
    from fastgeoapi import main
    from fastgeoapi.utils.app_exceptions import AppExceptionError

    app = main.create_app()

    @app.get("/app-error")
    def raise_app_error() -> None:
        raise AppExceptionError(409, "conflict", {"id": 1})

    @app.get("/http-error")
    def raise_http_error() -> None:
        raise HTTPException(status_code=418, detail="teapot")

    @app.get("/count")
    def read_count(n: int) -> int:
        return n

    return TestClient(app)


def test_an_application_error_answers_with_its_status_and_context():
    response = _create_client().get("/app-error")

    assert response.status_code == 409
    assert response.json() == {"error": "conflict", "context": {"id": 1}}


def test_an_http_error_answers_with_its_detail():
    response = _create_client().get("/http-error")

    assert response.status_code == 418
    assert response.json() == {"detail": "teapot"}


def test_an_invalid_parameter_answers_422_with_the_errors():
    response = _create_client().get("/count", params={"n": "x"})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["query", "n"]


def test_a_validation_error_does_not_repeat_the_input():
    response = _create_client().get("/count", params={"n": "s3cr3t"})

    assert response.status_code == 422
    assert "input" not in response.json()["detail"][0]
    assert "s3cr3t" not in response.text


def test_the_probes_answer_without_credentials():
    client = _create_client()

    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").json() == {"status": "ready"}
