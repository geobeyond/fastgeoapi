"""The lifespan of the MCP-enabled app closes the client the MCP server uses."""

import os
import sys
from unittest import mock

import pytest

MCP_ENV = {
    "ENV_STATE": "dev",
    "DEV_FASTGEOAPI_WITH_MCP": "true",
    "DEV_FASTGEOAPI_MCP_ALLOW_UNAUTHENTICATED": "true",
    "DEV_API_KEY_ENABLED": "false",
    "DEV_JWKS_ENABLED": "false",
    "DEV_OPA_ENABLED": "false",
}


@pytest.fixture(name="mcp_main")
def load_main_with_mcp():
    with mock.patch.dict(os.environ, MCP_ENV, clear=False):
        # The module builds its app at import, so import it afresh.
        for key in list(sys.modules):
            if key.startswith("fastgeoapi."):
                del sys.modules[key]
        from fastgeoapi.config.app import FactoryConfig

        FactoryConfig.get_config.cache_clear()
        import fastgeoapi.main as main

        yield main


@pytest.mark.asyncio
async def test_shutdown_closes_the_mcp_client(mcp_main):
    app = mcp_main.app

    async with app.router.lifespan_context(app):
        assert not mcp_main.mcp_api_client.is_closed

    assert mcp_main.mcp_api_client.is_closed


@pytest.mark.asyncio
async def test_a_failing_application_still_closes_the_mcp_client(mcp_main):
    app = mcp_main.app

    # The MCP lifespan runs a task group, which wraps the error.
    with pytest.raises(ExceptionGroup) as raised:
        async with app.router.lifespan_context(app):
            raise RuntimeError("boom")

    assert raised.group_contains(RuntimeError, match="boom")
    assert mcp_main.mcp_api_client.is_closed
