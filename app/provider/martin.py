"""OGC API Tiles provider backed by martin, running in-process through martin-py.

`martin-py` is a PyO3 binding of the martin tile server
(https://martin.maplibre.org/). This module wraps it as a tile source of
the generic tile provider (:mod:`app.provider.tiles`), which serves the
tiles through pygeoapi's ``/collections/{id}/tiles`` routes.

martin generates tiles on request: GeoParquet data (a local file, or a
remote object, glob or prefix) is tiled by martin's DuckDB backend, GeoJSON
by its GeoJSON backend. PMTiles archives are also accepted;
``PMTilesProvider`` serves them through fastgeoapi's range cache instead.

Configuration::

    - type: tile
      name: app.provider.martin.MartinTilesProvider
      data: s3://fastgeoapi-demo/overture/transportation-lazio.parquet
      store_options: {region: auto, endpoint: fly.storage.tigris.dev}
      options:
        zoom: {min: 0, max: 14}
        schemes: [WebMercatorQuad]
        geometry_column: geometry      # GeoParquet only; default geom
        srid: 4326                     # GeoParquet only; default 4326
        layer_id: roads                # default: the file's stem
        worker_threads: 4              # martin's Tokio threads; default one per core
        cache_size_mb: 256             # martin's tile cache; 0 disables it
      format: {name: pbf, mimetype: application/vnd.mapbox-vector-tile}

The functions translating a provider definition into a martin config, and
:class:`MartinTilesConfig`, do not require martin-py.
"""

from __future__ import annotations

import dataclasses
import gzip
import os
import threading
from collections.abc import Mapping
from typing import Any, ClassVar, Literal
from urllib.parse import unquote, urlsplit

from pygeoapi.provider.base import ProviderGenericError
from pygeoapi.provider.tile import ProviderTileNotFoundError

from app.config.logging import create_logger
from app.provider.storage import is_remote
from app.provider.storage.factory import _for_obstore
from app.provider.tiles import TilesProvider
from app.tiles.contract import (
    VECTOR_MEDIA_TYPES,
    TileContent,
    TileOutsideError,
    TileSourceError,
    VectorLayer,
    data_type_for,
    format_parameter,
)
from app.tiles.sources import TileSourceContext

# martin-py is an optional extra. The config translation does not need it,
# so its absence is reported when MartinTiles is built, not at import.
try:
    import martin_py
except ModuleNotFoundError as error:
    if error.name not in ("martin_py", "martin_py._core"):
        raise
    martin_py = None

logger = create_logger("app.provider.martin")

# Part of the tile version: two martin releases may generate different tiles
# from the same data.
MARTIN_VERSION = martin_py.__version__ if martin_py is not None else None

INLINE_INFLATE_LIMIT = 256 * 1024
"""Compressed size, in bytes, above which ``atile`` decompresses in a worker thread."""

_DEFAULT_LAYER_ID = "tiles"

# TileJSON 3.0.0 defaults, used for the keys martin's TileJSON omits.
_DEFAULT_MIN_ZOOM = 0
_DEFAULT_MAX_ZOOM = 30
_DEFAULT_BOUNDS = (-180.0, -85.05112877980659, 180.0, 85.05112877980659)


# -- martin config from a provider definition -----------------------------------
# Pure functions: no I/O, no martin_py.

type MartinSourceKind = Literal["geojson", "pmtiles", "duckdb"]

DEFAULT_SRID = 4326
DEFAULT_GEOMETRY_COLUMN = "geom"
"""Same default as the GeoParquet feature provider (``app.provider.geoparquet``)."""


def _normalize_path(data: str) -> str:
    """Normalize a location for extension and glob checks.

    Parameters
    ----------
    data : str
        Path, URL, glob or prefix.

    Returns
    -------
    str
        ``data`` without its query string, in lower case.
    """
    return data.split("?", 1)[0].lower()


def detect_source_kind(data: str) -> MartinSourceKind | None:
    """Detect the martin source kind for ``data`` from its extension.

    A remote location that does not name a single object (a prefix or a
    glob) is treated as GeoParquet, the only kind martin reads from multiple
    files. A query string is ignored; the comparison is case-insensitive.

    Not supported: a remote prefix whose last segment contains a dot and
    has no trailing slash, such as ``s3://b/release/2026-09-23.1``. It is
    taken for an object with an unknown extension (see
    :func:`is_single_object`) and None is returned. Write such a prefix
    with a trailing slash: ``s3://b/release/2026-09-23.1/``.

    Parameters
    ----------
    data : str
        Path, URL, glob or prefix.

    Returns
    -------
    MartinSourceKind | None
        ``"geojson"`` for ``.geojson``/``.json``, ``"pmtiles"`` for
        ``.pmtiles``, ``"duckdb"`` for ``.parquet``/``.geoparquet``, a glob
        or a remote prefix; None for any other location.
    """
    path = _normalize_path(data)
    if path.endswith((".geojson", ".json")):
        return "geojson"
    if path.endswith(".pmtiles"):
        return "pmtiles"
    if path.endswith((".parquet", ".geoparquet")) or "*" in path:
        return "duckdb"
    if "://" in path and not is_single_object(data):
        # a bucket prefix, with or without its trailing slash
        return "duckdb"
    return None


def is_single_object(data: str) -> bool:
    """Check whether ``data`` names a single object rather than a glob or a directory.

    A location is a single object when it has no trailing slash, no glob
    characters (``*?[``) and an extension in its last segment:
    ``s3://b/places.parquet`` is an object, ``s3://b/theme=places`` a prefix.
    A prefix with a dot in its last segment (``s3://b/2026-09-23.1``) is
    therefore classified as an object; only a trailing slash marks it as a
    prefix.

    Not supported: a URL with a query string, such as
    ``https://host/roads.parquet?token=abc``. Its ``?`` counts as a glob
    character, so it is not a single object and its version is not
    followed: tiles are served without a version, and a replaced object is
    picked up only after a restart. The storage layer reading the version
    keeps the query string in the object key (``roads.parquet%3Ftoken=abc``)
    and would request a different object.

    Parameters
    ----------
    data : str
        Path, URL, glob or prefix.

    Returns
    -------
    bool
        True for a single object, False for a glob, prefix or directory.
    """
    if data.endswith("/") or any(char in data for char in "*?["):
        return False
    return "." in data.rpartition("/")[2]


def build_geoparquet_location(data: str) -> str:
    """Build the GeoParquet location for martin's DuckDB backend.

    martin passes the location to DuckDB's ``read_parquet``, which treats a
    remote directory URL as a single object and fails with 404. A remote
    location naming no file is therefore expanded to the recursive glob
    ``<prefix>/**/*.parquet``, as ``duckdb_.scan_expression`` does. Local
    paths, files and globs are returned unchanged.

    Files and globs are recognised as in :func:`detect_source_kind`: on the
    path without its query string, ignoring letter case. A file URL is
    returned exactly as given, query string included
    (``https://host/roads.parquet?token=abc``, ``s3://b/roads.PARQUET``).

    Not supported: a remote prefix with a query string, such as
    ``https://host/prefix/?token=abc``. The glob is appended after the
    query string, producing an invalid location. Moving it before the
    query would not help either, since a plain HTTP server offers no
    directory listing for DuckDB to expand the glob against.

    Parameters
    ----------
    data : str
        GeoParquet file, glob or directory.

    Returns
    -------
    str
        Value for the ``geoparquet`` key of a martin DuckDB source.
    """
    path = _normalize_path(data)
    if "://" not in data or path.endswith((".parquet", ".geoparquet")) or "*" in path:
        return data
    return f"{data.rstrip('/')}/**/*.parquet"


def derive_layer_id(data: str, fallback: str) -> str:
    """Derive a layer id from the file name in ``data``, without its extension.

    ``s3://bucket/overture/transportation-lazio.parquet`` yields
    ``transportation-lazio``. A directory, prefix or glob yields
    ``fallback``.

    Parameters
    ----------
    data : str
        Path, URL, glob or prefix.
    fallback : str
        Id returned when ``data`` names no single file.

    Returns
    -------
    str
        The file name's stem, or ``fallback``.
    """
    basename = data.split("://", 1)[-1].rstrip("/").rpartition("/")[2]
    stem, dot, _ = basename.rpartition(".")
    if not dot or not stem or data.endswith("/") or any(char in stem for char in "*?["):
        return fallback
    return stem


def translate_store_options(store_options: dict | None, data: str) -> dict[str, Any]:
    """Translate ``store_options`` into the object-store keys of a martin DuckDB source.

    ``store_options`` use DuckDB secret names (``key_id``, ``url_style``,
    ``use_ssl``...). martin expects object_store names
    (``access_key_id``, ``virtual_hosted_style_request``, an ``endpoint``
    URL) and builds the DuckDB S3 secret from them. The translation is
    ``_for_obstore``, shared with the obstore reader; it drops ``scope``,
    which martin does not accept. ``allow_http`` is added for an
    ``http://`` endpoint, which martin otherwise rejects.

    Parameters
    ----------
    store_options : dict | None
        Options in DuckDB secret names.
    data : str
        Data location; a virtual-hosted endpoint includes its bucket.

    Returns
    -------
    dict
        Keys to merge into the DuckDB source entry; empty for a local
        location or when ``store_options`` is empty.
    """
    if not store_options or "://" not in data:
        return {}
    options = _for_obstore(store_options, data)
    if str(options.get("endpoint", "")).startswith("http://"):
        options["allow_http"] = True
    return options


def build_duckdb_source(
    data: str,
    layer_id: str,
    *,
    geometry_column: str = DEFAULT_GEOMETRY_COLUMN,
    srid: int = DEFAULT_SRID,
    store_options: dict | None = None,
) -> dict[str, Any]:
    """Build one entry of martin's ``duckdb.sources`` list for GeoParquet data.

    Parameters
    ----------
    data : str
        GeoParquet file, glob or directory; see :func:`build_geoparquet_location`.
    layer_id : str
        Source id, also the vector layer name in the tiles.
    geometry_column : str
        Name of the geometry column.
    srid : int
        SRID of the geometries.
    store_options : dict | None
        Object-store options in DuckDB secret names; see
        :func:`translate_store_options`.

    Returns
    -------
    dict
        The source entry; it may contain credentials.
    """
    return {
        "geoparquet": build_geoparquet_location(data),
        "layer_id": layer_id,
        "geometry_column": geometry_column,
        "srid": srid,
        **translate_store_options(store_options, data),
    }


def build_source_config(
    kind: MartinSourceKind,
    data: str,
    source_id: str,
    *,
    geometry_column: str = DEFAULT_GEOMETRY_COLUMN,
    srid: int = DEFAULT_SRID,
    store_options: dict | None = None,
    cache_size_mb: int | None = None,
) -> dict[str, Any]:
    """Build a martin config with ``data`` as its only source, ``source_id``.

    Parameters
    ----------
    kind : MartinSourceKind
        Source kind, as returned by :func:`detect_source_kind`.
    data : str
        Data location.
    source_id : str
        Source id; martin also uses it as the vector layer name.
    geometry_column : str
        Name of the geometry column; ``duckdb`` sources only.
    srid : int
        SRID of the geometries; ``duckdb`` sources only.
    store_options : dict | None
        Object-store options in DuckDB secret names; ``duckdb`` sources only.
    cache_size_mb : int | None
        Size of martin's in-memory tile cache in MB; None keeps martin's
        default, 0 disables the cache.

    Returns
    -------
    dict
        Config accepted by ``martin_py.TileServer.from_dict``. It may
        contain credentials.
    """
    config: dict[str, Any]
    match kind:
        case "geojson":
            config = {"geojson": {"sources": {source_id: data}}}
        case "pmtiles":
            config = {"pmtiles": {"sources": {source_id: data}}}
        case "duckdb":
            source = build_duckdb_source(
                data,
                source_id,
                geometry_column=geometry_column,
                srid=srid,
                store_options=store_options,
            )
            config = {"duckdb": {"sources": [source]}}
    if cache_size_mb is not None:
        config["cache"] = {"size_mb": cache_size_mb}
    return config


# -- tile source and provider ------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class MartinTilesConfig:
    """Validated martin settings for one tile source.

    Attributes
    ----------
    data : str
        Data location.
    kind : MartinSourceKind
        Source kind, see :func:`detect_source_kind`.
    layer_id : str
        Source id and vector layer name.
    geometry_column : str
        Geometry column of GeoParquet data.
    srid : int
        SRID of GeoParquet data.
    worker_threads : int | None
        Threads of martin's Tokio runtime; None for one per core.
    cache_size_mb : int | None
        Size of martin's tile cache in MB; None for martin's default.
    store_options : dict | None
        Object-store options in DuckDB secret names. Excluded from
        ``repr`` because it may contain credentials.
    """

    data: str
    kind: MartinSourceKind
    layer_id: str
    geometry_column: str = DEFAULT_GEOMETRY_COLUMN
    srid: int = DEFAULT_SRID
    worker_threads: int | None = None
    cache_size_mb: int | None = None
    store_options: dict[str, Any] | None = dataclasses.field(default=None, repr=False)

    def __post_init__(self) -> None:
        """Validate the values martin would otherwise reject only when the server is built.

        Raises
        ------
        ProviderGenericError
            When ``worker_threads`` is below 1, ``cache_size_mb`` is
            negative or ``layer_id`` is blank.
        """
        if self.worker_threads is not None and self.worker_threads < 1:
            raise ProviderGenericError(user_msg="option worker_threads must be at least 1")
        if self.cache_size_mb is not None and self.cache_size_mb < 0:
            raise ProviderGenericError(user_msg="option cache_size_mb cannot be negative")
        if not self.layer_id.strip():
            raise ProviderGenericError(user_msg="option layer_id cannot be empty")

    @classmethod
    def create_from_context(cls, context: TileSourceContext) -> MartinTilesConfig:
        """Create the config from a tile source context.

        Validation errors are raised as ``ProviderGenericError`` by
        :meth:`create_from_parts`.

        Parameters
        ----------
        context : TileSourceContext
            Context holding the provider's ``data``, ``options`` and
            ``store_options``.

        Returns
        -------
        MartinTilesConfig
            The validated config.
        """
        return cls.create_from_parts(context.data, context.options, context.store_options)

    @classmethod
    def create_from_provider_def(cls, provider_def: dict) -> MartinTilesConfig:
        """Create the config from a pygeoapi tile provider definition, without a provider.

        A definition without ``data`` raises ``KeyError``; validation errors
        are raised as ``ProviderGenericError`` by :meth:`create_from_parts`.

        Parameters
        ----------
        provider_def : dict
            A ``providers`` entry of a pygeoapi resource: ``data``, and
            optionally ``options`` and ``store_options``.

        Returns
        -------
        MartinTilesConfig
            The validated config.
        """
        return cls.create_from_parts(
            provider_def["data"],
            provider_def.get("options") or {},
            provider_def.get("store_options"),
        )

    @classmethod
    def create_from_parts(
        cls, data: str, options: Mapping[str, Any], store_options: Mapping[str, Any] | None
    ) -> MartinTilesConfig:
        """Create the config from a provider's ``data``, ``options`` and ``store_options``.

        Missing options take their defaults: ``layer_id`` from
        :func:`derive_layer_id`, ``geometry_column`` ``geom``, ``srid`` 4326.

        Parameters
        ----------
        data : str
            Data location.
        options : Mapping
            Provider options; ``layer_id``, ``geometry_column``, ``srid``,
            ``worker_threads`` and ``cache_size_mb`` are read, others ignored.
        store_options : Mapping | None
            Object-store options in DuckDB secret names; copied.

        Returns
        -------
        MartinTilesConfig
            The validated config.

        Raises
        ------
        ProviderGenericError
            When martin has no source kind for ``data``, or an option has
            an invalid type or value.
        """
        kind = detect_source_kind(data)
        if kind is None:
            raise ProviderGenericError(
                user_msg=(
                    f"martin cannot tile {data}: give a GeoParquet, GeoJSON or PMTiles location"
                )
            )
        try:
            return cls(
                data=data,
                kind=kind,
                layer_id=str(options.get("layer_id") or derive_layer_id(data, _DEFAULT_LAYER_ID)),
                geometry_column=str(options.get("geometry_column", DEFAULT_GEOMETRY_COLUMN)),
                srid=int(options.get("srid", DEFAULT_SRID)),
                worker_threads=_parse_optional_int(options.get("worker_threads")),
                cache_size_mb=_parse_optional_int(options.get("cache_size_mb")),
                store_options=dict(store_options) if store_options else None,
            )
        except (TypeError, ValueError) as error:
            raise ProviderGenericError(user_msg=f"invalid martin option: {error}") from None

    def build_martin_config(self) -> dict[str, Any]:
        """Build the martin config for this source.

        Returns
        -------
        dict
            Config accepted by ``martin_py.TileServer.from_dict``; see
            :func:`build_source_config`. It may contain credentials.
        """
        return build_source_config(
            self.kind,
            self.data,
            self.layer_id,
            geometry_column=self.geometry_column,
            srid=self.srid,
            store_options=self.store_options,
            cache_size_mb=self.cache_size_mb,
        )


def _parse_optional_int(value: Any) -> int | None:
    """Convert ``value`` to int, keeping None.

    ``int()`` raises ``TypeError`` or ``ValueError`` for a value it cannot
    convert.

    Parameters
    ----------
    value : Any
        Value to convert, or None.

    Returns
    -------
    int | None
        ``int(value)``, or None when ``value`` is None.
    """
    return None if value is None else int(value)


@dataclasses.dataclass(frozen=True)
class _LoadedServer:
    """A martin ``TileServer`` with the data version it was built from.

    martin resolves its sources (opens files, reads schemas) once, when the
    server is built, so a server keeps serving the data as it was then.

    Attributes
    ----------
    server : martin_py.TileServer
        The built server.
    source_id : str
        Id of the server's only source.
    data_version : str | None
        Version of the data at build time; None when unknown.
    """

    server: martin_py.TileServer
    source_id: str
    data_version: str | None


class MartinTiles:
    """Tile source generating tiles with martin from one dataset.

    Implements the :class:`app.tiles.contract.TileSource` protocol.

    Construction performs no I/O. The martin ``TileServer`` is built on the
    first read, because building it resolves the source: it opens the data
    and reads its schema. A lock makes concurrent first reads share a
    single build.

    The data version is followed when ``data`` is a single object: a local
    file (size and mtime) or a remote object read through the range cache
    (ETag). When the version changes, the server is rebuilt, so tiles and
    their version always refer to the same data. A glob, a prefix, or a
    remote object without the range cache has no version: the server is
    built once and data changes require a restart.

    Attributes
    ----------
    format : str
        Tile source format name, ``"martin"``.
    config : MartinTilesConfig
        The validated configuration.
    """

    format = "martin"

    def __init__(self, context: TileSourceContext) -> None:
        """Validate the configuration and check that martin-py is installed.

        An invalid configuration raises ``ProviderGenericError`` from
        :meth:`MartinTilesConfig.create_from_parts`.

        Parameters
        ----------
        context : TileSourceContext
            Provider data, options and store options, plus the range cache
            accessor (``cached``) and the worker-thread runner (``offload``).

        Raises
        ------
        ImportError
            When the ``martin`` extra is not installed.
        """
        if martin_py is None:
            raise ImportError(
                "the martin tile provider needs the 'martin' extra: uv sync --extra martin"
            )
        self._context = context
        self.config = MartinTilesConfig.create_from_context(context)
        self._follows_version = is_single_object(context.data)
        self._loaded: _LoadedServer | None = None
        self._loading = threading.Lock()

    # -- data version ----------------------------------------------------------------

    def read_data_version(self) -> str | None:
        """Read the data version, identical across processes.

        Local files are versioned by size and mtime, remote objects by the
        ETag held in the range cache. Any exception raised while reading a
        remote version is caught and disables version following until the
        process restarts, with no retry (see :meth:`_stop_following_version`).

        Returns
        -------
        str | None
            The version; None when the data has no version, the file is
            missing, the range cache is disabled or the version cannot be
            read.
        """
        if not self._follows_version:
            return None
        if not is_remote(self.config.data):
            return self._read_local_version()
        try:
            cached = self._context.cached()
            return None if cached is None else _compute_object_version(cached.meta())
        except Exception as error:
            return self._stop_following_version(error)

    async def aread_data_version(self) -> str | None:
        """Read the data version without blocking the event loop.

        The remote version is the range cache's current metadata, returned
        without waiting for its background revalidation. Exceptions are
        handled as in :meth:`read_data_version`.

        Returns
        -------
        str | None
            Same as :meth:`read_data_version`.
        """
        if not self._follows_version:
            return None
        if not is_remote(self.config.data):
            # one stat call: cheaper than dispatching to a worker thread
            return self._read_local_version()
        try:
            cached = self._context.cached()
            if cached is None:
                return None
            return _compute_object_version(await cached.ameta_without_waiting())
        except Exception as error:
            return self._stop_following_version(error)

    def _stop_following_version(self, error: Exception) -> None:
        """Disable version following for the lifetime of this source and log a warning.

        The version only serves to detect a replaced object and to build
        tile ETags. martin reads the data with its own reader, which can
        succeed where the range cache fails (for example a store option the
        cache's store rejects, or a bucket that forbids HEAD requests), so
        tiles keep being served, without a version.

        The change is permanent: there is no retry, so a single transient
        failure (a network error, a timeout) also stops version following
        until the process restarts. Until then a replaced object is not
        picked up and tiles carry no version.

        Parameters
        ----------
        error : Exception
            The exception raised while reading the version; logged.
        """
        self._follows_version = False
        logger.warning(
            f"martin serves {self.config.data} without following its version, which "
            f"cannot be read ({type(error).__name__}: {error}); a replaced object is "
            "seen after a restart"
        )

    def _read_local_version(self) -> str | None:
        """Read a local file's version from its size and modification time.

        A ``file://`` URL is reduced to its percent-decoded path
        (``file:///data/my%20roads.parquet`` -> ``/data/my roads.parquet``).
        A plain path is used as is, since ``%`` may be part of a file name.

        Returns
        -------
        str | None
            ``"<size>:<mtime_ns>"``; None when the file cannot be stat'ed.
        """
        data = self.config.data
        path = unquote(urlsplit(data).path) if "://" in data else data
        try:
            stat = os.stat(path)
        except OSError:
            # building the server reports the missing file
            return None
        return f"{stat.st_size}:{stat.st_mtime_ns}"

    # -- martin server ---------------------------------------------------------------

    def _ensure_server(self, data_version: str | None) -> _LoadedServer:
        """Return the server for ``data_version``, building it when absent or stale.

        Blocking: building a server resolves the source, which reads the
        data. Double-checked locking ensures only one thread builds. Build
        failures raise ``TileSourceError`` from :meth:`_load_server`.

        A failed build is not remembered: the next call tries again. While
        the data cannot be loaded, every request therefore waits for the
        lock and repeats the build, one at a time, which for remote data
        can take several seconds per request. Serving resumes on its own
        once a build succeeds. Not handled: there is no backoff or cached
        failure.

        Parameters
        ----------
        data_version : str | None
            Current data version; None keeps any existing server.

        Returns
        -------
        _LoadedServer
            The current server.
        """
        loaded = self._loaded
        if loaded is not None and not self._is_stale(loaded, data_version):
            return loaded
        with self._loading:
            loaded = self._loaded
            if loaded is None or self._is_stale(loaded, data_version):
                loaded = self._loaded = self._load_server(data_version)
        return loaded

    @staticmethod
    def _is_stale(loaded: _LoadedServer, data_version: str | None) -> bool:
        """Check whether ``loaded`` was built from a version other than ``data_version``.

        Parameters
        ----------
        loaded : _LoadedServer
            The existing server.
        data_version : str | None
            Current data version.

        Returns
        -------
        bool
            True when the versions differ; False when they match or
            ``data_version`` is None (unknown).
        """
        return data_version is not None and loaded.data_version != data_version

    def _load_server(self, data_version: str | None) -> _LoadedServer:
        """Build a martin ``TileServer`` for the configured source.

        Parameters
        ----------
        data_version : str | None
            Data version to record with the server.

        Returns
        -------
        _LoadedServer
            The new server, its source id and ``data_version``.

        Raises
        ------
        TileSourceError
            When martin cannot load the source, or resolves a number of
            sources other than one. martin's error message may include
            storage paths or credentials, so it is logged and not
            propagated.
        """
        try:
            server = martin_py.TileServer.from_dict(
                self.config.build_martin_config(), worker_threads=self.config.worker_threads
            )
        except martin_py.MartinError as error:
            logger.warning(f"martin could not load {self.config.data}: {error}")
            raise TileSourceError(f"martin could not load {self.config.data}") from None
        sources = server.list_sources()
        if len(sources) != 1:
            raise TileSourceError(
                f"martin resolved {len(sources)} sources from {self.config.data}, expected one"
            )
        logger.info(f"martin loaded {self.config.data} as {sources[0]!r} (version {data_version})")
        return _LoadedServer(server, sources[0], data_version)

    async def _aensure_server(self) -> _LoadedServer:
        """Return the current server, building it in a worker thread when absent or stale.

        Build failures raise ``TileSourceError`` from :meth:`_load_server`.

        Returns
        -------
        _LoadedServer
            The current server.
        """
        data_version = await self.aread_data_version()
        loaded = self._loaded
        if loaded is not None and not self._is_stale(loaded, data_version):
            return loaded
        # _ensure_server blocks while it builds the server
        return await self._context.offload(self._ensure_server, data_version)

    # -- TileSource protocol ---------------------------------------------------------

    def content(self) -> TileContent:
        """Describe the source from martin's TileJSON and catalog entry.

        Returns
        -------
        TileContent
            Zoom range, bounds, center, media type and vector layers.

        Raises
        ------
        TileSourceError
            When martin cannot produce the TileJSON (the detail is logged),
            or, from :meth:`_load_server`, when the server cannot be built.
        """
        loaded = self._ensure_server(self.read_data_version())
        try:
            tilejson = loaded.server.tilejson(loaded.source_id)
            content_type = loaded.server.catalog()[loaded.source_id].get("content_type")
        except martin_py.MartinError as error:
            logger.warning(f"martin could not describe {self.config.data}: {error}")
            raise TileSourceError(f"martin could not describe {self.config.data}") from None
        return self._describe_content(tilejson, content_type)

    async def acontent(self) -> TileContent:
        """Describe the source as :meth:`content` does, in a worker thread.

        Raises the same exceptions as :meth:`content`.

        Returns
        -------
        TileContent
            Same as :meth:`content`.
        """
        return await self._context.offload(self.content)

    def tile(self, z: int, x: int, y: int) -> bytes | None:
        """Generate tile ``z/x/y``, decompressed.

        martin's exceptions are converted by :meth:`_map_tile_error` into
        ``TileOutsideError`` or ``TileSourceError``; a server that cannot be
        built raises ``TileSourceError``.

        Parameters
        ----------
        z : int
            Zoom level.
        x : int
            Tile column.
        y : int
            Tile row.

        Returns
        -------
        bytes | None
            The decompressed tile; None when the tile holds no data.
        """
        loaded = self._ensure_server(self.read_data_version())
        try:
            data, _, encoding = loaded.server.get_tile(loaded.source_id, z, x, y)
        except Exception as error:
            raise self._map_tile_error(error, z, x, y) from None
        return _inflate_tile(data, encoding) if data else None

    async def atile(self, z: int, x: int, y: int) -> bytes | None:
        """Generate tile ``z/x/y`` as :meth:`tile` does, without blocking the event loop.

        martin generates the tile on its own Tokio runtime. Tiles larger
        than :data:`INLINE_INFLATE_LIMIT` compressed bytes are decompressed
        in a worker thread. Raises the same exceptions as :meth:`tile`.

        Parameters
        ----------
        z : int
            Zoom level.
        x : int
            Tile column.
        y : int
            Tile row.

        Returns
        -------
        bytes | None
            The decompressed tile; None when the tile holds no data.
        """
        loaded = await self._aensure_server()
        try:
            data, _, encoding = await loaded.server.aget_tile(loaded.source_id, z, x, y)
        except Exception as error:
            raise self._map_tile_error(error, z, x, y) from None
        if not data:
            return None
        if encoding and len(data) > INLINE_INFLATE_LIMIT:
            return await self._context.offload(_inflate_tile, data, encoding)
        return _inflate_tile(data, encoding)

    def _map_tile_error(self, error: Exception, z: int, x: int, y: int) -> Exception:
        """Map an exception raised by martin for tile ``z/x/y`` to a tile contract error.

        The classification follows martin's own HTTP server. An invalid
        request (``TileRequestError`` or ``ValueError``: zoom outside the
        source's range, coordinate outside the tile matrix) is a tile
        outside the data. Any other exception is a source failure, logged
        with its original message, which may include storage paths or
        credentials, and returned with a generic one. A source failure is
        never reported as a missing tile, so outages remain visible.

        Parameters
        ----------
        error : Exception
            The exception raised by martin.
        z, x, y : int
            Tile coordinates, for the log and the message.

        Returns
        -------
        Exception
            :class:`TileOutsideError` for an invalid request,
            :class:`TileSourceError` otherwise. Returned, not raised.
        """
        if isinstance(error, (martin_py.TileRequestError, ValueError)):
            return TileOutsideError(str(error))
        logger.error(
            f"martin could not cut tile {z}/{x}/{y} of {self.config.data}: "
            f"{type(error).__name__}: {error}"
        )
        return TileSourceError(f"martin could not cut tile {z}/{x}/{y}")

    def _describe_content(self, tilejson: dict[str, Any], content_type: str | None) -> TileContent:
        """Convert martin's TileJSON into a :class:`TileContent`.

        Keys missing from the TileJSON take the TileJSON 3.0.0 defaults; a
        missing center is the middle of the bounds at the minimum zoom.
        Vector layers without an ``id`` are skipped.

        Parameters
        ----------
        tilejson : dict
            TileJSON returned by ``TileServer.tilejson``.
        content_type : str | None
            Media type from martin's catalog; used only when the provider
            configures none.

        Returns
        -------
        TileContent
            The source description.
        """
        media_type = self._context.media_type or content_type or VECTOR_MEDIA_TYPES[0]
        low = int(tilejson.get("minzoom", _DEFAULT_MIN_ZOOM))
        high = int(tilejson.get("maxzoom", _DEFAULT_MAX_ZOOM))
        west, south, east, north = (float(i) for i in tilejson.get("bounds", _DEFAULT_BOUNDS))
        center = tilejson.get("center") or [(west + east) / 2, (south + north) / 2, low]
        return TileContent(
            data_type=data_type_for(media_type, self._context.dem),
            media_type=media_type,
            format_parameter=format_parameter(media_type),
            min_zoom=low,
            max_zoom=high,
            bounds=(west, south, east, north),
            center=(float(center[0]), float(center[1]), int(center[2] if len(center) > 2 else low)),
            name=tilejson.get("name"),
            description=tilejson.get("description"),
            attribution=tilejson.get("attribution"),
            layers=tuple(
                VectorLayer(
                    id=layer["id"],
                    description=layer.get("description"),
                    minzoom=layer.get("minzoom"),
                    maxzoom=layer.get("maxzoom"),
                    fields=layer.get("fields") or {},
                )
                for layer in tilejson.get("vector_layers", [])
                if "id" in layer
            ),
            tile_size=tilejson.get("tileSize"),
            dem=self._context.dem,
        )


def _compute_object_version(meta: Any) -> str:
    """Compute an object's version from its metadata.

    Parameters
    ----------
    meta : Any
        Object metadata with ``etag``, ``size`` and ``last_modified``
        attributes, such as the range cache's.

    Returns
    -------
    str
        The ETag, or ``"<size>:<last_modified ISO 8601>"`` without one.
    """
    if meta.etag:
        return meta.etag
    modified = meta.last_modified.isoformat() if meta.last_modified is not None else ""
    return f"{meta.size}:{modified}"


def _inflate_tile(data: bytes, encoding: str | None) -> bytes:
    """Decompress tile bytes according to their content encoding.

    Corrupt gzip data raises ``gzip.BadGzipFile`` or ``zlib.error``.

    Parameters
    ----------
    data : bytes
        Tile bytes as returned by martin.
    encoding : str | None
        Content encoding reported by martin: None, ``identity`` or ``gzip``.

    Returns
    -------
    bytes
        The decompressed tile.

    Raises
    ------
    TileSourceError
        For an encoding other than ``identity`` or ``gzip``.
    """
    if not encoding or encoding == "identity":
        return data
    if encoding == "gzip":
        return gzip.decompress(data)
    raise TileSourceError(f"martin sent tiles encoded as {encoding}, which is not supported")


class MartinTilesProvider(TilesProvider):
    """Tile provider generating tiles with martin from GeoParquet, GeoJSON or PMTiles data.

    The configuration is described in the module docstring.
    """

    source_builder: ClassVar = MartinTiles
    source: MartinTiles

    def get_layer(self):
        """Return the layer name.

        Returns
        -------
        str
            The martin source id, which is also the vector layer name in
            the tiles.
        """
        return self.source.config.layer_id

    async def aget_version(self, layer=None, tileset=None, z=None, y=None, x=None, format_=None):
        """Compute the version of tile ``z/x/y``.

        The version joins the data version, a digest of the provider
        definition and the martin-py release, since a different release may
        generate different tiles from the same data.

        Parameters
        ----------
        layer, tileset, format_
            Unused: the provider has one layer, one tileset scheme and one
            format, all covered by the definition digest.
        z, y, x : Any
            Tile coordinates, checked against the configured limits.

        Returns
        -------
        str | None
            ``"<data version>|<definition digest>|martin-<version>"``; None
            when the data has no version (see :class:`MartinTiles`) or the
            tile is outside the configured limits.
        """
        try:
            self._check_limits(z, x, y)
        except ProviderTileNotFoundError:
            return None
        data = await self.source.aread_data_version()
        if data is None:
            return None
        return f"{data}|{self.definition_digest()}|martin-{MARTIN_VERSION}"
