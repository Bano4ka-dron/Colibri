import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Значения по умолчанию до импорта приложения (чтобы Settings не закешировал другое).
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_SECURITY_TOKEN", "testing")
os.environ.setdefault("AWS_SESSION_TOKEN", "testing")
os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("DYNAMODB_ENDPOINT_URL", "")
os.environ.setdefault("PRODUCTS_TABLE", "colibri_products")
os.environ.setdefault("SHIFTS_TABLE", "colibri_shifts")


@pytest.fixture
def aws_env(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SECURITY_TOKEN", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("DYNAMODB_ENDPOINT_URL", "")
    monkeypatch.setenv("PRODUCTS_TABLE", "colibri_products")
    monkeypatch.setenv("SHIFTS_TABLE", "colibri_shifts")
    monkeypatch.setenv("MAX_PHOTOS_PER_PRODUCT", "10")
    monkeypatch.setenv("MAX_PHOTO_SIZE_MB", "10")

    from app.config import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def uploads_root(tmp_path, monkeypatch):
    """Изолированный UPLOADS_ROOT для каждого теста (tmp_path / uploads)."""

    root = tmp_path / "uploads"
    root.mkdir()
    monkeypatch.setenv("UPLOADS_ROOT", str(root))

    from app.config import get_settings

    get_settings.cache_clear()
    yield root
    get_settings.cache_clear()


@pytest.fixture
def dynamodb(aws_env, uploads_root):
    with mock_aws():
        from scripts.create_tables import create_tables

        create_tables()
        yield


@pytest.fixture
def client(dynamodb):
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client
