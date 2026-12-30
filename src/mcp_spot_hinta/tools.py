"""The four MCP tools, implemented on top of :mod:`.prices`.

Each tool returns a plain ``dict`` (sent to the client as both text and
``structuredContent``) with a human-readable ``summary`` first, so an AI
assistant can answer from the summary alone and quote exact numbers from
the structured fields.
"""

from __future__ import annotations

import math
import statistics
from datetime import timedelta
from typing import Any, Callable, Optional, Sequence

from .prices import (
    PriceDataError,
    PriceService,
    PriceSlot,
    aggregate_hourly,
    all_in_c,
    cheapest_block,
    cheapest_slots,
    current_slot,
    future_slots,
    slot_dict,
    slots_for_day,
    summarise,
)


class ToolArgumentError(ValueError):
    """Bad arguments: reported to the client as a JSON-RPC -32602 error."""


class ToolExecutionError(RuntimeError):
    """Tool ran but could not answer: reported as an isError result."""


def _number(args: dict, name: str, default: float, low: float, high: float) -> float:
    value = args.get(name, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolArgumentError(f"'{name}' must be a number, got {value!r}.")
    if not low <= float(value) <= high:
        raise ToolArgumentError(f"'{name}' must be between {low} and {high}.")
    return float(value)


def _boolean(args: dict, name: str, default: bool) -> bool:
    value = args.get(name, default)
    if not isinstance(value, bool):
        raise ToolArgumentError(f"'{name}' must be true or false.")
    return value


def _choice(args: dict, name: str, default: str, options: Sequence[str]) -> str:
    value = args.get(name, default)
    if value not in options:
        raise ToolArgumentError(
            f"'{name}' must be one of {', '.join(options)}, got {value!r}."
        )
    return str(value)


def _assessment(rank: Optional[int], total: int) -> str:
    if not rank or not total:
        return "unknown"
    share = rank / total
    if share <= 0.25:
        return "cheap"
    if share <= 0.5:
        return "below average"
    if share <= 0.75:
        return "above average"
    return "expensive"


def _fmt_time(slot: PriceSlot, service: PriceService) -> str:
    local = slot.start.astimezone(service.config.tz())
    return local.strftime("%a %H:%M")


class Tools:
    def __init__(self, service: PriceService) -> None:
        self.service = service
        self.config = service.config

    # -- shared helpers ----------------------------------------------------
    def _slots(self) -> list[PriceSlot]:
        try:
            return self.service.slots()
        except PriceDataError as exc:
            raise ToolExecutionError(str(exc)) from exc

    def _count_for_hours(self, hours: float, slots: Sequence[PriceSlot]) -> int:
        minutes = slots[0].minutes if slots else self.config.resolution_minutes
        return max(1, math.ceil(hours * 60 / minutes))

    def _block_result(
        self, chosen: Sequence[PriceSlot], contiguous: bool, hours: float
    ) -> dict[str, Any]:
        avg = statistics.fmean(all_in_c(s, self.config) for s in chosen)
        result: dict[str, Any] = {
            "contiguous": contiguous,
            "requested_hours": hours,
            "slot_minutes": chosen[0].minutes,
            "slots": [slot_dict(s, self.config) for s in chosen],
            "all_in_avg_c_per_kwh": round(avg, 4),
            "all_in_min_c_per_kwh": round(
                min(all_in_c(s, self.config) for s in chosen), 4
            ),
            "all_in_max_c_per_kwh": round(
                max(all_in_c(s, self.config) for s in chosen), 4
            ),
        }
        if contiguous:
            result["window_start"] = chosen[0].start.astimezone(
                self.config.tz()
            ).isoformat()
            result["window_end"] = chosen[-1].end.astimezone(
                self.config.tz()
            ).isoformat()
        return result

    # -- tools -------------------------------------------------------------
    def get_current_price(self, args: dict) -> dict[str, Any]:
        slots = self._slots()
        now = self.service.now_local()
        current = current_slot(slots, now)
        if current is None:
            raise ToolExecutionError(
                "No price slot covers the current time "
                f"({now.isoformat()}); the price data may be stale. "
                "Try again in a few minutes."
            )
        today = slots_for_day(slots, now.date(), self.config)
        local = current.start.astimezone(self.config.tz())
        price = all_in_c(current, self.config)
        assessment = _assessment(current.rank, len(today))
        return {
            "summary": (
                f"Electricity now costs {price:.2f} c/kWh all-in "
                f"(spot {current.spot_with_tax_c:.2f} c/kWh incl. VAT), "
                f"rank {current.rank} of {len(today)} slots today — {assessment}."
            ),
            "now": now.isoformat(),
            "timezone": self.config.timezone,
            "region": self.config.region,
            "assessment": assessment,
            "rank_today": current.rank,
            "slots_today": len(today),
            "current": slot_dict(current, self.config),
            "breakdown_c_per_kwh": {
                "spot_with_tax": round(current.spot_with_tax_c, 4),
                "margin": self.config.margin_c_per_kwh,
                "transfer": self.config.transfer_c_per_kwh(local),
                "transfer_period": "night" if self.config.is_night(local) else "day",
                "electricity_tax": self.config.tax_c_per_kwh,
                "all_in": round(price, 4),
            },
            "today": summarise(today, self.config),
        }

    def get_cheapest_hours(self, args: dict) -> dict[str, Any]:
        hours = _number(args, "hours", 6, 0.25, 24)
        contiguous = _boolean(args, "contiguous", False)
        include_tomorrow = _boolean(args, "include_tomorrow", True)
        now = self.service.now_local()
        upcoming = future_slots(self._slots(), now)
        if not include_tomorrow:
            upcoming = slots_for_day(upcoming, now.date(), self.config)
        if not upcoming:
            raise ToolExecutionError("No upcoming price slots are available yet.")
        count = self._count_for_hours(hours, upcoming)
        if count > len(upcoming):
            raise ToolExecutionError(
                f"Only {len(upcoming)} upcoming slots are published "
                f"({len(upcoming) * upcoming[0].minutes / 60:g} h), fewer than "
                f"the {hours:g} h requested. Tomorrow's prices appear around "
                "14:00 Finnish time."
            )
        chosen = (
            cheapest_block(upcoming, count, self.config)
            if contiguous
            else cheapest_slots(upcoming, count, self.config)
        )
        if not chosen:
            raise ToolExecutionError(
                "No uninterrupted block of that length is available in the "
                "published prices."
            )
        result = self._block_result(chosen, contiguous, hours)
        if contiguous:
            when = (
                f"{_fmt_time(chosen[0], self.service)}–"
                f"{chosen[-1].end.astimezone(self.config.tz()).strftime('%H:%M')}"
            )
            result["summary"] = (
                f"Cheapest {hours:g} h block: {when}, averaging "
                f"{result['all_in_avg_c_per_kwh']:.2f} c/kWh all-in."
            )
        else:
            times = ", ".join(_fmt_time(s, self.service) for s in chosen[:8])
            result["summary"] = (
                f"Cheapest {hours:g} h of upcoming slots average "
                f"{result['all_in_avg_c_per_kwh']:.2f} c/kWh all-in "
                f"(starting {times}{'…' if len(chosen) > 8 else ''})."
            )
        result["searched_slots"] = len(upcoming)
        result["includes_tomorrow"] = any(
            s.start.astimezone(self.config.tz()).date() > now.date()
            for s in upcoming
        )
        return result

    def get_price_schedule(self, args: dict) -> dict[str, Any]:
        day_name = _choice(args, "day", "today", ("today", "tomorrow"))
        resolution = int(_number(args, "resolution_minutes", 60, 15, 60))
        if resolution not in (15, 60):
            raise ToolArgumentError("'resolution_minutes' must be 15 or 60.")
        now = self.service.now_local()
        day = now.date() + timedelta(days=1 if day_name == "tomorrow" else 0)
        day_slots = slots_for_day(self._slots(), day, self.config)
        if not day_slots:
            return {
                "summary": (
                    f"{day_name.capitalize()}'s prices ({day.isoformat()}) are "
                    "not published yet; they usually appear around 14:00 "
                    "Finnish time."
                ),
                "day": day_name,
                "date": day.isoformat(),
                "available": False,
                "slots": [],
            }
        actual_minutes = day_slots[0].minutes
        shown = aggregate_hourly(day_slots, self.config) if resolution == 60 else day_slots
        summary = summarise(day_slots, self.config)
        cheapest = summary["cheapest_slot"]["start"][11:16]
        result: dict[str, Any] = {
            "summary": (
                f"{day_name.capitalize()} ({day.isoformat()}): all-in prices "
                f"{summary['all_in_min_c_per_kwh']:.2f}–"
                f"{summary['all_in_max_c_per_kwh']:.2f} c/kWh, average "
                f"{summary['all_in_avg_c_per_kwh']:.2f} c/kWh, cheapest at "
                f"{cheapest}."
            ),
            "day": day_name,
            "date": day.isoformat(),
            "available": True,
            "timezone": self.config.timezone,
            "region": self.config.region,
            "resolution_minutes": shown[0].minutes,
            **summary,
            "slots": [slot_dict(s, self.config) for s in shown],
        }
        if resolution == 15 and actual_minutes > 15:
            result["note"] = (
                "Only hourly data is available, so hourly slots are returned. "
                "Set SPOT_HINTA_RESOLUTION_MINUTES=15 for 15-minute slots."
            )
        return result

    def should_i_run_now(self, args: dict) -> dict[str, Any]:
        duration = _number(args, "duration_hours", 2, 0.25, 12)
        energy = args.get("energy_kwh")
        if energy is not None:
            energy = _number(args, "energy_kwh", 0, 0.01, 1000)
        appliance = args.get("appliance")
        if appliance is not None and not isinstance(appliance, str):
            raise ToolArgumentError("'appliance' must be a string.")
        label = appliance.strip() if isinstance(appliance, str) and appliance.strip() else "it"

        now = self.service.now_local()
        upcoming = future_slots(self._slots(), now)
        if not upcoming:
            raise ToolExecutionError("No upcoming price slots are available yet.")
        count = self._count_for_hours(duration, upcoming)
        if count > len(upcoming):
            raise ToolExecutionError(
                "Not enough published prices for a job that long; tomorrow's "
                "prices appear around 14:00 Finnish time."
            )
        now_block = upcoming[:count]
        best_block = cheapest_block(upcoming, count, self.config) or now_block
        now_avg = statistics.fmean(all_in_c(s, self.config) for s in now_block)
        best_avg = statistics.fmean(all_in_c(s, self.config) for s in best_block)
        saving_c = now_avg - best_avg
        # Waiting is only worth it for a real saving, not a rounding error.
        run_now = best_block[0].start <= now_block[0].start or saving_c < 0.5
        result: dict[str, Any] = {
            "recommendation": "run_now" if run_now else "wait",
            "appliance": label,
            "duration_hours": duration,
            "run_now_avg_all_in_c_per_kwh": round(now_avg, 4),
            "cheapest_block": self._block_result(best_block, True, duration),
            "saving_c_per_kwh_by_waiting": round(max(saving_c, 0.0), 4),
            "saving_percent_by_waiting": round(
                100 * saving_c / now_avg, 1
            )
            if now_avg > 0 and saving_c > 0
            else 0.0,
        }
        if energy is not None:
            result["energy_kwh"] = energy
            result["cost_now_eur"] = round(now_avg * energy / 100, 2)
            result["cost_at_cheapest_eur"] = round(best_avg * energy / 100, 2)
            result["saving_eur_by_waiting"] = round(
                max(saving_c, 0.0) * energy / 100, 2
            )
        if run_now:
            result["summary"] = (
                f"Run {label} now: the next {duration:g} h average "
                f"{now_avg:.2f} c/kWh all-in and waiting would save at most "
                f"{max(saving_c, 0.0):.2f} c/kWh."
            )
        else:
            start = _fmt_time(best_block[0], self.service)
            result["summary"] = (
                f"Wait: running {label} for {duration:g} h now averages "
                f"{now_avg:.2f} c/kWh all-in, but starting {start} averages "
                f"{best_avg:.2f} c/kWh — saving {saving_c:.2f} c/kWh."
            )
        return result


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "get_current_price",
        "title": "Current electricity price",
        "description": (
            "Current Finnish spot electricity price: spot price with and "
            "without VAT, the all-in price (spot + margin + grid transfer + "
            "electricity tax) in c/kWh, its rank among today's slots "
            "(1 = cheapest), and today's min/max/average. Use for 'what does "
            "electricity cost right now?'"
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "get_cheapest_hours",
        "title": "Cheapest upcoming hours",
        "description": (
            "Find the cheapest upcoming electricity slots (today and, once "
            "published, tomorrow) by all-in price. Set contiguous=true for a "
            "single uninterrupted block, e.g. for charging an EV or running "
            "a sauna; leave it false for flexible loads that can pause."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "hours": {
                    "type": "number",
                    "default": 6,
                    "minimum": 0.25,
                    "maximum": 24,
                    "description": "How many hours of cheap slots to find.",
                },
                "contiguous": {
                    "type": "boolean",
                    "default": False,
                    "description": "Require one uninterrupted block.",
                },
                "include_tomorrow": {
                    "type": "boolean",
                    "default": True,
                    "description": "Also search tomorrow once its prices are published (~14:00).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_price_schedule",
        "title": "Price schedule for a day",
        "description": (
            "Full price schedule for today or tomorrow with min/max/average "
            "all-in prices and every slot's spot and all-in price in c/kWh. "
            "Tomorrow is available from about 14:00 Finnish time."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "day": {
                    "type": "string",
                    "enum": ["today", "tomorrow"],
                    "default": "today",
                },
                "resolution_minutes": {
                    "type": "integer",
                    "enum": [15, 60],
                    "default": 60,
                    "description": "Slot length in the returned schedule; 15-minute data is averaged to hourly when 60 is chosen.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "should_i_run_now",
        "title": "Should I run it now?",
        "description": (
            "Decide whether to run an appliance now or wait for a cheaper "
            "block: compares the all-in average over the job's duration "
            "starting now with the cheapest block in the published prices, "
            "and reports the saving in c/kWh (and euros if energy_kwh is given)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "duration_hours": {
                    "type": "number",
                    "default": 2,
                    "minimum": 0.25,
                    "maximum": 12,
                    "description": "How long the job runs, in hours.",
                },
                "energy_kwh": {
                    "type": "number",
                    "minimum": 0.01,
                    "maximum": 1000,
                    "description": "Optional total energy use, to price the job in euros.",
                },
                "appliance": {
                    "type": "string",
                    "description": "Optional name used in the summary, e.g. 'the dishwasher'.",
                },
            },
            "additionalProperties": False,
        },
    },
]

_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}
for _definition in TOOL_DEFINITIONS:
    _definition["annotations"] = dict(_ANNOTATIONS)

TOOL_NAMES = [d["name"] for d in TOOL_DEFINITIONS]


def dispatch(tools: Tools, name: str, args: Any) -> dict[str, Any]:
    if name not in TOOL_NAMES:
        raise ToolArgumentError(
            f"Unknown tool {name!r}. Available: {', '.join(TOOL_NAMES)}."
        )
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ToolArgumentError("Tool arguments must be a JSON object.")
    handler: Callable[[dict], dict[str, Any]] = getattr(tools, name)
    return handler(args)
