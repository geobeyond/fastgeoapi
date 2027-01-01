"""The auth chain that wraps the pygeoapi mount and the admin mount."""

import os
from typing import Any
from unittest.mock import patch

import pytest

MODES = ("OPA_ENABLED", "JWKS_ENABLED", "API_KEY_ENABLED")


async def _serve(scope, receive, send):
    """Stand in for the wrapped ASGI app."""


def _wrap(**settings):
    # Imported here: other tests purge fastgeoapi from sys.modules.
    from fastgeoapi import main
    from fastgeoapi.auth.access import build_access_schemes

    values: dict[str, Any] = dict.fromkeys(MODES, False)
    values |= {"FASTGEOAPI_REVERSE_PROXY": False, "PYGEOAPI_KEY_GLOBAL": "secret", **settings}
    with (
        # The constructor of the OIDC client downloads the discovery document.
        patch("fastapi_opa.auth.auth_oidc.OIDCAuthentication.set_from_well_known"),
        patch.dict(os.environ),
        patch.multiple(main.cfg, **values),
    ):
        wrapped, schemes = main._wrap_pygeoapi_asgi(_serve, build_access_schemes(main.cfg))
        return wrapped, schemes, os.environ.get("PYGEOAPI_KEY_GLOBAL")


def _layers(wrapped):
    names = []
    while wrapped is not _serve:
        names.append(type(wrapped).__name__)
        wrapped = wrapped.app
    return names


def test_no_auth_mode_leaves_the_app_unwrapped():
    wrapped, schemes, _ = _wrap()

    assert wrapped is _serve
    assert schemes == []


@pytest.mark.parametrize(
    "enabled",
    [
        ("OPA_ENABLED", "JWKS_ENABLED"),
        ("OPA_ENABLED", "API_KEY_ENABLED"),
        ("JWKS_ENABLED", "API_KEY_ENABLED"),
        MODES,
    ],
)
def test_two_auth_modes_are_refused(enabled):
    with pytest.raises(ValueError, match="mutually exclusive"):
        _wrap(**dict.fromkeys(enabled, True))


def test_the_api_key_mode_needs_the_global_key():
    with pytest.raises(ValueError, match="API KEY is missing"):
        _wrap(API_KEY_ENABLED=True, PYGEOAPI_KEY_GLOBAL=None)


def test_the_opa_mode_declares_openid_connect():
    wrapped, schemes, _ = _wrap(
        OPA_ENABLED=True, OIDC_WELL_KNOWN_ENDPOINT="https://idp/.well-known"
    )

    assert _layers(wrapped) == ["OpenapiSecurityMiddleware", "OPAMiddleware"]
    assert [(s.type, s.openIdConnectUrl) for s in schemes] == [
        ("openIdConnect", "https://idp/.well-known")
    ]


def test_the_jwks_mode_declares_oauth2_and_bearer():
    wrapped, schemes, _ = _wrap(JWKS_ENABLED=True, OAUTH2_TOKEN_ENDPOINT="https://idp/token")

    assert _layers(wrapped) == ["OpenapiSecurityMiddleware", "AccessMiddleware"]
    assert [s.type for s in schemes] == ["oauth2", "http"]
    assert schemes[0].flows.clientCredentials.tokenUrl == "https://idp/token"
    assert (schemes[1].scheme, schemes[1].bearerFormat) == ("bearer", "JWT")


def test_the_api_key_mode_declares_the_header_without_exporting_the_key():
    wrapped, schemes, exported = _wrap(API_KEY_ENABLED=True, FASTGEOAPI_CONTEXT="/geoapi")

    assert _layers(wrapped) == ["OpenapiSecurityMiddleware", "AccessMiddleware"]
    assert [(s.type, s.name) for s in schemes] == [("apiKey", "X-API-KEY")]
    assert exported is None


def test_the_reverse_proxy_rewrites_links_inside_the_auth_layer():
    wrapped, _, _ = _wrap(JWKS_ENABLED=True, FASTGEOAPI_REVERSE_PROXY=True)

    assert _layers(wrapped) == [
        "OpenapiSecurityMiddleware",
        "AccessMiddleware",
        "ForwardedLinksMiddleware",
    ]


def _create_mcp_server(**settings):
    # Imported here: other tests purge fastgeoapi from sys.modules.
    from fastgeoapi import main

    document = {"openapi": "3.0.2", "info": {"title": "t", "version": "1"}, "paths": {}}
    with (
        patch(
            "fastgeoapi.auth.mcp_auth_provider.configure_mcp_auth",
            return_value=(None, ["route"]),
        ) as configure,
        patch.multiple(main.cfg, **settings),
    ):
        _, _, routes, _ = main.create_mcp_server(openapi_spec=document)
    return configure, routes


def test_the_mcp_server_passes_the_oidc_settings_to_its_auth():
    configure, routes = _create_mcp_server(
        JWKS_ENABLED=True,
        OIDC_WELL_KNOWN_ENDPOINT="https://idp/.well-known",
        OIDC_CLIENT_ID="client",
        OIDC_CLIENT_SECRET="secret",
        APP_URI="https://geo.example/",
        FASTGEOAPI_MCP_CONSENT_MODE="external",
        FASTGEOAPI_MCP_ACCESS_TOKEN_EXPIRY_SECONDS=60,
        FASTGEOAPI_MCP_TRUSTED_ISSUERS="https://a, https://b",
        FASTGEOAPI_MCP_TOKEN_MAX_BODY_SIZE=1000,
    )

    assert routes == ["route"]
    configure.assert_called_once_with(
        oidc_well_known_endpoint="https://idp/.well-known",
        client_id="client",
        client_secret="secret",
        mcp_base_url="https://geo.example/mcp/",
        scopes=["openid", "profile", "email", "offline_access"],
        consent_mode="external",
        access_token_expiry_seconds=60,
        trusted_issuers=["https://a", "https://b"],
        token_max_body_size=1000,
    )


def test_the_mcp_server_without_oidc_needs_the_opt_in():
    # Imported here: other tests purge fastgeoapi from sys.modules.
    from fastgeoapi.auth.mcp_auth_provider import MCPAuthMisconfiguredError

    with pytest.raises(MCPAuthMisconfiguredError):
        _create_mcp_server(JWKS_ENABLED=False, FASTGEOAPI_MCP_ALLOW_UNAUTHENTICATED=False)


def test_the_mcp_server_without_oidc_runs_open_with_the_opt_in():
    configure, routes = _create_mcp_server(
        JWKS_ENABLED=False, FASTGEOAPI_MCP_ALLOW_UNAUTHENTICATED=True
    )

    configure.assert_not_called()
    assert routes == []
