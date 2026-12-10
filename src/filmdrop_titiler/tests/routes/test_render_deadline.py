"""A tile render stops opening assets once its request has timed out.

``asyncio.wait_for`` stops waiting at the timeout, but the render keeps running on
its worker thread. Without a deadline it reads every remaining asset, holding the
thread (uvicorn) or holding back the Lambda response (Mangum waits for the default
executor's threads).
"""

import time

import morecantile
import numpy as np
import pytest
import rasterio
from rio_tiler.io import Reader

from filmdrop_titiler.application.render_deadline import (
    RenderDeadlineExceeded,
    deadline_from_now,
    reader_with_deadline,
)

MOSAICS = "/mosaicjson/mosaics"
TILE = morecantile.Tile(x=512, y=511, z=10)
ASSETS = 6


class Recorder:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs


def test_reader_opens_before_deadline():
    reader = reader_with_deadline(Recorder, deadline_from_now(60))

    opened = reader("asset", tms="tms")

    assert isinstance(opened, Recorder)
    assert (opened.args, opened.kwargs) == (("asset",), {"tms": "tms"})


def test_reader_refuses_after_deadline(monkeypatch):
    opened = []
    monkeypatch.setattr(Recorder, "__init__", lambda self, *a, **kw: opened.append(a))
    reader = reader_with_deadline(Recorder, time.monotonic() - 1)

    with pytest.raises(RenderDeadlineExceeded):
        reader("asset")
    assert opened == []


@pytest.fixture
def sparse_cogs(tmp_path) -> list[str]:
    """COGs covering TILE with one valid pixel each, so the tile never fills."""
    bounds = morecantile.tms.get("WebMercatorQuad").xy_bounds(TILE)
    paths = []
    for i in range(ASSETS):
        path = str(tmp_path / f"cog{i}.tif")
        data = np.zeros((1, 256, 256), dtype="uint8")
        data[0, i, i] = 100
        with rasterio.open(
            path,
            "w",
            driver="GTiff",
            width=256,
            height=256,
            count=1,
            dtype="uint8",
            nodata=0,
            crs="EPSG:3857",
            transform=rasterio.transform.from_bounds(*bounds, 256, 256),
        ) as dst:
            dst.write(data)
        paths.append(path)
    return paths


@pytest.fixture
def mosaic_store(monkeypatch, tmp_path):
    monkeypatch.setenv("TITILER_API_MOSAIC_BACKEND", "file://")
    monkeypatch.setenv("TITILER_API_MOSAIC_HOST", str(tmp_path))


def test_render_past_its_deadline_opens_no_asset_and_times_out(
    app, monkeypatch, mosaic_store, sparse_cogs
):
    created = app.post(
        MOSAICS,
        json={"urls": sparse_cogs, "minzoom": TILE.z, "maxzoom": TILE.z},
        headers={"Content-Type": "application/vnd.titiler.urls+json"},
    )
    assert created.status_code == 201, created.text

    from filmdrop_titiler.application import extensions

    # The render sees its deadline as passed while wait_for is still waiting:
    # the same check a render that outlives its request hits partway through.
    monkeypatch.setattr(extensions, "deadline_from_now", lambda _: time.monotonic())
    opened: list[str] = []
    original_open = Reader.__attrs_post_init__

    def recording_open(self) -> None:
        opened.append(self.input)
        original_open(self)

    monkeypatch.setattr(Reader, "__attrs_post_init__", recording_open)

    response = app.get(
        f"{MOSAICS}/{created.json()['id']}/tiles/{TILE.z}/{TILE.x}/{TILE.y}"
    )

    assert response.status_code == 500
    assert response.json()["detail"] == "Error: timeout executing rendering tile."
    assert opened == []
