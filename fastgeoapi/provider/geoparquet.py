"""Read-only GeoParquet provider on a DuckDB engine (ADR-0004).

Multi-cloud by construction: the source is a local path or a bucket URL
and the engine reads it through the same session helper. CQL2 filters —
spatial predicates included — are compiled to SQL and evaluated in the
engine, and features leave it as GeoJSON, so no dataframe library sits
in the serving path.

Configure it by dotted path::

    providers:
      - type: feature
        name: fastgeoapi.provider.geoparquet.GeoParquetProvider
        data: s3://bucket/tenants/acme/lakes
        id_field: id
        geometry_column: geom
        time_field: ts
"""

from __future__ import annotations

import fnmatch
import glob
import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlsplit

from pygeoapi.provider.base import (
    BaseProvider,
    ProviderConnectionError,
    ProviderInvalidQueryError,
    ProviderItemNotFoundError,
    ProviderQueryError,
)

from fastgeoapi.config.logging import create_logger
from fastgeoapi.provider import geoparquet_schema
from fastgeoapi.provider.base import AsyncProviderMixin
from fastgeoapi.provider.duckdb_ import connect, load_duckdb, scan_expression, scan_files
from fastgeoapi.provider.file_index import (
    FileEntry,
    FileIndexError,
    count_rows,
    read_file_index,
    select_files,
    select_page,
)
from fastgeoapi.provider.id_index import IdIndexError, IdRow, RetrievedIdIndex, look_up_id
from fastgeoapi.provider.interrupts import on_interrupt
from fastgeoapi.provider.storage import is_remote
from fastgeoapi.schemas.temporal import TimeInterval, parse_ogc_datetime

logger = create_logger(__name__)

_STORE_TIMEOUT = re.compile(r"timeout was reached|timed out", re.IGNORECASE)
"""How DuckDB's readers report a store that did not answer in time."""


class StoreTimeoutError(ProviderConnectionError):
    """The store holding the dataset did not answer in time."""

    default_msg = "the store holding the dataset did not answer in time"
    http_status_code = HTTPStatus.GATEWAY_TIMEOUT


# DuckDB type prefix → (JSON Schema type, format). Prefix matching keeps
# parameterised types (DECIMAL(18,3), TIMESTAMP WITH TIME ZONE) covered.
_TYPE_MAP: tuple[tuple[str, tuple[str, str | None]], ...] = (
    ("BOOLEAN", ("boolean", None)),
    ("TINYINT", ("integer", None)),
    ("SMALLINT", ("integer", None)),
    ("INTEGER", ("integer", None)),
    ("BIGINT", ("integer", None)),
    ("HUGEINT", ("integer", None)),
    ("UBIGINT", ("integer", None)),
    ("UINTEGER", ("integer", None)),
    ("FLOAT", ("number", None)),
    ("DOUBLE", ("number", None)),
    ("DECIMAL", ("number", None)),
    ("TIMESTAMP", ("string", "date-time")),
    ("DATE", ("string", "date")),
    ("TIME", ("string", "time")),
)


def _normalize_href(href: str) -> str:
    """Spell ``href`` one way: a resolved path on disk, a normalised key in a bucket.

    Parameters
    ----------
    href
        A local path, or a URL with a scheme.

    Returns
    -------
    str
        The absolute path of a local file, or the URL with its path normalised.
    """
    parts = urlsplit(href)
    if not parts.scheme:
        return str(Path(href).resolve())
    return f"{parts.scheme}://{parts.netloc}{posixpath.normpath(parts.path or '/')}"


def _match_glob(path: str, pattern: str) -> bool:
    """Decide whether ``path`` is one of the files the glob ``pattern`` reads.

    As in DuckDB, ``*`` stays within one folder and only ``**`` crosses folders.

    Parameters
    ----------
    path
        The normalised path or URL of a file.
    pattern
        The glob.

    Returns
    -------
    bool
        ``True`` when the glob reads the file.
    """
    if "**" in pattern:
        return fnmatch.fnmatchcase(path, pattern)
    parts, pieces = path.split("/"), pattern.split("/")
    return len(parts) == len(pieces) and all(
        fnmatch.fnmatchcase(part, piece) for part, piece in zip(parts, pieces, strict=True)
    )


@dataclass(frozen=True)
class _Page:
    """The page of features a request asks for.

    Attributes
    ----------
    offset
        The number of matching features to skip.
    limit
        The most features the page holds.
    skip_geometry
        Whether the features leave without their geometry.
    select_properties
        The properties each feature carries, or ``None`` for all of them.
    """

    offset: int
    limit: int
    skip_geometry: bool
    select_properties: list[str] | None


def _collect(features: list[dict], matched: int | None) -> dict:
    """Gather the features of a page into a FeatureCollection.

    Parameters
    ----------
    features
        The features of the page.
    matched
        The number of features the request matches, or ``None`` to leave
        ``numberMatched`` out.

    Returns
    -------
    dict
        The FeatureCollection, with ``numberMatched`` after ``numberReturned``.
    """
    collection: dict = {
        "type": "FeatureCollection",
        "features": features,
        "numberReturned": len(features),
    }
    if matched is not None:
        collection["numberMatched"] = matched
    return collection


def _count_only(matched: int) -> dict:
    """Answer a ``hits`` request with the number of matching features.

    Parameters
    ----------
    matched
        The number of features the request matches.

    Returns
    -------
    dict
        A FeatureCollection without features.
    """
    return {
        "type": "FeatureCollection",
        "features": [],
        "numberMatched": matched,
        "numberReturned": 0,
    }


class GeoParquetProvider(AsyncProviderMixin, BaseProvider):
    """OGC API Features provider for GeoParquet on object storage.

    Declares ``THREAD_SAFE`` so one instance is reused process-wide
    instead of being rebuilt per request: every operation takes its own
    DuckDB cursor, which is that engine's documented pattern for
    concurrent use (see :meth:`_cursor`).

    Carries :class:`AsyncProviderMixin` first in its bases (ADR-0010)
    and nothing more: DuckDB is CPU-bound, so ``native_async`` stays
    ``False`` and ``async_view(provider)`` serves it from a thread, which
    is the honest shape for an engine that computes rather than waits.

    On SQL construction: every identifier interpolated below comes from
    the dataset's own schema (``self._types``, read via ``DESCRIBE``) or
    from the provider configuration, and is rejected when it is not —
    request text never becomes an identifier. Values are either bound as
    parameters (``get``) or quote-escaped, and CQL2 goes through
    :mod:`fastgeoapi.provider.cql2_duckdb`, whose field mapping is the
    allowlist. The suppressions below mark that reasoning; they are
    not a shrug.
    """

    #: Opt into the process-wide plugin cache (fastgeoapi/pygeoapi/plugin.py).
    THREAD_SAFE = True

    def __init__(self, provider_def):
        """Open the engine and read the dataset schema once.

        Parameters
        ----------
        provider_def
            The provider definition from the pygeoapi configuration.

        Raises
        ------
        ProviderQueryError
            The definition has no ``id_field``, or the dataset lacks the
            configured geometry column.
        """
        super().__init__(provider_def)
        if not self.id_field:
            raise ProviderQueryError("id_field is required by the GeoParquet provider")
        self.geometry_column = provider_def.get("geometry_column", "geom")
        self._configured_covering = provider_def.get("bbox_column")
        self._store_options = provider_def.get("store_options")
        self._union_by_name = provider_def.get("union_by_name", True)
        self._files = self._read_file_index(provider_def)
        self._id_index = self._read_id_index(provider_def)
        if self._files:
            self._scan = scan_files(
                [entry.href for entry in self._files], union_by_name=self._union_by_name
            )
            self._schema_source = self._files[0].href
        else:
            self._scan = scan_expression(
                self.data,
                store_options=provider_def.get("store_options"),
                engine_options=provider_def.get("engine_options"),
                union_by_name=self._union_by_name,
            )
            self._schema_source = self.data
        # Per-dataset store options (region, skip_signature for public
        # data, endpoint for an S3-compatible service) travel with the
        # provider definition — credentials themselves stay in the
        # standard environment variables.
        self._connection = connect(
            self.data,
            store_options=provider_def.get("store_options"),
            engine_options=provider_def.get("engine_options"),
        )
        self._types = self._describe()
        if self.geometry_column not in self._types:
            raise ProviderQueryError(
                f"geometry column '{self.geometry_column}' is not in the dataset "
                f"(columns: {', '.join(sorted(self._types))})"
            )
        self.covering_bbox_column = self._detect_covering_bbox_column()
        # Populate the fields eagerly: ``BaseProvider.__init__`` already
        # sets ``_fields = {}``, so the ``fields`` property returns that
        # empty dict instead of falling back to ``get_fields()`` — and
        # /queryables reads the property. Upstream's own ParquetProvider
        # carries the same call for the same reason.
        self.get_fields()

    def _read_file_index(self, provider_def: dict) -> list[FileEntry] | None:
        """Read the index of the files of the dataset, when the definition names one.

        Parameters
        ----------
        provider_def
            The provider definition.

        Returns
        -------
        list of FileEntry or None
            The entries of the index, or ``None`` when the definition names
            no index, the index is empty or it cannot be read. Without
            entries every file is read.
        """
        location = provider_def.get("file_index")
        if not location:
            return None
        try:
            entries = read_file_index(
                location,
                asset=provider_def.get("file_index_asset", "data"),
                store_options=self._store_options,
                cache_dir=geoparquet_schema.get_default_cache_base_dir(),
            )
        except (FileIndexError, OSError) as error:
            logger.warning(f"file index {location} not used, every file is read: {error}")
            return None
        return entries or None

    def _read_id_index(self, provider_def: dict) -> RetrievedIdIndex | None:
        """Read the ``id_index`` mapping, when the definition has one.

        Parameters
        ----------
        provider_def
            The provider definition.

        Returns
        -------
        RetrievedIdIndex or None
            The index, or ``None`` when the definition has none or it is
            not valid.
        """
        definition = provider_def.get("id_index")
        if not isinstance(definition, Mapping):
            return None
        try:
            return RetrievedIdIndex.from_definition(definition)
        except IdIndexError as error:
            logger.warning(f"id index not used, get reads every file: {error}")
            return None

    def _find_dataset_file(self, href: str) -> str | None:
        """Spell ``href`` as the dataset does.

        With a file index the files of the dataset are its entries. Without
        one they are the files the ``data`` glob matches, or that lie under
        the folder it names.

        Parameters
        ----------
        href
            The path or URL of a file.

        Returns
        -------
        str or None
            The normalised ``href``, or ``None`` when it is not a file of
            the dataset.
        """
        normalized = _normalize_href(href)
        if self._files:
            hrefs = {_normalize_href(entry.href) for entry in self._files}
            return normalized if normalized in hrefs else None
        data = _normalize_href(str(self.data))
        if (
            normalized == data
            or _match_glob(normalized, data)
            or (not glob.has_magic(data) and normalized.startswith(data.rstrip("/") + "/"))
        ):
            return normalized
        return None

    def _look_up(self, identifier: str) -> IdRow | None:
        """Look up ``identifier`` in the id index.

        Parameters
        ----------
        identifier
            The feature identifier.

        Returns
        -------
        IdRow or None
            The row of the identifier, or ``None`` when the provider has no
            id index or cannot read it, and every file is read.

        Raises
        ------
        ProviderItemNotFoundError
            The index has no such identifier. The route answers 404.
        """
        if self._id_index is None:
            return None
        try:
            row = look_up_id(
                self._id_index,
                identifier,
                store_options=self._store_options,
                cache_dir=geoparquet_schema.get_default_cache_base_dir(),
            )
        except IdIndexError as error:
            logger.warning(
                f"id index {self._id_index.location} not used, every file is read: {error}"
            )
            return None
        if row is None:
            raise ProviderItemNotFoundError(f"no such item: {identifier}")
        return row

    def _scan_for(self, bbox: list) -> str | None:
        """Choose the files a rectangle meets.

        Parameters
        ----------
        bbox
            ``[minx, miny, maxx, maxy]``, or an empty list.

        Returns
        -------
        str or None
            The scan of the files the file index places in ``bbox``,
            ``None`` when it places none there, or the scan of the whole
            dataset without an index or a rectangle.
        """
        if not self._files or not bbox:
            return self._scan
        hrefs = select_files(self._files, bbox)
        if not hrefs:
            return None
        return scan_files(hrefs, union_by_name=self._union_by_name)

    def _cursor(self):
        """Open a cursor for one operation.

        pygeoapi drives providers from a threadpool, and a single DuckDB
        connection shared across threads loses results: one thread's
        ``execute`` resets another's pending result, so ``fetchone``
        returns None and a fraction of concurrent requests answer wrong
        (measured: 4 of 24 with 6 workers). ``cursor()`` is DuckDB's
        documented pattern for concurrent use. It shares the database
        while keeping the result state per operation.

        DuckDB interrupts a query on the cursor that runs it, not on the
        connection the cursor came from, so each cursor is registered
        with the request on its own.

        Returns
        -------
        duckdb.DuckDBPyConnection
            A cursor on the connection of the provider.
        """
        cursor = self._connection.cursor()
        on_interrupt(cursor.interrupt)
        return cursor

    def _rows(self, sql: str, parameters: list | None = None) -> list:
        """Run ``sql`` and return its rows.

        Parameters
        ----------
        sql
            The query.
        parameters
            The values bound to its placeholders, or ``None``.

        Returns
        -------
        list
            The rows of the result.

        Raises
        ------
        StoreTimeoutError
            The store does not answer in time. The route answers 504.
        """
        duckdb = load_duckdb()

        try:
            return self._cursor().execute(sql, parameters or []).fetchall()
        except (duckdb.IOException, duckdb.HTTPException) as error:
            if _STORE_TIMEOUT.search(str(error)) is None:
                raise
            # The message names the object it was reading; the log keeps it, the client does not.
            logger.warning(f"GeoParquet read timed out: {error}")
            raise StoreTimeoutError(user_msg=StoreTimeoutError.default_msg) from error

    def _describe(self) -> dict[str, str]:
        """Read the column types of the dataset.

        The schema of a remote dataset is read once per version of its
        objects.

        Returns
        -------
        dict of str to str
            The DuckDB type of each column, by name.
        """
        if is_remote(self._schema_source):
            types = geoparquet_schema.remote_schema(
                self._schema_source,
                store_options=self._store_options,
                cache_dir=geoparquet_schema.schema_cache_dir(),
            )
            if types is not None:
                return types
        return self._describe_natively()

    def _describe_natively(self) -> dict[str, str]:
        """Read the column types from DuckDB's own scan of the dataset.

        Returns
        -------
        dict of str to str
            The DuckDB type of each column, by name.
        """
        scan = scan_files([self._schema_source], union_by_name=False) if self._files else self._scan
        # The scan is derived from the provider definition's `data` or its
        # file index, never from request input, and nothing else is
        # interpolated here.
        # ruff: ignore[hardcoded-sql-expression]
        describe_sql = f"DESCRIBE SELECT * FROM {scan}"  # nosec B608
        rows = self._cursor().execute(describe_sql).fetchall()
        return {row[0]: str(row[1]).upper() for row in rows}

    def _detect_covering_bbox_column(self) -> str | None:
        """Find the GeoParquet covering column of the dataset.

        A covering is a struct of xmin/xmax/ymin/ymax doubles that mirrors
        each geometry's envelope. Unlike a spatial predicate it carries
        row-group statistics, so a filter expressed on it lets DuckDB skip
        row groups outright. On a 578 MB Overture file over S3 the same
        window took 19s against 64s.

        Returns
        -------
        str or None
            The configured ``bbox_column``, else the first struct column
            with ``xmin``, ``xmax``, ``ymin`` and ``ymax`` fields, or
            ``None`` when there is none.

        Raises
        ------
        ProviderQueryError
            The configured ``bbox_column`` is not in the dataset.
        """
        if self._configured_covering:
            if self._configured_covering not in self._types:
                raise ProviderQueryError(
                    f"bbox_column '{self._configured_covering}' is not in the dataset"
                )
            return self._configured_covering
        for name, duckdb_type in self._types.items():
            if name == self.geometry_column or not duckdb_type.startswith("STRUCT"):
                continue
            lowered = duckdb_type.lower()
            if all(key in lowered for key in ("xmin", "xmax", "ymin", "ymax")):
                return name
        return None

    def _geometry_expression(self) -> str:
        """Build the SQL expression that reads the geometry column as a geometry.

        DuckDB hands back a GEOMETRY for files it wrote itself, while a
        third-party GeoParquet arrives as a WKB BLOB that needs an
        explicit conversion.

        Returns
        -------
        str
            The quoted column, or ``ST_GeomFromWKB`` over it for WKB.
        """
        column = f'"{self.geometry_column}"'
        if self._types.get(self.geometry_column, "").startswith("GEOMETRY"):
            return column
        return f"ST_GeomFromWKB({column})"

    def get_fields(self) -> dict:
        """Describe the queryable properties with their JSON Schema types.

        Returns
        -------
        dict
            The JSON Schema type of each property, with its ``format`` for
            dates and times, by name.
        """
        if not self._fields:
            for name, duckdb_type in self._types.items():
                # The geometry and its covering are storage detail, not
                # properties a client queries or receives.
                if name in (self.geometry_column, self.covering_bbox_column):
                    continue
                json_type, json_format = "string", None
                for prefix, mapped in _TYPE_MAP:
                    if duckdb_type.startswith(prefix):
                        json_type, json_format = mapped
                        break
                field: dict[str, str] = {"type": json_type}
                if json_format is not None:
                    field["format"] = json_format
                self._fields[name] = field
        return self._fields

    def _select_columns(self, select_properties: list[str]) -> list[str]:
        """Choose the property columns the features carry.

        Parameters
        ----------
        select_properties
            The properties the request asks for, or an empty list.

        Returns
        -------
        list of str
            The requested properties, else the configured ``properties``
            the dataset has, else every column but the geometry and its
            covering.

        Raises
        ------
        ProviderQueryError
            The request names a property the dataset lacks.
        """
        available = [
            name
            for name in self._types
            if name not in (self.geometry_column, self.covering_bbox_column)
        ]
        if select_properties:
            unknown = set(select_properties) - set(available)
            if unknown:
                raise ProviderQueryError(f"unknown properties: {', '.join(sorted(unknown))}")
            return list(select_properties)
        if self.properties:
            return [name for name in self.properties if name in available]
        return available

    def _order_by(self, sortby: list[dict]) -> str:
        """Build the ``ORDER BY`` clause of a ``sortby``.

        Parameters
        ----------
        sortby
            The sort keys as pygeoapi passes them, each with ``property``
            and ``order``.

        Returns
        -------
        str
            The clause, led by a space, or an empty string.

        Raises
        ------
        ProviderQueryError
            A key names a column the dataset lacks.
        """
        if not sortby:
            return ""
        parts = []
        for item in sortby:
            column = item["property"]
            if column not in self._types:
                raise ProviderQueryError(f"cannot sort by unknown property: {column}")
            direction = "DESC" if item.get("order") in ("-", "DESC", "desc") else "ASC"
            parts.append(f'"{column}" {direction}')
        return " ORDER BY " + ", ".join(parts)

    def _bbox_clause(self, bbox: list) -> str:
        """Build the intersection test with the request bbox.

        With a covering column the clause gains an envelope overlap test
        on it. An envelope can meet the bbox where the geometry does not,
        so the exact ``ST_Intersects`` stays and decides. The overlap test
        lets DuckDB skip row groups, which a spatial predicate cannot do.

        Parameters
        ----------
        bbox
            The box, as ``minx, miny, maxx, maxy``.

        Returns
        -------
        str
            The condition, with the overlap test first when the dataset
            has a covering column.
        """
        minx, miny, maxx, maxy = (float(value) for value in bbox[:4])
        envelope = f"ST_MakeEnvelope({minx}, {miny}, {maxx}, {maxy})"
        exact = f"ST_Intersects({self._geometry_expression()}, {envelope})"
        overlap = self._overlap_clause(bbox)
        if overlap is None:
            return exact
        return f"({overlap} AND {exact})"

    def _overlap_clause(self, bbox: list) -> str | None:
        """Build the overlap test of the covering column with ``bbox``.

        A row passes when its bounding box meets ``bbox``. DuckDB can
        check that against the statistics of the column in each row group.

        Parameters
        ----------
        bbox
            The box, as ``minx, miny, maxx, maxy``.

        Returns
        -------
        str or None
            The condition on the covering column, or ``None`` when the
            dataset has no covering column.
        """
        covering = self.covering_bbox_column
        if covering is None:
            return None
        minx, miny, maxx, maxy = (float(value) for value in bbox[:4])
        column = f'"{covering}"'
        return (
            f"{column}.xmin <= {maxx} AND {column}.xmax >= {minx} AND "
            f"{column}.ymin <= {maxy} AND {column}.ymax >= {miny}"
        )

    def _datetime_clause(self, datetime_: str) -> str | None:
        """Filter ``time_field`` on an instant or an interval.

        With ``time_field: ts``, the instants are written in UTC::

            2022-06-01T12:00:00+02:00  "ts" = '2022-06-01T10:00:00+00:00'
            2022-01-01/..              ("ts" >= '2022-01-01T00:00:00+00:00')
            2022-01-01/2022-06-01      ("ts" >= '2022-01-01T00:00:00+00:00'
                                        AND "ts" <= '2022-06-01T23:59:59.999999+00:00')

        The value comes from the client, and pygeoapi checks it only for a
        collection that declares ``extents.temporal``. The literals are
        written from the parsed datetimes, so ``2020-01-01' OR 1=1 --`` is
        refused instead of reaching SQL.

        Without ``time_field`` the features have no temporal geometry, and
        a valid ``datetime`` matches all of them
        (/req/core/fc-time-response).

        Parameters
        ----------
        datetime_
            The ``datetime`` parameter (/req/collections/rc-datetime-definition).

        Returns
        -------
        str or None
            The condition on ``time_field``, with the instants in UTC, or
            ``None`` when the provider has no ``time_field``.

        Raises
        ------
        ProviderInvalidQueryError
            The value is not an instant or an interval of them. The route
            answers 400.
        """
        try:
            parsed = parse_ogc_datetime(datetime_)
        except ValueError as error:
            raise ProviderInvalidQueryError(user_msg=str(error)) from error
        if not self.time_field:
            return None
        column = f'"{self.time_field}"'
        if not isinstance(parsed, TimeInterval):
            return f"{column} = '{parsed.isoformat()}'"
        bounds = []
        if parsed.start is not None:
            bounds.append(f"{column} >= '{parsed.start.isoformat()}'")
        if parsed.end is not None:
            bounds.append(f"{column} <= '{parsed.end.isoformat()}'")
        return "(" + " AND ".join(bounds) + ")"

    def _property_clause(self, name: str, value) -> str:
        """Build the equality test of a property filter.

        DuckDB converts the value to the column type when it prepares the
        query. The value is converted here first, as a bound parameter, so
        a value DuckDB refuses never reaches the query.

        Parameters
        ----------
        name
            The property, a column of the dataset.
        value
            The value the property must equal.

        Returns
        -------
        str
            The condition on the column.

        Raises
        ------
        ProviderQueryError
            The dataset has no such column.
        ProviderInvalidQueryError
            The value does not convert to the type of the column. The
            route answers 400 (/req/core/query-param-invalid).
        """
        if name not in self._types:
            raise ProviderQueryError(f"unknown property: {name}")
        duckdb = load_duckdb()
        try:
            # The type comes from the dataset schema, the value is bound.
            self._rows(f"SELECT CAST(? AS {self._types[name]})", [str(value)])  # nosec B608
        except duckdb.ConversionException as error:
            raise ProviderInvalidQueryError(
                user_msg=f"invalid value for property {name}"
            ) from error
        escaped = str(value).replace("'", "''")
        return f"\"{name}\" = '{escaped}'"

    def _where_clauses(self, bbox, datetime_, properties, filterq) -> list[str]:
        """Build the ``WHERE`` conditions of a request.

        Parameters
        ----------
        bbox
            The bounding box, or an empty list (/req/core/fc-bbox-definition).
        datetime_
            The ``datetime`` parameter, or ``None`` (/req/core/fc-time-definition).
        properties
            The property filters, as ``(name, value)`` pairs.
        filterq
            The parsed CQL2 filter, or ``None`` (/req/filter/filter-param).

        Returns
        -------
        list of str
            The conditions to join with ``AND``, empty when the request
            does not filter.
        """
        clauses = [self._property_clause(name, value) for name, value in properties]
        if bbox:
            clauses.append(self._bbox_clause(bbox))
        if datetime_ and (condition := self._datetime_clause(datetime_)):
            clauses.append(condition)
        if filterq is not None:
            clauses.extend(self._filter_clauses(filterq))
        return clauses

    def _filter_clauses(self, filterq) -> list[str]:
        """Translate a CQL2 filter into SQL predicates.

        When the data has a covering column and the filter bounds its
        matches to an envelope, an overlap test on that column follows the
        translated filter, so DuckDB can skip row groups.

        Parameters
        ----------
        filterq
            The parsed CQL2 filter.

        Returns
        -------
        list of str
            The translated filter, then the overlap test if there is one.

        Raises
        ------
        ProviderInvalidQueryError
            The filter uses something the provider cannot serve. The route
            answers 400.
        """
        from fastgeoapi.provider.cql2_duckdb import UnsupportedFilterError, to_duckdb_where

        mapping = {name: name for name in self._types}
        try:
            clauses = [to_duckdb_where(filterq, mapping)]
        except UnsupportedFilterError as e:
            raise ProviderInvalidQueryError(user_msg=str(e)) from e
        envelope = self._find_filter_envelope(filterq)
        overlap = self._overlap_clause(list(envelope)) if envelope else None
        if overlap:
            clauses.append(overlap)
        return clauses

    def _find_filter_envelope(self, filterq) -> tuple[float, float, float, float] | None:
        """Find the envelope the bbox of every match of a filter overlaps.

        Parameters
        ----------
        filterq
            The filter as pygeoapi parses it.

        Returns
        -------
        tuple[float, float, float, float] or None
            ``(minx, miny, maxx, maxy)``, or ``None`` when the spatial
            predicates of the filter do not bound its matches.
        """
        from fastgeoapi.provider.cql2_duckdb import find_filter_envelope

        return find_filter_envelope(filterq, self.geometry_column)

    def _find_region(self, bbox: list, filterq) -> list:
        """Find the rectangle the bbox of every match of a request overlaps.

        The rectangle is ``bbox``, the envelope of the spatial predicates
        of the filter, or their overlap when the request has both.

        Parameters
        ----------
        bbox
            The ``bbox`` parameter, or an empty list.
        filterq
            The filter as pygeoapi parses it, or None.

        Returns
        -------
        list
            ``[minx, miny, maxx, maxy]``, or ``bbox`` itself when the
            filter gives no envelope or the two do not overlap.
        """
        envelope = self._find_filter_envelope(filterq) if filterq is not None else None
        if envelope is None:
            return bbox
        if not bbox:
            return list(envelope)
        minx, miny, maxx, maxy = (float(value) for value in bbox[:4])
        region = [
            max(minx, envelope[0]),
            max(miny, envelope[1]),
            min(maxx, envelope[2]),
            min(maxy, envelope[3]),
        ]
        if region[0] > region[2] or region[1] > region[3]:
            # No feature matches both, and the WHERE clause finds none in the files of bbox.
            return bbox
        return region

    def _rows_to_features(self, rows, columns: list[str], skip_geometry: bool) -> list[dict]:
        """Build GeoJSON features from the rows of a query.

        Parameters
        ----------
        rows
            The rows, with the columns followed by the geometry as GeoJSON
            text.
        columns
            The names of the columns, in the order of the rows.
        skip_geometry
            Whether the features carry no geometry.

        Returns
        -------
        list of dict
            The features, with the value of ``id_field`` as their ``id``.
        """
        import json

        features = []
        for row in rows:
            record = dict(zip([*columns, "__geometry__"], row, strict=True))
            geometry_json = record.pop("__geometry__")
            identifier = record.get(self.id_field)
            properties = {k: v for k, v in record.items() if k != self.id_field}
            features.append(
                {
                    "type": "Feature",
                    "id": identifier,
                    "geometry": None
                    if skip_geometry or geometry_json is None
                    else json.loads(geometry_json),
                    "properties": properties,
                }
            )
        return features

    def query(
        self,
        offset=0,
        limit=10,
        resulttype="results",
        bbox=None,
        datetime_=None,
        properties=None,
        sortby=None,
        skip_geometry=False,
        select_properties=None,
        crs_transform_spec=None,
        q=None,
        language=None,
        filterq=None,
        **kwargs,
    ) -> dict:
        """Query the dataset, pushing every supported filter into DuckDB.

        Parameters
        ----------
        offset
            The number of matching features to skip.
        limit
            The most features the page holds (/req/core/fc-limit-definition).
        resulttype
            ``results`` for the features, ``hits`` for the count alone.
        bbox
            The box the features must intersect, or ``None``
            (/req/core/fc-bbox-definition).
        datetime_
            The instant or interval ``time_field`` must fall in, or ``None``
            (/req/core/fc-time-definition).
        properties
            ``(name, value)`` pairs each feature must match exactly.
        sortby
            The sort keys, each a mapping with ``property`` and ``order``.
        skip_geometry
            Whether the features leave without their geometry.
        select_properties
            The properties each feature carries, or ``None`` for all of them.
        crs_transform_spec
            Ignored.
        q
            Ignored.
        language
            Ignored.
        filterq
            The parsed CQL2 filter, or ``None`` (/req/filter/filter-param).
        **kwargs
            Ignored.

        Returns
        -------
        dict
            A FeatureCollection. It carries ``numberMatched`` when the
            provider counts or the request asks for ``hits``.
        """
        bbox = bbox or []
        where = self._where_clauses(
            bbox=bbox,
            datetime_=datetime_,
            properties=properties or [],
            filterq=filterq,
        )
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        page = _Page(offset, limit, skip_geometry, select_properties)
        indexed_rows = self._count_from_index(where, sortby)
        if indexed_rows is not None:
            return self._query_counted(indexed_rows, resulttype, page)
        scan = self._scan_for(self._find_region(bbox, filterq))
        if scan is None:
            # The index places every file outside the region: nothing to read.
            return _collect([], 0 if self._wants_count(resulttype) else None)

        # `clause` never carries raw request input: CQL2 properties pass
        # through `field_mapping`, which doubles as an identifier allowlist,
        # and our dialect escapes quotes in literals and LIKE patterns;
        # bbox and datetime emit numeric or quoted values.
        # ruff: ignore[hardcoded-sql-expression]
        count_sql = f"SELECT count(*) FROM {scan}{clause}"  # nosec B608
        # Counting a remote dataset is not free: 15s on the Overture file.
        # `count: false` in the provider definition drops it, exactly as
        # upstream's SQL provider does — a hits request always counts,
        # since that number is the whole answer.
        matched = self._rows(count_sql)[0][0] if self._wants_count(resulttype) else None
        if resulttype == "hits":
            return _count_only(matched)
        features = self._select_features(scan, clause, self._order_by(sortby or []), page)
        return _collect(features, matched)

    def _count_from_index(self, where: list[str], sortby: list | None) -> int | None:
        """Count the rows of the dataset from the row counts of the file index.

        Parameters
        ----------
        where
            The ``WHERE`` conditions of the request.
        sortby
            The sort keys of the request.

        Returns
        -------
        int or None
            The number of rows, or ``None`` when the request filters or
            sorts, when there is no file index, or when a file lacks its
            count.
        """
        if self._files and not where and not sortby:
            return count_rows(self._files)
        return None

    def _wants_count(self, resulttype: str) -> bool:
        """Decide whether the answer carries ``numberMatched``.

        Parameters
        ----------
        resulttype
            ``results`` or ``hits``.

        Returns
        -------
        bool
            ``True`` when the provider counts or the request asks only
            for the count.
        """
        return bool(self.count) or resulttype == "hits"

    def _select_features(self, scan: str, clause: str, order_by: str, page: _Page) -> list[dict]:
        """Select one page of features from ``scan``.

        Parameters
        ----------
        scan
            The DuckDB expression that reads the files.
        clause
            The ``WHERE`` clause, or an empty string.
        order_by
            The ``ORDER BY`` clause, or an empty string.
        page
            The page to select.

        Returns
        -------
        list of dict
            The features of the page as GeoJSON.
        """
        columns = self._select_columns(page.select_properties or [])
        if self.id_field not in columns:
            columns = [self.id_field, *columns]
        projection = ", ".join(f'"{name}"' for name in columns)
        geometry = "NULL" if page.skip_geometry else f"ST_AsGeoJSON({self._geometry_expression()})"
        # `projection` quotes column names taken from the dataset schema,
        # `clause` is built as described in `_where_clauses`, and the paging
        # values are cast to int before they reach the string. With an OFFSET
        # in the same SELECT, DuckDB scans every file before it skips rows;
        # a LIMIT inside lets it stop once it has the rows of the page.
        sql = (
            # ruff: ignore[hardcoded-sql-expression]
            f"SELECT * FROM (SELECT {projection}, {geometry} FROM {scan}{clause}"  # nosec B608
            f"{order_by} LIMIT {int(page.offset) + int(page.limit)}) OFFSET {int(page.offset)}"
        )
        logger.debug(f"GeoParquet query: {sql}")
        return self._rows_to_features(self._rows(sql), columns, page.skip_geometry)

    def _query_counted(self, matched: int, resulttype: str, page: _Page) -> dict:
        """Answer a request without filters from the row counts of the index.

        The count is the sum of the counts, and the page reads only the
        files its rows fall in, so no other file is opened.

        Parameters
        ----------
        matched
            The number of rows the index counts.
        resulttype
            ``results`` or ``hits``.
        page
            The page to answer.

        Returns
        -------
        dict
            The FeatureCollection of the page.
        """
        shown = matched if self._wants_count(resulttype) else None
        if resulttype == "hits":
            return _collect([], shown)
        hrefs, local = select_page(self._files or [], int(page.offset), int(page.limit))
        if not hrefs:
            return _collect([], shown)
        duckdb = load_duckdb()
        scan = scan_files(hrefs, union_by_name=self._union_by_name)
        try:
            features = self._select_features(scan, "", "", replace(page, offset=local))
        except duckdb.BinderException:
            # The schema comes from the first file; when the files of the page
            # lack one of its columns, only the whole dataset fills it with NULL.
            features = self._select_features(self._scan, "", "", page)
        return _collect(features, shown)

    def get(self, identifier, **kwargs) -> dict:
        """Fetch a single feature by its identifier.

        The identifier is bound as a parameter, so nothing from the URL
        ever reaches the SQL text. It is compared twice. Against the column
        itself, DuckDB converts it to the column's type and pushes it into
        the scan as a constant, which lets it skip row groups by their
        statistics. As text, the match stays exact: ``2.0`` does not name
        the item ``2``, and an identifier that does not convert names none.

        With an id index, an id it lacks answers 404 without reading data,
        and an id it places in a file of the dataset reads only that file,
        pruned by the feature's bbox when the index gives one and the data
        has a covering column. Every file is read when the row names no
        file, a file outside the dataset or a file that cannot be read, and
        when the index cannot be read.

        Parameters
        ----------
        identifier
            The value of ``id_field`` that names the feature.
        **kwargs
            Ignored.

        Returns
        -------
        dict
            The feature as GeoJSON.
        """
        duckdb = load_duckdb()
        row = self._look_up(str(identifier))
        href = self._find_dataset_file(row.href) if row is not None and row.href else None
        if href is None:
            return self._get_from(self._scan, "", identifier)
        named = scan_files([href], union_by_name=self._union_by_name)
        overlap = self._overlap_clause(list(row.bbox)) if row.bbox else None
        try:
            if overlap:
                try:
                    return self._get_from(named, f" AND {overlap}", identifier)
                except ProviderItemNotFoundError:
                    # The index and the covering column may round one envelope
                    # to different precisions, and then the two do not meet.
                    pass
            return self._get_from(named, "", identifier)
        except duckdb.BinderException:
            # The schema comes from the first file; a file that lacks one of its
            # columns is read as part of the whole dataset, which fills it with NULL.
            return self._get_from(self._scan, "", identifier)
        except (duckdb.IOException, duckdb.HTTPException) as error:
            # A registry of another release names files the glob matches but
            # the store no longer holds. A timeout is a StoreTimeoutError instead.
            logger.warning(
                f"{href}, named by the id index, cannot be read; every file is read: {error}"
            )
            return self._get_from(self._scan, "", identifier)

    def _get_from(self, scan: str, clause: str, identifier) -> dict:
        """Fetch the feature ``identifier`` from ``scan``.

        Parameters
        ----------
        scan
            The DuckDB expression that reads the files.
        clause
            Further conditions, each led by `` AND ``, or an empty string.
        identifier
            The feature identifier.

        Returns
        -------
        dict
            The feature as GeoJSON.

        Raises
        ------
        ProviderItemNotFoundError
            No row has the identifier. The route answers 404.
        """
        columns = self._select_columns([])
        if self.id_field not in columns:
            columns = [self.id_field, *columns]
        projection = ", ".join(f'"{name}"' for name in columns)
        # The identifier itself is bound as a parameter, not interpolated;
        # only schema-derived column names, the quoted hrefs of `scan_files`
        # and the numbers of `_overlap_clause` reach the string.
        sql = (
            # ruff: ignore[hardcoded-sql-expression]
            f"SELECT {projection}, ST_AsGeoJSON({self._geometry_expression()}) "  # nosec B608
            f'FROM {scan} WHERE "{self.id_field}" = ? '
            f'AND CAST("{self.id_field}" AS VARCHAR) = ?{clause} LIMIT 1'
        )
        rows = self._rows(sql, [str(identifier), str(identifier)])
        if not rows:
            raise ProviderItemNotFoundError(f"no such item: {identifier}")
        return self._rows_to_features(rows, columns, skip_geometry=False)[0]
