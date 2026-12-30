"""Programmatic construction of the pygeoapi sub-app.

The sub-app is built from configuration dicts, without reading files
or environment variables. pygeoapi's ``create_app`` assembles it from an
``API`` instance and fastgeoapi's route table. The execute shim and the
route table are adapted from ``pygeoapi/starlette_app.py`` (MIT), and
``tests/test_pygeoapi_route_parity.py`` keeps them aligned to upstream.
"""

from __future__ import annotations

import asyncio
import contextvars
import gzip
import importlib.util
import os
from collections.abc import Awaitable, Callable
from contextlib import suppress
from http import HTTPStatus
from typing import TYPE_CHECKING

import pygeoapi.api as core_api
import pygeoapi.api.coverages as coverages_api
import pygeoapi.api.environmental_data_retrieval as edr_api
import pygeoapi.api.itemtypes as itemtypes_api
import pygeoapi.api.maps as maps_api
import pygeoapi.api.processes as processes_api
import pygeoapi.api.stac as stac_api
import pygeoapi.api.tiles as tiles_api
from openapi_pydantic.v3.v3_0 import OpenAPI
from pygeoapi.api import API, CHARSET, SYSTEM_LOCALE, APIRequest, apply_gzip
from pygeoapi.formats import F_GZIP, F_JSON
from pygeoapi.openapi import get_oas
from pygeoapi.provider.base import ProviderGenericError
from pygeoapi.starlette_app import ApiRulesMiddleware, create_app
from pygeoapi.util import get_api_rules, get_from_headers
from starlette.applications import Starlette
from starlette.datastructures import URL
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.types import Receive, Scope, Send

from fastgeoapi.config.logging import create_logger
from fastgeoapi.html.assets import ImmutableFiles
from fastgeoapi.html.pages import NativePages
from fastgeoapi.provider.interrupts import Interrupts
from fastgeoapi.pygeoapi.api import itemtypes as items_override
from fastgeoapi.pygeoapi.api import patch_validate_datetime_overflow
from fastgeoapi.pygeoapi.api.collections import describe_collections, item_provider_type
from fastgeoapi.pygeoapi.api_async import edr as async_edr
from fastgeoapi.pygeoapi.api_async import maps as async_maps
from fastgeoapi.pygeoapi.api_async import tiles as async_tiles
from fastgeoapi.pygeoapi.api_async.caching import HttpCache, get_default_http_cache
from fastgeoapi.pygeoapi.config_extensions import extension_problem
from fastgeoapi.pygeoapi.edr_contract import (
    validate_edr_contract_or_problem,
    validate_edr_provider_or_problem,
)
from fastgeoapi.pygeoapi.edr_limits import (
    collect_native_edr_capabilities,
    collect_native_edr_limits,
    get_server_edr_limit,
)
from fastgeoapi.pygeoapi.map_contract import validate_map_contract_or_problem
from fastgeoapi.pygeoapi.map_limits import (
    collect_native_map_capabilities,
    collect_native_map_limits,
    get_server_map_limits,
    validate_map_provider_or_problem,
)
from fastgeoapi.pygeoapi.openapi import (
    describe_filter_parameters,
    describe_tilesets,
    drop_unfiltered_cql2_operations,
    drop_unused_tags,
    dump_openapi,
    fix_conformance_and_collections_responses,
    fix_edr_operations,
    fix_map_operations,
    fix_queryables_response_schema,
    fix_tileset_list_response,
    publish_server_map_limits,
)
from fastgeoapi.pygeoapi.plugin import invalidate_plugin_cache, patch_load_plugin

if TYPE_CHECKING:
    from fastgeoapi.config.app import DevConfig, ProdConfig
    from fastgeoapi.interfaces.providers import AsyncEdrProvider, AsyncMapProvider

# The fastgeoapi runtime patches apply once, at factory import: every
# sub-app built afterwards inherits them.
patch_validate_datetime_overflow()
patch_load_plugin()


# Documented defaults from pygeoapi's own config schema
# (resources/schemas/config/pygeoapi-config-0.x.yml): both limit keys
# default to 10. The schema requires neither, but the items HTML
# template dereferences `config['server']['limits']['default_items']`
# without a fallback — while pygeoapi's Python code reads the same
# values with `.get('limits', {})`. A tenant config can therefore be
# schema-valid, serve JSON happily, and 500 in a browser. Filling the
# documented defaults keeps "valid config" and "working server" the
# same statement.
_LIMIT_DEFAULTS = {"default_items": 10, "max_items": 10}

LEGACY_PACKAGE = "app."
"""The prefix of the dotted paths written before the package became ``fastgeoapi``."""

_DOTTED_OPTIONS = ("renderer", "style_factory")

logger = create_logger(__name__)


class ConfigValidationError(Exception):
    """A configuration that does not match pygeoapi's schema or fastgeoapi's own keys."""


def _validate(config: dict) -> None:
    """Check the configuration, and say where the problem is.

    pygeoapi's `validate_config` raises jsonschema's own error, whose
    string carries the whole failing instance — pages of YAML around a
    one-line cause. This keeps the part an operator needs: what is
    wrong, and at which key.
    """
    from jsonschema.exceptions import ValidationError
    from pygeoapi.config import validate_config

    try:
        validate_config(config)
    except ValidationError as e:
        where = ".".join(str(part) for part in e.absolute_path) or "the document root"
        raise ConfigValidationError(
            f"invalid pygeoapi configuration at {where}: {e.message}"
        ) from e


def validate_configuration_or_problem(config: dict) -> tuple[str, str] | None:
    """Validate a configuration against the checks fastgeoapi adds to pygeoapi's.

    The checks cover fastgeoapi's own keys and the native map and EDR
    providers.

    Parameters
    ----------
    config
        The configuration, as loaded.

    Returns
    -------
    tuple of (str, str) or None
        The dotted path of the first problem and what is wrong there; None
        when there is nothing to refuse.
    """
    return (
        extension_problem(config)
        or validate_map_contract_or_problem(config)
        or validate_map_provider_or_problem(config)
        or validate_edr_contract_or_problem(config)
        or validate_edr_provider_or_problem(config)
    )


def normalize_config(config: dict) -> dict:
    """Validate the configuration, then fill the keys the runtime assumes.

    The keys are ``server.bind``, ``server.limits`` and the default
    provider of each collection, filled only where absent. Dotted paths of
    the old ``app`` package are read as ``fastgeoapi`` paths before
    fastgeoapi's own checks, with a warning for each.

    Parameters
    ----------
    config
        The effective configuration, after ``${VAR}`` interpolation,
        changed in place.

    Returns
    -------
    dict
        The same configuration, validated and filled.

    Raises
    ------
    ConfigValidationError
        When pygeoapi's schema or one of fastgeoapi's checks refuses it.
    """
    server = config.setdefault("server", {})
    # `server.bind` is required by pygeoapi's schema and read by nobody
    # here: upstream uses it in its own runners (`starlette_app.py`,
    # `flask_app.py`, `django_app.py`) to bind a socket it opens itself.
    # fastgeoapi's host and port come from `fastgeoapi run` and uvicorn.
    # Refusing to start over it would be validation harming the people
    # it protects — a working deployment stopped by a key that changes
    # nothing — so it is filled with what is actually bound, taken from
    # the same environment `main` exports before loading.
    bind = server.setdefault("bind", {})
    # ruff: ignore[hardcoded-bind-all-interfaces]
    bind.setdefault("host", os.environ.get("HOST", "0.0.0.0"))  # nosec B104
    bind.setdefault("port", int(os.environ.get("PORT", "5000")))

    _validate(config)
    rename_legacy_import_paths(config)
    problem = validate_configuration_or_problem(config)
    if problem is not None:
        where, message = problem
        raise ConfigValidationError(f"invalid fastgeoapi configuration at {where}: {message}")
    limits = server.setdefault("limits", {})
    for key, value in _LIMIT_DEFAULTS.items():
        limits.setdefault(key, value)
    for resource in config.get("resources", {}).values():
        _default_to_the_items(resource.get("providers") or [])
    return config


def rename_legacy_import_paths(config: dict) -> None:
    """Read the dotted paths of the old ``app`` package as ``fastgeoapi`` paths.

    Covers provider names and the ``renderer`` and ``style_factory``
    options. A path is rewritten only when its ``fastgeoapi`` form names a
    module of this package, and each rewrite is logged as a warning.
    Malformed sections are skipped.

    Parameters
    ----------
    config
        The configuration, changed in place.
    """
    resources = config.get("resources")
    if not isinstance(resources, dict):
        return
    for resource_name, resource in resources.items():
        providers = resource.get("providers") if isinstance(resource, dict) else None
        if not isinstance(providers, list):
            continue
        for index, provider in enumerate(providers):
            if not isinstance(provider, dict):
                continue
            place = f"resources.{resource_name}.providers[{index}]"
            _rename_legacy_import_path(provider, "name", place)
            options = provider.get("options")
            if isinstance(options, dict):
                for key in _DOTTED_OPTIONS:
                    _rename_legacy_import_path(options, key, f"{place}.options")


def _rename_legacy_import_path(section: dict, key: str, place: str) -> None:
    """Rewrite one dotted path under ``key`` when it names an old fastgeoapi module.

    Parameters
    ----------
    section
        The provider definition or its options, changed in place.
    key
        The key holding the dotted path.
    place
        Where ``section`` sits in the configuration, for the warning.
    """
    value = section.get(key)
    if not isinstance(value, str) or not value.startswith(LEGACY_PACKAGE):
        return
    renamed = "fastgeoapi." + value.removeprefix(LEGACY_PACKAGE)
    if not _is_importable_module(renamed):
        return
    section[key] = renamed
    logger.warning(
        f"{place}.{key} names {value}, read as {renamed}. "
        "Write the new name: the old one stops working in the next minor release."
    )


def _is_importable_module(dotted_path: str) -> bool:
    """Return whether the module part of a dotted path can be imported.

    Parameters
    ----------
    dotted_path
        A dotted path to a class or a function.

    Returns
    -------
    bool
        True when the module before the last dot is found.
    """
    module, _, _ = dotted_path.rpartition(".")
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def _default_to_the_items(providers: list[dict]) -> None:
    """Make the provider serving ``/items`` the default, unless the collection names one.

    pygeoapi describes a collection from its default provider, the first one
    unless told: tiles listed before features would leave out the CSV
    formatter, the schema and the queryables of the items.
    """
    if any(provider.get("default") for provider in providers):
        return
    item_type = item_provider_type(providers)
    if item_type is None:
        return
    provider = next(provider for provider in providers if provider.get("type") == item_type)
    provider.setdefault("default", True)


def build_openapi(config: dict, *, settings: DevConfig | ProdConfig | None = None) -> dict:
    """Generate the OpenAPI in memory, with the fastgeoapi fixes at the source.

    The document goes through the openapi-pydantic model once: validated,
    corrected, dumped. With a native map provider in the configuration, it
    publishes the server's map limits and those of each collection.

    Parameters
    ----------
    config
        The pygeoapi configuration.
    settings
        fastgeoapi's settings; None takes those of the running server, or
        their defaults when they cannot be built.

    Returns
    -------
    dict
        The document, as a dict.
    """
    generated = get_oas(normalize_config(config))
    openapi = OpenAPI.model_validate(generated)
    fix_queryables_response_schema(openapi)
    fix_conformance_and_collections_responses(openapi)
    drop_unfiltered_cql2_operations(openapi, config)
    describe_filter_parameters(openapi, config)
    fix_tileset_list_response(openapi)
    describe_tilesets(openapi)
    server_limits = get_server_map_limits(settings)
    limits = collect_native_map_limits(config, *server_limits)
    fix_map_operations(openapi, config, limits, collect_native_map_capabilities(config))
    server_edr_limit = get_server_edr_limit(settings)
    fix_edr_operations(
        openapi,
        config,
        collect_native_edr_capabilities(config),
        collect_native_edr_limits(config, server_edr_limit),
    )
    if limits:
        publish_server_map_limits(openapi, *server_limits)
    drop_unused_tags(openapi)
    return dump_openapi(openapi, like=generated)


def build_api(config: dict, openapi: dict) -> API:
    """pygeoapi's API instance, with no file nor env var in between.

    Also drops pygeoapi's translated-config cache. ``l10n.translate_struct``
    memoises the config it hands to the HTML templates in a MODULE-level
    dict keyed by locale, so after a reload swap the browser would keep
    seeing config-derived values (the site title, the item-limit options)
    from the previous config while JSON already served the new one. A new
    API instance means a new config, so the cache must go with it.
    """
    from pygeoapi import l10n

    l10n._cfg_cache.clear()
    # Cached plugin instances were built from the previous config: a
    # reload must not keep serving providers that point at data the new
    # config no longer describes.
    invalidate_plugin_cache()
    return API(normalize_config(config), openapi)


def _call_threadsafe(loop: asyncio.AbstractEventLoop, api_call: Callable, *args) -> tuple:
    asyncio.set_event_loop(loop)
    return api_call(*args)


def _convert_to_response(headers: dict, status: int, content) -> Response:
    if headers["Content-Type"] == "text/html":
        response: Response = HTMLResponse(content=content, status_code=status)
    elif isinstance(content, dict):
        response = JSONResponse(content, status_code=status)
    else:
        response = Response(content, status_code=status)
    if headers is not None:
        response.headers.update(headers)
    return response


async def execute(
    api: API,
    api_function: Callable,
    request: Request,
    *args,
    skip_valid_check: bool = False,
) -> Response:
    """Adaptation of ``execute_from_starlette`` with an explicit API instance."""
    api_request = await APIRequest.from_starlette(request, api.locales)
    if not skip_valid_check and not api_request.is_valid():
        headers, status, content = api.get_format_exception(api_request)
    else:
        loop = asyncio.get_running_loop()
        interrupts = Interrupts()
        try:
            # The call runs in a copy of the request's context, so ContextVars
            # set by a middleware reach pygeoapi and its providers.
            context = contextvars.copy_context()
            headers, status, content = await loop.run_in_executor(
                None,
                context.run,
                interrupts.run,
                _call_threadsafe,
                loop,
                api_function,
                api,
                api_request,
                *args,
            )
        except asyncio.CancelledError:
            # The thread carries on after the request is cancelled: stop what it started.
            interrupts.interrupt()
            raise
        if status != HTTPStatus.NO_CONTENT:
            content = apply_gzip(headers, content)
    return _convert_to_response(headers, status, content)


def _get_path_param(request: Request, name: str):
    return request.path_params.get(name)


CLIENT_CLOSED_REQUEST = 499
"""Nginx's status for a request whose client left; no client is there to read it."""


async def _wait_for_disconnect(request: Request) -> None:
    """Return once the client of ``request`` has gone.

    Past the body, only a disconnect should arrive. A receive that hands the
    body out again, as fastapi-opa's buffering receive does, says nothing
    about the client, so the wait stops listening there instead of spinning.
    """
    body_done = False
    while True:
        message = await request.receive()
        if message["type"] == "http.disconnect":
            return
        if body_done:
            await asyncio.Future()  # Listen no more: the caller cancels this wait.
        body_done = not message.get("more_body", False)


async def _run_unless_disconnected[T](request: Request, work: Awaitable[T]) -> T | None:
    """Await ``work``, and cancel it when the client disconnects.

    When the wait for a disconnect fails, which a middleware's receive can
    cause, the client's state is unknown and ``work`` runs to its end.

    Parameters
    ----------
    request
        The request whose client is watched.
    work
        The awaitable that answers the request.

    Returns
    -------
    T or None
        The result of ``work``, or None when the client disconnected first.
    """
    task = asyncio.ensure_future(work)
    gone = asyncio.ensure_future(_wait_for_disconnect(request))
    try:
        await asyncio.wait({task, gone}, return_when=asyncio.FIRST_COMPLETED)
    except BaseException:
        task.cancel()
        raise
    finally:
        gone.cancel()
    if task.done():
        return task.result()
    if not gone.cancelled() and gone.exception() is not None:
        return await task
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    return None


def _get_collection_tiles_metadata(
    api: API, request: APIRequest, dataset: str | None, matrix_id: str | None
) -> tuple:
    """pygeoapi's tileset description, in JSON when the request asks for no format.

    With no ``f`` and an ``Accept`` that pygeoapi does not map to a format,
    httpx's ``*/*`` among them, the format is empty. pygeoapi answers such
    requests in JSON elsewhere (``api/__init__.py:421``, 0.24), but
    ``get_collection_tiles_metadata`` hands the empty value to the tile
    provider, which calls ``.upper()`` on it (``api/tiles.py:321``,
    ``provider/base_mvt.py:205``). Such a request fails with a 500, and it
    is exactly what the MCP tool of a single tileset sends. Setting the
    format here is what pygeoapi itself does in ``api/stac.py:247``. Remove
    once fixed upstream in pygeoapi.

    pygeoapi does not catch a provider's refusal here either, so its message
    would end in a bare 500: it is answered as the tile route answers it.
    """
    if not request._format:
        request._format = F_JSON
    try:
        return tiles_api.get_collection_tiles_metadata(api, request, dataset, matrix_id)
    except ProviderGenericError as err:
        headers = request.get_response_headers(SYSTEM_LOCALE, **api.api_headers)
        return api.get_exception(
            err.http_status_code, headers, request.format, err.ogc_exception_code, err.message
        )


_BODILESS = (HTTPStatus.NO_CONTENT, HTTPStatus.NOT_MODIFIED)
"""Answers without a body: nothing to compress."""


def _gzip_without_timestamp(headers: dict, content):
    """pygeoapi's ``apply_gzip``, with the timestamp of the gzip header at zero.

    ``gzip.compress`` writes the current time there by default, so the same
    answer would change from one second to the next under one strong ETag.
    """
    if F_GZIP not in get_from_headers(headers, "content-encoding"):
        return content
    if isinstance(content, bytes):
        return gzip.compress(content, mtime=0)
    if isinstance(content, str):
        headers["Content-Type"] = f"{headers['Content-Type']}; charset={CHARSET[0]}"
        return gzip.compress(content.encode(CHARSET[0]), mtime=0)
    headers.pop("Content-Encoding")
    return content


def build_routes(
    api: API,
    specs: frozenset[str] | None = None,
    http_cache: HttpCache | None = None,
    settings: DevConfig | ProdConfig | None = None,
) -> list[Route]:
    """Build the route table, closed over the ``api`` instance.

    The routes are those of ``pygeoapi/starlette_app.py`` except admin, whose
    place the reload webhook takes. Each is tagged with its spec group:
    ``specs=None`` returns the whole table, which the parity test compares
    with pygeoapi's, and the sub-app mounts only the active groups.

    Parameters
    ----------
    api
        pygeoapi's API instance.
    specs
        The spec groups to mount; None for all of them.
    http_cache
        The cache policy of the map and tile routes; None sends no cache
        headers.
    settings
        fastgeoapi's settings, which hold the server's map limits; None
        takes those of the running server, or their defaults when they
        cannot be built.

    Returns
    -------
    list of Route
        The routes.
    """

    async def landing_page(request: Request) -> Response:
        return await execute(api, core_api.landing_page, request)

    async def openapi_(request: Request) -> Response:
        return await execute(api, core_api.openapi_, request)

    async def asyncapi_(request: Request) -> Response:
        return await execute(api, core_api.asyncapi_, request)

    async def conformance(request: Request) -> Response:
        # fastgeoapi patch: filter the classes by the configured providers.
        from fastgeoapi.pygeoapi.api.conformance import conformance as conformance_fn

        return await execute(api, conformance_fn, request)

    async def tilematrixset(request: Request) -> Response:
        return await execute(
            api,
            tiles_api.tilematrixset,
            request,
            _get_path_param(request, "tileMatrixSetId"),
        )

    async def tilematrixsets(request: Request) -> Response:
        return await execute(api, tiles_api.tilematrixsets, request)

    async def collection_schema(request: Request) -> Response:
        return await execute(
            api,
            core_api.get_collection_schema,
            request,
            _get_path_param(request, "collection_id"),
        )

    async def collection_queryables(request: Request) -> Response:
        return await execute(
            api,
            itemtypes_api.get_collection_queryables,
            request,
            _get_path_param(request, "collection_id"),
        )

    async def collection_tiles(request: Request) -> Response:
        return await execute(
            api,
            tiles_api.get_collection_tiles,
            request,
            _get_path_param(request, "collection_id"),
        )

    async def collection_tiles_metadata(request: Request) -> Response:
        return await execute(
            api,
            _get_collection_tiles_metadata,
            request,
            _get_path_param(request, "collection_id"),
            _get_path_param(request, "tileMatrixSetId"),
            skip_valid_check=True,
        )

    # ADR-0010: which collections have a natively async tile provider.
    # Probing instantiates the provider, so it runs off the loop once per
    # configured collection; the dict lives with this table, which the
    # sub-app rebuilds on every reload, and unknown names are not kept.
    natives: dict[str, tuple | None] = {}

    async def collection_items_tiles(request: Request) -> Response:
        args = (
            _get_path_param(request, "collection_id"),
            _get_path_param(request, "tileMatrixSetId"),
            _get_path_param(request, "tile_matrix"),
            _get_path_param(request, "tileRow"),
            _get_path_param(request, "tileCol"),
        )
        dataset = args[0]
        if dataset in natives:
            probe = natives[dataset]
        else:
            probe = await asyncio.to_thread(async_tiles.native_tile_provider, api, dataset)
            if dataset in api.config["resources"]:
                natives[dataset] = probe
        if probe is not None:
            # A native provider: awaited on the loop, no thread involved.
            api_request = await APIRequest.from_starlette(request, api.locales)
            headers, status, content = await async_tiles.get_collection_tiles_data(
                api, api_request, *args, *probe, http_cache=http_cache
            )
            if status not in _BODILESS:
                content = _gzip_without_timestamp(headers, content)
            return _convert_to_response(headers, status, content)
        return await execute(
            api,
            tiles_api.get_collection_tiles_data,
            request,
            *args,
            skip_valid_check=True,
        )

    async def collection_items(request: Request) -> Response:
        collection_id = _get_path_param(request, "collection_id")
        item_id = _get_path_param(request, "item_id")
        if item_id is None:
            if request.method == "POST":
                if request.headers.get("content-type") == "application/geo+json":
                    return await execute(
                        api,
                        itemtypes_api.manage_collection_item,
                        request,
                        "create",
                        collection_id,
                        skip_valid_check=True,
                    )
                return await execute(
                    api,
                    items_override.get_collection_items,
                    request,
                    collection_id,
                    skip_valid_check=True,
                )
            if request.method == "OPTIONS":
                return await execute(
                    api,
                    itemtypes_api.manage_collection_item,
                    request,
                    "options",
                    collection_id,
                    skip_valid_check=True,
                )
            return await execute(
                api,
                items_override.get_collection_items,
                request,
                collection_id,
                skip_valid_check=True,
            )
        if request.method in ("DELETE", "PUT", "OPTIONS"):
            action = {
                "DELETE": "delete",
                "PUT": "update",
                "OPTIONS": "options",
            }[request.method]
            return await execute(
                api,
                itemtypes_api.manage_collection_item,
                request,
                action,
                collection_id,
                item_id,
                skip_valid_check=True,
            )
        return await execute(
            api,
            itemtypes_api.get_collection_item,
            request,
            collection_id,
            item_id,
        )

    async def collection_coverage(request: Request) -> Response:
        return await execute(
            api,
            coverages_api.get_collection_coverage,
            request,
            _get_path_param(request, "collection_id"),
            skip_valid_check=True,
        )

    # Which collections have a natively async map provider, probed once
    # per collection like the tile providers above.
    map_natives: dict[str, AsyncMapProvider | None] = {}

    async def collection_map(request: Request) -> Response:
        dataset = _get_path_param(request, "collection_id")
        style = _get_path_param(request, "style_id")
        if dataset in map_natives:
            map_provider = map_natives[dataset]
        else:
            map_provider = await asyncio.to_thread(
                async_maps.find_native_map_provider, api, dataset
            )
            if dataset in api.config["resources"]:
                map_natives[dataset] = map_provider
        if map_provider is None:
            return await execute(api, maps_api.get_collection_map, request, dataset, style)
        api_request = await APIRequest.from_starlette(request, api.locales)
        if not api_request.is_valid():
            headers, status, content = api.get_format_exception(api_request)
        else:
            drawn = await _run_unless_disconnected(
                request,
                async_maps.get_collection_map(
                    api,
                    api_request,
                    dataset,
                    style,
                    provider=map_provider,
                    http_cache=http_cache,
                    settings=settings,
                ),
            )
            if drawn is None:
                return Response(status_code=CLIENT_CLOSED_REQUEST)
            headers, status, content = drawn
        if status not in _BODILESS:
            content = _gzip_without_timestamp(headers, content)
        return _convert_to_response(headers, status, content)

    async def get_processes(request: Request) -> Response:
        return await execute(
            api,
            processes_api.describe_processes,
            request,
            _get_path_param(request, "process_id"),
        )

    async def get_jobs(request: Request) -> Response:
        job_id = _get_path_param(request, "job_id")
        if job_id is None:
            return await execute(api, processes_api.get_jobs, request)
        if request.method == "DELETE":
            return await execute(api, processes_api.delete_job, request, job_id)
        return await execute(api, processes_api.get_jobs, request, job_id)

    async def execute_process_jobs(request: Request) -> Response:
        return await execute(
            api,
            processes_api.execute_process,
            request,
            _get_path_param(request, "process_id"),
        )

    async def get_job_result(request: Request) -> Response:
        # fastgeoapi patch: job response corrected downstream.
        from fastgeoapi.pygeoapi.api.processes import patch_response

        response = await execute(
            api,
            processes_api.get_job_result,
            request,
            _get_path_param(request, "job_id"),
        )
        return patch_response(response=response)

    # Which collections have a natively async EDR provider, probed once
    # per collection like the map providers above.
    edr_natives: dict[str, AsyncEdrProvider | None] = {}

    async def edr_native_query(
        request: Request, collection_id: str, query_type: str, edr_provider: AsyncEdrProvider
    ) -> Response:
        api_request = await APIRequest.from_starlette(request, api.locales)
        if not api_request.is_valid():
            headers, status, content = api.get_format_exception(api_request)
        else:
            answered = await _run_unless_disconnected(
                request,
                async_edr.get_collection_edr_query(
                    api,
                    api_request,
                    collection_id,
                    query_type,
                    provider=edr_provider,
                    http_cache=http_cache,
                    settings=settings,
                ),
            )
            if answered is None:
                return Response(status_code=CLIENT_CLOSED_REQUEST)
            headers, status, content = answered
        if status not in _BODILESS:
            content = _gzip_without_timestamp(headers, content)
        return _convert_to_response(headers, status, content)

    async def edr_query(request: Request) -> Response:
        collection_id = _get_path_param(request, "collection_id")
        instance_id = _get_path_param(request, "instance_id")
        if collection_id and "/instances/" in collection_id:
            collection_id, _, instance_id = collection_id.partition("/instances/")
        if collection_id:
            if collection_id in edr_natives:
                edr_provider = edr_natives[collection_id]
            else:
                edr_provider = await asyncio.to_thread(
                    async_edr.find_native_edr_provider, api, collection_id
                )
                if collection_id in api.config["resources"]:
                    edr_natives[collection_id] = edr_provider
            if edr_provider is not None:
                # Every EDR path of a native collection is answered here,
                # and a query type it does not offer is a 404.
                if _get_path_param(request, "location_id") is not None:
                    query_type = "locations"
                elif instance_id is not None:
                    query_type = "instances"
                else:
                    query_type = request["path"].split("/")[-1]
                return await edr_native_query(request, collection_id, query_type, edr_provider)
        if request.url.path.endswith("instances") or (
            instance_id is not None and request.url.path.endswith(instance_id)
        ):
            return await execute(
                api,
                edr_api.get_collection_edr_instances,
                request,
                collection_id,
                instance_id,
            )
        location_id = _get_path_param(request, "location_id")
        query_type = "locations" if location_id is not None else request["path"].split("/")[-1]
        return await execute(
            api,
            edr_api.get_collection_edr_query,
            request,
            collection_id,
            instance_id,
            query_type,
            location_id,
            skip_valid_check=True,
        )

    async def collections(request: Request) -> Response:
        # fastgeoapi patch: the items described from the provider that serves them.
        return await execute(
            api,
            describe_collections,
            request,
            _get_path_param(request, "collection_id"),
        )

    async def stac_catalog_root(request: Request) -> Response:
        return await execute(api, stac_api.get_stac_root, request)

    async def stac_catalog_path(request: Request) -> Response:
        return await execute(api, stac_api.get_stac_path, request, _get_path_param(request, "path"))

    async def stac_landing_page(request: Request) -> Response:
        return await execute(api, stac_api.landing_page, request)

    async def stac_search(request: Request) -> Response:
        return await execute(api, stac_api.search, request)

    table: list[tuple[str, Route]] = [
        ("core", Route("/", landing_page)),
        ("core", Route("/openapi", openapi_)),
        ("core", Route("/asyncapi", asyncapi_)),
        ("core", Route("/conformance", conformance)),
        ("tiles", Route("/TileMatrixSets/{tileMatrixSetId}", tilematrixset)),
        ("tiles", Route("/TileMatrixSets", tilematrixsets)),
        (
            "core",
            Route("/collections/{collection_id:path}/schema", collection_schema),
        ),
        (
            "core",
            Route(
                "/collections/{collection_id:path}/queryables",
                collection_queryables,
            ),
        ),
        (
            "tiles",
            Route("/collections/{collection_id:path}/tiles", collection_tiles),
        ),
        (
            "tiles",
            Route(
                "/collections/{collection_id:path}/tiles/{tileMatrixSetId}",
                collection_tiles_metadata,
            ),
        ),
        (
            "tiles",
            Route(
                "/collections/{collection_id:path}/tiles/{tileMatrixSetId}/metadata",
                collection_tiles_metadata,
            ),
        ),
        (
            "tiles",
            Route(
                "/collections/{collection_id:path}/tiles/{tileMatrixSetId}/{tile_matrix}/{tileRow}/{tileCol}",
                collection_items_tiles,
            ),
        ),
        (
            "features",
            Route(
                "/collections/{collection_id:path}/items",
                collection_items,
                methods=["GET", "POST", "OPTIONS"],
            ),
        ),
        (
            "features",
            Route(
                "/collections/{collection_id:path}/items/{item_id:path}",
                collection_items,
                methods=["GET", "PUT", "DELETE", "OPTIONS"],
            ),
        ),
        (
            "coverages",
            Route(
                "/collections/{collection_id:path}/coverage",
                collection_coverage,
            ),
        ),
        # The styled path comes first: `{collection_id:path}` is greedy, and
        # after the plain `/map` it would swallow `roads/styles/night` as a
        # collection id. pygeoapi lists them the other way round
        # (`starlette_app.py:733-734`, 0.24), so in pygeoapi no styled map
        # is ever reached.
        (
            "maps",
            Route(
                "/collections/{collection_id:path}/styles/{style_id:path}/map",
                collection_map,
            ),
        ),
        (
            "maps",
            Route("/collections/{collection_id:path}/map", collection_map),
        ),
        ("processes", Route("/processes", get_processes)),
        ("processes", Route("/processes/{process_id}", get_processes)),
        ("processes", Route("/jobs", get_jobs)),
        (
            "processes",
            Route("/jobs/{job_id}", get_jobs, methods=["GET", "DELETE"]),
        ),
        (
            "processes",
            Route(
                "/processes/{process_id}/execution",
                execute_process_jobs,
                methods=["POST"],
            ),
        ),
        ("processes", Route("/jobs/{job_id}/results", get_job_result)),
        ("edr", Route("/collections/{collection_id:path}/position", edr_query)),
        ("edr", Route("/collections/{collection_id:path}/area", edr_query)),
        ("edr", Route("/collections/{collection_id:path}/cube", edr_query)),
        ("edr", Route("/collections/{collection_id:path}/radius", edr_query)),
        (
            "edr",
            Route("/collections/{collection_id:path}/trajectory", edr_query),
        ),
        ("edr", Route("/collections/{collection_id:path}/corridor", edr_query)),
        (
            "edr",
            Route("/collections/{collection_id:path}/locations", edr_query),
        ),
        (
            "edr",
            Route(
                "/collections/{collection_id:path}/locations/{location_id}",
                edr_query,
            ),
        ),
        (
            "edr",
            Route("/collections/{collection_id:path}/instances", edr_query),
        ),
        (
            "edr",
            Route(
                "/collections/{collection_id:path}/instances/{instance_id}",
                edr_query,
            ),
        ),
        (
            "edr",
            Route(
                "/collections/{collection_id:path}/instances/{instance_id}/position",
                edr_query,
            ),
        ),
        (
            "edr",
            Route(
                "/collections/{collection_id:path}/instances/{instance_id}/area",
                edr_query,
            ),
        ),
        (
            "edr",
            Route(
                "/collections/{collection_id:path}/instances/{instance_id}/cube",
                edr_query,
            ),
        ),
        (
            "edr",
            Route(
                "/collections/{collection_id:path}/instances/{instance_id}/radius",
                edr_query,
            ),
        ),
        (
            "edr",
            Route(
                "/collections/{collection_id:path}/instances/{instance_id}/trajectory",
                edr_query,
            ),
        ),
        (
            "edr",
            Route(
                "/collections/{collection_id:path}/instances/{instance_id}/corridor",
                edr_query,
            ),
        ),
        (
            "edr",
            Route(
                "/collections/{collection_id:path}/instances/{instance_id}/locations",
                edr_query,
            ),
        ),
        (
            "edr",
            Route(
                "/collections/{collection_id:path}/instances/{instance_id}/locations/{location_id}",
                edr_query,
            ),
        ),
        ("core", Route("/collections", collections)),
        ("core", Route("/collections/{collection_id:path}", collections)),
        ("stac", Route("/stac", stac_catalog_root)),
        ("stac", Route("/stac/{path:path}", stac_catalog_path)),
        ("stac", Route("/stac-api", stac_landing_page)),
        (
            "stac",
            Route("/stac-api/search", stac_search, methods=["GET", "POST"]),
        ),
    ]
    if specs is None:
        return [route for _, route in table]
    return [route for spec, route in table if spec in specs]


class MountedApiRulesMiddleware(ApiRulesMiddleware):
    """pygeoapi's trailing slash rules middleware applied to the mounted path.

    The rules compare the URL prefix with ``scope["path"]`` after
    ``root_path``, so the landing page answers under
    ``FASTGEOAPI_CONTEXT`` with ``strict_slashes`` set.
    """

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Refuse a trailing slash, or redirect the bare prefix to the landing page.

        Parameters
        ----------
        scope
            The ASGI scope of the request.
        receive
            The ASGI receive channel.
        send
            The ASGI send channel.
        """
        if scope["type"] == "http" and self.api_rules.strict_slashes:
            path = scope["path"]
            root_path = scope.get("root_path", "")
            below = path[len(root_path) :] if path.startswith(root_path) else path
            if below == self.prefix:
                url = URL(scope=scope).replace(path=f"{path}/")
                await RedirectResponse(url)(scope, receive, send)
                return
            if below != f"{self.prefix}/" and below.endswith("/"):
                await Response(status_code=HTTPStatus.NOT_FOUND)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _is_debug_enabled(settings: DevConfig | ProdConfig | None = None) -> bool:
    """Tell whether an unhandled error answers with its traceback.

    Parameters
    ----------
    settings
        fastgeoapi's settings; None takes those of the running server, or
        False when they cannot be built.

    Returns
    -------
    bool
        The value of ``FASTGEOAPI_DEBUG``.
    """
    if settings is None:
        # Imported here: building the settings needs a configured fastgeoapi,
        # and the sub-app is also built by tools that only have pygeoapi.
        try:
            from fastgeoapi.config.app import configuration
        except (ImportError, ValueError):
            return False
        if configuration is None:
            return False
        settings = configuration
    return settings.FASTGEOAPI_DEBUG


def build_pygeoapi_subapp(
    config: dict,
    openapi: dict,
    *,
    http_cache: HttpCache | None = None,
    pages: NativePages | None = None,
    settings: DevConfig | ProdConfig | None = None,
) -> Starlette:
    """Build the Starlette sub-app of a configuration.

    It mounts only the spec groups the configuration activates; a reload
    builds the sub-app again, so the mounted groups follow the
    configuration.

    Parameters
    ----------
    config
        The pygeoapi configuration.
    openapi
        The OpenAPI document of ``config``.
    http_cache
        The cache policy of the map and tile routes; None takes the policy
        of fastgeoapi's settings.
    pages
        Serves fastgeoapi's own HTML pages and their compiled assets under
        ``/_html``; None takes the choice of the settings, which keep
        pygeoapi's pages by default.
    settings
        fastgeoapi's settings, which hold the server's map limits and
        whether an unhandled error shows its traceback; None takes those of
        the running server, or their defaults when they cannot be built.

    Returns
    -------
    Starlette
        The sub-app.
    """
    from fastgeoapi.html.activation import default_pages
    from fastgeoapi.pygeoapi.registry import active_specs

    api = build_api(config, openapi)
    routes = build_routes(
        api,
        specs=active_specs(config),
        http_cache=http_cache if http_cache is not None else get_default_http_cache(),
        settings=settings,
    )
    if pages is None:
        pages = default_pages()
    if pages is not None:
        routes = pages.wrap(api, routes)
    subapp = create_app(api, routes=routes)
    subapp.debug = _is_debug_enabled(settings)
    subapp.user_middleware = [
        Middleware(MountedApiRulesMiddleware, *middleware.args, **middleware.kwargs)
        if middleware.cls is ApiRulesMiddleware
        else middleware
        for middleware in subapp.user_middleware
        # The server sets CORS itself, around the whole application: a
        # second layer here would send every CORS header twice.
        if middleware.cls is not CORSMiddleware
    ]
    if pages is not None and pages.static.is_dir():
        subapp.mount("/_html", app=ImmutableFiles(directory=pages.static))
    # pygeoapi mounts the routes under the URL prefix before the schemas;
    # without a prefix that mount takes every path, so it goes last.
    prefix = get_api_rules(config).get_url_prefix("starlette").rstrip("/")
    catch_all = [
        route for route in subapp.router.routes if isinstance(route, Mount) and route.path == prefix
    ]
    subapp.router.routes[:] = [
        route for route in subapp.router.routes if route not in catch_all
    ] + catch_all
    return subapp
