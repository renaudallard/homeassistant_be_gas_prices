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

"""What the meter's gas over a closed run of days cost, priced here.

For the bill_cost action, which a supplier's bill is held against: the days
it covers are billed the way the running costs bill the year, each month on
its own card with the energy leg the contract is billed on, at the volume
the last tick priced the tier and the excise slices on. A month without a
card of its own is billed on the last month's, or on the card in hand.

Only the current contract is priced: a window reaching back before its start
date or the last recorded switch is refused rather than billed on the wrong supplier.
"""

from __future__ import annotations

from datetime import UTC, date, timedelta
from typing import TYPE_CHECKING

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util
from homeassistant.util.json import JsonValueType

from . import fluvius, network_sheet
from .bill import month_key
from .bill_check import ENERGY, SUPPLIER_FEE
from .const import (
    CONF_MANUAL_FEE,
    DOMAIN,
    FLUVIUS_KEYS,
    MEASURED_YEAR_GAP_DAYS,
    SUPPLIER_CUSTOM,
)
from .contract_periods import (
    belgian_today,
    card_key_due,
    published_months,
    signing_keys,
    signing_keys_due,
)
from .gas_meter import (
    MeterKind,
    RecorderUnavailable,
    consumption,
    daily_changes,
    hourly_changes,
    statistic_kind,
)
from .manual_rate import KWH_FIGURES, typed_figure
from .pricing import PricingError
from .providers._messages import shown_text
from .running_costs import RunningCosts, months_between, running_costs, to_kwh

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .coordinator import GasCoordinator
    from .coordinator_inputs import _InputsMixin
    from .providers.base import SupplierSnapshot


def _invalid(key: str, **placeholders: str) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN, translation_key=key, translation_placeholders=placeholders
    )


def _failed(key: str, **placeholders: str) -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN, translation_key=key, translation_placeholders=placeholders
    )


def earliest_bill_day(today: date) -> date:
    """The first day a bill can start on: 1 January two years back, so a
    yearly bill is priced until the next one comes. Its months, 36 at most,
    are within what the card archive keeps (coordinator_inputs.BILL_MONTHS);
    one whose index the supplier no longer publishes is priced
    provisionally, and named so."""
    return date(today.year - 2, 1, 1)


def check_window(coordinator: GasCoordinator, start: date, end: date, today: date) -> None:
    """Refuse a window that is not a closed run of days of the current
    contract the cards reach back to."""
    if end < start:
        raise _invalid("window_reversed")
    if end >= today:
        raise _invalid("window_not_closed")
    earliest = earliest_bill_day(today)
    if start < earliest:
        raise _invalid("bill_start_too_early", earliest=earliest.isoformat())
    began = coordinator.contract_day()
    if began is not None and start < began:
        raise _invalid("window_before_switch", switched=began.isoformat())


def _signed_figures(coordinator: _InputsMixin) -> tuple[str, ...]:
    """What the card a contract was signed on prices a kWh on, by the names
    the household types it under: nothing for a variable product or the
    custom supplier's."""
    if coordinator.extractor.id == SUPPLIER_CUSTOM:
        return ()
    contracts = coordinator.extractor.contracts
    kind = next((c.kind for c in contracts if c.id == coordinator.contract), "")
    return KWH_FIGURES.get(kind, ())


def _signed_keys(coordinator: _InputsMixin) -> list[str]:
    """Where the card the contract was signed on is kept, its month last
    (``signing_keys``): every month's energy and fee are billed off it
    (``bill.contract_leg``). Empty where the entry names no such card, or
    the contract's energy is no signed figure."""
    if not _signed_figures(coordinator):
        return []
    return signing_keys(coordinator._data, coordinator.extractor)


def signing_month_not_read(coordinator: _InputsMixin, due: date) -> str | None:
    """The month of the card the contract was signed on (:func:`_signed_keys`),
    where reading it failed just now: the contract is billed meanwhile off
    each month's own, or off the month's card where the day's, for a
    supplier that reissues within a month, failed, as it can while that
    month still runs. None where its card is held, or no card of it is
    published: an answer, not a failure (:func:`terms_not_held`). Figures
    the household typed in full do not clear it: the signing card also says
    which months a fee is waived for (``bill.fee_waiver``)."""
    keys = _signed_keys(coordinator)
    if not keys:
        return None

    def failed(key: str) -> bool:
        # A read that failed leaves no row; one that found no card leaves
        # an empty one.
        return card_key_due(key, due) and (
            coordinator._months.get(
                coordinator.extractor.id, coordinator.contract, coordinator.region, key
            )
            is None
        )

    if len(keys) > 1 and failed(keys[0]):
        return keys[-1]
    return keys[-1] if coordinator._signing_card() is None and failed(keys[-1]) else None


def terms_not_held(coordinator: _InputsMixin, due: date) -> tuple[str, ...]:
    """Which of the energy and the supplier's fee, by ``bill_check``'s names,
    are billed off each month's own card for good: nobody holds the card the
    contract was signed on (:func:`_signed_keys`), and the household did not
    type the figures it gave."""
    keys = _signed_keys(coordinator)
    if (
        not keys
        # The last card asked for is the month's, once the month is over.
        or not card_key_due(keys[-1], due)
        or coordinator._signing_card() is not None
        or signing_month_not_read(coordinator, due) is not None
    ):
        return ()
    billed = {ENERGY: _signed_figures(coordinator), SUPPLIER_FEE: (CONF_MANUAL_FEE,)}
    return tuple(
        line
        for line, figures in billed.items()
        if any(typed_figure(coordinator._data, figure) is None for figure in figures)
    )


async def _edges_read(
    hass: HomeAssistant, meter: str, kind: MeterKind, start: date, end: date
) -> bool:
    """Whether the meter recorded the last hour before ``start`` and the
    last hour of ``end``. A day is on record with a single hour: an outage
    from late in either day running past midnight leaves it so, and the
    gas of its last hours on a day back across the window's edge. The last
    hour of a local day is one UTC hour, clock change or not."""
    for day in (start, end + timedelta(days=1)):
        midnight = dt_util.start_of_local_day(day).astimezone(UTC)
        if not await hourly_changes(hass, meter, kind, midnight - timedelta(hours=1), midnight):
            return False
    return True


async def window_cost(
    coordinator: GasCoordinator, start: date, end: date
) -> dict[str, JsonValueType]:
    """What the gas the meter recorded from ``start`` to ``end`` cost, VAT
    included, with the kWh, how much of the window the meter covers and
    which months are priced on another month's card or provisionally."""
    today = dt_util.now().date()
    check_window(coordinator, start, end, today)
    snapshot = coordinator._snapshot
    household = coordinator.household
    if snapshot is None or household is None:
        raise _failed("nothing_priced_yet")
    meter = coordinator.meter
    if meter is None:
        raise _failed("no_meter")
    due = belgian_today()
    due_months = [month for month in months_between(start, end) if card_key_due(month, due)]
    await coordinator.async_fill_month_cards(
        published_months(
            due_months, coordinator.extractor, coordinator.contract, coordinator.region
        )
        # And the card the contract was signed on, which every month's
        # energy is billed off: a read of it that failed is asked again.
        + signing_keys_due(coordinator._data, coordinator.extractor, due, due_months)
    )
    # The tick reads this year's sheets only: the window's earlier years
    # need theirs for the data management fee a Flemish card may leave out
    # and the network a card takes off its DSO's sheet.
    for year in range(start.year, end.year + 1):
        if household.dso in FLUVIUS_KEYS:
            await fluvius.ensure_tariff_sheet(coordinator._session, year)
        await network_sheet.ensure_network_sheet(
            coordinator._session, snapshot, household.dso, year
        )
    try:
        kind = await statistic_kind(coordinator.hass, meter)
        # Read ahead of the window, as the year is: the first day returned
        # is measured against the last total before the read, and may hold
        # an outage's gas.
        ahead = start - timedelta(days=MEASURED_YEAR_GAP_DAYS + 1)
        changes = (
            {} if kind is None else await daily_changes(coordinator.hass, meter, kind, ahead, end)
        )
        # Every day from the one before the window, which its first day is
        # measured from, to its last: a meter whose count starts over each
        # day or cycle loses an outage's gas with no day going negative.
        wanted = [start + timedelta(days=n) for n in range(-1, (end - start).days + 1)]
        whole = (
            kind is not None
            and all(day in changes for day in wanted)
            and await _edges_read(coordinator.hass, meter, kind, start, end)
        )
    except RecorderUnavailable as err:
        raise _failed("meter_not_read", error=str(err)) from err
    kwh_days = to_kwh(consumption(changes), coordinator._factor_for(kind), start)
    if kwh_days is None:
        raise _failed("no_conversion_factor")

    end_month = month_key(end)
    end_card = (
        coordinator._running_card()
        if end_month == month_key(today)
        else coordinator._month_card(end_month)
    )
    stand_in = end_card is None
    costs: RunningCosts | None = None
    error: PricingError | None = None
    cards: list[SupplierSnapshot] = [] if end_card is None else [end_card]
    if end_card is not snapshot:
        cards.append(snapshot)
    for card in cards:
        try:
            costs = running_costs(
                kwh_days=kwh_days,
                today=end,
                window_start=start,
                household=household,
                current_card=card,
                month_card=coordinator._month_card,
                energy_for=coordinator._energy_for,
                table=coordinator._index_table,
                fee_waived=coordinator._fee_waived(),
            )
        except PricingError as err:
            # The last month's own card cannot price the household: the
            # card in hand stands in, as in the running costs.
            error = err
            stand_in = True
            continue
        break
    if costs is None:
        raise _failed("window_not_priced", error=shown_text(str(error)))

    on_record = sorted(day for day in changes if start <= day <= end)
    signing_not_read = signing_month_not_read(coordinator, due)
    own_card: list[JsonValueType] = []
    if terms_not_held(coordinator, due):
        own_card.extend(months_between(start, end))
    stand_ins: list[JsonValueType] = list(costs.months_on_current_card)
    if stand_in and end_month not in stand_ins:
        stand_ins.append(end_month)
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "cost": round(costs.current_year_cost, 2),
        "kwh": round(costs.ytd_kwh, 3),
        # Whether the meter holds the whole window: every day of it and the
        # one before, the hours at both edges, and no day whose total the
        # recorder started over, losing its gas.
        # The card the contract was signed on not held is no figure to hold
        # a bill against either: every month was billed off its own card.
        "covered": whole
        and all(changes[day] >= 0.0 for day in on_record)
        and signing_not_read is None
        and not own_card,
        "days": (end - start).days + 1,
        "days_on_record": len(on_record),
        "first_day_on_record": on_record[0].isoformat() if on_record else None,
        "annual_kwh": round(household.annual_kwh, 1),
        "months_on_stand_in_card": stand_ins,
        "signing_month_not_read": signing_not_read,
        "months_on_own_card": own_card,
        "provisional_months": [bill.month for bill in costs.months if bill.provisional],
        "months": [
            {
                "month": bill.month,
                "kwh": round(bill.kwh, 3),
                "days": bill.days,
                "energy": round(bill.energy_cost, 2),
                "network": round(bill.network_cost, 2),
                "taxes": round(bill.taxes_cost, 2),
                "fixed": round(bill.fixed_cost, 2),
                "total": round(bill.total, 2),
            }
            for bill in costs.months
        ],
    }
