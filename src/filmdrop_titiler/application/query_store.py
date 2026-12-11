"""The stored STAC query of a dynamic mosaic, kept next to its metadata record.

DynamoDB: one record under the mosaic's id with sort key ``query``.
File backend: a ``<id>.query.json.gz`` file next to ``<id>.json.gz``.

The query is stored as a JSON string, never a native DynamoDB map: DynamoDB returns
every number as ``Decimal``, which breaks JSON serialization when the query is sent
to a STAC API.
"""

import gzip
import json
import re
from threading import Lock
from typing import Any

from cachetools import TTLCache, cached
from cogeo_mosaic.backends import DynamoDBBackend
from cogeo_mosaic.backends.file import FileBackend
from cogeo_mosaic.cache import cache_config
from cogeo_mosaic.errors import MosaicError, MosaicNotFoundError

from .models.mosaic import StacApiQueryRequestBody

# DynamoDB sort key of the query record; quadkeys are digits, metadata is "-1"
QUERY_QUADKEY = "query"
QUERY_FORMAT_VERSION = 1


def _file_query_path(backend: FileBackend) -> str:
    return re.sub(r"\.json(\.gz)?$", "", backend.input) + ".query.json.gz"


def _unsupported(backend: Any) -> MosaicError:
    return MosaicError(
        f"Dynamic STAC queries are not supported by the {backend._backend_name} backend"
    )


def write_query(backend: Any, query: StacApiQueryRequestBody) -> None:
    """Store the query. Call before writing the metadata record, which makes the id exist."""
    query_json = query.model_dump_json(exclude_none=True)
    if isinstance(backend, DynamoDBBackend):
        backend.table.put_item(
            Item={
                "mosaicId": backend.mosaic_name,
                "quadkey": QUERY_QUADKEY,
                "format_version": QUERY_FORMAT_VERSION,
                "query": query_json,
            }
        )
    elif isinstance(backend, FileBackend):
        record = {"format_version": QUERY_FORMAT_VERSION, "query": query_json}
        with gzip.open(_file_query_path(backend), "wt") as f:
            json.dump(record, f)
    else:
        raise _unsupported(backend)


# Queries never change after creation, so a cached read never goes stale
@cached(
    TTLCache(maxsize=max(cache_config.maxsize, 1), ttl=cache_config.ttl),
    key=lambda backend: backend.input,
    lock=Lock(),
)
def read_query(backend: Any) -> StacApiQueryRequestBody:
    """Read the stored query; raises MosaicNotFoundError when there is none."""
    if isinstance(backend, DynamoDBBackend):
        record = backend.table.get_item(
            Key={"mosaicId": backend.mosaic_name, "quadkey": QUERY_QUADKEY}
        ).get("Item")
    elif isinstance(backend, FileBackend):
        try:
            with gzip.open(_file_query_path(backend), "rt") as f:
                record = json.load(f)
        except FileNotFoundError:
            record = None
    else:
        raise _unsupported(backend)

    if not record:
        raise MosaicNotFoundError(f"No stored STAC query for {backend.input}")
    if int(record["format_version"]) != QUERY_FORMAT_VERSION:
        raise MosaicError(
            f"Unsupported stored query format_version {record['format_version']}"
        )
    return StacApiQueryRequestBody.model_validate_json(record["query"])
