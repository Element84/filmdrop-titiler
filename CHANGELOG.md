# Changelog

Notable changes to this project are documented here.

## [Unreleased]

### Added

- `multi_asset` option for STAC API query mosaics. Slimmed STAC Items are stored
  with the mosaic (DynamoDB records or a file sidecar), so tiles can select any
  item assets with `assets=` (e.g. `assets=red|bidx=1`) without calling the
  STAC API.

- Dynamic STAC API query mosaics (`"mode": "dynamic"`): the query is stored
  instead of its results, and each tile searches for the newest matching items
  (at most `TITILER_API_STAC_QUERY_TILE_MAX_ITEMS`, default 20), so new items
  appear without recreating the mosaic. Dynamic tiles below the mosaic's
  `minzoom` return `204`.
- In dynamic mosaics, `intersects` limits where tiles are drawn, while `bbox`
  is only the starting view.
- `GET /mosaicjson/mosaics/{id}/query`, returning a dynamic mosaic's stored
  query; creation responses include `mode` and, for dynamic mosaics, a
  `rel="query"` link instead of `rel="mosaicjson"` (`/mosaicjson` returns `404`
  for them).
- Settings `TITILER_API_STAC_QUERY_DEFAULT_MODE` (default `snapshot`),
  `TITILER_API_STAC_QUERY_TILE_MAX_ITEMS` and
  `TITILER_API_STAC_QUERY_TILE_CACHECONTROL` (default `public, max-age=300`).

### Changed

- Upgraded TiTiler dependencies to 2.4.0.

### Fixed

- Corrected the pytest test discovery path.
- README environment variable names now use the `TITILER_API_` prefix the
  settings read.
- The STAC query `limit` default is documented as 10 (was documented as 100).
- Replaced a deprecated Pydantic validator.
- Local overlapping mosaic requests no longer fail with `No GDAL environment exists`:
  `rasterio.Env` is entered on the worker thread doing the reads instead of
  being held on the event-loop thread across an `await`.
- A tile request that times out no longer keeps its render running: once the
  request's deadline (`MOSAIC_TILE_TIMEOUT`) has passed, the render opens no
  more assets.
- Empty (`204`) responses are no longer gzipped. A 20-byte body on a `204`
  made uvicorn drop the connection, so clients saw a network error instead of
  an empty tile.

## [0.2.0-alpha.1] - 2026-10-13

Pre-release.

### Added

- Mosaic creation and display endpoints backed by DynamoDB.
- A Docker Compose development environment with LocalStack.

## [0.1.1] - 2026-02-03

### Changed

- Reworked the AWS Lambda build script and deployment package.

## [0.1.0] - 2026-02-02

### Added

- Initial FastAPI-based TiTiler service for COG and STAC imagery.
- AWS Lambda deployment package build.
