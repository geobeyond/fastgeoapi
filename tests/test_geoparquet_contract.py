"""Fuzz the OpenAPI document of a GeoParquet collection.

The collection has a ``time_field`` and no temporal extent. pygeoapi then
advertises ``datetime`` but passes every value to the provider without
checking it first.
"""

import pytest
import schemathesis
from hypothesis import Phase, settings

REQUEST_TIMEOUT = 30


def _write_dataset(root) -> str:
    from fastgeoapi.provider.duckdb_ import connect

    con = connect(str(root))
    con.execute(
        f"""
        COPY (
            SELECT 1 AS id, 'alpha' AS name, 'it' AS country,
                TIMESTAMPTZ '2022-06-01 10:00:00+00' AS observed,
                ST_Point(12.5, 41.9) AS geom
            UNION ALL SELECT 2, 'beta', 'fr',
                TIMESTAMPTZ '2023-03-15 08:30:00+00', ST_Point(2.3, 48.9)
        ) TO '{root}/ds' (FORMAT parquet, PARTITION_BY (country), OVERWRITE_OR_IGNORE)
        """
    )
    return f"{root}/ds"


@pytest.fixture(scope="module")
def geoparquet_schema(tmp_path_factory):
    """Load the OpenAPI document of an app serving one GeoParquet collection."""
    from fastgeoapi.pygeoapi.factory import build_openapi, build_pygeoapi_subapp
    from tests.test_geoparquet_e2e import _config

    config = _config(_write_dataset(tmp_path_factory.mktemp("contract")))
    config["resources"]["places"]["providers"][0]["time_field"] = "observed"
    subapp = build_pygeoapi_subapp(config, build_openapi(config))
    return schemathesis.openapi.from_asgi("/openapi?f=json", app=subapp)


schema = (
    schemathesis.pytest.from_fixture("geoparquet_schema")
    .include(path_regex=r"^/collections/places")
    .exclude(method="POST", path_regex=r".*/items$")
    .exclude(method="OPTIONS")
)


@schema.parametrize()
@settings(max_examples=50, deadline=None, phases=[Phase.generate])
def test_no_request_to_the_collection_fails_on_the_server(case):
    case.call_and_validate(
        checks=(schemathesis.checks.not_a_server_error,),
        timeout=REQUEST_TIMEOUT,
    )
