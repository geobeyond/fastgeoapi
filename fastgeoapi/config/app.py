"""App configuration module."""

import tempfile
from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def split_comma_separated(value: str | None) -> list[str]:
    """Split a comma-separated setting into its non-empty items.

    Parameters
    ----------
    value
        The value of the setting, or None when it is unset.

    Returns
    -------
    list of str
        The items with surrounding spaces removed, in order. Empty for None,
        an empty string or a value of only commas and spaces.
    """
    return [item.strip() for item in (value or "").split(",") if item.strip()]


class GlobalConfig(BaseSettings):
    """Global configurations."""

    # This variable will be loaded from the .env file. However, if there is a
    # shell environment variable having the same name, that will take precedence.

    ENV_STATE: str | None = None
    HOST: str
    PORT: str

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        case_sensitive=True,
        env_prefix="",
        env_nested_delimiter="_",
        env_file_encoding="utf-8",
    )


class DevConfig(GlobalConfig):
    """Development configurations."""

    # Override inherited fields to use unprefixed env vars
    HOST: str = Field(validation_alias="HOST")
    PORT: str = Field(validation_alias="PORT")

    ROOT_PATH: str | None = None
    AWS_LAMBDA_DEPLOY: bool | None = None
    # 12-factor defaults: a container must boot from environment
    # variables alone, with no .env on disk (create_logger builds
    # Path(LOG_PATH)/LOG_FILENAME at import time). The temp dir is
    # resolved via tempfile so TMPDIR is honored (and bandit B108
    # stays quiet for the right reason).
    LOG_PATH: str = tempfile.gettempdir()
    LOG_FILENAME: str = "fastgeoapi.log"
    LOG_LEVEL: str = "info"
    LOG_ENQUEUE: bool = True
    LOG_ROTATION: str = "1 days"
    LOG_RETENTION: str = "1 months"
    LOG_FORMAT: str = (
        "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | "
        "<level>{level: <8}</level> | "
        "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> "
        "[id:{extra[request_id]}] - <level>{message}</level>"
    )
    OPA_ENABLED: bool | None = None
    OPA_URL: str | None = None
    APP_URI: str | None = None
    OIDC_WELL_KNOWN_ENDPOINT: str | None = None
    OIDC_CLIENT_ID: str | None = None
    OIDC_CLIENT_SECRET: str | None = None
    API_KEY_ENABLED: bool | None = None
    JWKS_ENABLED: bool | None = None
    OAUTH2_JWKS_ENDPOINT: str | None = None
    OAUTH2_TOKEN_ENDPOINT: str | None = None
    OAUTH2_EXPECTED_AUDIENCE: str | None = None
    OAUTH2_EXPECTED_ISSUER: str | None = None
    PYGEOAPI_KEY_GLOBAL: str | None = None
    PYGEOAPI_BASEURL: str
    PYGEOAPI_CONFIG: str
    PYGEOAPI_OPENAPI: str
    PYGEOAPI_SECURITY_SCHEME: str | None = None
    FASTGEOAPI_CONTEXT: str
    FASTGEOAPI_REVERSE_PROXY: bool | None = None
    FASTGEOAPI_WITH_MCP: bool = False
    FASTGEOAPI_MCP_CONSENT_MODE: str | None = None
    FASTGEOAPI_MCP_ALLOW_UNAUTHENTICATED: bool = False
    FASTGEOAPI_MCP_SKILLS: bool = True
    FASTGEOAPI_CACHE_DIR: str | None = None
    # Where the byte ranges read from remote objects are kept for the
    # processes of this machine: a directory or a store URL, or "off" to
    # turn the cache off. Unset, it lives in "ranges" next to the schema cache.
    FASTGEOAPI_RANGE_CACHE: str | None = None
    FASTGEOAPI_RANGE_CACHE_MAX_MB: int = 512
    FASTGEOAPI_RANGE_CACHE_REVALIDATE_SECONDS: int = 300
    # Seconds a browser or a cache may keep a map or a tile; 0 sends no
    # cache headers. With authentication in a gateway in front of
    # fastgeoapi, set 0: fastgeoapi does not see it and would mark the
    # answers public.
    FASTGEOAPI_HTTP_MAX_AGE_SECONDS: int = 300
    # Response headers which can be read by the browser from another origin
    # (Access-Control-Expose-Headers), comma-separated. Empty exposes none.
    FASTGEOAPI_CORS_EXPOSE_HEADERS: str = "Location,ETag,Content-Crs,Link"
    FASTGEOAPI_MCP_ACCESS_TOKEN_EXPIRY_SECONDS: int | None = None
    # Seconds between polls of the configuration source; 0 disables it.
    # Set it when more than one process reads the same source, for example
    # several uvicorn workers or several single-worker instances behind an
    # orchestrator. The reload webhook only reaches the process that
    # receives it; the others catch up by polling.
    FASTGEOAPI_CONFIG_POLL_SECONDS: int = 0
    # Comma-separated issuers whose ID-JAG assertions this authorization
    # server accepts (Enterprise-Managed Authorization). Empty by default:
    # the grant stays off until an operator names the enterprise IdPs it
    # trusts, so nobody can mint tokens with an assertion we never vetted.
    FASTGEOAPI_MCP_TRUSTED_ISSUERS: str | None = None
    # Reverse-DNS name of this deployment's MCP server card (SEP-2127),
    # e.g. `it.geobeyond/fastgeoapi`. Derived from APP_URI when unset.
    FASTGEOAPI_MCP_SERVER_NAME: str | None = None
    # Which HTML pages to serve: pygeoapi's templates, or fastgeoapi's own
    # pages (native), which need the html extra.
    FASTGEOAPI_HTML_PAGES: Literal["pygeoapi", "native"] = "pygeoapi"
    # A directory of templates that replace the native pages of the same
    # name; the others still come from the package.
    FASTGEOAPI_HTML_TEMPLATES: str | None = None
    # The largest map size for every collection, published in the OpenAPI
    # document as `x-OGC-limits.maps`: a collection may lower it, never
    # raise it. No pixel limit when unset.
    FASTGEOAPI_MAPS_MAX_WIDTH: int = 2048
    FASTGEOAPI_MAPS_MAX_HEIGHT: int = 2048
    FASTGEOAPI_MAPS_MAX_PIXELS: int | None = None
    # The most values one EDR query may return, counted over parameters,
    # times and places; a collection may lower it, never raise it.
    FASTGEOAPI_EDR_MAX_VALUES: int = 1_000_000

    model_config = SettingsConfigDict(
        env_prefix="DEV_",
        env_file=".env",
        env_file_encoding="utf-8",
    )


class ProdConfig(GlobalConfig):
    """Production configurations."""

    # Override inherited fields to use unprefixed env vars
    HOST: str = Field(validation_alias="HOST")
    PORT: str = Field(validation_alias="PORT")

    ROOT_PATH: str | None = None
    AWS_LAMBDA_DEPLOY: bool | None = None
    # 12-factor defaults: a container must boot from environment
    # variables alone, with no .env on disk (create_logger builds
    # Path(LOG_PATH)/LOG_FILENAME at import time). The temp dir is
    # resolved via tempfile so TMPDIR is honored (and bandit B108
    # stays quiet for the right reason).
    LOG_PATH: str = tempfile.gettempdir()
    LOG_FILENAME: str = "fastgeoapi.log"
    LOG_LEVEL: str = "info"
    LOG_ENQUEUE: bool = True
    LOG_ROTATION: str = "1 days"
    LOG_RETENTION: str = "1 months"
    LOG_FORMAT: str = (
        "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | "
        "<level>{level: <8}</level> | "
        "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> "
        "[id:{extra[request_id]}] - <level>{message}</level>"
    )
    OPA_ENABLED: bool | None = None
    OPA_URL: str | None = None
    APP_URI: str | None = None
    OIDC_WELL_KNOWN_ENDPOINT: str | None = None
    OIDC_CLIENT_ID: str | None = None
    OIDC_CLIENT_SECRET: str | None = None
    API_KEY_ENABLED: bool | None = None
    JWKS_ENABLED: bool | None = None
    OAUTH2_JWKS_ENDPOINT: str | None = None
    OAUTH2_TOKEN_ENDPOINT: str | None = None
    OAUTH2_EXPECTED_AUDIENCE: str | None = None
    OAUTH2_EXPECTED_ISSUER: str | None = None
    PYGEOAPI_KEY_GLOBAL: str | None = None
    PYGEOAPI_BASEURL: str
    PYGEOAPI_CONFIG: str
    PYGEOAPI_OPENAPI: str
    PYGEOAPI_SECURITY_SCHEME: str | None = None
    FASTGEOAPI_CONTEXT: str
    FASTGEOAPI_REVERSE_PROXY: bool | None = None
    FASTGEOAPI_WITH_MCP: bool = False
    FASTGEOAPI_MCP_CONSENT_MODE: str | None = None
    FASTGEOAPI_MCP_ALLOW_UNAUTHENTICATED: bool = False
    FASTGEOAPI_MCP_SKILLS: bool = True
    FASTGEOAPI_CACHE_DIR: str | None = None
    # Where the byte ranges read from remote objects are kept for the
    # processes of this machine: a directory or a store URL, or "off" to
    # turn the cache off. Unset, it lives in "ranges" next to the schema cache.
    FASTGEOAPI_RANGE_CACHE: str | None = None
    FASTGEOAPI_RANGE_CACHE_MAX_MB: int = 512
    FASTGEOAPI_RANGE_CACHE_REVALIDATE_SECONDS: int = 300
    # Seconds a browser or a cache may keep a map or a tile; 0 sends no
    # cache headers. With authentication in a gateway in front of
    # fastgeoapi, set 0: fastgeoapi does not see it and would mark the
    # answers public.
    FASTGEOAPI_HTTP_MAX_AGE_SECONDS: int = 300
    # Response headers which can be read by the browser from another origin
    # (Access-Control-Expose-Headers), comma-separated. Empty exposes none.
    FASTGEOAPI_CORS_EXPOSE_HEADERS: str = "Location,ETag,Content-Crs,Link"
    FASTGEOAPI_MCP_ACCESS_TOKEN_EXPIRY_SECONDS: int | None = None
    # Seconds between polls of the configuration source; 0 disables it.
    # Set it when more than one process reads the same source, for example
    # several uvicorn workers or several single-worker instances behind an
    # orchestrator. The reload webhook only reaches the process that
    # receives it; the others catch up by polling.
    FASTGEOAPI_CONFIG_POLL_SECONDS: int = 0
    # Comma-separated issuers whose ID-JAG assertions this authorization
    # server accepts (Enterprise-Managed Authorization). Empty by default:
    # the grant stays off until an operator names the enterprise IdPs it
    # trusts, so nobody can mint tokens with an assertion we never vetted.
    FASTGEOAPI_MCP_TRUSTED_ISSUERS: str | None = None
    # Reverse-DNS name of this deployment's MCP server card (SEP-2127),
    # e.g. `it.geobeyond/fastgeoapi`. Derived from APP_URI when unset.
    FASTGEOAPI_MCP_SERVER_NAME: str | None = None
    # Which HTML pages to serve: pygeoapi's templates, or fastgeoapi's own
    # pages (native), which need the html extra.
    FASTGEOAPI_HTML_PAGES: Literal["pygeoapi", "native"] = "pygeoapi"
    # A directory of templates that replace the native pages of the same
    # name; the others still come from the package.
    FASTGEOAPI_HTML_TEMPLATES: str | None = None
    # The largest map size for every collection, published in the OpenAPI
    # document as `x-OGC-limits.maps`: a collection may lower it, never
    # raise it. No pixel limit when unset.
    FASTGEOAPI_MAPS_MAX_WIDTH: int = 2048
    FASTGEOAPI_MAPS_MAX_HEIGHT: int = 2048
    FASTGEOAPI_MAPS_MAX_PIXELS: int | None = None
    # The most values one EDR query may return, counted over parameters,
    # times and places; a collection may lower it, never raise it.
    FASTGEOAPI_EDR_MAX_VALUES: int = 1_000_000

    model_config = SettingsConfigDict(
        env_prefix="PROD_",
        env_file=".env",
        env_file_encoding="utf-8",
    )


class FactoryConfig:
    """Returns a config instance depending on the ENV_STATE variable."""

    def __init__(self, env_state: str | None):
        """Initialize factory configuration."""
        self.env_state = env_state

    def __call__(self):
        """Handle runtime configuration."""
        return self.get_config(self.env_state)

    @classmethod
    @lru_cache
    def get_config(cls, env_state: str):
        """Get configuration based on environment state with caching."""
        if env_state == "dev":
            return DevConfig()

        elif env_state == "prod":
            return ProdConfig()


configuration = FactoryConfig(env_state=GlobalConfig().ENV_STATE)()
