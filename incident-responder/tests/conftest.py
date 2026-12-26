import pytest

from fakes import fixture, live_source


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def failed_run_json():
    return fixture("run.json")


@pytest.fixture
def source():
    return live_source()
