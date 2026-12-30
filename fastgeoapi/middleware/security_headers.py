"""Security headers added to every response."""

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class SecurityHeadersMiddleware:
    """Forbid content sniffing and hide the server version on every response.

    ``X-Content-Type-Options: nosniff`` makes the browser keep the declared
    Content-Type, so a GeoJSON or text answer that echoes user input is never
    run as HTML or script. pygeoapi's ``X-Powered-By`` names its release,
    which tells a scanner which known flaws to try, and is removed.

    The middleware is pure ASGI, so streamed responses pass through
    unbuffered.

    Parameters
    ----------
    app
        The application to wrap.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Answer the request with the security headers in place.

        Parameters
        ----------
        scope
            The ASGI connection scope.
        receive
            The ASGI receive channel.
        send
            The ASGI send channel.
        """
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                del headers["X-Powered-By"]
            await send(message)

        await self.app(scope, receive, send_with_headers)
