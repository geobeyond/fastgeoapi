"""Main module."""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import sys
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import httpx2
import loguru
import uvicorn
import yaml
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi_opa import OPAMiddleware
from fastmcp import FastMCP
from loguru import logger
from mangum import Mangum
from openapi_pydantic.v3.v3_0 import OAuthFlow, OAuthFlows, SecurityScheme
from pygeoapi.l10n import LocaleError
from pygeoapi.provider.base import ProviderConnectionError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Lifespan, Receive, Scope, Send

from fastgeoapi.config.app import configuration as cfg
from fastgeoapi.config.app import split_comma_separated
from fastgeoapi.config.logging import create_logger, silence_probe_access_logs
from fastgeoapi.interfaces.reload import ReloadManager, build_admin_app
from fastgeoapi.mcp.annotations import annotate_component
from fastgeoapi.mcp.maps import add_map_tools
from fastgeoapi.mcp.names import tool_names
from fastgeoapi.mcp.route_maps import openapi_route_maps
from fastgeoapi.middleware.mcp_identity import MCPClientIdentityMiddleware
from fastgeoapi.middleware.oauth2 import Oauth2Middleware
from fastgeoapi.middleware.proxy import (
    ForwardedLinksMiddleware,
    MCPMountRootRewriteMiddleware,
)
from fastgeoapi.middleware.pygeoapi import OpenapiSecurityMiddleware
from fastgeoapi.middleware.security_headers import SecurityHeadersMiddleware
from fastgeoapi.provider.storage import loopback
from fastgeoapi.provider.storage.cache import get_cache_base_dir
from fastgeoapi.pygeoapi.holder import PygeoapiHolder
from fastgeoapi.utils.app_exceptions import AppExceptionError, app_exception_handler
from fastgeoapi.utils.pygeoapi_exceptions import (
    PygeoapiLanguageError,
)
from fastgeoapi.utils.request_exceptions import (
    http_exception_handler,
    request_validation_exception_handler,
)

if cfg.LOG_LEVEL == "debug":
    logger.remove()
    logger.add(
        sys.stdout,
        colorize=True,
        format="<green>{time:HH:mm:ss}</green> | {level} | <level>{message}</level>",
    )


class FastGeoAPI(FastAPI):
    """The FastAPI application of fastgeoapi.

    Attributes
    ----------
    logger : loguru.Logger
        The application logger.
    fixed_root_path : str or None
        The ``root_path`` written into every request scope, or None to
        keep the one the server sets. It is for deployments where no
        server flag can set the path, as on AWS Lambda.
    """

    def __init__(self, *, fixed_root_path: str | None = None, **extra: Any):
        """Build the application.

        Parameters
        ----------
        fixed_root_path : str or None
            The ``root_path`` written into every request scope, or None
            to keep the one the server sets.
        **extra
            The FastAPI arguments.
        """
        super().__init__(**extra)
        self.logger: loguru.Logger = logger
        self.fixed_root_path = fixed_root_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve one ASGI connection under the configured root path.

        Parameters
        ----------
        scope : Scope
            The connection scope. Its ``root_path`` is replaced when one
            is configured.
        receive : Receive
            The channel the server sends messages on.
        send : Send
            The channel the application answers on.
        """
        if self.fixed_root_path:
            scope["root_path"] = self.fixed_root_path
        await super().__call__(scope, receive, send)


def _write_openapi_artifact(openapi: dict) -> None:
    """Persist the generated OpenAPI document as an output artifact.

    The runtime never reads it back (ADR-0003: everything is built from
    in-memory dicts); the artifact exists for external consumers — the
    control plane, CLI tooling, inspection. The target follows the
    config (``PYGEOAPI_OPENAPI``: local path or storage URL) and goes
    through the storage Protocol — one code path, local and cloud.

    Boot writes it only when missing (the reload webhook refreshes it
    on every applied reload) and the write is NEVER fatal: an output
    must not kill the boot. Bucket targets need RW credentials; the
    config read alone works with RO.
    """
    target = cfg.PYGEOAPI_OPENAPI
    try:
        from fastgeoapi.provider.storage import StorageBridge, load_store, split_source

        base, key = split_source(target)
        bridge = StorageBridge(load_store(base))
        try:
            bridge.stat(key)
            return  # already present: boot never clobbers
        except FileNotFoundError:
            pass
        bridge.write(key, yaml.safe_dump(openapi, sort_keys=False).encode("utf-8"))
        logger.info(f"OpenAPI artifact written to {target}")
    except Exception as e:
        logger.warning(f"Could not write the OpenAPI artifact to {target}: {e}")


def _bootstrap_pygeoapi() -> tuple[PygeoapiHolder, dict]:
    """Config from the storage source → in-memory dicts → sub-app in a holder.

    One code path for local paths and cloud URLs (ADR-0003): the config
    never touches disk nor env vars. The holder is the single target for
    both the externally-mounted (auth-wrapped) surface and the MCP
    ``ASGITransport``, so a reload swap reaches every consumer at once.
    """
    from fastgeoapi.config.source import ConfigSourceError, load_config_source
    from fastgeoapi.pygeoapi.factory import (
        ConfigValidationError,
        build_openapi,
        build_pygeoapi_subapp,
    )

    # Interpolation inputs for ``${VAR}`` placeholders inside the pygeoapi
    # config (resolved by pygeoapi's yaml_load, same as upstream). These
    # env vars are NOT the config transport — the config itself travels
    # as bytes through the storage layer — they only feed placeholder
    # substitution, exactly as the historical startup did.
    os.environ["PYGEOAPI_CONFIG"] = cfg.PYGEOAPI_CONFIG
    os.environ["PYGEOAPI_OPENAPI"] = cfg.PYGEOAPI_OPENAPI
    os.environ["HOST"] = cfg.HOST
    os.environ["PORT"] = cfg.PORT
    os.environ["PYGEOAPI_BASEURL"] = cfg.PYGEOAPI_BASEURL
    os.environ["FASTGEOAPI_CONTEXT"] = cfg.FASTGEOAPI_CONTEXT

    try:
        document = load_config_source(cfg.PYGEOAPI_CONFIG)
    except FileNotFoundError:
        logger.error("Please configure pygeoapi settings in .env properly")
        raise
    except ConfigSourceError as e:
        logger.error(f"Invalid pygeoapi configuration from {cfg.PYGEOAPI_CONFIG}: {e}")
        raise
    try:
        openapi = build_openapi(document.config)
        subapp = build_pygeoapi_subapp(document.config, openapi)
    except ConfigValidationError as e:
        # Refusing to start beats serving half a configuration: the
        # operator would otherwise find out from a user. The source is
        # added because the message travels alone into a log, and a
        # deployment reading from a bucket has no other way to tell
        # which document is the bad one.
        logger.error(f"Refusing to start on {cfg.PYGEOAPI_CONFIG}: {e}")
        raise ConfigValidationError(f"{e} (read from {cfg.PYGEOAPI_CONFIG})") from e
    except LocaleError as e:
        logger.error(f"Locale error during pygeoapi initialization: {e}")
        raise PygeoapiLanguageError from e
    except ProviderConnectionError as e:
        logger.error(f"Runtime environment variables: \n{cfg}")
        logger.error(e)
        raise
    _write_openapi_artifact(openapi)
    holder = PygeoapiHolder()
    holder.swap(subapp, etag=document.etag)
    return holder, openapi


def _reject_combined_auth_modes() -> None:
    """Refuse a configuration that enables more than one auth mode.

    Raises
    ------
    ValueError
        When two or more of ``OPA_ENABLED``, ``JWKS_ENABLED`` and
        ``API_KEY_ENABLED`` are set.
    """
    enabled = [cfg.OPA_ENABLED, cfg.JWKS_ENABLED, cfg.API_KEY_ENABLED]
    if sum(map(bool, enabled)) > 1:
        raise ValueError("OPA_ENABLED, JWKS_ENABLED and API_KEY_ENABLED are mutually exclusive")


def _wrap_with_opa(app: ASGIApp) -> tuple[ASGIApp, list[SecurityScheme]]:
    """Put the app behind Open Policy Agent, authenticated with OpenID Connect.

    Parameters
    ----------
    app : ASGIApp
        The app to protect.

    Returns
    -------
    tuple of ASGIApp and list of SecurityScheme
        The protected app and the scheme the OpenAPI document declares.
    """
    from fastgeoapi.config.auth import auth_config

    scheme = SecurityScheme(type="openIdConnect", openIdConnectUrl=cfg.OIDC_WELL_KNOWN_ENDPOINT)
    return OPAMiddleware(app, config=auth_config), [scheme]


def _wrap_with_jwks(app: ASGIApp) -> tuple[ASGIApp, list[SecurityScheme]]:
    """Put the app behind bearer tokens checked against the JWKS of the issuer.

    Parameters
    ----------
    app : ASGIApp
        The app to protect.

    Returns
    -------
    tuple of ASGIApp and list of SecurityScheme
        The protected app and the schemes the OpenAPI document declares:
        the client credentials flow and the bearer token it issues.
    """
    from fastgeoapi.config.auth import auth_config

    schemes = [
        SecurityScheme(
            type="oauth2",
            name="pygeoapi",
            flows=OAuthFlows(
                clientCredentials=OAuthFlow(tokenUrl=cfg.OAUTH2_TOKEN_ENDPOINT, scopes={})
            ),
        ),
        SecurityScheme(type="http", name="pygeoapi", scheme="bearer", bearerFormat="JWT"),
    ]
    return Oauth2Middleware(app, config=auth_config), schemes


def _wrap_with_api_key(app: ASGIApp) -> tuple[ASGIApp, list[SecurityScheme]]:
    """Put the app behind the ``X-API-KEY`` header, leaving the OpenAPI document public.

    The key is exported as ``PYGEOAPI_KEY_GLOBAL``, the variable the
    middleware reads.

    Parameters
    ----------
    app : ASGIApp
        The app to protect.

    Returns
    -------
    tuple of ASGIApp and list of SecurityScheme
        The protected app and the scheme the OpenAPI document declares.

    Raises
    ------
    ValueError
        When ``PYGEOAPI_KEY_GLOBAL`` is not set.
    """
    if not cfg.PYGEOAPI_KEY_GLOBAL:
        raise ValueError("pygeoapi API KEY is missing")
    from fastapi_key_auth import AuthorizerMiddleware

    os.environ["PYGEOAPI_KEY_GLOBAL"] = cfg.PYGEOAPI_KEY_GLOBAL
    protected = AuthorizerMiddleware(
        app,
        public_paths=[f"{cfg.FASTGEOAPI_CONTEXT}/openapi"],
        key_pattern="PYGEOAPI_KEY_",
    )
    scheme = SecurityScheme(type="apiKey", name="X-API-KEY", security_scheme_in="header")
    return protected, [scheme]


def _wrap_pygeoapi_asgi(asgi_app: ASGIApp) -> tuple[ASGIApp, list[SecurityScheme]]:
    """Wrap an app with the auth chain of the configured mode.

    The chain, from the outside in, is the OpenAPI security middleware,
    the auth middleware and the forwarded links middleware. Without an
    auth mode only the last one applies, and only behind a reverse proxy.
    A configuration with more than one auth mode, or with the API key
    mode and no key, raises ``ValueError``.

    Parameters
    ----------
    asgi_app : ASGIApp
        The app to protect: the pygeoapi mount or the admin mount.

    Returns
    -------
    tuple of ASGIApp and list of SecurityScheme
        The wrapped app and the schemes its OpenAPI document declares,
        empty without an auth mode.
    """
    _reject_combined_auth_modes()
    wrapped = ForwardedLinksMiddleware(asgi_app) if cfg.FASTGEOAPI_REVERSE_PROXY else asgi_app
    if cfg.OPA_ENABLED:
        wrapped, schemes = _wrap_with_opa(wrapped)
    elif cfg.JWKS_ENABLED:
        wrapped, schemes = _wrap_with_jwks(wrapped)
    elif cfg.API_KEY_ENABLED:
        wrapped, schemes = _wrap_with_api_key(wrapped)
    else:
        return wrapped, []
    return OpenapiSecurityMiddleware(wrapped, security_schemes=schemes), schemes


def _openapi_cache_dir() -> Path:
    """Resolve the external-refs schema cache directory.

    Overridable via ``FASTGEOAPI_CACHE_DIR`` (fastgeoapi.cloud P0.a:
    no hardcoded cwd dependency in containerized layouts); defaults to
    the historical ``<cwd>/.cache`` root.
    """
    return get_cache_base_dir(cfg) / "openapi_refs"


#: Identifies this process. A control plane sampling the reload status
#: through a load balancer needs to tell one worker from another, and to
#: check whether every worker it has seen serves the same revision. The
#: token is generated once per process, at import time. The PID would
#: also be unique, but it can be enumerated and says something about the
#: host; a random token does neither.
INSTANCE = secrets.token_hex(4)


def _add_exception_handlers(app: FastAPI) -> None:
    """Answer HTTP, validation and application errors with JSON bodies.

    Parameters
    ----------
    app : FastAPI
        The root app.
    """
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    app.add_exception_handler(RequestValidationError, request_validation_exception_handler)
    app.add_exception_handler(AppExceptionError, app_exception_handler)


def _add_probes(app: FastAPI) -> None:
    """Add the liveness and readiness probes.

    They sit on the root app, outside the context path and the auth
    chain, so an orchestrator can probe without credentials in any auth
    mode.

    Parameters
    ----------
    app : FastAPI
        The root app.
    """

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        """Answer while the process serves requests.

        Returns
        -------
        dict of str to str
            ``{"status": "ok"}``.
        """
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readyz() -> JSONResponse:
        """Answer 503 until the pygeoapi app is built.

        Returns
        -------
        JSONResponse
            ``{"status": "ready"}``, or the reason with status 503.
        """
        holder = getattr(app.state, "pygeoapi_holder", None)
        if holder is None or holder.current is None:
            return JSONResponse(
                {"status": "not-ready", "reason": "pygeoapi sub-app not built"},
                status_code=503,
            )
        return JSONResponse({"status": "ready"})


def _build_reload_manager() -> ReloadManager:
    """Build the manager that reloads the pygeoapi configuration.

    With MCP enabled, a reload also regenerates the MCP tools and updates
    the server card, since both come from the OpenAPI document the new
    configuration produces.

    Returns
    -------
    ReloadManager
        The manager of the pygeoapi holder.
    """
    on_reload = None
    if mcp is not None and mcp_api_client is not None:
        from fastgeoapi.mcp.tools import refresh_tools

        def on_reload(openapi: dict) -> None:
            refresh_tools(mcp, openapi, client=mcp_api_client, cache_dir=_openapi_cache_dir())
            if server_card is not None:
                server_card.update(openapi)

    return ReloadManager(
        _pygeoapi_holder,
        cfg.PYGEOAPI_CONFIG,
        artifact_target=cfg.PYGEOAPI_OPENAPI,
        on_reload=on_reload,
        instance=INSTANCE,
    )


def create_app(lifespan: Lifespan[FastAPI] | None = None) -> FastGeoAPI:
    """Create the fastgeoapi app.

    Parameters
    ----------
    lifespan : Lifespan or None
        The lifespan of an application that mounts this one. It runs
        inside the lifespan built here and receives the same app.

    Returns
    -------
    FastGeoAPI
        The app, with pygeoapi mounted at the context path and the
        reload endpoint at ``/admin``.
    """
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        """Install the probe log filter, then defer to the caller's lifespan.

        Startup is the earliest point at which uvicorn is done configuring
        logging, so a filter attached here survives. The state it reads
        belongs to the app built here, so an application that mounts it
        can pass this lifespan as its own.

        Parameters
        ----------
        _app : FastAPI
            The app the server runs: this one, or the application that
            mounts it. The caller's lifespan receives it.
        """
        silence_probe_access_logs()
        poller = None
        interval = cfg.FASTGEOAPI_CONFIG_POLL_SECONDS
        if interval > 0:
            # The lifespan runs once per worker, so each process gets its
            # own poller, and the reload it triggers only affects that
            # process.
            poller = asyncio.get_running_loop().create_task(
                app.state.reload_manager.poll_forever(interval)
            )
            app.state.config_poller = poller
            logger.info(f"configuration poll every {interval}s in instance {INSTANCE}")
        try:
            if lifespan is None:
                yield
            else:
                async with lifespan(_app) as state:
                    yield state
        finally:
            if poller is not None:
                poller.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await poller
            # The loopback server of byte ranges, when a map started it.
            await loopback.close_range_server()

    app = FastGeoAPI(
        title="fastgeoapi",
        fixed_root_path=cfg.ROOT_PATH,
        debug=cfg.FASTGEOAPI_DEBUG,
        lifespan=_lifespan,
    )

    # Any origin may call the API. Credentials travel in headers, so the
    # browser never needs to attach its cookies to a cross-origin request.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=split_comma_separated(cfg.FASTGEOAPI_CORS_EXPOSE_HEADERS),
    )

    _add_exception_handlers(app)
    _add_probes(app)

    # Mount the holder wrapped with the middleware stack appropriate to
    # the current auth mode. Wrapping the HOLDER (not the concrete
    # sub-app) keeps the auth chain in place across reload swaps.
    wrapped, _ = _wrap_pygeoapi_asgi(_pygeoapi_holder)
    app.mount(path=cfg.FASTGEOAPI_CONTEXT, app=wrapped)
    app.state.pygeoapi_holder = _pygeoapi_holder
    app.state.pygeoapi_openapi = _pygeoapi_openapi
    app.state.pygeoapi_source = cfg.PYGEOAPI_CONFIG

    reload_manager = _build_reload_manager()
    wrapped_admin, _ = _wrap_pygeoapi_asgi(build_admin_app(reload_manager))
    app.mount("/admin", wrapped_admin)
    app.state.reload_manager = reload_manager
    app.add_middleware(SecurityHeadersMiddleware)

    app.logger = create_logger(__name__)

    return app


async def close_mcp_api_client(client: httpx2.AsyncClient) -> None:
    """Close the client the MCP server sends its API calls with.

    Parameters
    ----------
    client : httpx2.AsyncClient
        The client to close.
    """
    await client.aclose()
    logger.info("MCP API client closed")


def _public_base_url() -> str:
    """The origin clients reach this deployment at, without a trailing slash.

    ``APP_URI`` when the operator set it; the bind address otherwise,
    which is the development case.
    """
    app_uri = getattr(cfg, "APP_URI", None)
    if app_uri:
        return app_uri.rstrip("/")
    return f"http://{cfg.HOST}:{cfg.PORT}"


def _build_mcp_auth() -> tuple[Any, list]:
    """Build the OIDC authentication of the MCP server.

    MCP without authentication exposes every tool and, behind them, the
    pygeoapi app without its auth chain. A missing OIDC setting therefore
    stops the startup, unless ``FASTGEOAPI_MCP_ALLOW_UNAUTHENTICATED``
    opts in to an open server.

    Returns
    -------
    tuple
        The auth provider and the OAuth discovery routes to mount on the
        root app, or None and an empty list for an open server.

    Raises
    ------
    MCPAuthMisconfiguredError
        When ``JWKS_ENABLED`` or ``OIDC_WELL_KNOWN_ENDPOINT`` is missing
        and the opt-in is not set.
    """
    if not (cfg.JWKS_ENABLED and cfg.OIDC_WELL_KNOWN_ENDPOINT):
        from fastgeoapi.auth.mcp_auth_provider import MCPAuthMisconfiguredError

        if not getattr(cfg, "FASTGEOAPI_MCP_ALLOW_UNAUTHENTICATED", False):
            raise MCPAuthMisconfiguredError(
                "FASTGEOAPI_WITH_MCP is enabled but no MCP authentication is "
                "configured (JWKS_ENABLED and OIDC_WELL_KNOWN_ENDPOINT are "
                "required): refusing to start rather than exposing every MCP "
                "tool unauthenticated. Set FASTGEOAPI_MCP_ALLOW_UNAUTHENTICATED"
                "=true to opt in to first-class passthrough mode."
            )
        logger.warning(
            "MCP is running UNAUTHENTICATED by explicit opt-in "
            "(FASTGEOAPI_MCP_ALLOW_UNAUTHENTICATED=true): every MCP tool and "
            "the pygeoapi API behind them are publicly accessible."
        )
        return None, []

    from fastgeoapi.auth.mcp_auth_provider import configure_mcp_auth

    logger.info(f"Configuring MCP with OIDC authentication via {cfg.OIDC_WELL_KNOWN_ENDPOINT}")
    return configure_mcp_auth(
        oidc_well_known_endpoint=cfg.OIDC_WELL_KNOWN_ENDPOINT,
        client_id=cfg.OIDC_CLIENT_ID,
        client_secret=cfg.OIDC_CLIENT_SECRET,
        # The trailing slash is for the identity providers that need it.
        # The origin is the one the server card advertises.
        mcp_base_url=f"{_public_base_url()}/mcp/",
        # Without `offline_access` the identity provider issues no
        # refresh token, and the client repeats the whole authorization,
        # consent page included, every time the access token expires.
        scopes=["openid", "profile", "email", "offline_access"],
        consent_mode=getattr(cfg, "FASTGEOAPI_MCP_CONSENT_MODE", None),
        access_token_expiry_seconds=getattr(
            cfg, "FASTGEOAPI_MCP_ACCESS_TOKEN_EXPIRY_SECONDS", None
        ),
        trusted_issuers=split_comma_separated(getattr(cfg, "FASTGEOAPI_MCP_TRUSTED_ISSUERS", None)),
    )


def create_mcp_server(
    api_client: httpx2.AsyncClient | None = None,
    openapi_spec: dict | None = None,
):
    """Create the MCP server whose tools are the operations of the OGC API.

    Without the OIDC settings it raises ``MCPAuthMisconfiguredError``,
    unless an open server was requested.

    Parameters
    ----------
    api_client : httpx2.AsyncClient or None
        The client the tools send their requests with. The caller closes
        it. When None, a client is built that calls the pygeoapi app in
        process.
    openapi_spec : dict or None
        The OpenAPI document to generate the tools from, or None for the
        document built at startup.

    Returns
    -------
    tuple
        The MCP server, its ASGI app, the OAuth discovery routes to mount
        on the root app and the client the tools use.
    """
    from fastgeoapi.mcp.card import fastgeoapi_version
    from fastgeoapi.mcp.instructions import build_server_instructions
    from fastgeoapi.mcp.skills.provider import OgcApiSkillProvider
    from fastgeoapi.pygeoapi.openapi import fix_resolved_document
    from fastgeoapi.utils.openapi_resolver import resolve_external_refs

    base_spec = openapi_spec if openapi_spec is not None else _pygeoapi_openapi

    # Resolve external $ref references with disk caching
    cache_dir = _openapi_cache_dir()
    logger.info("Resolving external OpenAPI references...")
    openapi_spec = fix_resolved_document(resolve_external_refs(base_spec, cache_dir=cache_dir))
    logger.info("OpenAPI references resolved successfully")

    # The default client calls the raw pygeoapi app in process, without
    # the auth chain. The virtual host name keeps a leaked client off the
    # network, and the routes sit at the root, without the context path.
    if api_client is None:
        api_client = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=_pygeoapi_holder),
            base_url="http://mcp-internal",
            timeout=30.0,
        )

    auth, well_known_routes = _build_mcp_auth()

    # Create MCP server from OpenAPI spec
    mcp_server = FastMCP.from_openapi(
        openapi_spec=openapi_spec,
        client=api_client,
        name="OGC API MCP",
        auth=auth,
        route_maps=openapi_route_maps(),
        mcp_component_fn=annotate_component,
        mcp_names=tool_names(openapi_spec),
        # The handshake reports the fastgeoapi version and the API
        # address, the same two values the server card publishes, and the
        # instructions the client hands to the model.
        version=fastgeoapi_version(),
        website_url=f"{_public_base_url().rstrip('/')}{cfg.FASTGEOAPI_CONTEXT}",
        instructions=build_server_instructions(skills=cfg.FASTGEOAPI_MCP_SKILLS),
    )
    add_map_tools(mcp_server, openapi_spec, api_client)
    if cfg.FASTGEOAPI_MCP_SKILLS:
        mcp_server.add_provider(OgcApiSkillProvider(openapi_spec))

    # Make requests attributable to a client. Neither the User-Agent nor
    # the source address can do it — see the middleware module for why.
    mcp_server.add_middleware(MCPClientIdentityMiddleware())

    return (
        mcp_server,
        # Stateless: a server that fly.io suspends or redeploys leaves no
        # session behind for a client to resume. A tools-only server has
        # no use for the notifications this gives up.
        mcp_server.http_app(path="/", stateless_http=True),
        well_known_routes,
        api_client,
    )


# Programmatic bootstrap (ADR-0003): config from the storage source,
# openapi generated in memory, sub-app held for atomic swaps. The MCP
# transport and the auth-wrapped mount both point at this holder.
_pygeoapi_holder, _pygeoapi_openapi = _bootstrap_pygeoapi()

# Absent by default, so `create_app` can ask for them without caring
# whether the MCP surface was enabled at all.
mcp = None
mcp_api_client = None
server_card = None

# Create the main app, optionally with MCP server
if cfg.FASTGEOAPI_WITH_MCP:
    from contextlib import asynccontextmanager

    mcp, mcp_app, well_known_routes, mcp_api_client = create_mcp_server()
    if mcp_app is not None:
        from fastgeoapi.mcp.card import SERVER_CARD_PATH, ServerCard, server_card_route

        # Built from the OpenAPI the tools come from. The card is
        # discovery, not the service: whatever goes wrong here — an
        # invalid explicit name, metadata the image does not carry — is
        # logged and the card is not published, while the API and the MCP
        # endpoint start regardless. The first deploy of this feature
        # died at import on a surprise; there will not be a second.
        try:
            server_card = ServerCard(
                _pygeoapi_openapi,
                base_url=_public_base_url(),
                context=cfg.FASTGEOAPI_CONTEXT,
                name=getattr(cfg, "FASTGEOAPI_MCP_SERVER_NAME", None),
            )
        except Exception as exc:
            server_card = None
            logger.error(f"MCP server card not published: {type(exc).__name__}: {exc}")

        @asynccontextmanager
        async def combined_lifespan(_app: FastAPI) -> AsyncGenerator[None]:
            """Run the MCP server's lifespan and close its API client at shutdown.

            Parameters
            ----------
            _app : FastAPI
                The app the server runs. The MCP lifespan receives it.

            Yields
            ------
            None
                Control to the application while it serves.
            """
            async with contextlib.AsyncExitStack() as stack:
                if mcp_app.lifespan:
                    await stack.enter_async_context(mcp_app.lifespan(_app))
                # Pushed last, so the client closes before the MCP lifespan ends.
                if mcp_api_client is not None:
                    stack.push_async_callback(close_mcp_api_client, mcp_api_client)
                yield

        app = create_app(lifespan=combined_lifespan)

        # Mount OAuth well-known routes at root level per RFC 8414 and RFC 9728
        # These routes must be accessible at /.well-known/* not /mcp/.well-known/*
        # Mount these BEFORE /mcp to ensure they take precedence
        if well_known_routes:
            from starlette.routing import Route

            # Add well-known routes directly to the app's router
            # The routes have paths like /.well-known/oauth-authorization-server/mcp
            for route in well_known_routes:
                app.router.routes.insert(0, route)
                logger.info(f"Mounted OAuth route at root: {route.path}")
                # Clients that strip the trailing slash from the server URL
                # (e.g. Claude Desktop's connector UI) derive slash-less
                # discovery URLs. Serve those directly: relying on
                # redirect_slashes emits a Location that downgrades to
                # http:// when the proxy scheme isn't rewritten.
                if isinstance(route, Route) and route.path.endswith("/"):
                    alias = Route(
                        route.path.rstrip("/"),
                        endpoint=route.endpoint,
                        methods=list(route.methods or []),
                    )
                    app.router.routes.insert(0, alias)
                    logger.info(f"Mounted OAuth route alias at root: {alias.path}")

        # SEP-2127 server card: public, at the root, only while MCP is on
        # — and only when it could be built.
        if server_card is not None:
            app.router.routes.insert(0, server_card_route(server_card))
            logger.info(f"Mounted MCP server card at {SERVER_CARD_PATH}")

        app.mount("/mcp", mcp_app)
        # Starlette's Mount only matches "/mcp/..." — a bare "/mcp" falls
        # through to the outer router's redirect_slashes, whose Location
        # downgrades to http:// behind an unrewritten reverse proxy and
        # breaks POSTs from clients that strip the trailing slash (e.g.
        # Claude Desktop's connector UI). Rewrite the path before routing.
        app.add_middleware(MCPMountRootRewriteMiddleware)
        logger.info("MCP server mounted at /mcp")
    else:
        app = create_app()
else:
    app = create_app()

app.logger.debug(f"Global config: {cfg.__repr__()}")

if cfg.AWS_LAMBDA_DEPLOY:
    # to make it work with Amazon Lambda,
    # we create a handler object
    handler = Mangum(app)

if __name__ == "__main__":
    uvicorn.run(app, port=cfg.PORT)
