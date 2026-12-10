"""Build a MosaicJSON from a STAC API search, without depending on HTTP.

Errors are raised as ``StacQueryError`` subclasses whose ``str()`` is the
client-facing message; routes translate them to HTTP responses.
"""

import asyncio
from functools import partial

from cogeo_mosaic.mosaic import MosaicJSON
from pystac_client import Client
from rio_tiler.io import Reader

from .items import STAC_ITEM_KEY_ASSET_TYPE, item_key, slim_item
from .models.mosaic import StacApiQueryRequestBody, TooManyResultsException

STAC_SEARCH_TIMEOUT_S = 30
# todo: how much time should/can it take?
MOSAIC_BUILD_TIMEOUT_S = 60


class StacQueryError(Exception):
    """A STAC query could not be turned into a mosaic."""


class InvalidStacQueryError(StacQueryError):
    """The query is invalid; the client must change it."""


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
                    req.asset_name if req.asset_name else "visual",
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
