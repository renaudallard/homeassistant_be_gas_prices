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

"""bill_cost.py: which signing month a window names as not read, and what of
the contract is billed on each month's own card for want of its signing one."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from custom_components.be_gas_prices import bill_cost
from custom_components.be_gas_prices.bill_check import ENERGY, SUPPLIER_FEE
from custom_components.be_gas_prices.const import (
    CONF_CONTRACT,
    CONF_CONTRACT_START_DATE,
    CONF_MANUAL_BASE,
    CONF_MANUAL_FACTOR,
    CONF_MANUAL_FEE,
    CONF_MANUAL_PRICE,
    CONF_REGION,
    CONF_TARIFF_CARD_DATE,
    REGION_WALLONIA,
    SUPPLIER_CUSTOM,
)
from custom_components.be_gas_prices.contract_periods import signing_keys
from custom_components.be_gas_prices.coordinator_inputs import _InputsMixin
from custom_components.be_gas_prices.month_cards import MonthCard, MonthCardCache
from custom_components.be_gas_prices.providers import engie
from custom_components.be_gas_prices.providers._rates import Contract
from tests import fixture_text

_HELD = engie.parse_snapshot(
    "engie_flow", REGION_WALLONIA, fixture_text("engie", "G_FLOW_R_GREY_C_I_24_W_F_202609.pdf")
)
_DUE = date(2026, 9, 15)


def _coordinator(data: dict[str, Any], rows: dict[str, Any], *, on_day: bool = True) -> Any:
    """Engie Flow, indexed, with the month card cache holding ``rows``: a
    card, None for a month no card is published for, or no row for a read
    that failed. The signing card is the day's where held, else the
    month's, as coordinator_inputs gives it."""
    months = MonthCardCache()
    for key, card in rows.items():
        months._rows[months._key("engie", "engie_flow", REGION_WALLONIA, key)] = MonthCard(
            snapshot=card, source=None if card is None else "supplier", fetched_at=datetime.now(UTC)
        )
    extractor = replace(engie.EXTRACTOR, fetch_on_day=AsyncMock() if on_day else None)

    def signing_card() -> Any:
        for key in bill_cost.signing_keys(data, extractor):
            row = months.get("engie", "engie_flow", REGION_WALLONIA, key)
            if row is not None and row.snapshot is not None:
                return row.snapshot
        return None

    return SimpleNamespace(
        _data=data,
        extractor=extractor,
        contract="engie_flow",
        region=REGION_WALLONIA,
        _months=months,
        _signing_card=signing_card,
    )


@pytest.mark.parametrize(
    ("rows", "named"),
    [
        # The day's read failed: the month's card bills it meanwhile.
        ({"2026-05": _HELD}, "2026-05"),
        # No card of that day: the month's is the one it was signed on.
        ({"2026-05-12": None, "2026-05": _HELD}, None),
        ({"2026-05-12": _HELD}, None),
    ],
    ids=["day failed", "no day card", "day held"],
)
@pytest.mark.parametrize("field", [CONF_TARIFF_CARD_DATE, CONF_CONTRACT_START_DATE])
def test_a_signing_day_that_failed_is_named(
    field: str, rows: dict[str, Any], named: str | None
) -> None:
    """The day signed, or the one supply started where it is the only one."""
    data = {field: "2026-05-12"}
    assert bill_cost.signing_month_not_read(_coordinator(data, rows), _DUE) == named


@pytest.mark.freeze_time("2026-09-15 12:00:00+02:00")
def test_a_contract_supplied_after_the_last_one_was_sold_is_on_the_last_card() -> None:
    """Withdrawn on 10 May and supplied from 20 June: no card was in force
    that day. It was asked for daily all the same, and named as not read
    where that failed, though the last card priced the contract. Its month is
    the one named where it is not read, or held by nobody."""
    data = {
        CONF_CONTRACT: "engie_flow",
        CONF_REGION: REGION_WALLONIA,
        CONF_CONTRACT_START_DATE: "2026-06-20",
    }
    coordinator = _coordinator(data, {"2026-05": _HELD})
    flow = Contract(id="engie_flow", label="", kind="indexed", withdrawn=date(2026, 5, 10))
    sold = replace(coordinator.extractor, contracts=(flow,))
    assert signing_keys(data, coordinator.extractor) == ["2026-06-20", "2026-06"]
    assert signing_keys(data, sold) == ["2026-05"]
    # Supplied while it was sold still: that day's card.
    assert signing_keys({**data, CONF_CONTRACT_START_DATE: "2026-05-09"}, sold) == [
        "2026-05-09",
        "2026-05",
    ]
    coordinator.extractor = sold
    assert bill_cost.signing_month_not_read(coordinator, _DUE) is None
    coordinator._months._rows.clear()
    assert bill_cost.signing_month_not_read(coordinator, _DUE) == "2026-05"
    reason = "the card of 2026-05 the contract was signed on is not read"
    terms = _InputsMixin._unknown_terms
    assert terms(coordinator) == {ENERGY: reason, SUPPLIER_FEE: reason}
    coordinator._months = _coordinator(data, {"2026-05": None})._months
    assert bill_cost.signing_month_not_read(coordinator, _DUE) is None
    reason = "no card is held for 2026-05, the month the contract was signed in"
    assert terms(coordinator) == {ENERGY: reason, SUPPLIER_FEE: reason}
    # An entry that names no card it was signed on has none to miss.
    assert terms(_coordinator({}, {})) == {}


def test_figures_typed_in_full_still_need_the_signing_card() -> None:
    """An indexed contract's factor, base and fee typed: the card it was
    signed on still says which months its fee is waived for, so a failed
    read of it is named."""
    data = {
        CONF_CONTRACT_START_DATE: "2026-05-12",
        CONF_MANUAL_FACTOR: 0.11,
        CONF_MANUAL_BASE: 1.2,
        CONF_MANUAL_FEE: 60.0,
    }
    coordinator = _coordinator(data, {}, on_day=False)
    assert bill_cost.signing_month_not_read(coordinator, _DUE) == "2026-05"


def test_a_month_not_closed_in_belgium_is_not_named() -> None:
    """Half past midnight on 1 June east of Brussels is still 31 May there:
    May's card is not asked for yet, and no failed read is named."""
    data = {CONF_CONTRACT_START_DATE: "2026-05-12"}
    coordinator = _coordinator(data, {}, on_day=False)
    assert bill_cost.signing_month_not_read(coordinator, date(2026, 5, 31)) is None
    assert bill_cost.signing_month_not_read(coordinator, date(2026, 6, 1)) == "2026-05"


@pytest.mark.parametrize(
    ("rows", "on_day", "asked", "named"),
    [
        ({}, True, date(2026, 5, 13), "2026-05"),
        # The day itself is asked for once it is over.
        ({}, True, date(2026, 5, 12), None),
        ({"2026-05-12": _HELD}, True, date(2026, 5, 13), None),
        ({"2026-05-12": None}, True, date(2026, 5, 13), None),
        # A supplier with one card a month: the one in hand.
        ({}, False, date(2026, 5, 13), None),
    ],
    ids=["failed", "that day", "held", "no card", "one card a month"],
)
def test_a_signing_day_that_failed_is_named_while_its_month_runs(
    rows: dict[str, Any], on_day: bool, asked: date, named: str | None
) -> None:
    """Supplied from 12 May and asked about on the 13th: the card of the day
    prices the contract, and May's own card, which can be a later one, bills
    it meanwhile."""
    coordinator = _coordinator({CONF_CONTRACT_START_DATE: "2026-05-12"}, rows, on_day=on_day)
    assert bill_cost.signing_month_not_read(coordinator, asked) == named
    assert bill_cost.terms_not_held(coordinator, asked) == ()


@pytest.mark.parametrize("entry", ["variable", "custom"])
def test_a_contract_with_no_signed_figure_is_never_named(entry: str) -> None:
    """A variable product's energy is its month's card's, as the social
    tariff's is, and a custom entry's typed card is every month's own: no
    signing card bills either, whatever its read did."""
    data = {CONF_CONTRACT_START_DATE: "2026-05-12"}
    coordinator = _coordinator(data, {}, on_day=False)
    if entry == "variable":
        variable = Contract(id="engie_flow", label="Engie Flow", kind="variable")
        coordinator.extractor = replace(coordinator.extractor, contracts=(variable,))
    else:
        coordinator.extractor = replace(coordinator.extractor, id=SUPPLIER_CUSTOM)
    assert bill_cost.signing_month_not_read(coordinator, _DUE) is None
    coordinator._months._rows.clear()
    held_by_nobody = _coordinator(data, {"2026-05": None}, on_day=False)
    coordinator._months = held_by_nobody._months
    assert bill_cost.terms_not_held(coordinator, _DUE) == ()


_FORMULA = {CONF_MANUAL_FACTOR: 0.11, CONF_MANUAL_BASE: 1.2}
_NOBODY: dict[str, Any] = {"2026-05-12": None, "2026-05": None}


@pytest.mark.parametrize(
    ("rows", "typed", "lines"),
    [
        (_NOBODY, {}, (ENERGY, SUPPLIER_FEE)),
        # What was typed is billed, the rest of it off each month's card.
        (_NOBODY, _FORMULA, (SUPPLIER_FEE,)),
        (_NOBODY, {CONF_MANUAL_FEE: 60.0}, (ENERGY,)),
        (_NOBODY, {CONF_MANUAL_BASE: 1.2, CONF_MANUAL_FEE: 60.0}, (ENERGY,)),
        # A price is no part of a formula, and a factor no formula prints is
        # not billed.
        (_NOBODY, {CONF_MANUAL_PRICE: 7.5, CONF_MANUAL_FEE: 60.0}, (ENERGY,)),
        (_NOBODY, {**_FORMULA, CONF_MANUAL_FACTOR: 1.08, CONF_MANUAL_FEE: 60.0}, (ENERGY,)),
        (_NOBODY, {**_FORMULA, CONF_MANUAL_FEE: 0.0}, ()),
        # A read that failed is asked again: nothing says nobody holds it.
        ({}, {}, ()),
        ({"2026-05": None}, {}, ()),
        ({"2026-05-12": None, "2026-05": _HELD}, {}, ()),
        ({"2026-05-12": _HELD}, {}, ()),
    ],
    ids=[
        "nobody",
        "formula typed",
        "fee typed",
        "base typed",
        "price typed",
        "factor ignored",
        "all typed",
        "both failed",
        "day failed",
        "month held",
        "day held",
    ],
)
def test_what_is_billed_on_each_month_s_own_card_for_good(
    rows: dict[str, Any], typed: dict[str, float], lines: tuple[str, ...]
) -> None:
    """Nobody holds a card of the day or the month an indexed contract was
    signed: what the household did not type of it is each month's own."""
    data = {CONF_CONTRACT_START_DATE: "2026-05-12", **typed}
    assert bill_cost.terms_not_held(_coordinator(data, rows), _DUE) == lines


def test_a_month_still_running_in_belgium_is_not_held_yet() -> None:
    data = {CONF_CONTRACT_START_DATE: "2026-05-12"}
    coordinator = _coordinator(data, _NOBODY)
    assert bill_cost.terms_not_held(coordinator, date(2026, 5, 31)) == ()
    assert bill_cost.terms_not_held(coordinator, date(2026, 6, 1)) == (ENERGY, SUPPLIER_FEE)


@pytest.mark.parametrize(
    ("typed", "lines"),
    [
        ({CONF_MANUAL_PRICE: 7.5}, (SUPPLIER_FEE,)),
        ({CONF_MANUAL_PRICE: 7.5, CONF_MANUAL_FEE: 60.0}, ()),
        (_FORMULA, (ENERGY, SUPPLIER_FEE)),
    ],
    ids=["price", "price and fee", "formula"],
)
def test_a_fixed_contract_is_its_price_and_its_fee(
    typed: dict[str, float], lines: tuple[str, ...]
) -> None:
    fixed = Contract(id="engie_flow", label="Engie Flow", kind="fixed")
    coordinator = _coordinator({CONF_CONTRACT_START_DATE: "2026-05-12", **typed}, _NOBODY)
    coordinator.extractor = replace(coordinator.extractor, contracts=(fixed,))
    assert bill_cost.terms_not_held(coordinator, _DUE) == lines
