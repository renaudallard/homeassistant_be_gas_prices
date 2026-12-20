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

"""The price history of last year's months written again once they settle."""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_gas_prices import price_history as ph
from custom_components.be_gas_prices.backfill import _SERIES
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
    CONF_STATION,
    CONF_SUPPLIER,
    CONF_TARIFF_CARD_DATE,
    CONVERSION_MANUAL,
    CONVERSION_STATION,
    DOMAIN,
    DSO_ORES,
    REGION_WALLONIA,
)
from custom_components.be_gas_prices.coordinator import GasCoordinator
from custom_components.be_gas_prices.providers import engie
from custom_components.be_gas_prices.providers._rates import FixedRates, VariableRates
from custom_components.be_gas_prices.running_costs import Household
from tests import fixture_text
from tests.harness import MockConfigEntry

_SINCE = date(2026, 1, 1)
_PRICE = "sensor.engie_flow_current_price"
_ENERGY = "sensor.engie_flow_energy_component"
_PER_M3 = "sensor.engie_flow_current_price_m3"
_SIDS = [f"sensor.engie_flow_{key}" for key, _unit in _SERIES]


def _hours(month: date) -> int:
    first = dt_util.as_utc(dt_util.start_of_local_day(month))
    end = dt_util.as_utc(dt_util.start_of_local_day(ph.add_months(month, 1)))
    return (end - first) // timedelta(hours=1)


def _coordinator(**extra: Any) -> Any:
    """What the check reads of a coordinator, every closed month before its
    window unless ``window_start`` says otherwise."""
    fields: dict[str, Any] = {
        "entry": SimpleNamespace(entry_id="entry"),
        "household": object(),
        "price_history": {},
        "price_history_day": None,
        "price_history_since": _SINCE,
        "_data": {},
        "extractor": None,
        "contract": "engie_flow",
        "region": REGION_WALLONIA,
        "async_fill_month_cards": AsyncMock(),
        "window_start": lambda today: today.replace(day=1),
        "backfill_stamp": "drawn",
        "async_save": AsyncMock(),
        "_set_up": lambda: True,
    }
    fields.update(extra)
    return SimpleNamespace(**fields)


_HASS = SimpleNamespace(config=SimpleNamespace(components={"recorder"}))


@contextmanager
def _world(
    figures: Mapping[str, tuple[bool, str] | None],
    *,
    rows: Any = True,
    series: Mapping[str, Any] | None = None,
    short: Collection[str] = (),
    unpriced: Collection[str] = (),
    compiled: Collection[str] = _SIDS,
    settles: bool = True,
) -> Iterator[AsyncMock]:
    """Each month settled or not on ``figures``, a recorder answering
    ``rows`` for every price sensor (or per month, as a dict, or per sensor
    in ``series``), and the backfill writing each month whole for every
    sensor but those in ``short``, an hour short, and those in
    ``unpriced``, not at all, the recorder compiling those in ``compiled``,
    on a card that ``settles``; yields the backfill's mock."""

    def held(_hass: Any, sid: str, first: datetime, _end: datetime) -> Any:
        if series is not None:
            return series.get(sid, False)
        month = dt_util.as_local(first).date()
        return rows.get(month, True) if isinstance(rows, dict) else rows

    async def write(_hass: Any, _coordinator: Any, month: date, *, end: date) -> dict[str, int]:
        assert end == ph.add_months(month, 1)
        return {sid: 0 if sid in unpriced else _hours(month) - (sid in short) for sid in _SIDS}

    backfill = AsyncMock(side_effect=write)
    with (
        patch.object(ph, "may_settle", new=lambda _c, _t: settles),
        patch.object(ph, "month_figures", new=lambda _c, month: figures.get(month)),
        patch.object(ph, "_held_in", new=AsyncMock(side_effect=held)),
        patch.object(ph, "backfill_prices", new=backfill),
        patch.object(ph, "_statistic_id", new=lambda _h, _e, key: f"sensor.engie_flow_{key}"),
        patch.object(ph, "_compiled", new=lambda _h, sid: sid in compiled),
        patch.object(ph, "published_months", new=lambda months, *_a: months),
        patch.object(ph, "year_stamp", new=lambda _c, _t: "drawn"),
    ):
        yield backfill


async def _check(coordinator: Any, day: str) -> int:
    with patch.object(ph.dt_util, "now", return_value=datetime.fromisoformat(day)):
        return await ph.settle_price_history(_HASS, coordinator)  # type: ignore[arg-type]


# ---- the months watched ------------------------------------------------------


def test_the_watch_covers_the_last_twelve_closed_months() -> None:
    months = ph.watched_months(date(2027, 1, 10), date(2020, 1, 1))
    assert months == [date(2026, n, 1) for n in range(1, 13)]
    assert ph.watched_months(date(2027, 1, 1), date(2026, 12, 1)) == [date(2026, 12, 1)]
    assert ph.watched_months(date(2027, 1, 10), date(2027, 1, 1)) == []


@pytest.mark.parametrize(
    ("data", "start"),
    [
        ({}, None),
        ({CONF_CONTRACT_START_DATE: "2026-11-01"}, date(2026, 11, 1)),
        ({CONF_CONTRACT_START_DATE: "2026-11-15"}, date(2026, 12, 1)),
        # The card a contract was signed on is a month's.
        ({CONF_TARIFF_CARD_DATE: "2026-10-20"}, date(2026, 10, 1)),
        (
            {CONF_CONTRACT_START_DATE: "2026-03-15", CONF_TARIFF_CARD_DATE: "2026-10-20"},
            date(2026, 10, 1),
        ),
        # The last switch recorded, a start date left from before it.
        (
            {
                CONF_CONTRACT_START_DATE: "2026-03-15",
                CONF_PREVIOUS_CONTRACTS: [
                    {
                        CONF_SUPPLIER: "engie",
                        CONF_CONTRACT: "engie_flow",
                        CONF_DSO: DSO_ORES,
                        "until": "2027-02-09",
                    }
                ],
            },
            date(2027, 3, 1),
        ),
    ],
)
def test_the_present_terms_start_with_their_first_whole_month(
    data: dict[str, Any], start: date | None
) -> None:
    assert ph.terms_start(data) == start


# ---- the day's check --------------------------------------------------------


async def test_the_first_run_only_starts_the_watch() -> None:
    coordinator = _coordinator(price_history_since=None)
    with _world({"2026-12": (True, "x")}) as backfill:
        assert await _check(coordinator, "2027-01-10T10:00:00+01:00") == 0
    assert coordinator.price_history_since == date(2027, 1, 1)
    assert coordinator.price_history_day == date(2027, 1, 10)
    coordinator.async_save.assert_awaited_once()
    backfill.assert_not_awaited()


async def test_nothing_is_checked_before_the_household_is_priced() -> None:
    coordinator = _coordinator(household=None)
    with _world({"2026-12": (True, "x")}) as backfill:
        assert await _check(coordinator, "2027-01-10T10:00:00+01:00") == 0
    assert coordinator.price_history_day is None
    backfill.assert_not_awaited()


async def test_nothing_is_checked_without_a_recorder() -> None:
    coordinator = _coordinator()
    hass = SimpleNamespace(config=SimpleNamespace(components=set()))
    with (
        _world({"2026-12": (True, "x")}) as backfill,
        patch.object(ph.dt_util, "now", return_value=datetime(2027, 1, 10, tzinfo=UTC)),
    ):
        assert await ph.settle_price_history(hass, coordinator) == 0  # type: ignore[arg-type]
    assert coordinator.price_history_day is None
    backfill.assert_not_awaited()


async def test_a_settled_month_is_written_once() -> None:
    coordinator = _coordinator()
    with _world({"2026-12": (True, "x")}) as backfill:
        assert await _check(coordinator, "2027-01-10T10:00:00+01:00") == 1
        backfill.assert_awaited_once()
        assert backfill.await_args is not None
        assert backfill.await_args.args[2] == date(2026, 12, 1)
        assert coordinator.price_history == {"2026-12": "settled x"}
        # Once a day: the day's later runs ask for nothing.
        assert await _check(coordinator, "2027-01-10T20:00:00+01:00") == 0
        coordinator.async_fill_month_cards.assert_awaited_once()
        # Nor again on the same figures.
        assert await _check(coordinator, "2027-01-11T10:00:00+01:00") == 0
    backfill.assert_awaited_once()


async def test_a_month_settling_on_other_figures_is_written_again() -> None:
    coordinator = _coordinator(price_history={"2026-12": "settled x"})
    with _world({"2026-12": (True, "y")}) as backfill:
        assert await _check(coordinator, "2027-01-10T10:00:00+01:00") == 1
    backfill.assert_awaited_once()
    assert coordinator.price_history == {"2026-12": "settled y"}


@pytest.mark.parametrize("month", [date(2026, 3, 1), date(2026, 10, 1), date(2026, 11, 1)])
async def test_a_month_is_kept_once_written_for_each_of_its_hours(month: date) -> None:
    """743 hours in March, 745 in October, 720 in November."""
    key = f"{month:%Y-%m}"
    coordinator = _coordinator(price_history_since=month)
    with _world({key: (True, "x")}, short={_PRICE}) as backfill:
        assert await _check(coordinator, "2027-01-10T10:00:00+01:00") == 0
        assert coordinator.price_history == {}
    with _world({key: (True, "x")}) as backfill:
        assert await _check(coordinator, "2027-01-11T10:00:00+01:00") == 1
    backfill.assert_awaited_once()
    assert coordinator.price_history == {key: "settled x"}
    assert _hours(date(2026, 3, 1)) == 743 and _hours(date(2026, 10, 1)) == 745


async def test_a_month_still_to_settle_is_written_on_what_is_known_two_weeks_on() -> None:
    coordinator = _coordinator()
    with _world({"2026-12": (False, "x")}) as backfill:
        assert await _check(coordinator, "2027-01-14T10:00:00+01:00") == 0
        backfill.assert_not_awaited()
        assert await _check(coordinator, "2027-01-15T10:00:00+01:00") == 1
        assert coordinator.price_history == {"2026-12": "open x"}
        assert await _check(coordinator, "2027-01-16T10:00:00+01:00") == 0
        backfill.assert_awaited_once()
    # Its figures move while it is still open: written again.
    with _world({"2026-12": (False, "y")}) as backfill:
        assert await _check(coordinator, "2027-01-17T10:00:00+01:00") == 1
    assert coordinator.price_history == {"2026-12": "open y"}
    # And once it settles.
    with _world({"2026-12": (True, "z")}) as backfill:
        assert await _check(coordinator, "2027-01-18T10:00:00+01:00") == 1
    assert coordinator.price_history == {"2026-12": "settled z"}


async def test_a_month_written_settled_is_never_written_back_open() -> None:
    """An index list that did not read after a restart prices it on an
    earlier month's value again."""
    coordinator = _coordinator(price_history={"2026-12": "settled x"})
    with _world({"2026-12": (False, "y")}) as backfill:
        assert await _check(coordinator, "2027-02-10T10:00:00+01:00") == 0
    backfill.assert_not_awaited()
    assert coordinator.price_history == {"2026-12": "settled x"}


async def test_a_month_the_recorder_holds_nothing_of_is_noted_not_written() -> None:
    coordinator = _coordinator()
    with _world({"2026-12": (True, "x")}, rows=False) as backfill:
        assert await _check(coordinator, "2027-01-10T10:00:00+01:00") == 0
    backfill.assert_not_awaited()
    assert coordinator.price_history == {"2026-12": "settled x"}


async def test_a_month_any_price_sensor_holds_is_written_for_each_holding_it() -> None:
    """One enabled since the month holds none of it, and need not be
    written whole: the others still show it provisional."""
    coordinator = _coordinator()
    holds = {_PRICE: False, _ENERGY: True}
    with _world({"2026-12": (True, "x")}, series=holds, short={_ENERGY}) as backfill:
        assert await _check(coordinator, "2027-01-10T10:00:00+01:00") == 0
        backfill.assert_awaited_once()
        assert coordinator.price_history == {}
    # Each sensor holding it, not only the first.
    both = {_PRICE: True, _ENERGY: True}
    with _world({"2026-12": (True, "x")}, series=both, short={_ENERGY}) as backfill:
        assert await _check(coordinator, "2027-01-11T10:00:00+01:00") == 0
        backfill.assert_awaited_once()
    assert coordinator.price_history == {}
    with _world({"2026-12": (True, "x")}, series=holds, short={_PRICE}) as backfill:
        assert await _check(coordinator, "2027-01-12T10:00:00+01:00") == 1
    assert coordinator.price_history == {"2026-12": "settled x"}


async def test_the_price_per_m3_need_not_be_written_where_the_month_has_no_factor() -> None:
    """Its sensor may hold the month, from a factor no longer known: the
    month is kept on the others, not written again each day."""
    coordinator = _coordinator()
    with _world({"2026-12": (True, "x")}, short={_PER_M3}) as backfill:
        assert await _check(coordinator, "2027-01-10T10:00:00+01:00") == 0
        assert coordinator.price_history == {}
    with _world({"2026-12": (True, "x")}, unpriced={_PER_M3}) as backfill:
        assert await _check(coordinator, "2027-01-11T10:00:00+01:00") == 1
    assert coordinator.price_history == {"2026-12": "settled x"}
    # Another sensor written for none of the month is not kept.
    coordinator = _coordinator()
    with _world({"2026-12": (True, "x")}, unpriced={_ENERGY, _PER_M3}) as backfill:
        assert await _check(coordinator, "2027-01-10T10:00:00+01:00") == 0
    backfill.assert_awaited_once()
    assert coordinator.price_history == {}


async def test_a_price_sensor_the_recorder_does_not_compile_is_neither_asked_nor_required() -> None:
    """Disabled or excluded from the recorder: its rows are not asked for,
    and its count is not waited on."""
    coordinator = _coordinator()
    others = [sid for sid in _SIDS if sid != _PRICE]
    holds = {_PRICE: None, _ENERGY: True}
    with _world(
        {"2026-12": (True, "x")}, series=holds, short={_PRICE}, compiled=others
    ) as backfill:
        assert await _check(coordinator, "2027-01-10T10:00:00+01:00") == 1
    backfill.assert_awaited_once()
    assert coordinator.price_history == {"2026-12": "settled x"}


async def test_nothing_is_read_without_a_price_sensor_compiled() -> None:
    coordinator = _coordinator(price_history={"2025-11": "settled x"})
    with _world({"2026-12": (True, "x")}, compiled=()) as backfill:
        assert await _check(coordinator, "2027-01-10T10:00:00+01:00") == 0
    coordinator.async_fill_month_cards.assert_not_awaited()
    backfill.assert_not_awaited()
    assert coordinator.price_history == {}


async def test_a_price_sensor_not_answering_leaves_the_month_for_tomorrow() -> None:
    coordinator = _coordinator()
    with _world({"2026-12": (True, "x")}, series={_PRICE: True, _ENERGY: None}) as backfill:
        assert await _check(coordinator, "2027-01-10T10:00:00+01:00") == 0
    backfill.assert_not_awaited()
    assert coordinator.price_history == {}


async def test_a_recorder_not_answering_leaves_the_month_for_tomorrow() -> None:
    coordinator = _coordinator()
    with _world({"2026-12": (True, "x")}, rows=None) as backfill:
        assert await _check(coordinator, "2027-01-10T10:00:00+01:00") == 0
    backfill.assert_not_awaited()
    assert coordinator.price_history == {}


async def test_a_month_in_the_year_s_window_is_left_to_the_yearly_backfill() -> None:
    """It draws the window again once an index or a calorific value lands:
    the check only notes what a month was drawn on, once it has."""
    window = {"window_start": lambda today: date(today.year, 1, 1)}
    figures = {"2027-03": (True, "x"), "2026-12": (True, "y")}
    coordinator = _coordinator(backfill_stamp="another year", **window)
    with _world(figures) as backfill:
        assert await _check(coordinator, "2027-05-10T10:00:00+02:00") == 1
    assert backfill.await_args is not None
    assert backfill.await_args.args[2] == date(2026, 12, 1)
    assert coordinator.price_history == {"2026-12": "settled y"}
    coordinator.backfill_stamp = "drawn"
    with _world(figures) as backfill:
        assert await _check(coordinator, "2027-05-11T10:00:00+02:00") == 0
    backfill.assert_not_awaited()
    assert coordinator.price_history == {"2026-12": "settled y", "2027-03": "settled x"}


async def test_no_month_before_the_watch_or_the_present_terms_is_written() -> None:
    asked: list[str] = []

    def figures(_coordinator: Any, month: str) -> tuple[bool, str]:
        asked.append(month)
        return True, "x"

    coordinator = _coordinator(
        price_history_since=date(2026, 10, 1),
        price_history={"2026-09": "settled x", "2026-11": "settled x"},
        _data={CONF_CONTRACT_START_DATE: "2026-11-15"},
    )
    with _world({}) as backfill, patch.object(ph, "month_figures", new=figures):
        assert await _check(coordinator, "2027-01-10T10:00:00+01:00") == 1
    assert asked == ["2026-12"]
    backfill.assert_awaited_once()
    # What is no longer watched is no longer kept.
    assert coordinator.price_history == {"2026-12": "settled x"}


async def test_a_month_with_nothing_to_settle_is_left_alone() -> None:
    coordinator = _coordinator()
    with _world({"2026-12": None}) as backfill:
        assert await _check(coordinator, "2027-01-10T10:00:00+01:00") == 0
    backfill.assert_not_awaited()
    assert coordinator.price_history == {}


async def test_a_card_with_nothing_to_settle_reads_no_card_of_the_months() -> None:
    coordinator = _coordinator(price_history={"2025-11": "settled x"})
    with _world({"2026-12": (True, "x")}, settles=False) as backfill:
        assert await _check(coordinator, "2027-01-10T10:00:00+01:00") == 0
    coordinator.async_fill_month_cards.assert_not_awaited()
    backfill.assert_not_awaited()
    # What is no longer watched is still let go.
    assert coordinator.price_history == {}
    coordinator.async_save.assert_awaited_once()


async def test_the_check_stops_once_the_entry_is_gone() -> None:
    coordinator = _coordinator(_set_up=lambda: False)
    with _world({"2026-12": (True, "x")}) as backfill:
        assert await _check(coordinator, "2027-01-10T10:00:00+01:00") == 0
    backfill.assert_not_awaited()
    assert coordinator.price_history == {}


async def test_a_failing_check_is_logged_and_tried_tomorrow(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(_coordinator: Any, _month: str) -> None:
        raise RuntimeError("broken")

    coordinator = _coordinator()
    with (
        _world({}) as backfill,
        patch.object(ph, "month_figures", new=broken),
        caplog.at_level(logging.ERROR),
    ):
        assert await _check(coordinator, "2027-01-10T10:00:00+01:00") == 0
    assert "price history check failed" in caplog.text
    assert coordinator.price_history_day == date(2027, 1, 10)
    backfill.assert_not_awaited()


# ---- what a month settles on -------------------------------------------------

_DATA = {
    CONF_REGION: REGION_WALLONIA,
    CONF_DSO: DSO_ORES,
    CONF_SUPPLIER: "engie",
    CONF_CONTRACT: "engie_flow",
    CONF_ANNUAL_CONSUMPTION_KWH: 17_000.0,
    CONF_CONVERSION_MODE: CONVERSION_MANUAL,
    CONF_CONVERSION_FACTOR: 11.5,
    CONF_CARD_ARCHIVE: False,
}
_STATION = {CONF_CONVERSION_MODE: CONVERSION_STATION, CONF_STATION: "541448965000143475"}


def _card(energy: Any = None) -> Any:
    """The Engie Flow September card, on ``energy`` where one is given."""
    september = engie.parse_snapshot(
        "engie_flow", REGION_WALLONIA, fixture_text("engie", "G_FLOW_R_GREY_C_I_24_W_F_202609.pdf")
    )
    return september if energy is None else replace(september, energy=energy)


def _flow(hass: HomeAssistant, card: Any = None, **data: Any) -> GasCoordinator:
    """An Engie Flow coordinator priced on the September card, which is
    every month's own, on ZTPDAM published to August."""
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data={**_DATA, **data})
    entry.add_to_hass(hass)
    coordinator = GasCoordinator(hass, entry)
    card = card or _card()
    coordinator._snapshot = card
    coordinator.household = Household(dso=DSO_ORES, caliber="q10", annual_kwh=17_000.0)
    coordinator._index_table = {"ZTPDAM": {"2026-07": 53.116, "2026-08": 61.537}}
    coordinator._month_card = lambda _month: card  # type: ignore[assignment]
    return coordinator


async def test_an_indexed_month_settles_once_its_own_value_is_out(hass: HomeAssistant) -> None:
    coordinator = _flow(hass)
    august = ph.month_figures(coordinator, "2026-08")
    september = ph.month_figures(coordinator, "2026-09")
    assert august is not None and august[0]
    # Priced on August's value while September's is still to come.
    assert september is not None and not september[0]
    assert '["2026-08", false]' in september[1]
    assert coordinator._index_table is not None
    coordinator._index_table["ZTPDAM"]["2026-09"] = 70.0
    settled = ph.month_figures(coordinator, "2026-09")
    assert settled is not None and settled[0] and settled[1] != september[1]


async def test_the_calorific_value_counts_where_a_station_prices_the_m3(
    hass: HomeAssistant,
) -> None:
    coordinator = _flow(hass, **_STATION)
    coordinator._gcv = {"2026-07": 11.2}
    waiting = ph.month_figures(coordinator, "2026-08")
    assert waiting is not None and not waiting[0]
    coordinator._gcv["2026-08"] = 11.4
    settled = ph.month_figures(coordinator, "2026-08")
    assert settled is not None and settled[0] and settled[1] != waiting[1]


async def test_a_fixed_price_settles_with_its_calorific_value_alone(hass: HomeAssistant) -> None:
    fixed = _card(FixedRates(price=0.05))
    assert ph.month_figures(_flow(hass, fixed), "2026-08") is None
    coordinator = _flow(hass, fixed, **_STATION)
    coordinator._gcv = {"2026-08": 11.4}
    state = ph.month_figures(coordinator, "2026-08")
    assert state is not None and state[0]


async def test_a_price_the_card_gives_as_an_estimate_never_settles(hass: HomeAssistant) -> None:
    estimate = _card(VariableRates(price=0.05, formula="TTF + 1"))
    state = ph.month_figures(_flow(hass, estimate), "2026-08")
    assert state is not None and not state[0]


async def test_a_price_the_card_states_settles_like_a_fixed_one(hass: HomeAssistant) -> None:
    stated = _card(VariableRates(price=0.05))
    assert ph.month_figures(_flow(hass, stated), "2026-08") is None


async def test_station_mode_with_no_station_has_no_calorific_value_to_wait_on(
    hass: HomeAssistant,
) -> None:
    fixed = _card(FixedRates(price=0.05))
    coordinator = _flow(hass, fixed, **{CONF_CONVERSION_MODE: CONVERSION_STATION})
    assert ph.month_figures(coordinator, "2026-08") is None


@pytest.mark.parametrize(
    ("energy", "data", "settles"),
    [
        (None, {}, True),
        (VariableRates(price=0.05, formula="TTF + 1"), {}, True),
        (VariableRates(price=0.05), {}, False),
        (FixedRates(price=0.05), {}, False),
        (FixedRates(price=0.05), _STATION, True),
        (FixedRates(price=0.05), {CONF_CONVERSION_MODE: CONVERSION_STATION}, False),
    ],
)
async def test_whether_anything_may_settle_is_read_off_the_running_card(
    hass: HomeAssistant, energy: Any, data: dict[str, Any], settles: bool
) -> None:
    coordinator = _flow(hass, _card(energy), **data)
    assert ph.may_settle(coordinator, date(2027, 1, 10)) is settles


async def test_nothing_may_settle_before_a_card_is_read(hass: HomeAssistant) -> None:
    coordinator = _flow(hass)
    coordinator._snapshot = None
    assert not ph.may_settle(coordinator, date(2027, 1, 10))


async def test_a_month_its_own_card_cannot_price_is_not_watched(hass: HomeAssistant) -> None:
    """One missing the household's DSO or tier, as the running costs skip."""
    coordinator = _flow(hass)
    with patch.object(coordinator, "month_price", return_value=None):
        assert ph.month_figures(coordinator, "2026-08") is None


async def test_a_month_without_a_card_of_its_own_is_not_watched(hass: HomeAssistant) -> None:
    coordinator = _flow(hass)
    coordinator._month_card = lambda _month: None  # type: ignore[assignment]
    assert ph.month_figures(coordinator, "2026-08") is None


# ---- the store --------------------------------------------------------------


async def test_the_check_is_stored_with_the_settings_it_watches_under(
    hass: HomeAssistant,
) -> None:
    coordinator = _flow(hass)
    assert coordinator._price_history_blob() is None
    coordinator.price_history_day = date(2026, 12, 19)
    coordinator.price_history_since = date(2026, 12, 1)
    coordinator.price_history = {"2026-11": "settled x"}
    blob = coordinator._price_history_blob()
    restored = _flow(hass)
    restored._restore_price_history(blob)
    assert restored.price_history_day == date(2026, 12, 19)
    assert restored.price_history_since == date(2026, 12, 1)
    assert restored.price_history == {"2026-11": "settled x"}


@pytest.mark.freeze_time("2026-12-19 10:00:00+01:00")
async def test_an_edit_starts_the_watch_again_after_the_running_month(
    hass: HomeAssistant,
) -> None:
    coordinator = _flow(hass)
    coordinator.price_history_day = date(2026, 12, 19)
    coordinator.price_history_since = date(2026, 3, 1)
    coordinator.price_history = {"2026-11": "settled x"}
    # Saved by the coordinator the edit is about to replace, after the edit:
    # stored under the settings it watched under, not the new ones.
    hass.config_entries.async_update_entry(
        coordinator.entry, data={**coordinator.entry.data, CONF_ANNUAL_CONSUMPTION_KWH: 9_000.0}
    )
    blob = coordinator._price_history_blob()
    assert blob is not None and blob["settings"] == coordinator.price_history_settings
    restored = GasCoordinator(hass, coordinator.entry)
    assert restored.price_history_settings != coordinator.price_history_settings
    restored._restore_price_history(blob)
    assert restored.price_history_since == date(2027, 1, 1)
    assert restored.price_history == {}


@pytest.mark.freeze_time("2026-12-19 10:00:00+01:00")
async def test_a_meter_renamed_keeps_the_watch(hass: HomeAssistant) -> None:
    """A renamed meter is followed into the settings: the watch goes on."""
    coordinator = _flow(hass, **{CONF_GAS_METER: "sensor.gas"})
    coordinator.price_history_day = date(2026, 12, 19)
    coordinator.price_history_since = date(2026, 3, 1)
    coordinator.price_history = {"2026-11": "settled x"}
    blob = coordinator._price_history_blob()
    hass.config_entries.async_update_entry(
        coordinator.entry, data={**coordinator.entry.data, CONF_GAS_METER: "sensor.gas_meter"}
    )
    restored = GasCoordinator(hass, coordinator.entry)
    restored._restore_price_history(blob)
    assert restored.price_history_since == date(2026, 3, 1)
    assert restored.price_history == {"2026-11": "settled x"}


@pytest.mark.parametrize("blob", [None, "x", {}, {"day": "never"}, {"day": 5}])
async def test_a_stored_check_that_does_not_read_starts_afresh(
    hass: HomeAssistant, blob: Any
) -> None:
    coordinator = _flow(hass)
    coordinator._restore_price_history(blob)
    assert coordinator.price_history_day is None
    assert coordinator.price_history_since is None
    assert coordinator.price_history == {}
