"""Authentication of API requests, and the schemes the configuration turns on."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import TYPE_CHECKING, Protocol, Self, runtime_checkable

from openapi_pydantic.v3.v3_0 import OAuthFlow, OAuthFlows, SecurityScheme
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from fastgeoapi.auth.schemes.api_key import ApiKeyScheme
from fastgeoapi.config.logging import create_logger
from fastgeoapi.interfaces.auth import AccessScheme, CredentialsRefusedError, Principal

if TYPE_CHECKING:
    from fastgeoapi.config.app import DevConfig, ProdConfig

logger = create_logger(__name__)


class AccessMiddleware:
    """Authenticate each request with the first scheme that accepts it.

    The middleware asks the schemes in order and stores the accepted caller
    in ``scope["state"]["principal"]``. It answers 401 when a scheme refuses
    the credentials or when no scheme finds any, with one
    ``WWW-Authenticate`` line for each scheme that has a challenge.

    Lifespan events, CORS preflight requests (``OPTIONS``, which carry no
    credentials) and the public paths skip the check. A public path must
    equal the request path, query string excluded.

    Attributes
    ----------
    app
        The protected app.
    schemes
        The schemes to ask, in order.
    public_paths
        The paths that need no credentials.
    """

    def __init__(
        self,
        app: ASGIApp,
        schemes: Sequence[AccessScheme],
        public_paths: Collection[str],
    ) -> None:
        """Protect an app with the schemes.

        Parameters
        ----------
        app
            The app to protect.
        schemes
            The schemes to ask, in order.
        public_paths
            The paths that need no credentials.
        """
        self.app = app
        self.schemes = tuple(schemes)
        self.public_paths = frozenset(public_paths)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Authenticate an HTTP or WebSocket request before the app sees it.

        Parameters
        ----------
        scope
            The ASGI connection scope.
        receive
            The ASGI receive channel.
        send
            The ASGI send channel.
        """
        if scope["type"] not in ("http", "websocket") or self._is_exempt(scope):
            await self.app(scope, receive, send)
            return
        conn = HTTPConnection(scope, receive)
        refusing: AccessScheme | None = None
        for scheme in self.schemes:
            try:
                outcome = await scheme.authenticate(conn)
            except CredentialsRefusedError as error:
                logger.info(f"{scheme.name} refused the credentials: {error}")
                refusing = scheme
                break
            if isinstance(outcome, Principal):
                scope.setdefault("state", {})["principal"] = outcome
                await self.app(scope, receive, send)
                return
            if isinstance(outcome, Response):
                await outcome(scope, receive, send)
                return
        await self._refuse(conn, refusing)(scope, receive, send)

    def _is_exempt(self, scope: Scope) -> bool:
        """Tell whether a request passes without credentials.

        Parameters
        ----------
        scope
            The ASGI connection scope.

        Returns
        -------
        bool
            ``True`` for a CORS preflight and for an exact public path.
        """
        if scope["type"] == "http" and scope.get("method") == "OPTIONS":
            return True
        return scope["path"] in self.public_paths

    def _refuse(self, conn: HTTPConnection, refusing: AccessScheme | None) -> Response:
        """Build the 401, with the challenge of every scheme that has one.

        Only the scheme that refused the credentials gets ``refused=True``
        in its challenge.

        Parameters
        ----------
        conn
            The request or websocket that carried no accepted credentials.
        refusing
            The scheme that refused the credentials, or ``None`` when none
            were presented.

        Returns
        -------
        Response
            A 401 whose body says whether credentials were missing or
            refused, with one ``WWW-Authenticate`` line per challenge.
        """
        detail = "Not authenticated" if refusing is None else "Invalid credentials"
        response = JSONResponse({"detail": detail}, status_code=401)
        for scheme in self.schemes:
            challenge = scheme.challenge(conn, scheme is refusing)
            if challenge is not None:
                response.headers.append("WWW-Authenticate", challenge)
        return response


@runtime_checkable
class MiddlewareScheme(Protocol):
    """The contract with members of a scheme that brings its own middleware.

    The scheme decides inside its own middleware, so ``AccessMiddleware``
    never calls it. ``protect_with_schemes`` wraps the app with that
    middleware, outside ``AccessMiddleware``.

    Attributes
    ----------
    name
        The scheme's identifier, used in the log.
    """

    name: str

    @classmethod
    def from_settings(cls, settings: DevConfig | ProdConfig) -> Self | None:
        """Build the scheme from the configuration.

        Parameters
        ----------
        settings
            The ``DevConfig`` or ``ProdConfig`` of the running environment.

        Returns
        -------
        MiddlewareScheme or None
            The scheme, or None while the configuration switches it off.
        """
        ...

    def describe(self) -> list[SecurityScheme]:
        """Return the security schemes the OpenAPI document declares for it."""
        ...

    def wrap(self, app: ASGIApp) -> ASGIApp:
        """Put the app behind the scheme's middleware.

        Parameters
        ----------
        app
            The app to protect.

        Returns
        -------
        ASGIApp
            The app inside the middleware.
        """
        ...


class OpaMiddlewareScheme:
    """An OpenID Connect login followed by an Open Policy Agent decision.

    ``fastapi-opa`` handles both steps. The OpenAPI document only points
    clients to the discovery URL of the identity provider.

    Attributes
    ----------
    name
        The scheme's identifier, ``"opa"``.
    """

    name = "opa"

    def __init__(self, well_known: str | None) -> None:
        """Keep the discovery URL for ``describe``.

        Parameters
        ----------
        well_known
            ``OIDC_WELL_KNOWN_ENDPOINT``, the discovery URL of the identity
            provider.
        """
        self._well_known = well_known

    @classmethod
    def from_settings(cls, settings: DevConfig | ProdConfig) -> Self | None:
        """Build the scheme when ``OPA_ENABLED`` is on.

        Parameters
        ----------
        settings
            The settings that carry ``OPA_ENABLED`` and
            ``OIDC_WELL_KNOWN_ENDPOINT``.

        Returns
        -------
        OpaMiddlewareScheme or None
            The scheme, or None while ``OPA_ENABLED`` is off.
        """
        if not settings.OPA_ENABLED:
            return None
        return cls(settings.OIDC_WELL_KNOWN_ENDPOINT)

    def describe(self) -> list[SecurityScheme]:
        """Return the ``openIdConnect`` scheme with the discovery URL.

        Returns
        -------
        list of SecurityScheme
            One ``openIdConnect`` scheme.
        """
        return [SecurityScheme(type="openIdConnect", openIdConnectUrl=self._well_known)]

    def wrap(self, app: ASGIApp) -> ASGIApp:
        """Put the app behind ``OPAMiddleware``.

        Parameters
        ----------
        app
            The app to protect.

        Returns
        -------
        ASGIApp
            ``OPAMiddleware`` around the app, configured by
            ``fastgeoapi.config.auth``.
        """
        from fastapi_opa import OPAMiddleware

        # Importing the module builds the identity provider client.
        from fastgeoapi.config.auth import auth_config

        return OPAMiddleware(app, config=auth_config)


class JwksMiddlewareScheme:
    """Bearer tokens signed by the issuer, whose public keys come from its JWKS.

    A client asks ``OAUTH2_TOKEN_ENDPOINT`` for a token with its client id
    and secret.

    Attributes
    ----------
    name
        The scheme's identifier, ``"jwks"``.
    """

    name = "jwks"

    def __init__(self, token_url: str | None) -> None:
        """Remember the token endpoint, which ``describe`` publishes.

        Parameters
        ----------
        token_url
            ``OAUTH2_TOKEN_ENDPOINT``, where a client trades its
            credentials for a token.
        """
        self._token_url = token_url

    @classmethod
    def from_settings(cls, settings: DevConfig | ProdConfig) -> Self | None:
        """Build the scheme when ``JWKS_ENABLED`` is on.

        Parameters
        ----------
        settings
            The settings that carry ``JWKS_ENABLED`` and
            ``OAUTH2_TOKEN_ENDPOINT``.

        Returns
        -------
        JwksMiddlewareScheme or None
            The scheme, or None while ``JWKS_ENABLED`` is off.
        """
        if not settings.JWKS_ENABLED:
            return None
        return cls(settings.OAUTH2_TOKEN_ENDPOINT)

    def describe(self) -> list[SecurityScheme]:
        """Return the two schemes a client needs to call the API with a token.

        Returns
        -------
        list of SecurityScheme
            An ``oauth2`` scheme with the client credentials flow, then an
            ``http`` bearer scheme for JWTs, both named ``pygeoapi``.
        """
        flow = OAuthFlow(tokenUrl=self._token_url, scopes={})
        return [
            SecurityScheme(
                type="oauth2", name="pygeoapi", flows=OAuthFlows(clientCredentials=flow)
            ),
            SecurityScheme(type="http", name="pygeoapi", scheme="bearer", bearerFormat="JWT"),
        ]

    def wrap(self, app: ASGIApp) -> ASGIApp:
        """Put the app behind ``Oauth2Middleware``.

        Parameters
        ----------
        app
            The app to protect.

        Returns
        -------
        ASGIApp
            The app inside ``Oauth2Middleware``. The issuer and its keys come
            from ``fastgeoapi.config.auth``.
        """
        # Importing the module builds the JWKS client.
        from fastgeoapi.config.auth import auth_config
        from fastgeoapi.middleware.oauth2 import Oauth2Middleware

        return Oauth2Middleware(app, config=auth_config)


SCHEME_CLASSES: tuple[type[AccessScheme] | type[MiddlewareScheme], ...] = (
    OpaMiddlewareScheme,
    JwksMiddlewareScheme,
    ApiKeyScheme,
)


def build_access_schemes(
    settings: DevConfig | ProdConfig,
) -> list[AccessScheme | MiddlewareScheme]:
    """Build the schemes the configuration switches on.

    Parameters
    ----------
    settings
        The ``DevConfig`` or ``ProdConfig`` in use. The function reads the
        three ``*_ENABLED`` flags and the settings of the scheme that is on.

    Returns
    -------
    list of AccessScheme or MiddlewareScheme
        At most one scheme, since the modes exclude each other. The list is
        empty when the API is open.

    Raises
    ------
    ValueError
        More than one of ``OPA_ENABLED``, ``JWKS_ENABLED`` and
        ``API_KEY_ENABLED`` is on, or a scheme's settings are incomplete.
    """
    modes = [settings.OPA_ENABLED, settings.JWKS_ENABLED, settings.API_KEY_ENABLED]
    if sum(map(bool, modes)) > 1:
        raise ValueError("OPA_ENABLED, JWKS_ENABLED and API_KEY_ENABLED are mutually exclusive")
    built = (cls.from_settings(settings) for cls in SCHEME_CLASSES)
    return [scheme for scheme in built if scheme is not None]


def describe_access_schemes(
    schemes: Sequence[AccessScheme | MiddlewareScheme],
) -> list[SecurityScheme]:
    """Collect the security schemes the OpenAPI document declares.

    Parameters
    ----------
    schemes
        The schemes switched on.

    Returns
    -------
    list of SecurityScheme
        What each scheme describes, in the order of the schemes.
    """
    return [declared for scheme in schemes for declared in scheme.describe()]


def protect_with_schemes(
    app: ASGIApp,
    schemes: Sequence[AccessScheme | MiddlewareScheme],
    context: str,
) -> ASGIApp:
    """Put the app behind the schemes, with the OpenAPI document left public.

    Parameters
    ----------
    app
        The app to protect.
    schemes
        The schemes switched on.
    context
        The path the app is mounted at, such as ``/geoapi``. The document
        at ``<context>/openapi``, with or without a trailing slash, needs
        no credentials.

    Returns
    -------
    ASGIApp
        The app inside ``AccessMiddleware`` and the middleware of each
        ``MiddlewareScheme``.
    """
    base = context.rstrip("/")
    checked = [scheme for scheme in schemes if not isinstance(scheme, MiddlewareScheme)]
    protected = app
    if checked:
        public = {f"{base}/openapi", f"{base}/openapi/"}
        protected = AccessMiddleware(protected, schemes=checked, public_paths=public)
    for scheme in schemes:
        if isinstance(scheme, MiddlewareScheme):
            protected = scheme.wrap(protected)
    return protected
