import os

import pytest


def pytest_collection_modifyitems(config, items):
    if os.environ.get("LOGR_LIVE") == "1":
        return
    skip = pytest.mark.skip(reason="live source checks hit real websites; run with LOGR_LIVE=1")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip)
