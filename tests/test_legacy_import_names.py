"""Configurations written for the ``app`` import name keep loading."""

import copy
from pathlib import Path
from unittest.mock import patch

import pytest
from pygeoapi.util import yaml_load

import fastgeoapi.pygeoapi.factory as factory
from fastgeoapi.pygeoapi.factory import normalize_config
from tests.maps_fixtures import map_provider

LEGACY_FEATURES = "app.provider.geoparquet.GeoParquetProvider"
LEGACY_MAPS = "app.provider.maplibre.MapLibreMapProvider"
LEGACY_RENDERER = "app.maps.mlnative.create_renderer"
LEGACY_STYLES = "app.maps.styles.create_maplibre_styles"


@pytest.fixture(scope="module")
def base_config() -> dict:
    return yaml_load(Path("tests/data/pygeoapi-config.yml").open())


def _with_resource(config: dict, providers: list[dict]) -> dict:
    config = copy.deepcopy(config)
    config["resources"]["legacy"] = {
        "type": "collection",
        "title": "Legacy",
        "description": "A collection configured with the old import name",
        "keywords": ["legacy"],
        "extents": {"spatial": {"bbox": [-180, -90, 180, 90]}},
        "providers": providers,
    }
    return config


def _legacy_providers(tmp_path: Path) -> list[dict]:
    features = {
        "type": "feature",
        "name": LEGACY_FEATURES,
        "data": str(tmp_path / "data.parquet"),
        "id_field": "id",
    }
    maps = map_provider(tmp_path / "a.pmtiles")
    maps["name"] = LEGACY_MAPS
    maps["options"]["renderer"] = LEGACY_RENDERER
    maps["options"]["style_factory"] = LEGACY_STYLES
    return [features, maps]


def _normalize_and_collect_warnings(config: dict) -> list[str]:
    with patch.object(factory, "logger") as logger:
        normalize_config(config)
    return [call.args[0] for call in logger.warning.call_args_list]


def test_a_legacy_provider_name_is_read_as_fastgeoapi(base_config, tmp_path):
    config = _with_resource(base_config, _legacy_providers(tmp_path))
    _normalize_and_collect_warnings(config)

    features, maps = config["resources"]["legacy"]["providers"]
    assert features["name"] == "fastgeoapi.provider.geoparquet.GeoParquetProvider"
    assert maps["name"] == "fastgeoapi.provider.maplibre.MapLibreMapProvider"


def test_the_legacy_map_factories_are_read_as_fastgeoapi(base_config, tmp_path):
    config = _with_resource(base_config, _legacy_providers(tmp_path))
    _normalize_and_collect_warnings(config)

    options = config["resources"]["legacy"]["providers"][1]["options"]
    assert options["renderer"] == "fastgeoapi.maps.mlnative.create_renderer"
    assert options["style_factory"] == "fastgeoapi.maps.styles.create_maplibre_styles"


def test_each_rewritten_name_is_warned_with_its_place(base_config, tmp_path):
    config = _with_resource(base_config, _legacy_providers(tmp_path))
    messages = _normalize_and_collect_warnings(config)

    legacy = [message for message in messages if "app." in message]
    assert len(legacy) == 4
    for old in (LEGACY_FEATURES, LEGACY_MAPS, LEGACY_RENDERER, LEGACY_STYLES):
        assert any(old in message and "resources.legacy" in message for message in legacy)


def test_names_outside_the_legacy_package_stay_as_written(base_config, tmp_path):
    """Regression guard: only the ``app.`` prefix is rewritten, nothing else is warned."""
    maps = map_provider(tmp_path / "a.pmtiles")
    config = _with_resource(base_config, [maps])
    messages = _normalize_and_collect_warnings(config)

    options = config["resources"]["legacy"]["providers"][0]["options"]
    assert options["renderer"] == "tests.maps_fixtures.create_fake_renderer"
    assert not [message for message in messages if "app." in message]


def test_a_downstream_app_package_is_left_alone(base_config, tmp_path):
    """A project's own ``app`` package is not the old fastgeoapi one."""
    downstream = "app.custom_plugins.CustomProvider"
    features = {
        "type": "feature",
        "name": downstream,
        "data": str(tmp_path / "data.parquet"),
        "id_field": "id",
    }
    config = _with_resource(base_config, [features])
    messages = _normalize_and_collect_warnings(config)

    assert config["resources"]["legacy"]["providers"][0]["name"] == downstream
    assert not messages
