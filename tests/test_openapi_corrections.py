"""The corrections of the OpenAPI document on cases the generated documents leave out."""

import json

import pytest
from openapi_pydantic.v3.v3_0 import OpenAPI, SecurityScheme
from pydantic_core import ValidationError

INFO = {"title": "test", "version": "1"}
OK = {"200": {"description": "ok"}}
CRS84 = "http://www.opengis.net/def/crs/OGC/1.3/CRS84"


def _document(paths: dict, **extra) -> dict:
    return {"openapi": "3.0.2", "info": INFO, "paths": paths, **extra}


def _dump(openapi: OpenAPI) -> dict:
    return openapi.model_dump(mode="json", by_alias=True, exclude_none=True)


API_KEY = "pygeoapi apiKey"
JWKS_SCHEMES = [
    SecurityScheme(type="oauth2", flows={"clientCredentials": {"tokenUrl": "t", "scopes": {}}}),
    SecurityScheme(type="http", scheme="bearer", bearerFormat="JWT"),
]


def _augment(paths: dict, schemes: list[SecurityScheme] | None = None, **extra) -> dict:
    from fastgeoapi.pygeoapi.openapi import augment_security

    if schemes is None:
        schemes = [SecurityScheme(type="apiKey", name="X-API-KEY", security_scheme_in="header")]
    return _dump(augment_security(json.dumps(_document(paths, **extra)), schemes))


def test_every_method_is_secured_and_may_answer_401():
    methods = ("get", "post", "options", "delete")
    doc = _augment({"/c": {m: {"responses": OK} for m in methods}}, components={"schemas": {}})

    for method in methods:
        operation = doc["paths"]["/c"][method]
        assert operation["security"] == [{API_KEY: []}]
        assert "401" in operation["responses"]
    assert "404" in doc["paths"]["/c"]["options"]["responses"]
    assert "404" not in doc["paths"]["/c"]["get"]["responses"]
    assert doc["components"]["securitySchemes"] == {
        API_KEY: {"type": "apiKey", "name": "X-API-KEY", "in": "header"}
    }


def test_an_operation_without_responses_gets_no_401():
    doc = _augment({"/c": {"get": {"responses": {}}}})

    assert doc["paths"]["/c"]["get"]["security"] == [{API_KEY: []}]
    assert doc["paths"]["/c"]["get"]["responses"] == {}


def test_the_openapi_path_stays_public():
    doc = _augment({"/openapi": {"get": {"responses": OK}}, "/c": {"get": {"responses": OK}}})

    assert list(doc["paths"]) == ["/openapi", "/c"]
    assert "security" not in doc["paths"]["/openapi"]["get"]
    assert doc["paths"]["/openapi"]["get"]["responses"] == OK


def test_a_collection_named_after_openapi_is_secured():
    doc = _augment({"/collections/openapi-docs/items": {"get": {"responses": OK}}})

    operation = doc["paths"]["/collections/openapi-docs/items"]["get"]
    assert operation["security"] == [{API_KEY: []}]


def test_empty_paths_stay_empty():
    assert _augment({})["paths"] == {}


def test_a_scheme_of_another_type_declares_no_scheme():
    doc = _augment(
        {"/c": {"get": {"responses": OK}}},
        [SecurityScheme(type="mutualTLS")],
        components={"schemas": {}},
    )

    assert doc["components"]["securitySchemes"] == {}


def test_a_document_without_components_gets_none():
    assert "components" not in _augment({"/c": {"get": {"responses": OK}}})


def test_an_invalid_document_is_refused():
    from fastgeoapi.pygeoapi.openapi import augment_security

    with pytest.raises(ValidationError):
        augment_security("{}", [])


def _execute(request_body: dict, **components) -> dict:
    from fastgeoapi.pygeoapi.openapi import type_execute_request_maps

    paths = {"/processes/p/execution": {"post": {"requestBody": request_body, "responses": OK}}}
    doc = _document(paths, components=components)
    return _dump(type_execute_request_maps(OpenAPI.model_validate(doc)))


def test_an_execute_body_that_references_nothing_is_left_alone():
    body = {"$ref": "#/components/requestBodies/missing"}

    doc = _execute(body)

    assert doc["paths"]["/processes/p/execution"]["post"]["requestBody"] == body


def test_an_execute_schema_without_properties_is_left_alone():
    body = {"content": {"application/json": {"schema": {"type": "object"}}}}

    doc = _execute(body)

    request_body = doc["paths"]["/processes/p/execution"]["post"]["requestBody"]
    assert request_body["content"]["application/json"]["schema"] == {"type": "object"}


def test_a_format_parameter_with_only_json_values_stays_shared():
    from fastgeoapi.pygeoapi.openapi import keep_json_formats

    f = {"name": "f", "in": "query", "schema": {"type": "string", "enum": ["json", "jsonld"]}}
    operation = {
        "parameters": [{"$ref": "#/components/parameters/f"}],
        "responses": {"200": {"description": "ok", "content": {"application/json": {}}}},
    }
    doc = _document({"/c": {"get": operation}}, components={"parameters": {"f": f}})

    result = _dump(keep_json_formats(OpenAPI.model_validate(doc)))

    assert result["paths"]["/c"]["get"]["parameters"] == [{"$ref": "#/components/parameters/f"}]


def _edr_capabilities():
    from fastgeoapi.interfaces.providers import EdrCapabilities, EdrFormat, EdrParameter

    return EdrCapabilities(
        query_types=("position",),
        crs=(CRS84,),
        default_crs=CRS84,
        formats=(EdrFormat.COVERAGEJSON,),
        parameters=(EdrParameter(name="t", label="T", unit="K"),),
    )


def _fix_position_query(operation: dict) -> dict:
    from fastgeoapi.pygeoapi.openapi import fix_edr_operations

    doc = _document({"/collections/c/position": {"get": operation}})
    result = fix_edr_operations(
        OpenAPI.model_validate(doc), {"resources": {"c": {}}}, {"c": _edr_capabilities()}, {}
    )
    return _dump(result)["paths"]["/collections/c/position"]["get"]


def test_an_edr_query_without_datetime_nor_limit_keeps_its_description_and_response():
    response = {"$ref": "#/components/responses/Coverage"}

    published = _fix_position_query({"parameters": [], "responses": {"200": response}})

    assert [p["name"] for p in published["parameters"]] == ["coords", "parameter-name", "crs", "f"]
    assert "description" not in published
    assert published["responses"]["200"] == response


@pytest.mark.parametrize(("default", "expected"), [("png", "png"), ("svg", "jpeg")])
def test_the_map_format_default_is_one_the_provider_draws(default, expected):
    from fastgeoapi.interfaces.providers import MapCapabilities, MapFormat
    from fastgeoapi.pygeoapi.openapi import fix_map_operations

    f = {
        "name": "f",
        "in": "query",
        "schema": {"type": "string", "enum": ["png"], "default": default},
    }
    response = {"$ref": "#/components/responses/Map"}
    operation = {"parameters": [f], "responses": {"200": response}}
    doc = _document({"/collections/c/map": {"get": operation}})
    capabilities = MapCapabilities(
        crs=(CRS84,), default_crs=CRS84, formats=(MapFormat.JPEG, MapFormat.PNG), styles=()
    )
    config = {"resources": {"c": {"providers": [{"type": "map"}]}}}

    result = fix_map_operations(OpenAPI.model_validate(doc), config, {}, {"c": capabilities})

    published = _dump(result)["paths"]["/collections/c/map"]["get"]
    schema = next(p for p in published["parameters"] if p["name"] == "f")["schema"]
    assert (schema["enum"], schema["default"]) == (["jpeg", "png"], expected)
    assert published["responses"]["200"] == response


def test_a_tileset_list_with_another_response_keeps_it():
    from fastgeoapi.pygeoapi.openapi import fix_tileset_list_response

    response = {"$ref": "#/components/responses/Other"}
    doc = _document({"/collections/c/tiles": {"get": {"responses": {"200": response}}}})

    result = _dump(fix_tileset_list_response(OpenAPI.model_validate(doc)))

    assert result["paths"]["/collections/c/tiles"]["get"]["responses"]["200"] == response


def _drop_unfiltered(providers: list[dict]) -> dict:
    from fastgeoapi.pygeoapi.openapi import drop_unfiltered_cql2_operations

    items = {"get": {"responses": OK}, "post": {"responses": OK}}
    doc = _document({"/collections/c/items": items})
    config = {"resources": {"c": {"type": "collection", "providers": providers}}}
    return _dump(drop_unfiltered_cql2_operations(OpenAPI.model_validate(doc), config))


def test_a_collection_without_items_provider_keeps_the_post():
    doc = _drop_unfiltered([{"type": "tile", "name": "MVT-tippecanoe"}])

    assert "post" in doc["paths"]["/collections/c/items"]


def test_an_unknown_provider_loses_the_post():
    doc = _drop_unfiltered([{"type": "feature", "name": "no.such.Provider"}])

    assert "post" not in doc["paths"]["/collections/c/items"]


def test_a_scheme_of_another_type_among_valid_ones_declares_no_scheme():
    schemes = [
        SecurityScheme(type="apiKey", name="X-API-KEY", security_scheme_in="header"),
        SecurityScheme(type="mutualTLS"),
    ]

    doc = _augment({"/c": {"get": {"responses": OK}}}, schemes, components={"schemas": {}})

    assert doc["components"]["securitySchemes"] == {}


def test_an_execute_map_with_a_declared_type_keeps_it():
    inputs = {"type": "array", "additionalProperties": {"type": "string"}}
    schema = {"type": "object", "properties": {"inputs": inputs}}
    body = {"content": {"application/json": {"schema": schema}}}

    doc = _execute(body)

    request_body = doc["paths"]["/processes/p/execution"]["post"]["requestBody"]
    properties = request_body["content"]["application/json"]["schema"]["properties"]
    assert properties["inputs"]["type"] == "array"


def test_a_query_parameter_other_than_f_keeps_its_values():
    from fastgeoapi.pygeoapi.openapi import keep_json_formats

    mode = {"name": "mode", "in": "query", "schema": {"type": "string", "enum": ["json", "html"]}}
    operation = {
        "parameters": [mode],
        "responses": {"200": {"description": "ok", "content": {"application/json": {}}}},
    }
    doc = _document({"/c": {"get": operation}})

    result = _dump(keep_json_formats(OpenAPI.model_validate(doc)))

    assert result["paths"]["/c"]["get"]["parameters"][0]["schema"]["enum"] == ["json", "html"]


def test_a_resource_that_is_not_a_collection_keeps_the_post():
    from fastgeoapi.pygeoapi.openapi import drop_unfiltered_cql2_operations

    items = {"get": {"responses": OK}, "post": {"responses": OK}}
    doc = _document({"/collections/c/items": items})
    providers = [{"type": "feature", "name": "no.such.Provider"}]
    config = {"resources": {"c": {"type": "stac-collection", "providers": providers}}}

    result = _dump(drop_unfiltered_cql2_operations(OpenAPI.model_validate(doc), config))

    assert "post" in result["paths"]["/collections/c/items"]


def test_a_configured_map_without_mimetype_answers_png():
    from fastgeoapi.pygeoapi.openapi import fix_map_operations

    operation = {"responses": {"200": {"description": "map", "content": {"application/json": {}}}}}
    doc = _document({"/collections/c/map": {"get": operation}})
    config = {"resources": {"c": {"providers": [{"type": "map", "name": "WMSFacade"}]}}}

    result = _dump(fix_map_operations(OpenAPI.model_validate(doc), config, {}, {}))

    content = result["paths"]["/collections/c/map"]["get"]["responses"]["200"]["content"]
    assert list(content) == ["image/png"]


def test_an_edr_query_keeps_the_datetime_reference_after_coords():
    datetime = {"$ref": "https://schemas.example/edr.yaml#/components/parameters/datetime"}
    operation = {"parameters": [{"$ref": "#/components/parameters/z"}, datetime], "responses": OK}

    published = _fix_position_query(operation)["parameters"]
    assert published[1] == datetime
    assert [p.get("name") for p in published] == ["coords", None, "parameter-name", "crs", "f"]


def test_no_scheme_declares_no_scheme():
    doc = _augment({"/c": {"get": {"responses": OK}}}, [], components={"schemas": {}})

    assert doc["components"]["securitySchemes"] == {}


def test_every_scheme_is_declared_under_its_type():
    doc = _augment({"/c": {"get": {"responses": OK}}}, JWKS_SCHEMES, components={"schemas": {}})

    schemes = doc["components"]["securitySchemes"]
    assert list(schemes) == ["pygeoapi oauth2", "pygeoapi http"]
    assert schemes["pygeoapi oauth2"]["flows"]["clientCredentials"]["tokenUrl"] == "t"
    assert schemes["pygeoapi http"]["bearerFormat"] == "JWT"


def test_any_declared_scheme_grants_access():
    doc = _augment({"/c": {"get": {"responses": OK}}}, JWKS_SCHEMES, components={"schemas": {}})

    assert doc["paths"]["/c"]["get"]["security"] == [
        {"pygeoapi oauth2": []},
        {"pygeoapi http": []},
    ]


def test_without_a_scheme_the_operations_stay_open():
    doc = _augment({"/c": {"get": {"responses": OK}}}, [], components={"schemas": {}})

    assert "security" not in doc["paths"]["/c"]["get"]
    assert doc["paths"]["/c"]["get"]["responses"] == OK


def test_an_oauth2_scheme_describes_the_jwt_validation():
    doc = _augment({"/c": {"get": {"responses": OK}}}, JWKS_SCHEMES, components={"schemas": {}})

    schemes = doc["components"]["securitySchemes"]
    assert "RFC8725" in schemes["pygeoapi oauth2"]["description"]
    assert schemes["pygeoapi oauth2"]["description"] == schemes["pygeoapi http"]["description"]
