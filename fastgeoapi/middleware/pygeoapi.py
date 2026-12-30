"""Openapi middleware module."""

from typing import Any

from openapi_pydantic.v3.v3_0 import SecurityScheme
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from fastgeoapi.config.app import configuration as cfg
from fastgeoapi.config.logging import create_logger
from fastgeoapi.pygeoapi.openapi import augment_security

logger = create_logger(__name__)

routes_with_openapi = [f"{cfg.FASTGEOAPI_CONTEXT}/openapi"]
queryparams_with_openapi = ["f=json"]


class OpenapiSecurityMiddleware:
    """Openapi security middleware."""

    def __init__(self, app: ASGIApp, security_schemes: list[SecurityScheme]):
        """Initialize the Openapi security middleware."""
        self.app = app
        self.security_schemes = security_schemes

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        """Call the Openapi middleware."""
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        pygeoapi_path = scope["path"]
        if pygeoapi_path not in routes_with_openapi:
            return await self.app(scope, receive, send)
        else:
            openapi_responder = OpenAPIResponder(self.app, self.security_schemes)
            await openapi_responder(scope, receive, send)
            return
            await self.app(scope, receive, send)


class OpenAPIResponder:
    """OpenAPI responder interface."""

    def __init__(
        self,
        app: ASGIApp,
        security_schemes: list[SecurityScheme],
        headers: dict[Any, Any] = {},  # ruff: ignore[mutable-argument-default]
    ):
        """Initialize the OpenAPI responder class."""
        self.app = app
        self.initial_message = {}  # type: Message
        self.security_schemes = security_schemes
        self.headers = headers

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Call the Openapi responder interface."""
        self.send = send
        await self.app(scope, receive, self.send_with_security)

    async def send_with_security(self, message: Message) -> None:
        """Apply security using supported schemes."""
        message_type = message["type"]
        if message_type == "http.response.start":
            # Don't send the initial message until we've determined how to
            # modify the outgoing headers correctly.
            self.initial_message = message
            headers = Headers(raw=self.initial_message["headers"])
            headers_dict = dict(headers.items())
            logger.debug(f"pygeoapi headers: {headers}")
            content_type = str(headers_dict.get("content-type"))
            logger.info(f"Content-Type: {content_type}")
            self.headers.update(headers_dict)
        if message_type == "http.response.body":
            initial_body = message.get("body", b"").decode()
            # Only a 200 carries the document. An error keeps pygeoapi's body.
            is_document = self.initial_message.get("status") == 200
            if is_document and "<!-- HTML" not in initial_body:
                openapi_body = augment_security(
                    doc=initial_body, security_schemes=self.security_schemes
                )
                binary_body = openapi_body.model_dump_json(
                    by_alias=True, exclude_none=True, indent=2
                ).encode()
                headers = MutableHeaders(raw=self.initial_message["headers"])
                headers["Content-Length"] = str(len(binary_body))
                message["body"] = binary_body
                self.initial_message["body"] = binary_body
            await self.send(self.initial_message)
            await self.send(message)
