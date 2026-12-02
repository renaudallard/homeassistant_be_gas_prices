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

"""Billing a month and walking the year, without Home Assistant."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta

import pytest

from custom_components.be_gas_prices.bill import (
    IndexValue,
    MonthBill,
    bill_month,
    card_leg,
    contract_leg,
    fee_waiver,
    index_for,
    merged_index,
    resolve_energy_price,
)
from custom_components.be_gas_prices.const import (
    CALIBER_Q10,
    CONF_MANUAL_BASE,
    CONF_MANUAL_FACTOR,
    CONF_MANUAL_PRICE,
    CONF_SUPPLIER,
    DSO_FLUVIUS_ANTWERPEN,
    DSO_ORES,
    REGION_FLANDERS,
    REGION_WALLONIA,
    SUPPLIER_CUSTOM,
    VAT_RATE_REDUCED,
)
from custom_components.be_gas_prices.gas_meter import spread_outages
from custom_components.be_gas_prices.providers import engie, sparki
from custom_components.be_gas_prices.providers._network import excise_bands
from custom_components.be_gas_prices.providers._rates import (
    FixedRates,
    IndexedRates,
    VariableRates,
)
from custom_components.be_gas_prices.providers.base import SupplierSnapshot
from custom_components.be_gas_prices.running_costs import (
    Household,
    RunningCosts,
    _remaining_days_last_year,
    meter_coverage,
    meter_start,
    rolling_year_kwh,
    running_costs,
    to_kwh,
)
from tests import fixture_text

TABLE = {"ZTPDAM": {"2026-07": 53.116, "2026-08": 61.537}}


def _flow() -> SupplierSnapshot:
    return engie.parse_snapshot(
        "engie_flow", REGION_WALLONIA, fixture_text("engie", "G_FLOW_R_GREY_C_I_24_W_F_202609.pdf")
    )


def test_index_for_prefers_the_month_then_the_latest_before_it() -> None:
    assert index_for(TABLE, "ZTPDAM", "2026-07").value == 53.116  # type: ignore[union-attr]
    provisional = index_for(TABLE, "ZTPDAM", "2026-09")
    assert provisional is not None
    assert (provisional.value, provisional.month) == (61.537, "2026-08")
    assert index_for(TABLE, "ZTPDAM", "2026-06") is None
    assert index_for(None, "ZTPDAM", "2026-09") is None
    assert index_for(TABLE, "ZTP101", "2026-09") is None


def test_a_value_the_source_no_longer_gives_is_kept_for_a_closed_month() -> None:
    held = {
        "TTF_RLP": {"2026-02": 33.3, "2026-03": 51.0, "2026-10": 76.0},
        "OLD": {"2026-01": 30.0},
    }
    fetched = {"TTF_RLP": {"2026-03": 51.26, "2026-09": 75.35}}
    assert merged_index(held, fetched, "2026-10") == {
        # February dropped by the source, March corrected by it; October's
        # forward value is the source's alone and goes with it.
        "TTF_RLP": {"2026-02": 33.3, "2026-03": 51.26, "2026-09": 75.35},
        "OLD": {"2026-01": 30.0},
    }
    assert merged_index(None, fetched, "2026-10") == fetched
    assert fetched == {"TTF_RLP": {"2026-03": 51.26, "2026-09": 75.35}}


def test_an_indexed_leg_is_priced_on_its_month() -> None:
    energy = _flow().energy
    assert isinstance(energy, IndexedRates)
    price, value = resolve_energy_price(energy, TABLE, "2026-07")
    assert value is not None and value.month == "2026-07"
    assert price == pytest.approx(energy.at(53.116))
    # No table: the card's printed figure.
    price, value = resolve_energy_price(energy, None, "2026-07")
    assert (price, value) == (pytest.approx(0.07643), None)


def test_a_fixed_leg_ignores_the_index() -> None:
    fixed = FixedRates(price=0.08, yearly_fixed_fee=60.0)
    assert resolve_energy_price(fixed, TABLE, "2026-07") == (0.08, None)


def _sparki(name: str) -> SupplierSnapshot:
    return sparki.parse_snapshot(
        "sparki_self_service",
        REGION_FLANDERS,
        fixture_text(
            "sparki", f"Sparki_Tariefkaart_{name}_Particulier_SelfService_Gas_NL.pdf", "layout"
        ),
        "u",
    )


def test_a_variable_price_set_by_a_formula_is_provisional() -> None:
    """Sparki prints an estimate of "((0,105*TTF)+0,8)*1,06" and bills the
    formula, on an index it publishes no value of; the social tariff's CREG
    price is the month's own."""
    card = _sparki("september")
    bill = bill_month(
        month="2026-09",
        card=card,
        energy_for=card_leg,
        table=None,
        dso=DSO_FLUVIUS_ANTWERPEN,
        annual_kwh=10_000.0,
        caliber=CALIBER_Q10,
        kwh=1000.0,
        days=30,
        days_in_year=365,
    )
    assert bill.provisional
    assert not VariableRates(price=0.06).estimate


def test_a_variable_contract_is_billed_on_the_card_of_the_month() -> None:
    """The supplier sets a variable price every month, so a contract signed
    in August is billed at September's price in September."""
    august, september = _sparki("augustus").energy, _sparki("september").energy
    assert august.price != september.price
    assert contract_leg(september, august, {}, VAT_RATE_REDUCED) is september


def test_a_fixed_contract_keeps_the_price_it_was_signed_at() -> None:
    signed = FixedRates(price=0.10, yearly_fixed_fee=60.0)
    assert contract_leg(FixedRates(price=0.07), signed, {}, VAT_RATE_REDUCED) is signed


def test_a_signed_formula_moves_with_the_index_its_month_card_implies() -> None:
    """With no index values published (Ecofix), the formula signed at 60
    EUR/MWh is priced at the 65 the card of the month prints its price at,
    not held at the signing month's price."""
    signed = IndexedRates(factor=0.001, base=0.004, index="TTF", price=0.064)
    own = IndexedRates(factor=0.0011, base=0.005, index="TTF", price=0.0765)
    assert contract_leg(own, signed, {}, VAT_RATE_REDUCED).price == pytest.approx(signed.at(65.0))
    # Typed figures are priced at the same index.
    typed = contract_leg(
        own, signed, {CONF_MANUAL_FACTOR: 0.1, CONF_MANUAL_BASE: 0.2}, VAT_RATE_REDUCED
    )
    assert typed.price == pytest.approx((0.1 * 65.0 + 0.2) / 100.0 * 1.06)
    # No signing card and nothing typed: the card's own leg as printed.
    assert contract_leg(own, None, {}, VAT_RATE_REDUCED) is own


def test_a_signed_formula_before_the_first_index_value_moves_with_its_card() -> None:
    """A supplier whose index values start after the month billed (Trevion's
    begin in March 2026) prices January as if it published none: a signed or
    typed formula at the index the card of the month implies, and from its
    first value on, at the values it publishes."""
    signed = IndexedRates(factor=0.001, base=0.004, index="TTF", price=0.064)
    own = IndexedRates(factor=0.0011, base=0.005, index="TTF", price=0.0765)
    table = {"TTF": {"2026-03": 40.0}}
    leg = contract_leg(own, signed, {}, VAT_RATE_REDUCED)
    assert resolve_energy_price(leg, table, "2026-01")[0] == pytest.approx(signed.at(65.0))
    assert resolve_energy_price(leg, table, "2026-03")[0] == pytest.approx(signed.at(40.0))
    typed = contract_leg(
        own, None, {CONF_MANUAL_FACTOR: 0.1, CONF_MANUAL_BASE: 0.2}, VAT_RATE_REDUCED
    )
    assert resolve_energy_price(typed, table, "2026-01")[0] == pytest.approx(
        (0.1 * 65.0 + 0.2) / 100.0 * 1.06
    )


def test_nothing_is_laid_over_a_typed_custom_card() -> None:
    """Signing figures an earlier flow stored on a custom entry, carried
    into an earlier contract by a recorded switch, leave its card alone."""
    own = FixedRates(price=0.075, yearly_fixed_fee=60.0)
    data = {CONF_SUPPLIER: SUPPLIER_CUSTOM, CONF_MANUAL_PRICE: 8.0}
    assert contract_leg(own, None, data, VAT_RATE_REDUCED) is own
    assert contract_leg(own, None, {**data, CONF_SUPPLIER: "engie"}, VAT_RATE_REDUCED).price == (
        pytest.approx(0.08 * 1.06)
    )


def test_bill_month_applies_the_law_to_the_delivery_month() -> None:
    """A card still printing the pre-August excise and energy contribution is
    billed on the law's figures of each delivery month."""
    card = _flow()
    stale = replace(
        card,
        taxes=replace(
            card.taxes,
            excise_bands=excise_bands(0.008724, 0.009864),
            energy_contribution=0.001058,
        ),
    )
    sept = bill_month(
        month="2026-09",
        card=stale,
        energy_for=card_leg,
        table=TABLE,
        dso=DSO_ORES,
        annual_kwh=10_000.0,
        caliber=CALIBER_Q10,
        kwh=1000.0,
        days=30,
        days_in_year=365,
    )
    assert sept.breakdown.taxes == pytest.approx(0.0109286 + 0.000075)
    assert sept.provisional
    july = bill_month(
        month="2026-07",
        card=stale,
        energy_for=card_leg,
        table=TABLE,
        dso=DSO_ORES,
        annual_kwh=10_000.0,
        caliber=CALIBER_Q10,
        kwh=1000.0,
        days=31,
        days_in_year=365,
    )
    # July's own law: 10 000 kWh a year stay in the first slice, and the
    # energy contribution is still levied.
    assert july.breakdown.taxes == pytest.approx((0.00823 + 0.0009978) * 1.06 + 0.000075)
    assert not july.provisional


def test_a_settled_month_missing_from_the_table_is_provisional() -> None:
    """Engie publishes October's ZTP101 on its index page hours after the
    month starts; until then October is priced at September's value, which
    is not the price the month settles at."""
    card = engie.parse_snapshot(
        "engie_easy_variable",
        REGION_WALLONIA,
        fixture_text("engie", "G_EASY_R_GREY_C_I_12_W_F_202609.pdf"),
    )
    assert isinstance(card.energy, IndexedRates) and card.energy.settled
    table = {"ZTP101": {"2026-09": 61.768}}

    def bill(month: str, table: dict[str, dict[str, float]] | None) -> MonthBill:
        return bill_month(
            month=month,
            card=card,
            energy_for=card_leg,
            table=table,
            dso=DSO_ORES,
            annual_kwh=10_000.0,
            caliber=CALIBER_Q10,
            kwh=1000.0,
            days=30,
            days_in_year=365,
        )

    assert not bill("2026-09", table).provisional
    october = bill("2026-10", table)
    assert october.index is not None and october.index.month == "2026-09"
    assert october.provisional
    # No table at all: the card's own figure, which a settled card sets at
    # its month's value, and only its month's: August priced on it is not.
    assert not bill("2026-09", None).provisional
    assert bill("2026-08", None).provisional


def test_a_stand_in_prices_a_month_its_supplier_has_not_published() -> None:
    """energie.be's TTF_RLP ended with September on 11 November 2026; its
    table carries Trevion's October beside it. October is priced on that and
    stays provisional; the supplier's own value wins a month both give."""
    table = {"TTF_RLP": {"2026-09": 75.3}, "TTF_RLP stand-in": {"2026-09": 75.35, "2026-10": 88.05}}
    assert index_for(table, "TTF_RLP", "2026-09") == IndexValue(75.3, "2026-09")
    assert index_for(table, "TTF_RLP", "2026-10") == IndexValue(88.05, "2026-10", stand_in=True)
    assert index_for(table, "TTF_RLP", "2026-11") == IndexValue(88.05, "2026-10", stand_in=True)
    # Once energie.be publishes October, its own value prices it.
    table["TTF_RLP"]["2026-10"] = 88.1
    assert index_for(table, "TTF_RLP", "2026-10") == IndexValue(88.1, "2026-10")
    assert index_for(table, "TTF_RLP", "2026-11") == IndexValue(88.1, "2026-10")

    card = engie.parse_snapshot(
        "engie_easy_variable",
        REGION_WALLONIA,
        fixture_text("engie", "G_EASY_R_GREY_C_I_12_W_F_202609.pdf"),
    )
    assert isinstance(card.energy, IndexedRates)
    index = card.energy.index
    october = bill_month(
        month="2026-10",
        card=card,
        energy_for=card_leg,
        table={index: {"2026-09": 61.768}, f"{index} stand-in": {"2026-10": 70.0}},
        dso=DSO_ORES,
        annual_kwh=10_000.0,
        caliber=CALIBER_Q10,
        kwh=1000.0,
        days=30,
        days_in_year=365,
    )
    assert october.index == IndexValue(70.0, "2026-10", stand_in=True)
    assert october.provisional


def test_a_signed_leg_is_final_only_on_a_settled_card_of_its_month() -> None:
    """With no index values, a signed formula is priced at the index the
    month's card was set at: final where that card is settled, provisional
    where it went out on the month before's value, whatever the signing card
    was."""
    july = engie.parse_snapshot(
        "engie_easy_variable",
        REGION_WALLONIA,
        fixture_text("engie", "G_EASY_R_GREY_C_I_12_W_F_202607.pdf"),
    )
    text = fixture_text("engie", "G_EASY_R_GREY_C_I_12_W_F_202609.pdf")
    settled = engie.parse_snapshot("engie_easy_variable", REGION_WALLONIA, text)
    early = engie.parse_snapshot(
        "engie_easy_variable",
        REGION_WALLONIA,
        text.replace("d’application pour Septembre\n2026", "d’application pour Août\n2026"),
    )
    assert isinstance(july.energy, IndexedRates) and july.energy.settled
    assert isinstance(early.energy, IndexedRates) and not early.energy.settled

    def provisional(card: SupplierSnapshot) -> bool:
        return bill_month(
            month="2026-09",
            card=card,
            energy_for=lambda own, vat: contract_leg(
                own.energy, july.energy, {CONF_SUPPLIER: "engie"}, vat
            ),
            table=None,
            dso=DSO_ORES,
            annual_kwh=10_000.0,
            caliber=CALIBER_Q10,
            kwh=1000.0,
            days=30,
            days_in_year=365,
        ).provisional

    assert not provisional(settled)
    assert provisional(early)
    # The comparisons quote the own contract on the card with its leg laid
    # over it: the same answer.
    for card, expected in ((settled, False), (early, True)):
        leg = contract_leg(card.energy, july.energy, {CONF_SUPPLIER: "engie"}, VAT_RATE_REDUCED)
        quoted = replace(card, energy=leg)
        assert (
            bill_month(
                month="2026-09",
                card=quoted,
                energy_for=card_leg,
                table=None,
                dso=DSO_ORES,
                annual_kwh=10_000.0,
                caliber=CALIBER_Q10,
                kwh=1000.0,
                days=30,
                days_in_year=365,
            ).provisional
            is expected
        )


def test_bill_month_accrues_the_fixed_costs_by_the_day() -> None:
    card = _flow()
    bill = bill_month(
        month="2026-07",
        card=card,
        energy_for=card_leg,
        table=TABLE,
        dso=DSO_ORES,
        annual_kwh=17_000.0,
        caliber=CALIBER_Q10,
        kwh=500.0,
        days=31,
        days_in_year=365,
    )
    # FLOW 50,00 plus ORES T2 140,93 a year, no metering, no levy.
    assert bill.fixed_cost == pytest.approx((50.0 + 140.93) * 31 / 365)
    assert bill.energy_cost == pytest.approx(500.0 * card.energy.at(53.116))  # type: ignore[union-attr]
    assert bill.total == pytest.approx(
        bill.energy_cost + bill.network_cost + bill.taxes_cost + bill.fixed_cost
    )


def _july(fee_waived: tuple[date, date] | None) -> MonthBill:
    return bill_month(
        month="2026-07",
        card=_flow(),
        energy_for=card_leg,
        table=TABLE,
        dso=DSO_ORES,
        annual_kwh=17_000.0,
        caliber=CALIBER_Q10,
        kwh=500.0,
        days=31,
        days_in_year=365,
        fee_waived=fee_waived,
    )


def test_the_waived_days_bill_no_supplier_fee() -> None:
    """Only the billed days in the waiver pay none of the supplier's fee,
    FLOW's 50,00 a year: the 22 from a contract started on 10 July, the 9
    before a waiver ending on it, none of a waiver starting in August."""
    plain = _july(None)
    started = _july((date(2026, 7, 10), date(2027, 7, 10)))
    assert plain.fixed_cost - started.fixed_cost == pytest.approx(50.0 * 22 / 365)
    assert started.energy_cost == plain.energy_cost
    assert started.network_cost == plain.network_cost
    ended = _july((date(2025, 7, 10), date(2026, 7, 10)))
    assert plain.fixed_cost - ended.fixed_cost == pytest.approx(50.0 * 9 / 365)
    assert _july((date(2026, 8, 1), date(2027, 8, 1))).fixed_cost == plain.fixed_cost


def test_a_contract_signed_on_a_waiving_card_pays_no_fee_for_its_first_months() -> None:
    """From the contract's start, and only where the card it was signed on
    waives the fee and the start is known: a contract whose card is not
    known pays the fee."""
    card = replace(_flow(), fee_waived_months=12)
    start = date(2026, 11, 10)
    assert fee_waiver(card, start) == (start, date(2027, 11, 10))
    assert fee_waiver(card, None) is None
    assert fee_waiver(None, start) is None
    assert fee_waiver(_flow(), start) is None
    # A month on from the 31st of January is the last of February.
    month = replace(card, fee_waived_months=1)
    assert fee_waiver(month, date(2027, 1, 31)) == (date(2027, 1, 31), date(2027, 2, 28))


def test_the_year_and_its_projection_bill_no_fee_over_the_waived_days() -> None:
    """Signed on 10 November: 41 days of the year to 20 December pay none of
    the supplier's fee, and the 11 left of the year none either."""
    today = date(2026, 12, 20)
    days = {
        date(2025, 1, 1) + timedelta(days=n): 30.0
        for n in range((today - date(2025, 1, 1)).days + 1)
    }

    def year(fee_waived: tuple[date, date] | None) -> RunningCosts:
        return running_costs(
            kwh_days=days,
            today=today,
            window_start=date(2026, 1, 1),
            household=Household(dso=DSO_ORES, caliber=CALIBER_Q10, annual_kwh=17_000.0),
            current_card=_flow(),
            month_card=lambda month: None,
            energy_for=card_leg,
            table=TABLE,
            fee_waived=fee_waived,
        )

    plain = year(None)
    waived = year((date(2026, 11, 10), date(2027, 11, 10)))
    assert plain.current_year_cost - waived.current_year_cost == pytest.approx(50.0 * 41 / 365)
    assert plain.projected_year_end_cost is not None
    assert waived.projected_year_end_cost is not None
    assert plain.projected_year_end_cost - waived.projected_year_end_cost == pytest.approx(
        50.0 * 52 / 365
    )
    # A waiver over by 15 December leaves the rest of the year to pay: the
    # days projected are those after today, not the first of the month's.
    ended = year((date(2025, 12, 15), date(2026, 12, 15)))
    assert ended.projected_year_end_cost is not None
    assert plain.current_year_cost - ended.current_year_cost == pytest.approx(50.0 * 348 / 365)
    assert plain.projected_year_end_cost - ended.projected_year_end_cost == pytest.approx(
        50.0 * 348 / 365
    )


def test_to_kwh_needs_a_factor_for_every_billed_month_that_used_gas() -> None:
    days = {date(2026, 8, 31): 2.0, date(2026, 9, 1): 3.0, date(2026, 9, 2): 0.0}
    year = date(2026, 1, 1)
    assert to_kwh(days, lambda month: {"2026-08": 11.5, "2026-09": 11.0}.get(month), year) == {
        date(2026, 8, 31): pytest.approx(23.0),
        date(2026, 9, 1): pytest.approx(33.0),
        date(2026, 9, 2): 0.0,
    }
    assert to_kwh(days, lambda month: 11.5 if month == "2026-08" else None, year) is None


def test_a_day_before_the_billed_year_without_a_factor_is_left_out() -> None:
    """A station Atrias lists only since March 2025: last year's days before
    it are left out of the rolling year, this year's bill is whole."""
    days = {date(2025, 2, 28): 2.0, date(2025, 3, 1): 3.0, date(2026, 3, 1): 4.0}
    factors = {"2025-03": 11.5, "2026-03": 11.0}
    assert to_kwh(days, factors.get, date(2026, 1, 1)) == {
        date(2025, 3, 1): pytest.approx(34.5),
        date(2026, 3, 1): pytest.approx(44.0),
    }


def test_rolling_year_scales_a_few_missing_days_and_refuses_more() -> None:
    today = date(2026, 9, 29)
    # The 365 days before today, and today's first hours, which are no day.
    full = {today - timedelta(days=n): 10.0 for n in range(1, 366)}
    full[today] = 2.0
    assert rolling_year_kwh(full, today) == pytest.approx(3650.0)
    gappy = {day: value for day, value in full.items() if day.day != 1}
    assert rolling_year_kwh(gappy, today) == pytest.approx(3650.0)
    short = {day: value for day, value in full.items() if day.month != 1}
    assert rolling_year_kwh(short, today) is None


def test_the_meter_coverage_says_what_the_year_figures_miss() -> None:
    today = date(2026, 11, 17)
    # A meter on record only since 1 November.
    november = {date(2026, 11, n): 40.0 for n in range(1, 18)}
    assert meter_coverage(november, today) == {
        "first_day_read": "2026-11-01",
        "rolling_days_on_record": 16,
        "rolling_days_needed": 350,
        "first_missing_last_year": "2025-11-17",
    }
    # A year with one day gone in last year's December.
    year = {meter_start(today) + timedelta(days=n): 10.0 for n in range(382)}
    del year[date(2025, 12, 3)]
    assert meter_coverage(year, today) == {
        "first_day_read": meter_start(today).isoformat(),
        "rolling_days_on_record": 364,
        "rolling_days_needed": 350,
        "first_missing_last_year": "2025-12-03",
    }
    assert meter_coverage({}, today)["first_day_read"] is None


def test_an_outage_s_gas_is_shared_over_its_days() -> None:
    """The first day back holds the gas of the two days before it."""
    days = {date(2026, 1, n): 10.0 for n in range(1, 11) if n not in (4, 5)}
    days[date(2026, 1, 6)] = 30.0
    spread = spread_outages(days, date(2026, 1, 1))
    assert spread == {date(2026, 1, n): pytest.approx(10.0) for n in range(1, 11)}
    assert sum(spread.values()) == pytest.approx(sum(days.values()))


def test_an_outage_whose_gas_was_lost_stays_missing() -> None:
    """A negative first day back is a sum the recorder started over: it
    counts no gas and the days before it stay missing."""
    days = {date(2026, 1, n): 10.0 for n in range(3, 11) if n not in (5, 6)}
    days[date(2026, 1, 7)] = -5000.0
    assert spread_outages(days, date(2026, 1, 3)) == {**days, date(2026, 1, 7): 0.0}


def test_an_outage_that_used_no_gas_is_on_record_at_zero() -> None:
    """A first day back at exactly 0 is a meter that stood still: so did
    the days it was away, which the rolling year then counts at 0 instead
    of scaling them at the year's average."""
    today = date(2026, 11, 13)
    start = meter_start(today)
    days = {
        day: 0.0 if 5 <= day.month <= 9 else 10.0
        for n in range((today - start).days)
        if not date(2026, 7, 11) <= (day := start + timedelta(days=n)) <= date(2026, 7, 20)
    }
    whole = sum(value for day, value in days.items() if day >= today - timedelta(days=365))
    assert rolling_year_kwh(days, today) == pytest.approx(whole * 365 / 355)
    spread = spread_outages(days, start)
    assert all(spread[date(2026, 7, n)] == 0.0 for n in range(11, 21))
    assert rolling_year_kwh(spread, today) == pytest.approx(whole)


def test_a_first_day_on_record_after_the_read_began_is_left_out() -> None:
    """The recorder measures it against the last sum before the read: it
    holds the gas of an outage that began before the first day read, over
    days nobody can count. The outages after it are shared out as ever."""
    days = {date(2026, 1, n): 10.0 for n in range(5, 15) if n not in (9, 10)}
    days[date(2026, 1, 5)] = 170.0
    days[date(2026, 1, 11)] = 30.0
    spread = spread_outages(days, date(2026, 1, 1))
    assert spread == {date(2026, 1, n): pytest.approx(10.0) for n in range(6, 15)}
    # Read from that day itself, it is a day like any other.
    assert spread_outages(days, date(2026, 1, 5))[date(2026, 1, 5)] == 170.0


def test_rolling_year_counts_an_outage_once() -> None:
    """Ten days without rows in January, their gas on the 11th: scaled, the
    year counted it twice; shared out, it is the year the meter turned."""
    today = date(2026, 9, 29)
    days = {today - timedelta(days=n): 10.0 for n in range(1, 366)}
    for n in range(1, 11):
        del days[date(2026, 1, n)]
    days[date(2026, 1, 11)] = 110.0
    assert rolling_year_kwh(days, today) == pytest.approx(3650.0 * 365 / 355)
    assert rolling_year_kwh(spread_outages(days, min(days)), today) == pytest.approx(3650.0)


@pytest.mark.parametrize("inside", [0, 1, 4, 10])
def test_rolling_year_counts_an_outage_it_begins_in_once(inside: int) -> None:
    """A ten-day outage a year ago with ``inside`` of its days in the
    rolling year, 0 being a first day back on today's date last year. Read
    from that date, the first day on record held the whole outage and its
    missing days were scaled on top. Read from meter_start, the day before
    the outage is on record and its gas is shared out."""
    today = date(2026, 11, 13)
    twin = date(2025, 11, 13)
    first_back = twin + timedelta(days=inside)
    start = meter_start(today)
    days = {
        day: 10.0
        for n in range((today - start).days)
        if not first_back - timedelta(days=10) <= (day := start + timedelta(days=n)) < first_back
    }
    days[first_back] = 110.0
    late = {day: value for day, value in days.items() if day >= twin}
    # The whole outage on one day, and the missing days scaled on top.
    assert rolling_year_kwh(late, today) == pytest.approx(
        (3750.0 - 10.0 * inside) * 365 / (365 - inside)
    )
    assert rolling_year_kwh(spread_outages(days, start), today) == pytest.approx(3650.0)


def test_an_outage_reaching_past_the_days_read_is_not_counted_whole() -> None:
    """Twenty days without rows, the last four in the rolling year: no day
    is on record ahead of the first day back, so its lump is left out and
    the rolling year scales five missing days instead of counting twenty-one
    days' gas on one."""
    today = date(2026, 11, 13)
    start = meter_start(today)
    first_back = date(2025, 11, 17)
    days = {
        day: 10.0
        for n in range((today - start).days)
        if (day := start + timedelta(days=n)) > first_back
    }
    days[first_back] = 210.0
    assert rolling_year_kwh(days, today) == pytest.approx((3600.0 + 210.0) * 365 / 361)
    assert rolling_year_kwh(spread_outages(days, start), today) == pytest.approx(3650.0)


def test_year_end_projection_reads_an_outage_off_its_first_day_back() -> None:
    today = date(2026, 12, 20)
    card = _flow()
    days = {
        date(2025, 1, 1) + timedelta(days=n): 30.0
        for n in range((today - date(2025, 1, 1)).days + 1)
    }
    del days[date(2025, 12, 24)], days[date(2025, 12, 25)]
    days[date(2025, 12, 26)] = 90.0

    def costs(spread_days: dict[date, float] | None) -> RunningCosts:
        return running_costs(
            kwh_days=days,
            today=today,
            window_start=date(2026, 1, 1),
            household=Household(dso=DSO_ORES, caliber=CALIBER_Q10, annual_kwh=17_000.0),
            current_card=card,
            month_card=lambda month: None,
            energy_for=card_leg,
            table=TABLE,
            spread_days=spread_days,
        )

    assert costs(None).projected_year_kwh is None
    spread = costs(spread_outages(days, date(2025, 1, 1)))
    assert spread.projected_year_kwh == pytest.approx(spread.ytd_kwh + 11 * 30.0)
    # The months are billed as the meter recorded them.
    assert spread.months == costs(None).months


def test_running_costs_bill_each_month_on_its_own_card() -> None:
    today = date(2026, 9, 10)
    card = _flow()
    august = replace(card, publication_label="2026-08")
    days = {
        date(2026, 1, 1) + timedelta(days=n): 40.0
        for n in range((today - date(2026, 1, 1)).days + 1)
    }
    household = Household(dso=DSO_ORES, caliber=CALIBER_Q10, annual_kwh=17_000.0)
    costs = running_costs(
        kwh_days=days,
        today=today,
        window_start=date(2026, 1, 1),
        household=household,
        current_card=card,
        month_card=lambda month: august if month == "2026-08" else None,
        energy_for=card_leg,
        table=TABLE,
    )
    assert [bill.month for bill in costs.months] == [f"2026-{m:02d}" for m in range(1, 10)]
    assert costs.months_on_current_card == tuple(f"2026-{m:02d}" for m in range(1, 8))
    assert costs.ytd_kwh == pytest.approx(40.0 * len(days))
    assert costs.months[-1].days == 10
    assert costs.months[-1].kwh == pytest.approx(400.0)
    assert costs.current_year_cost == pytest.approx(sum(b.total for b in costs.months))
    assert costs.month_cost("2026-09") == pytest.approx(costs.months[-1].total)
    # No record of last year's remaining days: no year-end figure.
    assert costs.projected_year_end_cost is None
    assert costs.projected_year_kwh is None


def test_each_month_names_the_first_day_it_bills() -> None:
    """A window opening mid-month starts its first month there; the months
    after start on the 1st."""
    card = _flow()
    costs = running_costs(
        kwh_days={},
        today=date(2026, 9, 10),
        window_start=date(2026, 7, 20),
        household=Household(dso=DSO_ORES, caliber=CALIBER_Q10, annual_kwh=17_000.0),
        current_card=card,
        month_card=lambda month: None,
        energy_for=card_leg,
        table=TABLE,
    )
    assert [(bill.first, bill.days) for bill in costs.months] == [
        (date(2026, 7, 20), 12),
        (date(2026, 8, 1), 31),
        (date(2026, 9, 1), 10),
    ]


def test_a_leap_year_s_fixed_costs_add_up_to_one_year() -> None:
    """2028 billed whole: its 366 days come to one year of FLOW's 50,00 and
    ORES T2's 140,93, not a day more."""
    costs = running_costs(
        kwh_days={},
        today=date(2028, 12, 31),
        window_start=date(2028, 1, 1),
        household=Household(dso=DSO_ORES, caliber=CALIBER_Q10, annual_kwh=17_000.0),
        current_card=_flow(),
        month_card=lambda month: None,
        energy_for=card_leg,
        table=TABLE,
    )
    assert sum(bill.days for bill in costs.months) == 366
    assert sum(bill.fixed_cost for bill in costs.months) == pytest.approx(50.0 + 140.93)


def test_a_window_across_1_january_shares_each_month_over_its_own_year() -> None:
    """A bill_cost window from 2027 into 2028: December 2027 is a 365th of
    the year's fixed costs a day, January 2028 a 366th, whichever year the
    window ends in."""
    costs = running_costs(
        kwh_days={},
        today=date(2028, 1, 31),
        window_start=date(2027, 12, 1),
        household=Household(dso=DSO_ORES, caliber=CALIBER_Q10, annual_kwh=17_000.0),
        current_card=_flow(),
        month_card=lambda month: None,
        energy_for=card_leg,
        table=TABLE,
    )
    yearly = 50.0 + 140.93
    december, january = costs.months
    assert december.fixed_cost == pytest.approx(yearly * 31 / 365)
    assert january.fixed_cost == pytest.approx(yearly * 31 / 366)


def test_a_signing_card_without_a_table_prices_the_energy_alone() -> None:
    """A Flemish card from before the Fluvius merger reads its energy leg,
    which prices the contract signed on it, but no DSO row: its own month is
    billed on the current card, as an archived card missing a row is."""
    today = date(2026, 9, 10)
    card = _flow()
    old = replace(card, dsos={})
    signed = FixedRates(price=0.0717, yearly_fixed_fee=17.09)
    days = {date(2026, 1, 1) + timedelta(days=n): 40.0 for n in range(253)}
    costs = running_costs(
        kwh_days=days,
        today=today,
        window_start=date(2026, 1, 1),
        household=Household(dso=DSO_ORES, caliber=CALIBER_Q10, annual_kwh=17_000.0),
        current_card=card,
        month_card=lambda month: old if month == "2026-08" else None,
        energy_for=lambda snapshot, vat: contract_leg(snapshot.energy, signed, {}, vat),
        table=TABLE,
    )
    assert "2026-08" in costs.months_on_current_card
    assert all(bill.breakdown.energy == pytest.approx(0.0717) for bill in costs.months)


def test_year_end_projection_uses_last_years_remaining_days() -> None:
    today = date(2026, 12, 20)
    card = _flow()
    days = {
        date(2025, 1, 1) + timedelta(days=n): 30.0
        for n in range((today - date(2025, 1, 1)).days + 1)
    }
    costs = running_costs(
        kwh_days=days,
        today=today,
        window_start=date(2026, 1, 1),
        household=Household(dso=DSO_ORES, caliber=CALIBER_Q10, annual_kwh=17_000.0),
        current_card=card,
        month_card=lambda month: None,
        energy_for=card_leg,
        table=TABLE,
    )
    assert costs.projected_year_kwh == pytest.approx(costs.ytd_kwh + 11 * 30.0)
    assert costs.projected_year_end_cost is not None
    assert costs.projected_year_end_cost > costs.current_year_cost


def test_year_end_projection_counts_the_rest_of_today() -> None:
    """At 01:00 today's row holds an hour: the other 23 are still to come,
    on last year's same day."""
    today = date(2026, 12, 20)
    days = {
        date(2025, 1, 1) + timedelta(days=n): 30.0 for n in range((today - date(2025, 1, 1)).days)
    }
    days[today] = 1.25
    assert _remaining_days_last_year(days, today) == pytest.approx(28.75 + 11 * 30.0)
    days[today] = 45.0
    assert _remaining_days_last_year(days, today) == pytest.approx(11 * 30.0)


@pytest.mark.parametrize(
    ("today", "start"),
    [
        (date(2026, 10, 1), date(2025, 9, 15)),
        (date(2028, 6, 15), date(2027, 5, 30)),
        (date(2028, 2, 29), date(2027, 2, 12)),
        (date(2029, 1, 20), date(2028, 1, 4)),
    ],
)
def test_the_meter_is_read_from_sixteen_days_before_today_s_date_last_year(
    today: date, start: date
) -> None:
    """The days ahead of today's date last year put the day before an
    outage that date falls in on record."""
    assert meter_start(today) == start


def test_29_february_still_to_come_uses_last_year_s_28th() -> None:
    today = date(2028, 1, 15)
    days = {date(2027, 1, 1) + timedelta(days=n): 10.0 for n in range(365)}
    days[date(2027, 2, 28)] = 73.2
    days[today] = 10.0
    # Today's twin used no more than today has; the 351 days from 16 January
    # to 31 December read their twins, 28 February 2027 twice.
    assert _remaining_days_last_year(days, today) == pytest.approx(349 * 10.0 + 2 * 73.2)


@pytest.mark.parametrize("today", [date(2028, 6, 15), date(2029, 1, 20), date(2027, 6, 15)])
def test_the_days_read_project_the_year_end_across_a_29_february(today: date) -> None:
    """Every day from meter_start to today on record: the rolling year and
    the projection both find what they read, a 29 February in between or
    not."""
    start = meter_start(today)
    days = {start + timedelta(days=n): 10.0 for n in range((today - start).days + 1)}
    assert rolling_year_kwh(days, today) is not None
    assert _remaining_days_last_year(days, today) is not None
