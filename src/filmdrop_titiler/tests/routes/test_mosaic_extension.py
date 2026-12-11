"""Tests for the custom ``/mosaicjson/mosaics`` routes added by ``mosaicExtension``.

Mosaics are stored with the ``file://`` backend in a per-test temp directory, and
the STAC API is replaced by a stub, so no test touches the network or AWS.
"""

import gzip
import json
import uuid

import boto3
import morecantile
import numpy as np
import pytest
import rasterio
from cogeo_mosaic.mosaic import MosaicJSON

from filmdrop_titiler.application import stac_query as stac_query_module

MOSAICS = "/mosaicjson/mosaics"
URLS_JSON = "application/vnd.titiler.urls+json"
STAC_QUERY_JSON = "application/vnd.titiler.stac-api-query+json"

# The test image covers exactly this zoom-10 tile, and only its western half has data.
# So the zoom-10 tile is partly masked, and its zoom-11 north-west child is fully valid.
TILE = morecantile.Tile(x=512, y=511, z=10)
FULL_DATA_TILE = morecantile.Tile(x=1024, y=1022, z=11)
MINZOOM, MAXZOOM = 10, 11


@pytest.fixture(scope="module")
def cog(tmp_path_factory) -> str:
    """A 512x512 GeoTIFF over ``TILE``: western half valid, eastern half nodata."""
    bounds = morecantile.tms.get("WebMercatorQuad").xy_bounds(TILE)
    data = np.zeros((1, 512, 512), dtype="uint8")
    data[:, :, :256] = 100

    path = str(tmp_path_factory.mktemp("data") / "cog.tif")
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=512,
        height=512,
        count=1,
        dtype="uint8",
        nodata=0,
        crs="EPSG:3857",
        transform=rasterio.transform.from_bounds(*bounds, 512, 512),
        tiled=True,
    ) as dst:
        dst.write(data)
    return path


@pytest.fixture(autouse=True)
def mosaic_store(monkeypatch, tmp_path):
    """Store mosaics as files in a fresh temp directory for each test."""
    monkeypatch.setenv("TITILER_API_MOSAIC_BACKEND", "file://")
    monkeypatch.setenv("TITILER_API_MOSAIC_HOST", str(tmp_path))


@pytest.fixture
def mosaic_id(app, cog) -> str:
    """Create a mosaic from ``cog`` and return its id."""
    response = app.post(
        MOSAICS,
        json={"urls": [cog], "minzoom": MINZOOM, "maxzoom": MAXZOOM},
        headers={"Content-Type": URLS_JSON},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


@pytest.fixture
def stac_search(monkeypatch, cog):
    """Replace the STAC client with a stub.

    Returns a function that sets which asset the stub's items contain and whether
    the stub declares sort support, and returns the dict the stub's ``search``
    kwargs are recorded in.
    """
    captured: dict = {}

    def install(asset_name: str = "visual", sort_support: bool = True) -> dict:
        bounds = morecantile.tms.get("WebMercatorQuad").bounds(TILE)
        item = {
            "type": "Feature",
            "stac_version": "1.0.0",
            "id": "item-1",
            "bbox": list(bounds),
            "geometry": {
                "type": "Polygon",
                "coordinates": [
                    [
                        [bounds.left, bounds.bottom],
                        [bounds.right, bounds.bottom],
                        [bounds.right, bounds.top],
                        [bounds.left, bounds.top],
                        [bounds.left, bounds.bottom],
                    ]
                ],
            },
            "properties": {"datetime": "2026-01-01T00:00:00Z"},
            "assets": {asset_name: {"href": cog}},
            "links": [],
        }

        class FakeSearch:
            def items_as_dicts(self):
                return iter([item])

        class FakeClient:
            @staticmethod
            def open(url):
                captured["url"] = url
                return FakeClient()

            def conforms_to(self, conformance_class):
                assert conformance_class == stac_query_module.ConformanceClasses.SORT
                return sort_support

            def search(self, **kwargs):
                captured.update(kwargs)
                return FakeSearch()

        monkeypatch.setattr(stac_query_module, "Client", FakeClient)
        return captured

    return install


def stac_query(**overrides) -> dict:
    return {"stac_api_root": "https://stac.example.com", **overrides}


def test_create_from_mosaicjson_round_trips(app, cog):
    mosaicjson = MosaicJSON.from_urls([cog], minzoom=MINZOOM, maxzoom=MAXZOOM)

    created = app.post(MOSAICS, json=mosaicjson.model_dump(mode="json"))

    assert created.status_code == 201, created.text
    entity = created.json()
    links = {link["rel"]: link["href"] for link in entity["links"]}
    assert created.headers["Location"] == links["self"]
    assert set(links) == {"self", "mosaicjson", "tilejson", "tiles", "wmts"}

    fetched = app.get(f"{MOSAICS}/{entity['id']}")
    assert fetched.status_code == 200
    assert fetched.json() == entity

    stored = app.get(links["mosaicjson"]).json()
    assert stored["tiles"] == mosaicjson.tiles
    assert (stored["minzoom"], stored["maxzoom"]) == (MINZOOM, MAXZOOM)


def test_create_snapshot_from_stac_query(app, cog, stac_search):
    # The fake item has only ``data``, so picking the wrong asset fails.
    search_kwargs = stac_search(asset_name="data")
    filters = {
        "collections": ["sentinel-2-l2a"],
        "bbox": [0.0, 0.0, 0.35, 0.35],
        "datetime": "2026-01-01T00:00:00Z/2026-02-01T00:00:00Z",
        "filter": {"op": "<", "args": [{"property": "eo:cloud_cover"}, 10]},
    }

    created = app.post(
        MOSAICS,
        json=stac_query(mode="snapshot", asset_name="data", **filters),
        headers={"Content-Type": STAC_QUERY_JSON},
    )

    assert created.status_code == 201, created.text
    mosaic_id = created.json()["id"]
    mosaicjson = app.get(f"{MOSAICS}/{mosaic_id}/mosaicjson").json()
    assert [cog] in mosaicjson["tiles"].values()
    # The request's filters (the bbox included) must reach the search unchanged.
    assert search_kwargs["url"] == stac_query()["stac_api_root"]
    assert search_kwargs["collections"] == filters["collections"]
    assert list(search_kwargs["bbox"]) == filters["bbox"]
    assert search_kwargs["datetime"] == filters["datetime"]
    assert search_kwargs["filter"] == filters["filter"]
    assert search_kwargs["max_items"] == 1000
    # snapshot bounds come from the results, not the bbox
    tilejson = app.get(f"{MOSAICS}/{mosaic_id}/tilejson.json").json()
    tile_bounds = morecantile.tms.get("WebMercatorQuad").bounds(TILE)
    assert tilejson["bounds"] == pytest.approx(list(tile_bounds))


@pytest.mark.parametrize(
    "requested, expected",
    [(5, 5), (5000, 1000)],
    ids=["below-cap-kept", "above-cap-clamped"],
)
def test_stac_search_caps_max_items(app, stac_search, requested, expected):
    search_kwargs = stac_search()

    response = app.post(
        MOSAICS,
        json=stac_query(max_items=requested),
        headers={"Content-Type": STAC_QUERY_JSON},
    )

    assert response.status_code == 201, response.text
    assert search_kwargs["max_items"] == expected


@pytest.mark.parametrize(
    "overrides, search_result, expected_status, expected_detail",
    [
        (
            {"stac_api_root": ""},
            [],
            400,
            "Error: stac_api_root field must be non-empty.",
        ),
        ({}, [], 500, "Error: STAC API Search returned no results."),
        (
            {},
            RuntimeError("boom"),
            500,
            "Error: STAC Search error: boom",
        ),
        (
            {"asset_name": "data"},
            [{"id": "item-1", "assets": {"visual": {"href": "a.tif"}}}],
            500,
            "Error: Error extracting mosaic data from results: "
            "Asset with name 'data' could not be found.",
        ),
    ],
    ids=["empty-api-root", "no-results", "search-error", "missing-asset"],
)
@pytest.mark.parametrize("mode", ["snapshot", "dynamic"])
def test_create_from_stac_query_errors(
    app, monkeypatch, mode, overrides, search_result, expected_status, expected_detail
):
    """Both modes answer the same query errors the same way."""

    class FakeClient:
        @staticmethod
        def open(url):
            return FakeClient()

        def conforms_to(self, conformance_class):
            return True

        def search(self, **kwargs):
            return self

        def items_as_dicts(self):
            if isinstance(search_result, Exception):
                raise search_result
            return iter(search_result)

    monkeypatch.setattr(stac_query_module, "Client", FakeClient)

    response = app.post(
        MOSAICS,
        json=stac_query(mode=mode, **overrides),
        headers={"Content-Type": STAC_QUERY_JSON},
    )

    assert response.status_code == expected_status
    assert response.json()["detail"] == expected_detail


@pytest.mark.parametrize(
    "body, content_type, expected_status",
    [
        ({"urls": ["a.tif"]}, "application/vnd.unknown+json", 415),
        ({"urls": ["a.tif"] * 1001}, URLS_JSON, 400),
    ],
    ids=["unsupported-content-type", "too-many-urls"],
)
def test_create_rejects_bad_requests(app, body, content_type, expected_status):
    response = app.post(MOSAICS, json=body, headers={"Content-Type": content_type})

    assert response.status_code == expected_status


@pytest.mark.parametrize("suffix", ["", "/mosaicjson", "/tilejson.json", "/query"])
def test_unknown_mosaic_returns_404(app, suffix):
    response = app.get(f"{MOSAICS}/{uuid.uuid4()}{suffix}")

    assert response.status_code == 404


def test_tilejson_overrides(app, mosaic_id):
    response = app.get(
        f"{MOSAICS}/{mosaic_id}/tilejson.json",
        params={"minzoom": 11, "tile_format": "png"},
    )

    assert response.status_code == 200
    tilejson = response.json()
    assert tilejson["minzoom"] == 11
    assert tilejson["maxzoom"] == MAXZOOM
    assert tilejson["center"][2] == 11
    tiles_url = tilejson["tiles"][0]
    assert f"/mosaics/{mosaic_id}/tiles/{{z}}/{{x}}/{{y}}.png?" in tiles_url
    assert "tilesize=512" in tiles_url
    assert "tile_format" not in tiles_url


def test_tile_auto_format_is_jpeg_without_masked_pixels(app, mosaic_id):
    # a tile with masked pixels is png: see the dynamic newest-first test
    response = app.get(tile_path(mosaic_id, FULL_DATA_TILE))

    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "image/jpeg"


def test_wmts_lists_one_matrix_per_mosaic_zoom(app, mosaic_id):
    response = app.get(f"{MOSAICS}/{mosaic_id}/WMTSCapabilities.xml")

    assert response.status_code == 200
    assert response.text.count("<TileMatrix>") == MAXZOOM - MINZOOM + 1
    assert f"/mosaics/{mosaic_id}/tiles/{{TileMatrix}}/" in response.text


def read_gz_json(path) -> dict:
    with gzip.open(path, "rt") as f:
        return json.load(f)


def test_create_dynamic_stores_query_and_empty_mosaic(app, stac_search, tmp_path):
    search_kwargs = stac_search()
    filters = {
        "collections": ["sentinel-2-l2a"],
        "bbox": [0.0, 0.0, 0.35, 0.35],
        "datetime": "2026-01-01T00:00:00Z/..",
        "filter": {"op": "<", "args": [{"property": "eo:cloud_cover"}, 10]},
    }

    created = app.post(
        MOSAICS,
        json=stac_query(mode="dynamic", name="latest", **filters),
        headers={"Content-Type": STAC_QUERY_JSON},
    )

    assert created.status_code == 201, created.text
    assert created.json()["mode"] == "dynamic"
    mosaic_id = created.json()["id"]

    # The probe asks for one item, newest first, with the request's filters.
    assert search_kwargs["sortby"] == "-properties.datetime"
    assert search_kwargs["max_items"] == 1
    assert search_kwargs["filter"] == filters["filter"]

    # Metadata: no tiles; the bbox is only the starting view, so bounds are the
    # world and the center is the bbox's; zooms from the probe item's COG.
    mosaicjson = read_gz_json(tmp_path / f"{mosaic_id}.json.gz")
    assert mosaicjson["tiles"] == {}
    assert mosaicjson["asset_type"] == stac_query_module.STAC_QUERY_ASSET_TYPE
    assert mosaicjson["bounds"] == [-180, -90, 180, 90]
    assert mosaicjson["center"] == [0.175, 0.175, MINZOOM]
    assert (mosaicjson["minzoom"], mosaicjson["maxzoom"]) == (MINZOOM, MAXZOOM)
    assert mosaicjson["layers"] == {"default_assets": ["visual"]}
    assert mosaicjson["name"] == "latest"

    # Query: stored as a JSON string, with the resolved mode.
    record = read_gz_json(tmp_path / f"{mosaic_id}.query.json.gz")
    assert record["format_version"] == 1
    query = json.loads(record["query"])
    assert query["mode"] == "dynamic"
    assert query["datetime"] == filters["datetime"]
    assert query["filter"] == filters["filter"]


@pytest.mark.parametrize(
    "default_mode, requested_mode, expected_mode",
    [
        ("dynamic", None, "dynamic"),
        ("dynamic", "snapshot", "snapshot"),
    ],
    ids=["setting-default", "request-overrides"],
)
def test_stac_query_mode_resolution(
    app, monkeypatch, stac_search, default_mode, requested_mode, expected_mode
):
    monkeypatch.setenv("TITILER_API_STAC_QUERY_DEFAULT_MODE", default_mode)
    stac_search()
    body = stac_query(**({"mode": requested_mode} if requested_mode else {}))

    created = app.post(MOSAICS, json=body, headers={"Content-Type": STAC_QUERY_JSON})

    assert created.status_code == 201, created.text
    assert created.json()["mode"] == expected_mode


def test_create_dynamic_rejects_api_without_sort(app, stac_search):
    stac_search(sort_support=False)

    response = app.post(
        MOSAICS,
        json=stac_query(mode="dynamic"),
        headers={"Content-Type": STAC_QUERY_JSON},
    )

    assert response.status_code == 400
    assert "does not declare sort support" in response.json()["detail"]


def test_dynamic_marker_cannot_be_posted(app):
    mosaicjson = {
        "mosaicjson": "0.0.3",
        "tiles": {},
        "asset_type": stac_query_module.STAC_QUERY_ASSET_TYPE,
    }

    response = app.post(MOSAICS, json=mosaicjson)

    assert response.status_code == 400


def test_create_dynamic_on_dynamodb(app, monkeypatch, stac_search, dynamodb_table):
    monkeypatch.setenv("TITILER_API_MOSAIC_BACKEND", "dynamodb://")
    monkeypatch.setenv("TITILER_API_MOSAIC_HOST", dynamodb_table)
    stac_search()
    filters = {
        "collections": ["sentinel-2-l2a"],
        "datetime": "2026-01-01T00:00:00Z/..",
        "filter": {"op": "<", "args": [{"property": "eo:cloud_cover"}, 10.5]},
    }

    created = app.post(
        MOSAICS,
        json=stac_query(mode="dynamic", **filters),
        headers={"Content-Type": STAC_QUERY_JSON},
    )

    assert created.status_code == 201, created.text
    mosaic_id = created.json()["id"]
    region, table = dynamodb_table.split("/")
    records = (
        boto3.resource("dynamodb", region_name=region).Table(table).scan()["Items"]
    )
    assert sorted(r["quadkey"] for r in records if r["mosaicId"] == mosaic_id) == [
        "-1",
        "query",
    ]

    assert app.get(f"{MOSAICS}/{mosaic_id}").status_code == 200
    mosaicjson = app.get(f"{MOSAICS}/{mosaic_id}/mosaicjson")
    assert mosaicjson.status_code == 404
    # found as a dynamic mosaic, not an unknown id
    assert f"/mosaics/{mosaic_id}/query" in mosaicjson.json()["detail"]
    # /query returns the stored query; the numeric filter survives DynamoDB
    response = app.get(f"{MOSAICS}/{mosaic_id}/query")
    assert response.status_code == 200, response.text
    query = response.json()
    assert query["mode"] == "dynamic"
    assert query["stac_api_root"] == stac_query()["stac_api_root"]
    for key, value in filters.items():
        assert query[key] == value


def create_dynamic(app, **overrides) -> str:
    created = app.post(
        MOSAICS,
        json=stac_query(mode="dynamic", **overrides),
        headers={"Content-Type": STAC_QUERY_JSON},
    )
    assert created.status_code == 201, created.text
    return created.json()["id"]


def square(minx: float, miny: float, maxx: float, maxy: float) -> dict:
    """A GeoJSON Polygon for an axis-aligned box."""
    ring = [[minx, miny], [maxx, miny], [maxx, maxy], [minx, maxy], [minx, miny]]
    return {"type": "Polygon", "coordinates": [ring]}


def tile_path(mosaic_id: str, tile: morecantile.Tile) -> str:
    return f"{MOSAICS}/{mosaic_id}/tiles/{tile.z}/{tile.x}/{tile.y}"


def test_dynamic_tile_searches_the_tile_newest_first(app, stac_search):
    search_kwargs = stac_search()
    filters = {"collections": ["sentinel-2-l2a"], "datetime": "2026-01-01T00:00:00Z/.."}
    # a bbox is only the starting view: the whole tile is searched
    mosaic_id = create_dynamic(app, bbox=[0.1, 0.1, 1.0, 1.0], **filters)
    search_kwargs.clear()

    response = app.get(tile_path(mosaic_id, TILE))

    assert response.status_code == 200, response.text
    # Same pixels as a stored mosaic of the same COG: west half valid -> png
    assert response.headers["content-type"] == "image/png"
    tile_bounds = morecantile.tms.get("WebMercatorQuad").bounds(TILE)
    assert search_kwargs["bbox"] == pytest.approx(tuple(tile_bounds))
    assert search_kwargs["sortby"] == "-properties.datetime"
    assert search_kwargs["max_items"] == 20
    assert "intersects" not in search_kwargs
    # each tile replays the query's filters
    assert search_kwargs["collections"] == filters["collections"]
    assert search_kwargs["datetime"] == filters["datetime"]


def test_dynamic_tile_outside_intersects_area_skips_search(app, stac_search):
    search_kwargs = stac_search()
    mosaic_id = create_dynamic(app, intersects=square(0.0, 0.0, 0.35, 0.35))
    search_kwargs.clear()

    far_tile = morecantile.Tile(x=0, y=0, z=10)
    response = app.get(tile_path(mosaic_id, far_tile))

    assert response.status_code == 204
    assert response.headers["cache-control"] == "public, max-age=300"
    assert search_kwargs == {}


def test_dynamic_tile_max_items_setting(app, monkeypatch, stac_search):
    monkeypatch.setenv("TITILER_API_STAC_QUERY_TILE_MAX_ITEMS", "7")
    search_kwargs = stac_search()
    mosaic_id = create_dynamic(app)

    assert app.get(tile_path(mosaic_id, TILE)).status_code == 200
    assert search_kwargs["max_items"] == 7


def test_dynamic_tile_search_error(app, monkeypatch, stac_search):
    stac_search()
    mosaic_id = create_dynamic(app)

    class FailingClient:
        @staticmethod
        def open(url):
            return FailingClient()

        def search(self, **kwargs):
            raise RuntimeError("boom")

    monkeypatch.setattr(stac_query_module, "Client", FailingClient)

    response = app.get(tile_path(mosaic_id, TILE))

    assert response.status_code == 500
    assert response.json()["detail"] == "Error: STAC Search error: boom"


def link_rels(entity: dict) -> set[str]:
    return {link["rel"] for link in entity["links"]}


def test_dynamic_entity_has_mode_and_query_link_but_no_mosaicjson(app, stac_search):
    stac_search()
    created = app.post(
        MOSAICS,
        json=stac_query(mode="dynamic"),
        headers={"Content-Type": STAC_QUERY_JSON},
    ).json()
    fetched = app.get(f"{MOSAICS}/{created['id']}").json()

    for entity in (created, fetched):
        assert entity["mode"] == "dynamic"
        assert "query" in link_rels(entity)
        assert "mosaicjson" not in link_rels(entity)
        query_link = next(lnk for lnk in entity["links"] if lnk["rel"] == "query")
        assert query_link["href"].endswith(f"/mosaics/{created['id']}/query")


def test_snapshot_entity_has_no_query_link(app, stac_search):
    stac_search()
    created = app.post(
        MOSAICS,
        json=stac_query(mode="snapshot"),
        headers={"Content-Type": STAC_QUERY_JSON},
    ).json()
    # GET can't tell a snapshot from a URL mosaic, so it reports no mode
    fetched = app.get(f"{MOSAICS}/{created['id']}").json()

    assert "mode" not in fetched
    for entity in (created, fetched):
        assert "query" not in link_rels(entity)
        assert "mosaicjson" in link_rels(entity)


def test_query_route_404s_for_a_stored_mosaic(app, mosaic_id):
    assert app.get(f"{MOSAICS}/{mosaic_id}/query").status_code == 404


def test_query_route_500s_on_unreadable_stored_query(app, stac_search, tmp_path):
    stac_search()
    mosaic_id = create_dynamic(app)
    with gzip.open(tmp_path / f"{mosaic_id}.query.json.gz", "wt") as f:
        json.dump({"format_version": 99, "query": "{}"}, f)

    response = app.get(f"{MOSAICS}/{mosaic_id}/query")

    assert response.status_code == 500
    assert "format_version" in response.json()["detail"]


def test_dynamic_tilejson_bounds_and_center_with_intersects(app, stac_search):
    # with a bbox, bounds are the world: see the dynamic creation test above
    stac_search()
    mosaic_id = create_dynamic(app, intersects=square(0.1, 0.1, 0.3, 0.3))

    tilejson = app.get(f"{MOSAICS}/{mosaic_id}/tilejson.json").json()

    assert tilejson["bounds"] == [0.1, 0.1, 0.3, 0.3]
    assert tilejson["center"][:2] == pytest.approx([0.2, 0.2])
    assert (tilejson["minzoom"], tilejson["maxzoom"]) == (MINZOOM, MAXZOOM)
    assert f"/mosaics/{mosaic_id}/tiles/" in tilejson["tiles"][0]


def test_dynamic_tile_cache_header_setting(app, monkeypatch, stac_search):
    monkeypatch.setenv("TITILER_API_STAC_QUERY_TILE_CACHECONTROL", "no-store")
    stac_search()
    mosaic_id = create_dynamic(app)

    rendered = app.get(tile_path(mosaic_id, TILE))
    # searched, but the item doesn't reach this tile: an empty 204
    empty = app.get(tile_path(mosaic_id, morecantile.Tile(x=0, y=0, z=10)))

    assert rendered.status_code == 200
    assert empty.status_code == 204
    for response in (rendered, empty):
        assert response.headers["cache-control"] == "no-store"


def test_stored_mosaic_tiles_keep_default_cache_header_and_render_below_minzoom(
    app, mosaic_id
):
    below_minzoom = morecantile.tms.get("WebMercatorQuad").parent(TILE)[0]

    response = app.get(tile_path(mosaic_id, TILE))
    below = app.get(tile_path(mosaic_id, below_minzoom))

    assert response.status_code == 200
    # TITILER_API_CACHECONTROL from conftest's set_env
    assert response.headers["cache-control"] == "private, max-age=3600"
    # unlike dynamic mosaics, stored mosaics still render below minzoom
    assert below.status_code == 200, below.text


@pytest.fixture
def count_tile_searches(monkeypatch) -> list:
    from filmdrop_titiler.application import stac_query_backend

    calls: list = []
    original = stac_query_backend.search_tile_items

    def counting(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(stac_query_backend, "search_tile_items", counting)
    return calls


def test_dynamic_tile_below_minzoom_is_empty_without_search(
    app, stac_search, count_tile_searches
):
    stac_search()
    mosaic_id = create_dynamic(app, intersects=square(0.0, 0.0, 0.35, 0.35))

    below_minzoom = morecantile.tms.get("WebMercatorQuad").parent(TILE)[0]
    response = app.get(tile_path(mosaic_id, below_minzoom))

    assert below_minzoom.z == MINZOOM - 1
    assert response.status_code == 204
    assert response.headers["cache-control"] == "public, max-age=300"
    assert count_tile_searches == []


def test_empty_tile_is_not_compressed(app, stac_search):
    stac_search()
    mosaic_id = create_dynamic(app)
    below_minzoom = morecantile.tms.get("WebMercatorQuad").parent(TILE)[0]

    response = app.get(
        tile_path(mosaic_id, below_minzoom), headers={"Accept-Encoding": "gzip"}
    )

    # a 204 must have no body; uvicorn (h11) drops the connection if it has one
    assert response.status_code == 204
    assert "content-encoding" not in response.headers
    assert response.headers.get("content-length", "0") == "0"


def test_dynamic_tile_above_maxzoom_still_renders(
    app, stac_search, count_tile_searches
):
    stac_search()
    mosaic_id = create_dynamic(app)

    above_maxzoom = morecantile.tms.get("WebMercatorQuad").children(FULL_DATA_TILE)[0]
    response = app.get(tile_path(mosaic_id, above_maxzoom))

    assert above_maxzoom.z == MAXZOOM + 1
    assert response.status_code == 200, response.text
    assert len(count_tile_searches) == 1
