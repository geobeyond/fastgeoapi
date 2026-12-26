"""Configuration for tests."""

import datetime
import json
import os
import socket
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any
from unittest import mock

import httpx
import portpicker
import pytest
import schemathesis
import uvicorn
from typer.testing import CliRunner

#: The configuration every test builds on. Small, local, and owned by the
#: suite — unlike `pygeoapi-config.yml`, which is the document the
#: deployment reads and therefore names collections that live in buckets.
TEST_CONFIG = "tests/data/pygeoapi-config.yml"

# This has to happen BEFORE `fastgeoapi.config.app` is imported: settings are
# built once at import time and memoised, so a value set afterwards is
# never seen. The CLI copies `cfg.PYGEOAPI_CONFIG` straight into the
# environment, which is how the developer's own `.env` was reaching a
# test that had carefully set its own.
for _name in ("PYGEOAPI_CONFIG", "DEV_PYGEOAPI_CONFIG", "PROD_PYGEOAPI_CONFIG"):
    os.environ[_name] = TEST_CONFIG

#: Values for the `${VAR}` placeholders inside the pygeoapi document.
#: `main` exports exactly these before loading, so a test that reads the
#: configuration has to as well — otherwise it holds a document where
#: `port` is still the string `'${PORT}'`, which is not what runs.
INTERPOLATION = {
    "HOST": "0.0.0.0",
    "PORT": "5000",
    "PYGEOAPI_BASEURL": "http://localhost:5000",
    "FASTGEOAPI_CONTEXT": "/geoapi",
}
for _name, _value in INTERPOLATION.items():
    os.environ.setdefault(_name, _value)

# The range cache is off for the suite: a test that needs one builds it,
# in memory or in its tmp_path, instead of writing under the repository.
for _name in (
    "FASTGEOAPI_RANGE_CACHE",
    "DEV_FASTGEOAPI_RANGE_CACHE",
    "PROD_FASTGEOAPI_RANGE_CACHE",
):
    os.environ[_name] = "off"


# Set environment variables at module level for skipif decorators
# These need to be set before test collection happens
os.environ["API_KEY_ENABLED"] = "true"
os.environ["JWKS_ENABLED"] = "true"


@pytest.fixture(autouse=True)
def pin_pygeoapi_config(monkeypatch):
    """Keep every test on the fixture configuration.

    Settings are read through pydantic-settings, which loads the
    developer's own `.env`. Whatever configuration they happen to run
    locally would otherwise leak into the suite — and once that document
    names a cloud dataset, tests that never meant to touch the network
    start failing on a 403. A test that wants a different configuration
    still sets its own value after this fixture has run.
    """
    for name in ("PYGEOAPI_CONFIG", "DEV_PYGEOAPI_CONFIG", "PROD_PYGEOAPI_CONFIG"):
        monkeypatch.setenv(name, TEST_CONFIG)


@pytest.fixture(scope="session")
def iam_configuration(tmp_path_factory, iam_server_port) -> dict[str, Any]:
    """Override pytest-iam's default config to disable nonce enforcement.

    fastmcp's OIDCProxy doesn't emit ``nonce`` on the upstream
    ``authorization_code`` request (the OIDC spec marks it OPTIONAL when
    ``response_type=code``), but canaille defaults to
    ``REQUIRE_NONCE=True`` which would reject every E2E flow. Real-world
    IdPs we target (Logto, Auth0, Keycloak) don't enforce it for code
    flow, so this override only affects the local test IdP.
    """
    from joserfc.jwk import JWKRegistry

    os.environ["AUTHLIB_INSECURE_TRANSPORT"] = "1"

    # The key names its algorithm, as Logto's do: fastgeoapi reads the
    # algorithm from the published key set and refuses a key without one.
    jwk = JWKRegistry.generate_key("RSA", 2048, parameters={"alg": "RS256"})
    jwk.ensure_kid()

    return {
        "TESTING": True,
        "ENV_FILE": None,
        "SECRET_KEY": str(uuid.uuid4()),
        "WTF_CSRF_ENABLED": False,
        "PREFERRED_URL_SCHEME": "http",
        "SERVER_NAME": f"localhost:{iam_server_port}",
        "CANAILLE": {
            "DATABASE": "memory",
            "ENABLE_REGISTRATION": True,
            "JAVASCRIPT": False,
            "ACL": {
                "DEFAULT": {
                    "PERMISSIONS": ["use_oidc", "manage_oidc"],
                }
            },
            "LOGGING": {
                "version": 1,
                "formatters": {
                    "default": {
                        "format": "[%(asctime)s] %(levelname)s in %(module)s: %(message)s",
                    }
                },
                "handlers": {
                    "canaille": {
                        "class": "logging.NullHandler",
                        "formatter": "default",
                    }
                },
                "root": {"level": "DEBUG", "handlers": ["canaille"]},
            },
        },
        "CANAILLE_OIDC": {
            "DYNAMIC_CLIENT_REGISTRATION_OPEN": True,
            # The private half signs the tokens: since joserfc 1.7,
            # `as_dict()` alone returns only the public one.
            "ACTIVE_JWKS": [jwk.as_dict(private=True)],
            "REQUIRE_NONCE": False,
        },
    }


@pytest.fixture
def runner() -> CliRunner:
    """Fixture for invoking command-line interfaces."""
    return CliRunner()


def reload_app():
    """Reload the app with the test environment variables."""
    # Remove all app modules to ensure clean reload with new environment
    modules_to_remove = [key for key in sys.modules.keys() if key.startswith("fastgeoapi.")]
    for module in modules_to_remove:
        del sys.modules[module]

    # Clear the configuration cache
    from fastgeoapi.config.app import FactoryConfig

    FactoryConfig.get_config.cache_clear()

    from fastgeoapi.main import app

    return app


@pytest.fixture
def create_app():
    """Return a new app that is being reloaded with any environment variable has being set."""
    yield reload_app


@pytest.fixture
def create_protected_with_apikey_app(create_app, monkeypatch):
    """Return a protected app with an API key.

    The env vars are set via monkeypatch (restored at fixture teardown,
    i.e. AFTER the test) instead of a `mock.patch.dict` context manager:
    fastapi-key-auth's AuthorizerMiddleware reads the PYGEOAPI_KEY_*
    variables from os.environ at REQUEST time, and the context-manager
    version restored the environment as soon as the app was built —
    wiping the key and turning every request into a 401 for the whole
    test. The contract suite fuzzed the 401 handler for months without
    noticing, until the `not_unauthorized` check exposed it.
    """

    def _protected_app():
        for key, value in {
            "ENV_STATE": "dev",
            "HOST": "0.0.0.0",
            "PORT": "5000",
            "API_KEY_ENABLED": "true",
            "DEV_API_KEY_ENABLED": "true",
            "DEV_PYGEOAPI_KEY_GLOBAL": "pygeoapi",
            "DEV_JWKS_ENABLED": "false",
            "DEV_OPA_ENABLED": "false",
            # Disable MCP to avoid StreamableHTTPSessionManager reuse issues
            "DEV_FASTGEOAPI_WITH_MCP": "false",
        }.items():
            monkeypatch.setenv(key, value)
        return create_app()

    yield _protected_app


@pytest.fixture
def create_app_with_reverse_proxy_enabled(create_app):
    """Return a pygeoapi app behind a reverse proxy."""

    def _reverse_proxy_app():
        with mock.patch.dict(
            os.environ,
            {
                "ENV_STATE": "dev",
                "HOST": "0.0.0.0",
                "PORT": "5000",
                "DEV_API_KEY_ENABLED": "false",
                "DEV_JWKS_ENABLED": "false",
                "DEV_OPA_ENABLED": "false",
                "DEV_FASTGEOAPI_REVERSE_PROXY": "true",
                # Disable MCP to avoid StreamableHTTPSessionManager reuse issues
                "DEV_FASTGEOAPI_WITH_MCP": "false",
            },
            clear=False,
        ):
            app = create_app()
        return app

    yield _reverse_proxy_app


@pytest.fixture
def create_protected_with_bearer_app(create_app, iam_server, iam_bearer_client):
    """Return an app that accepts the tokens of the local identity provider.

    It checks the audience and the issuer as well as the signature, so a
    token issued to another client of the provider is refused.
    """
    iam_url = iam_server.url.rstrip("/")

    def _protected_app():
        with mock.patch.dict(
            os.environ,
            {
                "ENV_STATE": "dev",
                "HOST": "0.0.0.0",
                "PORT": "5000",
                "JWKS_ENABLED": "true",
                "DEV_API_KEY_ENABLED": "false",
                "DEV_OAUTH2_JWKS_ENDPOINT": f"{iam_url}/oauth/jwks.json",
                "DEV_OAUTH2_TOKEN_ENDPOINT": f"{iam_url}/oauth/token",
                "DEV_OAUTH2_EXPECTED_AUDIENCE": iam_bearer_client.client_id,
                "DEV_OAUTH2_EXPECTED_ISSUER": iam_url,
                "DEV_JWKS_ENABLED": "true",
                "DEV_OPA_ENABLED": "false",
                # Disable MCP to avoid StreamableHTTPSessionManager reuse issues
                "DEV_FASTGEOAPI_WITH_MCP": "false",
            },
            clear=False,
        ):
            app = create_app()
        return app

    yield _protected_app


@pytest.fixture
def protected_apikey_app(create_protected_with_apikey_app):
    """Return the protected API key app instance."""
    return create_protected_with_apikey_app()


@pytest.fixture
def protected_apikey_schema(create_protected_with_apikey_app):
    """Create a protected API key schema.

    Note: In schemathesis 4.x, filters must be applied on the LazySchema
    returned by from_fixture(), not on the schema in the fixture.
    See test_openapi_contract.py for filter configuration.
    """
    app = create_protected_with_apikey_app()
    schema = schemathesis.openapi.from_asgi("/geoapi/openapi?f=json", app=app)

    # Given through a provider, the key is a credential schemathesis knows
    # to be valid, so its `ignored_auth` check can drop it and expect a
    # refusal.
    @schema.auth()
    class ApiKeyAuth:
        """Attach the API key the app accepts."""

        def get(self, case, context):
            """Return the global API key of the app."""
            return "pygeoapi"

        def set(self, case, data, context):
            """Attach the key as the X-API-KEY header."""
            case.headers["X-API-KEY"] = data

    return schema


@pytest.fixture
def protected_bearer_app(create_protected_with_bearer_app):
    """Return the protected bearer token app instance."""
    return create_protected_with_bearer_app()


@pytest.fixture
def protected_bearer_schema(
    create_protected_with_bearer_app, iam_server, iam_bearer_client, iam_bearer_user
):
    """Create a protected bearer token schema.

    Note: In schemathesis 4.x, filters must be applied on the LazySchema
    returned by from_fixture(), not on the schema in the fixture.
    See test_openapi_contract.py for filter configuration.
    """
    app = create_protected_with_bearer_app()
    schema = schemathesis.openapi.from_asgi("/geoapi/openapi?f=json", app=app)

    # The token endpoint belongs to the identity provider, not to the app
    # under test, so the token comes from a Python provider rather than
    # the `auth.dynamic` configuration. Schemathesis caches it between
    # examples and, on a 401, fetches a new one and replays the request
    # once before failing.
    @schema.auth(retry_on=[401])
    class IdentityProviderAuth:
        """Fetch an access token from the local identity provider."""

        def get(self, case, context):
            """Return a new access token."""
            return fetch_iam_access_token(iam_server, iam_bearer_client, iam_bearer_user)

        def set(self, case, data, context):
            """Attach the token as a bearer Authorization header."""
            case.headers["Authorization"] = f"Bearer {data}"

    return schema


@pytest.fixture
def reverse_proxy_enabled(create_app_with_reverse_proxy_enabled):
    """Create a protected API key schema."""
    app = create_app_with_reverse_proxy_enabled()

    return app


@pytest.fixture
def create_unprotected_app(create_app):
    """Return an unprotected app (no authentication)."""

    def _unprotected_app():
        with mock.patch.dict(
            os.environ,
            {
                "ENV_STATE": "dev",
                "HOST": "0.0.0.0",
                "PORT": "5000",
                "DEV_API_KEY_ENABLED": "false",
                "DEV_JWKS_ENABLED": "false",
                "DEV_OPA_ENABLED": "false",
                "DEV_FASTGEOAPI_WITH_MCP": "false",
            },
            clear=False,
        ):
            app = create_app()
        return app

    yield _unprotected_app


@pytest.fixture
def unprotected_app(create_unprotected_app):
    """Return the unprotected app instance."""
    return create_unprotected_app()


# The password of the user the bearer contract tests sign in as.
IAM_BEARER_PASSWORD = "correct horse battery staple"


def fetch_iam_access_token(iam_server, client, user) -> str:
    """Fetch an access token for a user from the local identity provider.

    The token comes from the password grant, because canaille issues a
    signed JWT for it, while its client credentials grant issues an
    opaque string that a JWKS cannot verify. A refused request raises
    ``httpx.HTTPStatusError``, which fails the test that asked for it.

    Parameters
    ----------
    iam_server : pytest_iam.Server
        The local identity provider.
    client : canaille.oidc.models.Client
        The client the token is issued to, and so its audience.
    user : canaille.core.models.User
        The user who signs in, with the password ``IAM_BEARER_PASSWORD``.

    Returns
    -------
    str
        The access token, a JWT signed with a key of the provider's JWKS.
    """
    response = httpx.post(
        f"{iam_server.url}oauth/token",
        auth=(client.client_id, client.client_secret),
        data={
            "grant_type": "password",
            "username": user.user_name,
            "password": IAM_BEARER_PASSWORD,
            "scope": "openid profile",
        },
        timeout=10,
    )
    response.raise_for_status()
    return response.json()["access_token"]


@pytest.fixture
def iam_bearer_client(iam_server):
    """Register the client whose tokens the bearer app accepts."""
    yield from register_iam_password_client(iam_server, "bearer-contract-client")


@pytest.fixture
def iam_other_client(iam_server):
    """Register a client whose tokens carry another audience."""
    yield from register_iam_password_client(iam_server, "other-client")


def register_iam_password_client(iam_server, client_id: str):
    """Register a client of the password grant and remove it afterwards.

    Parameters
    ----------
    iam_server : pytest_iam.Server
        The local identity provider.
    client_id : str
        The identifier of the client, and the audience of its tokens.

    Yields
    ------
    canaille.oidc.models.Client
        The registered client.
    """
    with iam_server.app.app_context():
        for stale in iam_server.backend.query(iam_server.models.Client, client_id=client_id):
            iam_server.backend.delete(stale)
        client = iam_server.models.Client(
            client_id=client_id,
            client_secret=f"{client_id}-secret",
            client_name=client_id,
            redirect_uris=["http://localhost/callback"],
            grant_types=["password"],
            response_types=["code"],
            scope=["openid", "profile"],
            client_id_issued_at=datetime.datetime.now(datetime.UTC),
            client_secret_expires_at=None,
            token_endpoint_auth_method="client_secret_basic",
        )
        iam_server.backend.save(client)
    try:
        yield client
    finally:
        with iam_server.app.app_context():
            for stale in iam_server.backend.query(iam_server.models.Client, client_id=client_id):
                iam_server.backend.delete(stale)


@pytest.fixture
def iam_bearer_user(iam_server):
    """Create the user the bearer contract tests sign in as."""
    user = iam_server.random_user(password=IAM_BEARER_PASSWORD)
    try:
        yield user
    finally:
        with iam_server.app.app_context():
            iam_server.backend.delete(user)


@pytest.fixture
def iam_bearer_token(iam_server, iam_bearer_client, iam_bearer_user) -> str:
    """Return an access token the bearer app accepts."""
    return fetch_iam_access_token(iam_server, iam_bearer_client, iam_bearer_user)


@pytest.fixture
def iam_other_token(iam_server, iam_other_client, iam_bearer_user) -> str:
    """Return an access token issued to another client of the provider."""
    return fetch_iam_access_token(iam_server, iam_other_client, iam_bearer_user)


# ---------------------------------------------------------------------------
# Live-instance fixtures for end-to-end OAuth/MCP tests
#
# Shared by tests/test_mcp_oauth_e2e.py (which asserts each OAuth hop) and
# tests/test_mcp_client_e2e.py (which drives a real MCP client through the
# same flow). They boot a canaille IdP (pytest-iam) plus fastgeoapi under
# uvicorn, both in background threads.
# ---------------------------------------------------------------------------


@pytest.fixture
def fastgeoapi_socket() -> Iterator[socket.socket]:
    """Bind a listening socket now and hand it to uvicorn later.

    The port has to be known before anything starts, because the upstream
    OAuth client is registered with a redirect URI that contains it. The
    obvious way — ask `portpicker` for a free port, then bind it when the
    server starts — leaves a window of several seconds, since importing
    the application sits between the two, and importing pygeoapi is slow.
    Something else can take the port in the meantime, and the suite fails
    at fixture setup with `[Errno 48] address already in use`.

    Binding here and passing the same socket to `uvicorn.Server.run`
    removes the window rather than narrowing it.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    try:
        yield sock
    finally:
        sock.close()


@pytest.fixture
def fastgeoapi_port(fastgeoapi_socket: socket.socket) -> int:
    """The port the pre-bound socket is listening on."""
    return int(fastgeoapi_socket.getsockname()[1])


@pytest.fixture
def serve_cimd_documents(monkeypatch):
    """Serve CIMD documents and remote key sets in-process.

    ``CIMDFetcher`` deliberately refuses loopback and private addresses —
    it fetches a URL the client supplies, an SSRF sink by definition — so
    a document served from the test process is unreachable by design.
    Every SSRF-guarded hop is replaced against one registry: the document
    fetch (``cimd.ssrf_safe_fetch_response``), the ``jwks_uri``
    pre-validation the document check performs (``cimd.validate_url``),
    and the remote JWKS fetch itself (``providers.jwt.ssrf_safe_fetch``).
    Unpublished URLs raise the same errors the real guards would, and
    every layer above the socket stays real: URL detection, document
    validation, client_id matching, client synthesis, redirect
    validation, PKCE and the token endpoint's client authentication.

    Returns a callable that publishes a payload at a URL (defaulting to
    the document's own ``client_id``).
    """
    from fastmcp.server.auth import cimd as cimd_module
    from fastmcp.server.auth.providers import jwt as jwt_module
    from fastmcp.server.auth.ssrf import SSRFError, SSRFFetchError, SSRFFetchResponse

    published: dict[str, dict] = {}

    async def fake_fetch_response(url: str, **_kwargs) -> SSRFFetchResponse:
        if url not in published:
            raise SSRFFetchError(f"nothing published at {url}")
        return SSRFFetchResponse(
            content=json.dumps(published[url]).encode(),
            status_code=200,
            # No caching: each test gets its own document for the same URL.
            headers={"Cache-Control": "no-store"},
        )

    async def fake_fetch_bytes(url: str, **_kwargs) -> bytes:
        if url not in published:
            raise SSRFFetchError(f"nothing published at {url}")
        return json.dumps(published[url]).encode()

    async def fake_validate_url(url: str, **_kwargs) -> None:
        """Accept published test URLs in the document's own jwks_uri check."""
        if url not in published:
            raise SSRFError(f"nothing published at {url}")

    monkeypatch.setattr(cimd_module, "ssrf_safe_fetch_response", fake_fetch_response)
    monkeypatch.setattr(cimd_module, "validate_url", fake_validate_url)
    monkeypatch.setattr(jwt_module, "ssrf_safe_fetch", fake_fetch_bytes)

    def publish(payload: dict, at: str | None = None) -> str:
        """Publish a payload, optionally at a URL other than its client_id."""
        url = at or str(payload["client_id"])
        published[url] = payload
        return url

    return publish


@pytest.fixture
def iam_client_grant_types() -> list[str]:
    """Grant types the upstream IdP client is allowed to use.

    Whether the IdP hands back a refresh token turns on this list, not on
    the ``offline_access`` scope: authlib (and so canaille) issues one
    whenever ``refresh_token`` is permitted here. Modules that need to
    reproduce an IdP which issues *no* refresh token override this.
    """
    return ["authorization_code", "refresh_token"]


@pytest.fixture
def iam_oauth_client(request, iam_server, fastgeoapi_port: int):
    """Register an OAuth client in canaille that mirrors the redirect URI
    of the in-process fastgeoapi MCP server.

    The MCP server's upstream callback is ``<APP_URI>/mcp/auth/callback``.
    The ``iam_server`` fixture is session-scoped, so previously-registered
    clients from earlier tests persist in its in-memory backend — we
    delete any leftover before saving to keep client_id unique and the
    redirect_uri current for this run's port.
    """
    redirect_uri = f"http://localhost:{fastgeoapi_port}/mcp/auth/callback"
    with iam_server.app.app_context():
        existing = iam_server.backend.query(iam_server.models.Client, client_id="mcp-test-client")
        for stale in existing:
            iam_server.backend.delete(stale)
        # canaille stores ``scope`` as ``list[str]``; passing a string here
        # would break the set-based consent check in is_consent_needed().
        client = iam_server.models.Client(
            client_id="mcp-test-client",
            client_secret="test-secret-do-not-use-in-prod",
            client_name="MCP Test Client",
            redirect_uris=[redirect_uri],
            grant_types=list(request.getfixturevalue("iam_client_grant_types")),
            response_types=["code"],
            scope=["openid", "profile", "email"],
            # Both fields are `datetime | None` in canaille's model, not the
            # epoch integers RFC 7591 describes. The seconds-since-epoch
            # habit is what the spec invites, and canaille 0.2.x tolerated
            # it because it never read the values back; 0.3 added a
            # `secret_expired` property that checks `is not None` and then
            # compares against `datetime.now()`, so the RFC's "0 means it
            # never expires" became `0 < datetime` — a TypeError that
            # surfaces as a 500 from the IdP's token endpoint and takes
            # every live OAuth test down with it.
            client_id_issued_at=datetime.datetime.now(datetime.UTC),
            client_secret_expires_at=None,  # never expires
            # fastmcp's OIDCProxy sends upstream client creds via HTTP Basic.
            token_endpoint_auth_method="client_secret_basic",
        )
        iam_server.backend.save(client)
    try:
        yield client
    finally:
        with iam_server.app.app_context():
            for stale in iam_server.backend.query(
                iam_server.models.Client, client_id="mcp-test-client"
            ):
                iam_server.backend.delete(stale)


@pytest.fixture
def fastgeoapi_with_iam(
    request,
    iam_server,
    iam_oauth_client,
    fastgeoapi_port: int,
    fastgeoapi_socket: socket.socket,
) -> Iterator[str]:
    """Boot fastgeoapi in a uvicorn thread, configured against the local IdP.

    Yields the base URL of the running instance.
    """
    iam_url = iam_server.url.rstrip("/")
    well_known = f"{iam_url}/.well-known/openid-configuration"

    env = {
        "ENV_STATE": "dev",
        "HOST": "localhost",
        "PORT": str(fastgeoapi_port),
        "DEV_APP_URI": f"http://localhost:{fastgeoapi_port}",
        "DEV_FASTGEOAPI_CONTEXT": "/geoapi",
        "DEV_FASTGEOAPI_WITH_MCP": "true",
        # Pin the consent mode: the full-dance test walks the fastmcp
        # consent interstitial (CSRF double-submit included), so it must
        # not inherit whatever deployment default the repo `.env` carries
        # (lowered to "never" for the single-tenant fly deploy).
        "DEV_FASTGEOAPI_MCP_CONSENT_MODE": "remember",
        "DEV_FASTGEOAPI_REVERSE_PROXY": "false",
        "DEV_API_KEY_ENABLED": "false",
        "DEV_JWKS_ENABLED": "true",
        "DEV_OPA_ENABLED": "false",
        "DEV_OIDC_WELL_KNOWN_ENDPOINT": well_known,
        "DEV_OIDC_CLIENT_ID": iam_oauth_client.client_id,
        "DEV_OIDC_CLIENT_SECRET": iam_oauth_client.client_secret,
        "DEV_OAUTH2_JWKS_ENDPOINT": f"{iam_url}/oauth/jwks.json",
        "DEV_OAUTH2_TOKEN_ENDPOINT": f"{iam_url}/oauth/token",
        "DEV_OAUTH2_EXPECTED_AUDIENCE": f"http://localhost:{fastgeoapi_port}/geoapi/",
        "DEV_OAUTH2_EXPECTED_ISSUER": iam_url,
        "DEV_PYGEOAPI_BASEURL": f"http://localhost:{fastgeoapi_port}",
        "DEV_PYGEOAPI_CONFIG": "tests/data/pygeoapi-config.yml",
        "DEV_PYGEOAPI_OPENAPI": "pygeoapi-openapi.yml",
        # Per-test extras (e.g. the EMA trusted issuers) are injected by
        # the `fastgeoapi_env_extra` fixture; empty by default.
        **request.getfixturevalue("fastgeoapi_env_extra"),
    }

    with mock.patch.dict(os.environ, env, clear=False):
        # Force a fresh import so module-level `app = ...` is re-evaluated
        # under the patched env.
        for key in list(sys.modules):
            if key.startswith("fastgeoapi."):
                del sys.modules[key]
        from fastgeoapi.config.app import FactoryConfig

        FactoryConfig.get_config.cache_clear()

        from fastgeoapi.main import app

        config = uvicorn.Config(
            app,
            host="localhost",
            port=fastgeoapi_port,
            log_level="warning",
            loop="asyncio",
        )
        server = uvicorn.Server(config)
        # Serve on the socket the fixture already holds, so nothing can
        # take the port between picking it and listening on it.
        thread = threading.Thread(
            target=server.run,
            kwargs={"sockets": [fastgeoapi_socket]},
            daemon=True,
        )
        thread.start()

        base_url = f"http://localhost:{fastgeoapi_port}"
        # Wait for the server to be ready
        for _ in range(40):
            try:
                r = httpx.get(f"{base_url}/.well-known/oauth-authorization-server/mcp", timeout=1.0)
                if r.status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.25)
        else:
            server.should_exit = True
            thread.join(timeout=5)
            pytest.fail(f"fastgeoapi did not become ready on {base_url}")

        try:
            yield base_url
        finally:
            server.should_exit = True
            thread.join(timeout=5)


@pytest.fixture
def fastgeoapi_env_extra() -> dict[str, str]:
    """Extra environment for the live instance; overridden per test module."""
    return {}


class _EnterpriseIdP:
    """A minimal enterprise IdP: OIDC discovery plus a JWKS, nothing else.

    Enough for an authorization server to verify an ID-JAG the way it
    would verify a real partner's: discover the issuer's ``jwks_uri``,
    fetch the key set, check the signature. We hold the private key, so
    tests can mint assertions that IdP would have minted.
    """

    def __init__(self, issuer: str, key, kid: str):
        self.issuer = issuer
        self.key = key
        self.kid = kid


@pytest.fixture
def ema_issuer() -> Iterator[_EnterpriseIdP]:
    """Run a throwaway enterprise IdP and yield its issuer and signing key."""
    from authlib.jose import JsonWebKey
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    port = portpicker.pick_unused_port()
    issuer = f"http://localhost:{port}"
    kid = "ema-e2e"
    key = JsonWebKey.generate_key("RSA", 2048, is_private=True)
    public_jwk = key.as_dict(is_private=False, alg="RS256", use="sig", kid=kid)

    async def discovery(_request):
        return JSONResponse(
            {
                "issuer": issuer,
                "jwks_uri": f"{issuer}/jwks.json",
                "authorization_endpoint": f"{issuer}/authorize",
                "token_endpoint": f"{issuer}/token",
            }
        )

    async def jwks(_request):
        return JSONResponse({"keys": [public_jwk]})

    idp = Starlette(
        routes=[
            Route("/.well-known/openid-configuration", discovery),
            Route("/jwks.json", jwks),
        ]
    )
    config = uvicorn.Config(idp, host="localhost", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    for _ in range(40):
        try:
            if httpx.get(f"{issuer}/jwks.json", timeout=1.0).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    else:  # pragma: no cover - only on a broken environment
        server.should_exit = True
        thread.join(timeout=5)
        pytest.fail(f"enterprise IdP did not become ready on {issuer}")

    try:
        yield _EnterpriseIdP(issuer=issuer, key=key, kid=kid)
    finally:
        server.should_exit = True
        thread.join(timeout=5)


@pytest.fixture
def ema_client_id(fastgeoapi_with_ema: str) -> str:
    """Register a public client that will present the ID-JAG.

    EMA still authenticates the *client*: the assertion carries the
    employee's identity, not the client's, so the exchange is only
    honoured for a client the authorization server already knows.
    """
    from tests.mcp_e2e_client import MCPOAuthClient

    oauth = MCPOAuthClient(base_url=fastgeoapi_with_ema)
    with httpx.Client(timeout=10.0) as http:
        return oauth.register_via_dcr(http, client_name="fastgeoapi EMA e2e client")


@pytest.fixture
def fastgeoapi_with_ema(ema_issuer, request) -> Iterator[str]:
    """Boot the live instance trusting the throwaway enterprise IdP."""
    request.node.add_marker(pytest.mark.usefixtures("ema_issuer"))
    yield request.getfixturevalue("fastgeoapi_with_iam")


@pytest.fixture(scope="session")
def s3_endpoint() -> Iterator[str]:
    """A local S3, started once for the whole suite.

    MiniStack is an AWS emulator, so the end-to-end tests that need a
    real endpoint — the GeoParquet provider and the editor — stay
    offline and deterministic while still exercising signing, addressing
    style and HTTP, none of which a local path touches.
    """
    import subprocess  # ruff: ignore[suspicious-subprocess-import]

    pytest.importorskip("boto3", reason="the bucket end-to-end tests need boto3")
    port = portpicker.pick_unused_port()
    process = subprocess.Popen(
        ["ministack"],  # ruff: ignore[start-process-with-partial-path]
        env={**os.environ, "GATEWAY_PORT": str(port)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.3).close()
            break
        except OSError:
            time.sleep(0.2)
    else:
        process.kill()
        pytest.fail("MiniStack did not come up within 30s")

    yield f"http://127.0.0.1:{port}"

    process.terminate()
    process.wait(timeout=10)


@pytest.fixture
def mcp_main():
    """Boot fastgeoapi with MCP enabled and no auth; yield fastgeoapi.main."""
    env = {
        "ENV_STATE": "dev",
        "DEV_FASTGEOAPI_WITH_MCP": "true",
        "DEV_FASTGEOAPI_MCP_ALLOW_UNAUTHENTICATED": "true",
        "DEV_API_KEY_ENABLED": "false",
        "DEV_JWKS_ENABLED": "false",
        "DEV_OPA_ENABLED": "false",
    }
    with mock.patch.dict(os.environ, env, clear=False):
        for key in list(sys.modules):
            if key.startswith("fastgeoapi."):
                del sys.modules[key]
        from fastgeoapi.config.app import FactoryConfig

        FactoryConfig.get_config.cache_clear()
        import fastgeoapi.main as main_mod

        yield main_mod
