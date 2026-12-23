"""What a native EDR collection publishes in its description and in the OpenAPI."""

import pyproj
import pytest
from starlette.testclient import TestClient

from fastgeoapi.config.app import ProdConfig
from fastgeoapi.pygeoapi.factory import build_openapi, build_pygeoapi_subapp
from tests.edr_fixtures import CRS84, edr_provider
from tests.test_tiles_async_route import _collection, _config

POSITION = "/collections/era5/position"
AREA = "/collections/era5/area"
CUBE = "/collections/era5/cube"
WKT = pyproj.CRS.from_user_input(CRS84).to_wkt()


def _build(definition: dict, settings=None) -> tuple[TestClient, dict]:
    config = _config({"era5": _collection("ERA5", [definition])})
    document = build_openapi(config, settings=settings)
    app = build_pygeoapi_subapp(config, document, settings=settings)
    return TestClient(app, raise_server_exceptions=False), document


@pytest.fixture(scope="module")
def built():
    return _build(edr_provider(standard_name="air_temperature"))


@pytest.fixture(scope="module")
def collection(built):
    response = built[0].get("/collections/era5", params={"f": "json"})
    assert response.status_code == 200
    return response.json()


@pytest.fixture(scope="module")
def document(built):
    return built[1]


def _parameters(document: dict, path: str) -> dict[str, dict]:
    return {p["name"]: p for p in document["paths"][path]["get"]["parameters"] if "name" in p}


def test_data_queries_list_only_the_offered_types(collection):
    queries = collection["data_queries"]

    assert sorted(queries) == ["area", "position"]
    for name, query in queries.items():
        link = query["link"]
        assert link["href"].endswith(f"/collections/era5/{name}")
        assert link["rel"] == "data"
        assert link["variables"] == {
            "query_type": name,
            "output_formats": ["CoverageJSON"],
            "default_output_format": "CoverageJSON",
            "crs_details": [{"crs": CRS84, "wkt": WKT}],
        }


def test_parameter_names_come_from_the_capabilities(collection):
    entry = collection["parameter_names"]["t2m"]

    assert entry["type"] == "Parameter"
    assert entry["id"] == "t2m"
    assert entry["observedProperty"]["id"] == (
        "http://vocab.nerc.ac.uk/standard_name/air_temperature/"
    )
    assert entry["observedProperty"]["label"] == {"en": "Temperature"}
    assert entry["unit"]["symbol"]["value"] == "K"


def test_a_parameter_without_a_standard_name_has_no_observed_property_id():
    client, _ = _build(edr_provider())
    entry = client.get("/collections/era5", params={"f": "json"}).json()["parameter_names"]["t2m"]

    assert "id" not in entry["observedProperty"]


def test_the_collection_lists_its_output_formats(collection):
    assert collection["output_formats"] == ["CoverageJSON"]


def test_the_collection_crs_follows_edr(collection):
    assert collection["crs"] == [{"name": CRS84, "wkt": WKT}]


def test_the_openapi_publishes_only_the_offered_query_paths(document):
    assert POSITION in document["paths"]
    assert AREA in document["paths"]
    assert CUBE not in document["paths"]


@pytest.mark.parametrize("path", [POSITION, AREA])
def test_coords_is_required_and_parameter_name_is_an_enum(document, path):
    parameters = _parameters(document, path)

    assert parameters["coords"]["required"] is True
    assert parameters["coords"]["in"] == "query"
    assert parameters["parameter-name"]["schema"]["items"]["enum"] == ["t2m"]


@pytest.mark.parametrize("path", [POSITION, AREA])
def test_crs_and_f_are_enums_with_their_defaults(document, path):
    parameters = _parameters(document, path)

    assert parameters["crs"]["schema"]["enum"] == [CRS84]
    assert parameters["crs"]["schema"]["default"] == CRS84
    assert parameters["f"]["schema"]["enum"] == ["CoverageJSON"]
    assert parameters["f"]["schema"]["default"] == "CoverageJSON"


@pytest.mark.parametrize("path", [POSITION, AREA])
def test_the_answer_keeps_the_coveragejson_schema(document, path):
    content = document["paths"][path]["get"]["responses"]["200"]["content"]

    assert list(content) == ["application/vnd.cov+json"]
    assert content["application/vnd.cov+json"]["schema"]["$ref"].endswith(
        "/schemas/coverageJSON.yaml"
    )


@pytest.mark.parametrize("path", [POSITION, AREA])
def test_z_is_not_published_without_a_vertical_axis(document, path):
    operation = document["paths"][path]["get"]
    refs = [p.get("$ref", "") for p in operation["parameters"]]

    assert "z" not in _parameters(document, path)
    assert not any(ref.endswith("/z.yaml") for ref in refs)


@pytest.mark.parametrize("path", [POSITION, AREA])
def test_resolution_is_not_published(document, path):
    operation = document["paths"][path]["get"]
    refs = [p.get("$ref", "") for p in operation["parameters"]]

    assert not {"resolution-x", "resolution-y"} & set(_parameters(document, path))
    assert not any("resolution" in ref for ref in refs)


@pytest.mark.parametrize("path", [POSITION, AREA])
def test_the_limit_is_in_the_description_of_each_query(path):
    settings = ProdConfig.model_construct(FASTGEOAPI_EDR_MAX_VALUES=5000)
    _, document = _build(edr_provider(max_values=1200), settings)
    other = _build(edr_provider(), settings)[1]

    assert "1200" in document["paths"][path]["get"]["description"]
    assert "5000" in other["paths"][path]["get"]["description"]


def test_a_non_native_edr_collection_keeps_pygeoapis_document():
    definition = {**edr_provider(), "name": "tests.edr_fixtures.ThreadedEdrProvider"}
    client, document = _build(definition)
    refs = [p.get("$ref", "") for p in document["paths"][POSITION]["get"]["parameters"]]
    published = client.get("/collections/era5", params={"f": "json"}).json()

    assert any(ref.endswith("/positionCoords.yaml") for ref in refs)
    assert any(ref.endswith("/z.yaml") for ref in refs)
    assert "output_formats" not in published
    assert published["crs"] != [{"name": CRS84, "wkt": WKT}]


def test_the_html_page_renders_without_the_json_objects(built):
    # pygeoapi's template reads the labels by language and lists the CRSs only
    # for features, so an EDR-only collection shows no CRS link.
    response = built[0].get("/collections/era5", params={"f": "html"})

    assert response.status_code == 200
    assert "{'name'" not in response.text
    assert "Data Queries" in response.text


def test_a_query_path_the_capabilities_do_not_offer_is_removed():
    _, document = _build(edr_provider(radius=True))

    assert "/collections/era5/radius" not in document["paths"]
    assert POSITION in document["paths"]
