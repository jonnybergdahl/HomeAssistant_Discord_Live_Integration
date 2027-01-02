"""Tests for the Discord Live calendar."""

from __future__ import annotations

from collections.abc import Generator
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.components.calendar.const import DATA_COMPONENT
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from dataclasses import replace

from custom_components.discord_live.api import (
    STATUS_ACTIVE,
    STATUS_SCHEDULED,
    DiscordConnectionError,
    DiscordEvent,
)
from custom_components.discord_live.calendar import DiscordLiveCalendar
from custom_components.discord_live.const import (
    CONF_BOT_TOKEN,
    CONF_GUILD_IDS,
    DOMAIN,
    LIVE_END_STEP,
    TRIGGER_LEAD_TIME,
)
from custom_components.discord_live.recurrence import FREQUENCY_WEEKLY, RecurrenceRule

from pytest_homeassistant_custom_component.common import MockConfigEntry

from .conftest import GUILD_ID, OTHER_GUILD_ID, make_event, setup_integration

CALENDAR = "calendar.discord_live_test_group"


async def _get_events(hass: HomeAssistant, start, end) -> list[dict]:
    result = await hass.services.async_call(
        "calendar",
        "get_events",
        {"entity_id": CALENDAR, "start_date_time": start, "end_date_time": end},
        blocking=True,
        return_response=True,
    )
    return result[CALENDAR]["events"]


async def test_calendar_state_and_events(
    hass: HomeAssistant, mock_config_entry, mock_client, mock_events
) -> None:
    """Scheduled events are listed with the server name in the summary."""
    await setup_integration(hass, mock_config_entry)

    state = hass.states.get(CALENDAR)
    assert state.name == "Test Group Events"
    assert state.attributes["message"] == "Test Server - Morning Event"

    now = dt_util.utcnow()
    events = await _get_events(hass, now, now + timedelta(days=1))
    assert [e["summary"] for e in events] == [
        "Test Server - Morning Event",
        "Test Server - Evening Event",
    ]
    assert events[0]["description"] == mock_events[0].url


async def test_calendar_uses_scheduled_end_and_description(
    hass: HomeAssistant, mock_config_entry, mock_client
) -> None:
    """Discord's end time and description are carried over."""
    start = dt_util.utcnow() + timedelta(hours=1)
    event = make_event(scheduled_start=start, scheduled_end=start + timedelta(minutes=45))
    event.description = "Bring snacks"
    event.location = "https://example.com/stream"
    mock_client.events.return_value = [event]
    await setup_integration(hass, mock_config_entry)

    events = await _get_events(hass, start - timedelta(hours=1), start + timedelta(hours=3))
    assert len(events) == 1
    assert dt_util.parse_datetime(events[0]["end"]) == start + timedelta(minutes=45)
    assert events[0]["description"] == f"Bring snacks\n\n{event.url}"
    assert events[0]["location"] == "https://example.com/stream"


async def test_live_event_stays_open(
    hass: HomeAssistant, mock_config_entry, mock_client
) -> None:
    """A live event past its planned end is kept open."""
    start = dt_util.utcnow() - timedelta(hours=3)
    mock_client.events.return_value = [make_event(scheduled_start=start, live=True)]
    await setup_integration(hass, mock_config_entry)

    now = dt_util.utcnow()
    events = await _get_events(hass, now - timedelta(hours=4), now + timedelta(hours=1))
    assert len(events) == 1
    assert dt_util.parse_datetime(events[0]["end"]) >= now + timedelta(minutes=29)
    assert hass.states.get(CALENDAR).state == "on"


async def test_ended_event_is_trimmed(
    hass: HomeAssistant, mock_config_entry, mock_client, freezer: FrozenDateTimeFactory
) -> None:
    """An event that ended early keeps its observed end on the calendar."""
    start = dt_util.utcnow()
    mock_client.events.return_value = [make_event(scheduled_start=start, live=True)]
    await setup_integration(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data.coordinator

    freezer.move_to(start + timedelta(minutes=30))
    mock_client.events.return_value = []
    await coordinator.async_refresh()

    events = await _get_events(hass, start - timedelta(hours=1), start + timedelta(hours=3))
    assert len(events) == 1
    # Slightly later than observed, so the end trigger can still fire.
    assert (
        dt_util.parse_datetime(events[0]["end"])
        == start + timedelta(minutes=30) + TRIGGER_LEAD_TIME
    )


async def test_recurring_event_occurrences(
    hass: HomeAssistant, mock_config_entry, mock_client
) -> None:
    """Future occurrences of a recurring event are expanded from its rule."""
    start = dt_util.utcnow().replace(microsecond=0) + timedelta(hours=1)
    rule = RecurrenceRule(
        start=start, frequency=FREQUENCY_WEEKLY, by_weekday=(start.weekday(),)
    )
    event = replace(
        make_event(scheduled_start=start, scheduled_end=start + timedelta(minutes=90)),
        recurrence=rule,
    )
    mock_client.events.return_value = [event]
    await setup_integration(hass, mock_config_entry)

    events = await _get_events(hass, start - timedelta(hours=1), start + timedelta(days=22))
    starts = [dt_util.parse_datetime(e["start"]) for e in events]
    assert starts == [start + timedelta(weeks=w) for w in range(4)]
    for e in events:
        duration = dt_util.parse_datetime(e["end"]) - dt_util.parse_datetime(e["start"])
        assert duration == timedelta(minutes=90)

    # The upcoming sensor lists repeats up to 30 days ahead.
    state = hass.states.get("sensor.discord_live_test_group_upcoming")
    assert state.state == "5"
    for i in range(5):
        assert dt_util.parse_datetime(state.attributes[f"event_{i}_start"]) == start + timedelta(weeks=i)
        assert state.attributes[f"event_{i}_duration"] == 90


NOW = datetime(2027, 1, 2, 12, tzinfo=dt_util.UTC)
MINUTE = timedelta(minutes=1)
CALENDAR_MODULE = "custom_components.discord_live.calendar"


@pytest.fixture
def report() -> Generator[MagicMock]:
    """Mock the report to Home Assistant."""
    with patch.object(DiscordLiveCalendar, "async_update_event_listeners") as mock_fn:
        yield mock_fn


@pytest.fixture(autouse=True)
def triggers_follow_changes() -> Generator[None]:
    """Behave as on Home Assistant 2027.1 or later."""
    with patch(f"{CALENDAR_MODULE}.TRIGGERS_FOLLOW_CHANGES", True):
        yield


@pytest.fixture
def event(freezer: FrozenDateTimeFactory, mock_client) -> DiscordEvent:
    """Return the only event, which is planned from 12:20 to 13:20."""
    freezer.move_to(NOW)
    event = make_event(
        scheduled_start=NOW + 20 * MINUTE, scheduled_end=NOW + 80 * MINUTE
    )
    mock_client.events.return_value = [event]
    return event


async def _poll(hass: HomeAssistant, entry, freezer, minutes: int = 1) -> None:
    """Let the given number of minutes pass, with one poll in each."""
    for _ in range(minutes):
        freezer.tick(MINUTE)
        await entry.runtime_data.coordinator.async_refresh()
        await hass.async_block_till_done()


async def _times(hass: HomeAssistant, days: int = 1) -> list[tuple[datetime, datetime]]:
    """Return the start and end of every calendar event."""
    now = dt_util.utcnow()
    return [
        (dt_util.parse_datetime(e["start"]), dt_util.parse_datetime(e["end"]))
        for e in await _get_events(
            hass, now - timedelta(days=1), now + timedelta(days=days)
        )
    ]


async def test_reports_only_changes(
    hass: HomeAssistant, mock_config_entry, mock_client, freezer, event, report
) -> None:
    """Home Assistant is told when the events change, but not on every poll."""
    await setup_integration(hass, mock_config_entry)
    await _poll(hass, mock_config_entry, freezer, 5)
    # The number of interested members isn't shown on the calendar.
    mock_client.events.return_value = [replace(event, user_count=99)]
    await _poll(hass, mock_config_entry, freezer)
    report.assert_not_called()

    moved = replace(
        event,
        scheduled_start=event.scheduled_start + timedelta(hours=1),
        scheduled_end=event.scheduled_end + timedelta(hours=1),
    )
    mock_client.events.return_value = [moved]
    await _poll(hass, mock_config_entry, freezer, 5)
    report.assert_called_once_with()
    assert await _times(hass) == [(moved.scheduled_start, moved.scheduled_end)]

    mock_client.events.return_value = []
    await _poll(hass, mock_config_entry, freezer, 5)
    assert report.call_count == 2
    assert await _times(hass) == []


async def test_live_end_moves_in_steps(
    hass: HomeAssistant, mock_config_entry, mock_client, freezer, event, report
) -> None:
    """The end of a long event stays ahead without changing on every poll."""
    await setup_integration(hass, mock_config_entry)
    await _poll(hass, mock_config_entry, freezer, 20)
    mock_client.events.return_value = [replace(event, status=STATUS_ACTIVE)]
    await _poll(hass, mock_config_entry, freezer)
    assert await _times(hass) == [(event.scheduled_start, event.scheduled_end)]
    report.assert_not_called()

    ends = {event.scheduled_end}
    for _ in range(180):
        await _poll(hass, mock_config_entry, freezer)
        [(start, end)] = await _times(hass)
        assert start == event.scheduled_start
        assert end >= dt_util.utcnow() + LIVE_END_STEP
        assert hass.states.get(CALENDAR).state == "on"
        ends.add(end)
    assert report.call_count == len(ends) - 1 == 6


async def test_end_is_ahead_when_noticed_and_then_fixed(
    hass: HomeAssistant, mock_config_entry, mock_client, freezer, event, report
) -> None:
    """An end is set just ahead of now, and doesn't move on later polls."""
    await setup_integration(hass, mock_config_entry)
    await _poll(hass, mock_config_entry, freezer, 20)
    mock_client.events.return_value = [replace(event, status=STATUS_ACTIVE)]
    await _poll(hass, mock_config_entry, freezer, 10)

    mock_client.events.return_value = []
    await _poll(hass, mock_config_entry, freezer)
    report.assert_called_once_with()
    end = dt_util.utcnow() + TRIGGER_LEAD_TIME
    assert await _times(hass) == [(event.scheduled_start, end)]
    assert hass.states.get(CALENDAR).state == "on"

    await _poll(hass, mock_config_entry, freezer, 3)
    report.assert_called_once_with()
    assert await _times(hass) == [(event.scheduled_start, end)]
    assert hass.states.get(CALENDAR).state == "off"


async def test_early_start_is_ahead_when_noticed(
    hass: HomeAssistant, mock_config_entry, mock_client, freezer, event, report
) -> None:
    """An event that is started early starts when that was noticed."""
    await setup_integration(hass, mock_config_entry)
    mock_client.events.return_value = [replace(event, status=STATUS_ACTIVE)]
    await _poll(hass, mock_config_entry, freezer)
    start = dt_util.utcnow() + TRIGGER_LEAD_TIME
    assert await _times(hass) == [(start, event.scheduled_end)]

    await _poll(hass, mock_config_entry, freezer, 25)
    assert await _times(hass) == [(start, event.scheduled_end)]
    report.assert_called_once_with()


async def test_event_over_before_its_planned_start(
    hass: HomeAssistant, mock_config_entry, mock_client, freezer, event
) -> None:
    """An event can both start and end before its planned start."""
    await setup_integration(hass, mock_config_entry)
    mock_client.events.return_value = [replace(event, status=STATUS_ACTIVE)]
    await _poll(hass, mock_config_entry, freezer)
    start = dt_util.utcnow() + TRIGGER_LEAD_TIME
    await _poll(hass, mock_config_entry, freezer, 5)

    mock_client.events.return_value = []
    await _poll(hass, mock_config_entry, freezer)
    end = dt_util.utcnow() + TRIGGER_LEAD_TIME
    await _poll(hass, mock_config_entry, freezer)
    assert await _times(hass) == [(start, end)]
    assert hass.states.get(CALENDAR).state == "off"
    assert hass.states.get("sensor.discord_live_test_group_upcoming").state == "0"


async def test_early_start_before_2027_1(
    hass: HomeAssistant, mock_config_entry, mock_client, freezer, event
) -> None:
    """Triggers would miss a start that is moved, so the planned one is kept."""
    await setup_integration(hass, mock_config_entry)
    with patch(f"{CALENDAR_MODULE}.TRIGGERS_FOLLOW_CHANGES", False):
        mock_client.events.return_value = [replace(event, status=STATUS_ACTIVE)]
        await _poll(hass, mock_config_entry, freezer, 5)
        assert await _times(hass) == [(event.scheduled_start, event.scheduled_end)]

        # Over before its planned start, so nothing is left to come.
        mock_client.events.return_value = []
        await _poll(hass, mock_config_entry, freezer)
        end = dt_util.utcnow() + TRIGGER_LEAD_TIME
        assert await _times(hass) == [(end, end)]
        await _poll(hass, mock_config_entry, freezer)
        assert hass.states.get(CALENDAR).state == "off"


async def test_stopped_before_its_planned_start_but_still_scheduled(
    hass: HomeAssistant, mock_config_entry, mock_client, freezer, event
) -> None:
    """As long as Discord returns the planned occurrence, it is still to come."""
    await setup_integration(hass, mock_config_entry)
    mock_client.events.return_value = [replace(event, status=STATUS_ACTIVE)]
    await _poll(hass, mock_config_entry, freezer)
    start = dt_util.utcnow() + TRIGGER_LEAD_TIME
    mock_client.events.return_value = [event]
    await _poll(hass, mock_config_entry, freezer)
    assert await _times(hass) == [
        (start, dt_util.utcnow() + TRIGGER_LEAD_TIME),
        (event.scheduled_start, event.scheduled_end),
    ]


async def test_new_event_that_has_started(
    hass: HomeAssistant, mock_config_entry, mock_client, freezer, event
) -> None:
    """An event that was created and started between two polls starts now."""
    mock_client.events.return_value = []
    await setup_integration(hass, mock_config_entry)
    mock_client.events.return_value = [replace(event, status=STATUS_ACTIVE)]
    await _poll(hass, mock_config_entry, freezer)
    assert (await _times(hass))[0][0] == dt_util.utcnow() + TRIGGER_LEAD_TIME


async def test_start_rescheduled_to_right_now(
    hass: HomeAssistant, mock_config_entry, mock_client, freezer, event
) -> None:
    """A new start that is too soon for the trigger is moved ahead a little."""
    await setup_integration(hass, mock_config_entry)
    mock_client.events.return_value = [
        replace(event, scheduled_start=NOW + MINUTE + timedelta(seconds=1))
    ]
    await _poll(hass, mock_config_entry, freezer)
    assert (await _times(hass))[0][0] == dt_util.utcnow() + TRIGGER_LEAD_TIME


async def test_event_live_before_setup_is_not_a_new_start(
    hass: HomeAssistant, mock_config_entry, mock_client, freezer, event
) -> None:
    """A restart during an event doesn't give it a start in the future."""
    started = replace(
        event, scheduled_start=NOW - timedelta(hours=3), status=STATUS_ACTIVE
    )
    early = replace(event, id=1002, status=STATUS_ACTIVE)
    mock_client.events.return_value = [started, early]
    await setup_integration(hass, mock_config_entry)
    starts = [start for start, _ in await _times(hass)]
    assert starts == [started.scheduled_start, NOW]

    await _poll(hass, mock_config_entry, freezer, 2)
    assert [start for start, _ in await _times(hass)] == starts


async def test_event_goes_live_after_its_planned_end(
    hass: HomeAssistant, mock_config_entry, mock_client, freezer, event
) -> None:
    """The planned start and end have both passed, so the event starts again."""
    await setup_integration(hass, mock_config_entry)
    await _poll(hass, mock_config_entry, freezer, 90)
    mock_client.events.return_value = [replace(event, status=STATUS_ACTIVE)]
    await _poll(hass, mock_config_entry, freezer)
    [(start, end)] = await _times(hass)
    assert start == dt_util.utcnow() + TRIGGER_LEAD_TIME
    assert end >= dt_util.utcnow() + LIVE_END_STEP


async def test_cancelled_after_its_planned_start(
    hass: HomeAssistant, mock_config_entry, mock_client, freezer, event, report
) -> None:
    """An event whose start has passed gets an end, even if it was never live."""
    await setup_integration(hass, mock_config_entry)
    await _poll(hass, mock_config_entry, freezer, 30)
    mock_client.events.return_value = []
    await _poll(hass, mock_config_entry, freezer)
    report.assert_called_once_with()
    end = dt_util.utcnow() + TRIGGER_LEAD_TIME
    assert await _times(hass) == [(event.scheduled_start, end)]

    # A refresh before the end has passed doesn't remove the event.
    freezer.tick(timedelta(seconds=5))
    await mock_config_entry.runtime_data.coordinator.async_refresh()
    assert await _times(hass) == [(event.scheduled_start, end)]

    await _poll(hass, mock_config_entry, freezer)
    assert await _times(hass) == []


async def test_postponed_after_its_planned_start(
    hass: HomeAssistant, mock_config_entry, mock_client, freezer, event
) -> None:
    """The start that has passed gets an end, and the new one is separate."""
    await setup_integration(hass, mock_config_entry)
    await _poll(hass, mock_config_entry, freezer, 30)
    later = replace(
        event,
        scheduled_start=NOW + 120 * MINUTE,
        scheduled_end=NOW + 180 * MINUTE,
    )
    mock_client.events.return_value = [later]
    await _poll(hass, mock_config_entry, freezer)
    assert await _times(hass) == [
        (event.scheduled_start, dt_util.utcnow() + TRIGGER_LEAD_TIME),
        (later.scheduled_start, later.scheduled_end),
    ]


@pytest.mark.parametrize("polls_until_moved_on", [0, 3])
async def test_recurring_event_moves_on(
    hass: HomeAssistant,
    mock_config_entry,
    mock_client,
    freezer,
    event,
    polls_until_moved_on: int,
) -> None:
    """The occurrence that ended and the later ones don't affect each other."""
    event = replace(
        event,
        recurrence=RecurrenceRule(
            start=event.scheduled_start,
            frequency=FREQUENCY_WEEKLY,
            by_weekday=(event.scheduled_start.weekday(),),
        ),
    )
    later = [
        (event.scheduled_start + week, event.scheduled_end + week)
        for week in (timedelta(weeks=1), timedelta(weeks=2))
    ]
    mock_client.events.return_value = [event]
    await setup_integration(hass, mock_config_entry)

    # Started early and running long
    mock_client.events.return_value = [replace(event, status=STATUS_ACTIVE)]
    await _poll(hass, mock_config_entry, freezer)
    start = dt_util.utcnow() + TRIGGER_LEAD_TIME
    await _poll(hass, mock_config_entry, freezer, 120)
    times = await _times(hass, days=15)
    assert times[0][0] == start
    assert times[1:] == later

    # Discord may return the occurrence that ended for a while
    mock_client.events.return_value = [replace(event, status=STATUS_SCHEDULED)]
    await _poll(hass, mock_config_entry, freezer, polls_until_moved_on)
    mock_client.events.return_value = [
        replace(event, scheduled_start=later[0][0], scheduled_end=later[0][1])
    ]
    end = NOW + 122 * MINUTE + TRIGGER_LEAD_TIME
    await _poll(hass, mock_config_entry, freezer)
    assert await _times(hass, days=15) == [(start, end), *later]


async def test_later_occurrences_keep_the_planned_duration(
    hass: HomeAssistant, mock_config_entry, mock_client, freezer, event
) -> None:
    """The observed end of an occurrence doesn't shorten the later ones."""
    event = replace(
        event,
        recurrence=RecurrenceRule(
            start=event.scheduled_start,
            frequency=FREQUENCY_WEEKLY,
            by_weekday=(event.scheduled_start.weekday(),),
        ),
    )
    mock_client.events.return_value = [replace(event, status=STATUS_ACTIVE)]
    await setup_integration(hass, mock_config_entry)
    await _poll(hass, mock_config_entry, freezer, 30)
    mock_client.events.return_value = [event]
    await _poll(hass, mock_config_entry, freezer)
    times = await _times(hass, days=8)
    assert len(times) == 2
    assert times[1][1] - times[1][0] == timedelta(hours=1)


async def test_live_event_stays_open_during_an_outage(
    hass: HomeAssistant, mock_config_entry, mock_client, freezer, event
) -> None:
    """Discord being out of reach doesn't end an event."""
    mock_client.events.return_value = [replace(event, status=STATUS_ACTIVE)]
    await setup_integration(hass, mock_config_entry)
    mock_client.events.side_effect = DiscordConnectionError("down")
    # Calendar triggers read the entity directly, also while it is unavailable.
    entity = hass.data[DATA_COMPONENT].get_entity(CALENDAR)
    for _ in range(200):
        await _poll(hass, mock_config_entry, freezer)
        now = dt_util.utcnow()
        [calendar_event] = await entity.async_get_events(hass, now, now + MINUTE)
        assert calendar_event.start == NOW
        assert calendar_event.end >= now + LIVE_END_STEP
    assert hass.states.get(CALENDAR).state == "unavailable"

    # It ended in the meantime, which is noticed now.
    mock_client.events.side_effect = None
    mock_client.events.return_value = []
    await _poll(hass, mock_config_entry, freezer)
    assert await _times(hass) == [(NOW, dt_util.utcnow() + TRIGGER_LEAD_TIME)]


async def test_guild_that_cannot_be_fetched(
    hass: HomeAssistant, mock_client, freezer, event, report
) -> None:
    """Nothing is reported for it, and what it has afterwards may be old."""
    old = replace(event, scheduled_start=NOW - timedelta(hours=1), status=STATUS_ACTIVE)
    failing = True

    async def events(guild_id: int) -> list[DiscordEvent]:
        if guild_id == OTHER_GUILD_ID:
            return []
        if failing:
            raise DiscordConnectionError("down")
        return [old]

    mock_client.events.side_effect = events
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="test_group",
        title="Test Group",
        data={
            CONF_BOT_TOKEN: "test-token",
            CONF_GUILD_IDS: [str(GUILD_ID), str(OTHER_GUILD_ID)],
        },
    )
    await setup_integration(hass, entry)
    await _poll(hass, entry, freezer, 3)
    report.assert_not_called()

    failing = False
    await _poll(hass, entry, freezer)
    report.assert_called_once_with()
    before = await _times(hass)
    assert before[0][0] == old.scheduled_start

    failing = True
    await _poll(hass, entry, freezer, 5)
    report.assert_called_once_with()
    assert await _times(hass) == before
