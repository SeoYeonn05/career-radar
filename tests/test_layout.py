import importlib

import pytest


@pytest.mark.parametrize(
    "name",
    [
        "career_radar",
        "career_radar.analyzers",
        "career_radar.collectors",
        "career_radar.database",
        "career_radar.notifiers",
    ],
)
def test_packages_importable(name: str) -> None:
    assert importlib.import_module(name) is not None
