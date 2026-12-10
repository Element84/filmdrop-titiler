# Changelog

Notable changes to this project are documented here.

## [Unreleased]

### Added

- `multi_asset` option for STAC API query mosaics. Slimmed STAC Items are stored
  with the mosaic (DynamoDB records or a file sidecar), so tiles can select any
  item assets with `assets=` (e.g. `assets=red|bidx=1`) without calling the
  STAC API.

### Changed

- Upgraded TiTiler dependencies to 2.4.0.

### Fixed

- Corrected the pytest test discovery path.
- Replaced a deprecated Pydantic validator.
- Overlapping mosaic requests no longer fail with `No GDAL environment exists`:
  `rasterio.Env` is entered on the worker thread doing the reads instead of
  being held on the event-loop thread across an `await`.
- A tile request that times out no longer keeps its render running: once the
  request's deadline (`MOSAIC_TILE_TIMEOUT`) has passed, the render opens no
  more assets.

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
