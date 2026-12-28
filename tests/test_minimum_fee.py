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

"""What a contract left early owes of its supplier's yearly fee."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.be_gas_prices import providers
from custom_components.be_gas_prices.backfill_cost import cost_rows
from custom_components.be_gas_prices.const import (
    CONF_CALIBER,
    CONF_CONTRACT,
    CONF_CONTRACT_START_DATE,
    CONF_CUSTOM_SUPPLIER,
    CONF_DSO,
    CONF_REGION,
    CONF_SUPPLIER,
    CONF_TARIFF_CARD_DATE,
    DSO_ORES,
    REGION_FLANDERS,
    REGION_WALLONIA,
    SUPPLIER_CUSTOM,
)
from custom_components.be_gas_prices.contract_periods import (
    PeriodBilling,
    came_from_another_supplier,
    owed_fee_share,
    previous_contracts,
    record_switch,
    remove_last_switch,
)
from custom_components.be_gas_prices.coordinator_store import _card_digest, _StoreMixin
from custom_components.be_gas_prices.month_cards import MonthCardCache
from custom_components.be_gas_prices.providers import (
    belvus,
    bolt,
    dots,
    elegant,
    eneco,
    energiebe,
    engie,
    frank,
    luminus,
    mega,
    octaplus,
    totalenergies,
)
from custom_components.be_gas_prices.providers._minimum_fee import minimum_fee
from custom_components.be_gas_prices.providers.base import MinimumFee, SupplierSnapshot
from custom_components.be_gas_prices.running_costs import RunningCosts
from custom_components.be_gas_prices.snapshot_codec import (
    SnapshotDecodeError,
    snapshot_from_json,
    snapshot_to_json,
)
from tests import fixture_text

SIX_NEW = MinimumFee(months=6, new_customer=True)
SIX_CONTRACT = MinimumFee(months=6)
YEAR_NEW = MinimumFee(months=12, new_customer=True)
YEAR_CHANGE = MinimumFee(months=12, on_change=True)
EACH_YEAR = MinimumFee(months=12, each_year=True, on_change=True)

_LUMINUS = "LUMINUS_PL_202609_{}_Online_Sales_Luminusbe.pdf"
_MEGA = "Mega-FR-NG-B2C-WL-092026-{}.pdf"
_FRANK = "Frank Energie Tariefkaart Gas ZTP {} 2026.pdf"


@pytest.mark.parametrize(
    ("module", "contract", "region", "card", "reader", "expected"),
    [
        (
            luminus,
            "luminus_comfyflex",
            REGION_WALLONIA,
            _LUMINUS.format("ZGR2A0_FR_WAL_ComfyFlex_Gas_1_year"),
            "plain",
            SIX_NEW,
        ),
        (
            luminus,
            "luminus_maxxfix",
            REGION_WALLONIA,
            _LUMINUS.format("ZGR2B2X_FR_WAL_MaxxFix_Gas_2_year"),
            "plain",
            YEAR_NEW,
        ),
        (
            mega,
            "mega_smart_flex",
            REGION_WALLONIA,
            _MEGA.format("Smart0109"),
            "plain",
            SIX_CONTRACT,
        ),
        (
            mega,
            "mega_zen_fixed",
            REGION_WALLONIA,
            _MEGA.format("Zen0109-Fixed"),
            "plain",
            EACH_YEAR,
        ),
        (
            octaplus,
            "octaplus_boostfix",
            REGION_WALLONIA,
            "G_OCTA_BOOSTFIX_RE_WL_FR.pdf",
            "layout",
            EACH_YEAR,
        ),
        (
            octaplus,
            "octaplus_smartvariable",
            REGION_WALLONIA,
            "G_OCTA_SMARTVARIABLE_RE_WL_FR.pdf",
            "layout",
            SIX_CONTRACT,
        ),
        (
            totalenergies,
            "totalenergies_mycomfort_variable",
            REGION_WALLONIA,
            "MYCOMFORT_GAS_WAL_FR.pdf",
            "layout",
            SIX_NEW,
        ),
        (
            totalenergies,
            "totalenergies_mycomfort_fixed",
            REGION_WALLONIA,
            "MYCOMFORT-FIXED_GAS_WAL_FR.pdf",
            "layout",
            YEAR_NEW,
        ),
        (
            energiebe,
            "energiebe_variable",
            REGION_FLANDERS,
            "Energie_be_Gas_Particulier_18ddc53692.pdf",
            "layout",
            SIX_NEW,
        ),
        (
            energiebe,
            "energiebe_fixed",
            REGION_FLANDERS,
            "VAST_Energie_be_RES_GAS_pdf_276e3f8ac3.pdf",
            "layout",
            YEAR_NEW,
        ),
        (
            elegant,
            "elegant_flex",
            REGION_FLANDERS,
            "1788722319-flexgas_residential-0926.pdf",
            "layout",
            SIX_CONTRACT,
        ),
        (
            elegant,
            "elegant_zeker_vast",
            REGION_FLANDERS,
            "1788722331-zekervastgas_residential-0926.pdf",
            "layout",
            YEAR_CHANGE,
        ),
        (
            frank,
            "frank_variable_plus",
            REGION_FLANDERS,
            _FRANK.format("Plus November"),
            "layout",
            SIX_NEW,
        ),
        (frank, "frank_variable", REGION_FLANDERS, _FRANK.format("Oktober"), "layout", None),
        (bolt, "bolt_fix", REGION_FLANDERS, "fix_res_ng_fr_202609.pdf", "layout", YEAR_NEW),
        # An older template, read by a function of its own.
        (bolt, "bolt_fix", REGION_FLANDERS, "fix_res_ng_fr_202506.pdf", "layout", YEAR_NEW),
        (bolt, "bolt_variable", REGION_FLANDERS, "bolt_res_ng_fr_14.pdf", "layout", None),
    ],
)
def test_what_a_card_sets_for_leaving_early(
    module: Any,
    contract: str,
    region: str,
    card: str,
    reader: str,
    expected: MinimumFee | None,
) -> None:
    text = fixture_text(module.__name__.rpartition(".")[2], card, reader)
    assert module.parse_snapshot(contract, region, text).minimum_fee == expected


@pytest.mark.parametrize(
    ("module", "contract", "card", "expected"),
    [
        (belvus, "belvus_flex_online", "Tariefkaart_FlexOnline_GAS_2026-10.pdf", SIX_NEW),
        # Counted from the contract since November 2026.
        (belvus, "belvus_flex_online", "Tariefkaart_FlexOnline_GAS_2026-11.pdf", SIX_CONTRACT),
        (
            dots,
            "dots_connect_digital",
            "Tariefkaart NG Dots Connect - Digital 11_2026.pdf",
            SIX_CONTRACT,
        ),
        # Eneco's cards name no term: a year on the fixed ones, half of one
        # on the variable ones, as its site says.
        (eneco, "eneco_aardgas_vast", "BC_032_012609_NL_ENECO_GAS_FIX.pdf", YEAR_NEW),
        (eneco, "eneco_aardgas_flex", "BC_032_012609_NL_ENECO_GAS_FLEX.pdf", SIX_NEW),
    ],
)
def test_what_a_flemish_card_sets_for_leaving_early(
    module: Any, contract: str, card: str, expected: MinimumFee
) -> None:
    text = fixture_text(module.__name__.rpartition(".")[2], card)
    assert module.parse_snapshot(contract, REGION_FLANDERS, text, "url").minimum_fee == expected


def test_octaplus_s_older_template_sets_it_too() -> None:
    text = fixture_text("octaplus", "2026-03 G OCTA+FIXEDD RE VL FR.pdf", "rows")
    assert minimum_fee(text) == EACH_YEAR


def test_a_card_that_says_nothing_of_leaving_sets_nothing() -> None:
    assert minimum_fee("Redevance fixe (€/an) 50, facturée au prorata des jours.") is None
    assert minimum_fee("") is None


def _card(minimum: MinimumFee | None = SIX_NEW, waived: int = 0) -> SupplierSnapshot:
    text = fixture_text("engie", "G_FLOW_R_GREY_C_I_24_W_F_202609.pdf")
    card = engie.parse_snapshot("engie_flow", REGION_WALLONIA, text)
    return replace(card, minimum_fee=minimum, fee_waived_months=waived)


def test_the_store_keeps_what_a_card_sets() -> None:
    blob = json.loads(json.dumps(snapshot_to_json(_card(EACH_YEAR))))
    assert snapshot_from_json(blob).minimum_fee == EACH_YEAR
    # An older release's card, and one that sets nothing.
    assert "minimum_fee" not in snapshot_to_json(_card(None))
    assert snapshot_from_json(snapshot_to_json(_card(None))).minimum_fee is None


@pytest.mark.parametrize("bad", [{}, {"months": 0}, {"months": 13}, {"months": True}, [], "6", 6])
def test_a_stored_minimum_that_makes_no_sense_is_refused(bad: Any) -> None:
    with pytest.raises(SnapshotDecodeError):
        snapshot_from_json({**snapshot_to_json(_card()), "minimum_fee": bad})


def test_learning_a_card_s_minimum_does_not_redraw_the_history() -> None:
    """It prices no day a contract runs, so the price history written off the
    card before it was read still stands."""
    assert _card_digest(_card(SIX_NEW)) == _card_digest(_card(None))


ENTRY: dict[str, Any] = {
    CONF_SUPPLIER: "engie",
    CONF_CONTRACT: "engie_flow",
    CONF_REGION: REGION_WALLONIA,
    CONF_DSO: DSO_ORES,
    CONF_CALIBER: "q10",
    CONF_CONTRACT_START_DATE: "2026-03-01",
}


def _left(
    began: str,
    switched: str,
    minimum: MinimumFee | None = SIX_NEW,
    *,
    to: str = "bolt",
    product: str = "bolt_fix",
    renewed: bool = False,
    waived: tuple[date, date] | None = None,
    **extra: Any,
) -> float:
    """The share owed by a contract begun on ``began`` and left for ``to``'s
    ``product`` on ``switched``."""
    entry = {**ENTRY, CONF_CONTRACT_START_DATE: began, **extra}
    data = record_switch(entry, date.fromisoformat(switched), renewed=renewed)
    data |= {CONF_SUPPLIER: to, CONF_CONTRACT: product}
    return owed_fee_share(data, previous_contracts(data)[-1], _card(minimum), waived)


def test_the_rest_of_the_term_is_owed() -> None:
    # 1 March to 31 May is 92 days of the six months.
    assert _left("2026-03-01", "2026-06-01") == pytest.approx(0.5 - 92 / 365)
    assert _left("2026-03-01", "2026-06-01", YEAR_NEW) == pytest.approx(1 - 92 / 365)
    # The days before New Year count, each by its own year's length.
    assert _left("2027-12-01", "2028-02-01", SIX_NEW, tariff_card_date="2026-12-01") == (
        pytest.approx(0.5 - 31 / 365 - 31 / 366)
    )


@pytest.mark.parametrize(
    ("began", "over"),
    [
        ("2026-01-01", "2026-07-01"),
        ("2025-08-31", "2026-03-01"),
        ("2025-08-29", "2026-03-01"),
        ("2025-08-28", "2026-02-28"),
        ("2025-10-31", "2026-05-01"),
    ],
)
def test_nothing_is_owed_once_the_term_is_over(began: str, over: str) -> None:
    before = date.fromisoformat(over) - timedelta(days=1)
    assert _left(began, over) == 0.0
    # 183 days or more already come to half a year's fee.
    assert 0.0 <= _left(began, before.isoformat()) < 0.02


def test_the_share_falls_day_by_day_and_is_never_negative() -> None:
    """Over every start day of two years, one of them a leap year."""
    for minimum in (SIX_CONTRACT, YEAR_CHANGE, EACH_YEAR):
        for offset in range(0, 730, 13):
            began = date(2023, 9, 1) + timedelta(days=offset)
            shares = [
                _left(began.isoformat(), (began + timedelta(days=n)).isoformat(), minimum)
                for n in (1, 30, 90, 180, 200, 300, 364)
            ]
            assert shares == sorted(shares, reverse=True)
            assert shares[-1] >= 0.0 and shares[0] < minimum.months / 12


def test_a_fee_per_year_begun_is_owed_again_every_anniversary() -> None:
    # The second year began on 1 March 2026.
    assert _left("2025-03-01", "2026-03-11", EACH_YEAR) == pytest.approx(1 - 10 / 365)
    assert _left("2023-03-01", "2026-03-01", EACH_YEAR) == 0.0
    # Begun on 29 February, a year ends on 28 February.
    assert _left("2024-02-29", "2026-03-01", EACH_YEAR) == 0.0
    assert _left("2024-02-29", "2026-02-28", EACH_YEAR) == pytest.approx(1 / 365, abs=1e-9)
    assert _left("2024-02-29", "2026-03-02", EACH_YEAR) == pytest.approx(1 - 1 / 365)


def test_a_renewal_owes_a_year_begun_alone() -> None:
    assert _left("2026-03-01", "2026-06-01", renewed=True) == 0.0
    assert _left("2026-03-01", "2026-06-01", SIX_CONTRACT, renewed=True) == 0.0
    assert _left("2026-03-01", "2026-06-01", EACH_YEAR, renewed=True) == pytest.approx(1 - 92 / 365)


def test_another_product_of_the_supplier_owes_what_its_card_says() -> None:
    def moved(minimum: MinimumFee) -> float:
        return _left("2026-03-01", "2026-06-01", minimum, to="engie", product="engie_easy_fixed")

    assert moved(SIX_NEW) == moved(SIX_CONTRACT) == 0.0
    assert moved(YEAR_CHANGE) == moved(EACH_YEAR) == pytest.approx(1 - 92 / 365)
    # The same product renewed is no early leaving.
    assert _left("2025-03-01", "2026-03-02", EACH_YEAR, to="engie", product="engie_flow") == 0.0


def test_the_social_tariff_and_the_law_of_2027_end_it() -> None:
    assert _left("2026-03-01", "2026-06-01", to="social", product="social") == 0.0
    assert _left("2027-01-01", "2027-03-01") == 0.0
    # Signed in December for a supply from January: still the older rule.
    assert _left("2027-01-01", "2027-03-01", tariff_card_date="2026-12-31") > 0.3
    assert _left("2026-12-01", "2027-03-01", tariff_card_date="2027-01-01") == 0.0


def test_a_contract_without_a_start_date_or_a_minimum_owes_nothing() -> None:
    assert _left("2026-03-01", "2026-06-01", None) == 0.0
    data = record_switch(
        {**ENTRY, CONF_CONTRACT_START_DATE: "", CONF_TARIFF_CARD_DATE: "2026-02-20"},
        date(2026, 6, 1),
    )
    [period] = previous_contracts(data)
    assert owed_fee_share(data, period, _card(), None) == 0.0
    assert owed_fee_share(data, period, None, None) == 0.0


def test_the_months_a_card_waives_are_not_owed() -> None:
    year = (date(2026, 3, 1), date(2027, 3, 1))
    assert _left("2026-03-01", "2026-06-01", waived=year) == 0.0
    april = (date(2026, 3, 1), date(2026, 4, 1))
    assert _left("2026-03-01", "2026-03-11", waived=april) == pytest.approx(0.5 - 31 / 365)


def test_a_customer_s_term_runs_from_the_first_contract_with_the_supplier() -> None:
    """Easy from 1 January, Flow from 1 April, left on 1 June: five months a
    customer of Engie's, two on the contract."""
    first = {**ENTRY, CONF_CONTRACT: "engie_easy", CONF_CONTRACT_START_DATE: "2026-01-01"}

    def share(minimum: MinimumFee, renewed: bool = False) -> float:
        data = record_switch(first, date(2026, 4, 1), renewed=renewed)
        data[CONF_CONTRACT] = "engie_flow"
        data = record_switch(data, date(2026, 6, 1))
        data |= {CONF_SUPPLIER: "bolt", CONF_CONTRACT: "bolt_fix"}
        return owed_fee_share(data, previous_contracts(data)[-1], _card(minimum), None)

    assert share(SIX_NEW) == pytest.approx(0.5 - 151 / 365)
    assert share(SIX_CONTRACT) == pytest.approx(0.5 - 61 / 365)
    # The first was a renewal: a customer since a day nobody recorded.
    assert share(SIX_NEW, renewed=True) == 0.0
    assert share(SIX_CONTRACT, renewed=True) == pytest.approx(0.5 - 61 / 365)


def test_a_term_runs_on_through_a_change_on_1_january() -> None:
    """Signed with the same supplier in December and supplied from
    1 January, left on 1 April: a customer since June has most of a year
    behind it, and one of two years owes nothing."""

    def share(since: str, minimum: MinimumFee) -> float:
        data = record_switch({**ENTRY, CONF_CONTRACT_START_DATE: since}, date(2027, 1, 1))
        data |= {CONF_CONTRACT: "engie_easy_fixed", CONF_TARIFF_CARD_DATE: "2026-12-10"}
        data = record_switch(data, date(2027, 4, 1))
        data |= {CONF_SUPPLIER: "bolt", CONF_CONTRACT: "bolt_fix"}
        return owed_fee_share(data, previous_contracts(data)[-1], _card(minimum), None)

    assert share("2024-06-01", YEAR_NEW) == share("2024-06-01", SIX_NEW) == 0.0
    assert share("2026-06-01", YEAR_NEW) == pytest.approx(1 - 304 / 365)
    assert share("2026-06-01", SIX_NEW) == 0.0


def test_a_new_elegant_contract_owes_its_own_year() -> None:
    """Its card charges the first for signing the second, so the second
    counts from its own start, the same product or not."""
    first = {**ENTRY, CONF_CONTRACT_START_DATE: "2026-01-01"}
    data = record_switch(record_switch(first, date(2026, 4, 1)), date(2026, 6, 1))
    data |= {CONF_SUPPLIER: "bolt", CONF_CONTRACT: "bolt_fix"}
    shares = [
        [owed_fee_share(data, period, _card(minimum), None) for period in previous_contracts(data)]
        for minimum in (YEAR_CHANGE, SIX_CONTRACT)
    ]
    assert shares[0] == pytest.approx([1 - 90 / 365, 1 - 61 / 365])
    # Elsewhere the term runs on through it.
    assert shares[1] == pytest.approx([0.0, 0.5 - 151 / 365])
    assert _left("2026-03-01", "2026-06-01", YEAR_CHANGE, renewed=True) == 0.0
    # Renewed once its year was over, which only the household can tell from
    # signing again, so the form asks it.
    data = record_switch(ENTRY | {CONF_CONTRACT_START_DATE: "2025-03-01"}, date(2026, 3, 1))
    assert not came_from_another_supplier(data)
    data = record_switch(data, date(2026, 6, 1), renewed=True)
    data |= {CONF_SUPPLIER: "bolt", CONF_CONTRACT: "bolt_fix"}
    assert owed_fee_share(data, previous_contracts(data)[-1], _card(YEAR_CHANGE), None) == 0.0


@pytest.mark.parametrize(
    ("minimum", "named", "owes"),
    [
        (YEAR_NEW, "engie", False),
        (YEAR_NEW, "bolt", True),
        (YEAR_NEW, None, True),
        # A card that charges whoever changes within the supplier too.
        (YEAR_CHANGE, "engie", True),
    ],
)
def test_a_contract_left_for_a_typed_card_of_the_same_supplier(
    minimum: MinimumFee, named: str | None, owes: bool
) -> None:
    data = record_switch(ENTRY, date(2026, 6, 1))
    data |= {CONF_SUPPLIER: SUPPLIER_CUSTOM, CONF_CONTRACT: "custom_fixed"}
    data |= {} if named is None else {CONF_CUSTOM_SUPPLIER: named}
    assert came_from_another_supplier(data) is (named != "engie")
    share = owed_fee_share(data, previous_contracts(data)[-1], _card(minimum), None)
    assert share == pytest.approx(1 - 92 / 365 if owes else 0.0)


@pytest.mark.parametrize(
    ("named", "owes", "asked"),
    [("engie", False, True), ("bolt", True, False), (None, True, True)],
)
def test_who_comes_from_a_typed_card_of_the_supplier_is_no_new_customer(
    named: str | None, owes: bool, asked: bool
) -> None:
    typed = {**ENTRY, CONF_SUPPLIER: SUPPLIER_CUSTOM, CONF_CONTRACT: "custom_fixed"}
    typed |= {CONF_CONTRACT_START_DATE: "2024-01-01"}
    typed |= {} if named is None else {CONF_CUSTOM_SUPPLIER: named}
    data = record_switch(typed, date(2026, 3, 1))
    # The name was the typed card's: it goes with it, and comes back with it.
    assert CONF_CUSTOM_SUPPLIER not in data
    assert remove_last_switch(data).get(CONF_CUSTOM_SUPPLIER) == named
    data |= {CONF_SUPPLIER: "engie", CONF_CONTRACT: "engie_flow"}
    assert came_from_another_supplier(data) is not asked
    data = record_switch(data, date(2026, 6, 1))
    data |= {CONF_SUPPLIER: "bolt", CONF_CONTRACT: "bolt_fix"}
    period = previous_contracts(data)[-1]
    share = owed_fee_share(data, period, _card(YEAR_NEW), None)
    assert share == pytest.approx(1 - 92 / 365 if owes else 0.0)
    # The product is another one, so a term of its own starts with it.
    share = owed_fee_share(data, period, _card(SIX_CONTRACT), None)
    assert share == pytest.approx(0.5 - 92 / 365)


def test_naming_a_typed_card_s_supplier_draws_the_cost_history_again() -> None:
    """It can take the rest of a fee off the contract left for it."""
    data = {**ENTRY, CONF_SUPPLIER: SUPPLIER_CUSTOM}
    named = {**data, CONF_CUSTOM_SUPPLIER: "engie"}
    stamps = {
        _StoreMixin._settings_digest(cast(Any, SimpleNamespace(_data=d))) for d in (data, named)
    }
    assert len(stamps) == 2


async def _bill(data: dict[str, Any], card: SupplierSnapshot) -> tuple[RunningCosts, list[Any]]:
    """The contract ``data`` left, billed at the end of September, and what
    the cost history's stamp says it was priced from."""
    stub = replace(
        engie.EXTRACTOR,
        fetch=AsyncMock(return_value=card),
        fetch_for_month=AsyncMock(return_value=card),
        fetch_index=None,
    )
    kwh_days = {date(2026, 1, 1) + timedelta(days=day): 10.0 for day in range(273)}
    today = date(2026, 9, 30)
    billing = PeriodBilling(MonthCardCache())
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        [cost], missing = await billing.bill(
            AsyncMock(), data, today, kwh_days, 5_000.0, use_archive=False
        )
        priced_from = billing.priced_from(data, today)
    assert missing == []
    return cost, priced_from


@pytest.mark.freeze_time("2026-09-30 12:00:00+02:00")
async def test_the_last_bill_of_a_contract_left_early_carries_the_rest_of_its_fee() -> None:
    data = record_switch(ENTRY, date(2026, 6, 16))
    data |= {CONF_SUPPLIER: "bolt", CONF_CONTRACT: "bolt_fix"}
    by_day, before = await _bill(data, _card(None))
    owed, after = await _bill(data, _card(SIX_NEW))
    # So the cost history is drawn again once the cards are read again.
    assert before != after
    fee = _card().energy.yearly_fixed_fee
    assert fee > 0
    rest = fee * (0.5 - 107 / 365)
    assert owed.current_year_cost - by_day.current_year_cost == pytest.approx(rest)
    assert [bill.fee_owed for bill in owed.months[:-1]] == [0.0] * (len(owed.months) - 1)
    last = owed.months[-1]
    assert (last.month, last.fee_owed) == ("2026-06", pytest.approx(rest))
    assert last.fixed_cost == pytest.approx(by_day.months[-1].fixed_cost + rest)

    # The cost history puts it on the last day alone, and ends on the bill.
    def local(day: date) -> datetime:
        return dt_util.as_utc(dt_util.start_of_local_day(day))

    start = date(2026, 1, 1)
    hours = [local(start + timedelta(days=n)) for n in range((date(2026, 6, 16) - start).days)]
    rows = cost_rows(owed.months, dict.fromkeys(hours, 10.0), hours)
    plain = cost_rows(by_day.months, dict.fromkeys(hours, 10.0), hours)
    assert rows is not None and plain is not None
    assert [total for _hour, total in rows[:-1]] == pytest.approx([t for _hour, t in plain[:-1]])
    assert rows[-1][1] - plain[-1][1] == pytest.approx(rest)
    assert rows[-1][1] == pytest.approx(owed.current_year_cost)


def test_removing_the_change_forgets_the_renewal() -> None:
    data = record_switch(ENTRY, date(2026, 6, 1), renewed=True)
    assert previous_contracts(data)[0]["renewed"] is True
    assert remove_last_switch(data) == ENTRY
