"""OGC API Maps drawn with MapLibre: MapLibre styles, MapLibre Native.

The provider composes the parts of :mod:`app.provider.maps` with a
:class:`~app.maps.queue.RenderQueue` and MapLibre's styles. Its source
comes from the registry of :mod:`app.maps.sources`, and its default
renderer is MapLibre Native through the mlnative fork, which reads the
data itself, through the URL the style carries.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.metadata
import json
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from functools import lru_cache
from typing import Any

from pygeoapi.provider.base import BaseProvider, ProviderGenericError

from app.config.logging import create_logger
from app.interfaces.ogc import OGC_CRS_WEB_MERCATOR
from app.interfaces.providers import (
    DecodedMapRequestParameters,
    MapCapabilities,
    MapFormat,
    MapLimits,
    MapParameters,
    NotRenderedMap,
    RenderedMap,
)
from app.maps.contract import MapRequest, MapSource, MapStyles
from app.maps.queue import RenderQueue
from app.maps.sources import ObjectUrl, SourceContext
from app.provider.base import AsyncProviderMixin, StorageBackedMixin
from app.provider.maps import (
    MapParameterError,
    MapStyleNotFoundError,
    MapTooLargeError,
    StyleDocuments,
    build_map_request,
    build_object_url,
    build_renderer,
    build_styles,
    check_definition,
    decode_pygeoapi_map_arguments,
    draw_map,
    raise_not_rendered_map,
    render_limit,
)
from app.provider.storage.base import ObjectMeta
from app.provider.storage.loopback import (
    SOURCES,
    RangeServer,
    ensure_range_server,
)

logger = create_logger("app.provider.maplibre")

_drawn_meta: ContextVar[ObjectMeta | None] = ContextVar("drawn_meta", default=None)
"""The version of the archive the map being built reads; None outside a map."""


@lru_cache(maxsize=1)
def get_renderer_version() -> str:
    """The version of the installed mlnative, or ``none`` without it."""
    try:
        return importlib.metadata.version("mlnative")
    except importlib.metadata.PackageNotFoundError:
        return "none"


def digest_style(style: dict[str, Any], source_id: str) -> str:
    """A digest of a style as the renderer gets it, without the address of the collection's data.

    That address names this process's loopback server, with its port and
    token, or a presigned URL. It differs between processes that draw the
    same version of the data, and the map's version already holds the
    data's.
    """
    style = deepcopy(style)
    source = style.get("sources", {}).get(source_id)
    if isinstance(source, dict):
        source.pop("url", None)
        source.pop("tiles", None)
    document = json.dumps(style, sort_keys=True, default=str)
    return hashlib.sha256(document.encode()).hexdigest()[:16]


DEFAULTS: dict[str, Any] = {
    # The collection page of pygeoapi asks for an image as wide as its map.
    "max_size": 2048,
    "queue": 8,
    "timeout": 30,
    # Seconds a render may go on after its map answered 504; four times
    # the timeout when unset.
    "render_limit": None,
    "max_rss_mb": 600,
    "sign_ttl": 3600,
    "styles": {},
    "default_style": None,
    # The name the styles give the collection's source in their `sources`.
    "style_source": "archive",
    # For data in a public bucket: the https address the renderer reads it at.
    "data_url": None,
    "range_cache": True,
    # The elevation encoding of a raster archive: terrarium or mapbox.
    "dem": None,
    "renderer": "app.maps.mlnative.create_renderer",
    # The styles go with the renderer: MapLibre styles for MapLibre Native.
    "style_factory": "app.maps.styles.create_maplibre_styles",
}


class MapLibreMapProvider(AsyncProviderMixin, StorageBackedMixin, BaseProvider):
    """A map provider drawn with MapLibre styles by MapLibre Native."""

    THREAD_SAFE = True
    native_async = True

    def __init__(self, provider_def: dict) -> None:
        """Read the options; no I/O happens until the first map."""
        super().__init__(provider_def)
        self.options = {**DEFAULTS, **(provider_def.get("options") or {})}
        self._source_format = check_definition(provider_def, self.options)
        self._map_styles: MapStyles | None = None
        self._range_server: RangeServer | None = None
        self._queue = RenderQueue(
            lambda: build_renderer(self.options),
            size=int(self.options["queue"]),
            timeout=float(self.options["timeout"]),
            render_limit=render_limit(self.options),
        )

    @property
    def limits(self) -> MapLimits:
        """The limits of the drawn maps: ``max_size`` on both sides, no limit on the area."""
        size = int(self.options["max_size"])
        return MapLimits(
            max_width=size,
            max_height=size,
            max_pixels=None,
        )

    @property
    def capabilities(self) -> MapCapabilities:
        """Web Mercator, PNG and the configured styles of the drawn maps."""
        return MapCapabilities(
            crs=(OGC_CRS_WEB_MERCATOR,),
            default_crs=OGC_CRS_WEB_MERCATOR,
            formats=(MapFormat.PNG,),
            styles=tuple(self.list_style_names()),
        )

    @property
    def renderer_is_built(self) -> bool:
        """Whether a renderer is currently alive."""
        return self._queue.renderer_is_built

    @property
    def waiting(self) -> int:
        """How many maps are being drawn or are waiting for the renderer."""
        return self._queue.waiting

    def list_style_names(self) -> list[str]:
        """The configured style names."""
        return sorted(self.options["styles"])

    def check_map_parameters(self, parameters: DecodedMapRequestParameters) -> MapParameters:
        """Check the parameters of a map request against this provider's configuration.

        Maps are drawn in Web Mercator, as PNG, in one of the configured
        styles, and neither side may exceed ``max_size``. A map whose request
        includes no size is 500 by 300 pixels, and its background is
        transparent unless the request includes ``transparent=false``. The
        bbox is accepted as decoded: drawing clamps it to the bounds of Web
        Mercator. Vendor parameters are accepted and do not change the map.

        Parameters
        ----------
        parameters
            The decoded parameters of the map request.

        Returns
        -------
        MapParameters
            The parameters that :meth:`arender_map` and :meth:`aget_version`
            receive.

        Raises
        ------
        MapStyleNotFoundError
            When the style is not one of the configured styles.
        MapTooLargeError
            When the width or the height exceeds ``max_size``.
        MapParameterError
            When the CRS is not Web Mercator, the format is not PNG, or the
            width or the height is not a positive integer.
        """
        capabilities = self.capabilities
        if parameters.style is not None and parameters.style not in capabilities.styles:
            raise MapStyleNotFoundError(user_msg=f"style {parameters.style} not found")
        # pygeoapi's get_uri lowercases a CRS URI before it calls query.
        if parameters.crs.lower() != OGC_CRS_WEB_MERCATOR.lower():
            raise MapParameterError(user_msg=f"maps are drawn in {OGC_CRS_WEB_MERCATOR} only")
        format_ = parameters.format_ or capabilities.formats[0]
        if format_ not in capabilities.formats:
            raise MapParameterError(user_msg="maps are drawn as png only")
        width = 500 if parameters.width is None else parameters.width
        height = 300 if parameters.height is None else parameters.height
        if width < 1 or height < 1:
            raise MapParameterError(user_msg="width and height must be at least 1")
        max_size = int(self.options["max_size"])
        if width > max_size or height > max_size:
            raise MapTooLargeError(user_msg=f"width and height must be at most {max_size}")
        return MapParameters(
            style=parameters.style,
            bbox=parameters.bbox,
            vertical_extent=parameters.vertical_extent,
            width=width,
            height=height,
            crs=OGC_CRS_WEB_MERCATOR,
            transparent=True if parameters.transparent is None else parameters.transparent,
            format_=format_,
            datetime_=parameters.datetime_,
            subsets=parameters.subsets,
            vendor_params=parameters.vendor_params,
        )

    def _locate_object(self) -> ObjectUrl:
        cached, server = self.cached_ranges, self._range_server
        if cached is not None and server is not None:
            # The renderer reads the object through this process, by version:
            # the one the map being built pinned, or the one known last.
            return ObjectUrl(
                resolver=lambda: server.url_for(
                    cached, _drawn_meta.get() or cached.known_meta() or cached.meta()
                )
            )
        return build_object_url(
            self.provider_def["data"],
            public_url=self.options["data_url"],
            sign=lambda ttl: self.signed_url(ttl),
            ttl=timedelta(seconds=self.options["sign_ttl"]),
        )

    def _build_source(self) -> MapSource:
        cached = self.cached_ranges
        context = SourceContext(
            data=self.provider_def["data"],
            options=self.options,
            location=self._locate_object,
            ranges=(
                (lambda: cached.at(cached.meta()).read)
                if cached is not None
                else (lambda: self.byte_ranges().read)
            ),
        )
        return self._source_format.build(context)

    def _load_styles(self) -> MapStyles:
        if self._map_styles is None:
            documents = StyleDocuments(
                self.options["styles"], self.provider_def.get("store_options")
            )
            self._map_styles = build_styles(self._build_source(), documents, self.options)
        return self._map_styles

    def _build_request(self, parameters: MapParameters) -> MapRequest:
        return build_map_request(
            lambda name, transparent: self._load_styles().style(name, transparent),
            max_size=int(self.options["max_size"]),
            style=parameters.style,
            bbox=parameters.bbox,
            width=parameters.width,
            height=parameters.height,
            crs=parameters.crs,
            transparent=parameters.transparent,
            format_=parameters.format_,
        )

    def _compute_drawn_version(self, parameters: MapParameters) -> str:
        return self._digest_request(self._build_request(parameters))

    def _digest_request(self, request: MapRequest) -> str:
        drawn = digest_style(request.style, self.options["style_source"])
        return f"{drawn}|{get_renderer_version()}"

    async def aget_version(self, parameters: MapParameters) -> str | None:
        """Get the version of the drawn map, without drawing it.

        It joins the archive's version, the definition's digest, the digest
        of the style the renderer would get and the renderer's version. The
        request is built as :meth:`arender_map` builds it, so a map that
        :meth:`arender_map` refuses raises the same error here.

        Parameters
        ----------
        parameters
            The checked parameters of the map.

        Returns
        -------
        str or None
            The version, or None when the archive's version is unknown.
        """
        data = await self.adata_version()
        if data is None:
            return None
        if self.cached_ranges is not None:
            # The style names the loopback server, which has an address only once started.
            self._range_server = await ensure_range_server()
        # In a thread, as in arender_map: the first call reads the style documents and the source.
        drawn = await self.run_sync(self._compute_drawn_version, parameters)
        return f"{data}|{self.definition_digest()}|{drawn}"

    async def arender_map(self, parameters: MapParameters) -> RenderedMap | NotRenderedMap:
        """Draw the map, or tell why the renderer cannot draw it now.

        :func:`~app.provider.maps.build_map_request` checks its parameters, and its
        render waits in the :class:`~app.maps.queue.RenderQueue`. An archive
        has no time and no other dimension, so ``datetime_`` and ``subsets``
        change nothing.

        A map read through the range cache reads the version of the archive
        known when it starts, and carries that version even when a newer one
        arrives while it is drawn. A local file is read unpinned: its version
        is read again once the map is drawn, and a map whose file changed in
        between carries no version.

        Parameters
        ----------
        parameters
            The checked parameters of the map.

        Returns
        -------
        RenderedMap or NotRenderedMap
            The PNG and the version :meth:`aget_version` gives for it; or a
            503 when the queue is full, and a 504 when the render runs out
            of time.
        """
        cached = self.cached_ranges
        meta = None
        if cached is not None:
            self._range_server = await ensure_range_server()
            # Registered only once the version is known: until then, on a reload,
            # the provider this one replaces keeps serving the maps it is drawing.
            # Past the TTL the map draws the version it knows and the HEAD runs behind.
            meta = await cached.ameta_without_waiting()
            SOURCES.register(cached)
        token = _drawn_meta.set(meta)
        try:
            # In a thread: at the first map the styles read their documents and
            # the source. The thread gets a copy of the context, and the style
            # points at the pinned version.
            request = await self.run_sync(self._build_request, parameters)
        finally:
            _drawn_meta.reset(token)
        data = meta.etag if meta is not None else await self._read_data_version()
        version = (
            None
            if data is None
            else f"{data}|{self.definition_digest()}|{self._digest_request(request)}"
        )
        drawn = await draw_map(self._queue, request, version=version)
        if meta is None and data is not None and isinstance(drawn, RenderedMap):
            # Nothing pins the reads of a local file: if it changed while the map
            # waited or was drawn, the image may hold either version, and gets none.
            if await self._read_data_version() != data:
                return replace(drawn, version=None)
        return drawn

    async def _read_data_version(self) -> str | None:
        try:
            return await self.adata_version()
        except Exception as error:
            # The map is drawn all the same, without cache headers. The type
            # only: the message of a store error may name the object.
            logger.warning(f"a map goes without its version: {type(error).__name__}")
            return None

    def query(self, **kwargs: Any) -> bytes:
        """Draw the map for pygeoapi's synchronous route.

        The keyword arguments are decoded with
        ``decode_pygeoapi_map_arguments`` and checked with
        :meth:`check_map_parameters`. The map is drawn on the event loop that
        owns the renderer. Outside fastgeoapi no loop owns it, and the call
        fails.
        """
        loop = self._queue.loop
        if loop is None or not loop.is_running():
            raise ProviderGenericError(
                user_msg="maps are drawn on the async route; no event loop owns the renderer"
            )
        parameters = self.check_map_parameters(decode_pygeoapi_map_arguments(kwargs))
        drawn = asyncio.run_coroutine_threadsafe(self.arender_map(parameters), loop).result()
        if isinstance(drawn, NotRenderedMap):
            raise_not_rendered_map(drawn)
        return drawn.content

    async def aclose(self) -> None:
        """Close the renderer and wait until it is closed.

        The loopback server stops serving the data once the renderer is gone.
        """
        await self._queue.aclose()
        self._forget_source()

    def close(self) -> None:
        """Close the renderer once no map is being drawn or waiting for it.

        Safe to call from any thread: the plugin cache calls it on reload,
        while the old sub-app may still be serving maps with this instance.
        The loopback server keeps serving the data to those maps until the
        provider of the new configuration registers it.
        """
        self._queue.close()

    def _forget_source(self) -> None:
        # Only a source that was built can have been registered.
        cached = self.__dict__.get("cached_ranges")
        if cached is not None:
            SOURCES.unregister(cached)
