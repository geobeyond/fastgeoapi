"""The middleware that authenticates API requests with the configured schemes."""

from __future__ import annotations

from collections.abc import Collection, Sequence

from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from fastgeoapi.config.logging import create_logger
from fastgeoapi.interfaces.auth import AccessScheme, CredentialsRefusedError, Principal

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
