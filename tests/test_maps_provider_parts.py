"""The parts every map provider composes, and the MapLibre provider made of them."""

import pytest
from pygeoapi.provider.base import BaseProvider

from fastgeoapi.provider.base import AsyncProviderMixin, StorageBackedMixin
from tests.maps_fixtures import (
    FakeRenderer,
    build_map_parameters,
    create_fake_renderer,
    map_provider,
)
from tests.pmtiles_fixtures import TILE_BYTES, write_archive

ROME = [1379000.0, 5140000.0, 1403000.0, 5160000.0]  # EPSG:3857 metres
WEB_MERCATOR = "http://www.opengis.net/def/crs/EPSG/0/3857"


@pytest.fixture(autouse=True)
def _fresh_fakes():
    FakeRenderer.instances.clear()
    yield
    FakeRenderer.instances.clear()


class PlainMapProvider(AsyncProviderMixin, StorageBackedMixin, BaseProvider):
    """A family that is not MapLibre, whose style is the name of its data."""

    native_async = True

    def __init__(self, provider_def):
        from fastgeoapi.maps.queue import RenderQueue

        super().__init__(provider_def)
        self._queue = RenderQueue(
            lambda: create_fake_renderer({}), size=8, timeout=5.0, render_limit=20.0
        )

    def _style(self, name, transparent):
        if name is not None:
            raise KeyError(name)
        return {"data": self.provider_def["data"]}

    @property
    def limits(self):
        from fastgeoapi.interfaces.providers import MapLimits

        return MapLimits(32, 32, None)

    @property
    def capabilities(self):
        from fastgeoapi.interfaces.providers import MapCapabilities

        return MapCapabilities(
            crs=(WEB_MERCATOR,), default_crs=WEB_MERCATOR, formats=("png",), styles=()
        )

    async def arender_map(self, parameters):
        from fastgeoapi.provider.maps import build_map_request, draw_map

        request = build_map_request(
            self._style,
            max_size=32,
            style=parameters.style,
            bbox=parameters.bbox,
            width=parameters.width,
            height=parameters.height,
            crs=parameters.crs,
            transparent=parameters.transparent,
            format_=parameters.format_,
        )
        return await draw_map(self._queue, request, version=None)

    async def aget_version(self, parameters):
        return None

    def close(self):
        self._queue.close()


def test_the_maplibre_provider_is_one_line_of_bases_like_the_others():
    # Imported here, not at the top: tests that purge `fastgeoapi.*` from sys.modules
    # re-import the mixins, and the provider inherits from the new ones.
    from fastgeoapi.provider.base import AsyncProviderMixin, StorageBackedMixin
    from fastgeoapi.provider.maplibre import MapLibreMapProvider

    assert MapLibreMapProvider.__bases__ == (AsyncProviderMixin, StorageBackedMixin, BaseProvider)


@pytest.mark.asyncio
async def test_another_family_draws_by_composing_the_same_parts(tmp_path):
    from fastgeoapi.interfaces.providers import AsyncMapProvider

    provider = PlainMapProvider(map_provider(tmp_path / "roads.bin"))

    drawn = await provider.arender_map(
        build_map_parameters(bbox=ROME, width=16, height=16, crs=WEB_MERCATOR)
    )

    assert isinstance(provider, AsyncMapProvider)
    assert drawn.content.startswith(b"\x89PNG")
    assert FakeRenderer.instances[0].requests[0].style == {"data": str(tmp_path / "roads.bin")}


@pytest.mark.asyncio
async def test_another_family_keeps_the_limits_and_errors_of_the_parts(tmp_path):
    from fastgeoapi.provider.maps import MapParameterError, MapTooLargeError

    provider = PlainMapProvider(map_provider(tmp_path / "roads.bin"))

    with pytest.raises(MapTooLargeError):
        await provider.arender_map(
            build_map_parameters(bbox=ROME, width=64, height=16, crs=WEB_MERCATOR)
        )
    with pytest.raises(MapParameterError):
        await provider.arender_map(
            build_map_parameters(bbox=ROME, width=16, height=16, crs="EPSG:4326")
        )


def test_the_maplibre_classes_follow_from_its_capabilities(tmp_path):
    from fastgeoapi.provider.maplibre import MapLibreMapProvider
    from fastgeoapi.pygeoapi.map_limits import derive_map_conformance

    maps = "http://www.opengis.net/spec/ogcapi-maps-1/1.0/conf"
    archive = write_archive(tmp_path / "roads.pmtiles", {(0, 0, 0): TILE_BYTES(0, 0, 0)})
    provider = MapLibreMapProvider(map_provider(archive))

    assert not hasattr(MapLibreMapProvider, "conformance_classes")
    assert set(derive_map_conformance(provider.capabilities)) == {
        f"{maps}/core",
        f"{maps}/collection-map",
        f"{maps}/crs",
        f"{maps}/png",
    }
