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

"""bill_cost.py: which signing month a window names as not read."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from custom_components.be_gas_prices import bill_cost
from custom_components.be_gas_prices.const import (
    CONF_CONTRACT_START_DATE,
    CONF_MANUAL_BASE,
    CONF_MANUAL_FACTOR,
    CONF_MANUAL_FEE,
    CONF_TARIFF_CARD_DATE,
    REGION_WALLONIA,
    SUPPLIER_CUSTOM,
)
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
