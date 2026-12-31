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

"""Reading the household's gas meter out of Home Assistant.

A gas meter reaches Home Assistant either as a volume (a P1 reader reports
m3; some meters litres or cubic feet) or as energy (an integration that has
already converted to kWh). Both are what the Energy dashboard accepts for a
gas source, and both are read here: the recorder converts a volume to m3 and
an energy to kWh, and the caller decides what a cubic metre is worth.

Everything is read from long-term statistics, whose ``change`` per bucket
already carries a ``total_increasing`` meter across its resets.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from functools import partial
from itertools import pairwise
from typing import Any, Literal

from homeassistant.components.sensor import SensorStateClass
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION, UnitOfEnergy, UnitOfVolume
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey
from homeassistant.util.unit_conversion import EnergyConverter, VolumeConverter

_LOGGER = logging.getLogger(__name__)

MeterKind = Literal["volume", "energy"]

# A volume reported with no unit, or in the ASCII spelling of cubic metres,
# is cubic metres already: there is nothing to convert and nothing to misread.
_ALREADY_CUBIC_METRES = frozenset({None, "m3"})

# Where a sensor gives its state class. Home Assistant's own constant for it
# warns since 2027.1 and goes in 2028.2, and the enum that replaces it is not
# in the oldest release supported.
_STATE_CLASS_ATTRIBUTE = "state_class"

# The recorder compiles statistics of a sensor with any of these, and of
# no other.
_COMPILED = frozenset(c.value for c in SensorStateClass)

# How long a coordinator tick waits for the energy manager singleton. The wait
# is all the timeout gives up: the load runs in a task of its own, shared by
# every tick. Before Home Assistant 2026.7 a first load of .storage/energy
# that failed or was cancelled leaves the singleton waiting forever for every
# caller, the Energy dashboard included.
_ENERGY_MANAGER_TIMEOUT_S = 10.0
_ENERGY_MANAGER_LOAD: HassKey[asyncio.Task[Any]] = HassKey("be_gas_prices_energy_manager")
# What the load gives when the energy component failed to load its settings,
# and whether asking for them again can work.
_NOT_LOADED = object()
_LOADS_AGAIN = (MAJOR_VERSION, MINOR_VERSION) >= (2026, 7)

# A change is one sum less another, and on a bucket that did not move it
# can come out a float step off zero after imported or adjusted statistics
# (2**-40 near 5000): a thousandth of a litre or a watt hour, in m3 or kWh.
# Within it a change is the meter standing still.
_SUM_NOISE = 1e-6


class RecorderUnavailable(Exception):
    """A running recorder could not answer, or the meter's unit is unusable."""


def meter_kind(unit: str | None) -> MeterKind | None:
    """Whether a meter reporting ``unit`` counts volume or energy, or None
    for a unit Home Assistant cannot convert to either."""
    if unit in VolumeConverter.VALID_UNITS or unit in _ALREADY_CUBIC_METRES:
        return "volume"
    if unit in EnergyConverter.VALID_UNITS:
        return "energy"
    return None


async def discover_energy_gas_meter(hass: HomeAssistant) -> tuple[str | None, int | None]:
    """The first gas source of the Energy dashboard, and how many it lists.

    (None, 0) when none is configured, the energy component is not
    available or its settings failed to load or hold no list of sources,
    (None, None) while the energy manager is still loading and the count is
    not known. One meter is billed; the count lets the caller say that the
    others are ignored.
    """
    load = hass.data.get(_ENERGY_MANAGER_LOAD)
    if load is None or (_LOADS_AGAIN and load.done() and load.result() is _NOT_LOADED):
        # A load that failed is made again: from Home Assistant 2027.1 a full
        # disk is enough to fail it, and may have room by now.
        load = hass.data[_ENERGY_MANAGER_LOAD] = hass.async_create_background_task(
            _energy_manager(hass), "be_gas_prices energy manager"
        )
    try:
        async with asyncio.timeout(_ENERGY_MANAGER_TIMEOUT_S):
            manager = await asyncio.shield(load)
    except TimeoutError:
        _LOGGER.debug("energy manager still loading")
        return None, None
    data = getattr(manager, "data", None)
    if not data:
        return None, 0
    # From Home Assistant 2027.1 the list has another name, and each source
    # says what it counts beside its type, which any meter shares.
    sources = data.get("sources", data.get("energy_sources"))
    if not isinstance(sources, list):
        _LOGGER.warning(
            "the Energy dashboard's settings could not be read, so its gas meter is "
            "not used: choose the gas meter in the entry's settings"
        )
        return None, 0
    stats = [
        str(source["stat_energy_from"])
        for source in sources
        if isinstance(source, dict)
        and (
            source.get("type") == "gas"
            or (source.get("resource") == "gas" and source.get("type") == "meter")
        )
        and source.get("stat_energy_from")
    ]
    if not stats:
        return None, 0
    return stats[0], len(stats)


async def _energy_manager(hass: HomeAssistant) -> Any | None:
    """The energy manager, None when the energy component is not available,
    or _NOT_LOADED when it failed to load it. The failure is logged here,
    where no caller may be left to see it."""
    try:
        from homeassistant.components.energy import (  # type: ignore[attr-defined]
            async_get_manager,
        )
    except ImportError:
        return None
    failure: BaseException
    try:
        return await async_get_manager(hass)
    except asyncio.CancelledError as err:
        # Another integration gave up on the load this one waits for too,
        # unless it is this task that is cancelled, by a shutdown.
        task = asyncio.current_task()
        if task is None or task.cancelling():
            raise
        failure = err
    except Exception as err:  # whatever the energy component raised
        failure = err
    _LOGGER.warning(
        "the Energy dashboard's settings, where the gas meter is looked up, could not be loaded: %r",
        failure,
    )
    return _NOT_LOADED


def recorder_loaded(hass: HomeAssistant) -> bool:
    """Whether Home Assistant runs its recorder, which keeps the meter's
    history every cost is priced from."""
    return "recorder" in hass.config.components


def recorder_instance(hass: HomeAssistant) -> Any | None:
    """The running recorder, or None where there is none and never will be."""
    try:
        from homeassistant.components.recorder import (  # type: ignore[attr-defined]
            get_instance,
        )
    except ImportError:
        return None
    try:
        return get_instance(hass)
    except Exception as err:  # importable but not running
        _LOGGER.debug("no recorder instance: %s", err)
        return None


async def statistic_kind(hass: HomeAssistant, statistic_id: str) -> MeterKind | None:
    """The kind of meter behind ``statistic_id``, read off its statistics.

    None when there are no statistics yet (nothing to read, nothing to
    misread). Raises :class:`RecorderUnavailable` for statistics without a
    total, those of a measurement, and for a unit Home Assistant cannot
    convert: asked to convert one, the recorder would hand the figures back
    untouched and unremarked, so litres typed as "l" would be read as cubic
    metres.
    """
    instance = recorder_instance(hass)
    if instance is None:
        return None
    from homeassistant.components.recorder.statistics import get_metadata

    try:
        metadata = await instance.async_add_executor_job(
            partial(get_metadata, hass, statistic_ids={statistic_id})
        )
    except Exception as err:
        raise RecorderUnavailable(f"could not read the unit of {statistic_id}: {err}") from err
    entry = metadata.get(statistic_id)
    if entry is None:
        return None
    if not entry[1].get("has_sum"):
        raise RecorderUnavailable(
            f"{statistic_id} is a measurement, of which the recorder keeps no total"
        )
    unit = entry[1].get("unit_of_measurement")
    kind = meter_kind(unit)
    if kind is None:
        raise RecorderUnavailable(
            f"{statistic_id} records statistics in {unit!r}, which Home Assistant "
            "can convert neither to a volume nor to an energy"
        )
    return kind


def _target_units(kind: MeterKind) -> dict[str, str]:
    if kind == "volume":
        return {VolumeConverter.UNIT_CLASS: UnitOfVolume.CUBIC_METERS}
    return {EnergyConverter.UNIT_CLASS: UnitOfEnergy.KILO_WATT_HOUR}


async def daily_changes(
    hass: HomeAssistant,
    statistic_id: str,
    kind: MeterKind,
    start: date,
    end: date,
) -> dict[date, float]:
    """The meter's change in each local day of [start, end], as recorded, in
    m3 or kWh by ``kind``: a negative one is kept (:func:`consumption`),
    and one within float noise of 0 reads 0 (``_SUM_NOISE``).

    Days the recorder holds nothing for are absent. The first day of a
    history imported with the meter's reading as its sum holds the whole
    register (:func:`_imported_register`), gas nobody can count, and reads
    negative, as a sum the recorder started over. Raises
    :class:`RecorderUnavailable` when a running recorder could not answer;
    returns {} when there is no recorder.
    """
    if end < start:
        return {}
    start_dt = dt_util.start_of_local_day(start).astimezone(UTC)
    # The recorder moves a day read's end on to the next local midnight, so
    # the start of the last day asked ends the read with that day.
    end_dt = dt_util.start_of_local_day(end).astimezone(UTC)
    changes = await _changes(hass, statistic_id, kind, start_dt, end_dt, "day")
    return {dt_util.as_local(hour).date(): change for hour, change in changes.items()}


def consumption(changes: Mapping[date, float]) -> dict[date, float]:
    """The gas used in each day of ``changes``. A negative change is a
    ``total`` meter that was replaced or re-based, a sum the recorder
    started over or the first day of an imported history
    (:func:`daily_changes`), never gas flowing back, and counts as none."""
    return {day: max(0.0, change) for day, change in changes.items()}


def carries_outages(hass: HomeAssistant, entity_id: str) -> bool:
    """Whether the meter's statistics carry its count across an outage.

    The recorder resumes a total_increasing sensor's sum from the last
    value it compiled, so the first day back holds the gas of the days it
    has no rows for. Another meter may have lost it: a total starting a new
    cycle, or a statistic some integration imports. Until the meter's own
    integration has loaded there is no state yet, and the class is read
    from what the entity registry kept of it.
    """
    return _state_class(hass, entity_id) == SensorStateClass.TOTAL_INCREASING


def _state_class(hass: HomeAssistant, entity_id: str) -> object:
    state = hass.states.get(entity_id)
    if state is not None:
        return state.attributes.get(_STATE_CLASS_ATTRIBUTE)
    entry = er.async_get(hass).async_get(entity_id)
    capabilities = None if entry is None else entry.capabilities
    return None if capabilities is None else capabilities.get(_STATE_CLASS_ATTRIBUTE)


def compiled(hass: HomeAssistant, sid: str) -> bool:
    """Whether the recorder compiles the statistics of ``sid``: an enabled
    sensor it records. One it does not is a sensor the user turned off or
    keeps out of the recorder."""
    from homeassistant.components.recorder import get_instance  # type: ignore[attr-defined]

    found = er.async_get(hass).async_get(sid)
    if found is not None and found.disabled_by is not None:
        return False
    # The filter is_entity_recorded reads: newer releases (2026.9.4) only
    # re-export that function from the recorder package, and strict mypy
    # refuses the import there.
    recorded = get_instance(hass).entity_filter
    return recorded is None or recorded(sid)


def no_statistics_cause(hass: HomeAssistant, statistic_id: str, *, recorded: bool = False) -> str:
    """Why the recorder will keep no more statistics of a meter, or "" when
    it may yet. Not to be asked without a running recorder.

    A sensor is compiled within minutes of its first state, and a statistic
    another integration imports (an id with a colon) comes when that
    integration has some. A meter with neither a state nor an entry in the
    entity registry no longer exists, whatever statistics are left of it
    (``recorded``): they end, and gas is billed at none from then on. Until
    Home Assistant has started, the integration giving it may not have.
    """
    if ":" in statistic_id or hass.state is not CoreState.running:
        return ""
    if hass.states.get(statistic_id) is None and er.async_get(hass).async_get(statistic_id) is None:
        return f"{statistic_id} does not exist"
    if not compiled(hass, statistic_id):
        return f"{statistic_id} is disabled or left out of the recorder"
    if not recorded and _state_class(hass, statistic_id) not in _COMPILED:
        return f"{statistic_id} has no state class, so the recorder keeps no statistics of it"
    return ""


def spread_outages(changes: Mapping[date, float], since: date) -> dict[date, float]:
    """The consumption of ``changes``, read from ``since`` on, with the gas
    of each outage shared out over its days.

    For a meter that :func:`carries_outages`, the first day back holds the
    gas of the days missing before it as well as its own, and its figure is
    split evenly over them and itself. At exactly 0 the meter stood still,
    and so do the days it was away. A negative one is a sum the recorder
    started over, after an outage longer than it keeps its five-minute
    rows, or the first day of an imported history (:func:`daily_changes`):
    that gas is lost and the days stay missing.

    The recorder measures the first day it returns against the last sum
    before the read, so a first day on record after ``since`` is the day
    back of an outage that began before the read, holding gas of days
    nobody can count, unless it is the meter's very first, a part of a day:
    it is left out, a missing day like the others.
    """
    out = consumption(changes)
    first = min(changes, default=since)
    if first > since:
        del out[first]
    for before, after in pairwise(sorted(changes)):
        missed = (after - before).days - 1
        value = changes[after]
        if missed <= 0 or value < 0.0:
            continue
        share = value / (missed + 1)
        for n in range(1, missed + 2):
            out[before + timedelta(days=n)] = share
    return out


async def hourly_changes(
    hass: HomeAssistant,
    statistic_id: str,
    kind: MeterKind,
    start: datetime,
    end: datetime,
) -> dict[datetime, float]:
    """The meter's change in each UTC hour of [start, end), as recorded:
    a negative one is kept, so that a day's hours add up to its change,
    and one within float noise of 0 reads 0. The first hour of a history
    imported with the meter's reading as its sum reads negative, as its
    day does, and that day's hours do not add up to it. Raises and returns
    as :func:`daily_changes` does."""
    return await _changes(hass, statistic_id, kind, start, end, "hour")


async def _changes(
    hass: HomeAssistant,
    statistic_id: str,
    kind: MeterKind,
    start: datetime,
    end: datetime,
    period: Literal["day", "hour"],
) -> dict[datetime, float]:
    instance = recorder_instance(hass)
    if instance is None:
        return {}
    from homeassistant.components.recorder.statistics import statistics_during_period

    try:
        stats = await instance.async_add_executor_job(
            statistics_during_period,
            hass,
            start,
            end,
            {statistic_id},
            period,
            _target_units(kind),
            {"change", "state", "sum"},
        )
    except Exception as err:
        raise RecorderUnavailable(f"recorder query for {statistic_id} failed: {err}") from err
    out: dict[datetime, float] = {}
    for row in stats.get(statistic_id, []):
        change = row.get("change")
        if change is None:
            continue
        value = float(change)
        if _imported_register(row):
            value = -value
        out[datetime.fromtimestamp(row["start"], UTC)] = 0.0 if abs(value) <= _SUM_NOISE else value
    return out


def _imported_register(row: Mapping[str, Any]) -> bool:
    """Whether ``row`` is the first of a history imported with the meter's
    reading as its sum, its change the whole register.

    The recorder measures a statistic's first row against a sum of 0, so
    its change is its sum. Its own compile starts the sum at 0 and keeps
    the reading as the state, so the two differ; an import that gives the
    reading as both has them equal. A meter counting from 0 (an
    integration helper, a utility meter) has them equal too, and loses the
    gas of its first bucket that moved.
    """
    change, state, total = row.get("change"), row.get("state"), row.get("sum")
    if change is None or state is None or total is None:
        return False
    return (
        float(total) > _SUM_NOISE
        and abs(float(change) - float(total)) <= _SUM_NOISE
        and abs(float(state) - float(total)) <= _SUM_NOISE
    )
