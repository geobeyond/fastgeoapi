"""The shared API key that clients send in the ``X-API-KEY`` header."""

from __future__ import annotations

import hmac
import os
from typing import TYPE_CHECKING, Self

from openapi_pydantic.v3.v3_0 import SecurityScheme

from fastgeoapi.config.logging import create_logger
from fastgeoapi.interfaces.auth import CredentialsRefusedError, Principal

if TYPE_CHECKING:
    from starlette.requests import HTTPConnection
    from starlette.responses import Response

    from fastgeoapi.config.app import DevConfig, ProdConfig

logger = create_logger(__name__)

HEADER = "X-API-KEY"
KEY_VARIABLE = "PYGEOAPI_KEY_GLOBAL"


class ApiKeyScheme:
    """The scheme that accepts the requests carrying the shared key.

    ``hmac.compare_digest`` checks the header against the key, byte for
    byte as the client sent it, in a time that does not depend on where
    the first difference is. Everyone shares the key, so the
    ``Principal`` carries no subject.

    Attributes
    ----------
    name
        The scheme's identifier, ``"apiKey"``.
    """

    name = "apiKey"

    def __init__(self, key: str) -> None:
        """Encode the key in UTF-8 once, for every later comparison.

        Parameters
        ----------
        key
            The value clients send in ``X-API-KEY``.
        """
        self._key = key.encode("utf-8")

    @classmethod
    def from_settings(cls, settings: DevConfig | ProdConfig) -> Self | None:
        """Build the scheme from ``API_KEY_ENABLED`` and ``PYGEOAPI_KEY_GLOBAL``.

        Only ``PYGEOAPI_KEY_GLOBAL`` is read. If the environment has other
        ``PYGEOAPI_KEY_*`` variables, one warning lists their names (the
        values are never logged).

        Parameters
        ----------
        settings
            The ``DevConfig`` or ``ProdConfig`` of the running environment.

        Returns
        -------
        ApiKeyScheme or None
            None when ``API_KEY_ENABLED`` is off, the scheme otherwise.

        Raises
        ------
        ValueError
            ``API_KEY_ENABLED`` is on but ``PYGEOAPI_KEY_GLOBAL`` is missing
            or empty.
        """
        if not settings.API_KEY_ENABLED:
            return None
        if not settings.PYGEOAPI_KEY_GLOBAL:
            raise ValueError("pygeoapi API KEY is missing")
        ignored = sorted(
            name for name in os.environ if name.startswith("PYGEOAPI_KEY_") and name != KEY_VARIABLE
        )
        if ignored:
            logger.warning(
                f"These variables are not API keys and are ignored: {', '.join(ignored)}"
            )
        return cls(settings.PYGEOAPI_KEY_GLOBAL)

    def describe(self) -> list[SecurityScheme]:
        """Return the OpenAPI security scheme of the key.

        Returns
        -------
        list of SecurityScheme
            One ``apiKey`` scheme in the header, which the OpenAPI document
            lists under ``components.securitySchemes``.
        """
        return [SecurityScheme(type="apiKey", name=HEADER, security_scheme_in="header")]

    def challenge(self, conn: HTTPConnection, refused: bool) -> str:
        """Return the ``ApiKey`` challenge, with the server address as realm.

        Parameters
        ----------
        conn
            The refused request, whose base URL becomes the realm.
        refused
            Not used. A request without a key and one with a wrong key
            get the same challenge.

        Returns
        -------
        str
            ``ApiKey realm="<base URL>"``, with quotes and backslashes
            dropped from the URL.
        """
        # A quoted-string may hold neither a quote nor a backslash (RFC 9110).
        realm = str(conn.base_url).translate({34: None, 92: None})
        return f'ApiKey realm="{realm}"'

    async def authenticate(self, conn: HTTPConnection) -> Principal | Response | None:
        """Compare the ``X-API-KEY`` header with the key.

        Parameters
        ----------
        conn
            The HTTP request or WebSocket handshake.

        Returns
        -------
        Principal or Response or None
            A ``Principal`` with no subject when the key matches. None when
            the request has no ``X-API-KEY`` header, so the next scheme can
            try its own credentials.

        Raises
        ------
        CredentialsRefusedError
            The request sends ``X-API-KEY`` with another value, the empty
            string included.
        """
        sent = conn.headers.get(HEADER)
        if sent is None:
            return None
        # Starlette decodes headers as latin-1: encoding back gives the bytes sent.
        if not hmac.compare_digest(sent.encode("latin-1"), self._key):
            raise CredentialsRefusedError("the API key does not match")
        return Principal(scheme=self.name, subject=None)
