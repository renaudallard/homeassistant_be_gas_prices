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

"""The price history of last year's months written again once they settle.

The price sensors' long-term statistics hold what the sensors showed at the
time. While a month runs, an indexed contract shows a provisional price, on
the last index value published or the card's estimate, and the price per
cubic metre one on the last calorific value the station published. Within
the year the yearly backfill (``backfill.py``) draws every month again once
an index or a calorific value lands; a month before the year's window it no
longer reaches, December once January has begun, kept the provisional one.

Once a day each closed month of the last twelve is checked, on its own card
priced as the backfill prices it. One on an index, or on a price its card
gives as an estimate, or priced per cubic metre on a station's calorific
values, is settled once the price is the one the month settles at
(``is_provisional``) and its calorific value is its own. A month before the
window whose figures (``month_figures``) are not the ones its history was
last written on has its price sensors written again, where the recorder
holds rows of any of them for it; one in the window is the yearly
backfill's, and its figures are only noted once that has drawn the year. A
month still to settle two weeks after it closed is written on what is
known, and again as that moves and once it settles; a month written settled
is never written back to a provisional price. The figures are kept once
each price sensor holding the month is written for every hour of it, the
one per cubic metre only where the month has a factor to write it on.

An entry whose running card, as the household is billed on it, prices
nothing that settles after the month, and that no station's calorific
values price per cubic metre, reads no card of the months.

Only the months on the entry's present terms are written: none before the
watch began (the running month when it first ran, or the month after any
setting was edited), nor before the first whole month of the contract (its
start date, the month of the card it was signed on, the last switch
recorded). A month with no card of its own held is never written: today's
card says nothing of it.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .backfill import (
    _SERIES,
    _statistic_id,
    backfill_prices,
    year_stamp,
)
from .backfill_cost import _read
from .bill import add_months, is_provisional, month_key, priced_month
from .const import (
    CONF_CONTRACT_START_DATE,
    CONF_STATION,
    CONF_TARIFF_CARD_DATE,
    CONVERSION_MANUAL,
)
from .contract_periods import parse_date, published_months, switch_day
from .coordinator import GasCoordinator
from .gas_meter import compiled
from .providers._rates import EnergyRates, IndexedRates, VariableRates
from .vat_rates import residential_vat

_LOGGER = logging.getLogger(__name__)

# The closed months watched: a quarter's index comes out in the weeks after
# it, so a year covers it whatever month it closes in.
WATCHED_MONTHS = 12
# How long after its end a month still to settle waits before it is written
# on what is known: the next card names a month's index in its first days.
UNSETTLED_AFTER = timedelta(days=14)
# The marks a month's figures are kept under.
_SETTLED, _OPEN = "settled ", "open "


def first_whole_month(day: date) -> date:
    """The first month ``day`` covers whole."""
    return day if day.day == 1 else add_months(day.replace(day=1), 1)


def watched_months(today: date, since: date) -> list[date]:
    """The closed months checked on ``today``, oldest first, none before
    ``since``."""
    running = today.replace(day=1)
    months = [add_months(running, -n) for n in range(WATCHED_MONTHS, 0, -1)]
    return [month for month in months if month >= since]


def terms_start(data: Mapping[str, Any]) -> date | None:
    """The first month the entry's present contract covers whole: after its
    start date, the month of the card it was signed on and the last switch
    recorded. None where the entry names none of them."""
    days = [
        day
        for day in (
            parse_date(data.get(CONF_CONTRACT_START_DATE)),
            switch_day(data),
        )
        if day is not None
    ]
    card = parse_date(data.get(CONF_TARIFF_CARD_DATE))
    if card is not None:
        days.append(card.replace(day=1))
    return first_whole_month(max(days)) if days else None


def _indexed(energy: EnergyRates) -> bool:
    """Whether ``energy`` is priced on an index, or at a price its card
    gives as an estimate: what moves after the month."""
    return isinstance(energy, IndexedRates) or (
        isinstance(energy, VariableRates) and energy.estimate
    )


def _station(coordinator: GasCoordinator) -> bool:
    """Whether a station's calorific values price the cubic metre."""
    return coordinator._conversion_mode() != CONVERSION_MANUAL and bool(
        coordinator._data.get(CONF_STATION)
    )


def may_settle(coordinator: GasCoordinator, today: date) -> bool:
    """Whether any month can have a price to settle, read off the running
    card as the household is billed on it, before any card of the months
    is read."""
    if _station(coordinator):
        return True
    card = coordinator._snapshot
    return card is not None and _indexed(coordinator._energy_for(card, residential_vat(today)))


def month_figures(coordinator: GasCoordinator, month: str) -> tuple[bool, str] | None:
    """Whether ``month`` is settled, with the figures it settles on: its
    energy leg's kind, the price of one on an index or an estimate with the
    index value's month, and the month of the calorific value per cubic
    metre where a station's prices it; a value held is never revised. None
    where nothing in it settles after the month, or it has no card of its
    own the household is priced on."""
    card = coordinator._month_card(month)
    if card is None or coordinator.month_price(month, own_card=True) is None:
        return None
    priced, price, index = priced_month(
        card, coordinator._energy_for, coordinator._index_table, month
    )
    energy = priced.energy
    indexed = _indexed(energy)
    station = _station(coordinator)
    if not indexed and not station:
        return None
    published = coordinator._m3_factor(month)[1] if station else None
    settled = not is_provisional(card, energy, index, month) and (not station or published == month)
    figures = [
        type(energy).__name__,
        price if indexed else None,
        None if index is None else [index.month, index.stand_in],
        published,
    ]
    return settled, json.dumps(figures)


async def _holding(
    hass: HomeAssistant, sids: list[str], first: datetime, end: datetime
) -> list[str] | None:
    """Those of ``sids`` the recorder holds rows of in the month from
    ``first`` to ``end``, each asked on its own: a sensor enabled since
    holds none, while the others hold the month as they showed it. None
    where one did not answer. A month none holds is not written into: the
    history is the one the recorder has."""
    holding: list[str] = []
    for sid in sids:
        found = await _held_in(hass, sid, first, end)
        if found is None:
            return None
        if found:
            holding.append(sid)
    return holding


async def _held_in(hass: HomeAssistant, sid: str, first: datetime, end: datetime) -> bool | None:
    """Whether the recorder holds rows of ``sid`` at either end of the month
    from ``first`` to ``end``, or None where it did not answer."""
    for start in (end - timedelta(days=2), first):
        rows = await _read(hass, sid, start, start + timedelta(days=2), "hour")
        if rows is None:
            return None
        if rows:
            return True
    return False


async def settle_price_history(hass: HomeAssistant, coordinator: GasCoordinator) -> int:
    """Run the day's check once a day, and return how many months it wrote
    again."""
    today = dt_util.now().date()
    if (
        "recorder" not in hass.config.components
        or coordinator.household is None
        or coordinator.price_history_day == today
    ):
        return 0
    coordinator.price_history_day = today
    if coordinator.price_history_since is None:
        # The watch begins now: the months before were drawn by the yearly
        # backfill, or by the live sensors, and are left as they are.
        coordinator.price_history_since = today.replace(day=1)
        await coordinator.async_save()
        return 0
    try:
        return await _settle(hass, coordinator, today, coordinator.price_history_since)
    except Exception:
        # A background job with nobody watching: tried again tomorrow.
        _LOGGER.exception("price history check failed")
        return 0


async def _settle(
    hass: HomeAssistant, coordinator: GasCoordinator, today: date, since: date
) -> int:
    entry_id = coordinator.entry.entry_id
    sids = [
        series
        for key, _unit in _SERIES
        if (series := _statistic_id(hass, entry_id, key)) is not None and compiled(hass, series)
    ]
    # The price per cubic metre has none where the month has no factor.
    per_m3 = _statistic_id(hass, entry_id, "current_price_m3")
    held = coordinator.price_history
    terms = terms_start(coordinator._data)
    months = watched_months(today, since if terms is None else max(since, terms))
    for key in [key for key in held if key not in {month_key(m) for m in months}]:
        del held[key]
    if not sids or not months or not may_settle(coordinator, today):
        await coordinator.async_save()
        return 0
    await coordinator.async_fill_month_cards(
        published_months(
            [month_key(m) for m in months],
            coordinator.extractor,
            coordinator.contract,
            coordinator.region,
        )
    )
    window = coordinator.window_start(today)
    # Whether the yearly backfill has drawn the window on what it is priced
    # from now.
    drawn = coordinator.backfill_stamp == year_stamp(coordinator, today)
    written = 0
    for month in months:
        key = month_key(month)
        following = add_months(month, 1)
        state = month_figures(coordinator, key)
        if state is None:
            continue
        settled, figures = state
        if settled:
            figures = _SETTLED + figures
        elif held.get(key, "").startswith(_SETTLED) or today < following + UNSETTLED_AFTER:
            # Still to settle: written two weeks on, on what is known, and
            # never over a month written settled.
            continue
        else:
            figures = _OPEN + figures
        if held.get(key) == figures:
            continue
        if following > window:
            if drawn:
                held[key] = figures
            continue
        first = dt_util.as_utc(dt_util.start_of_local_day(month))
        end = dt_util.as_utc(dt_util.start_of_local_day(following))
        holding = await _holding(hass, sids, first, end)
        if holding is None:
            continue
        if not holding:
            held[key] = figures
            continue
        if not coordinator._set_up():
            break
        counts = await backfill_prices(hass, coordinator, month, end=following)
        # Kept only once each price sensor holding the month is written for
        # each of its hours, the one per cubic metre where it has a factor.
        hours = (end - first) // timedelta(hours=1)
        if any(
            counts.get(sid) != hours for sid in holding if sid != per_m3 or counts.get(sid) != 0
        ):
            continue
        written += 1
        held[key] = figures
        _LOGGER.debug("price history of %s written again for %s", key, entry_id)
        # Kept month by month: a restart midway does not write them again.
        await coordinator.async_save()
    await coordinator.async_save()
    return written
