import pytest
from fastapi.testclient import TestClient

from .fake_services import FakeServices


@pytest.fixture
def fake(tmp_path):
    return FakeServices(tmp_path / 'workflow.sqlite3')


@pytest.fixture
def client(fake):
    with TestClient(fake.app()) as client:
        yield client
