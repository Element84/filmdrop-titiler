"""Build a MosaicJSON from a STAC API search, without depending on HTTP.

Errors are raised as ``StacQueryError`` subclasses whose ``str()`` is the
client-facing message; routes translate them to HTTP responses.
"""

import asyncio
from functools import partial

from cogeo_mosaic.mosaic import MosaicJSON
from pystac_client import Client, ConformanceClasses
from rasterio.features import bounds as geometry_bounds
from rio_tiler.io import Reader
from shapely.geometry import box, mapping, shape

from .items import STAC_ITEM_KEY_ASSET_TYPE, item_key, slim_item
from .models.mosaic import StacApiQueryRequestBody, TooManyResultsException

STAC_SEARCH_TIMEOUT_S = 30
# todo: how much time should/can it take?
MOSAIC_BUILD_TIMEOUT_S = 60

# MosaicJSON `asset_type` marking a dynamic mosaic: no tiles, the query is stored
# beside the metadata record (see query_store)
STAC_QUERY_ASSET_TYPE = "application/vnd.filmdrop.stac-query"
# Dynamic queries always search newest first, so the newest item is drawn on top
NEWEST_FIRST = "-properties.datetime"
DEFAULT_ASSET_NAME = "visual"
WORLD_BOUNDS = (-180.0, -90.0, 180.0, 90.0)


class StacQueryError(Exception):
    """A STAC query could not be turned into a mosaic."""


class InvalidStacQueryError(StacQueryError):
    """The query is invalid; the client must change it."""


class UnsupportedStacApiError(InvalidStacQueryError):
    """The STAC API lacks a capability the query needs."""


class StacSearchTimeoutError(StacQueryError):
    """The STAC API search did not finish in time."""


class StacSearchError(StacQueryError):
    """The STAC API search failed."""


class NoStacResultsError(StacQueryError):
    """The STAC API search matched no items."""


class MosaicBuildTimeoutError(StacQueryError):
    """Building the MosaicJSON from the search results did not finish in time."""


class MosaicBuildError(StacQueryError):
    """The MosaicJSON could not be built from the search results."""


# todo: make this safer in case visual doesn't exist
# how to handle others?
# support for selection by role?
def asset_href(feature: dict, asset_name: str) -> str:
    if href := feature.get("assets", {}).get(asset_name, {}).get("href"):
        return href
    else:
        raise ValueError(f"Asset with name '{asset_name}' could not be found.")


def execute_stac_search(
    mosaic_request: StacApiQueryRequestBody, max_items_cap: int
) -> list[dict]:
    try:
        search_result = Client.open(mosaic_request.stac_api_root).search(
            ids=mosaic_request.ids,
            collections=mosaic_request.collections,
            datetime=mosaic_request.datetime,
            bbox=mosaic_request.bbox,
            intersects=mosaic_request.intersects,
            query=mosaic_request.query,
            filter=mosaic_request.filter,
            max_items=mosaic_request.max_items
            if mosaic_request.max_items and mosaic_request.max_items < max_items_cap
            else max_items_cap,
            limit=mosaic_request.limit if mosaic_request.limit else 100,
        )

        return list(search_result.items_as_dicts())
    except TooManyResultsException:
        raise
    except Exception as e:
        raise StacSearchError(f"STAC Search error: {e}") from e


def extract_mosaicjson_from_features(
    features: list[dict], asset_name: str, multi_asset: bool
) -> tuple[MosaicJSON, dict[str, dict] | None] | None:
    if features:
        try:
            with Reader(asset_href(features[0], asset_name)) as cog:
                minzoom = cog.minzoom
                maxzoom = cog.maxzoom
            if multi_asset:
                mosaicjson = MosaicJSON.from_features(
                    features,
                    minzoom=minzoom,
                    maxzoom=maxzoom,
                    accessor=item_key,
                    asset_type=STAC_ITEM_KEY_ASSET_TYPE,
                    layers={"default_assets": [asset_name]},
                )
                items = {item_key(f): slim_item(f) for f in features}
                return mosaicjson, items
            mosaicjson = MosaicJSON.from_features(
                features,
                minzoom=minzoom,
                maxzoom=maxzoom,
                accessor=partial(asset_href, asset_name=asset_name),
            )
            return mosaicjson, None

        # when Item geometry is a MultiPolygon (instead of a Polygon), supermercado raises
        # handle error "local variable 'x' referenced before assignment"
        # supermercado/burntiles.py ", line 38, in _feature_extrema
        # as this method only handles Polygon, LineString, and Point :grimace:
        # https://github.com/mapbox/supermercado/issues/47
        except UnboundLocalError as e:
            raise MosaicBuildError(
                "STAC Items likely have MultiPolygon geometry, and only Polygon is supported."
            ) from e
        except Exception as e:
            raise MosaicBuildError(
                f"Error extracting mosaic data from results: {e}"
            ) from e
    else:
        return None


async def mosaicjson_from_stac_api_query(
    req: StacApiQueryRequestBody, max_items_cap: int
) -> tuple[MosaicJSON, dict[str, dict] | None]:
    """Search the STAC API and build a mosaic from the results.

    Raises:
        StacQueryError: a subclass naming what failed.
        TooManyResultsException: the search matched too many items.
    """

    if not req.stac_api_root:
        raise InvalidStacQueryError("stac_api_root field must be non-empty.")

    try:
        try:
            features = await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(
                    None, execute_stac_search, req, max_items_cap
                ),
                STAC_SEARCH_TIMEOUT_S,
            )
        except TimeoutError as e:
            raise StacSearchTimeoutError("timeout executing STAC API search.") from e

        if not features:
            raise NoStacResultsError("STAC API Search returned no results.")

        try:
            extracted = await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(
                    None,
                    extract_mosaicjson_from_features,
                    features,
                    req.asset_name if req.asset_name else DEFAULT_ASSET_NAME,
                    req.multi_asset,
                ),
                MOSAIC_BUILD_TIMEOUT_S,
            )
        except TimeoutError as e:
            raise MosaicBuildTimeoutError(
                "timeout reading a COG asset and generating MosaicJSON definition"
            ) from e

        if extracted is None:
            raise MosaicBuildError("could not extract mosaic data")
        mosaicjson, items = extracted

        mosaicjson.name = req.name
        mosaicjson.description = req.description
        mosaicjson.attribution = req.attribution
        mosaicjson.version = req.version if req.version else "0.0.1"

        return mosaicjson, items

    except (StacQueryError, TooManyResultsException):
        raise
    except Exception as e:
        raise MosaicBuildError(str(e)) from e


def probe_stac_query(req: StacApiQueryRequestBody) -> dict:
    """Check the STAC API supports a dynamic query and return its newest matching item."""
    try:
        client = Client.open(req.stac_api_root)
    except Exception as e:
        raise StacSearchError(f"STAC Search error: {e}") from e

    if not client.conforms_to(ConformanceClasses.SORT):
        raise UnsupportedStacApiError(
            f"STAC API at {req.stac_api_root} does not declare sort support "
            "(conformance class item-search#sort), which dynamic queries need."
        )

    try:
        search_result = client.search(
            ids=req.ids,
            collections=req.collections,
            datetime=req.datetime,
            bbox=req.bbox,
            intersects=req.intersects,
            query=req.query,
            filter=req.filter,
            sortby=NEWEST_FIRST,
            max_items=1,
            limit=1,
        )
        items = list(search_result.items_as_dicts())
    except Exception as e:
        raise StacSearchError(f"STAC Search error: {e}") from e

    if not items:
        raise NoStacResultsError("STAC API Search returned no results.")
    return items[0]


def query_bounds(req: StacApiQueryRequestBody) -> tuple[float, float, float, float]:
    """The query's own spatial extent, never its results' extent; the world if unset."""
    if req.bbox:
        bbox = list(req.bbox)
        # a 3D bbox is (minx, miny, minz, maxx, maxy, maxz)
        if len(bbox) == 6:
            return bbox[0], bbox[1], bbox[3], bbox[4]
        return bbox[0], bbox[1], bbox[2], bbox[3]
    if req.intersects:
        return geometry_bounds(req.intersects.model_dump(exclude_none=True))
    return WORLD_BOUNDS


def query_center(
    req: StacApiQueryRequestBody, minzoom: int
) -> tuple[float, float, int]:
    """Where clients should open: the middle of the query's area (or the world)."""
    minx, miny, maxx, maxy = query_bounds(req)
    return (minx + maxx) / 2, (miny + maxy) / 2, minzoom


def asset_zoom_range(item: dict, asset_name: str) -> tuple[int, int]:
    try:
        with Reader(asset_href(item, asset_name)) as cog:
            return cog.minzoom, cog.maxzoom
    except Exception as e:
        raise MosaicBuildError(f"Error extracting mosaic data from results: {e}") from e


async def dynamic_mosaicjson_from_stac_api_query(
    req: StacApiQueryRequestBody,
) -> MosaicJSON:
    """Validate a dynamic query and build its metadata record (a MosaicJSON with no tiles).

    The caller stores ``req`` (see query_store) before this record.

    Raises:
        StacQueryError: a subclass naming what failed.
    """
    if not req.stac_api_root:
        raise InvalidStacQueryError("stac_api_root field must be non-empty.")

    loop = asyncio.get_running_loop()
    try:
        item = await asyncio.wait_for(
            loop.run_in_executor(None, probe_stac_query, req),
            STAC_SEARCH_TIMEOUT_S,
        )
    except TimeoutError as e:
        raise StacSearchTimeoutError("timeout executing STAC API search.") from e

    asset_name = req.asset_name or DEFAULT_ASSET_NAME
    try:
        minzoom, maxzoom = await asyncio.wait_for(
            loop.run_in_executor(None, asset_zoom_range, item, asset_name),
            MOSAIC_BUILD_TIMEOUT_S,
        )
    except TimeoutError as e:
        raise MosaicBuildTimeoutError(
            "timeout reading a COG asset and generating MosaicJSON definition"
        ) from e

    return MosaicJSON(
        mosaicjson="0.0.3",
        name=req.name,
        description=req.description,
        attribution=req.attribution,
        version=req.version or "0.0.1",
        minzoom=minzoom,
        maxzoom=maxzoom,
        # A ``bbox`` is only the starting view (often just the client's viewport),
        # while an ``intersects`` geometry is a deliberate area and limits tiles to
        # it. A client that wants tiles only inside a box sends it as an
        # ``intersects`` polygon. Clients still open on the query's area.
        bounds=query_bounds(req) if req.intersects is not None else WORLD_BOUNDS,
        center=query_center(req, minzoom),
        tiles={},
        asset_type=STAC_QUERY_ASSET_TYPE,
        layers={"default_assets": [asset_name]},
    )


def tile_search_area(
    req: StacApiQueryRequestBody, tile_bbox: tuple[float, float, float, float]
) -> dict | None:
    """The area to search for one tile, as search kwargs.

    Without an ``intersects`` geometry (a ``bbox`` doesn't limit tiles), that is
    the whole tile. Otherwise it is the query's ``intersects`` geometry clipped to the
    tile, or None when they don't overlap. The STAC API spec does not allow
    ``bbox`` and ``intersects`` together, so the clipped geometry is sent as
    ``intersects``.
    """
    if req.intersects is None:  # only an intersects geometry limits tiles
        return {"bbox": tile_bbox}

    tile = box(*tile_bbox)
    area = shape(req.intersects.model_dump(exclude_none=True)).intersection(tile)
    # a Point or LineString query has no area but is still a valid filter
    if area.is_empty:
        return None
    return {"intersects": mapping(area)}


def search_tile_items(
    req: StacApiQueryRequestBody,
    tile_bbox: tuple[float, float, float, float],
    max_items: int,
) -> list[dict]:
    """Run the stored query over one tile, newest first, keeping at most max_items."""
    area = tile_search_area(req, tile_bbox)
    if area is None:
        return []
    try:
        search_result = Client.open(req.stac_api_root).search(
            ids=req.ids,
            collections=req.collections,
            datetime=req.datetime,
            query=req.query,
            filter=req.filter,
            sortby=NEWEST_FIRST,
            max_items=max_items,
            limit=max_items,
            **area,
        )
        return list(search_result.items_as_dicts())
    except Exception as e:
        raise StacSearchError(f"STAC Search error: {e}") from e
