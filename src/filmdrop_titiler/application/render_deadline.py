"""Stop a tile render that outlives its request.

A route waits for its render with ``asyncio.wait_for``. On timeout it stops waiting
and answers, but the render keeps running on its worker thread, which Python
cannot stop from outside. Under uvicorn that thread is lost to other requests until
the render ends. On Lambda, Mangum's ``asyncio.run`` waits for the default
executor's threads before the handler returns, so the response is held back
until then.

So the render checks a deadline itself: the mosaic's reader checks it before
opening each mosaic asset. Once the deadline has passed it raises
``RenderDeadlineExceeded``, which rio-tiler's ``mosaic_reader`` doesn't ignore,
so the render ends after the batch of assets already being read. For
multi-asset mosaics a mosaic asset is a STAC Item: the check runs once per
Item, and an Item already started still reads all its requested assets.
"""

import time
from typing import TypeVar

T = TypeVar("T", bound=type)


class RenderDeadlineExceeded(Exception):
    """The request this render serves has timed out."""


def deadline_from_now(timeout: float) -> float:
    """A deadline ``timeout`` seconds from now, on the ``time.monotonic`` clock."""
    return time.monotonic() + timeout


def reader_with_deadline(reader: T, deadline: float) -> T:
    """``reader`` with a check, before each instance is made, that ``deadline`` hasn't passed.

    ``deadline`` is a ``time.monotonic()`` value. The subclass is made per render
    because rio-tiler creates readers on its own threads, where a context variable
    set by the render would not be visible.
    """

    class DeadlineReader(reader):  # type: ignore[valid-type,misc]
        def __init__(self, *args, **kwargs):
            if time.monotonic() >= deadline:
                raise RenderDeadlineExceeded(
                    "tile request timed out; not reading more assets"
                )
            super().__init__(*args, **kwargs)

    DeadlineReader.__name__ = DeadlineReader.__qualname__ = (
        f"DeadlineReader[{reader.__name__}]"
    )
    return DeadlineReader  # type: ignore[return-value]
