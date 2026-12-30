"""Finnish spot electricity prices: fetching, parsing and all-in maths.

Data comes from the free, keyless https://api.spot-hinta.fi API
(``/TodayAndDayForward``), which returns a JSON array of slots::

    {"Rank": 14, "DateTime": "2026-12-23T18:00:00+02:00",
     "PriceNoTax": 0.1822, "PriceWithTax": 0.2004}

Prices are EUR/kWh; ``PriceWithTax`` includes VAT.  Slots are hourly or
15-minute depending on the requested resolution, so nothing here assumes a
fixed slot length: it is inferred from the timestamps.

Parsing is deliberately defensive (case-insensitive keys, string numbers,
missing ``PriceWithTax``, wrapped payloads) so a small upstream change
degrades gracefully instead of breaking every tool call.
"""

from __future__ import annotations

import json
import os
import statistics
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_API_BASE = "https://api.spot-hinta.fi"
USER_AGENT = "mcp-spot-hinta/0.1.0 (+https://sajjadtaghilou.com)"


class PriceDataError(RuntimeError):
    """Raised when price data cannot be fetched or understood."""


# --------------------------------------------------------------------------
# Configuration (environment variables, all prices in c/kWh incl. VAT)
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Config:
    """User contract settings used for the all-in price.

    ``all_in = spot_with_tax + margin + transfer(day|night) + tax``

    Every component is in c/kWh *including* VAT, exactly as printed on a
    Finnish electricity bill, so the numbers can be copied from the bill
    without conversion.  The defaults are illustrative examples, except the
    electricity tax, which is the Finnish tax-class-I rate including the
    security-of-supply fee and 25.5 % VAT (2.917875 c/kWh since 1 Apr 2026).
    """

    region: str = "FI"
    resolution_minutes: int = 15
    timezone: str = "Europe/Helsinki"
    margin_c_per_kwh: float = 0.40
    transfer_day_c_per_kwh: float = 2.50
    transfer_night_c_per_kwh: float = 1.50
    tax_c_per_kwh: float = 2.917875
    night_start_hour: int = 22
    night_end_hour: int = 7
    vat_rate: float = 0.255
    cache_seconds: float = 300.0
    timeout_seconds: float = 10.0
    api_base: str = DEFAULT_API_BASE

    def tz(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise PriceDataError(
                f"Unknown timezone {self.timezone!r}. Set SPOT_HINTA_TIMEZONE "
                "to an IANA name such as Europe/Helsinki (on Windows you may "
                "need the 'tzdata' package)."
            ) from exc

    def is_night(self, local_dt: datetime) -> bool:
        """True if the local time falls in the night-transfer window."""
        start, end, hour = self.night_start_hour, self.night_end_hour, local_dt.hour
        if start == end:
            return False
        if start < end:  # e.g. 01:00-06:00
            return start <= hour < end
        return hour >= start or hour < end  # e.g. 22:00-07:00 wraps midnight

    def transfer_c_per_kwh(self, local_dt: datetime) -> float:
        return (
            self.transfer_night_c_per_kwh
            if self.is_night(local_dt)
            else self.transfer_day_c_per_kwh
        )

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "Config":
        env = os.environ if env is None else env

        def text(name: str, default: str) -> str:
            value = env.get(name, "").strip()
            return value or default

        def number(name: str, default: float) -> float:
            raw = env.get(name, "").strip()
            if not raw:
                return default
            try:
                return float(raw.replace(",", "."))
            except ValueError as exc:
                raise PriceDataError(
                    f"{name} must be a number, got {raw!r}."
                ) from exc

        def integer(name: str, default: int) -> int:
            value = number(name, float(default))
            if value != int(value):
                raise PriceDataError(f"{name} must be a whole number, got {value}.")
            return int(value)

        cfg = cls(
            region=text("SPOT_HINTA_REGION", cls.region).upper(),
            resolution_minutes=integer(
                "SPOT_HINTA_RESOLUTION_MINUTES", cls.resolution_minutes
            ),
            timezone=text("SPOT_HINTA_TIMEZONE", cls.timezone),
            margin_c_per_kwh=number("SPOT_HINTA_MARGIN_C", cls.margin_c_per_kwh),
            transfer_day_c_per_kwh=number(
                "SPOT_HINTA_TRANSFER_DAY_C", cls.transfer_day_c_per_kwh
            ),
            transfer_night_c_per_kwh=number(
                "SPOT_HINTA_TRANSFER_NIGHT_C", cls.transfer_night_c_per_kwh
            ),
            tax_c_per_kwh=number("SPOT_HINTA_TAX_C", cls.tax_c_per_kwh),
            night_start_hour=integer(
                "SPOT_HINTA_NIGHT_START_HOUR", cls.night_start_hour
            ),
            night_end_hour=integer("SPOT_HINTA_NIGHT_END_HOUR", cls.night_end_hour),
            vat_rate=number("SPOT_HINTA_VAT_RATE", cls.vat_rate),
            cache_seconds=number("SPOT_HINTA_CACHE_SECONDS", cls.cache_seconds),
            timeout_seconds=number("SPOT_HINTA_TIMEOUT_SECONDS", cls.timeout_seconds),
            api_base=text("SPOT_HINTA_API_BASE", cls.api_base).rstrip("/"),
        )
        cfg.validate()
        return cfg

    def validate(self) -> None:
        if self.resolution_minutes not in (15, 60):
            raise PriceDataError(
                "SPOT_HINTA_RESOLUTION_MINUTES must be 15 or 60, "
                f"got {self.resolution_minutes}."
            )
        for name, hour in (
            ("SPOT_HINTA_NIGHT_START_HOUR", self.night_start_hour),
            ("SPOT_HINTA_NIGHT_END_HOUR", self.night_end_hour),
        ):
            if not 0 <= hour <= 23:
                raise PriceDataError(f"{name} must be 0-23, got {hour}.")
        if self.cache_seconds < 0 or self.timeout_seconds <= 0:
            raise PriceDataError("Cache/timeout settings must be positive.")
        self.tz()  # fail fast on a bad timezone


# --------------------------------------------------------------------------
# Price slots
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class PriceSlot:
    start: datetime  # timezone-aware
    minutes: int
    spot_no_tax_c: float
    spot_with_tax_c: float
    rank: Optional[int] = None  # 1 = cheapest slot of its local day

    @property
    def end(self) -> datetime:
        return self.start + timedelta(minutes=self.minutes)


def _lookup(item: Mapping[str, Any], *names: str) -> Any:
    lowered = {str(k).lower(): v for k, v in item.items()}
    for name in names:
        if name.lower() in lowered and lowered[name.lower()] is not None:
            return lowered[name.lower()]
    return None


def _as_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip().replace(",", "."))
        except ValueError:
            return None
    return None


def _parse_datetime(value: Any, tz: ZoneInfo) -> Optional[datetime]:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip().replace("Z", "+00:00").replace(" ", "T", 1)
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    return dt.replace(tzinfo=tz) if dt.tzinfo is None else dt


def _slot_minutes(starts: Sequence[datetime], fallback: int) -> int:
    gaps = [
        (b - a).total_seconds() / 60
        for a, b in zip(starts, starts[1:])
        if 0 < (b - a).total_seconds() / 60 <= 24 * 60
    ]
    if not gaps:
        return fallback
    minutes = int(round(statistics.median(gaps)))
    return minutes if minutes in (15, 30, 60) else max(1, minutes)


def parse_slots(payload: Any, config: Config) -> list[PriceSlot]:
    """Parse an api.spot-hinta.fi payload into sorted, deduplicated slots."""
    if isinstance(payload, Mapping):
        for key in ("data", "prices", "items", "result"):
            if isinstance(_lookup(payload, key), list):
                payload = _lookup(payload, key)
                break
        else:
            payload = [payload]  # a single slot, e.g. /JustNow
    if not isinstance(payload, list):
        raise PriceDataError("Unexpected price payload: expected a JSON array.")

    tz = config.tz()
    raw: dict[datetime, tuple[Optional[int], float, float]] = {}
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        start = _parse_datetime(
            _lookup(item, "DateTime", "datetime", "time", "start", "timestamp"), tz
        )
        no_tax = _as_float(_lookup(item, "PriceNoTax", "price_no_tax", "price"))
        with_tax = _as_float(_lookup(item, "PriceWithTax", "price_with_tax"))
        if start is None or (no_tax is None and with_tax is None):
            continue
        if with_tax is None:
            with_tax = no_tax * (1 + config.vat_rate)  # type: ignore[operator]
        if no_tax is None:
            no_tax = with_tax / (1 + config.vat_rate)
        rank_value = _as_float(_lookup(item, "Rank", "rank"))
        rank = int(rank_value) if rank_value and rank_value >= 1 else None
        # EUR/kWh -> c/kWh
        raw[start] = (rank, no_tax * 100, with_tax * 100)

    if not raw:
        raise PriceDataError("Price payload contained no usable slots.")

    starts = sorted(raw)
    minutes = _slot_minutes(starts, config.resolution_minutes)
    slots = [
        PriceSlot(
            start=start,
            minutes=minutes,
            spot_no_tax_c=raw[start][1],
            spot_with_tax_c=raw[start][2],
            rank=raw[start][0],
        )
        for start in starts
    ]
    return _fill_missing_ranks(slots, tz)


def _fill_missing_ranks(slots: list[PriceSlot], tz: ZoneInfo) -> list[PriceSlot]:
    """Compute per-day ranks where the API did not provide them."""
    if all(slot.rank is not None for slot in slots):
        return slots
    by_day: dict[Any, list[PriceSlot]] = {}
    for slot in slots:
        by_day.setdefault(slot.start.astimezone(tz).date(), []).append(slot)
    computed: dict[datetime, int] = {}
    for day_slots in by_day.values():
        for index, slot in enumerate(
            sorted(day_slots, key=lambda s: s.spot_with_tax_c), start=1
        ):
            computed[slot.start] = index
    return [
        PriceSlot(
            start=s.start,
            minutes=s.minutes,
            spot_no_tax_c=s.spot_no_tax_c,
            spot_with_tax_c=s.spot_with_tax_c,
            rank=s.rank if s.rank is not None else computed.get(s.start),
        )
        for s in slots
    ]


# --------------------------------------------------------------------------
# Fetching (with a polite in-memory cache: the API allows ~1 request/min)
# --------------------------------------------------------------------------

Fetcher = Callable[[], list[PriceSlot]]


class SpotHintaClient:
    def __init__(
        self,
        config: Config,
        opener: Callable[..., Any] = urllib.request.urlopen,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self._opener = opener
        self._clock = clock
        self._cache: Optional[tuple[float, list[PriceSlot]]] = None

    def url(self) -> str:
        query = urllib.parse.urlencode(
            {
                "region": self.config.region,
                "priceResolution": self.config.resolution_minutes,
            }
        )
        return f"{self.config.api_base}/TodayAndDayForward?{query}"

    def fetch(self) -> list[PriceSlot]:
        now = self._clock()
        if self._cache and now - self._cache[0] < self.config.cache_seconds:
            return list(self._cache[1])
        request = urllib.request.Request(
            self.url(),
            headers={"Accept": "application/json", "User-Agent": USER_AGENT},
        )
        try:
            with self._opener(request, timeout=self.config.timeout_seconds) as resp:
                body = resp.read()
        except Exception as exc:  # URLError, timeout, HTTPError, ...
            raise PriceDataError(
                f"Could not fetch prices from {self.config.api_base} "
                f"({exc.__class__.__name__}: {exc}). Check the network "
                "connection and try again in a minute."
            ) from exc
        try:
            payload = json.loads(body.decode("utf-8") if isinstance(body, bytes) else body)
        except (ValueError, UnicodeDecodeError) as exc:
            raise PriceDataError("Price API returned invalid JSON.") from exc
        slots = parse_slots(payload, self.config)
        self._cache = (now, slots)
        return list(slots)


# --------------------------------------------------------------------------
# All-in maths and slot selection
# --------------------------------------------------------------------------

def all_in_c(slot: PriceSlot, config: Config) -> float:
    local = slot.start.astimezone(config.tz())
    return (
        slot.spot_with_tax_c
        + config.margin_c_per_kwh
        + config.transfer_c_per_kwh(local)
        + config.tax_c_per_kwh
    )


def slot_dict(slot: PriceSlot, config: Config) -> dict[str, Any]:
    local = slot.start.astimezone(config.tz())
    return {
        "start": local.isoformat(),
        "end": slot.end.astimezone(config.tz()).isoformat(),
        "minutes": slot.minutes,
        "rank": slot.rank,
        "transfer_period": "night" if config.is_night(local) else "day",
        "spot_no_tax_c_per_kwh": round(slot.spot_no_tax_c, 4),
        "spot_with_tax_c_per_kwh": round(slot.spot_with_tax_c, 4),
        "all_in_c_per_kwh": round(all_in_c(slot, config), 4),
    }


def slots_for_day(
    slots: Iterable[PriceSlot], day: Any, config: Config
) -> list[PriceSlot]:
    tz = config.tz()
    return [s for s in slots if s.start.astimezone(tz).date() == day]


def current_slot(slots: Sequence[PriceSlot], now: datetime) -> Optional[PriceSlot]:
    for slot in slots:
        if slot.start <= now < slot.end:
            return slot
    return None


def future_slots(slots: Sequence[PriceSlot], now: datetime) -> list[PriceSlot]:
    """Slots that have not finished yet, including the current one."""
    return [s for s in slots if s.end > now]


def aggregate_hourly(slots: Sequence[PriceSlot], config: Config) -> list[PriceSlot]:
    """Average 15-minute slots into hourly ones (no-op for hourly data)."""
    if not slots or slots[0].minutes >= 60:
        return list(slots)
    tz = config.tz()
    groups: dict[datetime, list[PriceSlot]] = {}
    for slot in slots:
        local = slot.start.astimezone(tz)
        hour = local.replace(minute=0, second=0, microsecond=0)
        groups.setdefault(hour, []).append(slot)
    aggregated = []
    for hour in sorted(groups):
        group = groups[hour]
        aggregated.append(
            PriceSlot(
                start=hour,
                minutes=sum(s.minutes for s in group),
                spot_no_tax_c=statistics.fmean(s.spot_no_tax_c for s in group),
                spot_with_tax_c=statistics.fmean(s.spot_with_tax_c for s in group),
                rank=min((s.rank for s in group if s.rank), default=None),
            )
        )
    return aggregated


def cheapest_slots(
    slots: Sequence[PriceSlot], count: int, config: Config
) -> list[PriceSlot]:
    """The ``count`` cheapest slots by all-in price, in time order."""
    chosen = sorted(slots, key=lambda s: all_in_c(s, config))[:count]
    return sorted(chosen, key=lambda s: s.start)


def cheapest_block(
    slots: Sequence[PriceSlot], count: int, config: Config
) -> list[PriceSlot]:
    """The cheapest run of ``count`` consecutive slots (no time gaps)."""
    best: list[PriceSlot] = []
    best_avg = float("inf")
    for index in range(len(slots) - count + 1):
        block = list(slots[index : index + count])
        if any(b.start != a.end for a, b in zip(block, block[1:])):
            continue
        avg = statistics.fmean(all_in_c(s, config) for s in block)
        if avg < best_avg:
            best, best_avg = block, avg
    return best


def summarise(slots: Sequence[PriceSlot], config: Config) -> dict[str, Any]:
    """Min/max/average summary over all-in prices."""
    if not slots:
        return {"slots": 0}
    priced = [(all_in_c(s, config), s) for s in slots]
    cheapest = min(priced, key=lambda pair: pair[0])[1]
    priciest = max(priced, key=lambda pair: pair[0])[1]
    return {
        "slots": len(slots),
        "all_in_min_c_per_kwh": round(min(p for p, _ in priced), 4),
        "all_in_max_c_per_kwh": round(max(p for p, _ in priced), 4),
        "all_in_avg_c_per_kwh": round(statistics.fmean(p for p, _ in priced), 4),
        "spot_with_tax_avg_c_per_kwh": round(
            statistics.fmean(s.spot_with_tax_c for s in slots), 4
        ),
        "cheapest_slot": slot_dict(cheapest, config),
        "most_expensive_slot": slot_dict(priciest, config),
    }


@dataclass
class PriceService:
    """Thin facade the MCP tools call; injectable for tests."""

    config: Config = field(default_factory=Config)
    fetch: Optional[Fetcher] = None
    now: Callable[[], datetime] = field(
        default=lambda: datetime.now(ZoneInfo("Europe/Helsinki"))
    )

    def __post_init__(self) -> None:
        if self.fetch is None:
            self.fetch = SpotHintaClient(self.config).fetch

    def slots(self) -> list[PriceSlot]:
        assert self.fetch is not None
        return self.fetch()

    def now_local(self) -> datetime:
        now = self.now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=self.config.tz())
        return now.astimezone(self.config.tz())
