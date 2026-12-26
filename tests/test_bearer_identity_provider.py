"""The bearer app validates tokens against the local identity provider."""

from fastapi.testclient import TestClient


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
