"""Electricity price controller (negative / cheap price folding).

While the price is below the "fold below" level a machine folds. Once it is
not, the work unit it already has is either paused (the client keeps its
checkpoint) or finished, depending on how long it still needs, its timeout and
deadline, and what electricity costs between now and then.

Pure logic, no Home Assistant imports. Prices are in pence per kWh.
"""

from __future__ import annotations

import datetime as dt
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


@dataclass(frozen=True)
class RateSlot:
    """A published future price."""

    start: dt.datetime
    end: dt.datetime
    price: float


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
    unit = (unit or "").strip().lower()
    if unit.startswith(("p/", "pence")) or unit == "p":
        return number
    return number * 100


def parse_rates(rates: Any) -> list[RateSlot]:
    """The ``rates`` attribute of the Octopus Energy rate entities (GBP/kWh)."""
    out: list[RateSlot] = []
    for item in rates if isinstance(rates, list) else []:
        try:
            start, end = (
                v if isinstance(v, dt.datetime) else dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
                for v in (item["start"], item["end"])
            )
            price = float(item["value_inc_vat"]) * 100
        except (KeyError, TypeError, ValueError):
            continue
        if start.tzinfo and end.tzinfo and end > start:
            out.append(RateSlot(start, end, price))
    return sorted(out, key=lambda s: s.start)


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
    for label, limit in (("timeout", job.timeout), ("deadline", job.deadline)):
        if limit is None:
            continue
        chunks = [
            c
            for c in _chunks(now, limit - dt.timedelta(seconds=settings.margin_s), price, slots)
            if settings.max_price <= 0 or c[2] <= settings.max_price
        ]
        if sum(c[1] for c in chunks) < job.remaining_s:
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
