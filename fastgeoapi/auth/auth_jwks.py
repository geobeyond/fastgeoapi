"""Auth JWKS module."""

import asyncio
import json
import math
import time
import typing
from dataclasses import dataclass, field

import httpx
from authlib.common.encoding import urlsafe_b64decode
from authlib.jose import JsonWebKey, JsonWebToken, JWTClaims, KeySet, errors

from fastgeoapi.auth.exceptions import Oauth2Error
from fastgeoapi.config.logging import create_logger

logger = create_logger(__name__)


@dataclass
class JWKSConfig:
    """JWKS configuration instance.

    Attributes
    ----------
    jwks_uri : str
        The identity provider's JSON Web Key Set endpoint.
    expected_audience : str or None
        The ``aud`` a token must carry, or None to accept any.
    expected_issuer : str or None
        The ``iss`` a token must carry, or None to accept any.
    cache_seconds : float
        How long a fetched key set is used before it is fetched again.
    max_stale_seconds : float
        How long past ``cache_seconds`` the set stays in use while it
        cannot be fetched again. After that, authentication fails until a
        fetch succeeds, so a key the identity provider has withdrawn does
        not stay trusted through an outage.
    refresh_cooldown_seconds : float
        The shortest interval between two fetches once a key set is cached,
        so that tokens naming unknown keys cannot make every request reach
        the identity provider.
    failure_pause_seconds : float
        How long requests fail at once after a failed fetch, while no key
        set is cached. The next request after that fetches again.
    fetch_timeout_seconds : float
        How long a fetch waits for the connection, and for each read.
    """

    jwks_uri: str = field(default="")
    expected_audience: str | None = field(default=None)
    expected_issuer: str | None = field(default=None)
    cache_seconds: float = field(default=3600)
    max_stale_seconds: float = field(default=3600)
    refresh_cooldown_seconds: float = field(default=60)
    failure_pause_seconds: float = field(default=5)
    fetch_timeout_seconds: float = field(default=10)


# The algorithms each key type can verify. HMAC and "none" are left out:
# a key from a published set is public and must not act as a shared secret.
ALGORITHMS_BY_KEY_TYPE = {
    "RSA": frozenset({"RS256", "RS384", "RS512", "PS256", "PS384", "PS512"}),
    "EC": frozenset({"ES256", "ES384", "ES512", "ES256K"}),
    "OKP": frozenset({"EdDSA"}),
}


def read_header(token: str) -> dict[str, typing.Any]:
    """Read the header of a JWT.

    Parameters
    ----------
    token : str
        The compact serialization of the token.

    Returns
    -------
    dict
        The header, or an empty dict when it cannot be read. A malformed
        token fails later, at decoding.
    """
    try:
        header = json.loads(urlsafe_b64decode(token.split(".", 1)[0].encode()))
    except ValueError:
        return {}
    return header if isinstance(header, dict) else {}


def read_key_id(token: str) -> str | None:
    """Read the ``kid`` from the header of a JWT.

    Parameters
    ----------
    token : str
        The compact serialization of the token.

    Returns
    -------
    str or None
        The key id, or None when the header has none or cannot be read.
    """
    kid = read_header(token).get("kid")
    return kid if isinstance(kid, str) else None


def choose_algorithm(keys: list[dict[str, typing.Any]], header: dict[str, typing.Any]) -> str:
    """Choose the algorithm that verifies a token.

    The key is the one the token's ``kid`` names, or every key of the set
    when the token names none. The ``alg`` of the key decides. A single
    key without one, which RFC 7517 section 4.4 allows, takes the
    token's own ``alg`` if the key's type can verify it.

    Parameters
    ----------
    keys : list of dict
        The keys of the published set, as JWK objects.
    header : dict
        The header of the token.

    Returns
    -------
    str
        The algorithm the token must be verified with.

    Raises
    ------
    Oauth2Error
        If no key matches the token, or the keys leave the algorithm
        undecided, or the key's type cannot verify the token's algorithm.
    """
    kid = header.get("kid")
    matching = [key for key in keys if key.get("kid") == kid] if kid else keys
    if not matching:
        raise Oauth2Error("Unable to find the key of the token")
    declared = {key.get("alg") for key in matching}
    if len(declared) == 1:
        (only,) = declared
        if isinstance(only, str):
            return only
    if len(matching) > 1:
        raise Oauth2Error("Unable to decode the token with multiple algorithms")
    alg = header.get("alg")
    verifiable = ALGORITHMS_BY_KEY_TYPE.get(matching[0].get("kty"), frozenset())
    if not isinstance(alg, str) or alg not in verifiable:
        raise Oauth2Error("Unable to decode the token with an algorithm its key cannot verify")
    return alg


class JWKSAuthentication:
    """JWKS authentication instance.

    The key set is fetched on the first request and reused until
    ``cache_seconds`` pass, or until a token names a key the set lacks.
    Concurrent requests wait for one fetch and share its result, an error
    included. When a refresh fails, the cached set stays in use for up to
    ``max_stale_seconds`` more.
    """

    def __init__(
        self, config: JWKSConfig, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        """Initialize the authentication.

        Parameters
        ----------
        config : JWKSConfig
            The endpoint, the claims to check and the cache timings.
        transport : httpx.AsyncBaseTransport or None
            The transport the key set is fetched with, or None for the
            network.
        """
        self.config = config
        self._transport = transport
        if not (config.expected_audience or config.expected_issuer):
            logger.warning(
                "JWKS authentication has no expected audience or issuer: "
                "any unexpired token signed by these keys is accepted, "
                "including tokens issued for other applications."
            )
        self._keys: KeySet | None = None
        self._fetched_at = -math.inf
        self._attempted_at = -math.inf
        # Counts finished fetches, so a request that waited on the lock
        # can tell that a fetch ended while it waited.
        self._attempts = 0
        self._failure: Exception | None = None
        self._failed_at = -math.inf
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None

    def _get_lock(self) -> asyncio.Lock:
        """Return the fetch lock of the running event loop.

        Returns
        -------
        asyncio.Lock
            The lock, created anew when the loop has changed.
        """
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock, self._lock_loop = asyncio.Lock(), loop
        return self._lock

    def _is_usable(self, kid: str | None) -> bool:
        """Tell whether the cached set is fresh and holds ``kid``.

        Parameters
        ----------
        kid : str or None
            The key id the token names, or None when it names none.

        Returns
        -------
        bool
            True when a set is cached, younger than ``cache_seconds``, and
            either ``kid`` is None or the set holds it.
        """
        if self._keys is None:
            return False
        if time.monotonic() - self._fetched_at >= self.config.cache_seconds:
            return False
        return kid is None or any(key.kid == kid for key in self._keys.keys)

    def _is_servable(self) -> bool:
        """Tell whether the cached set is young enough to use after a failure.

        Returns
        -------
        bool
            True when a set is cached and younger than ``cache_seconds``
            plus ``max_stale_seconds``.
        """
        limit = self.config.cache_seconds + self.config.max_stale_seconds
        return self._keys is not None and time.monotonic() - self._fetched_at < limit

    def _is_cooling_down(self) -> bool:
        """Tell whether the last fetch is too recent to try another.

        Returns
        -------
        bool
            True within ``refresh_cooldown_seconds`` of the last fetch,
            whether it succeeded or not.
        """
        return time.monotonic() - self._attempted_at < self.config.refresh_cooldown_seconds

    def _get_recent_failure(self) -> Exception | None:
        """Get the error that makes a request fail without a fetch.

        Returns
        -------
        Exception or None
            The error of the last fetch while no set is cached and
            ``failure_pause_seconds`` have not passed since it failed,
            otherwise None.
        """
        if self._keys is not None or self._failure is None:
            return None
        if time.monotonic() - self._failed_at >= self.config.failure_pause_seconds:
            return None
        # Each raise of the same error adds its frames to the traceback.
        return self._failure.with_traceback(None)

    async def get_jwks(self, kid: str | None = None) -> KeySet:
        """Get the cached key set, fetching it when needed.

        Parameters
        ----------
        kid : str or None
            The key id the token names. A set that lacks it is fetched
            again, at most once per ``refresh_cooldown_seconds``.

        Returns
        -------
        KeySet
            The identity provider's keys. When a fetch fails and no set
            young enough is cached, the fetch error propagates to the
            caller and to the requests that waited for it.
        """
        keys = self._keys
        if keys is not None and self._is_usable(kid):
            return keys
        if (failure := self._get_recent_failure()) is not None:
            raise failure
        attempts = self._attempts
        async with self._get_lock():
            keys = self._keys
            if keys is not None and self._is_usable(kid):
                return keys
            is_retried = self._attempts != attempts
            if keys is not None and (is_retried or self._is_cooling_down()):
                if self._is_servable():
                    return keys
                if self._failure is not None:
                    raise self._failure
            elif is_retried and self._failure is not None:
                raise self._failure
            return await self._fetch_keys()

    async def _fetch_keys(self) -> KeySet:
        """Fetch the key set, or keep the cached one when the fetch fails.

        Returns
        -------
        KeySet
            The fetched set, or the cached one after a failed fetch while
            it is still within ``max_stale_seconds``.

        Raises
        ------
        httpx.HTTPError
            The request failed or the answer was not 2xx, and no set young
            enough is cached.
        ValueError
            The answer was not a key set, and no set young enough is
            cached.
        """
        url = self.config.jwks_uri
        self._attempted_at = time.monotonic()
        logger.info(f"Fetching JSON Web Key Set from {url}")
        try:
            async with httpx.AsyncClient(
                timeout=self.config.fetch_timeout_seconds, transport=self._transport
            ) as client:
                response = await client.get(url)
                response.raise_for_status()
                keys = JsonWebKey.import_key_set(response.json())
        except (httpx.HTTPError, ValueError) as error:
            self._attempts += 1
            self._failure, self._failed_at = error, time.monotonic()
            cached = self._keys
            if cached is None or not self._is_servable():
                logger.error(f"Unable to fetch the JSON Web Key Set: {error!r}")
                raise
            logger.warning(f"Keeping the cached JSON Web Key Set: {error!r}")
            return cached
        self._attempts += 1
        self._keys, self._fetched_at, self._failure = keys, self._attempted_at, None
        return keys

    async def decode_token(
        self,
        token: str,
    ) -> JWTClaims:
        """Validate and decode JWT."""
        try:
            jwks = await self.get_jwks(read_key_id(token))
            logger.debug(f"JSON Key Set: {jwks.as_json()}")
            alg = choose_algorithm(jwks.as_dict()["keys"], read_header(token))
            logger.debug(f"Algorithm used for decoding the token: {alg}")

            # A token without exp would stay valid forever.
            claim_options: dict[str, dict] = {"exp": {"essential": True}}
            if self.config.expected_audience:
                claim_options["aud"] = {
                    "essential": True,
                    "values": [self.config.expected_audience],
                }
            if self.config.expected_issuer:
                claim_options["iss"] = {
                    "essential": True,
                    "value": self.config.expected_issuer,
                }

            claims = JsonWebToken([alg]).decode(
                s=token,
                key=jwks,
                claims_options=claim_options,
            )
            logger.debug(f"Decoded claims: {claims}")

            if "client_id" in claims:
                # Insert Cognito's `client_id` into `aud` claim if `aud` claim is unset
                claims.setdefault("aud", claims["client_id"])

            # Validate audience after Cognito fallback if validation is configured
            if self.config.expected_audience:
                aud = claims.get("aud")
                sub = claims.get("sub", "unknown")
                if not aud:
                    logger.warning(
                        f"JWT validation failed: missing audience claim. "
                        f"Expected: '{self.config.expected_audience}', sub: '{sub}'"
                    )
                    raise Oauth2Error("Invalid audience: missing aud claim")
                # Handle both string and list audience
                aud_list = [aud] if isinstance(aud, str) else aud
                if self.config.expected_audience not in aud_list:
                    logger.warning(
                        f"JWT validation failed: audience mismatch. "
                        f"Expected: '{self.config.expected_audience}', "
                        f"received: '{aud}', sub: '{sub}'"
                    )
                    raise Oauth2Error(f"Invalid audience: expected {self.config.expected_audience}")

            # Validate issuer if configured
            if self.config.expected_issuer:
                iss = claims.get("iss")
                sub = claims.get("sub", "unknown")
                if not iss:
                    logger.warning(
                        f"JWT validation failed: missing issuer claim. "
                        f"Expected: '{self.config.expected_issuer}', sub: '{sub}'"
                    )
                    raise Oauth2Error("Invalid issuer: missing iss claim")
                if iss != self.config.expected_issuer:
                    logger.warning(
                        f"JWT validation failed: issuer mismatch. "
                        f"Expected: '{self.config.expected_issuer}', "
                        f"received: '{iss}', sub: '{sub}'"
                    )
                    raise Oauth2Error(f"Invalid issuer: expected {self.config.expected_issuer}")

            claims.validate()
        except KeyError:
            logger.error("Unable to find an algorithm in the key")
            raise Oauth2Error(  # ruff: ignore[raise-without-from-inside-except]
                "Unable to decode the token with a missing algorithm"
            )
        except errors.ExpiredTokenError:
            logger.error("Unable to validate an expired token")
            raise Oauth2Error("Unable to validate an expired token")  # ruff: ignore[raise-without-from-inside-except]
        except errors.JoseError:
            logger.error("Unable to decode token")
            raise Oauth2Error("Unable to decode token")  # ruff: ignore[raise-without-from-inside-except]
        except Oauth2Error:
            raise
        except Exception as error:
            # The message of an unexpected error may quote the token.
            logger.error(f"Unable to check the token: {type(error).__name__}")
            raise

        return claims
