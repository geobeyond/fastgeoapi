"""What every native EDR provider answers over the grid of ``tests.zarr_fixtures``.

The grid has four rows and five columns of 0.1 degrees from 10 E, 40.4 N,
and three daily steps from 2026-01-01.
"""

import json

import numpy as np
import pytest
import zarr
from pygeoapi import plugin
from shapely import wkt

from fastgeoapi.interfaces.providers import DataTooLarge, NoDataFound, RetrievedData
from tests.zarr_fixtures import (
    compute_packed_value,
    compute_value,
    find_cell_centre,
    write_grid,
)

POSITION = "/collections/under_test/position"
AREA = "/collections/under_test/area"
CRS84 = "http://www.opengis.net/def/crs/OGC/1.3/CRS84"
STEPS = ["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z"]
# Inside the cell of row 2 and column 2, away from its centre.
POINT = "POINT(10.27 40.13)"
# The cell centres strictly below the line from (10, 40.32) to (10.32, 40)
# are inside: one in row 1, two in row 2, three in row 3.
TRIANGLE = "POLYGON((10 40, 10.32 40, 10 40.32, 10 40))"
INSIDE = {(1, 0), (2, 0), (2, 1), (3, 0), (3, 1), (3, 2)}


def _series(row: int, column: int, steps=range(3)) -> list[float]:
    return [compute_value(t, row, column) for t in steps]


def _coverage(response) -> dict:
    assert response.status_code == 200, response.text[:300]
    return response.json()


def _chunk_reads(counting) -> list[str]:
    return [key for key in counting.reads if key.startswith("t2m/c/")]


def _rewrite_root_metadata(grid) -> None:
    _rewrite_metadata(grid / "zarr.json")


def _rewrite_metadata(metadata) -> None:
    document = json.loads(metadata.read_text())
    document["attributes"]["history"] = "rewritten while the data was read"
    metadata.write_text(json.dumps(document))


def test_a_point_returns_its_nearest_cell_series(contract):
    coverage = _coverage(contract.client.get(POSITION, params={"coords": POINT}))

    assert coverage["ranges"]["t2m"]["values"] == _series(2, 2)
    x, y = find_cell_centre(2, 2)
    assert coverage["domain"]["axes"]["x"]["values"] == [pytest.approx(x)]
    assert coverage["domain"]["axes"]["y"]["values"] == [pytest.approx(y)]
    assert coverage["domain"]["axes"]["t"]["values"] == STEPS


def test_a_group_declared_in_crs84_answers_a_point_as_in_epsg_4326(contract):
    metadata = contract.grid / "zarr.json"
    document = json.loads(metadata.read_text())
    document["attributes"]["proj:code"] = "OGC:CRS84"
    metadata.write_text(json.dumps(document))

    coverage = _coverage(contract.client.get(POSITION, params={"coords": POINT}))

    assert coverage["ranges"]["t2m"]["values"] == _series(2, 2)
    x, y = find_cell_centre(2, 2)
    assert coverage["domain"]["axes"]["x"]["values"] == [pytest.approx(x)]
    assert coverage["domain"]["axes"]["y"]["values"] == [pytest.approx(y)]


def test_a_multipoint_returns_one_series_per_point(contract):
    response = contract.client.get(
        POSITION, params={"coords": "MULTIPOINT((10.07 40.38),(10.41 40.02))"}
    )

    collection = _coverage(response)
    assert collection["type"] == "CoverageCollection"
    assert [c["ranges"]["t2m"]["values"] for c in collection["coverages"]] == [
        _series(0, 0),
        _series(3, 4),
    ]
    assert {c["domain"]["domainType"] for c in collection["coverages"]} == {"PointSeries"}


def test_an_area_returns_the_cells_whose_centre_is_inside(contract):
    coverage = _coverage(contract.client.get(AREA, params={"coords": TRIANGLE}))

    assert coverage["domain"]["domainType"] == "Grid"
    axes = coverage["domain"]["axes"]
    assert axes["x"]["values"] == pytest.approx([find_cell_centre(0, c)[0] for c in range(3)])
    assert axes["y"]["values"] == pytest.approx([find_cell_centre(r, 0)[1] for r in (1, 2, 3)])
    expected = [
        compute_value(t, row, column) if (row, column) in INSIDE else None
        for t in range(3)
        for row in (1, 2, 3)
        for column in range(3)
    ]
    assert coverage["ranges"]["t2m"]["values"] == expected
    assert coverage["ranges"]["t2m"]["shape"] == [3, 3, 3]


def test_an_area_edge_on_a_stored_coordinate_keeps_the_counted_cells(contract):
    # With arange, a stored coordinate may be an ulp off the centre the
    # transform computes. Here the stored x of column 2 is just west of it.
    metadata = contract.grid / "zarr.json"
    document = json.loads(metadata.read_text())
    document["attributes"].pop("spatial:transform")
    metadata.write_text(json.dumps(document))
    x = zarr.open_array(contract.grid / "x", mode="r+")
    east = find_cell_centre(0, 2)[0] - 1e-9
    x[2] = east
    _, y = find_cell_centre(2, 0)
    south, north = y - 0.04, y + 0.04
    box = f"POLYGON((10 {south}, {east} {south}, {east} {north}, 10 {north}, 10 {south}))"

    response = contract.client.get(AREA, params={"coords": box})

    assert response.status_code == 200
    axes = _coverage(response)["domain"]["axes"]
    assert axes["x"]["values"] == pytest.approx([find_cell_centre(0, c)[0] for c in range(2)])


@pytest.mark.parametrize(
    ("datetime_", "steps"),
    [
        ("2026-01-02T00:00:00Z", [1]),
        ("2026-01-02/2026-01-03", [1, 2]),
        ("2026-01-02T00:00:00Z/..", [1, 2]),
        ("../2026-01-01T00:00:00Z", [0]),
    ],
)
def test_datetime_selects_the_time_steps(contract, datetime_, steps):
    response = contract.client.get(POSITION, params={"coords": POINT, "datetime": datetime_})

    coverage = _coverage(response)
    assert coverage["ranges"]["t2m"]["values"] == _series(2, 2, steps)
    assert coverage["domain"]["axes"]["t"]["values"] == [STEPS[i] for i in steps]


def test_parameter_names_select_the_ranges(contract):
    group = zarr.open_group(str(contract.grid), mode="r+")
    t2m = group["t2m"]
    d2m = group.create_array(
        "d2m",
        shape=t2m.shape,
        chunks=t2m.chunks,
        dtype="float32",
        dimension_names=["t", "y", "x"],
    )
    d2m[...] = np.asarray(t2m[...]) - 5.0
    dew = {"label": "Dew point", "unit": "K"}
    temperature = contract.build_definition()["options"]["parameters"]["t2m"]
    client = contract.open_client(
        contract.build_definition(parameters={"t2m": temperature, "d2m": dew})
    )

    both = _coverage(client.get(POSITION, params={"coords": POINT}))
    dew_only = _coverage(client.get(POSITION, params={"coords": POINT, "parameter-name": "d2m"}))

    assert set(both["ranges"]) == {"t2m", "d2m"}
    assert set(both["parameters"]) == {"t2m", "d2m"}
    assert set(dew_only["ranges"]) == {"d2m"}
    assert set(dew_only["parameters"]) == {"d2m"}
    assert dew_only["ranges"]["d2m"]["values"] == [v - 5.0 for v in _series(2, 2)]


@pytest.mark.parametrize(
    "params",
    [
        {"coords": POINT, "datetime": "2026-01-01T12:00:00Z"},
        {"coords": "POINT(0 0)"},
    ],
)
def test_a_position_that_matches_no_value_is_answered_204(contract, params):
    response = contract.client.get(POSITION, params=params)

    assert response.status_code == 204


def test_a_query_that_matches_no_value_is_answered_204(contract):
    # Inside the north-west corner of a cell, away from every cell centre.
    small = "POLYGON((10.01 40.01, 10.02 40.01, 10.02 40.02, 10.01 40.02, 10.01 40.01))"

    response = contract.client.get(AREA, params={"coords": small})

    assert response.status_code == 204
    assert isinstance(contract.retrieve(contract.build_query("area", small)), NoDataFound)


def test_a_query_over_the_limit_reads_no_chunk(contract):
    contract.open_client(contract.build_definition(max_values=2))
    counting = contract.count_reads()

    response = contract.client.get(POSITION, params={"coords": POINT})
    retrieved = contract.retrieve(contract.build_query("position", POINT, max_values=2))

    assert response.status_code == 413
    assert retrieved == DataTooLarge(values=3, limit=2)
    assert _chunk_reads(counting) == []


def test_a_point_at_one_instant_reads_one_chunk(contract):
    counting = contract.count_reads()

    response = contract.client.get(
        POSITION, params={"coords": POINT, "datetime": "2026-01-02T00:00:00Z"}
    )

    assert response.status_code == 200
    assert _chunk_reads(counting) == ["t2m/c/1/0/0"]


def test_points_in_one_cell_read_each_chunk_once(contract):
    counting = contract.count_reads()

    response = contract.client.get(
        POSITION, params={"coords": "MULTIPOINT((10.21 40.11),(10.27 40.13),(10.29 40.19))"}
    )

    collection = _coverage(response)
    assert [c["ranges"]["t2m"]["values"] for c in collection["coverages"]] == [_series(2, 2)] * 3
    assert sorted(_chunk_reads(counting)) == [f"t2m/c/{t}/0/0" for t in range(3)]


def test_the_reads_in_flight_stay_within_the_limit(contract):
    contract.open_client(contract.build_definition(max_concurrent_reads=2))
    counting = contract.count_reads()

    response = contract.client.get(POSITION, params={"coords": POINT})

    assert response.status_code == 200
    assert len(_chunk_reads(counting)) == 3
    assert counting.most_in_flight == 2


def test_the_area_limit_counts_the_cells_of_the_bounding_box(contract):
    retrieved = contract.retrieve(contract.build_query("area", TRIANGLE, max_values=26))

    # Nine cells of the bounding box, three steps, one parameter.
    assert retrieved == DataTooLarge(values=27, limit=26)


def test_the_version_follows_the_metadata_of_the_group_and_its_parameters(contract):
    query = contract.build_query("position", POINT)
    # The first query learns the coordinate arrays the version covers.
    contract.retrieve(query)

    retrieved = contract.retrieve(query)
    response = contract.client.get(POSITION, params={"coords": POINT})

    assert isinstance(retrieved, RetrievedData)
    assert retrieved.version is not None
    assert contract.get_version(query) == retrieved.version
    assert "etag" in response.headers
    # An append without consolidated metadata rewrites only the array's zarr.json.
    _rewrite_metadata(contract.grid / "t2m" / "zarr.json")
    after_append = contract.get_version(query)
    assert after_append != retrieved.version
    _rewrite_root_metadata(contract.grid)
    assert contract.get_version(query) != after_append


def test_data_changed_during_the_read_drop_the_version(contract):
    query = contract.build_query("position", POINT)

    def rewrite_on_the_first_chunk(key: str) -> None:
        if key.startswith("t2m/c/") and len(_chunk_reads(counting)) == 1:
            _rewrite_root_metadata(contract.grid)

    counting = contract.count_reads(rewrite_on_the_first_chunk)
    retrieved = contract.retrieve(query)

    assert isinstance(retrieved, RetrievedData)
    assert _chunk_reads(counting)
    assert retrieved.version is None


def test_the_coverage_is_coveragejson(contract):
    point = _coverage(contract.client.get(POSITION, params={"coords": POINT}))
    area = _coverage(contract.client.get(AREA, params={"coords": TRIANGLE}))

    for coverage, domain_type, axis_names, shape in (
        (point, "PointSeries", ["t"], [3]),
        (area, "Grid", ["t", "y", "x"], [3, 3, 3]),
    ):
        assert coverage["type"] == "Coverage"
        domain = coverage["domain"]
        assert domain["type"] == "Domain"
        assert domain["domainType"] == domain_type
        assert set(domain["axes"]) == {"x", "y", "t"}
        systems = {tuple(r["coordinates"]): r["system"] for r in domain["referencing"]}
        assert systems["x", "y"] == {"type": "GeographicCRS", "id": CRS84}
        assert systems["t",] == {"type": "TemporalRS", "calendar": "Gregorian"}
        parameter = coverage["parameters"]["t2m"]
        assert parameter["type"] == "Parameter"
        assert parameter["observedProperty"]["label"] == {"en": "Temperature"}
        assert parameter["unit"]["symbol"] == "K"
        values = coverage["ranges"]["t2m"]
        assert values["type"] == "NdArray"
        assert values["dataType"] == "float"
        assert values["axisNames"] == axis_names
        assert values["shape"] == shape
        assert len(values["values"]) == int(np.prod(shape))


def test_pygeoapi_can_load_it_and_query_position(contract):
    provider = plugin.load_plugin("provider", contract.definition)
    native = contract.retrieve(contract.build_query("position", POINT, parameter_names=("t2m",)))

    served = provider.query(
        query_type="position",
        wkt=wkt.loads(POINT),
        datetime_=None,
        select_properties=["t2m"],
        format_="json",
    )

    assert served == json.loads(native.content)
    assert set(provider.get_parameters()) == {"t2m"}


def test_the_observed_property_is_the_same_in_the_collection_and_the_coverage(contract):
    described = contract.client.get("/collections/under_test", params={"f": "json"})
    coverage = _coverage(contract.client.get(POSITION, params={"coords": POINT}))

    assert described.status_code == 200
    published = described.json()["parameter_names"]["t2m"]["observedProperty"]["id"]
    assert published == coverage["parameters"]["t2m"]["observedProperty"]["id"]
    assert published.startswith("http")


def test_packed_values_are_unpacked_and_the_fill_value_is_null(contract):
    contract.grid = write_grid(contract.folder / "packed.zarr", packed=True)
    packed = {"label": "Packed temperature", "unit": "K"}
    client = contract.open_client(contract.build_definition(parameters={"t2m_packed": packed}))

    point = _coverage(client.get(POSITION, params={"coords": POINT}))
    area = _coverage(client.get(AREA, params={"coords": TRIANGLE}))

    assert point["ranges"]["t2m_packed"]["values"] == [
        compute_packed_value(t, 2, 2) for t in range(3)
    ]
    assert point["ranges"]["t2m_packed"]["values"][1] is None
    assert area["ranges"]["t2m_packed"]["values"] == [
        compute_packed_value(t, row, column) if (row, column) in INSIDE else None
        for t in range(3)
        for row in (1, 2, 3)
        for column in range(3)
    ]


def test_scattered_points_read_only_the_chunks_of_their_cells(contract):
    contract.grid = write_grid(contract.folder / "cells.zarr", cell_chunks=(1, 1))
    contract.open_client(contract.build_definition())
    counting = contract.count_reads()

    # The cells of row 0 and column 0, and of row 3 and column 4.
    response = contract.client.get(
        POSITION, params={"coords": "MULTIPOINT((10.07 40.38),(10.41 40.02))"}
    )

    collection = _coverage(response)
    assert [c["ranges"]["t2m"]["values"] for c in collection["coverages"]] == [
        _series(0, 0),
        _series(3, 4),
    ]
    assert sorted(_chunk_reads(counting)) == sorted(
        f"t2m/c/{t}/{row}/{column}" for t in range(3) for row, column in ((0, 0), (3, 4))
    )
