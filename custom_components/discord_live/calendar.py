"""Calendar platform for the Discord Live integration."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util, slugify

from .const import LIVE_END_STEP, TRIGGER_LEAD_TIME
from .coordinator import DiscordLiveCoordinator
from .entity import group_device_info

if TYPE_CHECKING:
    from .api import DiscordEvent

    from . import DiscordLiveConfigEntry

# Calendar triggers fetch the events again when a change is reported. Earlier
# versions only read them every 15 minutes, and never fire for a start that is
# moved to right now.
TRIGGERS_FOLLOW_CHANGES = (MAJOR_VERSION, MINOR_VERSION) >= (2027, 1)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DiscordLiveConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up one calendar entity per server group."""
    async_add_entities([DiscordLiveCalendar(entry)])


class DiscordLiveCalendar(
    CoordinatorEntity[DiscordLiveCoordinator], CalendarEntity
):
    """Calendar entity listing scheduled events for a single group."""

    # Friendly names are prefixed with the group (device) name.
    _attr_has_entity_name = True
    _attr_translation_key = "events"

    def __init__(
        self,
        entry: DiscordLiveConfigEntry,
    ) -> None:
        """Initialize the calendar entity."""
        super().__init__(entry.runtime_data.coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_calendar"
        self._attr_device_info = group_device_info(entry)
        object_id = f"discord_live_{slugify(entry.title)}"
        self._attr_suggested_object_id = object_id
        self.entity_id = f"calendar.{object_id}"
        # Rebuilt on every coordinator update, from the previous ones:
        # event ID -> calendar event of what Discord returns
        self._current: dict[int, CalendarEvent] = {}
        # (event ID, when it was noticed) -> calendar event that is over
        self._finished: dict[tuple[int, datetime], CalendarEvent] = {}
        # IDs of the events in _current that are live
        self._live: set[int] = set()
        # Guilds whose events have been fetched before. An event that is new in
        # one of them was just created. In any other guild it may be old.
        self._known_guilds: set[int] = set()

    async def async_added_to_hass(self) -> None:
        """Build the calendar events from the data the coordinator already has."""
        self._update_events()
        await super().async_added_to_hass()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Update the calendar events, and report them if they changed."""
        changed = self._update_events()
        super()._handle_coordinator_update()
        if changed:
            self.async_update_event_listeners()

    def _update_events(self) -> bool:
        """Rebuild the calendar events, return True if they changed."""
        now = dt_util.utcnow()
        coordinator = self.coordinator
        # What is left here in the end is no longer returned by Discord.
        previous = self._open_events(now)
        current: dict[int, CalendarEvent] = {}
        finished: dict[tuple[int, datetime], CalendarEvent] = {}

        for ended in coordinator.data.ended:
            key = (ended.event.id, ended.ended_at)
            if key in self._finished:
                finished[key] = self._finished[key]
            elif before := previous.pop(ended.event.id, None):
                finished[key] = self._finish(before, now)

        for event in coordinator.data.events:
            if not event.live and coordinator.observed_end_time(event):
                # Ended, but Discord hasn't moved on to the next occurrence yet.
                continue
            before = previous.get(event.id)
            if (
                before
                and before.start <= now < event.scheduled_start
                and not event.live
            ):
                # Postponed, or moved on to the next occurrence, after the start
                # had passed without it going live. That one is finished below.
                before = None
            else:
                previous.pop(event.id, None)
                if before and before.end <= now and event.live:
                    # Went live after its planned end, so it starts again.
                    before = None
            start = self._event_start(event, before, now)
            end = max(start, coordinator.planned_end_time(event))
            if event.live:
                end = self._live_end(end, now)
            current[event.id] = self._to_calendar_event(event, start, end)

        # An event that started without going live and is gone, such as one that
        # was cancelled, also gets an end. Keep it until that has passed.
        for event_id, before in previous.items():
            if before.start <= now < before.end:
                finished[event_id, now] = self._finish(before, now)
        for key, calendar_event in self._finished.items():
            if calendar_event.end > now:
                finished.setdefault(key, calendar_event)

        changed = current != self._current or finished != self._finished
        self._current = current
        self._finished = finished
        self._live = {e.id for e in coordinator.data.events if e.live}
        self._known_guilds |= set(coordinator.guild_ids) - coordinator.failed_guilds
        self._known_guilds -= coordinator.unavailable_guilds
        return changed

    def _event_start(
        self, event: DiscordEvent, before: CalendarEvent | None, now: datetime
    ) -> datetime:
        """Return the start of an event's calendar event.

        Triggers never fire for a time that has already passed. When an event
        turns out to have started before its calendar event did, the calendar
        event starts slightly in the future instead. Discord doesn't say when an
        event started, so it keeps that start.
        """
        start = event.scheduled_start
        if event.live and TRIGGERS_FOLLOW_CHANGES:
            start = min(start, now)
        if before is None:
            if event.guild_id not in self._known_guilds:
                return start
            return max(start, now + TRIGGER_LEAD_TIME)
        if before.start <= now:
            return before.start
        return max(start, min(before.start, now + TRIGGER_LEAD_TIME))

    @staticmethod
    def _live_end(end: datetime, now: datetime) -> datetime:
        """Return the end of a live event, at least one whole step ahead.

        Moving it in steps keeps it from changing on every update.
        """
        while end < now + LIVE_END_STEP:
            end += LIVE_END_STEP
        return end

    @staticmethod
    def _finish(calendar_event: CalendarEvent, now: datetime) -> CalendarEvent:
        """Return the calendar event of an event that turns out to be over.

        It ends slightly in the future, so the end trigger can still fire.
        """
        end = min(calendar_event.end, now + TRIGGER_LEAD_TIME)
        return replace(calendar_event, start=min(calendar_event.start, end), end=end)

    def _open_events(self, now: datetime) -> dict[int, CalendarEvent]:
        """Return the calendar events that aren't over, by event ID.

        Live events are kept open here too, since there are no updates while
        Discord can't be reached.
        """
        return {
            event_id: replace(event, end=self._live_end(event.end, now))
            if event_id in self._live
            else event
            for event_id, event in self._current.items()
        }

    def _to_calendar_event(
        self, event: DiscordEvent, start: datetime, end: datetime
    ) -> CalendarEvent:
        """Convert a DiscordEvent to a CalendarEvent."""
        description = (
            f"{event.description}\n\n{event.url}" if event.description else event.url
        )
        return CalendarEvent(
            start=start,
            end=end,
            summary=f"{self.coordinator.guild_name(event.guild_id)} - {event.name}",
            description=description,
            location=event.location,
            # Recurring events share an ID, so include the occurrence start.
            uid=f"{event.id}_{int(event.scheduled_start.timestamp())}",
        )

    @property
    def event(self) -> CalendarEvent | None:
        """Return the next upcoming event in this group."""
        now = dt_util.utcnow()
        events = [*self._finished.values(), *self._open_events(now).values()]
        return min(
            (event for event in events if event.end > now),
            key=lambda event: event.start,
            default=None,
        )

    async def async_get_events(
        self,
        hass: HomeAssistant,
        start_date: datetime,
        end_date: datetime,
    ) -> list[CalendarEvent]:
        """Return calendar events within a datetime range."""
        events = [
            *self._finished.values(),
            *self._open_events(dt_util.utcnow()).values(),
        ]
        for event in self.coordinator.data.events:
            events.extend(
                self._to_calendar_event(
                    occurrence,
                    occurrence.scheduled_start,
                    self.coordinator.planned_end_time(occurrence),
                )
                for occurrence in self.coordinator.future_occurrences(event, end_date)
            )
        return sorted(
            (e for e in events if e.start < end_date and e.end > start_date),
            key=lambda e: e.start,
        )
