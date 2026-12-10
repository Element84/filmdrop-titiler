import asyncio
import logging
import os
import uuid
from dataclasses import dataclass
from functools import partial
from typing import Annotated, Any
from urllib.parse import urlencode

import morecantile
import rasterio
from cogeo_mosaic.backends import DynamoDBBackend
from cogeo_mosaic.errors import MosaicError
from cogeo_mosaic.mosaic import MosaicJSON
from fastapi import Depends, Header, HTTPException, Path, Query
from pydantic import AfterValidator
from pystac_client import Client
from rio_tiler.constants import MAX_THREADS
from rio_tiler.io import Reader, STACReader
from rio_tiler.types import ColorMapType
from rio_tiler.utils import Timer
from starlette.requests import Request
from starlette.responses import Response
from starlette.status import (
    HTTP_200_OK,
    HTTP_201_CREATED,
    HTTP_400_BAD_REQUEST,
    HTTP_404_NOT_FOUND,
    HTTP_409_CONFLICT,
    HTTP_415_UNSUPPORTED_MEDIA_TYPE,
    HTTP_500_INTERNAL_SERVER_ERROR,
)
from titiler.core.dependencies import (
    BidxExprParams,
    DatasetParams,
    DefaultDependency,
    ImageRenderingParams,
    _parse_asset,
)
from titiler.core.factory import FactoryExtension, img_endpoint_params
from titiler.core.models.mapbox import TileJSON
from titiler.core.resources.enums import ImageType, MediaType, OptionalHeader
from titiler.core.resources.responses import (
    XMLResponse,
)
from titiler.mosaic.factory import MosaicTilerFactory

from filmdrop_titiler.application.models.mosaic import (
    Link,
    MosaicEntity,
    StacApiQueryRequestBody,
    StoreException,
    TooManyResultsException,
    UrisRequestBody,
)

from .items import (
    ITEM_QUADKEY_PREFIX,
    STAC_ITEM_KEY_ASSET_TYPE,
    StoredItemSTACReader,
    item_key,
    read_items,
    slim_item,
    write_items,
)
from .settings import ApiSettings

logger = logging.getLogger(__name__)

# MosaicJSON `asset_type` marking tile entries as STAC Item URLs rather than COG hrefs
STAC_ITEM_ASSET_TYPE = "application/geo+json"
ASSET_LAYER_PARAMS = {"assets", "asset_as_band"}


@dataclass
class MosaicLayerParams(BidxExprParams):
    """Band indexes/expression for COG mosaics, plus optional assets for STAC Item mosaics."""

    assets: Annotated[
        list[str] | None,
        AfterValidator(lambda v: _parse_asset(v) if v else v),
        Query(
            title="Asset names",
            description="STAC asset names, optionally with options (e.g. `red|bidx=1`). "
            "Only valid for multi-asset mosaics; defaults to the mosaic's asset.",
        ),
    ] = None
    asset_as_band: Annotated[
        bool | None,
        Query(
            title="Consider asset as a 1 band dataset",
            description="Asset as Band. Only valid for multi-asset mosaics.",
        ),
    ] = None


def configure_reader(
    src_dst: Any, reader_params: dict, layer_params: dict, x: int, y: int, z: int
) -> None:
    """Point the backend at the reader matching how the mosaic was stored."""
    mosaic_def = src_dst.mosaic_def
    if mosaic_def.asset_type in (STAC_ITEM_KEY_ASSET_TYPE, STAC_ITEM_ASSET_TYPE):
        if "indexes" in layer_params:
            raise HTTPException(
                HTTP_400_BAD_REQUEST,
                "Error: bidx is not supported for multi-asset mosaics, "
                "use assets={name}|bidx={indexes}.",
            )
        reader_options = {
            "default_assets": (mosaic_def.layers or {}).get("default_assets"),
            **reader_params,
        }
        if mosaic_def.asset_type == STAC_ITEM_KEY_ASSET_TYPE:
            src_dst.reader = StoredItemSTACReader
            reader_options["items"] = read_items(
                src_dst, src_dst.assets_for_tile(x, y, z)
            )
        else:
            src_dst.reader = STACReader
        src_dst.reader_options = reader_options
        return

    if used := ASSET_LAYER_PARAMS & layer_params.keys():
        raise HTTPException(
            HTTP_400_BAD_REQUEST,
            f"Error: {sorted(used)} require a multi-asset mosaic.",
        )
    src_dst.reader = Reader
    src_dst.reader_options = reader_params


@dataclass
class mosaicExtension(FactoryExtension):
    # Only this extension's routes can read STAC assets (via configure_reader), so the
    # factory keeps its default layer dependency for TiTiler's built-in routes.
    layer_dependency: type[DefaultDependency] = MosaicLayerParams
    default_max_items = 1000

    def register(self, factory: MosaicTilerFactory):  # type: ignore[override]
        async def retrieve(
            mosaic_id: str, reader_params: dict, include_tiles: bool = False
        ) -> MosaicJSON | None:
            mosaic_uri = mk_src_path(mosaic_id)

            try:
                return await asyncio.wait_for(
                    asyncio.get_running_loop().run_in_executor(
                        None,  # executor
                        read_mosaicjson_sync,  # func
                        mosaic_uri,
                        reader_params,
                        include_tiles,
                    ),
                    20,
                )
            except TimeoutError as e:
                raise HTTPException(
                    HTTP_500_INTERNAL_SERVER_ERROR,
                    "Error: timeout retrieving mosaic from datastore.",
                ) from e
            except MosaicError:
                return None

        async def store(
            mosaic_id: str,
            mosaicjson: MosaicJSON,
            env: dict,
            overwrite: bool,
            items: dict[str, dict] | None = None,
        ) -> None:
            try:
                existing = await retrieve(mosaic_id, env)
            except HTTPException:
                raise
            except Exception:  # noqa
                existing = None

            if not overwrite and existing:
                raise StoreException("Attempting to create already existing mosaic")
            if overwrite and not existing:
                raise StoreException("Attempting to update non-existant mosaic")

            mosaic_uri = mk_src_path(mosaic_id)

            try:
                await asyncio.wait_for(
                    asyncio.get_running_loop().run_in_executor(
                        None,  # executor
                        mosaic_write,  # func
                        mosaic_uri,
                        mosaicjson,
                        overwrite,
                        items,
                    ),
                    20,
                )
            except TimeoutError as e:
                raise HTTPException(
                    HTTP_500_INTERNAL_SERVER_ERROR,
                    "Error: timeout storing mosaic in datastore",
                ) from e

        # todo: make this safer in case visual doesn't exist
        # how to handle others?
        # support for selection by role?
        def asset_href(feature: dict, asset_name: str) -> str:
            if href := feature.get("assets", {}).get(asset_name, {}).get("href"):
                return href
            else:
                raise ValueError(f"Asset with name '{asset_name}' could not be found.")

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
                    raise ValueError(
                        "STAC Items likely have MultiPolygon geometry, and only Polygon is supported."
                    ) from e
                except Exception as e:
                    raise RuntimeError(
                        f"Error extracting mosaic data from results: {e}"
                    ) from e
            else:
                return None

        async def mosaicjson_from_stac_api_query(
            req: StacApiQueryRequestBody,
        ) -> tuple[MosaicJSON, dict[str, dict] | None]:
            """Create a mosaic for the given parameters"""

            if not req.stac_api_root:
                raise HTTPException(
                    HTTP_400_BAD_REQUEST,
                    "Error: stac_api_root field must be non-empty.",
                )

            try:
                try:
                    features = await asyncio.wait_for(
                        asyncio.get_running_loop().run_in_executor(
                            None,
                            execute_stac_search,
                            req,  # executor  # func
                        ),
                        30,
                    )
                except TimeoutError as e:
                    raise HTTPException(
                        HTTP_500_INTERNAL_SERVER_ERROR,
                        "Error: timeout executing STAC API search.",
                    ) from e
                except TooManyResultsException as e:
                    raise HTTPException(
                        HTTP_400_BAD_REQUEST,
                        f"Error: too many results from STAC API Search: {e}",
                    ) from e

                if not features:
                    raise HTTPException(
                        HTTP_500_INTERNAL_SERVER_ERROR,
                        "Error: STAC API Search returned no results.",
                    )

                try:
                    extracted = await asyncio.wait_for(
                        asyncio.get_running_loop().run_in_executor(
                            None,
                            extract_mosaicjson_from_features,
                            features,
                            req.asset_name if req.asset_name else "visual",
                            req.multi_asset,
                        ),
                        60,  # todo: how much time should/can it take?
                    )
                except TimeoutError as e:
                    raise HTTPException(
                        HTTP_500_INTERNAL_SERVER_ERROR,
                        "Error: timeout reading a COG asset and generating MosaicJSON definition",
                    ) from e

                if extracted is None:
                    raise HTTPException(
                        HTTP_500_INTERNAL_SERVER_ERROR,
                        "Error: could not extract mosaic data",
                    )
                mosaicjson, items = extracted

                mosaicjson.name = req.name
                mosaicjson.description = req.description
                mosaicjson.attribution = req.attribution
                mosaicjson.version = req.version if req.version else "0.0.1"

                return mosaicjson, items

            except HTTPException:
                raise
            except Exception as e:
                raise HTTPException(
                    HTTP_500_INTERNAL_SERVER_ERROR, f"Error: {e}"
                ) from e

        def mk_src_path(mosaic_id: str) -> str:
            settings = ApiSettings()
            if settings.mosaic_backend == "dynamodb://":
                return f"{settings.mosaic_backend}{settings.mosaic_host}:{mosaic_id}"
            else:
                return f"{settings.mosaic_backend}{settings.mosaic_host}/{mosaic_id}{settings.mosaic_format}"

        def mk_mosaic_entity(mosaic_id: str, self_uri: str) -> MosaicEntity:
            return MosaicEntity(
                id=mosaic_id,
                links=[
                    Link(
                        rel="self", href=self_uri, type="application/json", title="Self"
                    ),
                    Link(
                        rel="mosaicjson",
                        href=f"{self_uri}/mosaicjson",
                        type="application/json",
                        title="MosiacJSON",
                    ),
                    Link(
                        rel="tilejson",
                        href=f"{self_uri}/tilejson.json",
                        type="application/json",
                        title="TileJSON",
                    ),
                    Link(
                        rel="tiles",
                        href=f"{self_uri}/tiles/{{z}}/{{x}}/{{y}}",
                        type="application/json",
                        title="Tiles",
                    ),
                    Link(
                        rel="wmts",
                        href=f"{self_uri}/WMTSCapabilities.xml",
                        type="application/json",
                        title="WMTS",
                    ),
                ],
            )

        async def populate_mosaicjson(
            request: Request, content_type: str | None
        ) -> tuple[MosaicJSON, dict[str, dict] | None]:
            body_json = await request.json()
            content_type = (content_type or "").split(";", 1)[0].strip().lower()
            if content_type in (
                "",
                "application/json",
                "application/vnd.titiler.mosaicjson+json",
            ):
                mosaicjson = MosaicJSON(**body_json)
                if mosaicjson.asset_type == STAC_ITEM_KEY_ASSET_TYPE:
                    raise HTTPException(
                        HTTP_400_BAD_REQUEST,
                        f"Error: asset_type '{STAC_ITEM_KEY_ASSET_TYPE}' can only "
                        "be created from a STAC API query.",
                    )
                return mosaicjson, None
            elif content_type == "application/vnd.titiler.urls+json":
                mosaicjson = await mosaicjson_from_urls(UrisRequestBody(**body_json))
                return mosaicjson, None
            elif content_type == "application/vnd.titiler.stac-api-query+json":
                return await mosaicjson_from_stac_api_query(
                    StacApiQueryRequestBody(**body_json)
                )
            else:
                raise HTTPException(
                    HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                    "Error: media in Content-Type header is not supported.",
                )

        def mosaic_write(
            mosaic_uri: str,
            mosaicjson: MosaicJSON,
            overwrite: bool,
            items: dict[str, dict] | None,
        ) -> None:
            with factory.backend(mosaic_uri, mosaic_def=mosaicjson) as mosaic:  # type: ignore[call-arg]
                mosaic.write(overwrite=overwrite)
                # after write(), whose overwrite deletes every record of the mosaic
                if items:
                    write_items(mosaic, items)

        def execute_stac_search(mosaic_request: StacApiQueryRequestBody) -> list[dict]:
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
                    if mosaic_request.max_items
                    and mosaic_request.max_items < self.default_max_items
                    else self.default_max_items,
                    limit=mosaic_request.limit if mosaic_request.limit else 100,
                )

                return list(search_result.items_as_dicts())
            except TooManyResultsException:
                raise
            except Exception as e:
                raise RuntimeError(f"STAC Search error: {e}") from e

        def read_mosaicjson_sync(
            mosaic_uri: str, reader_params: dict, include_tiles: bool
        ) -> MosaicJSON:
            with factory.backend(
                mosaic_uri,
                reader=factory.dataset_reader,
                reader_options={**reader_params},
            ) as mosaic:
                mosaicjson = mosaic.mosaic_def
                if include_tiles and isinstance(mosaic, DynamoDBBackend):
                    keys = (
                        mosaic._fetch_dynamodb(qk)
                        for qk in mosaic._quadkeys
                        if not qk.startswith(ITEM_QUADKEY_PREFIX)
                    )
                    mosaicjson.tiles = {x["quadkey"]: x["assets"] for x in keys}
                return mosaicjson

        def render_tile(
            mosaic_uri: str,
            z: int,
            x: int,
            y: int,
            tilesize: int,
            format: ImageType | None,
            layer_params: dict,
            dataset_params: dict,
            render_params: dict,
            colormap: ColorMapType,
            reader_params: dict,
        ) -> tuple[bytes, Any, ImageType, list[tuple[str, float]]]:
            """Create map tile from a COG."""
            timings = []

            threads = int(os.getenv("MOSAIC_CONCURRENCY", MAX_THREADS))
            with (
                Timer() as t,
                factory.backend(mosaic_uri) as src_dst,
            ):
                configure_reader(src_dst, reader_params, layer_params, x, y, z)
                mosaic_read = t.from_start
                timings.append(("mosaicread", round(mosaic_read * 1000, 2)))

                data, _ = src_dst.tile(
                    x,
                    y,
                    z,
                    threads=threads,
                    tilesize=tilesize,
                    **layer_params,
                    **dataset_params,
                )
            timings.append(("dataread", round((t.elapsed - mosaic_read) * 1000, 2)))

            if not format:
                format = ImageType.jpeg if data.mask.all() else ImageType.png

            with Timer() as t:
                image = data.post_process()
            timings.append(("postprocess", round(t.elapsed * 1000, 2)))

            if "rescale" in render_params:
                image.rescale(render_params["rescale"])

            with Timer() as t:
                content = image.render(
                    img_format=format.driver,
                    colormap=colormap,
                    **format.profile,
                    **render_params,
                )
            timings.append(("format", round(t.elapsed * 1000, 2)))

            return content, data.assets, format, timings

        # with dynamodb backend, the tiles field for this is always empty
        # https://github.com/developmentseed/cogeo-mosaic/issues/175
        @factory.router.get(
            "/mosaics/{mosaic_id}",
            response_model=MosaicEntity,
            responses={
                HTTP_200_OK: {
                    "description": "Return a Mosaic resource for the given ID."
                },
                HTTP_404_NOT_FOUND: {
                    "description": "Mosaic resource for the given ID does not exist."
                },
            },
        )
        async def get_mosaic(
            request: Request,
            mosaic_id: str,
            env: dict = Depends(factory.environment_dependency),
            reader_params: DefaultDependency = Depends(factory.reader_dependency),
        ) -> MosaicEntity:
            self_uri = factory.url_for(request, "get_mosaic", mosaic_id=mosaic_id)
            with rasterio.Env(**env):
                if await retrieve(mosaic_id, reader_params.as_dict()):
                    return mk_mosaic_entity(mosaic_id=mosaic_id, self_uri=self_uri)
                else:
                    raise HTTPException(
                        HTTP_404_NOT_FOUND,
                        "Error: mosaic with given ID does not exist.",
                    )

        @factory.router.get(
            "/mosaics/{mosaic_id}/mosaicjson",
            response_model=MosaicJSON,
            responses={
                200: {
                    "description": "Return a MosaicJSON definition for the given ID."
                },
                404: {
                    "description": "Mosaic resource for the given ID does not exist."
                },
            },
        )
        async def get_mosaic_mosaicjson(
            mosaic_id: str,
            env: dict = Depends(factory.environment_dependency),
            reader_params: DefaultDependency = Depends(factory.reader_dependency),
        ) -> MosaicJSON:
            with rasterio.Env(**env):
                if m := await retrieve(
                    mosaic_id, reader_params.as_dict(), include_tiles=True
                ):
                    return m
                else:
                    raise HTTPException(
                        HTTP_404_NOT_FOUND,
                        "Error: mosaic with given ID does not exist.",
                    )

        # derived from cogeo.xyz
        @factory.router.get(
            r"/mosaics/{mosaic_id}/tilejson.json",
            response_model=TileJSON,
            responses={
                200: {"description": "Return a tilejson for the given ID."},
                404: {
                    "description": "Mosaic resource for the given ID does not exist."
                },
            },
            response_model_exclude_none=True,
        )
        async def get_mosaic_tilejson(
            mosaic_id: str,
            request: Request,
            tile_format: ImageType | None = Query(
                None, description="Output image type. Default is auto."
            ),
            tilesize: int = Query(512, gt=0, description="Tile size in pixels."),
            minzoom: int | None = Query(None, description="Overwrite default minzoom."),
            maxzoom: int | None = Query(None, description="Overwrite default maxzoom."),
            layer_params: MosaicLayerParams = Depends(self.layer_dependency),
            dataset_params: DatasetParams = Depends(factory.dataset_dependency),
            render_params: ImageRenderingParams = Depends(factory.render_dependency),
            colormap: ColorMapType = Depends(factory.colormap_dependency),
            env: dict = Depends(factory.environment_dependency),
            reader_params: DefaultDependency = Depends(factory.reader_dependency),
        ) -> TileJSON:
            """Return TileJSON document for a MosaicJSON."""

            kwargs = {
                "mosaic_id": mosaic_id,
                "z": "{z}",
                "x": "{x}",
                "y": "{y}",
            }
            if tile_format:
                kwargs["format"] = tile_format.value
            tiles_url = factory.url_for(request, "tile", **kwargs)

            excluded = {"TileMatrixSetId", "tile_format"}
            q = [
                (k, v)
                for k, v in request.query_params.multi_items()
                if k not in excluded
            ]
            if "tilesize" not in request.query_params:
                q.append(("tilesize", str(tilesize)))
            qs = urlencode(q)
            tiles_url += f"?{qs}"

            with rasterio.Env(**env):
                if mosaicjson := await retrieve(mosaic_id, reader_params.as_dict()):
                    center = mosaicjson.center
                    bounds = list(mosaicjson.bounds)
                    if center is not None and minzoom is not None:
                        center_x, center_y, _ = center
                        center = (center_x, center_y, minzoom)
                    return TileJSON(
                        bounds=bounds,
                        center=center,
                        minzoom=minzoom if minzoom is not None else mosaicjson.minzoom,
                        maxzoom=maxzoom if maxzoom is not None else mosaicjson.maxzoom,
                        name=mosaic_id,
                        tiles=[tiles_url],
                    )
                else:
                    raise HTTPException(
                        HTTP_404_NOT_FOUND,
                        "Error: mosaic with given ID does not exist.",
                    )

        @factory.router.post(
            "/mosaics",
            status_code=HTTP_201_CREATED,
            responses={
                HTTP_201_CREATED: {"description": "Created a new mosaic"},
                HTTP_409_CONFLICT: {
                    "description": "Conflict while trying to create mosaic"
                },
                HTTP_500_INTERNAL_SERVER_ERROR: {
                    "description": "Mosaic could not be created"
                },
            },
            response_model=MosaicEntity,
        )
        async def post_mosaics(
            mosaic_json: MosaicJSON | UrisRequestBody | StacApiQueryRequestBody,
            request: Request,
            response: Response,
            content_type: str | None = Header(None),
            env: dict = Depends(factory.environment_dependency),
        ) -> MosaicEntity:
            """Create a MosaicJSON"""

            mosaicjson, items = await populate_mosaicjson(request, content_type)
            mosaic_id = str(uuid.uuid4())

            # duplicate IDs are unlikely to exist, but handle it just to be safe
            try:
                with rasterio.Env(**env):
                    await store(
                        mosaic_id, mosaicjson, env, overwrite=False, items=items
                    )
            except StoreException as e:
                raise HTTPException(
                    HTTP_409_CONFLICT, "Error: mosaic with given ID already exists"
                ) from e
            except Exception as e:
                logger.error(f"could not save mosaic: {e}")
                raise HTTPException(
                    HTTP_500_INTERNAL_SERVER_ERROR, "Error: could not save mosaic"
                ) from e

            self_uri = factory.url_for(request, "get_mosaic", mosaic_id=mosaic_id)

            response.headers["Location"] = self_uri

            return mk_mosaic_entity(mosaic_id, self_uri)

        # derived from cogeo-xyz
        @factory.router.get(
            r"/mosaics/{mosaic_id}/tiles/{z}/{x}/{y}", **img_endpoint_params
        )
        @factory.router.get(
            r"/mosaics/{mosaic_id}/tiles/{z}/{x}/{y}.{format}", **img_endpoint_params
        )
        async def tile(
            mosaic_id: str,
            z: int = Path(..., ge=0, le=30, description="Mercator tiles's zoom level"),
            x: int = Path(..., description="Mercator tiles's column"),
            y: int = Path(..., description="Mercator tiles's row"),
            tilesize: int = Query(256, gt=0, description="Tile size in pixels."),
            format: Annotated[
                ImageType | None,
                "Output image type. Default is auto.",
            ] = None,
            layer_params: MosaicLayerParams = Depends(self.layer_dependency),
            dataset_params: DatasetParams = Depends(factory.dataset_dependency),
            render_params: ImageRenderingParams = Depends(factory.render_dependency),
            colormap: ColorMapType = Depends(factory.colormap_dependency),
            env: dict = Depends(factory.environment_dependency),
            reader_params: DefaultDependency = Depends(factory.reader_dependency),
        ):
            """Create map tile from a mosaic."""

            try:
                with rasterio.Env(**env):
                    (
                        content,
                        data_assets,
                        img_format,
                        timings,
                    ) = await asyncio.wait_for(
                        asyncio.get_running_loop().run_in_executor(
                            None,  # executor
                            render_tile,  # func
                            mk_src_path(mosaic_id),
                            z,
                            x,
                            y,
                            tilesize,
                            format,
                            layer_params.as_dict(),
                            dataset_params.as_dict(),
                            render_params.as_dict(),
                            colormap,
                            reader_params.as_dict(),
                        ),
                        int(os.getenv("MOSAIC_TILE_TIMEOUT", "30")),
                    )
            except TimeoutError as e:
                raise HTTPException(
                    HTTP_500_INTERNAL_SERVER_ERROR,
                    "Error: timeout executing rendering tile.",
                ) from e

            headers: dict[str, str] = {}

            if OptionalHeader.server_timing in factory.optional_headers:
                headers["Server-Timing"] = ", ".join(
                    [f"{name};dur={time}" for (name, time) in timings]
                )

            if OptionalHeader.x_assets in factory.optional_headers:
                headers["X-Assets"] = ",".join(data_assets)

            return Response(content, media_type=img_format.mediatype, headers=headers)

        @factory.router.get(
            "/mosaics/{mosaic_id}/WMTSCapabilities.xml", response_class=XMLResponse
        )
        def wmts(
            request: Request,
            mosaic_id: str,
            tile_format: ImageType = Query(
                ImageType.png, description="Output image type. Default is png."
            ),
            minzoom: int | None = Query(None, description="Overwrite default minzoom."),
            maxzoom: int | None = Query(None, description="Overwrite default maxzoom."),
            layer_params: MosaicLayerParams = Depends(self.layer_dependency),
            dataset_params: DatasetParams = Depends(factory.dataset_dependency),
            render_params: ImageRenderingParams = Depends(factory.render_dependency),
            colormap: ColorMapType = Depends(factory.colormap_dependency),
        ):
            """OGC WMTS endpoint."""
            if minzoom and maxzoom and minzoom > maxzoom:
                raise HTTPException(
                    status_code=422,
                    detail="minzoom parameter must be less than or equal to maxzoom",
                )

            tiles_url = factory.url_for(
                request,
                "tile",
                mosaic_id=mosaic_id,
                z="{TileMatrix}",
                x="{TileCol}",
                y="{TileRow}",
                format=tile_format.value,
            )

            excluded = {
                "tile_format",
                "minzoom",
                "maxzoom",
                "SERVICE",
                "REQUEST",
                "tilesize",
            }
            qs = urlencode(
                [
                    (k, v)
                    for k, v in request.query_params.multi_items()
                    if k not in excluded
                ]
            )
            tiles_url += f"?{qs}"

            mosaic_uri = mk_src_path(mosaic_id)

            with factory.backend(mosaic_uri) as src_dst:
                bounds = src_dst.bounds
                minzoom = minzoom if minzoom is not None else src_dst.minzoom
                maxzoom = maxzoom if maxzoom is not None else src_dst.maxzoom

            tms = morecantile.tms.get("WebMercatorQuad")

            tileMatrix = []
            for zoom in range(minzoom, maxzoom + 1):
                matrix = tms.matrix(zoom)
                tm = f"""
                        <TileMatrix>
                            <ows:Identifier>{matrix.id}</ows:Identifier>
                            <ScaleDenominator>{matrix.scaleDenominator}</ScaleDenominator>
                            <TopLeftCorner>{matrix.pointOfOrigin[0]} {matrix.pointOfOrigin[1]}</TopLeftCorner>
                            <TileWidth>{matrix.tileWidth}</TileWidth>
                            <TileHeight>{matrix.tileHeight}</TileHeight>
                            <MatrixWidth>{matrix.matrixWidth}</MatrixWidth>
                            <MatrixHeight>{matrix.matrixHeight}</MatrixHeight>
                        </TileMatrix>"""
                tileMatrix.append(tm)

            return factory.templates.TemplateResponse(
                name="wmts.xml",
                request=request,
                context={
                    "tiles_endpoint": tiles_url,
                    "bounds": bounds,
                    "tileMatrix": tileMatrix,
                    "tms": tms,
                    "title": "Cloud Optimized GeoTIFF",
                    "layer_name": "cogeo",
                    "media_type": tile_format.mediatype,
                },
                media_type=MediaType.xml.value,
            )

        async def mosaicjson_from_urls(urisrb: UrisRequestBody) -> MosaicJSON:
            if len(urisrb.urls) > self.default_max_items:
                raise HTTPException(
                    HTTP_400_BAD_REQUEST,
                    f"Error: a maximum of {self.default_max_items} URLs can be mosaiced.",
                )

            try:
                mosaicjson = await asyncio.wait_for(
                    asyncio.get_running_loop().run_in_executor(
                        None,  # executor
                        lambda: MosaicJSON.from_urls(
                            urls=urisrb.urls,
                            minzoom=urisrb.minzoom,
                            maxzoom=urisrb.maxzoom,
                            max_threads=int(
                                os.getenv("MOSAIC_CONCURRENCY", MAX_THREADS)
                            ),  # todo
                        ),
                    ),
                    20,
                )
            except TimeoutError as e:
                raise HTTPException(
                    HTTP_500_INTERNAL_SERVER_ERROR,
                    "Error: timeout reading URLs and generating MosaicJSON definition",
                ) from e

            if mosaicjson is None:
                raise HTTPException(
                    HTTP_500_INTERNAL_SERVER_ERROR,
                    "Error: could not extract mosaic data",
                )

            mosaicjson.name = urisrb.name
            mosaicjson.description = urisrb.description
            mosaicjson.attribution = urisrb.attribution
            mosaicjson.version = urisrb.version if urisrb.version else "0.0.1"

            return mosaicjson
