---
icon: material/map-outline
---

# :material-map-outline: Writing a map provider

Map providers respond to OGC API - Maps requests. fastgeoapi serves the generated map images at
`/collections/{collectionId}/map` and
`/collections/{collectionId}/styles/{styleId}/map`.

Map providers can be of two types:

- fastgeoapi native map provider - fastgeoapi's map providers must implement the `AsyncMapProvider` protocol and are
  called asynchronously. Additionally, their `native_async` propery must return `True`.

- pygeoapi provider - pygeoapi's generic provider interface only requires that providers have a `query()` method,
  which is called synchronously. Read about them in [pygeoapi's documentation](https://docs.pygeoapi.io/en/stable/publishing/ogcapi-maps.html).

The remainder of this page focuses on fastgeoapi's native map providers.

The responsibilities are divided as follows:

- The provider declares what it can render, through its `limits` and
  `capabilities`, and renders the map.
- The map route decodes the parameters of the request, checks them against
  the provider's declarations, the configuration of the collection and the
  limits of the server, and sets the response headers, including the cache
  headers.

This page describes the members a native map provider must implement, which
parameters it receives, and how to test a provider with the
contract test suite. The general structure of a fastgeoapi provider, and the
mixins it is built from, are described in [Writing an async provider](writing-an-async-provider.md).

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

    async def arender_map(self, parameters: MapParameters) -> RenderedMap | NotRenderedMap: ...

    async def aget_version(self, parameters: MapParameters) -> str | None: ...

    def close(self) -> None: ...
```

### `limits`

`limits` specifies the largest map the provider can render, as a `MapLimits` object:

- `max_width` and `max_height` are the largest width and height of a map, in
  pixels.
- `max_pixels` is the maximum number of pixels that a rendered map can contain, regardless of `max_width`
  and `max_height`. It is optional, and should be set only when the rendering engine has its own limit on the area
  of an image.

The server also defines map limits, through the settings `FASTGEOAPI_MAPS_MAX_WIDTH`,
`FASTGEOAPI_MAPS_MAX_HEIGHT` and `FASTGEOAPI_MAPS_MAX_PIXELS`. These take precedence over the
provider limits: if a server limit is lower than the corresponding provider limit, the
server limit applies. The lower of the two limits is published in the OpenAPI document as
the `maximum` of the `width` and `height` parameters.

### `capabilities`

`capabilities` specifies the rendering capabilities of the provider:

- `crs`: coordinate reference systems (CRSs) the provider can render maps in. Each CRS is
  an OGC CRS URI (as recognized by pyproj), such as `http://www.opengis.net/def/crs/EPSG/0/3857`.
- `default_crs`: CRS used when an incoming request does not include the `crs`
  parameter. It must be one of the CRSs in `crs`. The provider chooses it when it is
  instantiated, typically from the `storage_crs` of its definition.
- `formats`: output formats the provider can encode maps in. Each format is a member of `MapFormat`,
  which has one member for each encoding requirement class of OGC API - Maps: PNG, JPEG, JPEG XL,
  TIFF, SVG and HTML.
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

### `arender_map()`

The `arender_map()` method renders a map image. It returns a `RenderedMap`,
which holds the encoded image and the version of the data used to render it
(see
[Versions and HTTP caching](#versions-and-http-caching)). If the map cannot
be rendered, it returns a `NotRenderedMap` instead, as described in [Load and errors](#load-and-errors).

The `parameters` have already been checked against the provider's `limits`
and `capabilities`, as described in
[The parameters a provider receives](#the-parameters-a-provider-receives).
The rendered map must cover exactly `parameters.bbox`, expressed in
`parameters.crs`. The map route returns these values in the `Content-Bbox`
and `Content-Crs` response headers.

### `aget_version()`

The `aget_version()` method returns the version of the map image without
rendering it, or None when the version is unknown. fastgeoapi uses the version to
build the `ETag` of the map, as described in the next section.

### Versions and HTTP caching

#### Map version requirements

A map version is a string generated by the provider. It identifies the state of the
resources used to render a map image. It should be derived from:

- Data
- Provider definition
- Styles
- Rendering engine, when it is not part of fastgeoapi's Python sources, such
  as an external library or binary

The version must change whenever any of these changes. Its format is free:
it may be, for example, the `ETag` of the data object in a bucket, a
modification time, or a digest of several such values.

The map version does not need to include the request parameters (bbox,
size, etc.) or the version of fastgeoapi: fastgeoapi adds both when it builds the `ETag`.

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
5. Every field of the `MapParameters` object passed to `arender_map()`,
   including `vendor_params`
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

However, note that the following headers are reserved for fastgeoapi core itself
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

If the provider sets any of these headers, the map route ignores them and logs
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

## The parameters a provider receives

The map route decodes the query parameters according to the syntax of
OGC API - Maps, and checks them against the provider's `limits` and
`capabilities`, the extents of the collection and the limits of the server.
Only then does it call the provider, with a `MapParameters` object. The
provider does not need to check these values again.

A request is rejected before the provider is called:

- with the status 400, when a parameter cannot be decoded, or names a CRS or
  a format that the provider does not declare;
- with the status 404, when it names a style that the provider does not
  declare;
- with the status 406, when its `Accept` header names no declared format and
  no wildcard;
- with the status 413, when the map exceeds the smaller of the provider's
  `limits` and the server's.

When the bbox lies entirely outside the bounds of `crs`, the response status
is 204, and the provider is not called either.

The table below shows the fields of `MapParameters` and their values:

| Field             | Value                                                                                                                                                                                                                                                                                                                      |
| ----------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `style`           | The `{styleId}` of the path, one of `capabilities.styles`, or `None` for the default style.                                                                                                                                                                                                                                |
| `bbox`            | Four finite numbers: the horizontal part of the request's `bbox`, which can have four or six numbers, transformed from `bbox-crs` into `crs` and clipped to the bounds of `crs`. When the request includes no `bbox`, it is set to the spatial extent of the collection.                                                   |
| `vertical_extent` | The minimum and maximum heights of a `bbox` of six numbers, in metres above the WGS 84 ellipsoid; otherwise `None`. A provider that renders in two dimensions ignores it.                                                                                                                                                  |
| `width`, `height` | Size of the map image that should be rendered, in pixels: positive integers within the limits. When the request includes neither, the map is 500 by 300 pixels.                                                                                                                                                            |
| `crs`             | One of the URIs in `capabilities.crs`, spelled as declared. When the request includes no `crs`, it is set to `default_crs`.                                                                                                                                                                                                |
| `transparent`     | A boolean; `True` when the request does not include `transparent`.                                                                                                                                                                                                                                                         |
| `format_`         | One of `capabilities.formats`: the value of `f` or, without `f`, the format selected by matching the `Accept` header against `capabilities.formats`. When the request expresses no preference, because it includes neither `f` nor `Accept` or the first media type of `Accept` is `*/*`, it is the first declared format. |
| `datetime_`       | A time instant, as a `datetime`, or a `TimeInterval` whose open end is None, in UTC and checked against the temporal extent of the collection. `None` when the request includes no `datetime`.                                                                                                                             |
| `subsets`         | The values of `subset`, by dimension name, checked against the extents of the collection. `None` when the request includes no `subset`.                                                                                                                                                                                    |
| `vendor_params`   | The query parameters not defined by OGC API - Maps, as a mapping of names to values. Empty when the request includes none. They are not checked.                                                                                                                                                                           |

Note that the `bbox-crs` parameter is not passed to the provider, because `bbox` is already expressed in `crs`.

A provider that cannot render some combination of values that it has no way
to declare, such as an unsupported vendor parameter, raises
`MapParameterError` from `arender_map()`, and the response status is 400.
This exception class is defined in `app/provider/maps.py`.

### Compatibility with pygeoapi

A native map provider may also serve pygeoapi's synchronous map route, for
example when it is used with pygeoapi without fastgeoapi. To do so, it only needs
to implement the `query(**kwargs)` method.

```python
from app.pygeoapi.api_async.map_parameters import check_pygeoapi_map_arguments


def query(self, **kwargs: Any) -> bytes:
    parameters = check_pygeoapi_map_arguments(kwargs, self)
    # render the map
    ...
```

The `check_pygeoapi_map_arguments()` function decodes the keyword arguments
that pygeoapi passes to `query()`, and checks them exactly as the map route
does, so `query()` receives the same `MapParameters` as `arender_map()`.
pygeoapi transforms the bbox into `crs` before it calls `query()`, but does
not clip it to the bounds of `crs`: a provider that implements `query()` must
either accept or reject such a bbox.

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

- Acceptance of every declared style, CRS and format within the limits, and
  rejection of undeclared values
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
