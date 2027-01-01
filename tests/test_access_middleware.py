"""The access middleware asks each scheme in turn and answers 401 for all of them."""

from unittest.mock import AsyncMock

import pytest
from openapi_pydantic.v3.v3_0 import SecurityScheme
from starlette.applications import Starlette
from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient, WebSocketDenialResponse
from starlette.websockets import WebSocket

from fastgeoapi.auth.access import AccessMiddleware
from fastgeoapi.interfaces.auth import AccessScheme, CredentialsRefusedError, Principal

PUBLIC = {"/geoapi/openapi", "/geoapi/openapi/"}


class FakeScheme:
    """A scheme that answers as told and records the challenges it gave."""

    def __init__(self, name: str, outcome: Principal | Response | Exception | None = None) -> None:
        self.name = name
        self.outcome = outcome
        self.called = False
        self.refused: list[bool] = []

    @classmethod
    def from_settings(cls, settings: object) -> None:
        return None

    def describe(self) -> list[SecurityScheme]:
        return []

    def challenge(self, conn: HTTPConnection, refused: bool) -> str:
        self.refused.append(refused)
        return f'Fake realm="{self.name}"'

    async def authenticate(self, conn: HTTPConnection) -> Principal | Response | None:
        self.called = True
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def accepting(name: str = "accepting") -> FakeScheme:
    return FakeScheme(name, Principal(scheme=name, subject="someone"))


def absent(name: str = "absent") -> FakeScheme:
    return FakeScheme(name)


def refusing(name: str = "refusing") -> FakeScheme:
    return FakeScheme(name, CredentialsRefusedError("bad"))


async def _read_principal(request: Request) -> JSONResponse:
    principal = request.scope.get("state", {}).get("principal")
    return JSONResponse({"scheme": principal.scheme if principal else None})


def _client(*schemes: FakeScheme) -> TestClient:
    served = Starlette(routes=[Route("/{path:path}", _read_principal, methods=["GET", "OPTIONS"])])
    return TestClient(AccessMiddleware(served, schemes=schemes, public_paths=PUBLIC))


def test_a_fake_scheme_satisfies_the_protocol():
    assert isinstance(absent(), AccessScheme)


def test_the_first_principal_passes_and_is_in_the_state():
    response = _client(absent(), accepting()).get("/geoapi/")

    assert response.status_code == 200
    assert response.json() == {"scheme": "accepting"}


def test_no_credentials_answers_401_with_every_challenge():
    response = _client(absent("a"), absent("b")).get("/geoapi/")

    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}
    assert response.headers.get_list("www-authenticate") == [
        'Fake realm="a"',
        'Fake realm="b"',
    ]


def test_refused_credentials_answer_401_and_stop():
    after = accepting()

    response = _client(refusing(), after).get("/geoapi/")

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid credentials"}
    assert not after.called


def test_the_challenge_knows_the_credentials_were_refused():
    refused, missing = refusing(), absent()

    _client(missing, refused).get("/geoapi/")

    assert refused.refused == [True]
    assert missing.refused == [False]


def test_a_response_from_a_scheme_is_sent_as_is():
    redirecting = FakeScheme("redirecting", RedirectResponse("/login", status_code=303))

    response = _client(redirecting).get("/geoapi/", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


@pytest.mark.parametrize("path", ["/geoapi/openapi", "/geoapi/openapi/"])
def test_the_public_paths_pass_without_credentials(path):
    response = _client(absent()).get(path, params={"f": "json"})

    assert response.status_code == 200


@pytest.mark.parametrize("path", ["/geoapi/openapiX", "/geoapi/openapi/extra"])
def test_a_path_that_only_starts_like_a_public_one_is_protected(path):
    response = _client(absent()).get(path)

    assert response.status_code == 401


def test_options_passes_without_credentials():
    scheme = absent()

    response = _client(scheme).options("/geoapi/collections")

    assert response.status_code == 200
    assert not scheme.called


@pytest.mark.asyncio
async def test_lifespan_passes_through():
    inner = AsyncMock()
    scheme = absent()
    middleware = AccessMiddleware(inner, schemes=[scheme], public_paths=PUBLIC)
    scope = {"type": "lifespan"}

    await middleware(scope, AsyncMock(), AsyncMock())

    inner.assert_awaited_once()
    assert inner.await_args.args[0] is scope
    assert not scheme.called


async def _echo(websocket: WebSocket) -> None:
    await websocket.accept()
    await websocket.send_text("open")
    await websocket.close()


def _websocket_client(*schemes: FakeScheme) -> TestClient:
    served = Starlette(routes=[WebSocketRoute("/geoapi/ws", _echo)])
    return TestClient(AccessMiddleware(served, schemes=schemes, public_paths=PUBLIC))


def test_a_websocket_without_credentials_is_refused_with_401():
    with pytest.raises(WebSocketDenialResponse) as denial:
        with _websocket_client(absent("a")).websocket_connect("/geoapi/ws"):
            pass

    assert denial.value.status_code == 401
    assert denial.value.json() == {"detail": "Not authenticated"}
    assert denial.value.headers["www-authenticate"] == 'Fake realm="a"'


def test_a_websocket_with_credentials_opens():
    with _websocket_client(accepting()).websocket_connect("/geoapi/ws") as websocket:
        assert websocket.receive_text() == "open"
