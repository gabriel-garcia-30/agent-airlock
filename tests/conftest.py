import pytest

from airlock import orchestrator, seed


@pytest.fixture(autouse=True)
def fresh_db():
    seed.build()
    orchestrator.init_meta()
    yield
