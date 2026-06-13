"""Alarm management tool.

Unlike the other (read-only) tools in this integration, this tool performs
actions: it creates, edits, deletes, and lists wall-clock alarms by calling
the companion `voice_satellite` integration's alarm services. The alarm
engine, scheduling, ringing UI, and persistence all live there; this tool is
the LLM-facing front door.

The target satellite is resolved from the request's device context
(llm_context.device_id), falling back to an optional configured default
entity for requests that have no device (e.g. a text assistant).
"""

import logging

import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import llm

from .base_tool import BaseTool
from .const import CONF_ALARM_SATELLITE_ENTITY

_LOGGER = logging.getLogger(__name__)

VS_DOMAIN = "voice_satellite"

_DAY_MAP = {
    "mon": 0, "monday": 0,
    "tue": 1, "tues": 1, "tuesday": 1,
    "wed": 2, "weds": 2, "wednesday": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3,
    "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
}


def _parse_repeat(value):
    """Convert an LLM-friendly repeat spec into the backend format.

    Returns 'none', 'daily', or a sorted list of ISO weekday ints (Mon=0).
    """
    if not value:
        return "none"
    v = str(value).strip().lower()
    if v in ("none", "once", "one-time", "one time", ""):
        return "none"
    if v in ("daily", "everyday", "every day"):
        return "daily"
    if v == "weekdays":
        return [0, 1, 2, 3, 4]
    if v in ("weekend", "weekends"):
        return [5, 6]
    days: list[int] = []
    for part in v.replace(" ", "").split(","):
        if not part:
            continue
        if part in _DAY_MAP:
            days.append(_DAY_MAP[part])
        elif part.isdigit() and 0 <= int(part) <= 6:
            days.append(int(part))
    return sorted(set(days)) if days else "none"


class AlarmTool(BaseTool):
    """Create, edit, delete, and list alarms on a Voice Satellite."""

    source = "alarm"
    name = "manage_alarms"
    description = (
        "Create, edit, delete, or list wall-clock alarms on the user's voice "
        "satellite. Alarms ring on the device with snooze and dismiss, and can "
        "be one-time or recurring (daily / specific weekdays)."
    )

    parameters = vol.Schema(
        {
            vol.Required(
                "operation",
                description="'create', 'update', 'delete', or 'list'.",
            ): vol.In(["create", "update", "delete", "list"]),
            vol.Optional(
                "times",
                description=(
                    "For 'create': one or more 24-hour 'HH:MM' times. Expand "
                    "intervals like 'every 15 min from 8 to 11am' into this list."
                ),
            ): [str],
            vol.Optional(
                "time",
                description="A single 24-hour 'HH:MM' time (create or update).",
            ): str,
            vol.Optional(
                "label",
                description="Name for the alarm, e.g. 'Wake up'.",
            ): str,
            vol.Optional(
                "date",
                description="One-time alarm date 'YYYY-MM-DD' (omit for recurring).",
            ): str,
            vol.Optional(
                "repeat",
                description=(
                    "'none', 'daily', 'weekdays', 'weekends', or a comma list of "
                    "day names like 'mon,wed,fri'."
                ),
            ): str,
            vol.Optional(
                "enabled",
                description="Whether the alarm is armed. Defaults to true.",
            ): bool,
            vol.Optional(
                "alarm_id",
                description="ID of the alarm to update or delete (from 'list').",
            ): str,
        }
    )

    def _resolve_entity(self, llm_context: llm.LLMContext) -> str | None:
        """Resolve the target satellite entity_id.

        Prefer the device the request came from; fall back to the configured
        default satellite entity.
        """
        device_id = getattr(llm_context, "device_id", None)
        if device_id:
            registry = er.async_get(self.hass)
            for ent in er.async_entries_for_device(
                registry, device_id, include_disabled_entities=False
            ):
                if ent.domain == "assist_satellite" and ent.platform == VS_DOMAIN:
                    return ent.entity_id
        return self.config.get(CONF_ALARM_SATELLITE_ENTITY) or None

    def _list_alarms(self, entity_id: str) -> list:
        state = self.hass.states.get(entity_id)
        alarms = state.attributes.get("active_alarms") if state else None
        return alarms if isinstance(alarms, list) else []

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> dict:
        """Execute an alarm operation."""
        operation = tool_input.tool_args["operation"]

        if not hass.services.has_service(VS_DOMAIN, "create_alarm"):
            return {
                "error": (
                    "The Voice Satellite integration that manages alarms is not "
                    "installed or not loaded."
                )
            }

        entity_id = self._resolve_entity(llm_context)
        if not entity_id:
            return {
                "error": (
                    "Could not determine which voice satellite to use. Configure "
                    "a default satellite for the Alarm tool, or run this from a "
                    "satellite device."
                )
            }

        args = tool_input.tool_args
        try:
            if operation == "list":
                return self._handle_list(entity_id)
            if operation == "create":
                return await self._handle_create(entity_id, args)
            if operation == "update":
                return await self._handle_update(entity_id, args)
            if operation == "delete":
                return await self._handle_delete(entity_id, args)
            return {"error": f"Unknown operation: {operation}"}
        except Exception as e:  # noqa: BLE001 - surface as a tool error
            _LOGGER.exception("Alarm operation failed: %s", e)
            return {"error": f"Alarm operation failed: {e!s}"}

    def _handle_list(self, entity_id: str) -> dict:
        alarms = self._list_alarms(entity_id)
        return {
            "source": self.source,
            "operation": "list",
            "status": "success",
            "alarms": alarms,
            "instruction": (
                "Summarize the user's alarms naturally (time, label, and whether "
                "each repeats). If there are none, say so."
            ),
        }

    async def _handle_create(self, entity_id: str, args: dict) -> dict:
        times = args.get("times")
        if not times:
            single = args.get("time")
            times = [single] if single else []
        if not times:
            return {"error": "Provide a time (or list of times) to create an alarm."}

        payload = {
            "entity_id": entity_id,
            "time": times,
            "enabled": args.get("enabled", True),
        }
        if args.get("label"):
            payload["label"] = args["label"]
        if args.get("date"):
            payload["date"] = args["date"]
        payload["repeat"] = _parse_repeat(args.get("repeat"))

        await self.hass.services.async_call(
            VS_DOMAIN, "create_alarm", payload, blocking=True
        )
        return {
            "source": self.source,
            "operation": "create",
            "status": "success",
            "count": len(times),
            "alarms": self._list_alarms(entity_id),
            "instruction": (
                "Confirm to the user that the alarm(s) were set, mentioning the "
                "time(s) and repeat schedule."
            ),
        }

    async def _handle_update(self, entity_id: str, args: dict) -> dict:
        alarm_id = args.get("alarm_id")
        if not alarm_id:
            return {"error": "alarm_id is required to update an alarm (use 'list' first)."}

        payload = {"entity_id": entity_id, "alarm_id": alarm_id}
        if args.get("time"):
            payload["time"] = args["time"]
        if "label" in args:
            payload["label"] = args["label"]
        if "date" in args:
            payload["date"] = args["date"]
        if "repeat" in args:
            payload["repeat"] = _parse_repeat(args["repeat"])
        if "enabled" in args:
            payload["enabled"] = args["enabled"]

        await self.hass.services.async_call(
            VS_DOMAIN, "update_alarm", payload, blocking=True
        )
        return {
            "source": self.source,
            "operation": "update",
            "status": "success",
            "alarms": self._list_alarms(entity_id),
            "instruction": "Confirm to the user that the alarm was updated.",
        }

    async def _handle_delete(self, entity_id: str, args: dict) -> dict:
        alarm_id = args.get("alarm_id")
        if not alarm_id:
            return {"error": "alarm_id is required to delete an alarm (use 'list' first)."}

        await self.hass.services.async_call(
            VS_DOMAIN, "delete_alarm",
            {"entity_id": entity_id, "alarm_id": alarm_id},
            blocking=True,
        )
        return {
            "source": self.source,
            "operation": "delete",
            "status": "success",
            "alarms": self._list_alarms(entity_id),
            "instruction": "Confirm to the user that the alarm was deleted.",
        }
