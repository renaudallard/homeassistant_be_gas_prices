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

"""A gas meter the entry names that is renamed, gone or never compiled."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pytest
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.be_gas_prices import gas_meter
from custom_components.be_gas_prices.const import CONF_GAS_METER, DOMAIN
from custom_components.be_gas_prices.markdown_text import escape_markdown
from tests.harness import MockConfigEntry, async_wait_recording_done
from tests.recorder.test_gas_meter import METER, _engie, _import, _setup_entry, _zone

pytestmark = pytest.mark.timeout(method="thread")

_HOURS = 14 * 24 + 10


def _card_error(hass: HomeAssistant, entry: MockConfigEntry) -> str | None:
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"meter_unit_{entry.entry_id}")
    return None if issue is None else (issue.translation_placeholders or {})["error"]


def _register(hass: HomeAssistant) -> None:
    """The meter in the entity registry, as its integration left it."""
    er.async_get(hass).async_get_or_create(
        "sensor",
        "test",
        "gas_meter",
        suggested_object_id="gas_meter",
        capabilities={"state_class": "total_increasing"},
    )


@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_a_meter_that_does_not_exist_says_so(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """No state, no entity registry entry and no statistics: the costs stay
    unknown and the meter card says why."""
    await _zone(hass)
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data
    assert coordinator.meter_error == f"{METER} does not exist"
    assert _card_error(hass, entry) == escape_markdown(f"{METER} does not exist")
    assert coordinator.data.current_year_cost is None
    # Not held as a failed read is: the typed volume still projects a year.
    assert coordinator.data.projected_year_basis == "entered"


@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_a_meter_without_a_state_class_says_so(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """A gas sensor the picker offers, but which the recorder compiles no
    statistics of."""
    await _zone(hass)
    hass.states.async_set(METER, "1234.5", {"device_class": "gas", "unit_of_measurement": "m³"})
    entry = await _setup_entry(hass)
    error = _card_error(hass, entry)
    assert error is not None and "has no state class" in error
    assert entry.runtime_data.data.current_year_cost is None


@pytest.mark.parametrize(
    "state", [{"state_class": "total_increasing"}, None], ids=["compiled", "not_loaded_yet"]
)
@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_a_meter_whose_statistics_are_still_to_come_says_nothing(
    recorder_mock: Any,
    hass: HomeAssistant,
    enable_custom_integrations: None,
    state: dict[str, str] | None,
) -> None:
    """A sensor with a state class has statistics within minutes, and one
    whose integration has not loaded yet is read off the entity registry."""
    await _zone(hass)
    _register(hass)
    if state is not None:
        hass.states.async_set(
            METER, "1234.5", {"device_class": "gas", "unit_of_measurement": "m³", **state}
        )
    entry = await _setup_entry(hass)
    assert entry.runtime_data.meter_error == ""
    assert _card_error(hass, entry) is None


async def test_an_imported_statistic_not_there_yet_says_nothing(hass: HomeAssistant) -> None:
    assert gas_meter.no_statistics_cause(hass, "eneco_be:gas_meter") == ""


@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_a_renamed_meter_is_followed(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """The recorder moves the statistics to the new id, and the entry
    follows: it reloads on the new id and reads the same year."""
    await _zone(hass)
    _register(hass)
    start = dt_util.as_utc(dt_util.start_of_local_day(date(2026, 9, 1)))
    _import(hass, "m³", start, _HOURS, 1.0)
    await async_wait_recording_done(hass)
    entry = await _setup_entry(hass)
    assert entry.runtime_data.data.ytd_kwh == pytest.approx(_HOURS * 11.5)
    renamed = "sensor.gas_meter_2"
    with _engie():
        er.async_get(hass).async_update_entity(METER, new_entity_id=renamed)
        await hass.async_block_till_done(wait_background_tasks=True)
        await async_wait_recording_done(hass)
        assert entry.state is ConfigEntryState.LOADED
        coordinator = entry.runtime_data
    assert entry.data[CONF_GAS_METER] == renamed
    assert coordinator.meter == renamed
    assert coordinator.meter_error == ""
    assert coordinator.data.ytd_kwh == pytest.approx(_HOURS * 11.5)


@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_a_deleted_meter_whose_statistics_remain_says_so(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """Home Assistant keeps a removed sensor's statistics: the year billed
    stays, no gas is counted from then on, and the meter card says so once
    they end more than a day ago."""
    await _zone(hass)
    start = dt_util.as_utc(dt_util.start_of_local_day(date(2026, 9, 1)))
    hours = 12 * 24
    _import(hass, "m³", start, hours, 1.0)
    await async_wait_recording_done(hass)
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data
    assert coordinator.meter_error == f"{METER} does not exist"
    assert _card_error(hass, entry) == escape_markdown(f"{METER} does not exist")
    assert coordinator.data.ytd_kwh == pytest.approx(hours * 11.5)
    assert coordinator.data.current_year_cost is not None


@pytest.mark.parametrize("ended", [False, True], ids=["written_yesterday", "ended"])
@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_a_statistic_without_a_sensor_is_a_meter_while_it_is_written(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None, ended: bool
) -> None:
    """Statistics can be imported under an id no sensor has."""
    await _zone(hass)
    start = dt_util.as_utc(dt_util.start_of_local_day(date(2026, 9, 1)))
    _import(hass, "m³", start, (12 if ended else 14) * 24, 1.0)
    await async_wait_recording_done(hass)
    entry = await _setup_entry(hass)
    assert bool(entry.runtime_data.meter_error) is ended


@pytest.mark.parametrize("how", ["disabled", "excluded"])
@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_a_meter_the_recorder_does_not_compile_says_so(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None, how: str
) -> None:
    await _zone(hass)
    _register(hass)
    if how == "disabled":
        er.async_get(hass).async_update_entity(METER, disabled_by=er.RegistryEntryDisabler.USER)
    else:
        recorder_mock.entity_filter = lambda entity_id: entity_id != METER
    entry = await _setup_entry(hass)
    error = _card_error(hass, entry)
    assert error == escape_markdown(f"{METER} is disabled or left out of the recorder")
    assert entry.runtime_data.data.current_year_cost is None


@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_a_measurement_says_the_recorder_keeps_no_total_of_it(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """The picker offers every gas sensor, a measurement too."""
    await _zone(hass)
    hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    hass.states.async_set(
        METER,
        "1234.5",
        {"device_class": "gas", "unit_of_measurement": "m³", "state_class": "measurement"},
    )
    async_import_statistics(
        hass,
        StatisticMetaData(
            mean_type=StatisticMeanType.ARITHMETIC,
            has_sum=False,
            name=None,
            source="recorder",
            statistic_id=METER,
            unit_class="volume",
            unit_of_measurement="m³",
        ),
        [StatisticData(start=hour - timedelta(hours=1), mean=1.0, min=1.0, max=1.0)],
    )
    await async_wait_recording_done(hass)
    entry = await _setup_entry(hass)
    error = _card_error(hass, entry)
    assert error is not None and "keeps no total" in error
    assert entry.runtime_data.data.current_year_cost is None


async def test_nothing_is_said_of_a_meter_before_home_assistant_has_started(
    hass: HomeAssistant,
) -> None:
    """The integration giving the sensor may be set up after this one."""
    hass.set_state(CoreState.starting)
    assert gas_meter.no_statistics_cause(hass, METER, recorded=True) == ""
    assert gas_meter.no_statistics_cause(hass, METER) == ""


@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_a_restart_keeps_the_choice_to_ignore_the_meter_card(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """Nothing is said of the meter while Home Assistant starts, and the
    card deleted there came back without the choice."""
    await _zone(hass)
    entry = await _setup_entry(hass)
    await entry.runtime_data.async_reprice(lambda: True)
    issues = ir.async_get(hass)
    key = f"meter_unit_{entry.entry_id}"
    ir.async_ignore_issue(hass, DOMAIN, key, True)
    hass.set_state(CoreState.starting)
    await entry.runtime_data.async_reprice(lambda: True)
    issue = issues.async_get_issue(DOMAIN, key)
    assert issue is not None and issue.dismissed_version
    hass.set_state(CoreState.running)
    await entry.runtime_data.async_reprice(lambda: True)
    issue = issues.async_get_issue(DOMAIN, key)
    assert issue is not None and issue.dismissed_version
