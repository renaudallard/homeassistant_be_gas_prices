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

"""The bill_cost action, which prices a closed run of days off the meter.

Run on the real recorder, since what it prices is the meter's history.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized
from homeassistant.util import dt as dt_util

from custom_components.be_gas_prices import bill_cost
from custom_components.be_gas_prices.const import (
    CONF_CONTRACT_START_DATE,
    CONF_CONVERSION_FACTOR,
    CONF_MANUAL_BASE,
    CONF_MANUAL_FACTOR,
    CONF_MANUAL_FEE,
    DOMAIN,
    DSO_FLUVIUS_ANTWERPEN,
)
from custom_components.be_gas_prices.providers.base import ExtractorError
from tests.harness import (
    MockUser,
    async_wait_recording_done,
)
from tests.recorder.test_gas_meter import _card, _import, _record_outage, _setup_entry, _zone

pytestmark = pytest.mark.timeout(method="thread")

# 1 m3 an hour from 1 June 00:00 to 15 September 00:00, Brussels.
FIRST = date(2026, 6, 1)
HOURS = (date(2026, 9, 15) - FIRST).days * 24


async def _meter(hass: HomeAssistant, first: date = FIRST, hours: int = HOURS) -> None:
    await _zone(hass)
    _import(hass, "m³", dt_util.as_utc(dt_util.start_of_local_day(first)), hours, 1.0)
    await async_wait_recording_done(hass)


async def _cost(
    hass: HomeAssistant, entry_id: str, start: str, end: str, context: Context | None = None
) -> dict[str, Any]:
    response = await hass.services.async_call(
        DOMAIN,
        "bill_cost",
        {"entry_id": entry_id, "start": start, "end": end},
        blocking=True,
        return_response=True,
        context=context,
    )
    assert isinstance(response, dict)
    return response


@pytest.mark.timeout(300, method="thread")
@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_the_days_are_priced_as_the_year_prices_them(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """July and August cost what the year's running cost bills them, each
    on the card in hand, which no card of their own replaces."""
    await _meter(hass)
    entry = await _setup_entry(hass)
    year = {bill.month: bill for bill in entry.runtime_data.data.months}

    got = await _cost(hass, entry.entry_id, "2026-07-01", "2026-08-31")

    assert [m["month"] for m in got["months"]] == ["2026-07", "2026-08"]
    for month in got["months"]:
        assert month["total"] == round(year[month["month"]].total, 2)
        assert month["kwh"] == pytest.approx(year[month["month"]].kwh)
    assert got["cost"] == round(year["2026-07"].total + year["2026-08"].total, 2)
    assert got["kwh"] == pytest.approx(62 * 24 * 11.5)
    assert got["covered"] is True
    assert (got["days"], got["days_on_record"]) == (62, 62)
    assert got["annual_kwh"] == 17000.0
    assert got["months_on_stand_in_card"] == ["2026-07", "2026-08"]
    # The index is held for August only.
    assert got["provisional_months"] == ["2026-07"]


@pytest.mark.timeout(300, method="thread")
@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_a_last_month_card_that_cannot_price_gives_way(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """August's own card has no row for the household's DSO: the card in
    hand bills the month, as in the year, and the month is named."""
    await _meter(hass)
    card = _card()
    months = AsyncMock(return_value=replace(card, dsos={}, publication_label="2026-08"))
    entry = await _setup_entry(hass, fetch_for_month=months)
    year = {bill.month: bill for bill in entry.runtime_data.data.months}

    got = await _cost(hass, entry.entry_id, "2026-08-01", "2026-08-31")

    assert got["cost"] == round(year["2026-08"].total, 2)
    assert got["months_on_stand_in_card"] == ["2026-08"]


@pytest.mark.timeout(300, method="thread")
@pytest.mark.freeze_time("2026-10-05 10:30:00+02:00")
async def test_a_running_month_on_last_month_s_card_is_named(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """On 5 October September's card is still the one in hand: October's
    days are billed on it, as in the year, and the month is named."""
    await _meter(hass, hours=(date(2026, 10, 5) - FIRST).days * 24)
    entry = await _setup_entry(hass)
    year = {bill.month: bill for bill in entry.runtime_data.data.months}

    got = await _cost(hass, entry.entry_id, "2026-10-01", "2026-10-04")

    (month,) = got["months"]
    assert month["energy"] == round(year["2026-10"].energy_cost, 2)
    assert got["covered"] is True
    assert got["months_on_stand_in_card"] == ["2026-10"]


@pytest.mark.timeout(300, method="thread")
@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_days_before_the_meter_are_not_covered(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """A meter first recorded inside the days asked leaves them short: the
    answer says so, rather than the cost passing for the whole bill."""
    await _meter(hass)
    entry = await _setup_entry(hass)

    got = await _cost(hass, entry.entry_id, "2026-05-20", "2026-06-10")

    assert got["covered"] is False
    assert (got["days"], got["days_on_record"]) == (22, 10)
    assert got["first_day_on_record"] == "2026-06-01"
    assert got["kwh"] == pytest.approx(10 * 24 * 11.5)


@pytest.mark.timeout(300, method="thread")
@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_a_last_day_not_recorded_is_not_covered(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """Nothing recorded on the last day: its gas may come in a later day."""
    await _meter(hass, hours=(date(2026, 8, 31) - FIRST).days * 24)
    entry = await _setup_entry(hass)

    got = await _cost(hass, entry.entry_id, "2026-07-01", "2026-08-31")

    assert got["covered"] is False
    assert got["days_on_record"] == 61


@pytest.mark.timeout(300, method="thread")
@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_an_outage_across_the_first_day_is_not_covered(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """Nothing recorded from 21 June to 3 July: the day back holds the gas
    of the June days too, so the window from 1 July is not covered."""
    await _meter(hass)
    entry = await _setup_entry(hass)
    days = {date(2026, 6, 10) + timedelta(days=n): 24.0 for n in range(11)}
    days[date(2026, 7, 4)] = 24.0 * 14
    days |= {date(2026, 7, 5) + timedelta(days=n): 24.0 for n in range(27)}

    with patch.object(bill_cost, "daily_changes", AsyncMock(return_value=days)):
        got = await _cost(hass, entry.entry_id, "2026-07-01", "2026-07-31")

    assert got["first_day_on_record"] == "2026-07-04"
    assert got["covered"] is False


@pytest.mark.timeout(300, method="thread")
@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_a_total_started_over_is_not_covered(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """A day the recorder's total went back lost the gas before it."""
    await _meter(hass)
    entry = await _setup_entry(hass)
    days = {date(2026, 6, 30) + timedelta(days=n): 24.0 for n in range(33)}
    days[date(2026, 7, 10)] = -500.0

    with patch.object(bill_cost, "daily_changes", AsyncMock(return_value=days)):
        got = await _cost(hass, entry.entry_id, "2026-07-01", "2026-08-01")

    assert got["days_on_record"] == 32
    assert got["covered"] is False


@pytest.mark.timeout(300, method="thread")
@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
@pytest.mark.parametrize(
    ("day", "kwh"),
    [(date(2026, 6, 30), 62 * 24 + 4), (date(2026, 8, 31), 62 * 24 - 4)],
    ids=["day before", "last day"],
)
async def test_an_outage_from_late_in_an_edge_day_is_not_covered(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None, day: date, kwh: int
) -> None:
    """The meter away from 20:00 on the day before the window, or on its
    last day, to 02:00: every day is on record, but the gas of that day's
    last four hours lands on the day back, inside the window or after it."""
    await _zone(hass)
    down = dt_util.as_utc(dt_util.start_of_local_day(day)) + timedelta(hours=20)
    first = dt_util.as_utc(dt_util.start_of_local_day(FIRST))
    _import(hass, "m³", first, HOURS, 1.0, gap=(down, down + timedelta(hours=6)))
    await async_wait_recording_done(hass)
    entry = await _setup_entry(hass)

    got = await _cost(hass, entry.entry_id, "2026-07-01", "2026-08-31")

    assert (got["days"], got["days_on_record"]) == (62, 62)
    assert got["kwh"] == pytest.approx(kwh * 11.5)
    assert got["covered"] is False


@pytest.mark.timeout(300, method="thread")
@pytest.mark.parametrize("state_class", ["total", "total_increasing"])
async def test_a_meter_counting_each_day_from_zero_loses_an_outage(
    recorder_mock: Any,
    hass: HomeAssistant,
    enable_custom_integrations: None,
    freezer: Any,
    state_class: str,
) -> None:
    """24 m3 a day from 0 each midnight, the meter away through 6 and 7
    January: its count on the 8th starts from 0 again, so their gas is lost
    with no day going negative, and the days missing say so."""
    await _record_outage(
        hass, freezer, lambda hour: hour % 24 + 1.0, {1, 2}, state_class=state_class
    )
    freezer.move_to("2026-01-15 10:30:00+01:00")
    entry = await _setup_entry(hass)

    got = await _cost(hass, entry.entry_id, "2026-01-06", "2026-01-09")

    assert got["kwh"] == pytest.approx(2 * 24 * 11.5)
    assert got["days_on_record"] == 3
    assert got["covered"] is False


@pytest.mark.timeout(300, method="thread")
@pytest.mark.parametrize("day", [date(2026, 3, 29), date(2026, 10, 25)], ids=["spring", "autumn"])
@pytest.mark.parametrize("held", [True, False], ids=["held", "missing"])
async def test_the_last_hour_of_a_clock_change_day(
    recorder_mock: Any,
    hass: HomeAssistant,
    enable_custom_integrations: None,
    freezer: Any,
    day: date,
    held: bool,
) -> None:
    """A day of 23 or 25 hours still ends with the hour before local
    midnight. Without it a window ending on that day is not covered, nor one
    starting the day after; one across it is, the next hour carrying it."""
    await _zone(hass)
    freezer.move_to(datetime.combine(day + timedelta(days=10), time(10, 30), UTC))
    first = dt_util.as_utc(dt_util.start_of_local_day(day - timedelta(days=5)))
    midnight = dt_util.as_utc(dt_util.start_of_local_day(day + timedelta(days=1)))
    hours = (dt_util.as_utc(dt_util.start_of_local_day(day + timedelta(days=8))) - first) // (
        timedelta(hours=1)
    )
    gap = None if held else (midnight - timedelta(hours=1), midnight)
    _import(hass, "m³", first, hours, 1.0, gap=gap)
    await async_wait_recording_done(hass)
    entry = await _setup_entry(hass)

    async def covered(start: date, end: date) -> bool:
        got = await _cost(hass, entry.entry_id, start.isoformat(), end.isoformat())
        return bool(got["covered"])

    after = day + timedelta(days=1)
    assert await covered(day - timedelta(days=3), day) is held
    assert await covered(after, after + timedelta(days=3)) is held
    assert await covered(day, after + timedelta(days=3)) is True


@pytest.mark.timeout(300, method="thread")
@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_each_year_of_the_window_has_its_sheets_read(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """The tick reads this year's sheets only: a window from 2025 asks for
    2025's too, the Fluvius fee only for a Flemish household."""
    await _meter(hass)
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data
    fee = AsyncMock()
    sheet = AsyncMock()
    with (
        patch.object(bill_cost.fluvius, "ensure_tariff_sheet", fee),
        patch.object(bill_cost.network_sheet, "ensure_network_sheet", sheet),
    ):
        await _cost(hass, entry.entry_id, "2025-12-20", "2026-08-31")
        assert [call.args[3] for call in sheet.call_args_list] == [2025, 2026]
        fee.assert_not_called()
        coordinator.household = replace(coordinator.household, dso=DSO_FLUVIUS_ANTWERPEN)
        with pytest.raises(HomeAssistantError):
            await _cost(hass, entry.entry_id, "2025-12-20", "2026-08-31")
    assert [call.args[1] for call in fee.call_args_list] == [2025, 2026]
    # An earlier year's fee prices no month of this year: holding it leaves
    # the history stamp, which would draw the year's history again, alone.
    bill_cost.fluvius._cache.pop(2025, None)
    stamp = coordinator.card_months_signature()
    bill_cost.fluvius._cache[2025] = 17.51
    assert coordinator.card_months_signature() == stamp


@pytest.mark.timeout(300, method="thread")
@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_days_that_cannot_be_priced_are_refused(
    recorder_mock: Any,
    hass: HomeAssistant,
    enable_custom_integrations: None,
    hass_read_only_user: MockUser,
) -> None:
    await _meter(hass)
    entry = await _setup_entry(hass)
    coordinator = entry.runtime_data

    for start, end, key in (
        ("2026-08-02", "2026-08-01", "window_reversed"),
        ("2026-09-01", "2026-09-15", "window_not_closed"),
        ("2023-12-31", "2024-01-31", "bill_start_too_early"),
    ):
        with pytest.raises(ServiceValidationError) as err:
            await _cost(hass, entry.entry_id, start, end)
        assert err.value.translation_key == key
    assert (await _cost(hass, entry.entry_id, "2024-01-01", "2024-01-31"))["kwh"] == 0.0

    with (
        patch.object(coordinator, "contract_day", return_value=date(2026, 7, 15)),
        pytest.raises(ServiceValidationError) as err,
    ):
        await _cost(hass, entry.entry_id, "2026-07-14", "2026-07-31")
    assert err.value.translation_key == "window_before_switch"
    with patch.object(coordinator, "contract_day", return_value=date(2026, 7, 15)):
        await _cost(hass, entry.entry_id, "2026-07-15", "2026-07-31")

    with pytest.raises(ServiceValidationError) as err:
        await _cost(hass, "nope", "2026-07-01", "2026-07-31")
    assert err.value.translation_key == "unknown_entry"
    # The meter's history says when a household is away.
    with pytest.raises(Unauthorized):
        await _cost(
            hass,
            entry.entry_id,
            "2026-07-01",
            "2026-07-31",
            Context(user_id=hass_read_only_user.id),
        )


@pytest.mark.timeout(300, method="thread")
@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
@pytest.mark.parametrize(
    ("may", "named"),
    [
        (ExtractorError("network error fetching https://x/may.pdf: reset"), "2026-05"),
        (None, None),
        ("card", None),
    ],
    ids=["read failed", "no card published", "held"],
)
async def test_a_signing_card_not_read_is_named_and_not_covered(
    recorder_mock: Any,
    hass: HomeAssistant,
    enable_custom_integrations: None,
    may: Exception | str | None,
    named: str | None,
) -> None:
    """Flow, indexed, signed in May: its energy is billed off May's card.
    A read of it that failed just now, or no card of May published, billed
    every month off its own card while the answer said covered: the month
    is named, or the months billed so where no read of it will help, and
    the window is not covered. A card held is billed off."""
    card = _card()

    async def months(_session: object, _contract: str, _region: str, first: date) -> Any:
        if first == date(2026, 5, 1):
            if isinstance(may, Exception):
                raise may
            return None if may is None else replace(card, publication_label="2026-05")
        return None

    await _meter(hass)
    entry = await _setup_entry(
        hass,
        extra={CONF_CONTRACT_START_DATE: "2026-05-10"},
        fetch_for_month=AsyncMock(side_effect=months),
    )

    got = await _cost(hass, entry.entry_id, "2026-07-01", "2026-08-31")

    assert got["signing_month_not_read"] == named
    assert got["months_on_own_card"] == (["2026-07", "2026-08"] if may is None else [])
    assert got["covered"] is (may == "card")


@pytest.mark.timeout(300, method="thread")
@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_figures_typed_for_a_signing_card_nobody_holds_cover_the_days(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """No card of May is held, and the household typed what it signed at:
    each month is billed on that, the fee included, and none on its own."""
    typed = {CONF_MANUAL_FACTOR: 0.11, CONF_MANUAL_BASE: 1.2, CONF_MANUAL_FEE: 60.0}
    await _meter(hass)
    entry = await _setup_entry(hass, extra={CONF_CONTRACT_START_DATE: "2026-05-10", **typed})

    got = await _cost(hass, entry.entry_id, "2026-07-01", "2026-08-31")

    assert got["months_on_own_card"] == []
    assert got["covered"] is True


@pytest.mark.timeout(300, method="thread")
@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_a_signing_card_the_tick_failed_on_is_asked_again(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """May's card failed to read at every tick and reads when the action
    asks: the window is billed off it and covered."""
    card = _card()
    ticking = True

    async def months(_session: object, _contract: str, _region: str, first: date) -> Any:
        if first != date(2026, 5, 1):
            return None
        if ticking:
            raise ExtractorError("network error fetching https://x/may.pdf: reset")
        return replace(card, publication_label="2026-05")

    await _meter(hass)
    entry = await _setup_entry(
        hass,
        extra={CONF_CONTRACT_START_DATE: "2026-05-10"},
        fetch_for_month=AsyncMock(side_effect=months),
    )
    ticking = False

    got = await _cost(hass, entry.entry_id, "2026-07-01", "2026-08-31")

    assert got["signing_month_not_read"] is None
    assert got["covered"] is True


@pytest.mark.timeout(300, method="thread")
@pytest.mark.freeze_time("2026-09-15 10:30:00+02:00")
async def test_gas_without_a_conversion_factor_is_refused(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    await _meter(hass)
    entry = await _setup_entry(hass, extra={CONF_CONVERSION_FACTOR: None})

    with pytest.raises(HomeAssistantError) as err:
        await _cost(hass, entry.entry_id, "2026-07-01", "2026-07-31")
    assert err.value.translation_key == "no_conversion_factor"
