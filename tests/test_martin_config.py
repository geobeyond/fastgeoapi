"""The martin config the tile provider asks for (app/provider/martin.py).

Pure translation from a tile provider's definition to a martin config.
The translation itself calls no `martin_py`, but the module imports it,
so these tests need the `martin` extra too.
"""

from __future__ import annotations

import pytest
from pygeoapi.provider.base import ProviderGenericError

pytest.importorskip("martin_py", reason="app.provider.martin needs the `martin` extra")

from app.provider.martin import (
    MartinTilesConfig,
    build_source_config,
    derive_layer_id,
    detect_source_kind,
    is_single_object,
)

MVT = "application/vnd.mapbox-vector-tile"


def _martin_config(data: str, store_options: dict | None = None, **options) -> dict:
    """The martin config of a tile provider serving ``data`` with ``options``."""
    config = MartinTilesConfig.create_from_parts(
        data, {"zoom": {"min": 0, "max": 14}, **options}, store_options
    )
    return build_source_config(
        config.kind,
        config.data,
        config.layer_id,
        geometry_column=config.geometry_column,
        srid=config.srid,
        store_options=config.store_options,
        cache_size_mb=config.cache_size_mb,
    )


# --- one provider, one source ----------------------------------------------


def test_a_geojson_file_becomes_a_geojson_source_named_after_it():
    assert _martin_config("tests/data/lakes.geojson") == {
        "geojson": {"sources": {"lakes": "tests/data/lakes.geojson"}}
    }


def test_a_geoparquet_file_becomes_a_duckdb_source():
    assert _martin_config(
        "tests/data/parcels.parquet", geometry_column="wkb_geometry", srid=3857
    ) == {
        "duckdb": {
            "sources": [
                {
                    "geoparquet": "tests/data/parcels.parquet",
                    "layer_id": "parcels",
                    "geometry_column": "wkb_geometry",
                    "srid": 3857,
                }
            ]
        }
    }


def test_geometry_column_and_srid_default_as_in_the_geoparquet_provider():
    (source,) = _martin_config("tests/data/parcels.parquet")["duckdb"]["sources"]
    assert (source["geometry_column"], source["srid"]) == ("geom", 4326)


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ("s3://bucket/theme=places/", "s3://bucket/theme=places/**/*.parquet"),
        ("s3://bucket/theme=places", "s3://bucket/theme=places/**/*.parquet"),
        ("s3://bucket/places.parquet", "s3://bucket/places.parquet"),
        ("s3://bucket/part-*.parquet", "s3://bucket/part-*.parquet"),
        ("s3://bucket/roads.PARQUET", "s3://bucket/roads.PARQUET"),
        ("s3://bucket/roads.GeoParquet", "s3://bucket/roads.GeoParquet"),
        (
            "https://host/roads.parquet?token=abc",
            "https://host/roads.parquet?token=abc",
        ),
    ],
)
def test_a_remote_geoparquet_directory_becomes_a_glob(data, expected):
    (source,) = _martin_config(data)["duckdb"]["sources"]
    assert source["geoparquet"] == expected


def test_a_location_naming_no_file_takes_the_default_layer_id():
    (source,) = _martin_config("s3://bucket/theme=places/")["duckdb"]["sources"]
    assert source["layer_id"] == "tiles"


def test_layer_id_option_names_the_source():
    assert _martin_config("tests/data/lakes.geojson", layer_id="water") == {
        "geojson": {"sources": {"water": "tests/data/lakes.geojson"}}
    }


def test_a_pmtiles_archive_becomes_a_pmtiles_source():
    assert _martin_config("tests/data/basemap.pmtiles") == {
        "pmtiles": {"sources": {"basemap": "tests/data/basemap.pmtiles"}}
    }


def test_cache_size_sets_martins_tile_cache():
    assert _martin_config("tests/data/lakes.geojson", cache_size_mb=0)["cache"] == {"size_mb": 0}


def test_store_options_are_translated_for_a_remote_dataset():
    (source,) = _martin_config(
        "s3://bucket/places.parquet",
        store_options={
            "key_id": "k",
            "secret": "s",
            "endpoint": "minio:9000",
            "use_ssl": False,
        },
    )["duckdb"]["sources"]
    assert source["access_key_id"] == "k"
    assert source["secret_access_key"] == "s"
    assert source["endpoint"] == "http://minio:9000"
    assert source["allow_http"] is True


def test_store_options_are_ignored_for_a_local_file():
    (source,) = _martin_config("tests/data/parcels.parquet", store_options={"key_id": "k"})[
        "duckdb"
    ]["sources"]
    assert "access_key_id" not in source


@pytest.mark.parametrize(
    ("data", "options"),
    [
        ("tests/data/obs.csv", {}),
        ("tests/data/parcels", {}),
        ("tests/data/lakes.geojson", {"worker_threads": 0}),
        ("tests/data/lakes.geojson", {"cache_size_mb": -1}),
        ("tests/data/lakes.geojson", {"srid": "not-a-number"}),
        ("tests/data/lakes.geojson", {"layer_id": " "}),
    ],
)
def test_what_martin_cannot_serve_is_refused(data, options):
    with pytest.raises(ProviderGenericError):
        _martin_config(data, **options)


def test_an_invalid_option_keeps_the_conversion_error_as_its_cause():
    with pytest.raises(ProviderGenericError) as raised:
        _martin_config("a.geojson", srid="not-a-number")
    assert isinstance(raised.value.__cause__, ValueError)


def test_credentials_stay_out_of_the_configs_repr():
    config = MartinTilesConfig.create_from_parts(
        "s3://bucket/places.parquet", {}, {"secret": "do-not-print"}
    )
    assert "do-not-print" not in repr(config)


# --- the building blocks ------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "kind"),
    [
        ("data/rome.geojson", "geojson"),
        ("https://example.org/a.json", "geojson"),
        ("s3://b/tiles/roads.pmtiles", "pmtiles"),
        ("s3://b/overture/roads.parquet", "duckdb"),
        ("data/roads.geoparquet", "duckdb"),
        ("s3://b/overture/*.parquet", "duckdb"),
        ("s3://b/overture/", "duckdb"),
        ("s3://b/theme=places", "duckdb"),
    ],
)
def test_source_kind_by_extension(data, kind):
    assert detect_source_kind(data) == kind


@pytest.mark.parametrize("data", ["data/obs.csv", "data/folder"])
def test_a_location_without_a_source_kind_is_refused(data):
    with pytest.raises(ProviderGenericError, match="martin cannot tile"):
        detect_source_kind(data)


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ("s3://b/overture/transportation-lazio.parquet", "transportation-lazio"),
        ("data/rome.geojson", "rome"),
        ("s3://b/overture/*.parquet", "fallback"),
        ("s3://b/overture/", "fallback"),
        ("data/folder", "fallback"),
    ],
)
def test_layer_id_from_data(data, expected):
    assert derive_layer_id(data, "fallback") == expected


@pytest.mark.parametrize(
    ("data", "one"),
    [
        ("s3://b/a.parquet", True),
        ("data/rome.geojson", True),
        ("s3://b/*.parquet", False),
        ("s3://b/prefix/", False),
        ("s3://b/theme=places", False),
        ("https://host/roads.parquet?token=abc", False),
        ("https://host/prefix/?token=abc", False),
        ("s3://b/part-[0-9].parquet", False),
    ],
)
def test_only_a_single_object_has_a_version_to_follow(data, one):
    assert is_single_object(data) is one


def test_one_source_config_per_kind():
    assert build_source_config("geojson", "a.geojson", "a") == {
        "geojson": {"sources": {"a": "a.geojson"}}
    }
    assert build_source_config("pmtiles", "a.pmtiles", "a", cache_size_mb=0) == {
        "pmtiles": {"sources": {"a": "a.pmtiles"}},
        "cache": {"size_mb": 0},
    }


# --- from a provider definition, as scripts/bench_tiles.py reads it ------------


def test_a_provider_definition_gives_the_config_the_provider_loads():
    provider_def = {
        "type": "tile",
        "name": "app.provider.martin.MartinTilesProvider",
        "data": "s3://bucket/places.parquet",
        "store_options": {"key_id": "k", "secret": "s"},
        "options": {"zoom": {"min": 0, "max": 14}, "layer_id": "places", "cache_size_mb": 0},
        "format": {"name": "pbf", "mimetype": MVT},
    }
    assert MartinTilesConfig.create_from_provider_def(
        provider_def
    ) == MartinTilesConfig.create_from_parts(
        "s3://bucket/places.parquet",
        {"zoom": {"min": 0, "max": 14}, "layer_id": "places", "cache_size_mb": 0},
        {"key_id": "k", "secret": "s"},
    )
