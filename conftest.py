import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.web import create_app  # noqa: E402
from app.db import get_db  # noqa: E402


@pytest.fixture()
def app(tmp_path):
    app = create_app({"TESTING": True, "DATABASE": str(tmp_path / "test.db")})
    yield app


@pytest.fixture()
def conn(app):
    with app.app_context():
        yield get_db()


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def sample_dir():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "samples")
