# Copyright (c) 2026, Renaud Allard <renaud@allard.it>
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# 1. Redistributions of source code must retain the above copyright notice,
#    this list of conditions and the following disclaimer.
#
# 2. Redistributions in binary form must reproduce the above copyright notice,
#    this list of conditions and the following disclaimer in the documentation
#    and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE
# LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
# CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
# SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
# INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
# CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

"""Reading the gas meter out of a real recorder."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.energy.data import EnergyManager, async_get_manager
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_import_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError

from custom_components.be_gas_prices import backfill, gas_meter, providers
from custom_components.be_gas_prices.backfill import backfill_once_a_year, backfill_prices
from custom_components.be_gas_prices.const import (
    CONF_ANNUAL_CONSUMPTION_KWH,
    CONF_CARD_ARCHIVE,
    CONF_CONTRACT,
    CONF_CONTRACT_START_DATE,
    CONF_CONVERSION_FACTOR,
    CONF_CONVERSION_MODE,
    CONF_DSO,
    CONF_GAS_METER,
    CONF_PREVIOUS_CONTRACTS,
    CONF_REGION,
    CONF_SUPPLIER,
    CONVERSION_MANUAL,
    DOMAIN,
    DSO_ORES,
    REGION_WALLONIA,
    TIER_T1,
)
from custom_components.be_gas_prices.coordinator import GasCoordinator
from custom_components.be_gas_prices.issues import sync_issues
from custom_components.be_gas_prices.providers import engie
from custom_components.be_gas_prices.providers.base import ExtractorError, SupplierSnapshot
from tests import fixture_text
from tests.harness import (
    MockConfigEntry,
    async_wait_recording_done,
    do_adhoc_statistics,
)

# A test stopped by its timeout while a worker waits on the recorder hangs in
# its teardown and again at exit, so the thread method ends the process.
pytestmark = pytest.mark.timeout(method="thread")

METER = "sensor.gas_meter"


def _import(
    hass: HomeAssistant,
    unit: str,
    start: datetime,
    hours: int,
    per_hour: float,
    gap: tuple[datetime, datetime] | None = None,
) -> None:
    """``per_hour`` an hour from ``start``, with no row in the hours from
    ``gap[0]`` to ``gap[1]``: the first row back carries their gas, as the
    recorder resumes a total_increasing sum."""
    rows = [
        StatisticData(
            start=start + timedelta(hours=n),
            state=100.0 + per_hour * (n + 1),
            sum=per_hour * (n + 1),
        )
        for n in range(hours)
        if gap is None or not gap[0] <= start + timedelta(hours=n) < gap[1]
    ]
    async_import_statistics(
        hass,
        StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=None,
            source="recorder",
            statistic_id=METER,
            unit_class="volume" if unit in ("m³", "L") else None,
            unit_of_measurement=unit,
        ),
        rows,
    )


async def _zone(hass: HomeAssistant) -> None:
    await hass.config.async_set_time_zone("Europe/Brussels")


async def test_daily_consumption_in_cubic_metres(recorder_mock: Any, hass: HomeAssistant) -> None:
    await _zone(hass)
    start = dt_util.as_utc(dt_util.start_of_local_day(date(2026, 9, 1)))
    _import(hass, "m³", start, 48, 0.5)
    await async_wait_recording_done(hass)
    assert await gas_meter.statistic_kind(hass, METER) == "volume"
    days = await gas_meter.daily_changes(hass, METER, "volume", date(2026, 9, 1), date(2026, 9, 2))
    # The recorder counts the first imported hour's sum from zero, so the
    # first day holds all of its 24 half cubic metres.
    assert days[date(2026, 9, 1)] == pytest.approx(12.0)
    assert days[date(2026, 9, 2)] == pytest.approx(12.0)


async def test_the_days_read_end_with_the_last_day_asked(
    recorder_mock: Any, hass: HomeAssistant
) -> None:
    """A read to 2 September leaves the 3rd out, and a read to the 3rd, the
    day still running, holds its hours so far."""
    await _zone(hass)
    start = dt_util.as_utc(dt_util.start_of_local_day(date(2026, 9, 1)))
    _import(hass, "m³", start, 48 + 10, 0.5)
    await async_wait_recording_done(hass)
    days = await gas_meter.daily_changes(hass, METER, "volume", date(2026, 9, 1), date(2026, 9, 2))
    assert sorted(days) == [date(2026, 9, 1), date(2026, 9, 2)]
    days = await gas_meter.daily_changes(hass, METER, "volume", date(2026, 9, 2), date(2026, 9, 3))
    assert sorted(days) == [date(2026, 9, 2), date(2026, 9, 3)]
    assert days[date(2026, 9, 3)] == pytest.approx(5.0)


async def test_litres_are_converted_to_cubic_metres(
    recorder_mock: Any, hass: HomeAssistant
) -> None:
    await _zone(hass)
    start = dt_util.as_utc(dt_util.start_of_local_day(date(2026, 9, 1)))
    _import(hass, "L", start, 48, 500.0)
    await async_wait_recording_done(hass)
    days = await gas_meter.daily_changes(hass, METER, "volume", date(2026, 9, 2), date(2026, 9, 2))
    assert days[date(2026, 9, 2)] == pytest.approx(12.0)


async def test_a_meter_that_falls_counts_no_gas_that_day(
    recorder_mock: Any, hass: HomeAssistant
) -> None:
    """A meter replaced or re-based mid-day: its sum drops, and the day it
    drops on is a day of no gas, not gas flowing back to the network."""
    await _zone(hass)
    start = dt_util.as_utc(dt_util.start_of_local_day(date(2026, 9, 1)))
    sums = [0.5 * (n + 1) for n in range(24)]
    # On the second day the sum falls by 20 m3 at noon and climbs again.
    sums += [12.0 + 0.5 * (n + 1) - (20.0 if n >= 12 else 0.0) for n in range(24)]
    sums += [sums[-1] + 0.5 * (n + 1) for n in range(24)]
    async_import_statistics(
        hass,
        StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=None,
            source="recorder",
            statistic_id=METER,
            unit_class="volume",
            unit_of_measurement="m³",
        ),
        [
            StatisticData(start=start + timedelta(hours=n), state=100.0 + total, sum=total)
            for n, total in enumerate(sums)
        ],
    )
    await async_wait_recording_done(hass)
    changes = await gas_meter.daily_changes(
        hass, METER, "volume", date(2026, 9, 1), date(2026, 9, 3)
    )
    assert changes[date(2026, 9, 2)] < 0.0
    assert gas_meter.consumption(changes) == {
        date(2026, 9, 1): pytest.approx(12.0),
        date(2026, 9, 2): 0.0,
        date(2026, 9, 3): pytest.approx(12.0),
    }
    # By the hour the fall is kept, so the second day's hours add up to its
    # change before it is counted as none.
    day2 = start + timedelta(days=1)
    hours = await gas_meter.hourly_changes(hass, METER, "volume", day2, day2 + timedelta(days=1))
    assert len(hours) == 24
    assert hours[day2] == pytest.approx(0.5)
    assert hours[day2 + timedelta(hours=12)] == pytest.approx(-19.5)
    assert sum(hours.values()) == pytest.approx(-8.0)


async def _record_outage(
    hass: HomeAssistant,
    freezer: Any,
    reading: Callable[[int], float],
    down: set[int],
    purge_at: int | None = None,
    state_class: str = "total_increasing",
) -> None:
    """Five days from 5 January 2026 of a meter reading ``reading(hour)``
    each hour, unavailable on the days numbered in ``down``; the recorder
    purges all but the last day at hour ``purge_at``. A ``total`` meter
    starts its count over at each local midnight (``last_reset``)."""
    await _zone(hass)
    assert await async_setup_component(hass, "sensor", {})
    attributes = {
        "device_class": "gas",
        "state_class": state_class,
        "unit_of_measurement": "m³",
    }
    start = dt_util.as_utc(dt_util.start_of_local_day(date(2026, 1, 5)))
    for hour in range(5 * 24):
        slot = start + timedelta(hours=hour, minutes=55)
        freezer.move_to(slot + timedelta(seconds=30))
        state = "unavailable" if hour // 24 in down else str(reading(hour))
        if state_class == "total":
            day = date(2026, 1, 5) + timedelta(days=hour // 24)
            attributes["last_reset"] = dt_util.start_of_local_day(day).isoformat()
        hass.states.async_set(METER, state, attributes)
        await async_wait_recording_done(hass)
        freezer.move_to(slot + timedelta(minutes=5, seconds=10))
        do_adhoc_statistics(hass, start=slot)
        await async_wait_recording_done(hass)
        if hour == purge_at:
            await hass.services.async_call(
                "recorder", "purge", {"keep_days": 1, "repack": False}, blocking=True
            )
            await async_wait_recording_done(hass)
            await async_wait_recording_done(hass)
    assert gas_meter.carries_outages(hass, METER) is (state_class == "total_increasing")


async def test_an_outage_s_gas_lands_on_its_first_day_back(
    recorder_mock: Any, hass: HomeAssistant, freezer: Any
) -> None:
    """24 m3 a day, the meter unavailable through 6 and 7 January: the
    recorder resumes the sum from the last value it compiled, so 8 January
    holds the 48 m3 it missed, which spread_outages shares out again."""
    await _record_outage(hass, freezer, lambda hour: 5000.0 + hour, {1, 2})
    days = await gas_meter.daily_changes(hass, METER, "volume", date(2026, 1, 5), date(2026, 1, 9))
    # The 5th starts the sum at its first value; the 6th has a row for the
    # hour it went down in, the 7th none.
    assert days == {
        date(2026, 1, 5): pytest.approx(23.0),
        date(2026, 1, 6): 0.0,
        date(2026, 1, 8): pytest.approx(72.0),
        date(2026, 1, 9): pytest.approx(24.0),
    }
    spread = gas_meter.spread_outages(days, date(2026, 1, 5))
    assert spread[date(2026, 1, 7)] == pytest.approx(36.0)
    assert spread[date(2026, 1, 8)] == pytest.approx(36.0)
    assert sum(spread.values()) == pytest.approx(sum(days.values()))
    # Read from inside the outage, the first day back is measured against
    # the sum before the read and holds the outage whole, with no day on
    # record ahead of it to share it from: it is left out.
    late = await gas_meter.daily_changes(hass, METER, "volume", date(2026, 1, 7), date(2026, 1, 9))
    assert late == {date(2026, 1, 8): pytest.approx(72.0), date(2026, 1, 9): pytest.approx(24.0)}
    assert gas_meter.spread_outages(late, date(2026, 1, 7)) == {
        date(2026, 1, 9): pytest.approx(24.0)
    }


async def test_a_meter_that_stood_still_through_an_outage_reads_zero(
    recorder_mock: Any, hass: HomeAssistant, freezer: Any
) -> None:
    """The boiler off from the 6th on and the meter unavailable through the
    6th and the 7th: the first day back changes by exactly 0, which puts
    the day without rows on record at 0 rather than leaving it missing."""
    await _record_outage(hass, freezer, lambda hour: 5000.0 + min(hour, 23), {1, 2})
    days = await gas_meter.daily_changes(hass, METER, "volume", date(2026, 1, 5), date(2026, 1, 9))
    assert days == {
        date(2026, 1, 5): pytest.approx(23.0),
        date(2026, 1, 6): 0.0,
        date(2026, 1, 8): 0.0,
        date(2026, 1, 9): 0.0,
    }
    assert gas_meter.spread_outages(days, date(2026, 1, 5)) == {
        date(2026, 1, 5): pytest.approx(23.0),
        date(2026, 1, 6): 0.0,
        date(2026, 1, 7): 0.0,
        date(2026, 1, 8): 0.0,
        date(2026, 1, 9): 0.0,
    }


@pytest.mark.parametrize("noise", [-(2.0**-40), 2.0**-40])
async def test_a_change_a_float_step_off_zero_reads_zero(
    recorder_mock: Any, hass: HomeAssistant, noise: float
) -> None:
    """Hand readings with a sum apart from the reading, none from the 2nd
    to the 4th, and a day back that did not move but whose sum was worked
    out another way and lands a float step off the last one: it reads 0, so
    the days it was away are on record at 0 instead of missing behind a
    restarted sum."""
    await _zone(hass)
    start = dt_util.as_utc(dt_util.start_of_local_day(date(2026, 9, 1)))
    last = 7190.883
    reading = last + 100.0
    rows = [
        StatisticData(start=start + timedelta(hours=12), state=reading, sum=last),
        StatisticData(start=start + timedelta(days=4, hours=12), state=reading, sum=last + noise),
        StatisticData(
            start=start + timedelta(days=5, hours=12), state=reading + 3.0, sum=last + 3.0
        ),
    ]
    async_import_statistics(
        hass,
        StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=None,
            source="recorder",
            statistic_id=METER,
            unit_class="volume",
            unit_of_measurement="m³",
        ),
        rows,
    )
    await async_wait_recording_done(hass)
    days = await gas_meter.daily_changes(hass, METER, "volume", date(2026, 9, 1), date(2026, 9, 6))
    assert days[date(2026, 9, 5)] == 0.0
    assert gas_meter.spread_outages(days, date(2026, 9, 1)) == {
        date(2026, 9, 1): pytest.approx(last),
        **{date(2026, 9, n): 0.0 for n in range(2, 6)},
        date(2026, 9, 6): pytest.approx(3.0),
    }
    back = start + timedelta(days=4)
    hours = await gas_meter.hourly_changes(hass, METER, "volume", back, back + timedelta(days=1))
    assert hours == {start + timedelta(days=4, hours=12): 0.0}


@pytest.mark.parametrize(("offset", "kept"), [(0.0, False), (100.0, True)])
async def test_a_history_imported_with_the_reading_as_its_sum_bills_no_register(
    recorder_mock: Any, hass: HomeAssistant, offset: float, kept: bool
) -> None:
    """Hourly readings imported from 1 March with the meter's reading as the
    sum: the recorder measures the first row against 0, so its change is the
    whole register. It reads negative by the day and by the hour, as a sum
    started over, and the next ones read the gas they hold. A sum apart
    from the reading, as the recorder's own compile keeps, is a meter's
    first use and is kept."""
    await _zone(hass)
    start = dt_util.as_utc(dt_util.start_of_local_day(date(2026, 3, 1)))
    rows = [
        StatisticData(
            start=start + timedelta(hours=n),
            state=5000.0 + 0.5 * (n + 1) + offset,
            sum=5000.0 + 0.5 * (n + 1),
        )
        for n in range(48)
    ]
    async_import_statistics(
        hass,
        StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=None,
            source="recorder",
            statistic_id=METER,
            unit_class="volume",
            unit_of_measurement="m³",
        ),
        rows,
    )
    await async_wait_recording_done(hass)
    days = await gas_meter.daily_changes(hass, METER, "volume", date(2026, 2, 1), date(2026, 3, 2))
    sign = 1.0 if kept else -1.0
    assert days == {
        date(2026, 3, 1): pytest.approx(sign * 5012.0),
        date(2026, 3, 2): pytest.approx(12.0),
    }
    hours = await gas_meter.hourly_changes(hass, METER, "volume", start, start + timedelta(hours=3))
    assert hours == {
        start: pytest.approx(sign * 5000.5),
        start + timedelta(hours=1): pytest.approx(0.5),
        start + timedelta(hours=2): pytest.approx(0.5),
    }


async def test_readings_imported_weeks_apart_share_out_their_first_gap(
    recorder_mock: Any, hass: HomeAssistant
) -> None:
    """Hand readings of 1 m3 a day imported on the 1st and the 16th from
    1 November, the reading as the sum: the first reading bills none, and
    the gas up to the second is shared out from it, as every later gap is,
    so no day after the first goes missing."""
    await _zone(hass)
    readings = [date(2025, 11, 1), date(2025, 11, 16), date(2025, 12, 1), date(2025, 12, 16)]
    rows = []
    for day in readings:
        reading = 5000.0 + (day - readings[0]).days
        rows.append(
            StatisticData(
                start=dt_util.as_utc(dt_util.start_of_local_day(day)), state=reading, sum=reading
            )
        )
    async_import_statistics(
        hass,
        StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=None,
            source="recorder",
            statistic_id=METER,
            unit_class="volume",
            unit_of_measurement="m³",
        ),
        rows,
    )
    await async_wait_recording_done(hass)
    since = date(2025, 10, 15)
    days = await gas_meter.daily_changes(hass, METER, "volume", since, date(2025, 12, 31))
    assert gas_meter.consumption(days)[readings[0]] == 0.0
    spread = gas_meter.spread_outages(days, since)
    assert spread == {readings[0] + timedelta(days=n): pytest.approx(1.0) for n in range(1, 46)}


async def test_an_outage_past_the_purge_reads_negative_and_stays_missing(
    recorder_mock: Any, hass: HomeAssistant, freezer: Any
) -> None:
    """The meter away from the 6th to the 8th and the five-minute rows
    purged meanwhile: the recorder starts the sum over on the 9th, whose
    change is the new sum, 23 m3, less the old one, 5023 m3 with the first
    hour's 5000. That gas is lost, the day back counts none and the days
    before it stay missing."""

    def reading(hour: int) -> float:
        return (5000.0 if hour == 0 else 10000.0) + hour

    await _record_outage(hass, freezer, reading, {1, 2, 3}, purge_at=84)
    days = await gas_meter.daily_changes(hass, METER, "volume", date(2026, 1, 5), date(2026, 1, 9))
    assert days == {
        date(2026, 1, 5): pytest.approx(5023.0),
        date(2026, 1, 6): 0.0,
        date(2026, 1, 9): pytest.approx(-5000.0),
    }
    assert gas_meter.spread_outages(days, date(2026, 1, 5)) == {
        date(2026, 1, 5): pytest.approx(5023.0),
        date(2026, 1, 6): 0.0,
        date(2026, 1, 9): 0.0,
    }


async def test_a_meter_not_loaded_yet_is_judged_on_its_registry_entry(
    hass: HomeAssistant,
) -> None:
    """At startup the meter's integration may not have written a state yet:
    the class its registry entry kept says whether it carries an outage."""
    registry = er.async_get(hass)
    carrying = registry.async_get_or_create(
        "sensor", "dsmr", "gas", capabilities={"state_class": "total_increasing"}
    )
    cycling = registry.async_get_or_create(
        "sensor", "dsmr", "gas_cycle", capabilities={"state_class": "total"}
    )
    assert hass.states.get(carrying.entity_id) is None
    assert gas_meter.carries_outages(hass, carrying.entity_id)
    assert not gas_meter.carries_outages(hass, cycling.entity_id)
    assert not gas_meter.carries_outages(hass, "sensor.nowhere")
    # A state, once written, is what the meter says now.
    hass.states.async_set(carrying.entity_id, "1", {"state_class": "total"})
    assert not gas_meter.carries_outages(hass, carrying.entity_id)


async def test_a_unit_nothing_converts_is_refused(recorder_mock: Any, hass: HomeAssistant) -> None:
    await _zone(hass)
    start = dt_util.as_utc(dt_util.start_of_local_day(date(2026, 9, 1)))
    _import(hass, "l", start, 4, 1.0)
    await async_wait_recording_done(hass)
    with pytest.raises(gas_meter.RecorderUnavailable):
        await gas_meter.statistic_kind(hass, METER)


def _source(kind: str, statistic: str) -> dict[str, Any]:
    """A source of the Energy dashboard as Home Assistant stored it before
    2027.1."""
    return {
        "type": kind,
        "stat_energy_from": statistic,
        "stat_cost": None,
        "entity_energy_price": None,
        "number_energy_price": None,
    }


def _store_dashboard(hass_storage: dict[str, Any], sources: list[dict[str, Any]]) -> None:
    """Leave the Energy dashboard's settings on disk as 2026.2 stored them."""
    hass_storage["energy"] = {
        "version": 1,
        "minor_version": 2,
        "key": "energy",
        "data": {
            "energy_sources": sources,
            "device_consumption": [],
            "device_consumption_water": [],
        },
    }


@pytest.mark.parametrize(
    ("sources", "found"),
    [
        ([_source("gas", METER)], (METER, 1)),
        ([_source("water", "sensor.water"), _source("gas", METER)], (METER, 1)),
        (
            [
                _source("gas", METER),
                _source("water", "sensor.water"),
                _source("gas", "sensor.other_gas_meter"),
            ],
            (METER, 2),
        ),
        ([_source("water", "sensor.water")], (None, 0)),
        ([], (None, 0)),
        (None, (None, 0)),
    ],
)
async def test_the_stored_dashboard_names_the_gas_meter(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
    sources: list[dict[str, Any]] | None,
    found: tuple[str | None, int],
) -> None:
    """The settings a user has on disk, loaded and migrated by the Home
    Assistant the test runs on: 2027.1 moves them to another form. With no
    settings the dashboard was never set up. No case is worth a warning."""
    if sources is not None:
        _store_dashboard(hass_storage, sources)
    assert await gas_meter.discover_energy_gas_meter(hass) == found
    assert not [record for record in caplog.records if record.name == gas_meter.__name__]


def _loaded_with(prefs: Any) -> Any:
    """The energy manager loading ``prefs`` as its settings."""

    async def initialize(self: EnergyManager) -> None:
        self.data = prefs

    return patch.object(EnergyManager, "async_initialize", initialize)


async def test_only_a_gas_source_is_the_gas_meter_since_2027_1(hass: HomeAssistant) -> None:
    """Every meter has the same type there, so what it counts decides."""
    prefs = {
        "sources": [
            {"resource": "electricity", "type": "meter", "stat_energy_from": "sensor.grid"},
            {"resource": "electricity", "type": "production", "stat_energy_from": "sensor.pv"},
            {"resource": "water", "type": "meter", "stat_energy_from": "sensor.water"},
            {"resource": "heat", "type": "meter", "stat_energy_from": "sensor.heat"},
            {"resource": "gas", "type": "meter", "stat_energy_from": METER},
        ],
        "devices": [],
        "fixed_costs": [],
    }
    with _loaded_with(prefs):
        assert await gas_meter.discover_energy_gas_meter(hass) == (METER, 1)


async def test_a_dashboard_without_sources_is_no_fault_since_2027_1(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    with _loaded_with({"sources": [], "devices": [], "fixed_costs": []}):
        assert await gas_meter.discover_energy_gas_meter(hass) == (None, 0)
    assert not [record for record in caplog.records if record.name == gas_meter.__name__]


@pytest.mark.parametrize("prefs", [{"meters": []}, {"sources": None}, {"sources": {"a": {}}}])
async def test_dashboard_settings_in_an_unknown_form_are_reported(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, prefs: dict[str, Any]
) -> None:
    """They read as a dashboard without a gas meter, and nothing said why."""
    with _loaded_with(prefs):
        assert await gas_meter.discover_energy_gas_meter(hass) == (None, 0)
    assert "choose the gas meter in the entry's settings" in caplog.text


@pytest.mark.parametrize("error", [WriteError("No space left"), asyncio.CancelledError()])
@pytest.mark.parametrize(
    ("loads_again", "then", "loads"), [(True, (METER, 1), 2), (False, (None, 0), 1)]
)
async def test_an_energy_manager_that_failed_is_loaded_again(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    error: BaseException,
    loads_again: bool,
    then: tuple[str | None, int],
    loads: int,
) -> None:
    """On a full disk 2027.1 cannot store the dashboard's settings in their
    new form and fails to load them, which read as a dashboard without a gas
    meter until a restart. A load another integration gave up on ends
    cancelled, which failed every update until then. Before 2026.7 asking
    again would wait forever."""
    prefs = {"energy_sources": [_source("gas", METER)]}
    load = AsyncMock(side_effect=[error, SimpleNamespace(data=prefs)])
    with (
        patch("homeassistant.components.energy.async_get_manager", load),
        patch.object(gas_meter, "_LOADS_AGAIN", loads_again),
    ):
        assert await gas_meter.discover_energy_gas_meter(hass) == (None, 0)
        assert f"could not be loaded: {error!r}" in caplog.text
        assert await gas_meter.discover_energy_gas_meter(hass) == then
        assert await gas_meter.discover_energy_gas_meter(hass) == then
    assert load.await_count == loads


async def test_an_energy_manager_that_fails_late_is_loaded_again_at_once(
    hass: HomeAssistant,
) -> None:
    """One that fails after the tick stopped waiting costs no tick more."""
    failing = asyncio.Event()
    prefs = {"energy_sources": [_source("gas", METER)]}

    async def fail_late(hass: HomeAssistant) -> None:
        await failing.wait()
        raise WriteError("No space left")

    with (
        patch("homeassistant.components.energy.async_get_manager", fail_late),
        patch.object(gas_meter, "_ENERGY_MANAGER_TIMEOUT_S", 0.01),
        patch.object(gas_meter, "_LOADS_AGAIN", True),
    ):
        assert await gas_meter.discover_energy_gas_meter(hass) == (None, None)
        # Nor does a tick that comes while it still loads.
        assert await gas_meter.discover_energy_gas_meter(hass) == (None, None)
        failing.set()
        await asyncio.wait([hass.data[gas_meter._ENERGY_MANAGER_LOAD]], timeout=1)
        again = AsyncMock(return_value=SimpleNamespace(data=prefs))
        with patch("homeassistant.components.energy.async_get_manager", again):
            assert await gas_meter.discover_energy_gas_meter(hass) == (METER, 1)


async def test_home_assistant_loads_the_energy_manager_again(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """Through its own loader, which cannot do it before 2026.7: asked
    directly, it says whether the release under test can."""
    _store_dashboard(hass_storage, [_source("gas", METER)])
    initialize = EnergyManager.async_initialize
    failures = [WriteError("No space left")]

    async def fail_once(self: EnergyManager) -> None:
        if failures:
            raise failures.pop()
        await initialize(self)

    with patch.object(EnergyManager, "async_initialize", fail_once):
        assert await gas_meter.discover_energy_gas_meter(hass) == (None, 0)
        try:
            async with asyncio.timeout(0.5):
                await async_get_manager(hass)
        except TimeoutError:
            again: tuple[str | None, int] = (None, 0)
        else:
            again = (METER, 1)
        assert await gas_meter.discover_energy_gas_meter(hass) == again


async def test_a_shutdown_ends_the_load_of_the_energy_manager(hass: HomeAssistant) -> None:
    async def slow(hass: HomeAssistant) -> None:
        await asyncio.Event().wait()

    with (
        patch("homeassistant.components.energy.async_get_manager", slow),
        patch.object(gas_meter, "_ENERGY_MANAGER_TIMEOUT_S", 0.01),
    ):
        assert await gas_meter.discover_energy_gas_meter(hass) == (None, None)
        load = hass.data[gas_meter._ENERGY_MANAGER_LOAD]
        load.cancel()
        await asyncio.wait([load], timeout=1)
    assert load.cancelled()


async def test_a_slow_energy_manager_is_left_to_finish(hass: HomeAssistant) -> None:
    """A tick that stops waiting for the energy manager's first load does
    not cancel it: the load completes and the next tick finds the meter."""
    loaded = asyncio.Event()

    async def slow_initialize(self: EnergyManager) -> None:
        await loaded.wait()
        prefs: Any = {"energy_sources": [{"type": "gas", "stat_energy_from": METER}]}
        self.data = prefs

    with (
        patch.object(EnergyManager, "async_initialize", slow_initialize),
        patch.object(gas_meter, "_ENERGY_MANAGER_TIMEOUT_S", 0.01),
    ):
        assert await gas_meter.discover_energy_gas_meter(hass) == (None, None)
        loaded.set()
        manager = await asyncio.wait_for(async_get_manager(hass), timeout=1)
        assert manager.data is not None
        assert await gas_meter.discover_energy_gas_meter(hass) == (METER, 1)


async def test_a_slow_energy_manager_leaves_an_ignored_meter_card_alone(
    hass: HomeAssistant,
) -> None:
    """The tick that stops waiting for the energy manager does not know how
    many gas meters there are: it neither deletes the several-meters card
    the user ignored nor has the next tick create it afresh."""
    loaded = asyncio.Event()

    async def slow_initialize(self: EnergyManager) -> None:
        await loaded.wait()
        prefs: Any = {
            "energy_sources": [
                {"type": "gas", "stat_energy_from": METER},
                {"type": "gas", "stat_energy_from": "sensor.other_gas_meter"},
            ]
        }
        self.data = prefs

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Engie Flow",
        data={
            CONF_REGION: REGION_WALLONIA,
            CONF_DSO: DSO_ORES,
            CONF_SUPPLIER: "engie",
            CONF_CONTRACT: "engie_flow",
        },
    )
    entry.add_to_hass(hass)
    coordinator = GasCoordinator(hass, entry)
    issues = ir.async_get(hass)
    key = f"several_meters_{entry.entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        key,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="several_meters",
        translation_placeholders={"entry": "x", "supplier": "y", "count": "2"},
    )
    issues.async_ignore(DOMAIN, key, True)
    with (
        patch.object(EnergyManager, "async_initialize", slow_initialize),
        patch.object(gas_meter, "_ENERGY_MANAGER_TIMEOUT_S", 0.01),
    ):
        assert await coordinator._meter() is None
        sync_issues(hass, coordinator)
        loaded.set()
        await asyncio.wait_for(async_get_manager(hass), timeout=1)
        assert await coordinator._meter() == METER
        sync_issues(hass, coordinator)
    issue = issues.async_get_issue(DOMAIN, key)
    assert issue is not None and issue.dismissed_version is not None


def _card() -> SupplierSnapshot:
    return engie.parse_snapshot(
        "engie_flow", REGION_WALLONIA, fixture_text("engie", "G_FLOW_R_GREY_C_I_24_W_F_202609.pdf")
    )


@contextmanager
def _engie(
    card: SupplierSnapshot | None = None, fetch_for_month: AsyncMock | None = None
) -> Iterator[None]:
    """Engie serving the September card unless given another. The price
    and cost history a setup writes is left out: through a real recorder the
    prices are minutes of work, and the tests ask for each themselves."""
    stub = replace(
        engie.EXTRACTOR,
        fetch=AsyncMock(return_value=card or _card()),
        fetch_index=AsyncMock(return_value={"ZTPDAM": {"2026-08": 61.537}}),
        fetch_for_month=fetch_for_month,
    )
    with (
        patch.dict(providers.EXTRACTORS, {"engie": stub}),
        patch("custom_components.be_gas_prices.backfill_once_a_year", AsyncMock()),
        patch("custom_components.be_gas_prices.backfill_cost_once", AsyncMock()),
    ):
        yield


async def _setup_entry(
    hass: HomeAssistant,
    card: SupplierSnapshot | None = None,
    extra: dict[str, Any] | None = None,
    fetch_for_month: AsyncMock | None = None,
) -> MockConfigEntry:
    """An Engie Flow entry in Wallonia, on the September card unless given
    another, read from the meter (_engie)."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Engie Flow",
        data={
            CONF_REGION: REGION_WALLONIA,
            CONF_DSO: DSO_ORES,
            CONF_SUPPLIER: "engie",
            CONF_CONTRACT: "engie_flow",
            CONF_ANNUAL_CONSUMPTION_KWH: 17000.0,
            CONF_CONVERSION_MODE: CONVERSION_MANUAL,
            CONF_CONVERSION_FACTOR: 11.5,
            CONF_CARD_ARCHIVE: False,
            CONF_GAS_METER: METER,
            **(extra or {}),
        },
    )
    entry.add_to_hass(hass)
    with _engie(card, fetch_for_month):
        await hass.config_entries.async_setup(entry.entry_id)
        # Setup's own refresh reads no meter; the one that does runs after it.
        await hass.async_block_till_done(wait_background_tasks=True)
    return entry


@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_the_year_is_billed_from_the_meter(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    await _zone(hass)
    start = dt_util.as_utc(dt_util.start_of_local_day(date(2026, 9, 1)))
    # 1 m3 an hour from 1 September 00:00 to 15 September 10:00.
    hours = 14 * 24 + 10
    _import(hass, "m³", start, hours, 1.0)
    await async_wait_recording_done(hass)
    entry = await _setup_entry(hass)
    assert entry.state is ConfigEntryState.LOADED
    data = entry.runtime_data.data
    kwh = hours * 11.5
    assert data.ytd_kwh == pytest.approx(kwh)
    september = data.months[-1]
    assert september.month == "2026-09"
    assert september.kwh == pytest.approx(kwh)
    assert september.days == 15
    # Every month from January to August is billed too, with no gas and a
    # share of the year's fixed costs.
    assert [bill.month for bill in data.months][:2] == ["2026-01", "2026-02"]
    fixed_year = 50.0 + 140.93
    expected = (
        kwh * data.breakdown.all_in + fixed_year * (date(2026, 9, 15).timetuple().tm_yday) / 365
    )
    assert data.current_year_cost == pytest.approx(expected, rel=1e-6)
    state = hass.states.get("sensor.engie_flow_current_year_cost")
    assert state is not None and float(state.state) == pytest.approx(round(expected, 2), abs=0.01)


@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_the_price_history_is_written_hour_by_hour(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """From midnight to the last full hour, every hour at the month's price,
    per kWh and per m3 at the bill's factor."""
    await _zone(hass)
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data
    counts = await backfill_prices(hass, coordinator, date(2026, 9, 15))
    kwh, m3 = "sensor.engie_flow_current_price", "sensor.engie_flow_current_price_per_m3"
    assert counts[kwh] == counts[m3] == 10
    assert len(counts) == 5
    await async_wait_recording_done(hass)
    start = dt_util.as_utc(dt_util.start_of_local_day(date(2026, 9, 15)))
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, start, None, {kwh, m3}, "hour", None, {"mean"}
    )
    price = coordinator.data.breakdown.all_in
    assert [row["mean"] for row in stats[kwh]] == [pytest.approx(price)] * 10
    assert [row["mean"] for row in stats[m3]] == [pytest.approx(price * 11.5)] * 10
    assert stats[kwh][0]["start"] == start.timestamp()


@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_the_price_history_is_stamped_once_the_recorder_has_written_it(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """What the recorder still has queued is lost when Home Assistant stops:
    a run cut short there leaves no stamp, and the next one draws again."""
    await _zone(hass)
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data
    instance = get_instance(hass)
    waiting = asyncio.Event()

    async def busy() -> None:
        waiting.set()
        await asyncio.Event().wait()

    with (
        patch.object(coordinator, "window_start", return_value=date(2026, 9, 15)),
        patch.object(instance, "async_block_till_done", busy),
    ):
        run = hass.async_create_task(backfill_once_a_year(hass, coordinator))
        await asyncio.wait_for(waiting.wait(), 10)
        assert coordinator.backfill_stamp is None
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
    assert coordinator.backfill_stamp is None
    with patch.object(coordinator, "window_start", return_value=date(2026, 9, 15)):
        await backfill_once_a_year(hass, coordinator)
    assert coordinator.backfill_stamp is not None


@pytest.mark.parametrize("why", ["disabled", "excluded"])
@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_a_price_sensor_the_recorder_does_not_compile_gets_no_history(
    recorder_mock: Any,
    hass: HomeAssistant,
    enable_custom_integrations: None,
    monkeypatch: pytest.MonkeyPatch,
    why: str,
) -> None:
    """A price sensor the user disabled, or keeps out of the recorder, was
    written its hours all the same. It is left out, as the cost sensor is,
    and the others are written."""
    await _zone(hass)
    entry = await _setup_entry(hass)
    kwh, m3 = "sensor.engie_flow_current_price", "sensor.engie_flow_current_price_per_m3"
    if why == "disabled":
        er.async_get(hass).async_update_entity(m3, disabled_by=er.RegistryEntryDisabler.USER)
    else:
        monkeypatch.setattr(get_instance(hass), "entity_filter", lambda entity_id: entity_id != m3)
    counts = await backfill_prices(hass, entry.runtime_data, date(2026, 9, 15))
    assert counts[kwh] == 10
    assert m3 not in counts and len(counts) == 4
    await async_wait_recording_done(hass)
    start = dt_util.as_utc(dt_util.start_of_local_day(date(2026, 9, 15)))
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, start, None, {kwh, m3}, "hour", None, {"mean"}
    )
    assert len(stats[kwh]) == 10
    assert m3 not in stats


@pytest.mark.freeze_time("2026-01-01 10:30:00+01:00")
@pytest.mark.parametrize("held", [True, False])
async def test_a_month_before_the_window_is_priced_on_its_own_card(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None, held: bool
) -> None:
    """Asked from 31 December, the backfill prices December on December's
    card, fetched for it, and skips it where no card is found rather than
    drawing it at today's price."""
    await _zone(hass)
    card = _card()
    december = replace(
        card,
        energy=replace(card.energy, price=0.05),
        publication_label="2025-12",
        valid_until=date(2025, 12, 31),
    )
    months = AsyncMock(return_value=december if held else None)
    entry = await _setup_entry(hass, fetch_for_month=months)
    coordinator = entry.runtime_data
    months.reset_mock()
    sheet = AsyncMock()
    with patch(
        "custom_components.be_gas_prices.backfill.network_sheet.ensure_network_sheet", sheet
    ):
        counts = await backfill_prices(hass, coordinator, date(2025, 12, 31))
    assert [c.args[3] for c in months.await_args_list] == [date(2025, 12, 1)]
    # The tick reads this year's network sheet only: December's year is read
    # for a card that takes its network off one.
    assert [c.args[3] for c in sheet.await_args_list] == [2025]
    kwh = "sensor.engie_flow_current_price"
    assert counts[kwh] == (24 if held else 0) + 10
    await async_wait_recording_done(hass)
    start = dt_util.as_utc(dt_util.start_of_local_day(date(2025, 12, 31)))
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, start, None, {kwh}, "hour", None, {"mean"}
    )
    means = [row["mean"] for row in stats[kwh]]
    price = coordinator.data.breakdown.all_in
    assert means[-10:] == [pytest.approx(price)] * 10
    if held:
        # December 2025 is billed on that quarter's excise, which is below
        # January's on the 5 000 kWh above the first slice.
        excise = 5_000.0 / 17_000.0 * (0.0090782 - 0.0088971) * 1.06
        assert means[0] == pytest.approx(price - card.energy.price + 0.05 - excise)


@pytest.mark.freeze_time("2026-09-15 00:30:00+02:00")
async def test_a_backfill_with_no_hour_to_write_clears_nothing(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """Asked from today half an hour into it: no hour is compiled yet."""
    await _zone(hass)
    entry = await _setup_entry(hass)
    instance = get_instance(hass)
    with patch.object(instance, "async_clear_statistics") as cleared:
        counts = await backfill_prices(hass, entry.runtime_data, date(2026, 9, 15), clear=True)
    assert counts == {}
    cleared.assert_not_called()


@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_a_clear_deletes_only_what_is_written_again(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """A backfill that fails on the way keeps the history, which was deleted
    before anything was priced; so does a sensor it has no row for."""
    await _zone(hass)
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data
    kwh, m3 = "sensor.engie_flow_current_price", "sensor.engie_flow_current_price_per_m3"
    day = date(2026, 9, 14)
    start = dt_util.as_utc(dt_util.start_of_local_day(day))

    async def held() -> dict[str, int]:
        await async_wait_recording_done(hass)
        stats = await get_instance(hass).async_add_executor_job(
            statistics_during_period, hass, start, None, {kwh, m3}, "hour", None, {"mean"}
        )
        return {sid: len(rows) for sid, rows in stats.items()}

    await backfill_prices(hass, coordinator, day)
    assert await held() == {kwh: 34, m3: 34}
    with (
        patch.object(coordinator, "month_price", side_effect=RuntimeError),
        pytest.raises(RuntimeError),
    ):
        await backfill_prices(hass, coordinator, day, clear=True)
    assert await held() == {kwh: 34, m3: 34}
    priced = coordinator.month_price("2026-09", own_card=False)
    assert priced is not None
    with patch.object(coordinator, "month_price", return_value=(priced[0], None)):
        await backfill_prices(hass, coordinator, date(2026, 9, 15), clear=True)
    assert await held() == {kwh: 10, m3: 34}


async def _priced_hours(hass: HomeAssistant, day: date) -> int:
    """How many hours from ``day`` on the recorder holds a price of."""
    sid = "sensor.engie_flow_current_price"
    await async_wait_recording_done(hass)
    start = dt_util.as_utc(dt_util.start_of_local_day(day))
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, start, None, {sid}, "hour", None, {"mean"}
    )
    return len(stats[sid])


@pytest.mark.freeze_time("2026-01-01 10:30:00+01:00")
async def test_a_sensor_with_an_hour_left_out_is_not_cleared(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """December's card, held when its history was written, is not read when it
    is cleared: what the recorder held of December was gone for good."""
    await _zone(hass)
    december = replace(_card(), publication_label="2025-12", valid_until=date(2025, 12, 31))
    fetch_for_month = AsyncMock(return_value=december)
    entry = await _setup_entry(hass, fetch_for_month=fetch_for_month)
    coordinator = entry.runtime_data
    kwh, day = "sensor.engie_flow_current_price", date(2025, 12, 31)
    assert (await backfill_prices(hass, coordinator, day))[kwh] == 34
    coordinator._months._rows.clear()
    fetch_for_month.side_effect = ExtractorError("network error fetching engie: timeout")
    not_cleared: list[str] = []
    counts = await backfill_prices(hass, coordinator, day, clear=True, not_cleared=not_cleared)
    assert counts[kwh] == 10
    assert f"{kwh}: 24 of its 34 hours could not be priced" in not_cleared
    assert await _priced_hours(hass, day) == 34


@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
@pytest.mark.parametrize("asked", ["before_the_switch", "no_start_date", "the_day_of_the_switch"])
async def test_a_clear_keeps_the_hours_of_the_contract_before(
    recorder_mock: Any,
    hass: HomeAssistant,
    enable_custom_integrations: None,
    caplog: pytest.LogCaptureFixture,
    asked: str,
) -> None:
    """Asked from before a recorded switch, or from no day, it deleted the
    hours up to the switch and wrote none of them again."""
    await _zone(hass)
    period = {
        "region": "wallonia",
        CONF_SUPPLIER: "engie",
        CONF_CONTRACT: "engie_flow",
        CONF_DSO: DSO_ORES,
        "annual_consumption_kwh": 17_000.0,
        "conversion_mode": "manual",
        "conversion_factor": 11.5,
        "until": "2026-09-12",
    }
    entry = await _setup_entry(hass, extra={CONF_PREVIOUS_CONTRACTS: [period]})
    kwh, day = "sensor.engie_flow_current_price", date(2026, 9, 10)
    start = dt_util.as_utc(dt_util.start_of_local_day(day))
    async_import_statistics(
        hass,
        StatisticMetaData(
            mean_type=StatisticMeanType.ARITHMETIC,
            has_sum=False,
            name=None,
            source="recorder",
            statistic_id=kwh,
            unit_class=None,
            unit_of_measurement="EUR/kWh",
        ),
        [
            StatisticData(start=start + timedelta(hours=n), mean=9.0, min=9.0, max=9.0)
            for n in range(130)
        ],
    )
    assert await _priced_hours(hass, day) == 130
    data: dict[str, Any] = {"entry_id": entry.entry_id, "clear": True}
    if asked != "no_start_date":
        data["start_date"] = day if asked == "before_the_switch" else date(2026, 9, 13)
    answer = await hass.services.async_call(
        DOMAIN, "backfill_statistics", data, blocking=True, return_response=True
    )
    assert answer is not None
    rows = answer["rows"]
    assert isinstance(rows, dict) and rows[kwh] == 58
    if asked == "the_day_of_the_switch":
        # Nothing asked for is left out: cleared whole, as it says it does.
        assert "not_cleared" not in answer
        assert await _priced_hours(hass, day) == 58
        return
    # From 1 January, summer time from 29 March on.
    before, whole = (72, 130) if asked == "before_the_switch" else (6119, 6177)
    kept = f"{kwh}: {before} of its {whole} hours are an earlier contract's"
    not_cleared = answer["not_cleared"]
    assert isinstance(not_cleared, list) and kept in not_cleared
    assert f"price history not cleared, {kept}" in caplog.text
    assert await _priced_hours(hass, day) == 130


@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_an_hour_compiled_before_the_clear_is_written_again(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """Nine to ten, compiled while the cards were read: the clear deletes the
    row the recorder wrote for it, and nothing else gives it back."""
    await _zone(hass)
    entry = await _setup_entry(hass)
    day = date(2026, 9, 15)
    runs = [datetime(2026, 9, 15, hour, 55, tzinfo=UTC) for hour in (6, 7)]
    with patch.object(backfill, "_newest_statistics_run", side_effect=runs):
        await backfill_prices(hass, entry.runtime_data, day, clear=True)
    assert await _priced_hours(hass, day) == 10


@pytest.mark.freeze_time("2026-09-15 10:02:00+02:00")
async def test_the_hour_the_recorder_is_compiling_is_left_to_it(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """Two minutes past ten the recorder may not have compiled nine to ten
    yet: its newest run is the five minutes from 09:50, and an import before
    its compile of the hour would make that compile fail."""
    await _zone(hass)
    entry = await _setup_entry(hass)
    newest = datetime(2026, 9, 15, 7, 50, tzinfo=UTC)
    with patch(
        "custom_components.be_gas_prices.backfill._newest_statistics_run", return_value=newest
    ):
        counts = await backfill_prices(hass, entry.runtime_data, date(2026, 9, 15))
    assert counts["sensor.engie_flow_current_price"] == 9


# Writing the price history from 1 January took 5 seconds on a quiet x86
# runner and 76 on a Raspberry Pi at load 20.
@pytest.mark.timeout(180, method="thread")
@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_the_price_history_gives_the_event_loop_turns(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """A year of five series held the loop for a fifth of a second on a
    Raspberry Pi. It is priced a long month at a time, the loop free to run
    whatever else is waiting in between."""
    await _zone(hass)
    entry = await _setup_entry(hass)
    turns: list[float] = []

    async def _turn(delay: float) -> None:
        turns.append(delay)
        await asyncio.sleep(delay)

    # A day a slice here, so a fortnight is enough to count them.
    with (
        patch.object(backfill, "_HOURS_PER_TURN", 24),
        patch.object(backfill, "asyncio", SimpleNamespace(sleep=_turn)),
    ):
        counts = await backfill_prices(hass, entry.runtime_data, date(2026, 9, 1))
    hours = counts["sensor.engie_flow_current_price"]
    assert hours > 300
    assert turns == [0] * (hours // 24)


@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_the_price_history_stops_at_a_recorded_switch(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """The hours before the switch were the earlier contract's: asked from
    the day before, the backfill writes the current contract's day only."""
    await _zone(hass)
    earlier = {
        CONF_SUPPLIER: "engie",
        CONF_CONTRACT: "engie_easy_fixed",
        CONF_REGION: REGION_WALLONIA,
        CONF_DSO: DSO_ORES,
        "until": "2026-09-14",
    }
    entry = await _setup_entry(hass, extra={CONF_PREVIOUS_CONTRACTS: [earlier]})
    coordinator = entry.runtime_data
    assert coordinator.contract_day() == date(2026, 9, 15)
    counts = await backfill_prices(hass, coordinator, date(2026, 9, 14))
    assert counts["sensor.engie_flow_current_price"] == 10


@pytest.mark.freeze_time("2026-01-02 01:30:00+01:00")
@pytest.mark.parametrize(("began", "hours"), [("2026-01-01", 25), ("2026-01-02", 49)])
async def test_the_price_history_stops_at_a_contract_of_1_january(
    recorder_mock: Any,
    hass: HomeAssistant,
    enable_custom_integrations: None,
    began: str,
    hours: int,
) -> None:
    """No change is recorded on 1 January, and only the start date says the
    year before was another contract's. One of a later day leaves the days
    before it to the current contract, as the year's cost does."""
    await _zone(hass)
    december = replace(_card(), publication_label="2025-12", valid_until=date(2025, 12, 31))
    entry = await _setup_entry(
        hass,
        fetch_for_month=AsyncMock(return_value=december),
        extra={CONF_CONTRACT_START_DATE: began},
    )
    counts = await backfill_prices(hass, entry.runtime_data, date(2025, 12, 31))
    assert counts["sensor.engie_flow_current_price"] == hours


@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_the_price_history_stops_at_a_switch_recorded_last_year(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """A start date reaching back before a change made last November leaves
    the earlier contract's hours alone."""
    await _zone(hass)
    earlier = {
        CONF_SUPPLIER: "engie",
        CONF_CONTRACT: "engie_easy_fixed",
        CONF_REGION: REGION_WALLONIA,
        CONF_DSO: DSO_ORES,
        "until": "2025-11-14",
    }
    entry = await _setup_entry(hass, extra={CONF_PREVIOUS_CONTRACTS: [earlier]})
    assert entry.runtime_data.contract_day() == date(2025, 11, 15)


@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_a_card_that_cannot_bill_the_meter_fails_the_refresh(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """A card without the household's tier (as Dots's Limburg row reads)
    fails the refresh with the reason, the months the meter bills included."""
    await _zone(hass)
    start = dt_util.as_utc(dt_util.start_of_local_day(date(2026, 9, 1)))
    _import(hass, "m³", start, 24, 1.0)
    await async_wait_recording_done(hass)
    card = _card()
    ores = card.dsos[DSO_ORES]
    card = replace(
        card, dsos={**card.dsos, DSO_ORES: replace(ores, tiers={TIER_T1: ores.tiers[TIER_T1]})}
    )
    entry = await _setup_entry(hass, card)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.runtime_data.last_error == "ores tariff has no T2 on this card"
