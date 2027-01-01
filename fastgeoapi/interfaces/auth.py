"""The contract of the schemes that decide who may call the API.

A scheme reads its own credentials from a request: an API key, a bearer
token, an OpenID Connect session. ``AccessMiddleware`` asks each
configured scheme in turn and answers 401 when none of them accepts the
request.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Protocol, Self, runtime_checkable

if TYPE_CHECKING:
    from openapi_pydantic.v3.v3_0 import SecurityScheme
    from starlette.requests import HTTPConnection
    from starlette.responses import Response

    from fastgeoapi.config.app import DevConfig, ProdConfig


@dataclass(frozen=True)
class Principal:
    """The caller a scheme accepted.

    Attributes
    ----------
    scheme
        The ``name`` of the scheme that accepted the request.
    subject
        The caller's identifier, or None when the credentials name nobody,
        as with a shared API key.
    claims
        What the credentials say about the caller, empty when they say
        nothing.
    """

    scheme: str
    subject: str | None
    claims: Mapping[str, object] = field(default_factory=lambda: MappingProxyType({}))


class CredentialsRefusedError(Exception):
    """The request carries credentials for a scheme, and they are wrong.

    The message says why, for the log. It never reaches the client.
    """


@runtime_checkable
class AccessScheme(Protocol):
    """The contract with members of a scheme that authenticates API requests.

    A scheme that is switched off in the configuration has no instance:
    ``from_settings`` returns None for it.

    Attributes
    ----------
    name
        The scheme's identifier, used in the log and in ``Principal``.
    """

    name: str

    @classmethod
    def from_settings(cls, settings: DevConfig | ProdConfig) -> Self | None:
        """Build the scheme from the configuration.

        Parameters
        ----------
        settings
            The configuration of the running environment.

        Returns
        -------
        AccessScheme or None
            The scheme, or None when the configuration switches it off.

        Raises
        ------
        ValueError
            The scheme is switched on and its settings are incomplete.
        """
        ...

    def describe(self) -> list[SecurityScheme]:
        """Return the security schemes the OpenAPI document declares for it."""
        ...

    def challenge(self, conn: HTTPConnection, refused: bool) -> str | None:
        """Return the ``WWW-Authenticate`` value of a 401.

        Parameters
        ----------
        conn
            The refused request.
        refused
            Whether the request carried credentials for this scheme
            (RFC 6750, section 3.1).

        Returns
        -------
        str or None
            The challenge, or None when the scheme has none.
        """
        ...

    async def authenticate(self, conn: HTTPConnection) -> Principal | Response | None:
        """Authenticate a request with the scheme's credentials.

        Parameters
        ----------
        conn
            The request, HTTP or WebSocket.

        Returns
        -------
        Principal or Response or None
            The caller when the credentials are valid, a response the
            scheme sends itself (a redirect to a login page, a refusal by
            a policy), or None when the request carries no credentials for
            this scheme.

        Raises
        ------
        CredentialsRefusedError
            The request carries credentials for this scheme and they are
            wrong.
        """
        ...
