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

"""The features carried over from the electricity integration, unit by unit."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, ClassVar
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from freezegun import freeze_time
from freezegun.api import FrozenDateTimeFactory
from homeassistant.util import dt as dt_util

from custom_components.be_gas_prices import providers, snapshot_codec
from custom_components.be_gas_prices.compare import (
    IndexCache,
    OwnContract,
    Quote,
    quote_contract,
    rank,
)
from custom_components.be_gas_prices.compare_table import quote_table
from custom_components.be_gas_prices.const import (
    CALIBER_Q10,
    CONF_CALIBER,
    CONF_CONTRACT,
    CONF_CONTRACT_END_DATE,
    CONF_CONTRACT_START_DATE,
    CONF_CUSTOM_EXCISE_HIGH,
    CONF_CUSTOM_EXCISE_LOW,
    CONF_CUSTOM_FEE,
    CONF_CUSTOM_LEVY,
    CONF_CUSTOM_METERING,
    CONF_CUSTOM_PRICE,
    CONF_CUSTOM_T1_FIXED,
    CONF_CUSTOM_T1_PROP,
    CONF_CUSTOM_T2_FIXED,
    CONF_CUSTOM_T2_PROP,
    CONF_CUSTOM_TRANSPORT,
    CONF_DSO,
    CONF_MANUAL_BASE,
    CONF_MANUAL_FACTOR,
    CONF_MANUAL_FEE,
    CONF_MANUAL_PRICE,
    CONF_POSTCODE,
    CONF_PREVIOUS_CONTRACTS,
    CONF_REGION,
    CONF_SUPPLIER,
    CONF_TARIFF_CARD_DATE,
    CONF_YTD_FROM_CONTRACT_START,
    CUSTOM_CONTRACT,
    DSO_FLUVIUS_KEMPEN,
    DSO_ORES,
    DSO_SIBELGA,
    REGION_BRUSSELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
    SUPPLIER_CUSTOM,
    TIER_T2,
    VAT_RATE_REDUCED,
)
from custom_components.be_gas_prices.contract_periods import (
    PeriodBilling,
    Unpriced,
    belgian_today,
    card_key_due,
    current_period_start,
    periods_this_year,
    previous_contracts,
    record_switch,
    removable_switch,
    remove_last_switch,
)
from custom_components.be_gas_prices.daily_ranking import DailyRanking, ranking_minute
from custom_components.be_gas_prices.manual_rate import manual_leg
from custom_components.be_gas_prices.month_cards import (
    ArchivedRow,
    ArchiveUnavailable,
    MonthCardCache,
)
from custom_components.be_gas_prices.pricing import compute_breakdown, fixed_costs
from custom_components.be_gas_prices.providers import _pdf, engie
from custom_components.be_gas_prices.providers._rates import Contract, FixedRates, IndexedRates
from custom_components.be_gas_prices.providers._resolve import resolve_for_delivery, resolve_network
from custom_components.be_gas_prices.providers.base import (
    CardNotFiledError,
    CardNotListedError,
    CardNotReadableError,
    ExtractorError,
    OtherRegionCardError,
    SupplierExtractor,
    SupplierSnapshot,
)
from custom_components.be_gas_prices.providers.custom import build_snapshot
from custom_components.be_gas_prices.running_costs import Household, RunningCosts
from custom_components.be_gas_prices.snapshot_codec import (
    SnapshotDecodeError,
    snapshot_from_json,
    snapshot_to_json,
)
from tests import approx, fixture_text

ENTRY = {
    CONF_SUPPLIER: "engie",
    CONF_CONTRACT: "engie_flow",
    CONF_REGION: "wallonia",
    CONF_DSO: DSO_ORES,
    CONF_CALIBER: "q10",
    CONF_YTD_FROM_CONTRACT_START: True,
    "gas_meter": "sensor.gas",
}


def test_recording_a_switch_keeps_the_old_contract_until_the_day_before() -> None:
    data = record_switch(dict(ENTRY), date(2026, 6, 15))
    [period] = previous_contracts(data)
    assert period["until"] == "2026-06-14"
    assert period[CONF_SUPPLIER] == "engie"
    assert "gas_meter" not in period
    assert data[CONF_CONTRACT_START_DATE] == "2026-06-15"
    # Counting from the new start would drop the days the old one supplied.
    assert CONF_YTD_FROM_CONTRACT_START not in data
    today = date(2026, 9, 1)
    assert periods_this_year(data, today) == [(period, date(2026, 1, 1), date(2026, 6, 14))]
    assert current_period_start(data, date(2026, 1, 1), today) == date(2026, 6, 15)


def test_removing_a_switch_puts_the_contract_left_back() -> None:
    old = {**ENTRY, CONF_CONTRACT_START_DATE: "2024-03-01", CONF_MANUAL_PRICE: 6.5}
    earlier = record_switch(old, date(2026, 2, 1))
    switched = record_switch(
        {
            **earlier,
            CONF_SUPPLIER: "bolt",
            CONF_CONTRACT: "bolt_fix",
            CONF_DSO: DSO_ORES,
            CONF_MANUAL_FEE: 70.0,
            CONF_CONTRACT_END_DATE: "2027-06-30",
            "gas_meter": "sensor.new_meter",
        },
        date(2026, 6, 15),
    )
    switched[CONF_SUPPLIER] = "engie"
    switched[CONF_CONTRACT] = "engie_easy_fixed"
    switched[CONF_CONTRACT_END_DATE] = "2028-01-31"
    assert removable_switch(switched, date(2026, 9, 1)) == previous_contracts(switched)[-1]
    undone = remove_last_switch(switched)
    # Bolt is the current contract again, as it stood, the switch before it
    # kept; its end date was not kept by the switch, and the new one's goes.
    assert undone[CONF_SUPPLIER] == "bolt" and undone[CONF_CONTRACT] == "bolt_fix"
    assert undone[CONF_CONTRACT_START_DATE] == "2026-02-01"
    assert undone[CONF_MANUAL_FEE] == 70.0
    assert CONF_CONTRACT_END_DATE not in undone
    assert previous_contracts(undone) == previous_contracts(earlier)
    # The household's own settings stay as they are now.
    assert undone["gas_meter"] == "sensor.new_meter"
    # Back to the first contract, with no switch left to remove.
    first = remove_last_switch(undone)
    assert first[CONF_CONTRACT] == "engie_flow" and first[CONF_MANUAL_PRICE] == 6.5
    assert CONF_MANUAL_FEE not in first
    assert CONF_PREVIOUS_CONTRACTS not in first
    assert removable_switch(first, date(2026, 9, 1)) is None


def test_removing_a_switch_puts_the_postcode_back_with_its_region() -> None:
    """A household that moved on the day it changed contract kept its new
    postcode beside the region it left, and its settings saved as shown then
    moved the contract to the new region and dropped its dates."""
    old = {**ENTRY, CONF_POSTCODE: "5000"}
    moved = record_switch(old, date(2026, 6, 15))
    moved |= {CONF_POSTCODE: "2300", CONF_REGION: REGION_FLANDERS}
    moved[CONF_DSO] = DSO_FLUVIUS_KEMPEN
    assert remove_last_switch(moved) == old
    # Recorded by a release that did not keep it: the new one goes with the
    # move, and stays where there was none.
    [period] = previous_contracts(moved)
    del period[CONF_POSTCODE]
    moved[CONF_PREVIOUS_CONTRACTS] = [period]
    assert CONF_POSTCODE not in remove_last_switch(moved)
    stayed = {**moved, **old, CONF_PREVIOUS_CONTRACTS: [period]}
    assert remove_last_switch(stayed) == old


def test_a_switch_of_an_earlier_year_is_not_removable() -> None:
    data = record_switch(dict(ENTRY), date(2025, 12, 31))
    assert removable_switch(data, date(2026, 9, 1)) is None
    data = record_switch(dict(ENTRY), date(2026, 1, 1))
    assert removable_switch(data, date(2026, 9, 1)) == previous_contracts(data)[-1]
    assert periods_this_year(data, date(2026, 9, 1)) == []
    assert removable_switch(data, date(2027, 1, 5)) is None


def test_an_earlier_contract_billed_from_its_start_keeps_that_start() -> None:
    """Counting the year from the contract start left January and February
    out before the switch; the switch must not bill them afterwards."""
    started = {**ENTRY, CONF_CONTRACT_START_DATE: "2026-03-01"}
    data = record_switch(started, date(2026, 7, 1))
    [period] = previous_contracts(data)
    assert periods_this_year(data, date(2026, 9, 1)) == [
        (period, date(2026, 3, 1), date(2026, 6, 30))
    ]
    # Without the option the year still starts on 1 January.
    data = record_switch({**started, CONF_YTD_FROM_CONTRACT_START: False}, date(2026, 7, 1))
    assert periods_this_year(data, date(2026, 9, 1))[0][1] == date(2026, 1, 1)


def test_a_switch_leaves_the_old_contract_answers_behind() -> None:
    """The steps after a switch set up the new contract: they must not offer
    the old one's end date or the figures typed from its contract."""
    old = {
        **ENTRY,
        CONF_CONTRACT_END_DATE: "2028-02-29",
        CONF_MANUAL_PRICE: 6.5,
        CONF_MANUAL_FEE: 80.0,
    }
    data = record_switch(old, date(2026, 6, 1))
    for key in (CONF_CONTRACT_END_DATE, CONF_MANUAL_PRICE, CONF_MANUAL_FEE):
        assert key not in data


def _flow_card() -> SupplierSnapshot:
    return engie.parse_snapshot(
        "engie_flow", "wallonia", fixture_text("engie", "G_FLOW_R_GREY_C_I_24_W_F_202609.pdf")
    )


async def _bill_earlier(data: dict[str, Any], cards: dict[str, float]) -> list[RunningCosts]:
    """The earlier contracts of ``data`` billed at the end of September 2026,
    each month's card printing the price ``cards`` names for it (0.07 when
    it names none) and 10 kWh used a day."""
    base = _flow_card()

    def card(month: str) -> SupplierSnapshot:
        return replace(base, energy=FixedRates(price=cards.get(month, 0.07)))

    async def fetch_for_month(
        session: object, contract: str, region: str, first: date
    ) -> SupplierSnapshot:
        return card(f"{first:%Y-%m}")

    stub = replace(
        engie.EXTRACTOR,
        fetch=AsyncMock(return_value=card("2026-09")),
        fetch_for_month=fetch_for_month,
        fetch_index=None,
    )
    kwh_days = {date(2026, 1, 1) + timedelta(days=day): 10.0 for day in range(273)}
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        costs, missing = await PeriodBilling(MonthCardCache()).bill(
            AsyncMock(), data, date(2026, 9, 30), kwh_days, 5_000.0, use_archive=False
        )
    assert missing == []
    return costs


def _energy_price(costs: RunningCosts) -> float:
    return sum(bill.energy_cost for bill in costs.months) / costs.ytd_kwh


@pytest.mark.freeze_time("2026-09-30 12:00:00+02:00")
async def test_an_earlier_contract_is_billed_on_its_signing_card() -> None:
    """A fixed contract signed in October 2025 and left on 1 July is billed
    at the price it was signed at, not at what each month offered new
    signers; typed figures still win over the card."""
    fixed = {**ENTRY, CONF_CONTRACT: "engie_easy_fixed", CONF_CONTRACT_START_DATE: "2025-10-15"}
    [earlier] = await _bill_earlier(record_switch(fixed, date(2026, 7, 1)), {"2025-10": 0.10})
    assert earlier.months[-1].month == "2026-06"
    assert _energy_price(earlier) == pytest.approx(0.10)
    typed = record_switch({**fixed, CONF_MANUAL_PRICE: 9.0}, date(2026, 7, 1))
    [earlier] = await _bill_earlier(typed, {"2025-10": 0.10})
    assert _energy_price(earlier) == pytest.approx(0.09 * 1.06)


def test_a_signing_day_is_asked_for_once_it_is_past() -> None:
    """A card found is kept for good, and the supplier's archive may not
    list a card reissued today yet."""
    today = date(2026, 10, 19)
    assert card_key_due("2026-10-18", today)
    assert not card_key_due("2026-10-19", today)
    assert card_key_due("2026-09", today)
    assert not card_key_due("2026-10", today)


@pytest.mark.parametrize(
    ("zone", "now", "due"),
    [
        # 16:05 on 30 November in Belgium is five past midnight on 1
        # December in Tokyo: the month still runs where its card is dated.
        ("Asia/Tokyo", "2026-11-30 16:05:00+01:00", False),
        ("Asia/Tokyo", "2026-12-01 00:05:00+01:00", True),
        # Five past midnight on 1 December in Belgium is 15:05 on 30
        # November in Los Angeles: the month is over.
        ("America/Los_Angeles", "2026-11-30 23:55:00+01:00", False),
        ("America/Los_Angeles", "2026-12-01 00:05:00+01:00", True),
    ],
)
async def test_an_earlier_contract_s_month_is_asked_for_once_it_is_over_in_belgium(
    zone: str, now: str, due: bool
) -> None:
    """Cards are Belgian: November's is asked for, and then kept for good,
    once November is over in Belgium, whatever Home Assistant's date is."""
    asked: list[str] = []

    async def fetch_for_month(_s: object, _c: str, _r: str, first: date) -> None:
        asked.append(f"{first:%Y-%m}")

    stub = replace(engie.EXTRACTOR, fetch_for_month=fetch_for_month)
    data = record_switch(dict(ENTRY), date(2026, 11, 21))
    dt_util.set_default_time_zone(ZoneInfo(zone))
    with freeze_time(now), patch.dict(providers.EXTRACTORS, {"engie": stub}):
        assert belgian_today() == date.fromisoformat(now[:10])
        await PeriodBilling(MonthCardCache()).fill(
            AsyncMock(), data, dt_util.now().date(), use_archive=False
        )
    assert asked[:10] == [f"2026-{month:02d}" for month in range(1, 11)]
    assert asked[10:] == (["2026-11"] if due else [])


def _reissued(base: SupplierSnapshot, day: date) -> SupplierSnapshot:
    """Elegant's Zeker & Vast of March 2026: 5,11 from the 1st, 5,61 from
    the 6th, 7,54 from the 21st."""
    price = 0.0754 if day.day >= 21 else 0.0561 if day.day >= 6 else 0.0511
    return replace(base, energy=FixedRates(price=price))


@pytest.mark.freeze_time("2026-09-30 12:00:00+02:00")
async def test_a_contract_signed_on_a_reissue_is_billed_on_that_day_s_card() -> None:
    """A supplier reissuing its fixed card within a month bills a contract
    on the card in force the day it was signed, or, with the start date
    alone, the day supply started: not on the month's card, here the 1st's."""
    base = _flow_card()

    async def fetch_for_month(_s: object, _c: str, _r: str, first: date) -> SupplierSnapshot:
        return _reissued(base, first)

    async def fetch_on_day(_s: object, _c: str, _r: str, day: date) -> SupplierSnapshot:
        return _reissued(base, day)

    stub = replace(
        engie.EXTRACTOR,
        fetch=AsyncMock(return_value=base),
        fetch_for_month=fetch_for_month,
        fetch_on_day=fetch_on_day,
        fetch_index=None,
    )
    kwh_days = {date(2026, 1, 1) + timedelta(days=day): 10.0 for day in range(273)}
    fixed = {**ENTRY, CONF_CONTRACT: "engie_easy_fixed", CONF_CONTRACT_START_DATE: "2026-03-12"}
    for signed, price in ((None, 0.0561), ("2026-03-21", 0.0754), ("2026-03-02", 0.0511)):
        data = fixed if signed is None else {**fixed, CONF_TARIFF_CARD_DATE: signed}
        with patch.dict(providers.EXTRACTORS, {"engie": stub}):
            [earlier], missing = await PeriodBilling(MonthCardCache()).bill(
                AsyncMock(),
                record_switch(data, date(2026, 7, 1)),
                date(2026, 9, 30),
                kwh_days,
                5_000.0,
                use_archive=False,
            )
        assert missing == []
        assert _energy_price(earlier) == pytest.approx(price), signed


@pytest.mark.freeze_time("2026-09-30 12:00:00+02:00")
async def test_an_earlier_withdrawn_contract_is_billed_on_its_last_card() -> None:
    """Flow withdrawn on 1 August and left on 10 September: no card exists
    for August or September, and none of today's, so July's card prices
    the months after it, as it does for an entry on the contract. Neither
    the supplier's current card nor the months it no longer sold are asked
    for."""
    base = _flow_card()
    asked: list[str] = []

    async def fetch_for_month(_s: object, _c: str, _r: str, first: date) -> SupplierSnapshot | None:
        asked.append(f"{first:%Y-%m}")
        if first >= date(2026, 8, 1):
            return None
        return replace(base, energy=FixedRates(price=0.09 if first.month == 7 else 0.07))

    fetch = AsyncMock(side_effect=ExtractorError("Engie withdrew Flow"))
    contracts = tuple(
        replace(c, withdrawn=date(2026, 8, 1)) if c.id == "engie_flow" else c
        for c in engie.EXTRACTOR.contracts
    )
    stub = replace(
        engie.EXTRACTOR,
        contracts=contracts,
        fetch=fetch,
        fetch_for_month=fetch_for_month,
        fetch_index=None,
    )
    kwh_days = {date(2026, 1, 1) + timedelta(days=day): 10.0 for day in range(273)}
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        [earlier], missing = await PeriodBilling(MonthCardCache()).bill(
            AsyncMock(),
            record_switch(dict(ENTRY), date(2026, 9, 10)),
            date(2026, 9, 30),
            kwh_days,
            5_000.0,
            use_archive=False,
        )
    assert missing == []
    assert [bill.month for bill in earlier.months][-3:] == ["2026-07", "2026-08", "2026-09"]
    # The last card is the card of the months after it, not a stand-in.
    assert earlier.months_on_current_card == ()
    for bill in earlier.months[-3:]:
        assert bill.energy_cost / bill.kwh == pytest.approx(0.09)
    assert "2026-08" not in asked and "2026-09" not in asked
    assert fetch.await_count == 0


@pytest.mark.freeze_time("2026-10-23 12:00:00+02:00")
@pytest.mark.parametrize("august", ["no network", "no card"])
async def test_an_earlier_withdrawn_contract_falls_back_on_its_last_card(august: str) -> None:
    """Flow withdrawn on 1 October and left on 20 August, August's card
    lacking the household's network or not held at all: September's, the
    last card it was sold on, stands in for August and is named so, as
    today's would for a contract still sold; today's is not asked for,
    since none exists."""
    base = _flow_card()

    async def fetch_for_month(_s: object, _c: str, _r: str, first: date) -> SupplierSnapshot | None:
        if first >= date(2026, 10, 1):
            return None
        card = replace(base, energy=FixedRates(price=0.09 if first.month == 9 else 0.07))
        if first.month == 8:
            if august == "no card":
                return None
            card = replace(card, dsos={})
        return card

    fetch = AsyncMock(side_effect=ExtractorError("Engie withdrew Flow"))
    contracts = tuple(
        replace(c, withdrawn=date(2026, 10, 1)) if c.id == "engie_flow" else c
        for c in engie.EXTRACTOR.contracts
    )
    stub = replace(
        engie.EXTRACTOR,
        contracts=contracts,
        fetch=fetch,
        fetch_for_month=fetch_for_month,
        fetch_index=None,
    )
    kwh_days = {date(2026, 1, 1) + timedelta(days=day): 10.0 for day in range(296)}
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        [earlier], missing = await PeriodBilling(MonthCardCache()).bill(
            AsyncMock(),
            record_switch(dict(ENTRY), date(2026, 8, 21)),
            date(2026, 10, 23),
            kwh_days,
            5_000.0,
            use_archive=False,
        )
    assert missing == []
    assert earlier.months[-1].month == "2026-08"
    assert earlier.months_on_current_card == ("2026-08",)
    assert earlier.months[-1].energy_cost / earlier.months[-1].kwh == pytest.approx(0.09)
    assert fetch.await_count == 0


async def test_an_earlier_contract_on_the_custom_supplier_is_billed_on_its_typed_card() -> None:
    custom = {
        **_custom_data(),
        CONF_SUPPLIER: SUPPLIER_CUSTOM,
        CONF_CONTRACT: CUSTOM_CONTRACT,
        CONF_REGION: REGION_BRUSSELS,
    }
    data = record_switch(custom, date(2026, 6, 1))
    session = AsyncMock()
    kwh_days = {date(2026, 1, 1) + timedelta(days=day): 10.0 for day in range(273)}
    costs, missing = await PeriodBilling(MonthCardCache()).bill(
        session, data, date(2026, 9, 30), kwh_days, 5_000.0, use_archive=True
    )
    assert missing == []
    [earlier] = costs
    assert earlier.months[-1].month == "2026-05"
    assert _energy_price(earlier) == pytest.approx(0.075)
    # The typed card has nothing to fetch, from the supplier or the archive.
    assert session.get.call_count == 0
    # Recorded without its typed card, it is reported rather than billed at 0.
    bare = {
        key: data[CONF_PREVIOUS_CONTRACTS][0][key]
        for key in (CONF_SUPPLIER, CONF_CONTRACT, CONF_REGION, CONF_DSO, "until")
    }
    costs, missing = await PeriodBilling(MonthCardCache()).bill(
        session,
        {CONF_PREVIOUS_CONTRACTS: [bare]},
        date(2026, 9, 30),
        kwh_days,
        5_000.0,
        use_archive=True,
    )
    assert (costs, missing) == ([], [Unpriced("Expert: custom figures", date(2026, 5, 31))])


async def test_an_earlier_contract_that_cannot_be_priced_is_logged_cut(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The error lists the DSOs the card prices, which a row of the card
    archive names as it likes: the warning shows 500 characters of it."""
    base = _flow_card()
    odd = replace(base, dsos={"x" * 200_000: base.dsos[DSO_ORES]})

    async def fetch_for_month(_s: object, _c: str, _r: str, _first: date) -> SupplierSnapshot:
        return odd

    stub = replace(
        engie.EXTRACTOR,
        fetch=AsyncMock(return_value=odd),
        fetch_for_month=fetch_for_month,
        fetch_index=None,
    )
    kwh_days = {date(2026, 1, 1) + timedelta(days=day): 10.0 for day in range(296)}
    caplog.set_level(logging.WARNING)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        costs, missing = await PeriodBilling(MonthCardCache()).bill(
            AsyncMock(),
            record_switch(dict(ENTRY), date(2026, 8, 21)),
            date(2026, 10, 23),
            kwh_days,
            5_000.0,
            use_archive=False,
        )
    assert (costs, missing) == ([], [Unpriced("Engie", date(2026, 8, 20))])
    warnings = [r.getMessage() for r in caplog.records if "not priced" in r.getMessage()]
    assert len(warnings) == 1
    assert len(warnings[0]) < 700


@pytest.mark.parametrize(
    ("error", "fetches"),
    [(OtherRegionCardError, (1, 2)), (ExtractorError, (3, 4))],
    ids=["another region's", "not read"],
)
@pytest.mark.parametrize("archived", [True, False, None], ids=["row", "no row", "down"])
async def test_an_earlier_contract_s_card_of_another_region_is_fetched_once_a_day(
    error: type[ExtractorError], fetches: tuple[int, int], archived: bool | None
) -> None:
    """A household that left Bolt in January in Wallonia: the card linked is
    Flanders's, and was downloaded again on every tick. The card archive's
    row for the month prices the days, where it holds one: read once a day,
    kept while GitHub does not answer, and corrected when the row is, which
    draws the history again."""
    fetch = AsyncMock(side_effect=error("Engie: the card is for flanders, not wallonia"))
    stub = replace(engie.EXTRACTOR, fetch=fetch, fetch_for_month=None, fetch_index=None)
    base = _flow_card()
    row = AsyncMock(return_value=base if archived else None)
    if archived is None:
        row.side_effect = ArchiveUnavailable("HTTP 503")
    data = record_switch(dict(ENTRY), date(2027, 1, 10))
    kwh_days = {date(2027, 1, 1) + timedelta(days=day): 10.0 for day in range(21)}
    billing = PeriodBilling(MonthCardCache())
    counts, prices, drawn_from = [], [], []
    with (
        patch.dict(providers.EXTRACTORS, {"engie": stub}),
        patch("custom_components.be_gas_prices.contract_periods.fetch_archived_card", row),
        patch(
            "custom_components.be_gas_prices.month_cards.fetch_archived_card",
            AsyncMock(return_value=None),
        ),
    ):
        for today, down in ((date(2027, 1, 20), (0, 0, 0)), (date(2027, 1, 21), (1,))):
            for gone in down:
                if gone:
                    row.side_effect = ArchiveUnavailable("HTTP 503")
                costs, missing = await billing.bill(
                    AsyncMock(), data, today, kwh_days, 5_000.0, use_archive=True
                )
                assert (len(costs), len(missing)) == ((1, 0) if archived else (0, 1))
            prices += [_energy_price(cost) for cost in costs]
            counts.append(fetch.await_count)
            drawn_from.append(billing.priced_from(data, today))
        assert tuple(counts) == fetches
        if not archived:
            return
        assert row.await_count == 2
        assert drawn_from[0] == drawn_from[1]
        # GitHub back, the row corrected overnight.
        row.side_effect = None
        row.return_value = replace(base, energy=FixedRates(price=0.09))
        costs, _missing = await billing.bill(
            AsyncMock(), data, today, kwh_days, 5_000.0, use_archive=True
        )
    prices += [_energy_price(cost) for cost in costs]
    assert prices == [prices[0], prices[0], pytest.approx(0.09)]
    assert billing.priced_from(data, today) != drawn_from[0]
    assert [card for card, _dso in billing.sheet_cards(data, today)] == [row.return_value]


@pytest.mark.parametrize("use_archive", [True, False], ids=["archive", "supplier's own"])
@pytest.mark.parametrize("held", [True, False], ids=["held", "asked for"])
async def test_an_earlier_contract_nobody_has_a_card_for_is_billed_on_its_last(
    use_archive: bool, held: bool, freezer: FrozenDateTimeFactory
) -> None:
    """Bolt left in January in Wallonia, whose January card came out for
    Flanders only: billed on December's, as before the switch, and January
    is named. It left the year's cost unknown for good. A 2025 card, which
    prints no network, is passed over."""
    fetch = AsyncMock(side_effect=OtherRegionCardError("Engie: the card is for flanders"))
    december = replace(_flow_card(), energy=FixedRates(price=0.09))
    cards = {"2026-10": _flow_card(), "2026-11": december, "2026-12": replace(december, dsos={})}

    async def row(_s: object, _e: str, _c: str, _r: str, month: str) -> SupplierSnapshot | None:
        if held and month < "2027-01":
            raise ExtractorError("HTTP 503") if _s is None else ArchiveUnavailable("HTTP 503")
        return cards.get(month)

    async def for_month(_s: object, _c: str, _r: str, first: date) -> SupplierSnapshot | None:
        return None if use_archive else await row(None, "", "", "", f"{first:%Y-%m}")

    stub = replace(engie.EXTRACTOR, fetch=fetch, fetch_for_month=for_month, fetch_index=None)
    data = record_switch(dict(ENTRY), date(2027, 1, 10))
    kwh_days = {date(2027, 1, 1) + timedelta(days=day): 10.0 for day in range(60)}
    months = MonthCardCache()
    if held:
        for month, card in cards.items():
            months.keep("engie", "engie_flow", "wallonia", month, card, datetime.now(tz=UTC))
    billing = PeriodBilling(months)

    async def bill(today: date) -> tuple[list[RunningCosts], list[Unpriced]]:
        freezer.move_to(datetime(today.year, today.month, today.day, 11, tzinfo=UTC))
        return await billing.bill(
            AsyncMock(), data, today, kwh_days, 5_000.0, use_archive=use_archive
        )

    asked = AsyncMock(side_effect=row)
    with (
        patch.dict(providers.EXTRACTORS, {"engie": stub}),
        patch("custom_components.be_gas_prices.contract_periods.fetch_archived_card", asked),
        patch("custom_components.be_gas_prices.month_cards.fetch_archived_card", asked),
    ):
        for today in (date(2027, 1, 20), date(2027, 1, 20), date(2027, 2, 3)):
            [cost], missing = await bill(today)
            assert missing == []
            assert cost.months_on_current_card == ("2027-01",)
            assert _energy_price(cost) == pytest.approx(0.09)
            assert [card for card, _dso in billing.sheet_cards(data, today)] == [december]
        drawn_from = billing.priced_from(data, today)
        if not use_archive:
            return
        # January's own, filed after all.
        cards["2027-01"] = _flow_card()
        [cost], missing = await bill(date(2027, 2, 5))
    assert cost.months_on_current_card == ()
    assert _energy_price(cost) != pytest.approx(0.09)
    assert billing.priced_from(data, date(2027, 2, 5)) != drawn_from


def test_a_contract_that_ended_last_year_is_not_billed_this_year() -> None:
    data = dict(ENTRY)
    data[CONF_PREVIOUS_CONTRACTS] = [{**ENTRY, "until": "2025-11-30"}]
    assert periods_this_year(data, date(2026, 9, 1)) == []
    assert current_period_start(data, date(2026, 1, 1), date(2026, 9, 1)) == date(2026, 1, 1)


async def test_an_earlier_contract_s_index_is_asked_again_after_a_failure() -> None:
    """A restart with the source down: the next tick reads the values once
    it is back, rather than pricing the day on the card's printed figures."""
    table = {"ZTP101": {"2026-08": 61.768}}
    fetch_index = AsyncMock(
        side_effect=[ExtractorError("network error fetching x: timeout"), table]
    )
    extractor = replace(providers.EXTRACTORS["engie"], fetch_index=fetch_index)
    billing = PeriodBilling(MonthCardCache())
    today = date(2026, 9, 15)
    assert await billing._table(AsyncMock(), extractor, today) is None
    assert await billing._table(AsyncMock(), extractor, today) == table
    assert await billing._table(AsyncMock(), extractor, today) == table
    assert fetch_index.await_count == 2


async def test_an_earlier_contract_s_index_keeps_a_closed_month_dropped() -> None:
    fetch_index = AsyncMock(
        side_effect=[{"ZTP101": {"2026-07": 53.0, "2026-08": 61.768}}, {"ZTP101": {}}]
    )
    extractor = replace(providers.EXTRACTORS["engie"], fetch_index=fetch_index)
    billing = PeriodBilling(MonthCardCache())
    await billing._table(AsyncMock(), extractor, date(2026, 9, 15))
    assert await billing._table(AsyncMock(), extractor, date(2026, 9, 16)) == {
        "ZTP101": {"2026-07": 53.0, "2026-08": 61.768}
    }


async def test_an_earlier_contract_s_index_page_refused_waits_a_day() -> None:
    """A page the parser refuses fails the same way next hour: not read
    every tick, as a network failure with nothing held is."""
    fetch_index = AsyncMock(side_effect=ExtractorError("Belvus: no card states a TTF_RLP value"))
    extractor = replace(providers.EXTRACTORS["engie"], fetch_index=fetch_index)
    billing = PeriodBilling(MonthCardCache())
    today = date(2026, 9, 15)
    for _ in range(3):
        assert await billing._table(AsyncMock(), extractor, today) is None
    assert fetch_index.await_count == 1


async def test_a_network_failure_after_a_refused_page_is_asked_again_next_tick() -> None:
    """Refused on Monday, so nothing held; a timeout on Tuesday is retried
    the next tick all the same."""
    table = {"ZTP101": {"2026-08": 61.768}}
    fetch_index = AsyncMock(
        side_effect=[
            ExtractorError("Engie: index table not found"),
            ExtractorError("network error fetching x: timeout"),
            table,
        ]
    )
    extractor = replace(providers.EXTRACTORS["engie"], fetch_index=fetch_index)
    billing = PeriodBilling(MonthCardCache())
    assert await billing._table(AsyncMock(), extractor, date(2026, 9, 15)) is None
    assert await billing._table(AsyncMock(), extractor, date(2026, 9, 16)) is None
    assert await billing._table(AsyncMock(), extractor, date(2026, 9, 16)) == table


@pytest.mark.parametrize("use_archive", [True, False])
async def test_the_archive_stands_in_for_an_earlier_contract_s_card_after_a_restart(
    use_archive: bool,
) -> None:
    """Nothing held and the old supplier unreachable: the archive's row for
    the month prices the contract, where the entry lets it be read, and the
    supplier is asked again next tick, the archive the next day."""
    card = _flow_card()
    fetch = AsyncMock(side_effect=ExtractorError("network error fetching x: timeout"))
    extractor = replace(engie.EXTRACTOR, fetch=fetch)
    billing = PeriodBilling(MonthCardCache())
    today = date(2026, 9, 20)
    with patch(
        "custom_components.be_gas_prices.contract_periods.fetch_archived_card",
        AsyncMock(return_value=card),
    ) as archived:
        for _ in range(2):
            held = await billing._current_card(
                AsyncMock(), extractor, "engie_flow", "wallonia", today, use_archive
            )
            assert held is (card if use_archive else None)
    assert fetch.await_count == 2
    assert archived.await_count == (1 if use_archive else 0)


async def test_a_contract_signed_and_left_this_month_reads_its_card_once() -> None:
    """Signed on 3 September and left on 15 September, priced after a restart
    with the supplier down: the archive's card prices both the last month
    and the signing leg, asked for once."""
    fixed = {**ENTRY, CONF_CONTRACT: "engie_easy_fixed", CONF_CONTRACT_START_DATE: "2026-09-03"}
    data = record_switch(fixed, date(2026, 9, 15))
    card = replace(_flow_card(), energy=FixedRates(price=0.07))
    fetch = AsyncMock(side_effect=ExtractorError("network error fetching x: timeout"))
    stub = replace(engie.EXTRACTOR, fetch=fetch, fetch_index=None)
    kwh_days = {date(2026, 1, 1) + timedelta(days=day): 10.0 for day in range(273)}
    with (
        patch.dict(providers.EXTRACTORS, {"engie": stub}),
        patch(
            "custom_components.be_gas_prices.contract_periods.fetch_archived_card",
            AsyncMock(return_value=card),
        ) as archived,
    ):
        costs, missing = await PeriodBilling(MonthCardCache()).bill(
            AsyncMock(), data, date(2026, 9, 20), kwh_days, 5_000.0, use_archive=True, fill=False
        )
    assert missing == [] and len(costs) == 1
    assert fetch.await_count == 1
    assert archived.await_count == 1


async def test_an_earlier_image_card_asks_the_archive_once_a_tick() -> None:
    """A card published as images is already looked up in the archive by
    current_card: no second request for the same row."""
    fetch = AsyncMock(side_effect=CardNotReadableError("card has no text layer"))
    extractor = replace(engie.EXTRACTOR, fetch=fetch)
    with (
        patch(
            "custom_components.be_gas_prices.month_cards.fetch_archived_row",
            AsyncMock(return_value=None),
        ) as row,
        patch(
            "custom_components.be_gas_prices.contract_periods.fetch_archived_card",
            AsyncMock(return_value=None),
        ) as card,
    ):
        held = await PeriodBilling(MonthCardCache())._current_card(
            AsyncMock(), extractor, "engie_flow", "wallonia", date(2026, 9, 20), True
        )
    assert held is None
    assert row.await_count == 1
    card.assert_not_awaited()


async def test_earlier_contracts_on_one_supplier_read_its_index_once() -> None:
    """Two earlier Engie contracts and the index source down: one attempt
    per tick, not one per contract."""
    data = record_switch(record_switch(ENTRY, date(2026, 3, 1)), date(2026, 6, 1))
    fetch_index = AsyncMock(side_effect=ExtractorError("network error fetching x: timeout"))
    stub = replace(
        engie.EXTRACTOR, fetch=AsyncMock(return_value=_flow_card()), fetch_index=fetch_index
    )
    kwh_days = {date(2026, 1, 1) + timedelta(days=day): 10.0 for day in range(273)}
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        costs, missing = await PeriodBilling(MonthCardCache()).bill(
            AsyncMock(), data, date(2026, 9, 30), kwh_days, 5_000.0, use_archive=False, fill=False
        )
    assert missing == [] and len(costs) == 2
    assert fetch_index.await_count == 1


def test_malformed_periods_are_left_out() -> None:
    data = {CONF_PREVIOUS_CONTRACTS: [{"until": "not a date"}, "nonsense", {"until": "2026-02-01"}]}
    assert previous_contracts(data) == []


def test_manual_rate_replaces_a_fixed_price_and_fee() -> None:
    leg = FixedRates(price=0.08, yearly_fixed_fee=60.0)
    typed = manual_leg(leg, {CONF_MANUAL_PRICE: 7.5, CONF_MANUAL_FEE: 45.0}, VAT_RATE_REDUCED)
    assert typed == FixedRates(price=approx(0.075 * 1.06), yearly_fixed_fee=45.0)
    assert manual_leg(leg, {}, VAT_RATE_REDUCED) is leg


def test_manual_rate_replaces_an_indexed_formula() -> None:
    leg = IndexedRates(factor=0.001, base=0.01, index="ZTPDAM", price=0.07, yearly_fixed_fee=50.0)
    typed = manual_leg(
        leg, {CONF_MANUAL_FACTOR: 0.1020, CONF_MANUAL_BASE: 0.9335}, VAT_RATE_REDUCED
    )
    assert isinstance(typed, IndexedRates)
    assert typed.factor == pytest.approx(0.001020 * 1.06)
    assert typed.base == pytest.approx(0.009335 * 1.06)
    assert typed.index == "ZTPDAM"
    assert typed.yearly_fixed_fee == 50.0
    # A figure typed alone replaces the card's own and keeps the other.
    base_only = manual_leg(leg, {CONF_MANUAL_BASE: 0.9335}, VAT_RATE_REDUCED)
    assert isinstance(base_only, IndexedRates)
    assert (base_only.factor, base_only.base) == (0.001, pytest.approx(0.009335 * 1.06))
    factor_only = manual_leg(leg, {CONF_MANUAL_FACTOR: 0.1020}, VAT_RATE_REDUCED)
    assert isinstance(factor_only, IndexedRates)
    assert (factor_only.factor, factor_only.base) == (pytest.approx(0.001020 * 1.06), 0.01)


@pytest.mark.parametrize("printed", [1.08, 1.0])
def test_a_typed_factor_past_the_cap_leaves_the_card_s(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, printed: float
) -> None:
    """Mega's printed 1,08, or Energy Together's 1, typed before the form
    capped the factor: the card's factor is billed, the typed base still
    counts, and the log says so once, not on every month billed."""
    # The factors already warned of are kept for the process: start empty.
    monkeypatch.setattr("custom_components.be_gas_prices.manual_rate._IGNORED", set())
    leg = IndexedRates(factor=0.001, base=0.01, index="ZTP", price=0.07)
    for _ in range(3):
        typed = manual_leg(
            leg, {CONF_MANUAL_FACTOR: printed, CONF_MANUAL_BASE: 1.15}, VAT_RATE_REDUCED
        )
    assert isinstance(typed, IndexedRates)
    assert (typed.factor, typed.base) == (0.001, pytest.approx(0.0115 * 1.06))
    assert sum(f"Typed index factor {printed}" in r.getMessage() for r in caplog.records) == 1


def test_the_fluvius_data_management_fee_stands_in_where_a_card_prints_none() -> None:
    snap = engie.parse_snapshot(
        "engie_easy_variable",
        REGION_FLANDERS,
        fixture_text("engie", "G_EASY_R_GREY_C_I_12_V_F_202609.pdf"),
    )
    blank = {key: replace(overlay, metering_per_year=0.0) for key, overlay in snap.dsos.items()}
    resolved = resolve_network(blank, snap.taxes, date(2026, 9, 1))
    assert resolved[DSO_FLUVIUS_KEMPEN].metering_per_year == pytest.approx(17.85 * 1.06)
    # A card that prints it keeps its own figure.
    assert resolve_network(snap.dsos, snap.taxes, date(2026, 9, 1)) == snap.dsos
    # Each year bills its own sheet's fee: 17,51 in 2025.
    earlier = resolve_network(blank, snap.taxes, date(2025, 11, 1))
    assert earlier[DSO_FLUVIUS_KEMPEN].metering_per_year == pytest.approx(17.51 * 1.06)
    # A year whose sheet has not been read is read as printed.
    assert resolve_network(blank, snap.taxes, date(2027, 1, 1)) == blank


def _custom_data() -> dict[str, object]:
    return {
        CONF_DSO: DSO_SIBELGA,
        CONF_CALIBER: "q10",
        CONF_CUSTOM_PRICE: 7.5,
        CONF_CUSTOM_FEE: 60.0,
        CONF_CUSTOM_T1_FIXED: 15.9,
        CONF_CUSTOM_T1_PROP: 1.99,
        CONF_CUSTOM_T2_FIXED: 43.07,
        CONF_CUSTOM_T2_PROP: 1.447,
        CONF_CUSTOM_TRANSPORT: 0.165,
        CONF_CUSTOM_METERING: 24.95,
        CONF_CUSTOM_EXCISE_LOW: 1.09286,
        CONF_CUSTOM_EXCISE_HIGH: 1.18296,
        CONF_CUSTOM_LEVY: 12.59,
    }


def test_the_custom_card_prices_like_a_real_one() -> None:
    snap = build_snapshot(_custom_data())
    assert snap.energy == FixedRates(price=approx(0.075), yearly_fixed_fee=60.0)
    breakdown = compute_breakdown(snap, DSO_SIBELGA, 17_000.0, snap.energy.price)
    assert breakdown.network == pytest.approx(0.01447 + 0.00165)
    assert breakdown.taxes == pytest.approx(0.0111936, abs=1e-9)
    fixed = fixed_costs(snap, DSO_SIBELGA, 17_000.0, "q10")
    assert fixed.total == pytest.approx(60.0 + 43.07 + 24.95 + 12.59)
    assert snap.dsos[DSO_SIBELGA].tiers[TIER_T2].fixed_per_year == pytest.approx(43.07)


def test_a_walloon_custom_card_bills_the_law_s_levies() -> None:
    """Neither the energy contribution nor the connection fee is typed: the
    law's are billed in every month a bill can reach, which is why the form
    no longer asks for them."""
    data = {**_custom_data(), CONF_REGION: REGION_WALLONIA, CONF_DSO: DSO_ORES}
    data.pop(CONF_CUSTOM_LEVY)
    taxes = resolve_for_delivery(build_snapshot(data), date(2026, 7, 1)).taxes
    assert taxes.connection_fee == pytest.approx(0.000075)
    assert taxes.energy_contribution == pytest.approx(0.0009978 * 1.06)
    later = resolve_for_delivery(build_snapshot(data), date(2026, 9, 1)).taxes
    assert later.energy_contribution == 0.0


def test_the_custom_card_without_a_second_excise_band_is_one_rate() -> None:
    data = _custom_data()
    data.pop(CONF_CUSTOM_EXCISE_HIGH)
    assert build_snapshot(data).taxes.excise_bands == ((None, pytest.approx(0.0109286)),)


def _quote(label: str, cost: float | None, provisional: bool = False) -> Quote:
    return Quote(
        "s", label, label, cost, None if cost is None else cost / 17000, 100.0, True, provisional
    )


def test_daily_ranking_saving_and_round_trip() -> None:
    quotes = [_quote("a", 1500.0), _quote("b", 1600.0), _quote("c", None)]
    ranking = DailyRanking.from_quotes(date(2026, 9, 29), quotes, ("s", "b"))
    assert ranking.own_cost == 1600.0
    assert ranking.saving == pytest.approx(100.0)
    assert len(ranking.rows) == 2
    assert DailyRanking.from_json(ranking.to_json()) == ranking
    assert DailyRanking.from_json({"day": "bad"}) is None
    assert DailyRanking.from_quotes(date(2026, 9, 29), quotes, ("s", "zz")).saving is None


def test_a_ranking_keeps_what_the_table_shows_and_reads_an_older_one() -> None:
    quote = replace(_quote("a", 1500.0), all_in=0.0812, provisional=True, read_by_ocr=True)
    ranking = DailyRanking.from_quotes(date(2026, 9, 29), [quote], ("s", "a"))
    restored = DailyRanking.from_json(ranking.to_json())
    assert restored is not None
    [row] = restored.rows
    assert (row.all_in, row.provisional, row.read_by_ocr) == (0.0812, True, True)
    assert row.quote().all_in == 0.0812 and ranking.tabled
    older = DailyRanking.from_json(
        {"day": "2026-09-29", "own": ["s", "a"], "rows": [["s", "a", "A", 1500.0]]}
    )
    assert older is not None and older.saving == 0.0
    assert older.rows[0].all_in is None and not older.tabled


def test_ranking_minute_is_stable_and_within_the_day() -> None:
    assert ranking_minute("abc") == ranking_minute("abc")
    assert 0 <= ranking_minute("abc") < 24 * 60


async def test_a_quote_bills_the_data_management_fee_a_card_leaves_out() -> None:
    """Luminus's Flemish cards print no data management fee; a quote bills the
    regulated one, as the running costs do."""
    card = engie.parse_snapshot(
        "engie_easy_variable",
        REGION_FLANDERS,
        fixture_text("engie", "G_EASY_R_GREY_C_I_12_V_F_202609.pdf"),
    )
    card = replace(
        card,
        dsos={key: replace(overlay, metering_per_year=0.0) for key, overlay in card.dsos.items()},
    )
    extractor = replace(
        engie.EXTRACTOR, fetch_index=AsyncMock(return_value={"ZTP101": {"2026-09": 61.768}})
    )
    quote = await quote_contract(
        AsyncMock(),
        extractor,
        "engie_easy_variable",
        REGION_FLANDERS,
        Household(DSO_FLUVIUS_KEMPEN, CALIBER_Q10, 17_000.0),
        "2026-09",
        IndexCache(),
        use_archive=False,
        card=card,
    )
    # The supplier's 55, Kempen's mid tier 85,83 and the 2026 data management
    # fee, 17,85 excluding VAT.
    assert quote.fixed == pytest.approx(55.0 + 85.83 + 17.85 * 1.06)
    assert quote.all_in is not None and quote.fixed is not None
    assert quote.annual_cost == pytest.approx(17_000.0 * quote.all_in + quote.fixed)


async def test_a_ranking_quotes_the_household_on_its_own_waiver() -> None:
    """The own row is the household's contract, not a new customer's: of the
    twelve months its card waives Engie's 55 a year for, from its start on 1
    March 2026, it has the 181 days after 1 September to quote."""
    card = replace(
        engie.parse_snapshot(
            "engie_easy_variable",
            REGION_FLANDERS,
            fixture_text("engie", "G_EASY_R_GREY_C_I_12_V_F_202609.pdf"),
        ),
        fee_waived_months=12,
    )
    extractor = replace(
        engie.EXTRACTOR, fetch_index=AsyncMock(return_value={"ZTP101": {"2026-09": 61.768}})
    )

    async def own_row(fee_waived: tuple[date, date] | None) -> Quote:
        own = OwnContract(extractor, "engie_easy_variable", card, fee_waived=fee_waived)
        with patch("custom_components.be_gas_prices.compare.all_extractors", return_value=()):
            quotes, _ = await rank(
                AsyncMock(),
                REGION_FLANDERS,
                Household(DSO_FLUVIUS_KEMPEN, CALIBER_Q10, 17_000.0),
                "2026-09",
                use_archive=False,
                own=own,
            )
        return quotes[0]

    plain = await own_row(None)
    signed = await own_row((date(2026, 3, 1), date(2027, 3, 1)))
    assert plain.fixed is not None and signed.fixed is not None
    assert plain.fixed - signed.fixed == pytest.approx(55.0 * 181 / 365)


async def test_a_card_waiving_its_fee_is_quoted_as_a_new_customer_signs_on_it() -> None:
    """A card read for the quote is signed on this month, so the twelve months
    it waives Engie's 55 a year for cover the year quoted. A card the caller
    holds pays it outside its own contract's waiver: none, or from 1 March
    2026 the 181 days of it left after 1 September."""
    card = replace(
        engie.parse_snapshot(
            "engie_easy_variable",
            REGION_FLANDERS,
            fixture_text("engie", "G_EASY_R_GREY_C_I_12_V_F_202609.pdf"),
        ),
        fee_waived_months=12,
    )
    extractor = replace(
        engie.EXTRACTOR, fetch_index=AsyncMock(return_value={"ZTP101": {"2026-09": 61.768}})
    )

    async def quote(**kwargs: Any) -> Quote:
        return await quote_contract(
            AsyncMock(),
            extractor,
            "engie_easy_variable",
            REGION_FLANDERS,
            Household(DSO_FLUVIUS_KEMPEN, CALIBER_Q10, 17_000.0),
            "2026-09",
            IndexCache(),
            use_archive=False,
            **kwargs,
        )

    with patch(
        "custom_components.be_gas_prices.compare.current_card",
        AsyncMock(return_value=(card, "live")),
    ):
        new = await quote()
    held = await quote(card=card)
    signed = await quote(card=card, fee_waived=(date(2026, 3, 1), date(2027, 3, 1)))
    assert new.fixed is not None and held.fixed is not None and signed.fixed is not None
    assert held.fixed - new.fixed == pytest.approx(55.0)
    assert held.fixed - signed.fixed == pytest.approx(55.0 * 181 / 365)


async def test_a_card_published_as_images_is_quoted_on_the_archive_reading() -> None:
    card = engie.parse_snapshot(
        "engie_easy_variable",
        REGION_FLANDERS,
        fixture_text("engie", "G_EASY_R_GREY_C_I_12_V_F_202609.pdf"),
    )
    extractor = replace(
        engie.EXTRACTOR,
        fetch=AsyncMock(side_effect=CardNotReadableError("card has no text layer")),
        fetch_index=None,
    )
    household = Household(DSO_FLUVIUS_KEMPEN, CALIBER_Q10, 17_000.0)
    row = AsyncMock(return_value=ArchivedRow(card, True))
    with patch("custom_components.be_gas_prices.month_cards.fetch_archived_row", row):
        quote = await quote_contract(
            AsyncMock(),
            extractor,
            "engie_easy_variable",
            REGION_FLANDERS,
            household,
            "2026-09",
            IndexCache(),
            use_archive=True,
        )
        refused = await quote_contract(
            AsyncMock(),
            extractor,
            "engie_easy_variable",
            REGION_FLANDERS,
            household,
            "2026-09",
            IndexCache(),
            use_archive=False,
        )
    assert quote.read_by_ocr and quote.error is None and quote.annual_cost is not None
    assert row.await_count == 1
    assert "Engie Easy Variable OCR" in quote_table([quote], own=None, region=REGION_FLANDERS)
    # An entry that keeps the archive out is not priced on it.
    assert refused.error is not None and refused.annual_cost is None


class _Body:
    async def iter_chunked(self, _size: int) -> AsyncIterator[bytes]:
        yield b"listing"


class _Listing:
    status = 200
    content_length = None
    headers: ClassVar[dict[str, str]] = {}
    history = ()
    content = _Body()

    async def __aenter__(self) -> _Listing:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def text(self, errors: str = "strict") -> str:
        return "listing"


class _Web:
    def __init__(self) -> None:
        self.asked: list[str] = []

    def get(self, url: str, **_kwargs: Any) -> _Listing:
        self.asked.append(url)
        return _Listing()


async def test_a_ranking_reads_what_a_supplier_s_contracts_share_once() -> None:
    """Two contracts off one listing page: the second is served the page the
    first read rather than downloading and parsing it again."""
    card = _flow_card()

    async def fetch(session: Any, contract: str, _region: str) -> SupplierSnapshot:
        await _pdf.fetch_text(session, "https://acme.test/listing")
        return replace(card, contract=contract)

    acme = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=tuple(
            Contract(id=f"acme_{n}", label=f"Acme {n}", kind="indexed") for n in ("a", "b")
        ),
        fetch=fetch,
    )
    web = _Web()
    household = Household(dso=DSO_ORES, caliber=CALIBER_Q10, annual_kwh=17_000.0)
    with patch("custom_components.be_gas_prices.compare.all_extractors", return_value=(acme,)):
        quotes, skipped = await rank(
            web,  # type: ignore[arg-type]
            "wallonia",
            household,
            "2026-09",
            use_archive=False,
        )
    assert (len(quotes), skipped) == (2, 0)
    assert web.asked == ["https://acme.test/listing"]


@pytest.mark.freeze_time("2026-09-30 12:00:00+02:00")
async def test_an_earlier_contract_s_months_read_a_shared_page_once() -> None:
    """Bolt's variable months each walk down the same versions of its card:
    one fill reads what its months share once."""
    web = _Web()

    async def fetch_for_month(_session: Any, _contract: str, _region: str, _first: date) -> None:
        await _pdf.fetch_text(web, "https://acme.test/listing")  # type: ignore[arg-type]

    stub = replace(engie.EXTRACTOR, fetch_for_month=fetch_for_month)
    data = record_switch(dict(ENTRY), date(2026, 7, 1))
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        await PeriodBilling(MonthCardCache()).fill(
            AsyncMock(), data, date(2026, 9, 30), use_archive=False
        )
    assert web.asked == ["https://acme.test/listing"]


@pytest.mark.freeze_time("2026-07-20 10:00:00+02:00")
async def test_the_walk_back_to_a_last_card_reads_a_shared_page_once() -> None:
    """A contract left this month that no month back holds a card of: the
    page the months share is read once by the fill and once by the walk."""
    web = _Web()
    months: list[date] = []

    async def fetch_for_month(_session: Any, _contract: str, _region: str, first: date) -> None:
        months.append(first)
        await _pdf.fetch_text(web, "https://acme.test/listing")  # type: ignore[arg-type]

    stub = replace(
        engie.EXTRACTOR,
        fetch=AsyncMock(side_effect=CardNotListedError("Engie: no gas card listed")),
        fetch_for_month=fetch_for_month,
        fetch_index=None,
    )
    data = record_switch(dict(ENTRY), date(2026, 7, 10))
    kwh_days = {date(2026, 7, 1) + timedelta(days=day): 10.0 for day in range(20)}
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        costs, missing = await PeriodBilling(MonthCardCache()).bill(
            AsyncMock(), data, date(2026, 7, 20), kwh_days, 5_000.0, use_archive=False
        )
    assert costs == [] and len(missing) == 1
    assert len(months) == 11
    assert web.asked == ["https://acme.test/listing"] * 2


async def test_the_walk_back_stops_asking_a_supplier_that_is_down(
    freezer: FrozenDateTimeFactory,
) -> None:
    """The months known to have no card were each asked for again at every
    tick of an outage, one timeout after another, past the one that has it."""
    december = replace(_flow_card(), energy=FixedRates(price=0.09))
    down = False
    months: list[str] = []

    async def fetch_for_month(
        _session: Any, _contract: str, _region: str, first: date
    ) -> SupplierSnapshot | None:
        months.append(f"{first:%Y-%m}")
        if down:
            raise ExtractorError("network error fetching x: TimeoutError")
        return december if first == date(2025, 12, 1) else None

    stub = replace(
        engie.EXTRACTOR,
        fetch=AsyncMock(side_effect=CardNotListedError("Engie: no gas card listed")),
        fetch_for_month=fetch_for_month,
        fetch_index=None,
    )
    data = record_switch(dict(ENTRY), date(2026, 7, 10))
    kwh_days = {date(2026, 1, 1) + timedelta(days=day): 10.0 for day in range(200)}
    billing = PeriodBilling(MonthCardCache())
    asked: list[int] = []
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        for day in (20, 21):
            freezer.move_to(datetime(2026, 7, day, 12, tzinfo=UTC))
            months.clear()
            [cost], missing = await billing.bill(
                AsyncMock(), data, date(2026, 7, day), kwh_days, 5_000.0, use_archive=False
            )
            assert missing == [] and _energy_price(cost) == pytest.approx(0.09)
            asked.append(len(months))
            down = True
    # Each month of this year once, then once more by the walk.
    assert asked == [7, 7]


async def test_a_ranking_quotes_a_typed_card_among_the_suppliers() -> None:
    """A custom household's own contract is no supplier's: handed to the
    ranking, it is quoted and sorted with the others."""
    card = _flow_card()

    async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
        return replace(card, contract=contract)

    acme = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=(Contract(id="acme_a", label="Acme a", kind="indexed"),),
        fetch=fetch,
    )
    data = {**_custom_data(), CONF_DSO: DSO_ORES}
    household = Household(dso=DSO_ORES, caliber=CALIBER_Q10, annual_kwh=17_000.0)
    with patch("custom_components.be_gas_prices.compare.all_extractors", return_value=(acme,)):
        quotes, _skipped = await rank(
            AsyncMock(),
            "wallonia",
            household,
            "2026-09",
            use_archive=False,
            own=OwnContract(providers.get(SUPPLIER_CUSTOM), CUSTOM_CONTRACT, build_snapshot(data)),
        )
    assert {(q.supplier, q.contract) for q in quotes} == {
        ("acme", "acme_a"),
        (SUPPLIER_CUSTOM, CUSTOM_CONTRACT),
    }
    costs = [q.annual_cost for q in quotes]
    assert None not in costs and costs == sorted(costs)  # type: ignore[type-var]


async def test_a_ranking_prices_every_indexed_row_on_the_month_quoted() -> None:
    """Suppliers publish their index values on their own schedules: a row
    whose supplier has published neither the month quoted nor the month
    before is on its card's price like a row with no values at all, not on
    an older month's value, which would rank it on another month than the
    rest."""
    card = _flow_card()
    assert isinstance(card.energy, IndexedRates)
    index = card.energy.index

    async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
        return replace(card, contract=contract)

    def supplier(name: str, table: dict[str, dict[str, float]] | None) -> SupplierExtractor:
        return SupplierExtractor(
            id=name,
            label=name,
            contracts=(Contract(id=f"{name}_a", label=f"{name} a", kind="indexed"),),
            fetch=fetch,
            fetch_index=None if table is None else AsyncMock(return_value=table),
        )

    suppliers = (
        supplier("lagging", {index: {"2026-08": 40.0}}),
        supplier("published", {index: {"2026-08": 40.0, "2026-10": 80.0}}),
        supplier("none", None),
    )
    household = Household(dso=DSO_ORES, caliber=CALIBER_Q10, annual_kwh=17_000.0)
    with patch("custom_components.be_gas_prices.compare.all_extractors", return_value=suppliers):
        quotes, _skipped = await rank(
            AsyncMock(), "wallonia", household, "2026-10", use_archive=False
        )
    by_supplier = {q.supplier: q for q in quotes}
    lagging, published, card_price = (
        by_supplier[name] for name in ("lagging", "published", "none")
    )
    assert lagging.annual_cost == pytest.approx(card_price.annual_cost)
    assert lagging.provisional and card_price.provisional
    # The month quoted, once published, prices the row and settles it.
    assert published.all_in is not None and card_price.all_in is not None
    assert published.all_in > card_price.all_in and not published.provisional


async def test_a_quote_prices_an_unsettled_index_on_the_month_before() -> None:
    """Most cards print an index known only after delivery at the value of
    the month before: a quote whose supplier has published that value is on
    it, as those cards are, rather than on a card printed at a forecast. A
    settled index is not, since its card prints the month's own value."""
    card = _flow_card()
    assert isinstance(card.energy, IndexedRates) and not card.energy.settled
    index = card.energy.index
    table = {index: {"2026-09": 40.0}}
    household = Household(dso=DSO_ORES, caliber=CALIBER_Q10, annual_kwh=17_000.0)

    async def quote(leg: IndexedRates) -> Quote:
        extractor = replace(engie.EXTRACTOR, fetch_index=AsyncMock(return_value=table))
        return await quote_contract(
            AsyncMock(),
            extractor,
            "engie_flow",
            "wallonia",
            household,
            "2026-10",
            IndexCache(),
            use_archive=False,
            card=replace(card, energy=leg),
        )

    previous = await quote(card.energy)
    settled = await quote(replace(card.energy, settled=True))
    assert previous.all_in is not None and settled.all_in is not None
    assert previous.provisional
    assert previous.all_in < settled.all_in


async def test_the_own_contract_is_priced_on_the_entry_s_index_values() -> None:
    """The entry chose its energy leg on its own index table: the comparison
    prices on that table rather than fetching another, which may fail."""
    card = _flow_card()
    failing = AsyncMock(side_effect=ExtractorError("HTTP 503 fetching x"))
    engie_down = replace(engie.EXTRACTOR, fetch_index=failing)
    own = OwnContract(engie_down, "engie_flow", card, table={"ZTPDAM": {"2026-09": 70.0}})
    indices = IndexCache(own)
    assert await indices.table(AsyncMock(), engie_down) == {"ZTPDAM": {"2026-09": 70.0}}
    failing.assert_not_called()
    # An entry that holds no table yet leaves the supplier's to be fetched.
    fetched = AsyncMock(return_value={"ZTPDAM": {"2026-09": 71.0}})
    engie_up = replace(engie.EXTRACTOR, fetch_index=fetched)
    indices = IndexCache(OwnContract(engie_up, "engie_flow", card, table=None))
    assert await indices.table(AsyncMock(), engie_up) == {"ZTPDAM": {"2026-09": 71.0}}


async def test_a_stored_signing_card_past_the_archive_s_reach_is_kept() -> None:
    """Another release stored June 2025's card, which no one serves now: it
    is all there is, and stays; the flag to read it again outlives a
    restart until it was read."""
    card = replace(_flow_card(), publication_label="2025-06", valid_until=date(2025, 6, 30))
    stored = {
        "engie/engie_flow/wallonia/2025-06": {
            "snapshot": snapshot_to_json(card),
            "source": "supplier",
            "fetched_at": "2025-07-01T00:00:00+00:00",
        }
    }
    cache = MonthCardCache()
    cache.load_json(stored, reread=True)
    restarted = MonthCardCache()
    restarted.load_json(cache.to_json())
    held = restarted.get("engie", "engie_flow", "wallonia", "2025-06")
    assert held is not None and held.reread
    gone = replace(engie.EXTRACTOR, fetch_for_month=AsyncMock(return_value=None))
    row = await restarted.card(
        AsyncMock(), gone, "engie_flow", "wallonia", "2025-06", use_archive=False
    )
    assert row.snapshot == card and not row.reread


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_month_no_one_holds_is_asked_again_after_a_day(freezer: Any) -> None:
    """Not on every tick of the day: the archive captures a month late, and
    a supplier can reissue, so it is asked again the next day."""
    gone = AsyncMock(return_value=None)
    extractor = replace(engie.EXTRACTOR, fetch_for_month=gone)
    cache = MonthCardCache()
    for step, asked in (
        (timedelta(0), 1),
        (timedelta(hours=23, minutes=59), 1),
        (timedelta(minutes=1), 2),
    ):
        freezer.tick(step)
        row = await cache.card(
            AsyncMock(), extractor, "engie_flow", "wallonia", "2026-07", use_archive=False
        )
        assert row.snapshot is None
        assert gone.await_count == asked


_ARCHIVED = "custom_components.be_gas_prices.month_cards.fetch_archived_card"


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize("month", ["2026-07", "2026-07-15"])
@pytest.mark.parametrize("archive_up", [True, False])
async def test_a_card_served_empty_for_a_day_is_none(
    freezer: FrozenDateTimeFactory, month: str, archive_up: bool
) -> None:
    """A server at fault at first, asked again every tick. Empty a day later
    it is the file, no card: asked for ever, a contract signed that month
    kept a card not read just now whatever was typed. Not while the card
    archive, which may hold it, is down, nor on a second fault months after
    the first."""

    async def own(session: Any, _c: str, _r: str, _day: date) -> SupplierSnapshot | None:
        await _pdf.fetch_pdf_text(session, "https://x.test/card.pdf")
        return None

    extractor = replace(engie.EXTRACTOR, fetch_for_month=own, fetch_on_day=own)
    cache = MonthCardCache()
    told: list[str] = []
    body = AsyncMock(return_value=b"")
    row = AsyncMock(side_effect=None if archive_up else ArchiveUnavailable("HTTP 503"))
    row.return_value = None
    with patch(_ARCHIVED, row), patch.object(_pdf, "fetch_bytes", body):
        for hours in (0, 24 * 90, 1, 22, 1, 23, 1):
            freezer.tick(timedelta(hours=hours))
            before = body.await_count
            try:
                held = await cache.card(
                    AsyncMock(), extractor, "engie_flow", "wallonia", month, use_archive=True
                )
            except ExtractorError as err:
                assert str(err).endswith("empty answer")
                told.append("failed")
            else:
                assert held.snapshot is None
                told.append("none" if body.await_count > before else "none, held")
    # A day's own card is the supplier's alone to give.
    if archive_up or month == "2026-07-15":
        assert told == ["failed"] * 4 + ["none", "none, held", "none"]
    else:
        assert told == ["failed"] * 7


async def test_a_past_month_is_read_from_the_card_archive_first() -> None:
    """One small file from the card archive rather than the supplier's PDF
    and its parse; the supplier is asked only for a month the archive does
    not hold."""
    card = replace(_flow_card(), publication_label="2026-07", valid_until=date(2026, 7, 31))
    own = AsyncMock(return_value=card)
    supplier = replace(engie.EXTRACTOR, fetch_for_month=own)
    cache = MonthCardCache()
    with patch(_ARCHIVED, AsyncMock(return_value=card)):
        row = await cache.card(
            AsyncMock(), supplier, "engie_flow", "wallonia", "2026-07", use_archive=True
        )
    assert row.snapshot == card and row.source == "archive"
    assert own.await_count == 0
    with patch(_ARCHIVED, AsyncMock(return_value=None)):
        row = await cache.card(
            AsyncMock(), supplier, "engie_flow", "wallonia", "2026-06", use_archive=True
        )
    assert row.snapshot == card and row.source == "supplier"
    assert own.await_count == 1


async def test_a_card_archive_down_leaves_the_month_to_the_supplier() -> None:
    card = replace(_flow_card(), publication_label="2026-07", valid_until=date(2026, 7, 31))
    down = AsyncMock(side_effect=ArchiveUnavailable("HTTP 503 fetching x"))
    cache = MonthCardCache()
    with patch(_ARCHIVED, down):
        row = await cache.card(
            AsyncMock(),
            replace(engie.EXTRACTOR, fetch_for_month=AsyncMock(return_value=card)),
            "engie_flow",
            "wallonia",
            "2026-07",
            use_archive=True,
        )
        assert row.source == "supplier"
        # Neither has it: asked again next tick, not remembered as absent.
        with pytest.raises(ArchiveUnavailable):
            await cache.card(
                AsyncMock(),
                replace(engie.EXTRACTOR, fetch_for_month=AsyncMock(return_value=None)),
                "engie_flow",
                "wallonia",
                "2026-06",
                use_archive=True,
            )
    assert cache.get("engie", "engie_flow", "wallonia", "2026-06") is None


def test_quote_table_bolds_the_own_row_and_signs_the_gap() -> None:
    own = _quote("own", 1600.0)
    table = quote_table(
        [_quote("cheap", 1500.0, provisional=True), own, _quote("broken", None)],
        own=own,
        region=REGION_FLANDERS,
    )
    lines = table.splitlines()
    assert lines[2].startswith("| 1 | cheap ~ | 1,500.00 | -100.00 |")
    assert "**own**" in lines[3] and "+0.00" in lines[3]
    assert lines[4].startswith("| - | broken | - | - |")


def test_quote_table_marks_a_withdrawn_own_contract() -> None:
    """Eneco's Aardgas Vast is no longer sold: a household still on it sees
    its row marked † as in the product list, a stored ranking's too, and a
    product still sold is not."""
    own = replace(
        _quote("Eneco Aardgas Vast", 1600.0, provisional=True),
        supplier="eneco",
        contract="eneco_aardgas_vast",
    )
    sold = replace(
        _quote("Eneco Aardgas Flex", 1500.0), supplier="eneco", contract="eneco_aardgas_flex"
    )
    lines = quote_table([sold, own], own=own, region=REGION_FLANDERS).splitlines()
    assert lines[2].startswith("| 1 | Eneco Aardgas Flex | ")
    assert lines[3].startswith("| 2 | **Eneco Aardgas Vast † ~** | ")
    ranking = DailyRanking.from_quotes(
        date(2026, 12, 8), [sold, own], ("eneco", "eneco_aardgas_vast")
    )
    stored = [row.quote() for row in ranking.rows]
    assert "**Eneco Aardgas Vast † ~**" in quote_table(
        stored, own=stored[1], region=REGION_FLANDERS
    )


def test_the_custom_card_follows_the_entry_dso_and_caliber() -> None:
    data = _custom_data()
    data[CONF_DSO] = DSO_ORES
    assert set(build_snapshot(data).dsos) == {DSO_ORES}
    # The levy typed for the smallest caliber covers both halves of it.
    assert build_snapshot(_custom_data()).taxes.osp_by_caliber == {
        "q10_le5000": 12.59,
        "q10_gt5000": 12.59,
    }
    data = _custom_data()
    data[CONF_CALIBER] = "q16"
    assert build_snapshot(data).taxes.osp_by_caliber == {"q16": 12.59}


def test_a_schema_bump_still_reads_older_cards(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bump that only adds a field keeps what an older release stored and
    the archive rows it wrote; one that raises the floor drops them, and a
    newer schema than this release knows is never read."""
    card = _flow_card()
    blob = snapshot_to_json(card)
    version = snapshot_codec.SNAPSHOT_SCHEMA_VERSION
    monkeypatch.setattr(snapshot_codec, "SNAPSHOT_SCHEMA_VERSION", version + 1)
    assert snapshot_from_json(blob) == card
    assert snapshot_to_json(card)["schema"] == version + 1
    monkeypatch.setattr(snapshot_codec, "SNAPSHOT_SCHEMA_FLOOR", version + 1)
    with pytest.raises(SnapshotDecodeError):
        snapshot_from_json(blob)
    with pytest.raises(SnapshotDecodeError):
        snapshot_from_json({**blob, "schema": version + 2})


@pytest.mark.parametrize(
    "spoil",
    [
        lambda blob: blob["energy"].update(price=float("nan")),
        lambda blob: blob["energy"].update(fee=float("inf")),
        lambda blob: blob["energy"].update(fee="inf"),
        lambda blob: blob["taxes"].update(contribution=10**400),
        lambda blob: next(iter(blob["dsos"].values())).update(transport=float("-inf")),
    ],
)
def test_a_stored_figure_that_is_no_finite_number_is_refused(spoil: Any) -> None:
    """The card archive's rows come over the network and ``json`` reads NaN
    and Infinity: one such figure would price every bill as NaN."""
    blob = json.loads(json.dumps(snapshot_to_json(_flow_card())))
    spoil(blob)
    with pytest.raises(SnapshotDecodeError, match="not a finite figure"):
        snapshot_from_json(blob)


@pytest.mark.parametrize("count", [-1, 100, 10**6, 1.5, True, "12"])
def test_a_stored_count_of_waived_months_out_of_range_is_refused(count: Any) -> None:
    """Months past what the bill's dates can reach would raise when the
    waiver's end is worked out, failing the tick."""
    blob = snapshot_to_json(replace(_flow_card(), fee_waived_months=12))
    assert snapshot_from_json(blob).fee_waived_months == 12
    with pytest.raises(SnapshotDecodeError, match="waived months"):
        snapshot_from_json({**blob, "fee_waived_months": count})


def test_month_cards_of_an_older_schema_are_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    card = replace(_flow_card(), publication_label="2026-07", valid_until=date(2026, 7, 31))
    stored = {
        "engie/engie_flow/wallonia/2026-07": {
            "snapshot": snapshot_to_json(card),
            "source": "archive",
            "fetched_at": "2026-08-01T00:00:00+00:00",
        }
    }
    monkeypatch.setattr(
        snapshot_codec, "SNAPSHOT_SCHEMA_VERSION", snapshot_codec.SNAPSHOT_SCHEMA_VERSION + 1
    )
    cache = MonthCardCache()
    cache.load_json(stored, reread=True)
    held = cache.get("engie", "engie_flow", "wallonia", "2026-07")
    assert held is not None and held.snapshot == card and held.reread


@pytest.mark.parametrize("use_archive", [True, False], ids=["archive", "supplier alone"])
@pytest.mark.parametrize(
    "silent",
    [
        "supplier",
        "listing",
        "listing gone",
        "no file",
        "archive",
        "archive, images",
        "december's card",
    ],
)
async def test_an_earlier_contract_waits_for_a_card_nobody_answered_about(
    use_archive: bool, silent: str, freezer: FrozenDateTimeFactory
) -> None:
    """Home Assistant restarted with the router still down: the contract left
    in January was billed on December's card for an hour, 36 EUR more in the
    year's cost, which the recorder kept. It waits for an answer, and once
    told there is no card stays on the last one whatever fails after."""
    down = ExtractorError("network error fetching https://x: Cannot connect to host")
    region = OtherRegionCardError("Engie: the card is for flanders")
    december = replace(_flow_card(), energy=FixedRates(price=0.09))
    failing = True

    async def fetch(_s: object, _c: str, _r: str) -> SupplierSnapshot:
        if silent == "archive, images":
            raise CardNotReadableError("Engie: a card of page images")
        if failing and silent == "listing":
            raise ExtractorError("Engie: the listing links no gas card")
        if failing and silent == "listing gone":
            raise ExtractorError("HTTP 404 fetching https://x/cards")
        if failing and silent == "no file":
            raise CardNotFiledError("Engie: no card for 2027-01 or the month before")
        raise down if failing and silent == "supplier" else region

    async def for_month(_s: object, _c: str, _r: str, first: date) -> SupplierSnapshot | None:
        if failing and silent == "december's card" and first == date(2026, 12, 1):
            raise down
        return {date(2026, 11, 1): _flow_card(), date(2026, 12, 1): december}.get(first)

    async def row(*_args: object) -> SupplierSnapshot | None:
        if failing and silent.startswith("archive"):
            raise ArchiveUnavailable("network error fetching https://y")
        return None

    stub = replace(engie.EXTRACTOR, fetch=fetch, fetch_for_month=for_month, fetch_index=None)
    data = record_switch(dict(ENTRY), date(2027, 1, 10))
    kwh_days = {date(2027, 1, 1) + timedelta(days=day): 10.0 for day in range(20)}
    billing = PeriodBilling(MonthCardCache())
    asked = AsyncMock(side_effect=row)
    told = []
    with (
        patch.dict(providers.EXTRACTORS, {"engie": stub}),
        patch("custom_components.be_gas_prices.contract_periods.fetch_archived_card", asked),
        patch("custom_components.be_gas_prices.month_cards.fetch_archived_card", asked),
        patch("custom_components.be_gas_prices.month_cards.fetch_archived_row", asked),
    ):
        # Down, back, down again an hour later and the day after.
        for day, hour in ((20, 10), (20, 11), (20, 12), (21, 13)):
            failing = hour != 11
            freezer.move_to(datetime(2027, 1, day, hour, tzinfo=UTC))
            costs, missing = await billing.bill(
                AsyncMock(),
                data,
                date(2027, 1, day),
                kwh_days,
                5_000.0,
                use_archive=use_archive,
            )
            assert len(costs) + len(missing) == 1
            told.append(_energy_price(costs[0]) if costs else None)
    waits = use_archive or not silent.startswith("archive")
    assert told == [None if waits else pytest.approx(0.09)] + [pytest.approx(0.09)] * 3
