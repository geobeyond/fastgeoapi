"""The bearer app validates tokens against the local identity provider."""

from fastapi.testclient import TestClient


def _find_access_middleware(app, path):
    layer = next(route.app for route in app.routes if getattr(route, "path", None) == path)
    while type(layer).__name__ != "AccessMiddleware":
        layer = layer.app
    return layer


def test_a_token_of_the_identity_provider_is_accepted(protected_bearer_app, iam_bearer_token):
    response = TestClient(protected_bearer_app).get(
        "/geoapi/collections", headers={"Authorization": f"Bearer {iam_bearer_token}"}
    )

    assert response.status_code == 200


def test_a_token_for_another_audience_is_refused(protected_bearer_app, iam_other_token):
    response = TestClient(protected_bearer_app).get(
        "/geoapi/collections", headers={"Authorization": f"Bearer {iam_other_token}"}
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid credentials"}
    assert 'error="invalid_token"' in response.headers["www-authenticate"]


def test_a_request_without_a_token_is_challenged(protected_bearer_app, iam_bearer_client):
    response = TestClient(protected_bearer_app).get("/geoapi/collections")

    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}
    assert response.headers["www-authenticate"] == f'Bearer realm="{iam_bearer_client.client_id}"'


def test_options_passes_without_a_token(protected_bearer_app):
    response = TestClient(protected_bearer_app).options("/geoapi/collections")

    assert response.status_code != 401


def test_the_openapi_document_needs_no_token(protected_bearer_app):
    response = TestClient(protected_bearer_app).get("/geoapi/openapi", params={"f": "json"})

    assert response.status_code == 200


def test_the_api_and_admin_mounts_share_one_scheme(protected_bearer_app):
    api = _find_access_middleware(protected_bearer_app, "/geoapi")
    admin = _find_access_middleware(protected_bearer_app, "/admin")

    assert len(api.schemes) == 1
    assert admin.schemes[0] is api.schemes[0]
