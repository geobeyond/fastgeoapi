"""An application that mounts fastgeoapi can run fastgeoapi's lifespan as its own."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI

from fastgeoapi import main


@pytest.mark.asyncio
async def test_the_lifespan_handed_to_the_mounting_app_starts_the_poller():
    geoapi = main.create_app()
    outer = FastAPI(lifespan=geoapi.router.lifespan_context)
    outer.mount("/ogc", geoapi)
    poll = AsyncMock()

    with (
        patch.object(main.cfg, "FASTGEOAPI_CONFIG_POLL_SECONDS", 3600),
        patch.object(geoapi.state.reload_manager, "poll_forever", poll),
    ):
        async with outer.router.lifespan_context(outer):
            await asyncio.sleep(0)

    poll.assert_called_once_with(3600)
