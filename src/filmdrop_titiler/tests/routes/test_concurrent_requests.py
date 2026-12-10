"""Overlapping requests must not break each other's GDAL environment.

rasterio keeps one GDAL environment per thread. Every async request runs on the
event-loop thread, so a ``with rasterio.Env()`` held across an ``await`` is shared
by overlapping requests: the first to leave removes it, and the next one to leave
fails with ``EnvError: No GDAL environment exists``.
"""

import asyncio

import httpx
import morecantile
import numpy as np
import pytest
import rasterio

MOSAICS = "/mosaicjson/mosaics"
TILE = morecantile.Tile(x=512, y=511, z=10)
OVERLAPPING_REQUESTS = 8


@pytest.fixture
def cog(tmp_path) -> str:
    bounds = morecantile.tms.get("WebMercatorQuad").xy_bounds(TILE)
    path = str(tmp_path / "cog.tif")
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
        dst.write(np.full((1, 256, 256), 100, dtype="uint8"))
    return path


@pytest.fixture
def asgi_app(monkeypatch, tmp_path, set_env):
    monkeypatch.setenv("TITILER_API_MOSAIC_BACKEND", "file://")
    monkeypatch.setenv("TITILER_API_MOSAIC_HOST", str(tmp_path))
    from filmdrop_titiler.application.main import app

    return app


@pytest.mark.asyncio
async def test_overlapping_requests_all_succeed(asgi_app, cog):
    transport = httpx.ASGITransport(app=asgi_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        created = await c.post(
            MOSAICS,
            json={"urls": [cog], "minzoom": TILE.z, "maxzoom": TILE.z + 1},
            headers={"Content-Type": "application/vnd.titiler.urls+json"},
        )
        assert created.status_code == 201, created.text
        mosaic = f"{MOSAICS}/{created.json()['id']}"
        tile = f"{mosaic}/tiles/{TILE.z}/{TILE.x}/{TILE.y}.png"

        responses = await asyncio.gather(
            *(c.get(tile) for _ in range(OVERLAPPING_REQUESTS)),
            *(c.get(f"{mosaic}/tilejson.json") for _ in range(2)),
            *(c.get(mosaic) for _ in range(2)),
            *(c.get(f"{mosaic}/mosaicjson") for _ in range(2)),
            *(
                c.post(
                    MOSAICS,
                    json={"urls": [cog], "minzoom": TILE.z, "maxzoom": TILE.z},
                    headers={"Content-Type": "application/vnd.titiler.urls+json"},
                )
                for _ in range(2)
            ),
        )

    failures = [(r.request.url.path, r.status_code, r.text[:80]) for r in responses]
    failures = [f for f in failures if f[1] >= 400]
    assert failures == []
