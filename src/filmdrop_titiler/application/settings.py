# """API settings."""

# from pydantic_settings import BaseSettings


# class ApiSettings(BaseSettings):
#     """API settings."""

#     root_path: str = ""
#     cors_origins: str = "*"
#     cors_allow_methods: str = "GET,POST"
#     cachecontrol: str = "public, max-age=3600"
#     debug: bool = False

#     model_config = {
#         "env_prefix": "TITILER_",
#         "env_file": ".env",
#         "extra": "ignore",
#     }

"""Titiler API settings."""

from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ApiSettings(BaseSettings):
    """Filmdrop TiTiler application settings."""

    name: str = "Filmdrop TiTiler"
    description: str = """A modern dynamic tile server for the Filmdrop Ecosystem built on top of FastAPI and Rasterio/GDAL.

---

**Documentation**: <a href="https://developmentseed.org/titiler/" target="_blank">https://developmentseed.org/titiler/</a>

**Source Code**: <a href="https://github.com/developmentseed/titiler" target="_blank">https://github.com/developmentseed/titiler</a>

---
    """

    cors_origins: str = "*"
    cors_allow_methods: str = "GET,POST"
    cachecontrol: str = "public, max-age=3600"
    root_path: str = ""
    debug: bool = False

    template_directory: str | None = None

    disable_cog: bool = True
    disable_stac: bool = False
    disable_mosaic: bool = False

    lower_case_query_parameters: bool = False

    telemetry_enabled: bool = False

    mosaic_backend: str = "file://"
    mosaic_host: str = "/tmp"
    mosaic_format: str = ".json.gz"

    # Mode for STAC-query mosaics whose request omits `mode`
    stac_query_default_mode: Literal["dynamic", "snapshot"] = "snapshot"
    # Most items a dynamic mosaic searches for per tile, newest first. Tiles stop
    # reading once filled, so this bounds the search response size and how many
    # COGs a tile that never fills reads (e.g. at the edge of the data). Tiles
    # below minzoom aren't rendered, so it must cover a minzoom tile: in Sentinel-2
    # samples, footprints covered z8 tiles with 6-15 of the newest items.
    stac_query_tile_max_items: int = 20
    # Cache-Control for dynamic mosaics' tiles (including empty 204 tiles): the
    # longest a cached tile can lag behind new items in the STAC API
    stac_query_tile_cachecontrol: str = "public, max-age=300"

    # an API key required to access any endpoint, passed via the ?access_token= query parameter
    global_access_token: str | None = None

    model_config = SettingsConfigDict(
        env_prefix="TITILER_API_", env_file=".env", extra="ignore"
    )

    @field_validator("cors_origins")
    def parse_cors_origin(cls, v):
        """Parse CORS origins."""
        return [origin.strip() for origin in v.split(",")]

    @field_validator("cors_allow_methods")
    def parse_cors_allow_methods(cls, v):
        """Parse CORS allowed methods."""
        return [method.strip().upper() for method in v.split(",")]
