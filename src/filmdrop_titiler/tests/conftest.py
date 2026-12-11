"""``pytest`` configuration."""

import os
from collections.abc import Iterator

import boto3
import pytest
from moto import mock_aws
from starlette.testclient import TestClient

DATA_DIR = os.path.join(os.path.dirname(__file__), "fixtures")


@pytest.fixture
def set_env(monkeypatch):
    """Set Env variables."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "jqt")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "rde")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", "/tmp/noconfigheere")
    monkeypatch.setenv("TITILER_API_CACHECONTROL", "private, max-age=3600")


@pytest.fixture(autouse=True)
def app(set_env) -> TestClient:
    """Create App."""
    from filmdrop_titiler.application.main import app

    return TestClient(app)


# Region set by ``set_env``; table name matches localstack/init/01-resources.sh
DYNAMODB_REGION = "us-west-2"
MOSAICS_TABLE = "mosaics"


@pytest.fixture
def dynamodb_table(set_env) -> Iterator[str]:
    """An in-memory (moto) mosaics table; returns its ``<region>/<table>`` host.

    Same schema as localstack/init/01-resources.sh, which matches cogeo's
    DynamoDBBackend.
    """
    with mock_aws():
        boto3.client("dynamodb", region_name=DYNAMODB_REGION).create_table(
            TableName=MOSAICS_TABLE,
            AttributeDefinitions=[
                {"AttributeName": "mosaicId", "AttributeType": "S"},
                {"AttributeName": "quadkey", "AttributeType": "S"},
            ],
            KeySchema=[
                {"AttributeName": "mosaicId", "KeyType": "HASH"},
                {"AttributeName": "quadkey", "KeyType": "RANGE"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        yield f"{DYNAMODB_REGION}/{MOSAICS_TABLE}"
