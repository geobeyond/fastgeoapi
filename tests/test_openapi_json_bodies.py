"""``keep_json_bodies`` and ``keep_json_formats`` on pygeoapi-like documents.

pygeoapi declares HTML next to JSON on most of its responses. A tool
generated from a response that can answer HTML has no output schema,
while the MCP server receives JSON from pygeoapi unless the request asks
for another format with ``f``.
"""

from openapi_pydantic.v3.v3_0 import OpenAPI, Parameter

from fastgeoapi.pygeoapi.openapi import keep_json_bodies, keep_json_formats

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


F = {
    "name": "f",
    "in": "query",
    "schema": {"type": "string", "enum": ["json", "html", "jsonld"], "default": "json"},
}


def _formats_document(*media_types: str) -> dict:
    return {
        "openapi": "3.0.2",
        "info": {"title": "test", "version": "1"},
        "paths": {
            "/": {
                "get": {
                    "parameters": [{"$ref": "#/components/parameters/f"}],
                    "responses": {"200": _response(*media_types)},
                }
            },
            "/items": {
                "get": {
                    "parameters": [{**F, "schema": {**F["schema"], "enum": ["json", "csv"]}}],
                    "responses": {"200": _response(*media_types)},
                }
            },
        },
        "components": {"parameters": {"f": F}},
    }


def _enums(openapi: OpenAPI) -> list[list | None]:
    """Give the inline enum of ``f`` per operation, None for a reference."""
    enums = []
    for path in ("/", "/items"):
        operation = openapi.paths[path].get
        assert operation and operation.parameters
        (parameter,) = operation.parameters
        enums.append(parameter.param_schema.enum if isinstance(parameter, Parameter) else None)
    return enums


def test_an_operation_answering_json_offers_only_json_formats():
    openapi = keep_json_formats(OpenAPI.model_validate(_formats_document("application/json")))

    assert _enums(openapi) == [["json", "jsonld"], ["json"]]


def test_the_shared_format_parameter_is_left_alone():
    openapi = keep_json_formats(OpenAPI.model_validate(_formats_document("application/json")))

    assert openapi.components and openapi.components.parameters
    shared = openapi.components.parameters["f"]
    assert isinstance(shared, Parameter)
    assert shared.param_schema.enum == ["json", "html", "jsonld"]


def test_an_operation_answering_html_keeps_its_formats():
    document = _formats_document("application/json", "text/html")

    openapi = keep_json_formats(OpenAPI.model_validate(document))

    assert _enums(openapi) == [None, ["json", "csv"]]
