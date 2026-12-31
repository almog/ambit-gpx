import pytest


def pytest_addoption(parser):
    parser.addoption(
        "--allow-writes",
        action="store_true",
        help="Allow selected hardware tests to modify routes and POIs on the watch.",
    )


@pytest.fixture(scope="session")
def allow_writes(pytestconfig):
    """Check permission before the function-scoped watch connection opens."""
    if not pytestconfig.getoption("--allow-writes"):
        pytest.skip("Hardware writes require --allow-writes")
