"""Negative / cheap electricity price control."""

from __future__ import annotations

import datetime as dt

from homeassistant.core import HomeAssistant

from custom_components.foldingathome.price import (
    Job,
    PriceController,
    PriceSettings,
    RateSlot,
    decide,
    parse_forecast,
    parse_rates,
    price_pence,
    remaining_seconds,
)

from .fah_cloud_mock import MockCloud
from .test_integration import _eid, _login, _wait

NOW = dt.datetime(2026, 12, 28, 17, 0, tzinfo=dt.UTC)
H = dt.timedelta(hours=1)


def _cfg(**kw) -> PriceSettings:
    return PriceSettings(**{"below": 0, "max_price": 30, "mode": "smart", "margin_s": 1800, **kw})


def _job(hours, timeout_h=24, deadline_h=48) -> Job:
    return Job(hours * 3600, NOW + timeout_h * H, NOW + deadline_h * H)


def _slot(start_h, end_h, price) -> RateSlot:
    return RateSlot(NOW + start_h * H, NOW + end_h * H, price)


def test_negative_price_folds():
    assert decide(NOW, -0.5, [], [], _cfg()).command == "fold"
    assert decide(NOW, 0.0, [_job(2)], [], _cfg()).command == "pause"  # zero is not negative


def test_pause_when_there_is_time_to_spare():
    assert decide(NOW, 20, [_job(2)], [], _cfg()).command == "pause"
    assert decide(NOW, 20, [], [], _cfg()).command == "pause"  # no new work at full price


def test_finish_only_when_the_timeout_needs_it():
    assert decide(NOW, 20, [_job(2, timeout_h=2.5)], [], _cfg()).command == "finish"
    assert decide(NOW, 20, [_job(2, timeout_h=8)], [], _cfg()).command == "pause"
    # no published prices: keep 4 h spare in case a peak over the limit comes
    assert decide(NOW, 20, [_job(2, timeout_h=6)], [], _cfg()).command == "finish"
    assert decide(NOW, 20, [_job(2, timeout_h=6)], [], _cfg(max_price=0)).command == "pause"
    # timeout already unreachable: aim for the deadline instead
    d = decide(NOW, 20, [_job(2, timeout_h=1, deadline_h=2.5)], [], _cfg())
    assert d.command == "finish" and "deadline" in d.reason
    d = decide(NOW, 20, [_job(5, timeout_h=1, deadline_h=2)], [], _cfg())
    assert d.command == "pause" and "deadline" in d.reason


def test_inside_the_margin_still_runs():
    assert decide(NOW, 20, [_job(2, timeout_h=2.2)], [], _cfg()).command == "finish"


def test_price_limit_wins_over_timeout_but_not_deadline():
    # missing only the timeout: respect the limit
    assert decide(NOW, 35, [_job(2, timeout_h=2.5, deadline_h=40)], [], _cfg()).command == "pause"
    assert decide(NOW, 35, [_job(2, 2.5, 40)], [], _cfg(max_price=0)).command == "finish"
    # past the deadline the work is wasted: run whatever it costs
    for mode in ("smart", "finish"):
        d = decide(NOW, 35, [_job(2, 2.5, 2.5)], [], _cfg(mode=mode))
        assert d.command == "finish" and "deadline" in d.reason
    assert decide(NOW, 35, [_job(2, 2.5, 2.5)], [], _cfg(mode="pause")).command == "pause"
    # already hopeless: don't burn expensive power on it
    assert decide(NOW, 35, [_job(5, 1, 2)], [], _cfg()).command == "pause"


def test_wobbling_eta_does_not_spam_commands():
    c = PriceController()
    c.command, c.sent_price, c.sent_at = "pause", 20, 1000
    nearly = decide(NOW, 20, [_job(0.1)], [], _cfg())
    assert nearly.command == "finish"
    assert c.holds(nearly, 20, 1000 + 60)
    assert not c.holds(nearly, 20, 1000 + 16 * 60)
    assert not c.holds(nearly, 21, 1000 + 60)  # the price moved
    assert not c.holds(decide(NOW, -1, [], [], _cfg()), -1, 1000 + 60)


def test_uses_the_cheapest_published_time():
    job = _job(2, timeout_h=10)
    cheaper_later = [_slot(0, 4, 20), _slot(4, 6, -1), _slot(6, 12, 25)]
    assert decide(NOW, 20, [job], cheaper_later, _cfg()).command == "pause"
    dearer_later = [_slot(0, 2.5, 5), _slot(2.5, 12, 25)]
    assert decide(NOW, 5, [job], dearer_later, _cfg()).command == "pause"  # 16:30-18:30 is just as cheap
    assert decide(NOW + 0.5 * H, 5, [job], dearer_later, _cfg()).command == "finish"
    # published prices above the limit can't be used: run before the peak
    peak = [_slot(0, 2, 20), _slot(2, 12, 40)]
    assert decide(NOW, 20, [_job(2, timeout_h=10, deadline_h=10)], peak, _cfg()).command == "finish"


def test_modes_and_edge_cases():
    urgent = [_job(2, timeout_h=2.5)]
    assert decide(NOW, 20, urgent, [], _cfg(mode="pause")).command == "pause"
    assert decide(NOW, 20, [_job(2)], [], _cfg(mode="finish")).command == "finish"
    assert decide(NOW, 20, [_job(0.1)], [], _cfg()).command == "finish"  # nearly done
    assert decide(NOW, None, [_job(2)], [], _cfg()).command == "pause"


def test_started_finish_is_not_interrupted_unless_dearer():
    c = PriceController()
    c.command = c.update(decide(NOW, 20, [_job(2, 2.5)], [], _cfg()), 20, "smart", 30).command
    pause = decide(NOW, 20, [_job(1)], [], _cfg())
    assert c.update(pause, 20, "smart", 30).command == "finish"
    assert c.update(decide(NOW, 25, [_job(1)], [], _cfg()), 25, "smart", 30).command == "pause"


def test_units_and_rates():
    assert price_pence("-0.0123", "GBP/kWh") == -1.23
    assert price_pence("4.5", "p/kWh") == 4.5
    assert price_pence("4.5", "ct/kWh") == 4.5
    assert price_pence("-20", "EUR/MWh") == -2
    assert price_pence("unavailable", "GBP/kWh") is None
    slots = parse_rates(
        [
            {"start": NOW + H, "end": NOW + 2 * H, "value_inc_vat": 0.2},
            {"start": "2026-12-28T17:00:00Z", "end": "2026-12-28T18:00:00Z", "value_inc_vat": -0.01},
            {"start": "junk"},
        ]
    )
    assert [s.price for s in slots] == [-1.0, 20.0]
    assert remaining_seconds(50, 3600, True, None) == 3600
    assert remaining_seconds(50, None, False, (3600, 50)) == 3600
    assert remaining_seconds(75, None, False, (3600, 50)) == 1800
    assert remaining_seconds(40, None, False, (3600, 50)) == 4320
    assert remaining_seconds(50, None, False, None) == 3 * 3600


async def test_price_control_end_to_end(hass: HomeAssistant, cloud: MockCloud) -> None:
    rig1, rig2 = list(cloud.machines.values())
    for m in (rig1, rig2):
        m.state["groups"][""]["config"]["paused"] = True

    def price(value: str) -> None:
        hass.states.async_set("sensor.rate", value, {"unit_of_measurement": "GBP/kWh"})

    def paused() -> list[bool]:
        return [m.state["groups"][""]["config"]["paused"] for m in (rig1, rig2)]

    price("0.20")
    entry = await _login(hass)
    await _wait(lambda: rig1.sessions and rig2.sessions)
    await hass.async_block_till_done()

    # options flow: one setting for every machine is the default
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "price"})
    assert result["step_id"] == "price"
    result = await flow.async_configure(result["flow_id"], {"price_enabled": True})
    assert result["errors"] == {"price_entity": "price_required"}
    result = await flow.async_configure(
        result["flow_id"], {"price_enabled": True, "price_entity": "sensor.rate", "all_machines": False}
    )
    assert result["errors"] == {"machines": "machines_required"}
    result = await flow.async_configure(
        result["flow_id"], {"price_enabled": True, "price_entity": "sensor.rate", "all_machines": True}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    status = _eid(hass, "sensor", f"{rig2.id}_price_status")
    assert hass.states.get(status).state == "paused"
    assert paused() == [True, True]

    price("-0.02")
    await _wait(lambda: paused() == [False, False])
    await _wait(lambda: hass.states.get(status).state == "folding_cheap")
    assert hass.states.get(status).attributes["price_p_per_kwh"] == -2.0

    # positive again: the units have hours to spare before their timeouts
    price("0.20")
    await _wait(lambda: paused() == [True, True])

    # "finish" mode from the entity
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": _eid(hass, "select", f"{rig1.id}_price_mode"), "option": "finish"},
        blocking=True,
    )
    await _wait(lambda: rig1.state["groups"][""]["config"]["finish"] is True)
    # the real client's "finish" leaves a paused machine paused: it must resume
    assert rig1.state["groups"][""]["config"]["paused"] is False

    coord = entry.runtime_data

    async def switch(unique_id: str, on: bool) -> None:
        await hass.services.async_call(
            "switch",
            "turn_on" if on else "turn_off",
            {"entity_id": _eid(hass, "switch", unique_id)},
            blocking=True,
        )
        await hass.async_block_till_done()

    def enabled() -> list[bool]:
        return [coord.machine_options(m.id)["price_enabled"] for m in (rig1, rig2)]

    # shared: one machine's switch is everyone's
    await switch(f"{rig2.id}_price_control", False)
    assert enabled() == [False, False]
    await switch(f"{rig2.id}_price_control", True)
    assert enabled() == [True, True]
    # separate: each machine keeps what it had, then differs
    await switch(f"{coord.account_id}_price_all", False)
    assert enabled() == [True, True]
    await switch(f"{rig2.id}_price_control", False)
    assert enabled() == [True, False]
    assert hass.states.get(status).state == "disabled"
    await switch(f"{coord.account_id}_price_all", True)
    assert enabled() == [True, True]


async def test_upload_is_not_cut_off_and_stale_price_ignored(
    hass: HomeAssistant, cloud: MockCloud
) -> None:
    rig1, rig2 = list(cloud.machines.values())
    for unit in rig1.state["units"]:
        unit["state"] = "UPLOAD"
    old = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=3)).isoformat()
    hass.states.async_set("sensor.rate", "0.20", {"unit_of_measurement": "GBP/kWh"})
    hass.states.async_set("sensor.old", "-0.1", {"unit_of_measurement": "GBP/kWh", "end": old})
    entry = await _login(hass)
    await _wait(lambda: rig1.sessions and rig2.sessions)
    await hass.async_block_till_done()
    coord = entry.runtime_data
    coord.async_set_price_all(False)
    coord.async_update_machine_options(rig1.id, {"price_enabled": True, "price_entity": "sensor.rate"})
    coord.async_update_machine_options(rig2.id, {"price_enabled": True, "price_entity": "sensor.old"})
    await hass.async_block_till_done()
    assert rig1.state["groups"][""]["config"]["paused"] is False  # still uploading
    assert coord.price_status(rig2.id) == "price_unavailable"  # not "negative"


def test_predbat_forecast():
    # repeated values are left out by Predbat: a price lasts until the next one
    slots = parse_forecast(
        {
            "2026-12-28T17:00:00+0000": 20.0,
            "2026-12-28T20:00:00+0000": -2.0,
            "2026-12-28T21:00:00+0000": 18.0,
            "2026-12-29T12:00:00+0000": 18.0,
            "junk": 1,
        },
        "p",
    )
    assert [(s.price, (s.end - s.start) / H) for s in slots] == [(20, 3), (-2, 1), (18, 15), (18, 0.5)]
    assert all(s.estimated for s in slots)
    assert parse_forecast(None, "p") == []
    # the negative hour Predbat expects is enough to finish in: wait for it
    assert decide(NOW, 20, [_job(1, timeout_h=12)], slots, _cfg()).command == "pause"
    # only estimates reach the timeout: 2 h spare, not 4
    assert decide(NOW, 20, [_job(2, timeout_h=5)], slots, _cfg()).command == "pause"
    assert decide(NOW, 20, [_job(2, timeout_h=4)], slots, _cfg()).command == "finish"


def test_finishes_in_the_cheapest_single_block():
    # two cheap but separate half hours lose to one cheap continuous hour
    slots = [
        _slot(0, 1, 20), _slot(1, 1.5, 1), _slot(1.5, 2, 30), _slot(2, 2.5, 1),
        _slot(2.5, 5, 30), _slot(5, 6, 4), _slot(6, 12, 30),
    ]
    d = decide(NOW, 20, [_job(1, timeout_h=10)], slots, _cfg())
    assert d.command == "pause" and d.planned == NOW + 5 * H
    assert decide(NOW + 5 * H, 4, [_job(1, timeout_h=10)], slots, _cfg()).command == "finish"
    # part way through, a slightly cheaper block later doesn't stop it
    later = [_slot(0, 1, 5), _slot(1, 3, 20), _slot(3, 4, 4), _slot(4, 12, 20)]
    assert decide(NOW, 5, [_job(1, 10)], later, _cfg()).command == "pause"
    assert decide(NOW, 5, [_job(1, 10)], later, _cfg(), running=True).command == "finish"


def test_smart_prefers_contiguous_before_timeout():
    # The two 1p slots are separated by over-cap peaks; there is a full
    # hour at 4p before the bonus timeout, so avoid the stop/restart.
    rates = [40, 1, 40, 1, 40, 4, 4]
    slots = [_slot(i / 2, (i + 1) / 2, p) for i, p in enumerate(rates)]
    d = decide(NOW, 40, [_job(1, 3.5, 4)], slots, _cfg(margin_s=0))
    assert d.command == "pause" and d.planned == NOW + 2.5 * H


def test_smart_splits_when_required_for_bonus_timeout():
    # No affordable continuous hour until after the timeout. Use the
    # two interrupted half-hours to retain the bonus, rather than wait.
    rates = [40, 20, 40, 20, 20, 20]
    slots = [_slot(i / 2, (i + 1) / 2, p) for i, p in enumerate(rates)]
    cfg = _cfg(margin_s=0)
    job = _job(1, 2, 3)
    d = decide(NOW, 40, [job], slots, cfg)
    assert d.command == "pause" and d.planned == NOW + 0.5 * H
    assert decide(NOW + 0.5 * H, 20, [job], slots, cfg).command == "finish"
    remaining = _job(0.5, 2, 3)
    d = decide(NOW + H, 40, [remaining], slots, cfg, running=True)
    assert d.command == "pause" and d.planned == NOW + 1.5 * H


def test_earlier_negative_time_shortens_contiguous_paid_block():
    rates = [40, -1, 40, 5, 40]
    slots = [_slot(i / 2, (i + 1) / 2, p) for i, p in enumerate(rates)]
    d = decide(NOW, 40, [_job(1, 2.5, 2.5)], slots, _cfg(margin_s=0))
    assert d.command == "pause" and d.planned == NOW + 1.5 * H


async def test_missing_gpu_eta_reaches_sensor_and_price_jobs(hass: HomeAssistant, cloud: MockCloud):
    from unittest.mock import patch

    rig = next(iter(cloud.machines.values()))
    gpu = rig.state["units"][1]
    gpu.pop("eta")
    gpu["wu_progress"] = 0.2
    with patch("custom_components.foldingathome.coordinator.monotonic", return_value=0):
        entry = await _login(hass)
        await _wait(lambda: rig.sessions)
        coord = entry.runtime_data
        await _wait(lambda: rig.id in coord.data)
        progress = _eid(hass, "sensor", f"{rig.id}_slot_|gpu:gpu:01:00:00_progress")
        eta = _eid(hass, "sensor", f"{rig.id}_slot_|gpu:gpu:01:00:00_eta")
        assert hass.states.get(progress).attributes["eta_seconds"] is None
        assert hass.states.get(eta).state == "unknown"

    with patch("custom_components.foldingathome.coordinator.monotonic", return_value=60):
        await rig.broadcast(["units", 1, "wu_progress", 0.3])
        await _wait(lambda: hass.states.get(progress).attributes["eta_seconds"] == 420)
        assert hass.states.get(eta).attributes["eta_source"] == "estimated"
        jobs = coord._price_jobs(coord.data[rig.id], rig.id)
        assert [job.remaining_s for job in jobs] == [4800, 420]
