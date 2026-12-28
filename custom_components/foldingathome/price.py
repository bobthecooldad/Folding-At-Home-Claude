"""Electricity price controller (negative / cheap price folding).

While the price is below the "fold below" level a machine folds. Once it is
not, the work unit it already has is either paused (the client keeps its
checkpoint) or finished, depending on how long it still needs, its timeout and
deadline, and what electricity costs between now and then.

Pure logic, no Home Assistant imports. Prices are in pence per kWh.
"""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from .const import (
    PRICE_MODE_FINISH,
    PRICE_MODE_PAUSE,
    STATE_FINISH,
    STATE_FOLD,
    STATE_PAUSE,
)

CHUNK = dt.timedelta(minutes=30)
# Used only when a unit's ETA has never been seen (never observed running)
ASSUMED_UNIT_S = 6 * 3600
# A unit this close to done is finished rather than left half way
NEARLY_DONE_S = 10 * 60
# Spare time kept when prices are not published up to the limit: a peak above
# the price limit could otherwise arrive just as the unit has to run
UNPUBLISHED_PAD = dt.timedelta(hours=4)
# The same when only forecast prices (Predbat) reach that far: they can be wrong
ESTIMATE_PAD = dt.timedelta(hours=2)


@dataclass(frozen=True)
class RateSlot:
    """A future price."""

    start: dt.datetime
    end: dt.datetime
    price: float
    estimated: bool = False  # a forecast, not a published rate


@dataclass(frozen=True)
class Job:
    """An unfinished work unit."""

    remaining_s: float
    timeout: dt.datetime | None = None
    deadline: dt.datetime | None = None


@dataclass(frozen=True)
class PriceSettings:
    """User settings."""

    below: float
    max_price: float  # 0 = no limit
    mode: str
    margin_s: float


@dataclass(frozen=True)
class Decision:
    """What a machine should do."""

    command: str
    reason: str


def price_pence(value: Any, unit: str | None) -> float | None:
    """A sensor value in pence per kWh. Without a pence unit it is pounds."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    unit = (unit or "").strip().lower()
    if unit.endswith("/mwh"):
        number /= 1000
    if unit.startswith(("p/", "pence", "c/", "ct/", "cent", "øre/", "öre/")) or unit == "p":
        return number
    return number * 100


def _time(value: Any) -> dt.datetime | None:
    if not isinstance(value, dt.datetime):
        try:
            value = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    return value if value.tzinfo else None


def parse_rates(rates: Any) -> list[RateSlot]:
    """The ``rates`` attribute of the Octopus Energy rate entities (GBP/kWh)."""
    out: list[RateSlot] = []
    for item in rates if isinstance(rates, list) else []:
        try:
            start, end = _time(item["start"]), _time(item["end"])
            price = float(item["value_inc_vat"]) * 100
        except (KeyError, TypeError, ValueError):
            continue
        if start and end and end > start and math.isfinite(price):
            out.append(RateSlot(start, end, price))
    return sorted(out, key=lambda s: s.start)


def parse_forecast(results: Any, unit: str | None) -> list[RateSlot]:
    """The ``results`` attribute of Predbat's rate entity: {time: price}.

    Predbat leaves out repeated values, so each price lasts until the next
    time listed (the last one for 30 minutes).
    """
    if not isinstance(results, dict):
        return []
    points = []
    for stamp, value in results.items():
        start, price = _time(stamp), price_pence(value, unit)
        if start and price is not None:
            points.append((start, price))
    points.sort()
    ends = [start for start, _price in points[1:]]
    if points:
        ends.append(points[-1][0] + CHUNK)
    return [
        RateSlot(start, end, price, estimated=True)
        for (start, price), end in zip(points, ends, strict=True)
        if end > start
    ]


def _chunks(
    now: dt.datetime, until: dt.datetime, price: float, slots: Iterable[RateSlot]
) -> list[tuple[dt.datetime, float, float]]:
    """(start, seconds, price) pieces of at most 30 minutes from now to until.

    Time without a published price is assumed to cost what it costs now.
    """
    slots = list(slots)
    out = []
    start = now
    while start < until:
        end = min(start + CHUNK, until)
        cost = price
        for slot in slots:
            if slot.start <= start < slot.end:
                end = min(end, slot.end)
                if start != now:
                    cost = slot.price
                break
            if start < slot.start < end:
                end = slot.start
        out.append((start, (end - start).total_seconds(), cost))
        start = end
    return out


def run_now(
    now: dt.datetime, price: float, job: Job, slots: Iterable[RateSlot], settings: PriceSettings
) -> str | None:
    """Reason this job has to run now, or None if it can wait (or is lost).

    Aims for the timeout (full bonus, not reassigned) and falls back to the
    deadline (base credit). Within that window the cheapest time is used, and
    among equal prices the latest, so a negative price has a chance to come.
    """
    slots = [s for s in slots if s.end > now]
    for label, limit in (("timeout", job.timeout), ("deadline", job.deadline)):
        if limit is None:
            continue
        def usable(until: dt.datetime) -> list[tuple[dt.datetime, float, float]]:
            return [
                c
                for c in _chunks(now, until, price, slots)
                if settings.max_price <= 0 or c[2] <= settings.max_price
            ]

        until = limit - dt.timedelta(seconds=settings.margin_s)
        covering = [s for s in slots if s.end >= until]
        if settings.max_price > 0 and all(s.estimated for s in covering):
            until -= ESTIMATE_PAD if covering else UNPUBLISHED_PAD
        chunks = usable(until)
        if sum(c[1] for c in chunks) < job.remaining_s:
            # Inside the safety margin but still possible: don't give up on it
            if sum(c[1] for c in usable(limit)) >= job.remaining_s:
                return f"last chance to meet the {label}"
            continue
        needed = job.remaining_s
        for start, seconds, _cost in sorted(chunks, key=lambda c: (c[2], -c[0].timestamp())):
            if needed <= 0:
                break
            if start == now:
                return f"cheapest time left to meet the {label}"
            needed -= seconds
        return None
    return None


def decide(
    now: dt.datetime,
    price: float | None,
    jobs: list[Job],
    slots: Iterable[RateSlot],
    settings: PriceSettings,
) -> Decision:
    """fold / finish / pause for one machine."""
    if price is None:
        return Decision(STATE_PAUSE, "price unavailable")
    shown = f"{price:.2f} p/kWh"
    if price < settings.below:
        return Decision(STATE_FOLD, f"price {shown} is below {settings.below:g} p")
    if not jobs:
        return Decision(STATE_PAUSE, f"price {shown}, no work unit to finish")
    if settings.mode == PRICE_MODE_PAUSE:
        return Decision(STATE_PAUSE, f"price {shown}, saved for the next cheap spell")
    if settings.max_price > 0 and price > settings.max_price:
        return Decision(STATE_PAUSE, f"price {shown} is over the {settings.max_price:g} p limit")
    if settings.mode == PRICE_MODE_FINISH:
        return Decision(STATE_FINISH, f"price {shown}, finishing the work unit")
    if all(j.remaining_s <= NEARLY_DONE_S for j in jobs):
        return Decision(STATE_FINISH, f"price {shown}, work unit nearly done")
    slots = list(slots)
    for job in jobs:
        if reason := run_now(now, price, job, slots, settings):
            return Decision(STATE_FINISH, f"price {shown}, {reason}")
    if all(j.deadline and now + dt.timedelta(seconds=j.remaining_s) > j.deadline for j in jobs):
        return Decision(STATE_PAUSE, f"price {shown}, work unit can no longer make its deadline")
    return Decision(STATE_PAUSE, f"price {shown}, paused with progress saved")


class PriceController:
    """Edge triggered wrapper: remembers the last decision and ETAs."""

    def __init__(self) -> None:
        self.command: str | None = None  # last decision acted on
        self.reason = ""
        self.price: float | None = None
        self.committed: float | None = None  # price a finish was started at
        self.upload_since: float | None = None

    def update(self, decision: Decision, price: float | None, mode: str, max_price: float) -> Decision:
        """Keep a started finish going unless it gets more expensive.

        Without this, a slightly shorter ETA would pause it again.
        """
        if (
            decision.command == STATE_PAUSE
            and self.command == STATE_FINISH
            and mode != PRICE_MODE_PAUSE
            and price is not None
            and self.committed is not None
            and price <= self.committed
            and (max_price <= 0 or price <= max_price)
        ):
            decision = Decision(STATE_FINISH, f"price {price:.2f} p/kWh, finishing the work unit")
        if decision.command != STATE_FINISH:
            self.committed = None
        elif self.committed is None:
            self.committed = price
        self.price = price
        self.reason = decision.reason
        return decision


def remaining_seconds(
    progress: float, eta_s: int | None, running: bool, seen: tuple[float, float] | None
) -> float:
    """Time a unit still needs. ``seen`` = (eta, progress %) when last running."""
    if running and eta_s:
        return float(eta_s)
    left = max(0.0, 100.0 - progress)
    if seen and seen[1] < 100:
        return seen[0] * min(1.0, left / (100.0 - seen[1]))
    if eta_s:
        return float(eta_s)
    return ASSUMED_UNIT_S * left / 100.0
