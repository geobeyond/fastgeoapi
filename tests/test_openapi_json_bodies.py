"""``keep_json_bodies`` on responses shaped like pygeoapi's.

pygeoapi declares HTML next to JSON on most of its responses. A tool
generated from a response that can answer HTML has no output schema,
while the MCP server always receives JSON from pygeoapi.
"""

from openapi_pydantic.v3.v3_0 import OpenAPI

from fastgeoapi.pygeoapi.openapi import keep_json_bodies

SCHEMA = {"type": "object"}


def _response(*media_types: str) -> dict:
    return {
        "description": "a response",
        "content": {media_type: {"schema": SCHEMA} for media_type in media_types},
    }


def _document(response: dict) -> dict:
    return {
        "openapi": "3.0.2",
        "info": {"title": "test", "version": "1"},
        "paths": {"/conformance": {"get": {"responses": {"200": response}}}},
        "components": {"responses": {"Shared": response}},
    }


def _media_types(openapi: OpenAPI) -> tuple[list[str], list[str]]:
    inline = openapi.paths["/conformance"].get.responses["200"].content
    assert openapi.components and openapi.components.responses
    shared = openapi.components.responses["Shared"].content
    return list(inline), list(shared)


def test_html_next_to_json_is_dropped():
    response = _response("application/json", "text/html", "application/ld+json")

    openapi = keep_json_bodies(OpenAPI.model_validate(_document(response)))

    expected = ["application/json", "application/ld+json"]
    assert _media_types(openapi) == (expected, expected)


def test_a_response_without_json_is_kept_whole():
    response = _response("image/png", "text/html")

    openapi = keep_json_bodies(OpenAPI.model_validate(_document(response)))

    assert _media_types(openapi) == (["image/png", "text/html"], ["image/png", "text/html"])


def test_a_json_type_with_parameters_counts_as_json():
    response = _response("application/geo+json; charset=utf-8", "text/html")

    openapi = keep_json_bodies(OpenAPI.model_validate(_document(response)))

    expected = ["application/geo+json; charset=utf-8"]
    assert _media_types(openapi) == (expected, expected)
