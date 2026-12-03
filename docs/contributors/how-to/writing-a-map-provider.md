---
icon: material/map-outline
---

# :material-map-outline: Writing a map provider

Map providers respond to OGC API - Maps requests. fastgeoapi serves the generated map images at
`/collections/{collectionId}/map` and
`/collections/{collectionId}/styles/{styleId}/map`.

pygeoapi serves maps through a synchronous route, which calls the `query`
method of the collection's map provider. When dealing with a native map provider,
fastgeoapi uses an asynchronous route instead, implemented
in `app/pygeoapi/api_async/maps.py`.

Native map providers are those that:

1. Implement the `AsyncMapProvider` protocol.
2. Set their `native_async` property to `True`.

The responsibilities are divided as follows:

- The map route decodes the parameters of the request, enforces the
  configuration of the collection and of the server, and sets the response
  headers, including the cache headers.
- The provider checks the decoded parameters against its own configuration
  and renders the map.

This page describes the members a native map provider must implement, how
the parameters of a request are checked, and how to test a provider with the
contract test suite. The general structure of a fastgeoapi provider, and the
mixins it is built from, are described in
[Writing an async provider](writing-an-async-provider.md).

## The `AsyncMapProvider` protocol

A native map provider must implement every member of the `AsyncMapProvider`
protocol, which is defined in `app/interfaces/providers.py`.

fastgeoapi checks each native map provider when it loads its configuration, at
startup and at every configuration reload. When a member is missing, the
configuration is rejected with an error that names the provider class and the
missing member. If the rejected configuration is a reload, the previous
configuration remains in service.

The following class implements every member of the protocol:

```python
from pygeoapi.provider.base import BaseProvider

from app.interfaces.providers import (
    DecodedMapRequestParameters,
    MapCapabilities,
    MapFormat,
    MapLimits,
    MapParameters,
    NotRenderedMap,
    RenderedMap,
)
from app.provider.base import AsyncProviderMixin, StorageBackedMixin

WEB_MERCATOR = "http://www.opengis.net/def/crs/EPSG/0/3857"


class MyMapProvider(AsyncProviderMixin, StorageBackedMixin, BaseProvider):
    THREAD_SAFE = True
    native_async = True

    @property
    def limits(self) -> MapLimits:
        return MapLimits(max_width=2048, max_height=2048)

    @property
    def capabilities(self) -> MapCapabilities:
        return MapCapabilities(
            crs=(WEB_MERCATOR,),
            default_crs=WEB_MERCATOR,
            formats=(MapFormat.PNG,),
            styles=("night",),
        )

    def check_map_parameters(self, parameters: DecodedMapRequestParameters) -> MapParameters: ...

    async def arender_map(self, parameters: MapParameters) -> RenderedMap | NotRenderedMap: ...

    async def aget_version(self, parameters: MapParameters) -> str | None: ...

    def close(self) -> None: ...
```

### `limits`

`limits` specifies the largest map the provider can render, as a `MapLimits`
object:

- `max_width` and `max_height` are the largest width and height of a map, in
  pixels.
- `max_pixels` is the maximum number of pixels that a rendered map can contain, regardless of `max_width`
  and `max_height`. It is optional, and should be set only when the rendering engine has its own limit on the area
  of an image.

The server also defines map limits, through the settings
`FASTGEOAPI_MAPS_MAX_WIDTH`, `FASTGEOAPI_MAPS_MAX_HEIGHT` and
`FASTGEOAPI_MAPS_MAX_PIXELS`. These take precedence over the provider limits: if a server limit is
lower than the corresponding provider limit, the server limit applies. The lower of the two limits
is published in the OpenAPI document as the `maximum` of the `width` and
`height` parameters.

### `capabilities`

`capabilities` specifies the rendering capabilities of the provider:

- `crs`: coordinate reference systems (CRSs) the provider can render maps in. Each CRS is an OGC CRS URI (as recognized by pyproj), such as
  `http://www.opengis.net/def/crs/EPSG/0/3857`. The order of the CRSs has no
  effect.
- `default_crs`: CRS used when the request does not include the `crs`
  parameter. It must be one of the CRSs in `crs`. The provider chooses it when it is instantiated, typically from the `storage_crs` of its
  definition.
- `formats`: output formats the provider can encode maps in. Each
  format is a member of `MapFormat`, which has one member for each encoding requirement
  class of OGC API - Maps: PNG, JPEG, JPEG XL, TIFF, SVG and HTML.
- `styles`: names of the styles of the collection.

The declared capabilities determine the published API:

- The OpenAPI document lists the CRSs as the allowed values of the `crs`
  parameter, with `default_crs` as its default, and the formats as the
  allowed values of the `f` parameter.
- The collection description lists the CRSs in `crs`, with `default_crs`
  first, and links one map for each format. When `default_crs` is not CRS84,
  the description also includes `storageCrs`, set to `default_crs`, and
  `storageCrsBbox`.
- `/conformance` lists the conformance classes that follow from the
  capabilities: `core`, `collection-map`, `crs`, and the class of each
  format. A provider does not declare conformance classes itself.

### `check_map_parameters()`

The `check_map_parameters()` method validates the already decoded parameters
of a request against the provider's own configuration. The [How the parameters are checked](#how-the-parameters-are-checked)
section describes this method in detail.

### `arender_map()`

The `arender_map()` method renders a map image. It returns a `RenderedMap`,
which holds the encoded image and the version of the data used to render it
(see
[Versions and HTTP caching](#versions-and-http-caching)). When the map cannot
be rendered at the time of the request, it returns a `NotRenderedMap`
instead, as described in [Load and errors](#load-and-errors).

The rendered map must cover exactly `parameters.bbox`, expressed in
`parameters.crs`. The map route returns these values in the `Content-Bbox`
and `Content-Crs` response headers.

### `aget_version()`

The `aget_version()` method returns the version of the map image without
rendering it, or None when the version is unknown. fastgeoapi uses the version to
build the `ETag` of the map, as described in the next section.

### Versions and HTTP caching

#### Map version requirements

A version is a string chosen by the provider. It identifies the state of the
resources used to render the map image:

- Data
- Provider definition
- Styles
- Rendering engine, when it is not part of fastgeoapi's Python sources, such
  as an external library or binary

The version must change whenever any of these changes. Its format is free:
it may be, for example, the `ETag` of the data object in a bucket, a
modification time, or a digest of several such values.

The version does not need to include the request parameters (bbox,
size, style name, format, vendor parameters and so on) or the
version of fastgeoapi: fastgeoapi adds both when it builds the `ETag`.

Map providers return a version in two places:

- `aget_version()` returns the current version, without rendering.
- `arender_map()` returns, in `RenderedMap.version`, the version of the data
  used to render the image. If the data changes after a call to
  `aget_version()`, this version differs from the one that call returned.

`RenderedMap.version` must identify the data used to render the image:

- When the provider can pin its reads to one version of the data, it must do
  so, and return that version even if a newer version becomes available
  during rendering. `CachedRanges` pins its reads with `if_match`. The
  provider must fail rather than combine data from two versions.
- When the reads cannot be pinned, as for a local file, the provider must
  read the version again after rendering, and return None if the version has
  changed.

Either method returns None when the version is unknown. A map whose version
is None is served without cache headers.

#### `ETag` construction

HTTP caching is enabled when the setting `FASTGEOAPI_HTTP_MAX_AGE_SECONDS`
is greater than 0. In that case, the map route builds the `ETag` of a map as
a SHA-256 digest of the following values:

1. Digest of fastgeoapi's Python sources, so that a different version of
   fastgeoapi never produces the same `ETag`
2. Collection name
3. Resource kind, `map`
4. The map version returned by the provider
5. Every field of the `MapParameters` object returned by
   `check_map_parameters()`, including `vendor_params`
6. Response `Content-Encoding`, if any

As a result, requests with different parameters receive different `ETag`s.

The map route processes a request as follows:

1. After the parameters have been checked, it calls `aget_version()`. When
   the version is None, or when the call raises an exception, the response
   has no cache headers. An exception other than `ProviderGenericError` is
   also logged as a warning.
2. When the request includes an `If-None-Match` header that matches the
   `ETag`, the response status is 304, and `arender_map()` is not called.
3. Otherwise, it calls `arender_map()`, and builds the `ETag` of the response
   from `RenderedMap.version`, not from the version returned in step 1.

A response with an `ETag` also includes the `Cache-Control` header, with a
`max-age` of `FASTGEOAPI_HTTP_MAX_AGE_SECONDS`, and the `Vary` header.
`Cache-Control` is `private` when fastgeoapi authenticates requests, and
`public` otherwise.

### Additional response headers

A `RenderedMap` may carry `extra_headers`: response headers specific to the
provider, such as `X-Render-Time`.

However, note that the following headers are reserved for the map route itself
and cannot be set by the provider:

- `Content-Type`,
- `Content-Length`,
- `Content-Encoding`,
- `Content-Crs`,
- `Content-Bbox`,
- `Content-Datetime`,
- `Cache-Control`,
- `ETag`,
- `Expires`,
- `Last-Modified`,
- `Vary`,
- `Retry-After`.

If the provider sets any of these headers, the map route ignores it and logs
a warning.

### `close()`

The `close()` method is where providers should clean up and release any resources that may be held.
This must not block, and it may be called more than once.
On a configuration reload, fastgeoapi calls `close()` on the provider instances that the new
configuration no longer uses.
fastgeoapi calls it from the reloading thread, while those instances may
still be rendering maps for the previous configuration. A
provider that must release resources asynchronously must schedule that work from
`close()`.

## How the parameters are checked

Parameters of a request are checked in three stages.

1. The core fastgeoapi map route first decodes them and checks them against
   its own configuration and that of the collection.
1. The provider then checks the decoded parameters against its own configuration.
1. Finally, the map route checks the size of the map against the server's limits.

### Decoding by the map route

The map route decodes query parameters according to the syntax of
OGC API - Maps, and passes the result to the provider's `check_map_parameters()` method as a
`DecodedMapRequestParameters` object. If a parameter cannot be decoded, fastgeoapi responds
with the status 400, and the provider is not called. The table below shows the fields of
the object and their corresponding values:

| Field             | Value                                                                                                                                                                                                                                                                                                                                                                                                                |
| ----------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `style`           | The `{styleId}` of the path, or `None` for the default style. It is not checked against `capabilities.styles`.                                                                                                                                                                                                                                                                                                       |
| `bbox`            | Four finite numbers: the horizontal part of the request's `bbox`, which can have four or six numbers, transformed from `bbox-crs` into `crs` and clipped to the bounds of `crs`. When the request includes no `bbox`, it is set to the spatial extent of the collection. When the box lies entirely outside the bounds of `crs`, the response status is 204 and the provider is not called.                          |
| `vertical_extent` | The minimum and maximum heights of a `bbox` of six numbers, in metres above the WGS 84 ellipsoid; otherwise `None`.                                                                                                                                                                                                                                                                                                  |
| `width`, `height` | Positive integers, or `None`. They are not checked against any limit.                                                                                                                                                                                                                                                                                                                                                |
| `crs`             | One of the URIs in `capabilities.crs`, spelled as declared. When the request includes no `crs`, it is set to `default_crs`. A CRS that the provider does not declare is rejected with the response status 400.                                                                                                                                                                                                       |
| `transparent`     | A boolean, or `None`.                                                                                                                                                                                                                                                                                                                                                                                                |
| `format_`         | The value of `f`, not checked against `capabilities.formats`. When the request does not include `f`, the format is selected by matching the `Accept` header against `capabilities.formats`. `None` when the request includes neither `f` nor `Accept`, or when the first media type of `Accept` is `*/*`. An `Accept` header that names no declared format and no wildcard is rejected with the response status 406. |
| `datetime_`       | A time instant, as a `datetime`, or a `TimeInterval` whose open end is None, in UTC and checked against the temporal extent of the collection. `None` when the request includes no `datetime`.                                                                                                                                                                                                                       |
| `subsets`         | The values of `subset`, by dimension name, checked against the extents of the collection. `None` when the request includes no `subset`.                                                                                                                                                                                                                                                                              |
| `vendor_params`   | The query parameters not defined by OGC API - Maps, as a mapping of names to values. Empty when the request includes none.                                                                                                                                                                                                                                                                                           |

Note that the `bbox-crs` parameter is not passed to the provider, because `bbox` is already expressed in `crs`.

### Checks that must be performed by the map provider

The `check_map_parameters()` method must check the decoded parameters against the provider's
configuration and return a `MapParameters` instance, which fastgeoapi passes to
`arender_map()` and `aget_version()`.

It must:

- reject a style that is not one of `capabilities.styles` with `MapStyleNotFoundError`;
- reject a format that is not one of `capabilities.formats`, and a CRS that is not one
  of `capabilities.crs`, with `MapParameterError`;
- reject a map that exceeds `limits` with `MapTooLargeError`;
- replace each None in `width`, `height`, `transparent` and `format_` with
  the provider's default value.

The method may also reject vendor parameters that the provider does not
support, and any other value that the provider cannot render, with
`MapParameterError`. These exception classes are defined in
`app/provider/maps.py`.

`check_map_parameters()` must not perform I/O, because it is called both on the
event loop and from the synchronous `query` method.

### Checks against the server's limits

After `check_map_parameters` returns, the map route checks the width, the
height and the area of the map against the server's limits, and rejects a
map that exceeds them with the response status 413.

### Compatibility with pygeoapi

A native map provider may also serve pygeoapi's synchronous map route, for
example when it is used with pygeoapi without fastgeoapi. To do so, it only needs
to implement the `query(**kwargs)` method.

```python
def query(self, **kwargs: Any) -> bytes:
    decoded_parameters = decode_pygeoapi_map_arguments(kwargs)
    valid_parameters = self.check_map_parameters(decoded_parameters)
    # render the map
    ...
```

The `decode_pygeoapi_map_arguments()` function, defined in `app/provider/maps.py`,
builds a `DecodedMapRequestParameters` object from the keyword arguments that
pygeoapi passes to `query()`. pygeoapi transforms the bbox into `crs` and
checks `datetime` and `subset` before it calls `query`. It does not, however,
match `crs` against the CRSs that the provider declares, and it does not clip
the bbox to the bounds of `crs`. A provider that implements `query` must therefore:

- compare the CRS with its declared CRSs without regard to letter case;
- either accept or reject a bbox that extends beyond the bounds of its CRS.

## Load and errors

The provider and its rendering engine determine how many maps are rendered
concurrently, and how long a request may wait before rendering starts. When the
provider cannot render a map at the time of the request, `arender_map`
returns a `NotRenderedMap`. This object holds the status of the response
and, optionally, the number of seconds after which the request may be
retried. The map route responds with that status, and with a `Retry-After`
header when the number of seconds is present. For example, the MapLibre
provider responds with the status 503 and `Retry-After: 5` when its queue is
full, and with the status 504 when rendering exceeds its timeout.

A failure of the rendering engine is reported by raising an exception, as in
pygeoapi's providers. A `ProviderGenericError` results in the response status
500, and the map route logs its traceback.

## Running the contract test suite

The tests in `tests/maps_contract` verify the requirements on this page for
every native map provider. The `PROVIDERS` dictionary in
`tests/maps_contract/conftest.py` contains one entry per provider. Each entry
is a function that builds the definition of the provider from the path of a
PMTiles archive. Every test in the directory runs once per entry, against a
collection named `under_test` that has a style named `night`, a `max_size`
of 1024, and the HTTP cache enabled.

To test a new provider, add an entry for it:

```python
def _my_provider(archive: Path, **options: Any) -> dict:
    return {
        "type": "map",
        "name": "app.provider.my_maps.MyMapProvider",
        "data": str(archive),
        "storage_crs": "http://www.opengis.net/def/crs/EPSG/0/3857",
        "options": options,
        "format": {"name": "png", "mimetype": "image/png"},
    }


PROVIDERS: dict[str, Callable[..., dict]] = {
    "maplibre": _maplibre,
    "maplibre-native": _maplibre_native,
    "my-provider": _my_provider,
}
```

Entries for providers that use MapLibre Native must also be added to
`NEEDS_RENDERER`. Their tests are then marked `renderer`, and are skipped
where the `mlnative` package is not installed. Providers that depend on
another optional rendering engine need their own marker and skip condition.

Run the suite with:

```bash
uv run --no-sync pytest tests/maps_contract -q
```

The suite verifies:

- Acceptance by `check_map_parameters()` of every declared style, CRS and
  format within the limits, and rejection of undeclared values
- Response status of map requests: 200, 400, 404 or 413, as required
- Agreement between the maximum sizes and CRSs published in the OpenAPI
  document and those enforced by the map route
- `ETag` header, and the 304 response to a request with a matching
  `If-None-Match`
- New `ETag` and new map after the archive is replaced behind the range cache
- Call to `close()` on a configuration reload

The tests that inspect the rendering requests run only for the `maplibre`
entry, whose fake renderer records each request. The other entries are
verified through their responses. The `maplibre-native` entry is also
verified through the pixels of the map rendered after the archive is
replaced.
