import asyncio
import logging
import os
import uuid
from dataclasses import dataclass
from typing import Annotated, Any, NamedTuple
from urllib.parse import urlencode

import morecantile
import rasterio
from cogeo_mosaic.backends import DynamoDBBackend
from cogeo_mosaic.errors import MosaicError
from cogeo_mosaic.mosaic import MosaicJSON
from fastapi import Depends, Header, HTTPException, Path, Query
from pydantic import AfterValidator
from rio_tiler.constants import MAX_THREADS
from rio_tiler.errors import EmptyMosaicError, NoAssetFoundError
from rio_tiler.io import Reader, STACReader
from rio_tiler.types import ColorMapType
from rio_tiler.utils import Timer
from starlette.requests import Request
from starlette.responses import Response
from starlette.status import (
    HTTP_200_OK,
    HTTP_201_CREATED,
    HTTP_400_BAD_REQUEST,
    HTTP_204_NO_CONTENT,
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
    StacQueryMode,
    StoreException,
    TooManyResultsException,
    UrisRequestBody,
)

from .items import (
    ITEM_QUADKEY_PREFIX,
    STAC_ITEM_KEY_ASSET_TYPE,
    StoredItemSTACReader,
    read_items,
    write_items,
)
from .query_store import QUERY_QUADKEY, read_query, write_query
from .render_deadline import (
    RenderDeadlineExceeded,
    deadline_from_now,
    reader_with_deadline,
)
from .settings import ApiSettings
from .stac_query import (
    STAC_QUERY_ASSET_TYPE,
    InvalidStacQueryError,
    StacQueryError,
    dynamic_mosaicjson_from_stac_api_query,
    mosaicjson_from_stac_api_query,
)
from .stac_query_backend import StacQueryBackend

logger = logging.getLogger(__name__)

# MosaicJSON `asset_type` marking tile entries as STAC Item URLs rather than COG hrefs
STAC_ITEM_ASSET_TYPE = "application/geo+json"
ASSET_LAYER_PARAMS = {"assets", "asset_as_band"}
# asset_types only this server creates; never accepted in a posted MosaicJSON
SERVER_ONLY_ASSET_TYPES = (STAC_ITEM_KEY_ASSET_TYPE, STAC_QUERY_ASSET_TYPE)


class NewMosaic(NamedTuple):
    """What POST /mosaics stores: the mosaic plus any records stored beside it."""

    mosaicjson: MosaicJSON
    # slimmed STAC Items of a multi-asset snapshot
    items: dict[str, dict] | None = None
    # the query of a dynamic mosaic
    query: StacApiQueryRequestBody | None = None
    # set only for mosaics created from a STAC query
    mode: StacQueryMode | None = None


class RenderedTile(NamedTuple):
    """A rendered tile; ``content`` is None for an empty dynamic tile."""

    content: bytes | None
    assets: list
    format: ImageType | None
    timings: list[tuple[str, float]]
    # read through StacQueryBackend
    dynamic: bool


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


def check_layer_params(multi_asset: bool, layer_params: dict) -> None:
    """Reject layer params the mosaic's kind of reader can't use."""
    if multi_asset:
        if "indexes" in layer_params:
            raise HTTPException(
                HTTP_400_BAD_REQUEST,
                "Error: bidx is not supported for multi-asset mosaics, "
                "use assets={name}|bidx={indexes}.",
            )
    elif used := ASSET_LAYER_PARAMS & layer_params.keys():
        raise HTTPException(
            HTTP_400_BAD_REQUEST,
            f"Error: {sorted(used)} require a multi-asset mosaic.",
        )


def configure_reader(
    src_dst: Any, reader_params: dict, layer_params: dict, x: int, y: int, z: int
) -> Any:
    """Return the backend to read the tile from, with the reader matching the mosaic.

    That is ``src_dst`` itself, except for dynamic mosaics, which read from a
    ``StacQueryBackend`` running their stored query.
    """
    mosaic_def = src_dst.mosaic_def
    default_assets = (mosaic_def.layers or {}).get("default_assets")

    if mosaic_def.asset_type == STAC_QUERY_ASSET_TYPE:
        query = read_query(src_dst)
        check_layer_params(query.multi_asset, layer_params)
        settings = ApiSettings()
        return StacQueryBackend(
            src_dst.input,
            mosaic_def=mosaic_def,
            query=query,
            max_items=settings.stac_query_tile_max_items,
            reader=StoredItemSTACReader if query.multi_asset else Reader,
            reader_options=(
                {"default_assets": default_assets, **reader_params}
                if query.multi_asset
                else dict(reader_params)
            ),
        )

    multi_asset = mosaic_def.asset_type in (
        STAC_ITEM_KEY_ASSET_TYPE,
        STAC_ITEM_ASSET_TYPE,
    )
    check_layer_params(multi_asset, layer_params)
    if multi_asset:
        reader_options = {"default_assets": default_assets, **reader_params}
        if mosaic_def.asset_type == STAC_ITEM_KEY_ASSET_TYPE:
            src_dst.reader = StoredItemSTACReader
            reader_options["items"] = read_items(
                src_dst, src_dst.assets_for_tile(x, y, z)
            )
        else:
            src_dst.reader = STACReader
        src_dst.reader_options = reader_options
        return src_dst

    src_dst.reader = Reader
    src_dst.reader_options = reader_params
    return src_dst


@dataclass
class mosaicExtension(FactoryExtension):
    # Only this extension's routes can read STAC assets (via configure_reader), so the
    # factory keeps its default layer dependency for TiTiler's built-in routes.
    layer_dependency: type[DefaultDependency] = MosaicLayerParams
    default_max_items = 1000

    def register(self, factory: MosaicTilerFactory):  # type: ignore[override]
        async def retrieve(
            mosaic_id: str,
            reader_params: dict,
            include_tiles: bool = False,
            env: dict | None = None,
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
                        env or {},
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
            query: StacApiQueryRequestBody | None = None,
        ) -> None:
            try:
                existing = await retrieve(mosaic_id, {}, env=env)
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
                        query,
                        env,
                    ),
                    20,
                )
            except TimeoutError as e:
                raise HTTPException(
                    HTTP_500_INTERNAL_SERVER_ERROR,
                    "Error: timeout storing mosaic in datastore",
                ) from e

        def mk_src_path(mosaic_id: str) -> str:
            settings = ApiSettings()
            if settings.mosaic_backend == "dynamodb://":
                return f"{settings.mosaic_backend}{settings.mosaic_host}:{mosaic_id}"
            else:
                return f"{settings.mosaic_backend}{settings.mosaic_host}/{mosaic_id}{settings.mosaic_format}"

        def mk_mosaic_entity(
            mosaic_id: str, self_uri: str, mode: StacQueryMode | None = None
        ) -> MosaicEntity:
            return MosaicEntity(
                id=mosaic_id,
                mode=mode,
                links=[
                    Link(
                        rel="self", href=self_uri, type="application/json", title="Self"
                    ),
                ]
                # a dynamic mosaic has no stored tiles, so no MosaicJSON (404)
                + (
                    []
                    if mode == "dynamic"
                    else [
                        Link(
                            rel="mosaicjson",
                            href=f"{self_uri}/mosaicjson",
                            type="application/json",
                            title="MosiacJSON",
                        )
                    ]
                )
                + [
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
                ]
                + (
                    [
                        Link(
                            rel="query",
                            href=f"{self_uri}/query",
                            type="application/json",
                            title="STAC query",
                        )
                    ]
                    if mode == "dynamic"
                    else []
                ),
            )

        async def populate_mosaicjson(
            request: Request, content_type: str | None
        ) -> NewMosaic:
            body_json = await request.json()
            content_type = (content_type or "").split(";", 1)[0].strip().lower()
            if content_type in (
                "",
                "application/json",
                "application/vnd.titiler.mosaicjson+json",
            ):
                mosaicjson = MosaicJSON(**body_json)
                if mosaicjson.asset_type in SERVER_ONLY_ASSET_TYPES:
                    raise HTTPException(
                        HTTP_400_BAD_REQUEST,
                        f"Error: asset_type '{mosaicjson.asset_type}' can only "
                        "be created from a STAC API query.",
                    )
                return NewMosaic(mosaicjson)
            elif content_type == "application/vnd.titiler.urls+json":
                mosaicjson = await mosaicjson_from_urls(UrisRequestBody(**body_json))
                return NewMosaic(mosaicjson)
            elif content_type == "application/vnd.titiler.stac-api-query+json":
                req = StacApiQueryRequestBody(**body_json)
                mode = req.mode or ApiSettings().stac_query_default_mode
                try:
                    if mode == "dynamic":
                        # store the resolved mode, not the request's possibly empty one
                        query = req.model_copy(update={"mode": mode})
                        return NewMosaic(
                            await dynamic_mosaicjson_from_stac_api_query(query),
                            query=query,
                            mode=mode,
                        )
                    mosaicjson, items = await mosaicjson_from_stac_api_query(
                        req, self.default_max_items
                    )
                    return NewMosaic(mosaicjson, items=items, mode=mode)
                except TooManyResultsException as e:
                    raise HTTPException(
                        HTTP_400_BAD_REQUEST,
                        f"Error: too many results from STAC API Search: {e}",
                    ) from e
                except InvalidStacQueryError as e:
                    raise HTTPException(HTTP_400_BAD_REQUEST, f"Error: {e}") from e
                except StacQueryError as e:
                    raise HTTPException(
                        HTTP_500_INTERNAL_SERVER_ERROR, f"Error: {e}"
                    ) from e
            else:
                raise HTTPException(
                    HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                    "Error: media in Content-Type header is not supported.",
                )

        # Workers enter rasterio.Env themselves: it is per thread, so holding it on
        # the event-loop thread across an await is shared by overlapping requests,
        # and the first to leave removes it for the others ("No GDAL environment
        # exists"). It also never reached the worker thread doing the reads.
        def mosaic_write(
            mosaic_uri: str,
            mosaicjson: MosaicJSON,
            overwrite: bool,
            items: dict[str, dict] | None,
            query: StacApiQueryRequestBody | None,
            env: dict,
        ) -> None:
            with (
                rasterio.Env(**env),
                factory.backend(mosaic_uri, mosaic_def=mosaicjson) as mosaic,  # type: ignore[call-arg]
            ):
                # before write(): the metadata record it writes is what makes the id
                # exist, so readers never see a dynamic mosaic without its query
                if query:
                    write_query(mosaic, query)
                mosaic.write(overwrite=overwrite)
                # after write(), whose overwrite deletes every record of the mosaic
                if items:
                    write_items(mosaic, items)

        def read_mosaicjson_sync(
            mosaic_uri: str, reader_params: dict, include_tiles: bool, env: dict
        ) -> MosaicJSON:
            with (
                rasterio.Env(**env),
                factory.backend(
                    mosaic_uri,
                    reader=factory.dataset_reader,
                    reader_options={**reader_params},
                ) as mosaic,
            ):
                mosaicjson = mosaic.mosaic_def
                if include_tiles and isinstance(mosaic, DynamoDBBackend):
                    keys = (
                        mosaic._fetch_dynamodb(qk)
                        for qk in mosaic._quadkeys
                        if not qk.startswith(ITEM_QUADKEY_PREFIX)
                        and qk != QUERY_QUADKEY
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
            env: dict,
            deadline: float,
        ) -> RenderedTile:
            """Create map tile from a COG.

            ``deadline`` (``time.monotonic()``) is when the request times out; past
            it, no more assets are opened (see ``render_deadline``).
            """
            with rasterio.Env(**env):
                return _render_tile(
                    mosaic_uri,
                    z,
                    x,
                    y,
                    tilesize,
                    format,
                    layer_params,
                    dataset_params,
                    render_params,
                    colormap,
                    reader_params,
                    deadline,
                )

        def _render_tile(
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
            deadline: float,
        ) -> RenderedTile:
            timings: list[tuple[str, float]] = []

            threads = int(os.getenv("MOSAIC_CONCURRENCY", MAX_THREADS))
            with (
                Timer() as t,
                factory.backend(mosaic_uri) as src_dst,
            ):
                mosaic_def = src_dst.mosaic_def
                if (
                    mosaic_def.asset_type == STAC_QUERY_ASSET_TYPE
                    and z < mosaic_def.minzoom
                ):
                    # Below minzoom a dynamic tile covers a large area: one search
                    # and up to the per-tile cap of COG reads below their native
                    # zoom, for every tile in view. Clients that ignore TileJSON's
                    # minzoom would otherwise make the server do that work, so
                    # answer empty without searching. Snapshot mosaics still render.
                    # Intersects queries are included even though their area bounds
                    # the work; exempt them if clipped mosaics need low-zoom imagery.
                    return RenderedTile(None, [], None, timings, True)

                src_dst = configure_reader(  # noqa: PLW2901
                    src_dst, reader_params, layer_params, x, y, z
                )
                # wrapped here, after configure_reader has chosen the reader for
                # this mosaic type (or built the dynamic backend)
                src_dst.reader = reader_with_deadline(src_dst.reader, deadline)
                dynamic = isinstance(src_dst, StacQueryBackend)
                mosaic_read = t.from_start
                timings.append(("mosaicread", round(mosaic_read * 1000, 2)))

                try:
                    data, _ = src_dst.tile(
                        x,
                        y,
                        z,
                        threads=threads,
                        tilesize=tilesize,
                        **layer_params,
                        **dataset_params,
                    )
                except (NoAssetFoundError, EmptyMosaicError):
                    if not dynamic:
                        raise
                    # an empty dynamic tile may fill as new items arrive, so the
                    # route answers it with the dynamic cache header, not the default
                    return RenderedTile(None, [], None, timings, dynamic)
                except RenderDeadlineExceeded:
                    # the route has already answered with a timeout error
                    logger.warning(
                        f"tile {z}/{x}/{y} of {mosaic_uri}: stopped reading assets "
                        "after the request timed out"
                    )
                    raise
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

            return RenderedTile(content, data.assets, format, timings, dynamic)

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
            if m := await retrieve(mosaic_id, reader_params.as_dict(), env=env):
                # only dynamic mosaics record how they were created
                mode: StacQueryMode | None = (
                    "dynamic" if m.asset_type == STAC_QUERY_ASSET_TYPE else None
                )
                return mk_mosaic_entity(
                    mosaic_id=mosaic_id, self_uri=self_uri, mode=mode
                )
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
                    "description": "No mosaic with the given ID, or it is a dynamic "
                    "STAC query, which has no stored tiles (its query is at "
                    "/mosaics/{mosaic_id}/query)."
                },
            },
        )
        async def get_mosaic_mosaicjson(
            mosaic_id: str,
            env: dict = Depends(factory.environment_dependency),
            reader_params: DefaultDependency = Depends(factory.reader_dependency),
        ) -> MosaicJSON:
            if m := await retrieve(
                mosaic_id, reader_params.as_dict(), include_tiles=True, env=env
            ):
                if m.asset_type == STAC_QUERY_ASSET_TYPE:
                    raise HTTPException(
                        HTTP_404_NOT_FOUND,
                        f"Error: mosaic {mosaic_id} is a dynamic STAC query and "
                        "has no stored tiles; see "
                        f"/mosaics/{mosaic_id}/query for its query.",
                    )
                return m
            else:
                raise HTTPException(
                    HTTP_404_NOT_FOUND,
                    "Error: mosaic with given ID does not exist.",
                )

        def read_query_sync(mosaic_uri: str) -> StacApiQueryRequestBody | None:
            with factory.backend(mosaic_uri) as mosaic:
                if mosaic.mosaic_def.asset_type != STAC_QUERY_ASSET_TYPE:
                    return None
                try:
                    return read_query(mosaic)
                except MosaicError as e:
                    # the mosaic exists, so this is not the route's 404
                    raise HTTPException(
                        HTTP_500_INTERNAL_SERVER_ERROR,
                        f"Error: could not read the stored STAC query: {e}",
                    ) from e

        @factory.router.get(
            "/mosaics/{mosaic_id}/query",
            response_model=StacApiQueryRequestBody,
            response_model_exclude_none=True,
            responses={
                200: {"description": "Return the STAC query of a dynamic mosaic."},
                404: {
                    "description": "No mosaic with the given ID, or it is not a "
                    "dynamic STAC query."
                },
            },
        )
        async def get_mosaic_query(mosaic_id: str) -> StacApiQueryRequestBody:
            try:
                query = await asyncio.wait_for(
                    asyncio.get_running_loop().run_in_executor(
                        None, read_query_sync, mk_src_path(mosaic_id)
                    ),
                    20,
                )
            except TimeoutError as e:
                raise HTTPException(
                    HTTP_500_INTERNAL_SERVER_ERROR,
                    "Error: timeout retrieving mosaic from datastore.",
                ) from e
            except MosaicError:
                query = None
                exists = False
            else:
                exists = True
            if query is None:
                raise HTTPException(
                    HTTP_404_NOT_FOUND,
                    "Error: mosaic is not a dynamic STAC query."
                    if exists
                    else "Error: mosaic with given ID does not exist.",
                )
            return query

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

            if mosaicjson := await retrieve(
                mosaic_id, reader_params.as_dict(), env=env
            ):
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

            new_mosaic = await populate_mosaicjson(request, content_type)
            mosaic_id = str(uuid.uuid4())

            # duplicate IDs are unlikely to exist, but handle it just to be safe
            try:
                await store(
                    mosaic_id,
                    new_mosaic.mosaicjson,
                    env,
                    overwrite=False,
                    items=new_mosaic.items,
                    query=new_mosaic.query,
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

            return mk_mosaic_entity(mosaic_id, self_uri, mode=new_mosaic.mode)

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

            timeout = int(os.getenv("MOSAIC_TILE_TIMEOUT", "30"))
            # taken before submitting, so time queued for a worker thread counts
            deadline = deadline_from_now(timeout)
            try:
                rendered = await asyncio.wait_for(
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
                        env,
                        deadline,
                    ),
                    timeout,
                )
            except (TimeoutError, RenderDeadlineExceeded) as e:
                # the deadline is taken just before wait_for starts its own clock,
                # so a render can hit it a moment before wait_for times out
                raise HTTPException(
                    HTTP_500_INTERNAL_SERVER_ERROR,
                    "Error: timeout executing rendering tile.",
                ) from e
            except StacQueryError as e:
                # a dynamic mosaic's per-tile STAC search failed
                raise HTTPException(
                    HTTP_500_INTERNAL_SERVER_ERROR, f"Error: {e}"
                ) from e

            headers: dict[str, str] = {}
            if rendered.dynamic:
                # dynamic tiles change as new items arrive; this bounds how stale a
                # cached tile can be (CacheControlMiddleware keeps a header set here)
                headers["Cache-Control"] = ApiSettings().stac_query_tile_cachecontrol
            if rendered.content is None:
                return Response(status_code=HTTP_204_NO_CONTENT, headers=headers)

            if OptionalHeader.server_timing in factory.optional_headers:
                headers["Server-Timing"] = ", ".join(
                    [f"{name};dur={time}" for (name, time) in rendered.timings]
                )

            if OptionalHeader.x_assets in factory.optional_headers:
                headers["X-Assets"] = ",".join(rendered.assets)

            assert rendered.format is not None
            return Response(
                rendered.content, media_type=rendered.format.mediatype, headers=headers
            )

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
