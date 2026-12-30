"""GeoParquet provider on DuckDB, against DuckDB-generated fixtures.

Fixtures are written by DuckDB itself (it emits GeoParquet ``geo``
metadata), so the tests exercise the same reader path a cloud dataset
would take — LocalStore and bucket differ only in credentials.
"""

import re
from unittest.mock import patch

import pytest
from loguru import logger
from pygeoapi.provider.base import BaseProvider, ProviderItemNotFoundError

from fastgeoapi.interfaces import AsyncFeatureProvider
from fastgeoapi.provider import geoparquet as geoparquet_module
from fastgeoapi.provider import id_index as id_index_module
from fastgeoapi.provider.base import AsyncProviderMixin, async_view
from fastgeoapi.provider.duckdb_ import connect
from fastgeoapi.provider.geoparquet import GeoParquetProvider


@pytest.fixture(scope="module")
def dataset(tmp_path_factory) -> str:
    root = tmp_path_factory.mktemp("geoparquet")
    con = connect(str(root))
    con.execute(
        f"""
        COPY (
            SELECT 1 AS id, 'alpha' AS name, 'it' AS country, 10 AS pop,
                   TIMESTAMP '2021-06-01 10:00:00' AS ts, ST_Point(12.5, 41.9) AS geom
            UNION ALL SELECT 2, 'beta', 'it', 20, TIMESTAMP '2022-06-01 10:00:00',
                   ST_Point(9.2, 45.5)
            UNION ALL SELECT 3, 'gamma', 'fr', 30, TIMESTAMP '2023-06-01 10:00:00',
                   ST_Point(2.3, 48.9)
        ) TO '{root}/ds' (FORMAT parquet, PARTITION_BY (country), OVERWRITE_OR_IGNORE)
        """
    )
    return f"{root}/ds"


@pytest.fixture
def provider(dataset) -> GeoParquetProvider:
    return GeoParquetProvider(
        {
            "name": "fastgeoapi.provider.geoparquet.GeoParquetProvider",
            "type": "feature",
            "data": dataset,
            "id_field": "id",
            "geometry_column": "geom",
            "time_field": "ts",
        }
    )


def test_fields_expose_the_queryable_columns(provider):
    fields = provider.get_fields()
    assert set(fields) == {"id", "name", "country", "pop", "ts"}  # geometry excluded
    assert fields["name"]["type"] == "string"
    assert fields["pop"]["type"] == "integer"
    assert fields["ts"]["type"] == "string"
    assert fields["ts"]["format"] == "date-time"


def test_geometry_column_is_not_a_queryable_field(provider):
    assert "geom" not in provider.get_fields()


def test_missing_id_field_is_rejected(dataset):
    from pygeoapi.provider.base import ProviderQueryError

    with pytest.raises(ProviderQueryError):
        GeoParquetProvider(
            {
                "name": "fastgeoapi.provider.geoparquet.GeoParquetProvider",
                "type": "feature",
                "data": dataset,
            }
        )


def test_unknown_geometry_column_is_rejected(dataset):
    from pygeoapi.provider.base import ProviderQueryError

    with pytest.raises(ProviderQueryError, match="nope"):
        GeoParquetProvider(
            {
                "name": "fastgeoapi.provider.geoparquet.GeoParquetProvider",
                "type": "feature",
                "data": dataset,
                "id_field": "id",
                "geometry_column": "nope",
            }
        )


def test_query_returns_a_feature_collection(provider):
    fc = provider.query()
    assert fc["type"] == "FeatureCollection"
    assert fc["numberReturned"] == 3
    assert sorted(f["id"] for f in fc["features"]) == [1, 2, 3]
    first = fc["features"][0]
    assert first["type"] == "Feature"
    assert first["geometry"]["type"] == "Point"
    assert "name" in first["properties"]
    assert "geom" not in first["properties"]  # geometry is not a property


def test_limit_and_offset(provider):
    page = provider.query(limit=2, sortby=[{"property": "id", "order": "+"}])
    assert [f["id"] for f in page["features"]] == [1, 2]
    nxt = provider.query(offset=2, limit=2, sortby=[{"property": "id", "order": "+"}])
    assert [f["id"] for f in nxt["features"]] == [3]


def test_sortby_descending(provider):
    fc = provider.query(sortby=[{"property": "id", "order": "-"}])
    assert [f["id"] for f in fc["features"]] == [3, 2, 1]


def test_select_properties_projects(provider):
    fc = provider.query(select_properties=["name"])
    assert set(fc["features"][0]["properties"]) == {"name"}


def test_skip_geometry(provider):
    fc = provider.query(skip_geometry=True)
    assert fc["features"][0]["geometry"] is None


def test_properties_filter_is_an_exact_match(provider):
    fc = provider.query(properties=[("country", "fr")])
    assert [f["id"] for f in fc["features"]] == [3]


def test_a_properties_filter_converts_the_value_to_the_column_type(provider):
    assert [f["id"] for f in provider.query(properties=[("pop", "20")])["features"]] == [2]
    fc = provider.query(properties=[("ts", "2023-06-01T10:00:00")])
    assert [f["id"] for f in fc["features"]] == [3]


@pytest.mark.parametrize(
    ("name", "value"),
    [("pop", "abc"), ("ts", "2024-01-01T12:99:00Z"), ("id", "1.5.2")],
)
def test_a_properties_filter_value_of_the_wrong_type_is_refused(provider, name, value):
    from pygeoapi.provider.base import ProviderInvalidQueryError

    with pytest.raises(ProviderInvalidQueryError, match=name):
        provider.query(properties=[(name, value)])


def test_hits_only_counts(provider):
    fc = provider.query(resulttype="hits")
    assert fc["numberMatched"] == 3
    assert fc["features"] == []


def test_unknown_select_property_is_refused(provider):
    from pygeoapi.provider.base import ProviderQueryError

    with pytest.raises(ProviderQueryError, match="nope"):
        provider.query(select_properties=["nope"])


def test_bbox_filter(provider):
    fc = provider.query(bbox=[11, 41, 14, 43])
    assert [f["id"] for f in fc["features"]] == [1]


def test_bbox_with_hits(provider):
    assert provider.query(bbox=[11, 41, 14, 43], resulttype="hits")["numberMatched"] == 1


def test_datetime_instant_and_interval(provider):
    assert [f["id"] for f in provider.query(datetime_="2022-06-01T10:00:00Z")["features"]] == [2]
    fc = provider.query(datetime_="2022-01-01T00:00:00Z/2024-01-01T00:00:00Z")
    assert sorted(f["id"] for f in fc["features"]) == [2, 3]


def test_open_ended_interval(provider):
    fc = provider.query(datetime_="2022-01-01T00:00:00Z/..")
    assert sorted(f["id"] for f in fc["features"]) == [2, 3]


def test_a_date_that_ends_an_interval_includes_its_day(provider):
    fc = provider.query(datetime_="2022-01-01/2022-06-01")
    assert [f["id"] for f in fc["features"]] == [2]


def test_an_offset_names_the_instant_in_utc(provider):
    fc = provider.query(datetime_="2022-06-01T12:00:00+02:00")
    assert [f["id"] for f in fc["features"]] == [2]


@pytest.mark.parametrize("value", ["../..", "1700000000", "9999-12-31T23:59:59-01:00"])
def test_a_datetime_outside_the_ogc_grammar_is_refused(provider, value):
    from pygeoapi.provider.base import ProviderInvalidQueryError

    with pytest.raises(ProviderInvalidQueryError):
        provider.query(datetime_=value)


@pytest.mark.parametrize(
    "hostile",
    [
        "2020-01-01' OR 1=1 --",
        "../2020-01-01'); DROP TABLE x; --",
        "2020-01-01/2021-01-01' OR '1'='1",
        "whenever",
    ],
)
def test_a_datetime_that_is_not_one_is_refused(provider, hostile):
    """The parameter is client input, and it reaches SQL as a literal.

    pygeoapi parses `datetime` only for a collection that declares
    `extents.temporal`; without that the string arrives here as it was
    typed. An apostrophe in it would end the literal and the rest would
    be read as logic — `'2020-01-01' OR 1=1 --` selects the whole
    collection.
    """
    from pygeoapi.provider.base import ProviderInvalidQueryError

    with pytest.raises(ProviderInvalidQueryError):
        provider.query(datetime_=hostile)


def test_a_malformed_datetime_is_refused_before_the_time_field_is_checked(dataset):
    from pygeoapi.provider.base import ProviderInvalidQueryError

    without_time = GeoParquetProvider(
        {
            "name": "fastgeoapi.provider.geoparquet.GeoParquetProvider",
            "type": "feature",
            "data": dataset,
            "id_field": "id",
            "geometry_column": "geom",
        }
    )
    with pytest.raises(ProviderInvalidQueryError):
        without_time.query(datetime_="whenever")


def test_without_a_time_field_a_datetime_matches_every_feature(dataset):
    without_time = GeoParquetProvider(
        {
            "name": "fastgeoapi.provider.geoparquet.GeoParquetProvider",
            "type": "feature",
            "data": dataset,
            "id_field": "id",
            "geometry_column": "geom",
        }
    )
    for value in ("2022-06-01T10:00:00Z", "2022-01-01/.."):
        assert without_time.query(datetime_=value)["numberMatched"] == 3


def test_cql2_scalar_filter(provider):
    from pygeofilter.parsers.cql2_text import parse

    fc = provider.query(filterq=parse("pop > 15 AND country = 'it'"))
    assert [f["id"] for f in fc["features"]] == [2]


def test_cql2_spatial_filter(provider):
    from pygeofilter.parsers.cql2_text import parse

    fc = provider.query(
        filterq=parse("S_INTERSECTS(geom, POLYGON((11 41, 14 41, 14 43, 11 43, 11 41)))")
    )
    assert [f["id"] for f in fc["features"]] == [1]


def test_cql2_on_an_unknown_property_matches_nothing(provider):
    from pygeofilter.parsers.cql2_text import parse

    result = provider.query(filterq=parse("nope = 1"))

    assert result["features"] == []
    assert result["numberMatched"] == 0


def test_a_filter_the_provider_cannot_serve_is_a_bad_request(provider):
    from pygeoapi.provider.base import ProviderInvalidQueryError
    from pygeofilter.parsers.cql2_text import parse

    with pytest.raises(ProviderInvalidQueryError, match="function foo"):
        provider.query(filterq=parse("FOO(country) = 'it'"))


def test_casei_filter(provider):
    from pygeofilter.parsers.cql2_text import parse

    fc = provider.query(filterq=parse("CASEI(country) = CASEI('IT') AND pop > 15"))
    assert [f["id"] for f in fc["features"]] == [2]


def test_filters_combine(provider):
    from pygeofilter.parsers.cql2_text import parse

    fc = provider.query(bbox=[8, 44, 11, 47], filterq=parse("pop > 15"))
    assert [f["id"] for f in fc["features"]] == [2]


def test_get_returns_a_single_feature(provider):
    feature = provider.get(2)
    assert feature["id"] == 2
    assert feature["properties"]["name"] == "beta"
    assert feature["geometry"]["type"] == "Point"


def test_get_accepts_a_string_identifier(provider):
    assert provider.get("2")["id"] == 2


def test_get_missing_identifier_raises_item_not_found(provider):
    from pygeoapi.provider.base import ProviderItemNotFoundError

    with pytest.raises(ProviderItemNotFoundError):
        provider.get(999)


def test_get_does_not_interpolate_the_identifier(provider):
    """The identifier is bound as a parameter, never spliced into SQL."""
    from pygeoapi.provider.base import ProviderItemNotFoundError

    with pytest.raises(ProviderItemNotFoundError):
        provider.get("1' OR '1'='1")


def test_get_compares_the_identifier_with_the_column_type(provider, monkeypatch):
    """A typed comparison reaches the scan as a constant.

    DuckDB can then skip row groups by their statistics, which it cannot do
    for a comparison as text. On a remote file it reads one row group instead
    of the whole column.
    """
    sent = []
    rows = provider._rows

    def recording(sql, parameters=None):
        sent.append((sql, parameters))
        return rows(sql, parameters)

    monkeypatch.setattr(provider, "_rows", recording)
    provider.get("2")

    ((sql, parameters),) = sent
    plan = provider._cursor().execute(f"EXPLAIN {sql}", parameters).fetchall()[0][1]
    assert re.search(r"\bid ?= ?2\b", plan), plan


def test_get_matches_the_identifier_as_written(provider):
    """``2.0`` converts to the integer 2, and still names no item."""
    from pygeoapi.provider.base import ProviderItemNotFoundError

    with pytest.raises(ProviderItemNotFoundError):
        provider.get("2.0")


def test_get_finds_a_text_identifier(tmp_path):
    con = connect(str(tmp_path))
    con.execute(
        f"""
        COPY (SELECT 'road-7' AS id, ST_Point(12.5, 41.9) AS geom)
        TO '{tmp_path}/roads.parquet' (FORMAT parquet)
        """
    )
    roads = GeoParquetProvider(
        {
            "name": "fastgeoapi.provider.geoparquet.GeoParquetProvider",
            "type": "feature",
            "data": f"{tmp_path}/roads.parquet",
            "id_field": "id",
            "geometry_column": "geom",
        }
    )

    assert roads.get("road-7")["id"] == "road-7"


def test_concurrent_queries_are_correct(tmp_path_factory):
    """pygeoapi calls providers from a threadpool, so query() must be
    safe under concurrency.

    A single DuckDB connection shared across threads loses results: one
    thread's execute() resets another's pending result and fetchone()
    returns None, so a fraction of the requests silently answer wrong.
    DuckDB's documented pattern is a cursor per operation.
    """
    from concurrent.futures import ThreadPoolExecutor

    root = tmp_path_factory.mktemp("concurrency")
    con = connect(str(root))
    con.execute(
        f"""
        COPY (
            SELECT i AS id, 'name-' || i AS name, ST_Point(i % 180, i % 90) AS geom
            FROM range(200000) tbl(i)
        ) TO '{root}/big.parquet' (FORMAT parquet)
        """
    )
    provider = GeoParquetProvider(
        {
            "name": "fastgeoapi.provider.geoparquet.GeoParquetProvider",
            "type": "feature",
            "data": f"{root}/big.parquet",
            "id_field": "id",
            "geometry_column": "geom",
        }
    )

    def hit(_):
        return provider.query(resulttype="hits")["numberMatched"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        counts = list(pool.map(hit, range(32)))

    assert counts == [200000] * 32, f"anomalies: {sorted(set(counts))}"


# --- Covering bbox pruning and the count option -----------------------------
#
# Measured on a 578 MB Overture file over S3: ST_Intersects on the geometry
# column took 64s because a spatial predicate cannot use parquet statistics,
# while the same filter expressed on the GeoParquet covering column took 19s
# — DuckDB prunes row groups. The covering test is only ever a superset, so
# the exact predicate stays.


@pytest.fixture(scope="module")
def covered_dataset(tmp_path_factory) -> str:
    """A dataset carrying a GeoParquet-style ``bbox`` covering column.

    The diagonal line is the interesting row: its bbox spans the whole
    square while the line itself misses a corner window, so a query that
    trusted the covering column alone would return it.
    """
    root = tmp_path_factory.mktemp("covered")
    con = connect(str(root))
    con.execute(
        f"""
        COPY (
            SELECT 1 AS id, 'point-in' AS name,
                   ST_Point(12.5, 41.9) AS geom,
                   {{'xmin': 12.5, 'xmax': 12.5, 'ymin': 41.9, 'ymax': 41.9}} AS bbox
            UNION ALL
            SELECT 2, 'point-out', ST_Point(2.3, 48.9),
                   {{'xmin': 2.3, 'xmax': 2.3, 'ymin': 48.9, 'ymax': 48.9}}
            UNION ALL
            SELECT 3, 'diagonal', ST_GeomFromText('LINESTRING(0 0, 10 10)'),
                   {{'xmin': 0.0, 'xmax': 10.0, 'ymin': 0.0, 'ymax': 10.0}}
        ) TO '{root}/ds.parquet' (FORMAT parquet)
        """
    )
    return f"{root}/ds.parquet"


@pytest.fixture
def covered_provider(covered_dataset) -> GeoParquetProvider:
    return GeoParquetProvider(
        {
            "name": "fastgeoapi.provider.geoparquet.GeoParquetProvider",
            "type": "feature",
            "data": covered_dataset,
            "id_field": "id",
            "geometry_column": "geom",
        }
    )


def test_covering_column_is_detected(covered_provider):
    assert covered_provider.covering_bbox_column == "bbox"


def test_covering_column_is_not_a_queryable_field(covered_provider):
    """It is metadata, not a property a client filters on."""
    assert "bbox" not in covered_provider.get_fields()


def test_bbox_clause_prunes_with_the_covering_column(covered_provider):
    clause = covered_provider._bbox_clause([11, 41, 14, 43])
    assert '"bbox".xmin' in clause  # cheap pre-filter, uses row-group stats
    assert "ST_Intersects" in clause  # exactness kept


def test_a_spatial_filter_prunes_with_the_covering_column(covered_provider):
    from pygeofilter.parsers.cql2_text import parse

    clauses = covered_provider._where_clauses(
        [], None, [], parse("S_INTERSECTS(geom, ENVELOPE(11 14 41 43))")
    )

    assert any('"bbox".xmin' in clause for clause in clauses)
    assert [
        f["id"]
        for f in covered_provider.query(filterq=parse("S_INTERSECTS(geom, ENVELOPE(11 14 41 43))"))[
            "features"
        ]
    ] == [1]


def test_bbox_clause_without_a_covering_column(provider):
    clause = provider._bbox_clause([11, 41, 14, 43])
    assert '"bbox"' not in clause
    assert "ST_Intersects" in clause


def test_pruning_does_not_change_the_answer(covered_provider):
    """The corner window touches the diagonal's bbox but not the line."""
    corner = covered_provider.query(bbox=[9.0, 0.0, 10.0, 0.5])
    assert [f["id"] for f in corner["features"]] == []

    hit = covered_provider.query(bbox=[11, 41, 14, 43])
    assert [f["id"] for f in hit["features"]] == [1]

    crossing = covered_provider.query(bbox=[4.0, 4.0, 6.0, 6.0])
    assert [f["id"] for f in crossing["features"]] == [3]


def test_count_can_be_disabled(covered_dataset):
    """``count: false`` skips the count: on a remote dataset it cost 15s."""
    provider = GeoParquetProvider(
        {
            "name": "fastgeoapi.provider.geoparquet.GeoParquetProvider",
            "type": "feature",
            "data": covered_dataset,
            "id_field": "id",
            "geometry_column": "geom",
            "count": False,
        }
    )
    fc = provider.query(limit=1)
    assert "numberMatched" not in fc
    assert fc["numberReturned"] == 1
    # A hits request asks for exactly that number, so it still counts.
    assert provider.query(resulttype="hits")["numberMatched"] == 3


def test_count_is_on_by_default(covered_provider):
    assert covered_provider.query(limit=1)["numberMatched"] == 3


def test_engine_options_reach_the_session(dataset):
    """Deployment limits travel with the provider definition.

    On a function runtime the engine must be sized against the function,
    not the host it happens to land on.
    """
    provider = GeoParquetProvider(
        {
            "name": "fastgeoapi.provider.geoparquet.GeoParquetProvider",
            "type": "feature",
            "data": dataset,
            "id_field": "id",
            "geometry_column": "geom",
            "engine_options": {"memory_limit": "256MB"},
        }
    )
    limit = provider._cursor().execute("SELECT current_setting('memory_limit')").fetchone()[0]
    assert limit.endswith("MiB"), limit


# --- A committed fixture written the way other tools write GeoParquet ------
#
# Every fixture above is produced by DuckDB, so its geometry column has
# DuckDB's native GEOMETRY type. A file from GeoPandas, GDAL or Sedona
# carries the geometry as a WKB BLOB instead, and the provider has a
# branch for exactly that — until now exercised by nothing.

FIXTURE = "tests/data/lakes.parquet"


def test_the_committed_fixture_is_shaped_like_a_third_party_file():
    """The fixture must keep the shape it is there to represent.

    If someone regenerates it with a plain `COPY ... TO` the geometry
    silently becomes DuckDB's own type, the WKB branch stops being
    covered, and nothing else would notice.
    """
    from fastgeoapi.provider.duckdb_ import connect

    described = (
        connect(FIXTURE).execute(f"DESCRIBE SELECT * FROM read_parquet('{FIXTURE}')").fetchall()
    )
    types = {row[0]: str(row[1]) for row in described}
    assert types["geometry"] == "BLOB", types
    assert types["bbox"].startswith("STRUCT"), types


def test_a_third_party_geoparquet_is_served(tmp_path):
    """The provider reads WKB geometries, not only the ones DuckDB wrote."""
    provider = GeoParquetProvider(
        {
            "name": "GeoParquet",
            "type": "feature",
            "data": FIXTURE,
            "id_field": "id",
            "geometry_column": "geometry",
        }
    )
    result = provider.query(bbox=[11.0, 41.0, 13.0, 43.0], limit=10)
    assert result["features"], result
    assert result["features"][0]["geometry"]["type"] == "Point"


def test_a_native_geometry_without_geo_metadata_is_served(tmp_path):
    """A file with the Parquet GEOMETRY type and no ``geo`` key is read like any other."""
    location = f"{tmp_path}/native.parquet"
    con = connect(location)
    con.execute(
        f"""
        COPY (
            SELECT 1 AS id, ST_Point(12.5, 41.9) AS geometry
            UNION ALL SELECT 2, ST_Point(2.3, 48.9)
        ) TO '{location}' (FORMAT parquet, GEOPARQUET_VERSION 'NONE')
        """
    )
    keys = con.execute(f"SELECT key FROM parquet_kv_metadata('{location}')").fetchall()
    assert not any(bytes(key) == b"geo" for (key,) in keys)

    provider = GeoParquetProvider(
        {
            "name": "GeoParquet",
            "type": "feature",
            "data": location,
            "id_field": "id",
            "geometry_column": "geometry",
        }
    )
    result = provider.query(bbox=[11.0, 41.0, 13.0, 43.0], limit=10)

    assert [feature["id"] for feature in result["features"]] == [1]
    assert provider.get(2)["geometry"] == {"type": "Point", "coordinates": [2.3, 48.9]}


# --- ADR-0010: the async part beside pygeoapi's contract ---------------------


def test_the_async_mixin_comes_first_and_stays_honest(provider):
    """DuckDB is CPU-bound: the provider gets the mixin, not a native claim."""
    mro = type(provider).__mro__
    assert isinstance(provider, AsyncProviderMixin)
    assert mro.index(AsyncProviderMixin) < mro.index(BaseProvider)
    assert provider.provider_def["id_field"] == "id"
    assert provider.native_async is False


def test_geoparquet_does_not_claim_the_feature_capability(provider):
    """No async twins written, so the router keeps it in the threadpool."""
    assert not isinstance(provider, AsyncFeatureProvider)


@pytest.mark.asyncio
async def test_async_view_serves_the_same_count_off_the_loop(provider):
    """Regression guard: the awaitable face answers exactly what `query` does."""
    hits = provider.query(resulttype="hits")
    assert (await async_view(provider).query(resulttype="hits")) == hits
    assert hits["numberMatched"] == 3


class _TimedOut:
    """A cursor whose every query meets the timeout DuckDB reports when the store does not answer."""

    def execute(self, *args, **kwargs):
        import duckdb

        raise duckdb.IOException(
            "IO Error: Timeout was reached error for HTTP GET to 'https://example.org/lakes.parquet'"
        )


@pytest.mark.parametrize(
    "call",
    [lambda p: p.query(limit=1), lambda p: p.query(resulttype="hits"), lambda p: p.get(1)],
    ids=["features", "hits", "item"],
)
def test_a_store_that_does_not_answer_in_time_is_a_504(provider, call):
    from http import HTTPStatus
    from unittest.mock import patch

    from pygeoapi.provider.base import ProviderConnectionError

    with (
        patch.object(provider, "_cursor", _TimedOut),
        pytest.raises(ProviderConnectionError) as raised,
    ):
        call(provider)

    assert raised.value.http_status_code == HTTPStatus.GATEWAY_TIMEOUT
    assert "example.org" not in raised.value.message


def test_another_io_error_is_left_as_it_is(provider):
    from unittest.mock import patch

    import duckdb

    class Broken:
        def execute(self, *args, **kwargs):
            raise duckdb.IOException("IO Error: No files found that match the pattern")

    with patch.object(provider, "_cursor", Broken), pytest.raises(duckdb.IOException):
        provider.query(limit=1)


def test_the_provider_module_imports_without_duckdb():
    """The maps lane installs no geoparquet extra and still collects this module."""
    import subprocess  # ruff: ignore[suspicious-subprocess-import]
    import sys

    code = "import sys; sys.modules['duckdb'] = None; import fastgeoapi.provider.geoparquet"
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )  # nosec B603

    assert result.returncode == 0, result.stderr[-300:]


def _two_schemas(root) -> str:
    """A dataset of two files, the second with a column the first lacks."""
    con = connect(str(root))
    con.execute(f"COPY (SELECT 1 AS id, ST_Point(12.5, 41.9) AS geom) TO '{root}/a.parquet'")
    con.execute(
        f"COPY (SELECT 2 AS id, ST_Point(9.2, 45.5) AS geom, 'x' AS extra) TO '{root}/b.parquet'"
    )
    return f"{root}/*.parquet"


@pytest.mark.parametrize(("union_by_name", "has_extra"), [(None, True), (False, False)])
def test_union_by_name_decides_where_the_schema_comes_from(tmp_path, union_by_name, has_extra):
    definition = {
        "name": "fastgeoapi.provider.geoparquet.GeoParquetProvider",
        "type": "feature",
        "data": _two_schemas(tmp_path),
        "id_field": "id",
        "geometry_column": "geom",
    }
    if union_by_name is not None:
        definition["union_by_name"] = union_by_name

    provider = GeoParquetProvider(definition)

    assert ("extra" in provider.get_fields()) is has_extra


@pytest.fixture
def indexed(tmp_path):
    """Three one-point files in boxes that do not touch, and their stac-geoparquet index."""
    con = connect(str(tmp_path))
    boxes = {"a": (0.0, 0.0), "b": (10.0, 10.0), "c": (20.0, 20.0)}
    for number, (name, (x, y)) in enumerate(boxes.items(), start=1):
        con.execute(
            f"COPY (SELECT {number} AS id, ST_Point({x + 0.5}, {y + 0.5}) AS geom)"
            f" TO '{tmp_path}/{name}.parquet' (FORMAT parquet)"
        )
    rows = " UNION ALL ".join(
        f"SELECT '{name}' AS id, {{'xmin': {x}, 'ymin': {y}, 'xmax': {x + 1}, 'ymax': {y + 1}}} AS bbox,"
        f" {{'data': {{'href': '../{name}.parquet'}}}} AS assets"
        for name, (x, y) in boxes.items()
    )
    # Beside the data the glob would read the index too, so it gets a folder of its own.
    (tmp_path / "meta").mkdir()
    con.execute(f"COPY ({rows}) TO '{tmp_path}/meta/index.parquet' (FORMAT parquet)")
    return tmp_path


def _indexed_provider(root, **extra) -> GeoParquetProvider:
    return GeoParquetProvider(
        {
            "name": "fastgeoapi.provider.geoparquet.GeoParquetProvider",
            "type": "feature",
            "data": f"{root}/*.parquet",
            "id_field": "id",
            "geometry_column": "geom",
            "union_by_name": False,
            "file_index": f"{root}/meta/index.parquet",
            **extra,
        }
    )


def test_a_request_reads_only_the_files_its_bbox_meets(indexed):
    provider = _indexed_provider(indexed)
    (indexed / "c.parquet").write_bytes(b"not parquet")

    result = provider.query(bbox=[0, 0, 1, 1])

    assert [feature["id"] for feature in result["features"]] == [1]


def test_a_bbox_that_meets_no_file_answers_zero_features(indexed):
    provider = _indexed_provider(indexed)

    result = provider.query(bbox=[50, 50, 51, 51])

    assert result["features"] == []
    assert result["numberMatched"] == 0


def test_without_a_count_a_bbox_that_meets_no_file_answers_without_a_match(indexed):
    provider = _indexed_provider(indexed, count=False)

    result = provider.query(bbox=[50, 50, 51, 51])

    assert result == {"type": "FeatureCollection", "features": [], "numberReturned": 0}
    assert provider.query(bbox=[50, 50, 51, 51], resulttype="hits")["numberMatched"] == 0


def test_count_and_rows_read_the_same_files(indexed):
    provider = _indexed_provider(indexed)

    result = provider.query(bbox=[0, 0, 11, 11], limit=1, offset=1)

    assert result["numberMatched"] == 2
    assert result["numberReturned"] == 1


def test_without_bbox_the_index_answers_as_the_glob(indexed):
    provider = _indexed_provider(indexed)
    glob = _indexed_provider(indexed, file_index=None)

    assert provider.query(limit=10)["features"] == glob.query(limit=10)["features"]


def test_a_spatial_filter_reads_only_the_files_it_meets(indexed):
    from pygeofilter.parsers.cql2_text import parse

    provider = _indexed_provider(indexed)
    (indexed / "c.parquet").write_bytes(b"not parquet")

    result = provider.query(filterq=parse("S_INTERSECTS(geom, POLYGON((0 0, 1 0, 1 1, 0 1, 0 0)))"))

    assert [feature["id"] for feature in result["features"]] == [1]
    assert result["numberMatched"] == 1


def test_a_spatial_filter_and_a_bbox_read_the_files_both_meet(indexed):
    from pygeofilter.parsers.cql2_text import parse

    provider = _indexed_provider(indexed)
    (indexed / "a.parquet").write_bytes(b"not parquet")
    (indexed / "c.parquet").write_bytes(b"not parquet")

    result = provider.query(
        bbox=[0, 0, 11, 11], filterq=parse("id > 0 AND S_WITHIN(geom, ENVELOPE(9 30 9 30))")
    )

    assert [feature["id"] for feature in result["features"]] == [2]


def test_a_spatial_filter_that_meets_no_file_answers_zero_features(indexed):
    from pygeofilter.parsers.cql2_text import parse

    provider = _indexed_provider(indexed)

    result = provider.query(filterq=parse("S_INTERSECTS(geom, ENVELOPE(50 51 50 51))"))

    assert result["features"] == []
    assert result["numberMatched"] == 0


@pytest.mark.parametrize(
    ("cql", "ids"),
    [
        ("S_INTERSECTS(geom, ENVELOPE(0 1 0 1)) OR id = 3", [1, 3]),
        ("S_DISJOINT(geom, ENVELOPE(0 1 0 1))", [2, 3]),
        ("NOT S_INTERSECTS(geom, ENVELOPE(0 1 0 1))", [2, 3]),
    ],
)
def test_a_filter_without_an_envelope_reads_every_file(indexed, cql, ids):
    from pygeofilter.parsers.cql2_text import parse

    provider = _indexed_provider(indexed)

    result = provider.query(filterq=parse(cql), sortby=[{"property": "id", "order": "+"}])

    assert [feature["id"] for feature in result["features"]] == ids


def test_get_finds_an_id_in_any_file(indexed):
    provider = _indexed_provider(indexed)

    assert provider.get(3)["id"] == 3


def test_a_missing_index_falls_back_to_the_glob_with_a_warning(indexed):
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(str(message)), level="WARNING")
    try:
        provider = _indexed_provider(indexed, file_index=f"{indexed}/meta/missing.parquet")
    finally:
        logger.remove(sink)

    assert len(provider.query(limit=10)["features"]) == 3
    assert any("missing.parquet" in message for message in messages)


@pytest.fixture
def counted(tmp_path):
    """Files of 1, 1, 1 and 2 rows in boxes that do not touch, indexed with their row counts."""
    con = connect(str(tmp_path))
    files = {
        "a": ((0.0, 0.0), 1),
        "b": ((10.0, 10.0), 1),
        "c": ((20.0, 20.0), 1),
        "d": ((30.0, 30.0), 2),
    }
    first = 1
    for name, ((x, y), rows) in files.items():
        con.execute(
            f"COPY (SELECT i AS id, ST_Point({x + 0.5}, {y + 0.5}) AS geom"
            f" FROM range({first}, {first + rows}) t(i))"
            f" TO '{tmp_path}/{name}.parquet' (FORMAT parquet)"
        )
        first += rows
    index = " UNION ALL ".join(
        f"SELECT '{name}' AS id, {{'xmin': {x}, 'ymin': {y}, 'xmax': {x + 1}, 'ymax': {y + 1}}} AS bbox,"
        f" {{'data': {{'href': '../{name}.parquet'}}}} AS assets, {rows}::BIGINT AS \"table:row_count\""
        for name, ((x, y), rows) in files.items()
    )
    (tmp_path / "meta").mkdir()
    con.execute(f"COPY ({index}) TO '{tmp_path}/meta/index.parquet' (FORMAT parquet)")
    return tmp_path


def _ids(result) -> list[int]:
    return [feature["id"] for feature in result["features"]]


def test_without_filters_the_count_comes_from_the_index(counted):
    provider = _indexed_provider(counted)
    (counted / "c.parquet").write_bytes(b"not parquet")

    assert provider.query(limit=1)["numberMatched"] == 5
    assert provider.query(resulttype="hits")["numberMatched"] == 5


def test_a_page_across_two_files_matches_the_glob(counted):
    provider = _indexed_provider(counted)
    glob = _indexed_provider(counted, file_index=None)

    assert _ids(provider.query(offset=2, limit=2)) == _ids(glob.query(offset=2, limit=2)) == [3, 4]


def test_a_file_without_rows_does_not_shift_the_page(counted):
    con = connect(str(counted))
    con.execute(
        "COPY (SELECT i AS id, ST_Point(10.5, 10.5) AS geom FROM range(0) t(i))"
        f" TO '{counted}/b.parquet' (FORMAT parquet)"
    )
    con.execute(
        f"COPY (SELECT id, bbox, assets, CASE WHEN id = 'b' THEN 0 ELSE \"table:row_count\" END"
        f" AS \"table:row_count\" FROM '{counted}/meta/index.parquet')"
        f" TO '{counted}/meta/index.parquet' (FORMAT parquet)"
    )
    provider = _indexed_provider(counted)
    glob = _indexed_provider(counted, file_index=None)

    for offset in range(4):
        assert _ids(provider.query(offset=offset, limit=2)) == _ids(
            glob.query(offset=offset, limit=2)
        )


def test_without_a_count_the_index_answers_the_page_without_a_match(counted):
    provider = _indexed_provider(counted, count=False)

    result = provider.query(limit=2)

    assert _ids(result) == [1, 2]
    assert "numberMatched" not in result
    assert provider.query(resulttype="hits")["numberMatched"] == 5


def test_an_offset_past_the_end_answers_no_feature(counted):
    result = _indexed_provider(counted).query(offset=50, limit=10)

    assert result["features"] == []
    assert result["numberMatched"] == 5


def test_one_file_without_a_count_counts_as_before(counted):
    con = connect(str(counted))
    con.execute(
        f"COPY (SELECT id, bbox, assets, CASE WHEN id = 'a' THEN NULL ELSE \"table:row_count\" END"
        f" AS \"table:row_count\" FROM '{counted}/meta/index.parquet')"
        f" TO '{counted}/meta/index.parquet' (FORMAT parquet)"
    )
    provider = _indexed_provider(counted)

    assert provider.query(limit=1)["numberMatched"] == 5
    (counted / "c.parquet").write_bytes(b"not parquet")
    # duckdb is imported here: the renderer lane collects this module without it.
    duckdb = pytest.importorskip("duckdb")
    with pytest.raises(duckdb.InvalidInputException):
        provider.query(limit=1)


@pytest.mark.parametrize(
    "request_args",
    [{"sortby": [{"property": "id", "order": "-"}]}, {"properties": [("id", "1")]}],
)
def test_sortby_and_filters_keep_the_full_scan(counted, request_args):
    provider = _indexed_provider(counted)
    (counted / "c.parquet").write_bytes(b"not parquet")
    duckdb = pytest.importorskip("duckdb")

    with pytest.raises(duckdb.InvalidInputException):
        provider.query(limit=1, **request_args)


def test_the_selection_limits_before_it_skips(provider):
    statements: list[str] = []
    rows = provider._rows

    def record(sql):
        statements.append(sql)
        return rows(sql)

    with patch.object(provider, "_rows", side_effect=record):
        provider.query(offset=1, limit=1, bbox=[-180, -90, 180, 90])

    assert statements[-1].endswith("LIMIT 2) OFFSET 1")


@pytest.mark.parametrize("sortby", [[], [{"property": "pop", "order": "-"}]])
@pytest.mark.parametrize("offset", [0, 1, 2])
def test_the_nested_selection_returns_the_same_rows(provider, sortby, offset):
    order = " ORDER BY pop DESC" if sortby else ""
    expected = [
        row[0]
        for row in provider._rows(f"SELECT id FROM {provider._scan}{order} LIMIT 1 OFFSET {offset}")
    ]

    result = provider.query(offset=offset, limit=1, sortby=sortby, bbox=[-180, -90, 180, 90])

    assert [feature["id"] for feature in result["features"]] == expected


def test_a_page_of_files_without_a_column_of_the_first_reads_it_as_null(tmp_path):
    con = connect(str(tmp_path))
    con.execute(
        "COPY (SELECT 1 AS id, 'x' AS extra, ST_Point(0.5, 0.5) AS geom)"
        f" TO '{tmp_path}/s0.parquet' (FORMAT parquet)"
    )
    con.execute(
        f"COPY (SELECT 2 AS id, ST_Point(10.5, 10.5) AS geom) TO '{tmp_path}/s1.parquet' (FORMAT parquet)"
    )
    index = " UNION ALL ".join(
        f"SELECT '{name}' AS id, {{'xmin': {x}, 'ymin': {x}, 'xmax': {x + 1}, 'ymax': {x + 1}}} AS bbox,"
        f" {{'data': {{'href': '../{name}.parquet'}}}} AS assets, 1::BIGINT AS \"table:row_count\""
        for name, x in (("s0", 0), ("s1", 10))
    )
    (tmp_path / "meta").mkdir()
    con.execute(f"COPY ({index}) TO '{tmp_path}/meta/index.parquet' (FORMAT parquet)")
    provider = _indexed_provider(tmp_path, union_by_name=True)

    (feature,) = provider.query(offset=1, limit=1)["features"]

    assert feature["id"] == 2
    assert feature["properties"]["extra"] is None


def _write_id_index(root, rows, bbox_type="DOUBLE") -> dict:
    """An id index in the registry form, text ids with a path and a bbox, and its mapping."""
    t = bbox_type
    selects = " UNION ALL ".join(
        f"SELECT '{identifier}' AS id, {'NULL' if path is None else repr(path)} AS path,"
        f" {{'xmin': {x}::{t}, 'xmax': {x}::{t}, 'ymin': {y}::{t}, 'ymax': {y}::{t}}}"
        " AS bbox"
        for identifier, path, (x, y) in rows
    )
    (root / "registry").mkdir(exist_ok=True)
    connect(str(root)).execute(
        f"COPY ({selects} ORDER BY id) TO '{root}/registry/ids.parquet' (FORMAT parquet)"
    )
    return {
        "type": "retrieved",
        "location": f"{root}/registry/*.parquet",
        "columns": {"id": "id", "path": "path", "bbox": "bbox"},
        "href_base": str(root),
    }


@pytest.fixture
def id_indexed(indexed):
    """The three files of ``indexed`` and an id index that places each id in its file."""
    rows = [("1", "a.parquet", (0.5, 0.5)), ("2", "b.parquet", (10.5, 10.5))]
    rows.append(("3", "c.parquet", (20.5, 20.5)))
    return indexed, _write_id_index(indexed, rows)


def _spy_on_the_lookup():
    return patch.object(
        geoparquet_module, "look_up_id", wraps=id_index_module.look_up_id, create=True
    )


@pytest.mark.parametrize("identifier", ["2", 2])
def test_get_reads_only_the_file_the_id_index_names(id_indexed, identifier):
    root, id_index = id_indexed
    provider = _indexed_provider(root, id_index=id_index)
    (root / "a.parquet").write_bytes(b"not parquet")
    (root / "c.parquet").write_bytes(b"not parquet")

    assert provider.get(identifier)["id"] == 2


def test_an_id_the_index_does_not_have_answers_404_without_reading_data(id_indexed):
    root, id_index = id_indexed
    provider = _indexed_provider(root, id_index=id_index)
    for name in ("a", "b", "c"):
        (root / f"{name}.parquet").write_bytes(b"not parquet")

    with pytest.raises(ProviderItemNotFoundError):
        provider.get(9)


def test_a_row_without_a_path_falls_back_to_the_scan(indexed):
    id_index = _write_id_index(indexed, [("3", None, (20.5, 20.5))])
    provider = _indexed_provider(indexed, id_index=id_index)

    with _spy_on_the_lookup() as lookups:
        assert provider.get(3)["id"] == 3

    assert lookups.call_count == 1


def test_a_row_outside_the_dataset_falls_back_to_the_scan(indexed):
    (indexed / "other").mkdir()
    connect(str(indexed)).execute(
        "COPY (SELECT 2 AS id, ST_Point(99.5, 99.5) AS geom)"
        f" TO '{indexed}/other/b.parquet' (FORMAT parquet)"
    )
    id_index = _write_id_index(indexed, [("2", "other/b.parquet", (99.5, 99.5))])
    provider = _indexed_provider(indexed, id_index=id_index)

    with _spy_on_the_lookup() as lookups:
        feature = provider.get(2)

    assert lookups.call_count == 1
    assert feature["geometry"]["coordinates"] == [10.5, 10.5]


def test_an_unreadable_id_index_falls_back_to_the_scan_with_a_warning(id_indexed):
    root, id_index = id_indexed
    (root / "registry" / "ids.parquet").write_bytes(b"not parquet")
    provider = _indexed_provider(root, id_index=id_index)
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(str(message)), level="WARNING")
    try:
        feature = provider.get(3)
    finally:
        logger.remove(sink)

    assert feature["id"] == 3
    assert any("ids.parquet" in message or "registry" in message for message in messages)


def test_an_id_with_quotes_is_looked_up_as_a_parameter(id_indexed):
    root, id_index = id_indexed
    provider = _indexed_provider(root, id_index=id_index)

    with _spy_on_the_lookup() as lookups, pytest.raises(ProviderItemNotFoundError):
        provider.get("2' OR '1'='1")

    assert lookups.call_count == 1


def test_an_integer_id_matches_a_text_index(id_indexed):
    root, id_index = id_indexed
    provider = _indexed_provider(root, id_index=id_index)

    with _spy_on_the_lookup() as lookups:
        assert provider.get(1)["id"] == 1

    assert lookups.call_args.args[1] == "1"


@pytest.fixture
def covered_points(tmp_path):
    """Two files of points with a float32 covering column, and an id index of double bboxes."""
    con = connect(str(tmp_path))
    for number, x in ((1, 0.7), (2, 10.7)):
        con.execute(
            f"COPY (SELECT {number} AS id, ST_Point({x}, {x}) AS geom,"
            f" {{'xmin': {x}::FLOAT, 'xmax': {x}::FLOAT, 'ymin': {x}::FLOAT, 'ymax': {x}::FLOAT}}"
            f" AS bbox) TO '{tmp_path}/p{number}.parquet' (FORMAT parquet)"
        )
    id_index = _write_id_index(
        tmp_path, [("1", "p1.parquet", (0.7, 0.7)), ("2", "p2.parquet", (10.7, 10.7))]
    )
    return GeoParquetProvider(
        {
            "name": "fastgeoapi.provider.geoparquet.GeoParquetProvider",
            "type": "feature",
            "data": f"{tmp_path}/*.parquet",
            "id_field": "id",
            "geometry_column": "geom",
            "id_index": id_index,
        }
    )


def test_the_bbox_of_the_row_prunes_the_file(covered_points):
    statements: list[str] = []
    rows = covered_points._rows

    def record(sql, parameters=None):
        statements.append(sql)
        return rows(sql, parameters)

    with patch.object(covered_points, "_rows", side_effect=record):
        covered_points.get(2)

    assert "p2.parquet" in statements[-1]
    assert "p1.parquet" not in statements[-1]
    assert '"bbox".xmin <=' in statements[-1]


def test_a_float32_covering_still_meets_the_double_bbox_of_the_row(covered_points):
    # float32(0.7) is 0.699999988, below the double the index holds; the
    # comparison casts the literal to the column's FLOAT, so they meet.
    assert covered_points.get(1)["id"] == 1


def test_a_row_naming_a_missing_file_falls_back_to_the_scan(indexed):
    # The glob matches the name, but the file is gone: a registry of another release.
    id_index = _write_id_index(indexed, [("2", "gone.parquet", (10.5, 10.5))])
    provider = _indexed_provider(indexed, file_index=None, id_index=id_index)

    assert provider.get(2)["id"] == 2


def test_a_row_in_a_subfolder_of_the_glob_falls_back_to_the_scan(indexed):
    (indexed / "sub").mkdir()
    connect(str(indexed)).execute(
        "COPY (SELECT 2 AS id, ST_Point(99.5, 99.5) AS geom)"
        f" TO '{indexed}/sub/x.parquet' (FORMAT parquet)"
    )
    id_index = _write_id_index(indexed, [("2", "sub/x.parquet", (99.5, 99.5))])
    provider = _indexed_provider(indexed, file_index=None, id_index=id_index)

    assert provider.get(2)["geometry"]["coordinates"] == [10.5, 10.5]


def test_a_float32_index_bbox_still_finds_a_double_covering(tmp_path):
    connect(str(tmp_path)).execute(
        "COPY (SELECT 1 AS id, ST_Point(0.7, 0.7) AS geom,"
        " {'xmin': 0.7::DOUBLE, 'xmax': 0.7::DOUBLE, 'ymin': 0.7::DOUBLE, 'ymax': 0.7::DOUBLE}"
        f" AS bbox) TO '{tmp_path}/p1.parquet' (FORMAT parquet)"
    )
    # float32(0.7) is 0.699999988: a box rounded to nearest, below the double.
    id_index = _write_id_index(tmp_path, [("1", "p1.parquet", (0.7, 0.7))], bbox_type="FLOAT")
    provider = GeoParquetProvider(
        {
            "name": "fastgeoapi.provider.geoparquet.GeoParquetProvider",
            "type": "feature",
            "data": f"{tmp_path}/*.parquet",
            "id_field": "id",
            "geometry_column": "geom",
            "id_index": id_index,
        }
    )

    assert provider.get(1)["id"] == 1
