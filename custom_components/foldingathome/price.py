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
# While the price is unchanged, don't swap between pause and finish more often
# than this: the client's ETA wanders
MIN_SWITCH_S = 15 * 60
# A block already being run is kept unless another is this much cheaper (p/kWh)
KEEP_GOING_P = 2.0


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
    urgent: bool = False  # must not be held back
    planned: dt.datetime | None = None  # when the chosen block starts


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


def cheapest_block(
    chunks: list[tuple[dt.datetime, float, float]], needed: float, below: float,
    *, contiguous: bool = False,
) -> tuple[int | None, float, float]:
    """(start index, its cost, cost of starting with the first chunk).

    The block is one run of consecutive usable chunks, so the unit is not
    stopped and started. Cheap chunks (under ``below``) before it are folded
    anyway, so they shorten it. Index None = those alone are enough. Among
    equal costs the latest block wins, so a negative price has a chance.
    With contiguous=True, gaps in wall-clock time break the paid block;
    an infinite cost means no such block can finish the work in time.
    """
    secs, cost = [0.0], [0.0]
    for _start, seconds, price in chunks:
        secs.append(secs[-1] + seconds)
        cost.append(cost[-1] + seconds * price)
    best: tuple[int | None, float] | None = None
    first = math.inf if contiguous else 0.0
    cheap_secs = cheap_cost = 0.0
    end = 0
    for i, (start, seconds, price) in enumerate(chunks):
        left = needed - cheap_secs
        if left <= 0:
            if best is None or cheap_cost <= best[1] + 1e-6:
                best = (None, cheap_cost)
            break
        end = max(end, i)
        while end < len(chunks) and secs[end + 1] - secs[i] < left - 1e-6:
            end += 1
        if end == len(chunks):
            break
        total = cheap_cost + cost[end] - cost[i] + (left - (secs[end] - secs[i])) * chunks[end][2]
        # Filtering out over-cap chunks leaves gaps. The prefix duration
        # is less than the elapsed wall-clock time if this block crosses one.
        if not contiguous or start + dt.timedelta(seconds=secs[end] - secs[i]) == chunks[end][0]:
            if i == 0:
                first = total
            if best is None or total <= best[1] + 1e-6:
                best = (i, total)
        if price < below:
            cheap_secs += seconds
            cheap_cost += seconds * price
    if best is None:  # only the cheap time plus nothing else fits
        return None, math.inf if contiguous else cheap_cost, first
    return best[0], best[1], first


def run_now(
    now: dt.datetime,
    price: float,
    job: Job,
    slots: Iterable[RateSlot],
    settings: PriceSettings,
    running: bool = False,
) -> tuple[str | None, dt.datetime | None]:
    """(reason to run now or None, start of the block chosen).

    Aims for the timeout (full bonus, not reassigned) within the price limit,
    then for the deadline. A unit past its deadline is wasted, so the deadline
    overrides the price limit.
    """
    slots = [s for s in slots if s.end > now]
    margin = dt.timedelta(seconds=settings.margin_s)
    for label, limit in (("timeout", job.timeout), ("deadline", job.deadline)):
        if limit is None:
            continue
        caps = [settings.max_price] if settings.max_price > 0 else [0.0]
        if label == "deadline" and settings.max_price > 0:
            caps.append(0.0)  # 0 = any price
        for cap in caps:

            def usable(until: dt.datetime) -> list[tuple[dt.datetime, float, float]]:
                return [c for c in _chunks(now, until, price, slots) if cap <= 0 or c[2] <= cap]

            until = limit - margin
            covering = [s for s in slots if s.end >= until]
            if settings.max_price > 0 and all(s.estimated for s in covering):
                until -= ESTIMATE_PAD if covering else UNPUBLISHED_PAD
            chunks = usable(until)
            if sum(c[1] for c in chunks) < job.remaining_s:
                # Inside the safety margin but still possible: don't give up on it
                if sum(c[1] for c in usable(limit)) >= job.remaining_s:
                    return f"last chance to meet the {label}", now
                continue
            # Prefer one uninterrupted paid run, even if split cheap slots
            # would cost less. Only split if needed to meet this time limit.
            index, best, first = cheapest_block(
                chunks, job.remaining_s, settings.below, contiguous=True
            )
            if math.isinf(best):
                index, best, first = cheapest_block(chunks, job.remaining_s, settings.below)
            if index is None:
                return None, None
            starts_now = chunks[index][0] == now
            keep = (
                running
                and slots
                and chunks[0][0] == now
                and first <= best + KEEP_GOING_P * job.remaining_s
            )
            if starts_now or keep:
                return f"cheapest block to meet the {label}", now
            return None, chunks[index][0]
    return None, None


def decide(
    now: dt.datetime,
    price: float | None,
    jobs: list[Job],
    slots: Iterable[RateSlot],
    settings: PriceSettings,
    running: bool = False,
) -> Decision:
    """fold / finish / pause for one machine."""
    if price is None:
        return Decision(STATE_PAUSE, "price unavailable", urgent=True)
    shown = f"{price:.2f} p/kWh"
    if price < settings.below:
        return Decision(STATE_FOLD, f"price {shown} is below {settings.below:g} p", urgent=True)
    if not jobs:
        return Decision(STATE_PAUSE, f"price {shown}, no work unit to finish")
    if settings.mode == PRICE_MODE_PAUSE:
        return Decision(STATE_PAUSE, f"price {shown}, saved for the next cheap spell", urgent=True)
    slots = list(slots)
    over = settings.max_price > 0 and price > settings.max_price
    planned = []
    for job in jobs:
        reason, start = run_now(now, price, job, slots, settings, running)
        # Over the limit only the deadline counts
        if reason and (not over or reason.endswith("deadline")):
            return Decision(STATE_FINISH, f"price {shown}, {reason}", urgent=True, planned=start)
        if start and start > now:
            planned.append(start)
    plan = min(planned, default=None)
    if over:
        return Decision(
            STATE_PAUSE,
            f"price {shown} is over the {settings.max_price:g} p limit",
            urgent=True,
            planned=plan,
        )
    if settings.mode == PRICE_MODE_FINISH:
        return Decision(STATE_FINISH, f"price {shown}, finishing the work unit", urgent=True)
    if all(j.remaining_s <= NEARLY_DONE_S for j in jobs):
        return Decision(STATE_FINISH, f"price {shown}, work unit nearly done")
    if all(j.deadline and now + dt.timedelta(seconds=j.remaining_s) > j.deadline for j in jobs):
        return Decision(STATE_PAUSE, f"price {shown}, work unit can no longer make its deadline")
    return Decision(STATE_PAUSE, f"price {shown}, paused with progress saved", planned=plan)


class PriceController:
    """Edge triggered wrapper: remembers the last decision and ETAs."""

    def __init__(self) -> None:
        self.command: str | None = None  # last decision acted on
        self.reason = ""
        self.price: float | None = None
        self.committed: float | None = None  # price a finish was started at
        self.upload_since: float | None = None
        self.sent_at: float | None = None  # when the last command went out
        self.sent_price: float | None = None
        self.planned: dt.datetime | None = None

    def holds(self, decision: Decision, price: float | None, clock: float) -> bool:
        """True to sit on a pause/finish swap that only a wobbling ETA caused."""
        swap = {self.command, decision.command} == {STATE_PAUSE, STATE_FINISH}
        return (
            swap
            and not decision.urgent
            and price == self.sent_price
            and self.sent_at is not None
            and clock - self.sent_at < MIN_SWITCH_S
        )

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
        self.planned = decision.planned
        return decision


def remaining_seconds(
    progress: float, eta_s: int | None, running: bool, seen: tuple[float, float] | None
) -> float:
    """Time a unit still needs. ``seen`` = (eta, progress %) when last running."""
    if running and eta_s:
        return float(eta_s)
    left = max(0.0, 100.0 - progress)
    if seen and seen[1] < 100:
        return seen[0] * left / (100.0 - seen[1])
    if eta_s:
        return float(eta_s)
    return ASSUMED_UNIT_S * left / 100.0
