"""Tests of the config overlays of the smoke and integration tests."""

from pathlib import Path

import pytest
import yaml

from pro_wes.config_models import CustomConfig

TESTS = Path(__file__).parent
OVERLAYS = sorted(
    path.relative_to(TESTS)
    for directory in ("smoke", "integration")
    for path in (TESTS / directory).rglob("config.yaml")
)


def test_overlays_found() -> None:
    """The smoke test and each integration test have an overlay."""
    assert Path("smoke/config.yaml") in OVERLAYS
    assert Path("integration/conquest/config.yaml") in OVERLAYS


@pytest.mark.parametrize("path", OVERLAYS, ids=str)
def test_overlay_custom_config_valid(path: Path) -> None:
    """The app config of each overlay is valid, so that the app starts.

    Their tests run in CI only (Docker Compose, kind), where an invalid
    config shows as an unhealthy container; e.g., backend entries without
    `auth` need the identity provider of proWES's client (#182).

    Args:
        path: Path of the overlay, relative to `tests/`.
    """
    overlay = yaml.safe_load((TESTS / path).read_text())
    CustomConfig.model_validate(overlay.get("custom", {}))
