"""Tests for the translations."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from homeassistant.core import HomeAssistant

from custom_components.discord_live.const import DOMAIN

from .conftest import setup_integration

COMPONENT = Path(__file__).parent.parent / "custom_components" / DOMAIN
TRANSLATIONS = sorted((COMPONENT / "translations").glob("*.json"))


def _keys(data: dict, prefix: str = "") -> set[str]:
    """Return the dotted path of every text."""
    keys: set[str] = set()
    for key, value in data.items():
        path = f"{prefix}{key}"
        keys |= _keys(value, f"{path}.") if isinstance(value, dict) else {path}
    return keys


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_english_matches_strings() -> None:
    """The English translation is the same as strings.json."""
    assert _load(COMPONENT / "translations" / "en.json") == _load(
        COMPONENT / "strings.json"
    )


@pytest.mark.parametrize("path", TRANSLATIONS, ids=lambda p: p.stem)
def test_every_text_is_translated(path: Path) -> None:
    """Every language has the same texts as strings.json."""
    assert _keys(_load(path)) == _keys(_load(COMPONENT / "strings.json"))


@pytest.mark.parametrize(
    ("language", "calendar", "upcoming"),
    [("en", "Events", "Upcoming"), ("sv", "Evenemang", "Kommande")],
)
async def test_entity_names(
    hass: HomeAssistant, mock_config_entry, mock_client, language, calendar, upcoming
) -> None:
    """Entity names follow the language, while entity IDs stay the same."""
    hass.config.language = language
    await setup_integration(hass, mock_config_entry)

    names = {s.entity_id: s.name for s in hass.states.async_all()}
    assert names == {
        "binary_sensor.discord_live_test_group_any_live": "Test Group Live",
        "binary_sensor.discord_live_test_server": "Test Group Test Server",
        "calendar.discord_live_test_group": f"Test Group {calendar}",
        "sensor.discord_live_test_group_upcoming": f"Test Group {upcoming}",
    }
