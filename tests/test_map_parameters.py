"""The map parameters fastgeoapi decodes and checks before any provider sees them.

``app.*`` is imported at the top of this module, nowhere else.
"""

from datetime import UTC, datetime
from urllib.parse import urlencode

import pytest
from pygeoapi.api import APIRequest
from starlette.requests import Request

from app.interfaces.providers import MapCapabilities, MapLimits
from app.provider.maps import (
    MapNotAcceptableError,
    MapParameterError,
    MapStyleNotFoundError,
    MapTooLargeError,
)
from app.pygeoapi.api_async.map_parameters import (
    MapOutsideCrs,
    check_map_parameters,
    decode_map_request,
    decode_pygeoapi_map_arguments,
    format_content_datetime,
)
from app.schemas.temporal import TimeInterval

CRS84 = "http://www.opengis.net/def/crs/OGC/1.3/CRS84"
CRS84H = "http://www.opengis.net/def/crs/OGC/0/CRS84h"
WEB_MERCATOR = "http://www.opengis.net/def/crs/EPSG/0/3857"
CAPABILITIES = MapCapabilities(
    crs=(WEB_MERCATOR,), default_crs=WEB_MERCATOR, formats=("png",), styles=("night",)
)
EXTENTS = {"spatial": {"bbox": [-180, -90, 180, 90], "crs": CRS84}}
LIMITS = MapLimits(2048, 2048, None)
ROME = (1379000.0, 5140000.0, 1403000.0, 5160000.0)


def _parse(extents=EXTENTS, style=None, capabilities=CAPABILITIES, accept=None, **params):
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/collections/roads/map",
        "query_string": urlencode(params).encode(),
        "headers": [] if accept is None else [(b"accept", accept.encode())],
    }
    request = APIRequest(Request(scope), ["en-US"])
    return decode_map_request(request, {"extents": extents}, capabilities, style)


def _check(limits=LIMITS, capabilities=CAPABILITIES, **params):
    return check_map_parameters(_parse(capabilities=capabilities, **params), capabilities, limits)


def _decode_pygeoapi(**arguments):
    return decode_pygeoapi_map_arguments({"bbox": list(ROME), "crs": WEB_MERCATOR, **arguments})


def test_the_style_is_decoded_unchecked():
    assert _parse(style="day").style == "day"


def test_parameters_that_are_not_part_of_the_request_are_none():
    parameters = _parse()

    assert (parameters.width, parameters.height) == (None, None)
    assert (parameters.transparent, parameters.format_) == (None, None)


def test_a_query_parameter_outside_ogc_api_maps_reaches_the_provider():
    parameters = _parse(width=16, height=16, quality="high", **{"x-engine-hint": "fast"})

    assert parameters.vendor_params == {"quality": "high", "x-engine-hint": "fast"}


def test_the_parameters_of_ogc_api_maps_are_not_vendor_parameters():
    standard = {
        "bgcolor": "0xFFFFFF",
        "center": "12.5,41.9",
        "center-crs": CRS84,
        "scale-denominator": "5000",
        "mm-per-pixel": "0.28",
        "orientation": "0",
        "void-color": "0x000000",
        "void-transparent": "true",
        "collections": "roads",
        "subset-crs": CRS84,
        "crs-datum": "WGS84",
        "crs-proj-method": "mercator",
        "crs-proj-params": "1",
        "crs-proj-center": "0,0",
        "lang": "en",
        "f": "png",
    }

    assert _parse(width=16, height=16, **standard).vendor_params == {}


@pytest.mark.parametrize("value", ["0", "-3", "1.5", "wide"])
def test_width_and_height_must_be_positive_integers(value):
    for name in ("width", "height"):
        with pytest.raises(MapParameterError):
            _parse(**{name: value})


@pytest.mark.parametrize(
    "bbox", ["1,2,3", "1,2,3,4,5", "1,2,3,4,5,6,7", "a,b,c,d", "nan,0,1,1", "inf,0,1,1"]
)
def test_a_bbox_needs_four_or_six_finite_numbers(bbox):
    with pytest.raises(MapParameterError):
        _parse(bbox=bbox)


def test_a_bbox_of_four_numbers_has_no_vertical_extent():
    assert _parse(bbox="12.4,41.8,12.6,42.0").vertical_extent is None


@pytest.mark.parametrize("bbox_crs", [None, CRS84H, "[OGC:CRS84h]", "OGC:CRS84h"])
def test_a_bbox_of_six_numbers_is_three_dimensional(bbox_crs):
    params = {"bbox": "12.4,41.8,0,12.6,42.0,1000"}
    if bbox_crs is not None:
        params["bbox-crs"] = bbox_crs

    parameters = _parse(**params)

    assert parameters.vertical_extent == (0.0, 1000.0)
    assert parameters.bbox[0] == pytest.approx(1380361.7, abs=1.0)
    assert len(parameters.bbox) == 4


def test_a_bbox_of_six_numbers_needs_a_three_dimensional_crs():
    with pytest.raises(MapParameterError):
        _parse(bbox="12.4,41.8,0,12.6,42.0,1000", **{"bbox-crs": CRS84})


def test_a_bbox_of_four_numbers_needs_a_two_dimensional_crs():
    with pytest.raises(MapParameterError):
        _parse(bbox="12.4,41.8,12.6,42.0", **{"bbox-crs": CRS84H})


def test_a_bbox_whose_vertical_extent_is_upside_down_is_refused():
    with pytest.raises(MapParameterError):
        _parse(bbox="12.4,41.8,1000,12.6,42.0,0")


def test_a_bbox_of_six_numbers_and_a_subset_of_h_are_refused_together():
    extents = {**EXTENTS, "h": {"interval": [0, 5000]}}

    assert _parse(extents=extents, subset="h(0:100)").subsets == {"h": [0, 100]}
    with pytest.raises(MapParameterError):
        _parse(extents=extents, bbox="12.4,41.8,0,12.6,42.0,1000", subset="h(0:100)")


def test_an_extent_of_six_numbers_covers_the_map_without_vertical_extent():
    rome = {"spatial": {"bbox": [12.4, 41.8, 0, 12.6, 42.0, 100], "crs": CRS84}}

    parameters = _parse(extents=rome, width=64, height=64)

    assert parameters.vertical_extent is None
    assert parameters.bbox[0] == pytest.approx(1380361.7, abs=1.0)


def test_a_degenerate_bbox_is_refused():
    with pytest.raises(MapParameterError):
        _parse(bbox="12,41,12,42")


def test_a_bbox_upside_down_is_refused():
    with pytest.raises(MapParameterError):
        _parse(bbox="12,42,13,41")


def test_a_bbox_entirely_outside_the_crs_is_a_map_outside_it():
    outside = _parse(bbox="-1000000,25000000,1000000,30000000", **{"bbox-crs": WEB_MERCATOR})

    assert outside == MapOutsideCrs(bbox=(-1e6, 2.5e7, 1e6, 3e7), crs=WEB_MERCATOR)


def test_a_bbox_above_the_poles_of_web_mercator_is_a_map_outside_it():
    outside = _parse(bbox="10,86,20,89", **{"bbox-crs": CRS84})

    assert isinstance(outside, MapOutsideCrs)
    assert outside.crs == WEB_MERCATOR


def test_a_bbox_in_another_crs_is_not_clipped():
    capabilities = MapCapabilities(
        crs=(WEB_MERCATOR, CRS84), default_crs=CRS84, formats=("png",), styles=()
    )

    parameters = _parse(capabilities=capabilities, bbox="170,-10,-170,10", width=16, height=16)

    assert parameters.bbox == (170.0, -10.0, -170.0, 10.0)


def test_without_crs_the_map_is_drawn_in_the_default_crs():
    capabilities = MapCapabilities(
        crs=(WEB_MERCATOR, CRS84), default_crs=CRS84, formats=("png",), styles=()
    )

    assert _parse(capabilities=capabilities, width=16, height=16).crs == CRS84


def test_a_crs_the_provider_does_not_draw_is_refused():
    with pytest.raises(MapParameterError):
        _parse(crs=CRS84)


def test_the_crs_takes_the_spelling_the_provider_declares():
    assert _parse(crs="EPSG:3857").crs == WEB_MERCATOR
    assert _parse(crs=WEB_MERCATOR.lower()).crs == WEB_MERCATOR


@pytest.mark.parametrize("name", ["crs", "bbox-crs"])
@pytest.mark.parametrize("curie", ["[FOO:1]", "[OGC:CRS84h]", "OGC:unknown"])
def test_a_curie_pygeoapi_cannot_read_is_a_bad_parameter(name, curie):
    with pytest.raises(MapParameterError):
        _parse(bbox="12.4,41.8,12.6,42.0", **{name: curie})


def test_the_canonical_crs84_uri_is_a_valid_bbox_crs():
    parameters = _parse(bbox="12.4,41.8,12.6,42.0", **{"bbox-crs": CRS84})

    assert parameters.crs == WEB_MERCATOR
    assert 1_380_000 < parameters.bbox[0] < 1_381_000


def test_a_bbox_crs_outside_the_published_ones_is_refused():
    with pytest.raises(MapParameterError):
        _parse(bbox="12.4,41.8,12.6,42.0", **{"bbox-crs": "4326"})


def test_the_format_named_by_f_is_decoded_unchecked():
    assert _parse(f="jpeg").format_ == "jpeg"


@pytest.mark.parametrize("accept", ["image/jpeg", "text/html", "image/jpeg, text/html"])
def test_an_accept_without_a_drawn_format_or_a_wildcard_is_not_acceptable(accept):
    with pytest.raises(MapNotAcceptableError) as error:
        _parse(accept=accept, width=16, height=16)

    assert error.value.http_status_code == 406


@pytest.mark.parametrize(
    "accept",
    [
        None,
        "*/*",
        "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    ],
)
def test_a_request_without_a_format_preference_decodes_no_format(accept):
    assert _parse(accept=accept, width=16, height=16).format_ is None


@pytest.mark.parametrize(
    "accept", ["image/*", "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8"]
)
def test_an_accept_of_any_image_selects_the_first_declared_image_format(accept):
    assert _parse(accept=accept, width=16, height=16).format_ == "png"


@pytest.mark.parametrize(
    ("accept", "drawn"),
    [
        ("image/jpeg;q=0.5, image/png", "png"),
        ("image/jpeg, image/png;q=0.5", "jpeg"),
        ("image/tiff, image/jpeg;q=0.2", "jpeg"),
    ],
)
def test_the_accepted_format_the_client_prefers_is_drawn(accept, drawn):
    capabilities = MapCapabilities(
        crs=(WEB_MERCATOR,), default_crs=WEB_MERCATOR, formats=("png", "jpeg"), styles=()
    )

    assert _parse(capabilities=capabilities, accept=accept, width=16, height=16).format_ == drawn


def test_content_datetime_spans_the_temporal_extent():
    begin, end = "2020-01-01T00:00:00Z", "2021-06-30T12:00:00Z"

    assert format_content_datetime({"temporal": {"begin": begin, "end": None}}) == f"{begin}/.."
    assert format_content_datetime({"temporal": {"begin": None, "end": end}}) == f"../{end}"
    assert format_content_datetime({"temporal": {"begin": begin, "end": end}}) == f"{begin}/{end}"
    assert format_content_datetime({"temporal": {"begin": begin, "end": begin}}) == begin
    parsed = datetime(2020, 1, 1, tzinfo=UTC)
    assert format_content_datetime({"temporal": {"begin": parsed, "end": None}}) == f"{begin}/.."


def test_a_collection_without_time_has_no_content_datetime():
    assert format_content_datetime(EXTENTS) is None
    assert format_content_datetime({**EXTENTS, "temporal": {"begin": None, "end": None}}) is None


def test_without_a_bbox_the_map_covers_the_collection_extent():
    rome = {"spatial": {"bbox": [12.4, 41.8, 12.6, 42.0], "crs": CRS84}}
    wide = _parse(width=64, height=64)
    narrow = _parse(extents=rome, width=64, height=64)

    assert narrow.bbox != wide.bbox
    assert narrow.bbox[0] == pytest.approx(1380361.7, abs=1.0)
    assert narrow.bbox[2] == pytest.approx(1402625.6, abs=1.0)


def test_an_extent_without_a_crs_is_read_as_crs84():
    rome = {"spatial": {"bbox": [12.4, 41.8, 12.6, 42.0]}}

    assert _parse(extents=rome, width=64, height=64).bbox[0] == pytest.approx(1380361.7, abs=1.0)


def test_without_datetime_the_map_has_none():
    assert _parse(width=16, height=16).datetime_ is None


@pytest.mark.parametrize(
    "value",
    [
        "yesterday",
        "2020-13-01",
        "2020-01-01/2020-02-01/2020-03-01",
        "2021-01-01/2020-01-01",
        "../..",
    ],
)
def test_a_datetime_that_cannot_be_read_is_refused(value):
    with pytest.raises(MapParameterError):
        _parse(width=16, height=16, datetime=value)


def test_the_route_passes_the_datetime_parsed():
    parameters = _parse(width=16, height=16, datetime="2020-05-01T12:30:00+02:00/..")

    assert parameters.datetime_ == TimeInterval(datetime(2020, 5, 1, 10, 30, tzinfo=UTC), None)
    assert isinstance(parameters.datetime_, TimeInterval)


def test_a_style_the_provider_does_not_declare_is_not_found():
    with pytest.raises(MapStyleNotFoundError) as error:
        _check(style="day")

    assert error.value.http_status_code == 404


def test_a_style_the_provider_declares_reaches_it():
    assert _check(style="night").style == "night"


def test_a_request_without_size_transparency_or_format_takes_the_defaults():
    parameters = _check()

    assert (parameters.width, parameters.height) == (500, 300)
    assert (parameters.transparent, parameters.format_) == (True, "png")


def test_a_map_above_a_side_is_too_large():
    with pytest.raises(MapTooLargeError) as error:
        _check(width=2049)

    assert error.value.http_status_code == 413
    assert _check(width=2048).width == 2048


def test_a_map_above_the_pixels_is_too_large():
    with pytest.raises(MapTooLargeError):
        _check(MapLimits(2048, 2048, 1_000_000), width=1001, height=1000)


def test_without_max_pixels_only_the_sides_count():
    parameters = _check(width=2048, height=2048)

    assert (parameters.width, parameters.height) == (2048, 2048)


def test_a_format_the_provider_does_not_declare_is_refused():
    with pytest.raises(MapParameterError) as error:
        _check(f="jpeg")

    assert error.value.http_status_code == 400


def test_f_html_is_refused_when_the_provider_draws_no_html():
    with pytest.raises(MapParameterError):
        _check(f="html")


def test_an_accept_with_a_wildcard_gets_the_first_declared_format():
    assert _check(accept="*/*").format_ == "png"


def test_the_datetime_pygeoapi_passes_is_parsed():
    parameters = _decode_pygeoapi(datetime_="2020-01-01/..")

    assert parameters.datetime_ == TimeInterval(datetime(2020, 1, 1, tzinfo=UTC), None)


def test_a_datetime_pygeoapi_passes_that_cannot_be_read_is_a_bad_parameter():
    with pytest.raises(MapParameterError) as error:
        _decode_pygeoapi(datetime_="yesterday")

    assert error.value.http_status_code == 400


@pytest.mark.parametrize(("text", "value"), [("TRUE", True), ("false", False), (False, False)])
def test_the_transparent_pygeoapi_passes_is_decoded_as_a_boolean(text, value):
    assert _decode_pygeoapi(transparent=text).transparent is value


def test_the_html_format_pygeoapi_passes_decodes_no_format():
    assert _decode_pygeoapi(format_="html").format_ is None


def test_the_crs_pygeoapi_lowercases_takes_the_spelling_the_provider_declares():
    decoded = _decode_pygeoapi(crs=WEB_MERCATOR.lower())

    assert check_map_parameters(decoded, CAPABILITIES, LIMITS).crs == WEB_MERCATOR


@pytest.mark.parametrize("crs", [CRS84, "4326"])
def test_a_crs_pygeoapi_passes_that_the_provider_does_not_declare_is_refused(crs):
    with pytest.raises(MapParameterError):
        check_map_parameters(_decode_pygeoapi(crs=crs), CAPABILITIES, LIMITS)


@pytest.mark.parametrize("size", [0, -3])
def test_a_size_pygeoapi_passes_that_is_not_positive_is_refused(size):
    with pytest.raises(MapParameterError) as error:
        check_map_parameters(_decode_pygeoapi(width=size), CAPABILITIES, LIMITS)

    assert not isinstance(error.value, MapTooLargeError)
