---
name: fastgeoapi
description: Build fastgeoapi from Python and mount it in a FastAPI application, with its settings and its providers named by dotted path. Use when an application imports or mounts fastgeoapi, or when a pygeoapi configuration names fastgeoapi providers.
---

# fastgeoapi

fastgeoapi is a FastAPI application, so another FastAPI application can mount it next to its own routes, configure it through environment variables and add providers from its own package.

## Install

```bash
pip install fastgeoapi
```

The providers that read cloud-native formats need their extras, for example `pip install 'fastgeoapi[geoparquet,pmtiles]'`. The code is imported as `fastgeoapi`.

## Mount it in your application

```python
# geowrap/main.py
from fastapi import FastAPI

from fastgeoapi.main import create_app

geoapi = create_app()

application = FastAPI(title="geowrap", lifespan=geoapi.router.lifespan_context)


@application.get("/health")
def get_health() -> dict[str, str]:
    """Answer a probe of the wrapper itself."""
    return {"status": "ok"}


application.mount("/ogc", geoapi)
```

```bash
export ENV_STATE=dev HOST=0.0.0.0 PORT=5000
export DEV_PYGEOAPI_BASEURL=http://localhost:5000/ogc
export DEV_PYGEOAPI_CONFIG=pygeoapi-config.yml
export DEV_PYGEOAPI_OPENAPI=pygeoapi-openapi.yml
export DEV_FASTGEOAPI_CONTEXT=/geoapi
uvicorn geowrap.main:application --port 5000
```

`HOST` and `PORT` have no prefix and no default, and uvicorn's `--port` does not set them. `pygeoapi-config.yml` is your pygeoapi configuration: the wheel does not carry one, and the [pygeoapi documentation](https://docs.pygeoapi.io/en/latest/configuration.html) describes its format.

The OGC API answers under the mount prefix followed by `FASTGEOAPI_CONTEXT`: `/ogc/geoapi/`, `/ogc/geoapi/conformance`, `/ogc/geoapi/collections`. The probes are at `/ogc/healthz` and `/ogc/readyz`, and the configuration reload at `/ogc/admin/config/reload`.

- Starlette does not run the lifespan of a mounted application, so hand fastgeoapi's to yours. Without `lifespan=geoapi.router.lifespan_context`, the configuration poller set by `FASTGEOAPI_CONFIG_POLL_SECONDS` never starts and the map renderer's local range server is not closed at shutdown. If your application has a lifespan of its own, enter fastgeoapi's inside it:

  ```python
  from contextlib import asynccontextmanager


  @asynccontextmanager
  async def lifespan(app: FastAPI):
      async with geoapi.router.lifespan_context(app):
          # your own startup
          yield
          # your own shutdown
  ```

- `PYGEOAPI_BASEURL` must include the mount prefix. pygeoapi builds every link in its responses from this URL and does not know where you mounted it. With `http://localhost:5000/ogc`, the `self` link of the landing page is `http://localhost:5000/ogc/geoapi?f=json` and the OpenAPI document lists `http://localhost:5000/ogc/geoapi` as its server. Leave the prefix out and every link points outside your application.

- The environment has to be set before the import. fastgeoapi reads its settings when `fastgeoapi.main` is first imported, and builds the pygeoapi application from the configuration at that moment, so a variable changed later has no effect.

## Settings

`ENV_STATE` picks the set of variables: `dev` reads the ones prefixed `DEV_`, `prod` the ones prefixed `PROD_`. They are read from the environment and from a `.env` file in the working directory. The ones a mounted application usually sets:

| Variable (after the prefix)                      | What it sets                                                       |
| ------------------------------------------------ | ------------------------------------------------------------------ |
| `PYGEOAPI_BASEURL`                               | the public URL of the API, mount prefix included                   |
| `PYGEOAPI_CONFIG`                                | the pygeoapi configuration, a local path or an object URL          |
| `PYGEOAPI_OPENAPI`                               | where the generated OpenAPI document is written                    |
| `FASTGEOAPI_CONTEXT`                             | the path of the API below the mount                                |
| `API_KEY_ENABLED`, `JWKS_ENABLED`, `OPA_ENABLED` | the protection of the API, at most one of them; all off by default |

The [configuration reference](https://geobeyond.github.io/fastgeoapi/operators/reference/configuration/) lists them all.

## The MCP server

`create_app()` builds the OGC API without the MCP server. When `FASTGEOAPI_WITH_MCP` is set, `fastgeoapi.main.app` also serves `/mcp` and the OAuth discovery routes. Mount that application at the root of yours, after your own routes, and set `APP_URI` to the public origin:

```python
from fastgeoapi.main import app as geoapi

application.mount("/", geoapi)
```

The MCP server does not work under a prefix: the OAuth discovery routes must answer at the root of the origin, under `/.well-known/`, and the server builds the URLs it advertises from `APP_URI`, which knows nothing of the mount.

## Your own providers

The pygeoapi configuration names a provider by its dotted path, so one from your package is configured like the built-in ones:

```yaml
providers:
  - type: feature
    name: geowrap.providers.WarehouseProvider
    data: s3://bucket/warehouse.parquet
```

fastgeoapi's own providers are under `fastgeoapi.provider`:

| Provider                                            | Serves             | Extra                                                                                                                         |
| --------------------------------------------------- | ------------------ | ----------------------------------------------------------------------------------------------------------------------------- |
| `fastgeoapi.provider.geoparquet.GeoParquetProvider` | OGC API - Features | `geoparquet`                                                                                                                  |
| `fastgeoapi.provider.pmtiles.PMTilesProvider`       | OGC API - Tiles    | `pmtiles`                                                                                                                     |
| `fastgeoapi.provider.maplibre.MapLibreMapProvider`  | OGC API - Maps     | `pmtiles`, and the renderer on Linux ([MapLibre provider](https://geobeyond.github.io/fastgeoapi/operators/how-to/maplibre/)) |
| `fastgeoapi.provider.geozarr.GeoZarrEdrProvider`    | OGC API - EDR      |                                                                                                                               |

A provider of yours can extend them, or start from `fastgeoapi.provider.base.AsyncProviderMixin` to answer without blocking the event loop. The contributor guides walk through [an async provider](https://geobeyond.github.io/fastgeoapi/contributors/how-to/writing-an-async-provider/) and [a map provider](https://geobeyond.github.io/fastgeoapi/contributors/how-to/writing-a-map-provider/).

Configurations written for releases before the rename name these classes `app.provider.…`. fastgeoapi still reads those names, with a warning for each, until the next minor release. Replace `app.` with `fastgeoapi.` to silence it.
