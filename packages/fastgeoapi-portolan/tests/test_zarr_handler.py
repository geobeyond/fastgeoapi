"""From a collection with a Zarr asset to a native EDR provider."""

from __future__ import annotations

import pytest

from fastgeoapi_portolan.catalog.testing import PORTOLAN
from fastgeoapi_portolan.handlers import IngestOptions, ProviderMatch, Refusal
from fastgeoapi_portolan.reader import Catalog, Collection
from fastgeoapi_portolan.resources import build
from fastgeoapi_portolan.zarr import PROVIDER, zarr_provider

ZARR = "application/vnd.zarr; version=3"
HREF = "https://data.example.org/zarr/era5land_temperature_monthly"
T2M = {
    "type": "data",
    "description": "2 metre temperature",
    "dimensions": ["t", "y", "x"],
    "unit": "degC",
    "cf:standard_name": "air_temperature",
}
DIMENSIONS = {
    "t": {"type": "temporal"},
    "x": {"type": "spatial", "axis": "x", "reference_system": 4326},
    "y": {"type": "spatial", "axis": "y", "reference_system": 4326},
}


def _document(**fields):
    document = {
        "type": "Collection",
        "id": "era5land",
        "title": "ERA5-Land",
        "description": "Monthly temperature.",
        "license": "CC-BY-4.0",
        "extent": {"spatial": {"bbox": [[80.0, 26.0, 88.0, 31.0]]}},
        "proj:code": "EPSG:4326",
        "cube:dimensions": DIMENSIONS,
        "cube:variables": {"t2m": T2M},
        "links": [],
        "assets": {
            "zarr": {"href": HREF, "type": ZARR, "roles": ["data"]},
            "icechunk": {
                "href": f"{HREF.replace('/zarr/', '/icechunk/')}",
                "type": "application/octet-stream",
                "roles": ["data"],
            },
        },
    }
    document.update(fields)
    return document


def _collection(document=None):
    document = document or _document()
    return Collection(
        document["id"], "https://data.example.org/c/collection.json", document, (), PORTOLAN
    )


@pytest.mark.asyncio
async def test_a_zarr_asset_becomes_a_native_edr_provider():
    provided = await zarr_provider(_collection(), IngestOptions())

    assert isinstance(provided, ProviderMatch)
    assert provided.provider["type"] == "edr"
    assert provided.provider["name"] == PROVIDER == "fastgeoapi.provider.geozarr.GeoZarrEdrProvider"
    assert provided.provider["data"] == HREF
    assert provided.provider["options"]["parameters"]["t2m"] == {
        "label": "2 metre temperature",
        "unit": "degC",
        "standard_name": "air_temperature",
    }
    assert "data: Zarr asset zarr" in provided.choices[0]


@pytest.mark.asyncio
async def test_the_label_falls_back_to_the_variable_name():
    variables = {"t2m": {k: v for k, v in T2M.items() if k != "description"}}

    provided = await zarr_provider(
        _collection(_document(**{"cube:variables": variables})), IngestOptions()
    )

    assert provided.provider["options"]["parameters"]["t2m"]["label"] == "t2m"


@pytest.mark.asyncio
async def test_only_data_variables_become_parameters():
    variables = {"t2m": T2M, "lat": {"type": "auxiliary", "unit": "deg"}}

    provided = await zarr_provider(
        _collection(_document(**{"cube:variables": variables})), IngestOptions()
    )

    assert list(provided.provider["options"]["parameters"]) == ["t2m"]


@pytest.mark.asyncio
async def test_a_variable_off_the_time_and_space_axes_is_skipped():
    mask = {"type": "data", "description": "Land mask", "dimensions": ["y", "x"]}
    document = _document(**{"cube:variables": {"t2m": T2M, "land_mask": mask}})

    provided = await zarr_provider(_collection(document), IngestOptions())

    assert isinstance(provided, ProviderMatch)
    assert list(provided.provider["options"]["parameters"]) == ["t2m"]
    assert "parameters: land_mask skipped, not on the time, y and x axes" in provided.choices


def _skip_choice(names: str) -> str:
    return f"parameters: {names} skipped, not on the time, y and x axes"


@pytest.mark.parametrize("dimensions", [["y", "x", "t"], ["t", "x", "y"]])
@pytest.mark.asyncio
async def test_a_variable_with_its_axes_out_of_order_is_skipped(dimensions):
    swapped = {**T2M, "dimensions": dimensions}
    document = _document(**{"cube:variables": {"swapped": swapped, "t2m": T2M}})

    provided = await zarr_provider(_collection(document), IngestOptions())

    assert isinstance(provided, ProviderMatch)
    assert list(provided.provider["options"]["parameters"]) == ["t2m"]
    assert _skip_choice("swapped") in provided.choices


@pytest.mark.asyncio
async def test_a_variable_on_other_axes_than_the_first_is_skipped():
    dimensions = {**DIMENSIONS, "lat": {"type": "spatial", "axis": "y"}}
    other = {**T2M, "dimensions": ["t", "lat", "x"]}
    document = _document(
        **{"cube:dimensions": dimensions, "cube:variables": {"t2m": T2M, "other": other}}
    )

    provided = await zarr_provider(_collection(document), IngestOptions())

    assert list(provided.provider["options"]["parameters"]) == ["t2m"]
    assert _skip_choice("other") in provided.choices


@pytest.mark.asyncio
async def test_a_variable_on_a_bands_axis_is_skipped():
    dimensions = {**DIMENSIONS, "band": {"type": "bands", "values": ["red"]}}
    banded = {**T2M, "dimensions": ["band", "y", "x"]}
    document = _document(
        **{"cube:dimensions": dimensions, "cube:variables": {"banded": banded, "t2m": T2M}}
    )

    provided = await zarr_provider(_collection(document), IngestOptions())

    assert list(provided.provider["options"]["parameters"]) == ["t2m"]
    assert _skip_choice("banded") in provided.choices


@pytest.mark.asyncio
async def test_a_collection_with_only_2d_variables_is_refused():
    mask = {"type": "data", "unit": "1", "dimensions": ["y", "x"]}
    document = _document(**{"cube:variables": {"land_mask": mask}})

    refused = await zarr_provider(_collection(document), IngestOptions())

    assert isinstance(refused, Refusal)
    assert "no variable of type data on time, y and x" in refused.reason


@pytest.mark.asyncio
async def test_a_variable_without_a_unit_is_refused_by_name():
    variables = {"t2m": {k: v for k, v in T2M.items() if k != "unit"}}

    refused = await zarr_provider(
        _collection(_document(**{"cube:variables": variables})), IngestOptions()
    )

    assert isinstance(refused, Refusal)
    assert "t2m" in refused.reason
    assert "unit" in refused.reason


@pytest.mark.asyncio
async def test_a_collection_without_data_variables_is_refused():
    refused = await zarr_provider(_collection(_document(**{"cube:variables": {}})), IngestOptions())

    assert isinstance(refused, Refusal)
    assert "cube:variables" in refused.reason


@pytest.mark.asyncio
async def test_the_icechunk_asset_is_left_aside_and_said_so():
    provided = await zarr_provider(_collection(), IngestOptions())

    assert any("Icechunk" in choice for choice in provided.choices)


@pytest.mark.asyncio
async def test_a_collection_without_icechunk_says_nothing_of_it():
    document = _document()
    del document["assets"]["icechunk"]

    provided = await zarr_provider(_collection(document), IngestOptions())

    assert not any("Icechunk" in choice for choice in provided.choices)


@pytest.mark.asyncio
async def test_a_multiscales_zarr_is_refused():
    document = _document()
    document["assets"]["zarr"]["type"] = "application/vnd.zarr; version=3; profile=multiscales"

    refused = await zarr_provider(_collection(document), IngestOptions())

    assert isinstance(refused, Refusal)
    assert "multiscales" in refused.reason
    assert "not served yet" in refused.reason


@pytest.mark.asyncio
async def test_a_zarr_version_other_than_3_is_refused_by_name():
    document = _document()
    document["assets"]["zarr"]["type"] = "application/vnd.zarr; version=2"

    refused = await zarr_provider(_collection(document), IngestOptions())

    assert isinstance(refused, Refusal)
    assert "version 2" in refused.reason


@pytest.mark.parametrize(
    "fields",
    [
        {"proj:code": "EPSG:3857"},
        {
            "proj:code": None,
            "cube:dimensions": {"x": {"type": "spatial", "reference_system": 3857}},
        },
        {"proj:code": None, "cube:dimensions": {"t": {"type": "temporal"}}},
    ],
)
@pytest.mark.asyncio
async def test_a_grid_that_is_not_geographic_is_refused(fields):
    document = {k: v for k, v in _document(**fields).items() if v is not None}

    refused = await zarr_provider(_collection(document), IngestOptions())

    assert isinstance(refused, Refusal)
    assert "only EPSG:4326 or CRS84 grids are served" in refused.reason


@pytest.mark.asyncio
async def test_the_dimensions_alone_may_name_epsg_4326():
    document = _document()
    del document["proj:code"]

    provided = await zarr_provider(_collection(document), IngestOptions())

    assert isinstance(provided, ProviderMatch)


@pytest.mark.asyncio
async def test_the_proj_code_of_the_asset_is_read_too():
    document = _document()
    del document["proj:code"]
    document["cube:dimensions"] = {"t": {"type": "temporal"}}
    document["assets"]["zarr"]["proj:code"] = "EPSG:4326"

    provided = await zarr_provider(_collection(document), IngestOptions())

    assert isinstance(provided, ProviderMatch)


@pytest.mark.asyncio
async def test_spatial_dimensions_without_a_reference_system_are_epsg_4326():
    document = _document()
    del document["proj:code"]
    document["cube:dimensions"] = {
        name: {k: v for k, v in dimension.items() if k != "reference_system"}
        for name, dimension in DIMENSIONS.items()
    }

    provided = await zarr_provider(_collection(document), IngestOptions())

    assert isinstance(provided, ProviderMatch)


@pytest.mark.parametrize("code", ["OGC:CRS84", "ogc:crs84"])
@pytest.mark.asyncio
async def test_a_grid_in_crs84_is_served_as_the_provider_reads_it(code):
    provided = await zarr_provider(_collection(_document(**{"proj:code": code})), IngestOptions())

    assert isinstance(provided, ProviderMatch)


@pytest.mark.asyncio
async def test_an_s3_href_takes_its_options_from_the_https_alternate():
    document = _document()
    document["assets"]["zarr"]["href"] = "s3://data-bucket/zarr/era5land"
    document["assets"]["zarr"]["alternate"] = {
        "https": {"href": "https://data-bucket.s3.eu-west-1.amazonaws.com/zarr/era5land"}
    }

    provided = await zarr_provider(_collection(document), IngestOptions())

    assert provided.provider["data"] == "s3://data-bucket/zarr/era5land"
    assert provided.provider["store_options"] == {"region": "eu-west-1", "skip_signature": True}
    assert "data: s3 options from the https alternate" in provided.choices


@pytest.mark.asyncio
async def test_store_options_come_from_the_catalog():
    href = "https://data-bucket.s3.eu-west-1.amazonaws.com/zarr/era5land"
    document = _document()
    document["assets"]["zarr"]["href"] = href

    provided = await zarr_provider(_collection(document), IngestOptions())

    assert provided.provider["data"] == "s3://data-bucket/zarr/era5land"
    assert provided.provider["store_options"] == {"region": "eu-west-1", "skip_signature": True}


@pytest.mark.asyncio
async def test_store_options_given_by_the_user_win():
    href = "https://data-bucket.s3.eu-west-1.amazonaws.com/zarr/era5land"
    document = _document()
    document["assets"]["zarr"]["href"] = href

    provided = await zarr_provider(
        _collection(document), IngestOptions(store_options={"region": "eu-central-1"})
    )

    assert provided.provider["store_options"] == {"region": "eu-central-1", "skip_signature": True}


@pytest.mark.asyncio
async def test_a_plain_https_zarr_has_no_store_options():
    provided = await zarr_provider(_collection(), IngestOptions())

    assert "store_options" not in provided.provider


@pytest.mark.asyncio
async def test_a_collection_without_zarr_is_not_this_handlers():
    document = _document()
    document["assets"] = {
        "data": {"href": "./a.parquet", "type": "application/vnd.apache.parquet", "roles": ["data"]}
    }

    assert await zarr_provider(_collection(document), IngestOptions()) is None


@pytest.mark.asyncio
async def test_a_mixed_catalog_ingests_zarr_and_skips_multiscales(tmp_path):
    parquet = _document(
        id="roads",
        title="Roads",
        description="The roads.",
        assets={
            "data": {
                "href": "./roads.parquet",
                "type": "application/vnd.apache.parquet",
                "roles": ["data"],
            }
        },
    )
    parquet["table:columns"] = [{"name": "id"}, {"name": "geometry"}]
    multiscales = _document(id="worldpop", title="WorldPop", description="Population.")
    multiscales["assets"] = {
        "zarr": {
            "href": "https://data.example.org/zarr/worldpop",
            "type": "application/vnd.zarr; version=3; profile=multiscales",
            "roles": ["data"],
        }
    }
    base = tmp_path.resolve()
    collections = tuple(
        Collection(d["id"], str(base / d["id"] / "collection.json"), d, (), PORTOLAN)
        for d in (parquet, _document(), multiscales)
    )
    catalog = Catalog(
        root=str(base / "catalog.json"),
        portolan_schema=PORTOLAN,
        collections=collections,
        nonconforming=(),
        skipped=(),
        warnings=(),
        validated=True,
    )

    built, skipped = await build(catalog, IngestOptions())

    assert sorted(resource.id for resource in built) == ["era5land", "roads"]
    assert [entry.collection for entry in skipped] == ["worldpop"]
    assert "multiscales" in skipped[0].reason
