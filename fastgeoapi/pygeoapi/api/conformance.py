"""Override module for pygeoapi conformance endpoint.

Replaces the upstream conformance handler with one that filters conformance
classes based on the providers actually configured, so coverages/tiles/maps/
EDR/records are not advertised when absent. This is fastgeoapi-specific and
has no upstream equivalent.

Typing patterns:
- Protocols (fastgeoapi.interfaces.conformance): GenericConformance,
  FeatureRecordConformance — for composability with pygeoapi modules and
  potential third-party providers.
- Dataclasses: ConformanceResponse, ResourceConfig — immutable value objects.
- Service: build_conformance_list — pure function building the response.
"""

from __future__ import annotations

from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING

from pygeoapi.api import (
    CONFORMANCE_CLASSES,
    F_HTML,
    all_apis,
    to_json,
)
from pygeoapi.util import render_j2_template

from fastgeoapi.pygeoapi.map_limits import collect_native_map_capabilities, derive_map_conformance
from fastgeoapi.pygeoapi.plugin import resolve_provider_class

if TYPE_CHECKING:
    from pygeoapi.api import API, APIRequest

    from fastgeoapi.interfaces.conformance import (
        FeatureRecordConformance,
        GenericConformance,
    )


# =============================================================================
# STATIC NOMINAL: Domain value objects
# =============================================================================


@dataclass(frozen=True, slots=True)
class ConformanceResponse:
    """Immutable value object representing a conformance response.

    frozen=True: Ensures immutability for thread safety
    slots=True: Memory efficiency
    """

    conforms_to: tuple[str, ...]

    def to_dict(self) -> dict[str, list[str]]:
        """Convert to OGC API compliant dictionary format."""
        return {"conformsTo": list(self.conforms_to)}


@dataclass(frozen=True, slots=True)
class ResourceConfig:
    """Value object representing a resource configuration.

    Extracts relevant configuration for conformance determination.
    """

    name: str
    resource_type: str
    provider_types: tuple[str, ...]
    has_editable_provider: bool = False
    provider_names: tuple[str, ...] = ()
    tile_media_types: tuple[str | None, ...] = ()

    @classmethod
    def from_config_dict(cls, name: str, config: dict) -> ResourceConfig:
        """Create ResourceConfig from pygeoapi config dictionary."""
        resource_type = config.get("type", "")
        providers = config.get("providers", [])
        provider_types = tuple(p.get("type", "") for p in providers)
        return cls(
            name=name,
            resource_type=resource_type,
            provider_types=provider_types,
            has_editable_provider=any(p.get("editable", False) for p in providers),
            provider_names=tuple(p.get("name", "") for p in providers),
            tile_media_types=tuple(
                (p.get("format") or {}).get("mimetype")
                for p in providers
                if p.get("type") == "tile"
            ),
        )


# =============================================================================
# SERVICE: Conformance building logic
# =============================================================================

#: OGC API - Features Part 4. It says the server accepts writes, and it
#: reaches this list through ``CONFORMANCE_CLASSES_FEATURES``, a static
#: constant in pygeoapi (``api/itemtypes.py:81-89``, 0.24) that carries
#: it whether or not any provider is editable. A read-only deployment
#: therefore advertises transactions and refuses every one: measured on
#: the demo on 2026-09-16, ``POST /items`` and ``PUT /items/{id}`` both
#: answer ``400 InvalidParameterValue`` with "Collection is not
#: editable". Declared here only when some provider says ``editable``.
TRANSACTIONS_CLASS = "http://www.opengis.net/spec/ogcapi-features-4/1.0/conf/create-replace-delete"

TILES_MVT_CLASS = "http://www.opengis.net/spec/ogcapi-tiles-1/1.0/conf/mvt"
"""Declared by pygeoapi for any tile provider; true only when some tiles are vector tiles."""

TILES_IMAGE_CLASSES = {
    "image/png": "http://www.opengis.net/spec/ogcapi-tiles-1/1.0/conf/png",
    "image/jpeg": "http://www.opengis.net/spec/ogcapi-tiles-1/1.0/conf/jpeg",
}
"""The OGC API - Tiles classes of the image formats a tile provider can declare."""


def get_provider_conformance(
    provider_type: str,
    apis_dict: dict[str, GenericConformance],
    itemtypes_module: FeatureRecordConformance,
) -> list[str]:
    """Get conformance classes for a specific provider type.

    :param provider_type: The provider type (feature, coverage, tile, etc.)
    :param apis_dict: Dictionary mapping provider types to API modules
    :param itemtypes_module: The itemtypes module for feature/record specifics

    :returns: List of conformance class URIs
    """
    classes: list[str] = []

    if provider_type in apis_dict:
        classes.extend(apis_dict[provider_type].CONFORMANCE_CLASSES)

    if provider_type == "feature":
        classes.extend(itemtypes_module.CONFORMANCE_CLASSES_FEATURES)
    elif provider_type == "record":
        classes.extend(itemtypes_module.CONFORMANCE_CLASSES_RECORDS)

    return classes


def build_conformance_list(
    resources: dict[str, dict],
    has_pubsub: bool,
) -> ConformanceResponse:
    """Build the conformance classes list based on configured resources.

    This function implements the core logic for determining which conformance
    classes should be advertised based on the server configuration.

    :param resources: Dictionary of resource configurations from pygeoapi config
    :param has_pubsub: Whether PubSub is configured

    :returns: ConformanceResponse with deduplicated, sorted conformance classes
    """
    apis_dict = all_apis()
    itemtypes_module = apis_dict["itemtypes"]

    conformance_set: set[str] = set(CONFORMANCE_CLASSES)
    anything_editable = False
    tile_media_types: list[str | None] = []

    for name, config in resources.items():
        resource = ResourceConfig.from_config_dict(name, config)
        anything_editable = anything_editable or resource.has_editable_provider
        tile_media_types.extend(resource.tile_media_types)

        if resource.resource_type == "process":
            conformance_set.update(apis_dict["process"].CONFORMANCE_CLASSES)
        else:
            for provider_type in resource.provider_types:
                provider_classes = get_provider_conformance(
                    provider_type, apis_dict, itemtypes_module
                )
                conformance_set.update(provider_classes)
            for provider_name in resource.provider_names:
                declared = getattr(resolve_provider_class(provider_name), "conformance_classes", ())
                conformance_set.update(declared or ())

    # A native map provider declares no classes: they follow from what it draws.
    for capabilities in collect_native_map_capabilities({"resources": resources}).values():
        conformance_set.update(derive_map_conformance(capabilities))

    if has_pubsub:
        conformance_set.update(apis_dict["pubsub"].CONFORMANCE_CLASSES)

    if not anything_editable:
        conformance_set.discard(TRANSACTIONS_CLASS)

    for media_type in tile_media_types:
        if media_type in TILES_IMAGE_CLASSES:
            conformance_set.add(TILES_IMAGE_CLASSES[media_type])
    if tile_media_types and all((m or "").startswith("image/") for m in tile_media_types):
        conformance_set.discard(TILES_MVT_CLASS)

    return ConformanceResponse(conforms_to=tuple(sorted(conformance_set)))


# =============================================================================
# API ENDPOINT: Starlette-compatible handler
# =============================================================================


def conformance(api: API, request: APIRequest) -> tuple[dict, int, str]:
    """Provide conformance definition filtered by configured resources.

    Unlike pygeoapi.api.conformance, this only advertises conformance classes
    for API types actually configured (e.g. coverages are excluded when no
    coverage provider is registered) and returns an immutable response.

    :param api: API instance
    :param request: APIRequest instance

    :returns: tuple of headers, status code, content
    """
    response = build_conformance_list(
        resources=api.config["resources"],
        has_pubsub=api.pubsub_client is not None,
    )

    headers = request.get_response_headers(**api.api_headers)

    if request.format == F_HTML:
        content = render_j2_template(
            api.tpl_config,
            api.config["server"]["templates"],
            "conformance.html",
            response.to_dict(),
            request.locale,
        )
        return headers, HTTPStatus.OK, content

    return headers, HTTPStatus.OK, to_json(response.to_dict(), api.pretty_print)
