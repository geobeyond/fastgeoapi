"""The algorithm that verifies a token comes from the key that signed it."""

import base64
import hashlib
import hmac
import json
import time

import httpx
import pytest
from authlib.jose import JsonWebKey, jwt

from fastgeoapi.auth.auth_jwks import JWKSAuthentication, JWKSConfig, choose_algorithm
from fastgeoapi.auth.exceptions import Oauth2Error

JWKS_URI = "https://idp.example.com/jwks"


def _generate_key(kty, crv_or_size, kid, alg=None):
    parameters = {"kid": kid, "use": "sig"}
    if alg:
        parameters["alg"] = alg
    return JsonWebKey.generate_key(kty, crv_or_size, parameters, is_private=True)


def _claims():
    now = int(time.time())
    return {"sub": "user", "exp": now + 600, "iat": now}


def _sign(key, kid, alg):
    return jwt.encode({"alg": alg, "kid": kid}, _claims(), key).decode()


def _encode(part):
    return base64.urlsafe_b64encode(part).rstrip(b"=")


def _forge_with_public_key(key, kid):
    """Sign with HS256, using the public key as the shared secret."""
    header = _encode(json.dumps({"alg": "HS256", "kid": kid}).encode())
    payload = _encode(json.dumps(_claims()).encode())
    secret = key.as_pem(is_private=False)
    signature = _encode(hmac.new(secret, header + b"." + payload, hashlib.sha256).digest())
    return (header + b"." + payload + b"." + signature).decode()


def _authenticate_with(*keys):
    # as_dict drops the options a key was generated with, alg among them.
    published = {
        "keys": [
            key.as_dict(is_private=False, **{k: v for k, v in key.options.items() if k == "alg"})
            for key in keys
        ]
    }

    def handle(request):
        return httpx.Response(200, json=published)

    config = JWKSConfig(jwks_uri=JWKS_URI)
    return JWKSAuthentication(config, transport=httpx.MockTransport(handle))


@pytest.mark.asyncio
async def test_a_key_without_alg_verifies_its_token():
    key = _generate_key("RSA", 2048, "rsa")
    auth = _authenticate_with(key)

    claims = await auth.decode_token(_sign(key, "rsa", "RS512"))

    assert claims["sub"] == "user"


@pytest.mark.asyncio
async def test_a_key_without_alg_refuses_a_symmetric_algorithm():
    key = _generate_key("RSA", 2048, "rsa")
    auth = _authenticate_with(key)

    with pytest.raises(Oauth2Error):
        await auth.decode_token(_forge_with_public_key(key, "rsa"))


@pytest.mark.asyncio
async def test_keys_of_two_algorithms_verify_their_own_tokens():
    rsa = _generate_key("RSA", 2048, "rsa", alg="RS256")
    ec = _generate_key("EC", "P-256", "ec", alg="ES256")
    auth = _authenticate_with(rsa, ec)

    rsa_claims = await auth.decode_token(_sign(rsa, "rsa", "RS256"))
    ec_claims = await auth.decode_token(_sign(ec, "ec", "ES256"))

    assert rsa_claims["sub"] == ec_claims["sub"] == "user"


@pytest.mark.asyncio
async def test_a_token_naming_another_algorithm_than_its_key_is_refused():
    key = _generate_key("RSA", 2048, "rsa", alg="RS256")
    auth = _authenticate_with(key)

    with pytest.raises(Oauth2Error):
        await auth.decode_token(_sign(key, "rsa", "RS512"))


@pytest.mark.parametrize("alg", ["HS256", "none", None])
def test_a_key_without_alg_takes_no_algorithm_its_type_cannot_verify(alg):
    with pytest.raises(Oauth2Error):
        choose_algorithm([{"kty": "RSA", "kid": "rsa"}], {"alg": alg, "kid": "rsa"})
