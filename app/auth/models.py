"""Authentication models module."""

import pydantic
from openapi_pydantic.v3.v3_0 import Response

unauthorized = {"401": Response(description="Unauthenticated")}


class OAuth2Claim(pydantic.BaseModel):
    """Parse OAuth2 claims."""

    jti: str
    sub: str
    iat: int
    exp: int
    iss: str
    aud: str
    client_id: str | None = None


class TokenPayload(pydantic.BaseModel):
    """Parse payload to token endpoint."""

    grant_type: str
    resource: str
    scope: str
