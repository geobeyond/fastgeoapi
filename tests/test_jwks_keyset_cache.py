"""The JWKS is fetched once and reused until it expires or a new key appears."""

import asyncio
import time
import traceback
import uuid
from unittest.mock import MagicMock, patch

import httpx
import pytest
from authlib.jose import JsonWebKey, jwt

from fastgeoapi.auth.auth_jwks import JWKSAuthentication, JWKSConfig

JWKS_URI = "https://idp.example.com/jwks"


def _generate_key(kid):
    return JsonWebKey.generate_key(
        "RSA", 2048, {"kid": kid, "alg": "RS256", "use": "sig"}, is_private=True
    )


def _sign(key, kid):
    now = int(time.time())
    claims = {"sub": "user", "exp": now + 600, "iat": now, "jti": str(uuid.uuid4())}
    return jwt.encode({"alg": "RS256", "kid": kid}, claims, key).decode()


class _IdentityProvider:
    """A JWKS endpoint that counts its requests and serves the keys it holds."""

    def __init__(self, *keys):
        self.keys = list(keys)
        self.requests = 0
        self.failing = False
        self.delay = 0.0

    async def handle(self, request):
        self.requests += 1
        await asyncio.sleep(self.delay)
        if self.failing:
            return httpx.Response(503)
        return httpx.Response(
            200, json={"keys": [key.as_dict(is_private=False, alg="RS256") for key in self.keys]}
        )


def _authenticate_with(idp, **options):
    config = JWKSConfig(jwks_uri=JWKS_URI, **options)
    return JWKSAuthentication(config, transport=httpx.MockTransport(idp.handle))


@pytest.mark.asyncio
async def test_two_tokens_cost_one_fetch():
    key = _generate_key("one")
    idp = _IdentityProvider(key)
    auth = _authenticate_with(idp)

    await auth.decode_token(_sign(key, "one"))
    await auth.decode_token(_sign(key, "one"))

    assert idp.requests == 1


@pytest.mark.asyncio
async def test_concurrent_first_requests_share_one_fetch():
    key = _generate_key("one")
    idp = _IdentityProvider(key)
    idp.delay = 0.05
    auth = _authenticate_with(idp)

    await asyncio.gather(*(auth.decode_token(_sign(key, "one")) for _ in range(5)))

    assert idp.requests == 1


@pytest.mark.asyncio
async def test_a_rotated_key_is_fetched_when_a_token_names_it():
    old, new = _generate_key("old"), _generate_key("new")
    idp = _IdentityProvider(old)
    auth = _authenticate_with(idp, refresh_cooldown_seconds=0)
    await auth.decode_token(_sign(old, "old"))

    idp.keys = [new]
    claims = await auth.decode_token(_sign(new, "new"))

    assert claims["sub"] == "user"
    assert idp.requests == 2


@pytest.mark.asyncio
async def test_unknown_keys_do_not_refetch_within_the_cooldown():
    key = _generate_key("one")
    idp = _IdentityProvider(key)
    auth = _authenticate_with(idp, refresh_cooldown_seconds=60)
    await auth.decode_token(_sign(key, "one"))

    for kid in ("forged-1", "forged-2", "forged-3"):
        await auth.get_jwks(kid)

    assert idp.requests == 1


@pytest.mark.asyncio
async def test_an_expired_set_is_fetched_again():
    key = _generate_key("one")
    idp = _IdentityProvider(key)
    auth = _authenticate_with(idp, cache_seconds=0, refresh_cooldown_seconds=0)

    await auth.decode_token(_sign(key, "one"))
    await auth.decode_token(_sign(key, "one"))

    assert idp.requests == 2


@pytest.mark.asyncio
async def test_a_failed_refresh_keeps_the_cached_set():
    key = _generate_key("one")
    idp = _IdentityProvider(key)
    auth = _authenticate_with(idp, cache_seconds=0, refresh_cooldown_seconds=0)
    await auth.decode_token(_sign(key, "one"))

    idp.failing = True
    claims = await auth.decode_token(_sign(key, "one"))

    assert claims["sub"] == "user"
    assert idp.requests == 2


@pytest.mark.asyncio
async def test_a_failed_first_fetch_is_retried_after_the_pause():
    idp = _IdentityProvider(_generate_key("one"))
    idp.failing = True
    auth = _authenticate_with(idp)
    clock = MagicMock()
    clock.monotonic.return_value = 100.0
    with patch.dict(JWKSAuthentication.get_jwks.__globals__, {"time": clock}):
        with pytest.raises(httpx.HTTPStatusError):
            await auth.get_jwks("one")
        idp.failing = False

        clock.monotonic.return_value = 104.9
        with pytest.raises(httpx.HTTPStatusError):
            await auth.get_jwks("one")
        assert idp.requests == 1

        clock.monotonic.return_value = 105.0
        keys = await auth.get_jwks("one")

    assert [k.kid for k in keys.keys] == ["one"]
    assert idp.requests == 2


@pytest.mark.asyncio
async def test_no_fetch_starts_in_the_pause_after_a_failed_first_one():
    idp = _IdentityProvider()
    idp.failing = True
    auth = _authenticate_with(idp)

    for _ in range(3):
        with pytest.raises(httpx.HTTPStatusError):
            await auth.get_jwks("one")

    assert idp.requests == 1


@pytest.mark.asyncio
async def test_the_pause_starts_when_the_fetch_fails():
    idp = _IdentityProvider()
    idp.failing = True
    idp.delay = 0.3
    auth = _authenticate_with(idp, failure_pause_seconds=0.2)

    for _ in range(2):
        with pytest.raises(httpx.HTTPStatusError):
            await auth.get_jwks("one")

    assert idp.requests == 1


@pytest.mark.asyncio
async def test_a_repeated_failure_does_not_pile_up_tracebacks():
    idp = _IdentityProvider()
    idp.failing = True
    auth = _authenticate_with(idp)
    depths = []

    for _ in range(4):
        with pytest.raises(httpx.HTTPStatusError) as caught:
            await auth.get_jwks("one")
        depths.append(len(list(traceback.walk_tb(caught.value.__traceback__))))

    assert depths[1] == depths[2] == depths[3]


@pytest.mark.asyncio
async def test_a_fetch_gives_up_after_ten_seconds():
    timeouts = []

    def handle(request):
        timeouts.append(request.extensions["timeout"])
        return httpx.Response(200, json={"keys": []})

    await JWKSAuthentication(
        JWKSConfig(jwks_uri=JWKS_URI), transport=httpx.MockTransport(handle)
    ).get_jwks()

    assert timeouts == [dict.fromkeys(("connect", "read", "write", "pool"), 10)]


@pytest.mark.asyncio
async def test_a_failed_first_fetch_says_why_in_the_log():
    transport = httpx.MockTransport(lambda request: httpx.Response(503))
    authentication = JWKSAuthentication(JWKSConfig(jwks_uri=JWKS_URI), transport)
    logger = MagicMock()
    with (
        patch.dict(JWKSAuthentication.get_jwks.__globals__, {"logger": logger}),
        pytest.raises(httpx.HTTPStatusError),
    ):
        await authentication.get_jwks()

    assert "503" in str(logger.error.mock_calls)


@pytest.mark.asyncio
async def test_a_set_past_the_stale_limit_is_refused():
    key = _generate_key("one")
    idp = _IdentityProvider(key)
    auth = _authenticate_with(idp, cache_seconds=0, max_stale_seconds=0, refresh_cooldown_seconds=0)
    await auth.get_jwks("one")

    idp.failing = True

    with pytest.raises(httpx.HTTPStatusError):
        await auth.get_jwks("one")


@pytest.mark.asyncio
async def test_a_set_past_the_stale_limit_is_refused_during_the_cooldown():
    key = _generate_key("one")
    idp = _IdentityProvider(key)
    auth = _authenticate_with(idp, cache_seconds=0, max_stale_seconds=0, refresh_cooldown_seconds=0)
    await auth.get_jwks("one")
    idp.failing = True
    with pytest.raises(httpx.HTTPStatusError):
        await auth.get_jwks("one")

    auth.config.refresh_cooldown_seconds = 60

    with pytest.raises(httpx.HTTPStatusError):
        await auth.get_jwks("one")
    assert idp.requests == 2


@pytest.mark.asyncio
async def test_requests_waiting_on_a_failed_first_fetch_share_its_error():
    key = _generate_key("one")
    idp = _IdentityProvider(key)
    idp.failing = True
    idp.delay = 0.05
    auth = _authenticate_with(idp)

    results = await asyncio.gather(
        *(auth.get_jwks("one") for _ in range(5)), return_exceptions=True
    )

    assert all(isinstance(result, httpx.HTTPStatusError) for result in results)
    assert idp.requests == 1
