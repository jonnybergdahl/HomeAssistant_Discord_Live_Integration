"""Constants for the Discord Live integration."""

from datetime import timedelta

DOMAIN = "discord_live"

CONF_GROUP_NAME = "group_name"
CONF_BOT_TOKEN = "bot_token"
CONF_GUILD_IDS = "guild_ids"

DEFAULT_UPDATE_INTERVAL = timedelta(minutes=1)
GUILD_INFO_INTERVAL = timedelta(minutes=30)
DEFAULT_EVENT_DURATION_HOURS = 2
# How long an ended event stays on the calendar after Discord stops returning it
ENDED_EVENT_RETENTION = timedelta(hours=24)
# How far ahead the upcoming sensor lists repeats of recurring events
UPCOMING_RECURRENCE_HORIZON = timedelta(days=30)
# While an event is live, the end of its calendar event moves in steps of this
# size and stays at least one step ahead. Calendar triggers look 15 minutes
# ahead, so the end trigger can't fire while the event is still live.
LIVE_END_STEP = timedelta(minutes=30)
# Calendar triggers fetch changed events about a second after they are reported,
# and ignore times that have passed by then. A start or end that is noticed
# afterwards is set this far ahead.
TRIGGER_LEAD_TIME = timedelta(seconds=10)
