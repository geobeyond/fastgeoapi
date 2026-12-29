"""Correct the OpenAPI document pygeoapi generates."""

from fastgeoapi.pygeoapi.openapi.edr import (
    fix_edr_operations,
)
from fastgeoapi.pygeoapi.openapi.maps import (
    fix_map_operations,
    publish_server_map_limits,
)
from fastgeoapi.pygeoapi.openapi.overrides import (
    allow_unlocated_features,
    describe_filter_parameters,
    describe_tilesets,
    drop_unfiltered_cql2_operations,
    drop_unused_tags,
    dump_openapi,
    fix_conformance_and_collections_responses,
    fix_queryables_response_schema,
    fix_resolved_document,
    fix_tileset_list_response,
    keep_json_bodies,
    keep_json_formats,
    type_execute_request_maps,
)
from fastgeoapi.pygeoapi.openapi.security import (
    augment_security,
)

__all__ = [
    "allow_unlocated_features",
    "augment_security",
    "describe_filter_parameters",
    "describe_tilesets",
    "drop_unfiltered_cql2_operations",
    "drop_unused_tags",
    "dump_openapi",
    "fix_conformance_and_collections_responses",
    "fix_edr_operations",
    "fix_map_operations",
    "fix_queryables_response_schema",
    "fix_resolved_document",
    "fix_tileset_list_response",
    "keep_json_bodies",
    "keep_json_formats",
    "publish_server_map_limits",
    "type_execute_request_maps",
]
