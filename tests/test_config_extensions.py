"""fastgeoapi's own keys in a pygeoapi configuration: a collection's ``view``, the map's style.

``fastgeoapi.*`` is imported at the top of this module, nowhere else.
"""

import re

import pytest
from pygeoapi.config import load_schema
from pygeoapi.util import yaml_load

from fastgeoapi.pygeoapi.config_extensions import (
    INGEST_SCHEMA,
    MAP_STYLE_SCHEMA,
    VIEW_SCHEMA,
    extend_schema,
    extension_problem,
)
from fastgeoapi.pygeoapi.factory import ConfigValidationError, normalize_config

CONFIG_PATH = "tests/data/pygeoapi-config.yml"
LIBERTY = "https://tiles.openfreemap.org/styles/liberty"
CATALOG = "https://catalog.example.org/catalog.json"
PORTOLAN_SCHEMA = "https://schemas.portolan-sdi.org/portolan/v0.1.1/schema.json"


@pytest.fixture
def config(monkeypatch) -> dict:
    """The suite's configuration, expanded the way the app expands it."""
    for name, value in {
        "HOST": "0.0.0.0",
        "PORT": "5000",
        "PYGEOAPI_BASEURL": "http://localhost:5000",
        "FASTGEOAPI_CONTEXT": "/geoapi",
    }.items():
        monkeypatch.setenv(name, value)
    with open(CONFIG_PATH) as handle:
        return yaml_load(handle)


def _collection_schemas(schema: dict) -> list[dict]:
    pattern = schema["properties"]["resources"]["patternProperties"]
    return [
        alternative
        for value in pattern.values()
        for alternative in value.get("anyOf", [value])
        if "extents" in alternative.get("properties", {})
    ]


def test_a_collection_with_a_view_is_accepted(config):
    config["resources"]["obs"]["view"] = {"center": [12.5, 42.0], "zoom": 6}

    normalized = normalize_config(config)

    assert normalized["resources"]["obs"]["view"] == {"center": [12.5, 42.0], "zoom": 6}


@pytest.mark.parametrize(
    ("view", "where"),
    [
        ({"center": [12.5, 42.0]}, "resources.obs.view"),
        ({"center": [200, 0], "zoom": 3}, "resources.obs.view.center.0"),
        ({"center": [0, 95], "zoom": 3}, "resources.obs.view.center.1"),
        ({"center": [0, 0], "zoom": 25}, "resources.obs.view.zoom"),
        ({"center": [0, 0], "zoom": 3, "pitch": 20}, "resources.obs.view"),
        ([12.5, 42.0, 6], "resources.obs.view"),
    ],
    ids=["no zoom", "longitude", "latitude", "zoom", "unknown key", "not an object"],
)
def test_a_wrong_view_is_refused_with_its_path(config, view, where):
    config["resources"]["obs"]["view"] = view

    with pytest.raises(ConfigValidationError, match=re.escape(f"configuration at {where}:")):
        normalize_config(config)


@pytest.mark.parametrize(
    "ingest",
    [
        {"from": "portolan", "catalog": CATALOG, "collection": "building"},
        {
            "from": "portolan",
            "catalog": "s3://catalogs/anncsu/catalog.json",
            "collection": "civici",
            "schema": PORTOLAN_SCHEMA,
        },
        {"from": "portolan", "catalog": "catalogs/local", "collection": "roads"},
    ],
    ids=["https", "bucket with schema", "local path"],
)
def test_a_collection_with_an_ingest_key_is_accepted(config, ingest):
    config["resources"]["obs"]["ingest"] = ingest

    assert normalize_config(config)["resources"]["obs"]["ingest"] == ingest


@pytest.mark.parametrize(
    ("ingest", "where"),
    [
        ({"from": "portolan", "catalog": CATALOG}, "resources.obs.ingest"),
        ({"from": "stac", "catalog": CATALOG, "collection": "b"}, "resources.obs.ingest.from"),
        ({"from": "portolan", "catalog": "", "collection": "b"}, "resources.obs.ingest.catalog"),
        ({"from": "portolan", "catalog": "  ", "collection": "b"}, "resources.obs.ingest.catalog"),
        (
            {"from": "portolan", "catalog": CATALOG, "collection": "  "},
            "resources.obs.ingest.collection",
        ),
        (
            {"from": "portolan", "catalog": CATALOG, "collection": "b", "schema": "v0.1.1"},
            "resources.obs.ingest.schema",
        ),
        (
            {"from": "portolan", "catalog": CATALOG, "collection": "b", "at": "2026-10-15"},
            "resources.obs.ingest",
        ),
        ("portolan", "resources.obs.ingest"),
    ],
    ids=[
        "no collection",
        "unknown source",
        "empty catalog",
        "blank catalog",
        "blank collection",
        "schema not a URL",
        "unknown key",
        "not an object",
    ],
)
def test_a_wrong_ingest_key_is_refused_with_its_path(config, ingest, where):
    config["resources"]["obs"]["ingest"] = ingest

    with pytest.raises(ConfigValidationError, match=re.escape(f"configuration at {where}:")):
        normalize_config(config)


def test_resources_without_collections_pass():
    assert extension_problem({}) is None
    assert extension_problem({"resources": None}) is None
    assert (
        extension_problem(
            {"resources": {"hello": {"type": "process", "view": 1, "ingest": "portolan"}}}
        )
        is None
    )


@pytest.mark.parametrize(
    "config",
    [{"resources": ["oops"]}, {"server": "oops"}, {"server": {"map": ["oops"]}}],
    ids=["resources as a list", "server as text", "map as a list"],
)
def test_a_document_of_another_shape_leaves_its_schema_to_complain(config):
    assert extension_problem(config) is None


def test_the_schema_offers_the_collection_keys_to_collections_only():
    schema = load_schema()

    extended = extend_schema(schema)

    assert all(alt["properties"]["view"] == VIEW_SCHEMA for alt in _collection_schemas(extended))
    assert all("view" not in alt["properties"] for alt in _collection_schemas(schema))
    assert all(
        alt["properties"]["ingest"] == INGEST_SCHEMA for alt in _collection_schemas(extended)
    )
    assert all("ingest" not in alt["properties"] for alt in _collection_schemas(schema))
    processes = [
        alternative
        for value in extended["properties"]["resources"]["patternProperties"].values()
        for alternative in value.get("anyOf", [value])
        if "processor" in alternative.get("properties", {})
    ]
    assert processes and all({"view", "ingest"}.isdisjoint(alt["properties"]) for alt in processes)


def test_a_map_style_is_accepted(config):
    config["server"]["map"]["style"] = LIBERTY

    assert normalize_config(config)["server"]["map"]["style"] == LIBERTY


@pytest.mark.parametrize("style", [42, "liberty", "ftp://tiles.example/style.json"])
def test_a_wrong_map_style_is_refused_with_its_path(config, style):
    config["server"]["map"]["style"] = style

    with pytest.raises(
        ConfigValidationError, match=re.escape("configuration at server.map.style:")
    ):
        normalize_config(config)


def test_the_schema_offers_the_map_style():
    schema = load_schema()

    extended = extend_schema(schema)

    assert extended["properties"]["server"]["properties"]["map"]["properties"]["style"] == (
        MAP_STYLE_SCHEMA
    )
    assert "style" not in schema["properties"]["server"]["properties"]["map"]["properties"]
