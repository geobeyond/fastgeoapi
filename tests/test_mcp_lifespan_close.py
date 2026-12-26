"""The lifespan of the MCP-enabled app closes the client the MCP server uses."""

import pytest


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
