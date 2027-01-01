"""Bearer tokens signed with the keys the issuer publishes in its JWKS."""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING, Self

from openapi_pydantic.v3.v3_0 import OAuthFlow, OAuthFlows, SecurityScheme

from fastgeoapi.auth.auth_jwks import JWKSAuthentication, JWKSConfig
from fastgeoapi.auth.exceptions import Oauth2Error
from fastgeoapi.auth.schemes.challenge import format_realm
from fastgeoapi.interfaces.auth import CredentialsRefusedError, Principal

if TYPE_CHECKING:
    from starlette.requests import HTTPConnection
    from starlette.responses import Response

    from fastgeoapi.config.app import DevConfig, ProdConfig


def describe_token_schemes(token_url: str | None) -> list[SecurityScheme]:
    """List the OpenAPI schemes of the bearer token mode.

    Parameters
    ----------
    token_url
        ``OAUTH2_TOKEN_ENDPOINT``, the token URL of the client
        credentials flow.

    Returns
    -------
    list of SecurityScheme
        An ``oauth2`` scheme with the client credentials flow, then an
        ``http`` bearer scheme for JWTs, both named ``pygeoapi``.
    """
    flow = OAuthFlow(tokenUrl=token_url, scopes={})
    return [
        SecurityScheme(type="oauth2", name="pygeoapi", flows=OAuthFlows(clientCredentials=flow)),
        SecurityScheme(type="http", name="pygeoapi", scheme="bearer", bearerFormat="JWT"),
    ]


class JwksScheme:
    """Bearer tokens checked against the issuer's JWKS.

    The engine checks the signature, ``exp`` and, if they are set, ``aud``
    and ``iss``. Clients get a token from ``OAUTH2_TOKEN_ENDPOINT`` with
    their client id and secret. A token the engine cannot check is refused
    even when the fault is on the issuer's side, for example a JWKS URL
    that does not answer. The log then gives the error class, never the
    token.

    Attributes
    ----------
    name
        The scheme's identifier, ``"jwks"``.
    engine
        The validator of the tokens, which also caches the key set.
    """

    name = "jwks"

    def __init__(
        self, engine: JWKSAuthentication, token_url: str | None, audience: str | None
    ) -> None:
        """Keep the engine and the values the OpenAPI document and the challenge publish.

        Parameters
        ----------
        engine
            The validator of the tokens.
        token_url
            ``OAUTH2_TOKEN_ENDPOINT``, where a client trades its
            credentials for a token.
        audience
            ``OAUTH2_EXPECTED_AUDIENCE``, the realm of the challenge, or
            None to use the base URL of the request.
        """
        self.engine = engine
        self._token_url = token_url
        self._audience = audience

    @classmethod
    def from_settings(cls, settings: DevConfig | ProdConfig) -> Self | None:
        """Build the scheme when ``JWKS_ENABLED`` is on.

        Nothing goes over the network yet: the JWKS is downloaded when the
        first token arrives.

        Parameters
        ----------
        settings
            ``DevConfig`` or ``ProdConfig``. The scheme reads
            ``JWKS_ENABLED``, ``OAUTH2_JWKS_ENDPOINT``,
            ``OAUTH2_TOKEN_ENDPOINT``, ``OAUTH2_EXPECTED_AUDIENCE`` and
            ``OAUTH2_EXPECTED_ISSUER``.

        Returns
        -------
        JwksScheme or None
            The scheme, or None while ``JWKS_ENABLED`` is off.

        Raises
        ------
        ValueError
            ``JWKS_ENABLED`` is on but ``OAUTH2_JWKS_ENDPOINT`` is missing
            or blank.
        """
        if not settings.JWKS_ENABLED:
            return None
        if not (settings.OAUTH2_JWKS_ENDPOINT or "").strip():
            raise ValueError("JWKS_ENABLED is on but OAUTH2_JWKS_ENDPOINT is missing")
        config = JWKSConfig(
            jwks_uri=settings.OAUTH2_JWKS_ENDPOINT,
            expected_audience=settings.OAUTH2_EXPECTED_AUDIENCE,
            expected_issuer=settings.OAUTH2_EXPECTED_ISSUER,
        )
        return cls(
            JWKSAuthentication(config),
            token_url=settings.OAUTH2_TOKEN_ENDPOINT,
            audience=settings.OAUTH2_EXPECTED_AUDIENCE,
        )

    def describe(self) -> list[SecurityScheme]:
        """Return the schemes of ``describe_token_schemes`` for the token URL.

        Returns
        -------
        list of SecurityScheme
            The ``oauth2`` and ``http`` bearer schemes.
        """
        return describe_token_schemes(self._token_url)

    def challenge(self, conn: HTTPConnection, refused: bool) -> str:
        """Return the ``Bearer`` challenge, with the audience as realm.

        Parameters
        ----------
        conn
            The refused request, whose base URL is the realm when no
            audience is configured.
        refused
            Whether the request carried a token this scheme refused.

        Returns
        -------
        str
            ``Bearer realm="<audience>"``, followed by
            ``error="invalid_token"`` for a refused token (RFC 6750,
            section 3.1).
        """
        challenge = f"Bearer {format_realm(self._audience or str(conn.base_url))}"
        return f'{challenge}, error="invalid_token"' if refused else challenge

    async def authenticate(self, conn: HTTPConnection) -> Principal | Response | None:
        """Check the token in ``Authorization: Bearer <token>``.

        Parameters
        ----------
        conn
            An HTTP request or the handshake of a WebSocket.

        Returns
        -------
        Principal or Response or None
            A ``Principal`` whose subject is ``sub`` and whose claims
            cannot be changed. None without an ``Authorization`` header,
            or when the header names a scheme other than ``Bearer``: a
            later scheme may accept it.

        Raises
        ------
        CredentialsRefusedError
            ``Bearer`` has no token after it, or the engine rejects the
            token.
        """
        header = conn.headers.get("Authorization")
        if header is None:
            return None
        # Auth schemes are case-insensitive (RFC 9110, section 11.1).
        scheme, _, token = header.partition(" ")
        if scheme.casefold() != "bearer":
            return None
        token = token.strip()
        if not token:
            raise CredentialsRefusedError("the bearer token is empty")
        try:
            claims = await self.engine.decode_token(token)
        except Oauth2Error as error:
            raise CredentialsRefusedError(str(error)) from error
        except Exception as error:
            # The message of an unexpected error may quote the token.
            reason = f"the token could not be validated: {type(error).__name__}"
            raise CredentialsRefusedError(reason) from error
        return Principal(
            scheme=self.name, subject=claims.get("sub"), claims=MappingProxyType(dict(claims))
        )
