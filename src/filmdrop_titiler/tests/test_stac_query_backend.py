"""Unit tests for per-tile searches of dynamic mosaics."""

import pytest
from cogeo_mosaic.mosaic import MosaicJSON
from shapely.geometry import box, shape

from filmdrop_titiler.application import stac_query_backend
from filmdrop_titiler.application.models.mosaic import StacApiQueryRequestBody
from filmdrop_titiler.application.stac_query import tile_search_area
from filmdrop_titiler.application.stac_query_backend import StacQueryBackend

TILE_BBOX = (0.0, 0.0, 1.0, 1.0)


def query(**fields) -> StacApiQueryRequestBody:
    return StacApiQueryRequestBody.model_validate(
        {"stac_api_root": "https://stac.example.com", **fields}
    )


@pytest.mark.parametrize(
    "fields",
    [{}, {"bbox": [2.0, 2.0, 3.0, 3.0]}],
    ids=["no-spatial-filter", "bbox-is-only-a-view"],
)
def test_tile_search_area_is_the_tile_without_intersects(fields):
    assert tile_search_area(query(**fields), TILE_BBOX) == {"bbox": TILE_BBOX}


def test_tile_search_area_clips_intersects():
    polygon = box(0.5, -1.0, 3.0, 0.5)
    area = tile_search_area(query(intersects=polygon.__geo_interface__), TILE_BBOX)

    assert area is not None and set(area) == {"intersects"}
    assert shape(area["intersects"]).equals(box(0.5, 0.0, 1.0, 0.5))


def test_tile_search_area_keeps_point_intersects():
    point = {"type": "Point", "coordinates": [0.25, 0.25]}

    area = tile_search_area(query(intersects=point), TILE_BBOX)

    assert area == {"intersects": {"type": "Point", "coordinates": (0.25, 0.25)}}


def test_tile_search_area_intersects_outside():
    polygon = box(2.0, 2.0, 3.0, 3.0).__geo_interface__

    assert tile_search_area(query(intersects=polygon), TILE_BBOX) is None


FEATURES = [
    {"id": "new", "collection": "c", "assets": {"visual": {"href": "new.tif"}}},
    {"id": "no-visual", "collection": "c", "assets": {"red": {"href": "red.tif"}}},
    {"id": "old", "collection": "c", "assets": {"visual": {"href": "old.tif"}}},
]


@pytest.fixture
def searched(monkeypatch) -> list:
    calls: list = []

    def fake_search(req, bbox, max_items):
        calls.append((bbox, max_items))
        return FEATURES

    monkeypatch.setattr(stac_query_backend, "search_tile_items", fake_search)
    return calls


def backend(**query_fields) -> StacQueryBackend:
    return StacQueryBackend(
        "test",
        mosaic_def=MosaicJSON.model_validate(
            {"mosaicjson": "0.0.3", "tiles": {}, "minzoom": 0, "maxzoom": 10}
        ),
        query=query(**query_fields),
        max_items=7,
    )


def test_single_asset_returns_hrefs_newest_first_skipping_missing(searched):
    assert backend().assets_for_tile(0, 0, 1) == ["new.tif", "old.tif"]
    bbox, max_items = searched[0]
    assert bbox == pytest.approx((-180.0, 0.0, 0.0, 85.0511287798066))
    assert max_items == 7
