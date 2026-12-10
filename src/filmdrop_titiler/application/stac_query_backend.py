"""Mosaic backend for dynamic mosaics: each read runs the stored STAC query.

The mosaic has no stored tiles. Every tile read searches the STAC API for the
newest items in that tile (at most ``max_items``) and reads them in that
order, so the newest item is drawn on top and new items appear without any rebuild.
Search results are not cached here: repeat requests for a tile are answered by HTTP
caches, which the tile's Cache-Control header bounds.
"""

from typing import Any

import attr
from cogeo_mosaic.backends.base import MosaicJSONBackend
from cogeo_mosaic.mosaic import MosaicJSON
from morecantile import Tile

from .items import item_key, slim_item
from .models.mosaic import StacApiQueryRequestBody
from .stac_query import DEFAULT_ASSET_NAME, search_tile_items


@attr.s
class StacQueryBackend(MosaicJSONBackend):
    """Backend searching ``query`` for each read instead of reading stored tiles.

    Open it with the dynamic mosaic's stored metadata as ``mosaic_def``; it never
    reads or writes storage itself. For multi-asset queries, use
    ``StoredItemSTACReader``: each search stores the slimmed Items it found in
    ``reader_options["items"]``, keyed by the asset names it returns.
    """

    query: StacApiQueryRequestBody = attr.ib(kw_only=True)
    max_items: int = attr.ib(kw_only=True)

    _backend_name = "STAC query"

    def _read(self) -> MosaicJSON:
        raise NotImplementedError("StacQueryBackend needs mosaic_def")

    def write(self, overwrite: bool = False) -> None:
        raise NotImplementedError("StacQueryBackend is read-only")

    def _search_assets(self, bbox: tuple[float, float, float, float]) -> list[str]:
        """Assets of the newest matching items in a WGS84 bbox, newest first."""
        features = search_tile_items(self.query, bbox, self.max_items)
        if self.query.multi_asset:
            items = {item_key(f): slim_item(f) for f in features}
            self.reader_options["items"] = {
                **self.reader_options.get("items", {}),
                **items,
            }
            return list(items)

        asset_name = self.query.asset_name or DEFAULT_ASSET_NAME
        # an item without the asset can't be drawn; skip it rather than fail the tile
        return [
            href
            for f in features
            if (href := f.get("assets", {}).get(asset_name, {}).get("href"))
        ]

    def get_assets(self, x: int, y: int, z: int, reverse: bool = False) -> list[str]:
        b = self.tms.bounds(Tile(x, y, z))
        assets = self._search_assets((b.left, b.bottom, b.right, b.top))
        return list(reversed(assets)) if reverse else assets

    def assets_for_tile(self, x: int, y: int, z: int, **kwargs: Any) -> list[str]:
        return self.get_assets(x, y, z, **kwargs)
