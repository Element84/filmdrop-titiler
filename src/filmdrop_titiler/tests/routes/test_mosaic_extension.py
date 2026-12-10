"""Tests for the custom ``/mosaicjson/mosaics`` routes added by ``mosaicExtension``.

Mosaics are stored with the ``file://`` backend in a per-test temp directory, and
the STAC API is replaced by a stub, so no test touches the network or AWS.
"""

import uuid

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

    Returns a function that sets which asset the stub's items contain and returns
    the dict the stub's ``search`` kwargs are recorded in.
    """
    captured: dict = {}

    def install(asset_name: str = "visual") -> dict:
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


def test_create_from_urls_sets_metadata(app, cog):
    created = app.post(
        MOSAICS,
        json={"urls": [cog], "name": "my mosaic"},
        headers={"Content-Type": URLS_JSON},
    )
    assert created.status_code == 201, created.text

    mosaicjson = app.get(f"{MOSAICS}/{created.json()['id']}/mosaicjson").json()

    assert mosaicjson["name"] == "my mosaic"
    assert mosaicjson["version"] == "0.0.1"
    assert [cog] in mosaicjson["tiles"].values()


@pytest.mark.parametrize(
    "requested_asset, item_asset",
    [(None, "visual"), ("data", "data")],
    ids=["default-visual-asset", "asset-name-override"],
)
def test_create_from_stac_query(app, cog, stac_search, requested_asset, item_asset):
    # Each fake item has only ``item_asset``, so picking the wrong asset fails.
    search_kwargs = stac_search(asset_name=item_asset)
    filters = {
        "collections": ["sentinel-2-l2a"],
        "bbox": [0.0, 0.0, 0.35, 0.35],
        "datetime": "2026-01-01T00:00:00Z/2026-02-01T00:00:00Z",
        "filter": {"op": "<", "args": [{"property": "eo:cloud_cover"}, 10]},
    }

    created = app.post(
        MOSAICS,
        json=stac_query(asset_name=requested_asset, **filters),
        headers={"Content-Type": STAC_QUERY_JSON},
    )

    assert created.status_code == 201, created.text
    mosaicjson = app.get(f"{MOSAICS}/{created.json()['id']}/mosaicjson").json()
    assert [cog] in mosaicjson["tiles"].values()
    # The request's filters must reach the STAC search unchanged.
    assert search_kwargs["url"] == stac_query()["stac_api_root"]
    assert search_kwargs["collections"] == filters["collections"]
    assert list(search_kwargs["bbox"]) == filters["bbox"]
    assert search_kwargs["datetime"] == filters["datetime"]
    assert search_kwargs["filter"] == filters["filter"]
    assert search_kwargs["max_items"] == 1000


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
def test_create_from_stac_query_errors(
    app, monkeypatch, overrides, search_result, expected_status, expected_detail
):
    class FakeClient:
        @staticmethod
        def open(url):
            return FakeClient()

        def search(self, **kwargs):
            return self

        def items_as_dicts(self):
            if isinstance(search_result, Exception):
                raise search_result
            return iter(search_result)

    monkeypatch.setattr(stac_query_module, "Client", FakeClient)

    response = app.post(
        MOSAICS,
        json=stac_query(**overrides),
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


@pytest.mark.parametrize("suffix", ["", "/mosaicjson", "/tilejson.json"])
def test_unknown_mosaic_returns_404(app, suffix):
    response = app.get(f"{MOSAICS}/{uuid.uuid4()}{suffix}")

    assert response.status_code == 404


@pytest.mark.parametrize(
    "query, expected_minzoom, expected_tile_path",
    [
        ({}, MINZOOM, "/tiles/{z}/{x}/{y}?"),
        ({"minzoom": 11}, 11, "/tiles/{z}/{x}/{y}?"),
        ({"tile_format": "png"}, MINZOOM, "/tiles/{z}/{x}/{y}.png?"),
    ],
    ids=["mosaic-defaults", "minzoom-override", "tile-format"],
)
def test_tilejson(app, mosaic_id, query, expected_minzoom, expected_tile_path):
    response = app.get(f"{MOSAICS}/{mosaic_id}/tilejson.json", params=query)

    assert response.status_code == 200
    tilejson = response.json()
    assert tilejson["minzoom"] == expected_minzoom
    assert tilejson["maxzoom"] == MAXZOOM
    assert tilejson["center"][2] == expected_minzoom
    tiles_url = tilejson["tiles"][0]
    assert f"/mosaics/{mosaic_id}{expected_tile_path}" in tiles_url
    assert "tilesize=512" in tiles_url
    assert "tile_format" not in tiles_url


@pytest.mark.parametrize(
    "tile, expected_media_type",
    [(FULL_DATA_TILE, "image/jpeg"), (TILE, "image/png")],
    ids=["no-masked-pixels-jpeg", "some-masked-pixels-png"],
)
def test_tile_auto_format(app, mosaic_id, tile, expected_media_type):
    response = app.get(f"{MOSAICS}/{mosaic_id}/tiles/{tile.z}/{tile.x}/{tile.y}")

    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == expected_media_type


def test_wmts_lists_one_matrix_per_mosaic_zoom(app, mosaic_id):
    response = app.get(f"{MOSAICS}/{mosaic_id}/WMTSCapabilities.xml")

    assert response.status_code == 200
    assert response.text.count("<TileMatrix>") == MAXZOOM - MINZOOM + 1
    assert f"/mosaics/{mosaic_id}/tiles/{{TileMatrix}}/" in response.text
