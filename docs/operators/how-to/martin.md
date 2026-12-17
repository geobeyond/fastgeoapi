---
icon: material/grid-large
---

# :material-grid-large: martin provider

An OGC API - Tiles provider that cuts Mapbox Vector Tiles **on request**
from GeoParquet or GeoJSON, with no tile archive built in advance. The
tiles are made by [martin](https://martin.maplibre.org/), running
in-process through the `martin-py` bindings: there is no separate tile
server to deploy, and the tiles go out through the same routes and behind
the same authentication as every other collection.

martin reads:

- **GeoParquet**: a local file, or a remote object, glob or bucket prefix,
  tiled by martin's DuckDB backend;
- **GeoJSON**: a local file, tiled by martin's GeoJSON backend;
- **PMTiles**: accepted as well, but the [PMTiles provider](pmtiles.md)
  serves an archive through fastgeoapi's range cache and HTTP caching, and
  is the better choice for one.

## Install the extra

`martin-py` is the `martin` extra. It is not on PyPI yet: it ships as
GitHub Release wheels, which `[tool.uv.sources]` in `pyproject.toml`
points at, so install it with uv from a checkout:

```bash
uv sync --extra martin
```

The wheels exist for Python 3.12 on Linux (x86_64, aarch64), macOS (arm64,
x86_64) and Windows (AMD64). Without the extra, a collection configured
with the martin provider fails to load, with an error saying to install
it.

## Configuration

Add a `tile` provider to a resource:

```yaml
resources:
  lakes:
    type: collection
    # ... title, extents, other providers ...
    providers:
      - type: tile
        name: app.provider.martin.MartinTilesProvider
        data: tests/data/ne_110m_lakes.geojson
        options:
          zoom:
            min: 0
            max: 14
          schemes: [WebMercatorQuad]
        format:
          name: pbf
          mimetype: application/vnd.mapbox-vector-tile
```

A GeoParquet object in a bucket takes its column names and the bucket's
settings too:

```yaml
- type: tile
  name: app.provider.martin.MartinTilesProvider
  data: s3://fastgeoapi-demo/overture/transportation-lazio.parquet
  store_options:
    endpoint: t3.storage.dev
    region: auto
    url_style: vhost
    skip_signature: true
  options:
    zoom:
      min: 0
      max: 14
    schemes: [WebMercatorQuad]
    geometry_column: geometry
    srid: 4326
    layer_id: roads
  format:
    name: pbf
    mimetype: application/vnd.mapbox-vector-tile
```

| Key                       | Required | Meaning                                                                        |
| ------------------------- | -------- | ------------------------------------------------------------------------------ |
| `data`                    | yes      | A GeoParquet file, glob or bucket prefix; a GeoJSON file; or a PMTiles archive |
| `options.zoom`            | yes      | `min`/`max` the collection serves                                              |
| `options.schemes`         | yes      | `[WebMercatorQuad]`                                                            |
| `format`                  | yes      | `name: pbf` with `application/vnd.mapbox-vector-tile`                          |
| `store_options`           | no       | The bucket's settings, written as for the [GeoParquet provider](geoparquet.md) |
| `options.geometry_column` | no       | GeoParquet only: the geometry column (`geom`)                                  |
| `options.srid`            | no       | GeoParquet only: the geometry's SRID (`4326`)                                  |
| `options.layer_id`        | no       | The layer name inside the tiles (the file's stem)                              |
| `options.worker_threads`  | no       | Threads of martin's runtime (one per core)                                     |
| `options.cache_size_mb`   | no       | Size of martin's tile cache; `0` turns it off and every request cuts its tile  |

`store_options` use DuckDB's secret names, as for the GeoParquet provider,
and are translated into the object-store settings martin expects. A key
martin does not know is refused rather than ignored, so do not copy a
whole DuckDB secret: `scope` in particular is not supported, see the
[configuration reference](../reference/configuration.md#provider-keys).

## Requesting a tile

```bash
curl 'http://localhost:5000/geoapi/collections/lakes/tiles/WebMercatorQuad/0/0/0?f=mvt'
curl 'http://localhost:5000/geoapi/collections/lakes/tiles/WebMercatorQuad/metadata?f=tilejson'
```

As for every tile collection, the path order is pygeoapi's,
**`{tileMatrix}/{tileRow}/{tileCol}`, that is `z/y/x`**.

| Response | Meaning                                                                         |
| -------- | ------------------------------------------------------------------------------- |
| `200`    | The tile                                                                        |
| `204`    | Inside the limits, but the data has nothing there                               |
| `404`    | Outside the configured `zoom` or the tile matrix                                |
| `500`    | martin could not load the data or cut the tile; the details are in the log only |

## Using the tiles in QGIS

The tiles are Mapbox Vector Tiles, **not** raster PNG or JPEG, so QGIS
reads them through a **Vector Tiles** connection, not an **XYZ Tiles**
one.

**Layer ▸ Add Layer ▸ Add Vector Tile Layer… ▸ New ▸ New Generic
Connection**, then set:

- **Name**: anything, for example `fastgeoapi lakes`;
- **URL**:

  ```text
  http://localhost:5000/geoapi/collections/lakes/tiles/WebMercatorQuad/{z}/{y}/{x}?f=mvt
  ```

  with `{z}`, `{y}`, `{x}` in lower case and in that order;

- **Min./max. zoom level**: those of the provider's `zoom` option;
- **Authentication**: none, unless the API key or OAuth2 is enabled.
  [Using fastgeoapi from QGIS](../../consumers/tutorials/using-qgis.md)
  sets one up step by step.

Click **OK**, select the new connection, then **Add**.

| Symptom in QGIS                            | Likely cause                                                                            |
| ------------------------------------------ | --------------------------------------------------------------------------------------- |
| Layer added but nothing draws              | Wrong collection id, `{y}` and `{x}` swapped, or no features nearby                     |
| Connection fails outright                  | Server not running, wrong host or port, or the collection failed to load: check the log |
| Tiles look like garbage, or no layer loads | Added as an **XYZ Tiles** connection instead of **Vector Tiles**                        |

MapLibre GL takes the TileJSON as a `vector` source exactly as shown in
[the PMTiles guide](pmtiles.md#using-the-tiles), with `source-layer` set
to the `layer_id`.

## Performance

Every tile is cut from the data when it is asked for, so its cost depends
on how much data falls inside it and on how far the data is: keep a remote
GeoParquet object in the server's region, and sorted or partitioned so a
tile reads a small part of it. martin's tile cache keeps the tiles it has
cut, in memory and per process.

## Limitations

- **WebMercatorQuad only.**
- **Read-only**, one data source per collection.
- **Python 3.12 only**, and only on the platforms the `martin-py` wheels
  are built for.
