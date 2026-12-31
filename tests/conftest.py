import pytest


def pytest_addoption(parser):
    parser.addoption(
        "--allow-writes",
        action="store_true",
        help="Allow selected hardware tests to modify routes, POIs and assisted GPS data.",
    )


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    """Apply write permission after pytest's normal marker and keyword filters."""
    if config.getoption("--allow-writes"):
        return

    selected, deselected = [], []
    for item in items:
        if "allow_writes" in getattr(item, "fixturenames", ()):
            deselected.append(item)
        else:
            selected.append(item)
    if deselected:
        items[:] = selected
        config.hook.pytest_deselected(items=deselected)


@pytest.fixture(scope="session")
def allow_writes(pytestconfig):
    """Keep a final permission check before opening a watch connection."""
    if not pytestconfig.getoption("--allow-writes"):
        pytest.skip("Hardware writes require --allow-writes")
