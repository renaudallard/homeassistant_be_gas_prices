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

"""Belvus gas card extractor, against the 2026 cards in both layouts."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from freezegun import freeze_time

from custom_components.be_gas_prices import contract_periods, fluvius, network_sheet, providers
from custom_components.be_gas_prices.compare import IndexCache, quote_contract
from custom_components.be_gas_prices.const import (
    CONF_CONTRACT,
    CONF_DSO,
    CONF_REGION,
    CONF_SUPPLIER,
    DSO_FLUVIUS_HALLE_VILVOORDE,
    DSO_FLUVIUS_LIMBURG,
    FLUVIUS_KEYS,
    REGION_FLANDERS,
    REGION_WALLONIA,
    TIER_T1,
    TIER_T2,
)
from custom_components.be_gas_prices.contract_periods import PeriodBilling, record_switch
from custom_components.be_gas_prices.month_cards import MonthCard, MonthCardCache
from custom_components.be_gas_prices.providers import belvus
from custom_components.be_gas_prices.providers._energy_together import parse_card
from custom_components.be_gas_prices.providers._pdf import is_transient_fetch_error
from custom_components.be_gas_prices.providers._rates import IndexedRates
from custom_components.be_gas_prices.providers._resolve import resolve_for_delivery
from custom_components.be_gas_prices.providers.base import (
    ExtractorError,
    SheetNetwork,
    SupplierSnapshot,
)
from custom_components.be_gas_prices.running_costs import Household
from tests import fixture_page, fixture_text

VAT = 1.06
SEPTEMBER = "Tariefkaart_FlexOnline_GAS_2026-09.pdf"
OCTOBER = "Tariefkaart_FlexOnline_GAS_2026-10.pdf"
NOVEMBER = "Tariefkaart_FlexOnline_GAS_2026-11.pdf"
AUGUST = "Tariefkaart_FlexOnline_GAS_2026-08.pdf"
JANUARY = "Tariefkaart_FlexOnline_GAS_2026-01.pdf"


def _card(name: str) -> str:
    return fixture_text("belvus", name)


def _parse(name: str, contract: str = "belvus_flex_online") -> SupplierSnapshot:
    return belvus.parse_snapshot(contract, REGION_FLANDERS, _card(name), "url")


@pytest.mark.parametrize(
    ("name", "contract", "price", "fee", "factor", "base", "index"),
    [
        # "6,84 * / 6,77 **", "(TTF_RLP × 1,04) + € 3,5/MWh", "€ 50/jaar".
        (SEPTEMBER, "belvus_flex_online", 6.77, 50.0, 1.04, 3.5, 61.729),
        (
            "Tariefkaart_SmartPlus_GAS_2026-09.pdf",
            "belvus_smart_plus",
            8.19,
            130.0,
            1.1,
            13.98,
            61.729,
        ),
        # The August layout is the Energy Together template: "**€c 5,87/kWh".
        (AUGUST, "belvus_flex_online", 5.87, 50.0, 1.04, 3.5, 53.075),
        # "9,63 * / 9,51 **", the formula at October's 88,059.
        (NOVEMBER, "belvus_flex_online", 9.51, 50.0, 1.04, 3.5, 88.059),
    ],
)
def test_energy_leg_in_both_layouts(
    name: str, contract: str, price: float, fee: float, factor: float, base: float, index: float
) -> None:
    energy = _parse(name, contract).energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "TTF_RLP"
    assert not energy.settled
    assert energy.price == pytest.approx(price / 100.0 * VAT)
    assert energy.yearly_fixed_fee == pytest.approx(fee)
    assert energy.factor == pytest.approx(factor / 1000.0 * VAT)
    assert energy.base == pytest.approx(base / 1000.0 * VAT)
    # The "**" figure is the formula at the footnote's value, to 0,01 c.
    assert energy.at(index) == pytest.approx(energy.price, abs=0.00005 * VAT)


def test_card_month() -> None:
    september = _parse(SEPTEMBER)
    assert september.publication_label == "2026-09"
    assert september.valid_until == date(2026, 9, 30)
    assert _parse(AUGUST).valid_until == date(2026, 8, 31)


def test_both_layouts_map_the_misassigned_labels_alike() -> None:
    """September prints "Fluvius Midden-Vlaanderen 2,24 14,59 0,98 77,46",
    August wraps "FLUVIUS MIDDEN-" above "VLAANDEREN 2,24 14,59 0,98 77,46":
    both are Limburg's figures, and the row labelled Limburg is
    Halle-Vilvoorde's."""
    september = _parse(SEPTEMBER)
    august = _parse(AUGUST)
    assert set(september.dsos) == FLUVIUS_KEYS
    assert september.dsos == august.dsos
    limburg = september.dsos[DSO_FLUVIUS_LIMBURG]
    assert limburg.tiers[TIER_T1].proportional == pytest.approx(0.0224)
    assert limburg.tiers[TIER_T1].fixed_per_year == pytest.approx(14.59)
    assert limburg.tiers[TIER_T2].proportional == pytest.approx(0.0098)
    assert limburg.tiers[TIER_T2].fixed_per_year == pytest.approx(77.46)
    hv = september.dsos[DSO_FLUVIUS_HALLE_VILVOORDE]
    assert hv.tiers[TIER_T1].fixed_per_year == pytest.approx(17.59)
    assert hv.tiers[TIER_T2].fixed_per_year == pytest.approx(93.38)
    # "€ 18,92/jaar" and "€ c 0,165/kW jaar", for every area.
    for overlay in september.dsos.values():
        assert overlay.metering_per_year == pytest.approx(18.92)
        assert overlay.transport == pytest.approx(0.00165)


def test_the_november_transport_unit_is_read() -> None:
    """The November 2026 cards print transport as "€ c 0,165/kWh" where the
    cards before printed "€ c 0,165/kW jaar", the same figure, and were
    refused for want of the old unit."""
    november = _parse(NOVEMBER)
    assert november.publication_label == "2026-11"
    assert set(november.dsos) == FLUVIUS_KEYS
    for overlay in november.dsos.values():
        assert overlay.metering_per_year == pytest.approx(18.92)
        assert overlay.transport == pytest.approx(0.00165)
    assert november.dsos == _parse(OCTOBER).dsos


def test_levies_are_read_as_printed() -> None:
    for name in (SEPTEMBER, AUGUST):
        taxes = _parse(name).taxes
        assert taxes.excise_bands == (
            (12000.0, pytest.approx(0.008724)),
            (None, pytest.approx(0.009457)),
        )
        assert taxes.energy_contribution == pytest.approx(0.001057)
        assert taxes.vat_rate == 0.0
        assert taxes.card_vat_rate is None


APRIL = "Tariefkaart_FlexOnline_GAS_2026-04.pdf"
APRIL_SMART = "Tariefkaart_SmartPlus_GAS_2026-04.pdf"


@pytest.mark.parametrize(
    ("name", "month", "price"),
    [
        # "(TTF_RLP x 1,04) + €3,50/MWh" at December 2025's 27,652: 3,23.
        (JANUARY, "2026-01", 3.23),
        # The April card's table is mangled; at March's 51,264: 5,68.
        (APRIL, "2026-04", 5.68),
    ],
)
def test_a_card_whose_table_is_not_read_gives_its_energy_leg(
    name: str, month: str, price: float
) -> None:
    """The January to March 2026 cards print 2025's table, with "FLUVIUS
    LIMBURG 2,09 13,32 70,72 70,72" and databeheer 18,56, and April's is
    mangled. They were refused, and a contract signed in those months was
    billed another month's formula. They give the formula, its last price
    and the fee, which is what a contract signed on them is billed; the
    network of the month comes from another card."""
    snap = _parse(name)
    assert snap.publication_label == month
    assert snap.dsos == {}
    assert snap.taxes.excise_bands == ()
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.factor == pytest.approx(1.04 / 1000 * VAT)
    assert energy.base == pytest.approx(3.5 / 1000 * VAT)
    assert energy.price == pytest.approx(price / 100 * VAT)
    assert energy.yearly_fixed_fee == pytest.approx(50.0)
    # The shared reader still refuses the table itself.
    with pytest.raises(ExtractorError, match=r"not degressive|order this reader maps"):
        parse_card(
            _card(name),
            supplier="belvus",
            label="Belvus",
            contract="belvus_flex_online",
            product="FlexOnline",
            source_url="url",
        )


def test_the_april_smart_plus_card_names_no_product_and_is_refused() -> None:
    """Its text names neither the product nor the month, only "Tariefkaart
    Particulier Gas 1", so nothing holds it to the card asked for."""
    with pytest.raises(ExtractorError, match="card month not found"):
        _parse(APRIL_SMART, "belvus_smart_plus")


def _january_2027() -> SupplierSnapshot:
    """November's card as the January 2027 one reprinting its table."""
    text = _card(NOVEMBER).replace("November 2026", "Januari 2027")
    return belvus.parse_snapshot("belvus_flex_online", REGION_FLANDERS, text, "url")


def test_a_card_early_in_the_year_is_billed_on_the_year_s_own_sheet() -> None:
    """Belvus reprinted 2025's table until April 2026, in a layout that
    showed it. Reprinted in today's it reads like any other, and January
    2027 was billed on 2026's network."""
    dso = "fluvius_antwerpen"
    card, day = _january_2027(), date(2027, 1, 1)
    assert card.publication_label == "2027-01"
    assert card.network_from_sheet
    assert not _parse(NOVEMBER).network_from_sheet
    assert not _parse(JANUARY).network_from_sheet
    # Until the sheet of its own year is read the card stands as printed: it
    # may be right, and the year before's sheet is not.
    terms = SheetNetwork(
        t1_fixed=20.0,
        t1_proportional=0.03,
        t2_fixed=100.0,
        t2_proportional=0.01,
        metering_per_year=19.0,
    )
    fluvius._area[(2026, dso)] = terms
    printed = card.dsos[dso]
    assert resolve_for_delivery(card, day).dsos[dso].tiers == printed.tiers
    fluvius._area[(2027, dso)] = terms
    billed = resolve_for_delivery(card, day).dsos[dso]
    assert billed.tiers[TIER_T1].fixed_per_year == pytest.approx(20.0 * VAT)
    assert billed.tiers[TIER_T2].proportional == pytest.approx(0.01 * VAT)
    assert billed.metering_per_year == pytest.approx(19.0 * VAT)
    assert billed.transport == printed.transport


async def test_an_earlier_contract_is_billed_on_the_sheet_from_the_first_tick() -> None:
    """Left on 10 January, with nothing held after a restart: the card is
    read while the bill is made, and the sheet it is billed on with it. The
    first tick billed the table as printed."""
    dso = "fluvius_antwerpen"
    data = record_switch(
        {
            CONF_SUPPLIER: "belvus",
            CONF_CONTRACT: "belvus_flex_online",
            CONF_REGION: REGION_FLANDERS,
            CONF_DSO: dso,
        },
        date(2027, 1, 10),
    )
    stub = replace(
        belvus.EXTRACTOR, fetch=AsyncMock(return_value=_january_2027()), fetch_index=None
    )
    terms = SheetNetwork(
        t1_fixed=20.0,
        t1_proportional=0.03,
        t2_fixed=100.0,
        t2_proportional=0.01,
        metering_per_year=19.0,
    )

    async def read(_session: object, card: SupplierSnapshot, asked: str, year: int) -> None:
        assert (card.publication_label, asked, year) == ("2027-01", dso, 2027)
        fluvius._area[(year, asked)] = terms

    billing = PeriodBilling(MonthCardCache())
    gas = {date(2027, 1, 1) + timedelta(days=day): 100.0 for day in range(20)}
    networks = []
    with (
        patch.dict(providers.EXTRACTORS, {"belvus": stub}),
        patch.object(contract_periods, "ensure_network_sheet", AsyncMock(side_effect=read)),
    ):
        for _tick in range(2):
            [cost], missing = await billing.bill(
                AsyncMock(), data, date(2027, 1, 20), gas, 17_000.0, use_archive=False
            )
            assert missing == []
            networks.append(cost.months[0].breakdown.network)
    printed = _january_2027()
    assert networks == [pytest.approx(0.01 * VAT + printed.dsos[dso].transport)] * 2


async def test_the_sheet_a_january_card_is_billed_on_is_read_all_year() -> None:
    """An entry in June has a June card in hand and January's to bill. The
    comparison only reads the sheet for a card billed on it."""
    january = _january_2027()
    assert network_sheet.reads_network_sheet(_parse(NOVEMBER), 2027)
    assert not network_sheet.takes_network_sheet(_parse(NOVEMBER), 2027)
    # An earlier contract of the year, left on 1 March.
    cards = MonthCardCache()
    key = cards._key("belvus", "belvus_flex_online", REGION_FLANDERS, "2027-02")
    cards._rows[key] = MonthCard(january, "supplier", datetime(2027, 3, 1, tzinfo=UTC))
    left = {
        CONF_SUPPLIER: "belvus",
        CONF_CONTRACT: "belvus_flex_online",
        CONF_REGION: REGION_FLANDERS,
        CONF_DSO: "fluvius_antwerpen",
    }
    data = record_switch(left, date(2027, 3, 1))
    held = [(january, "fluvius_antwerpen")]
    assert PeriodBilling(cards).sheet_cards(data, date(2027, 6, 1)) == held
    # Left on 10 March, which has no card there until it is over.
    data = record_switch(left, date(2027, 3, 10))
    assert PeriodBilling(cards).sheet_cards(data, date(2027, 3, 20)) == held
    # Left in January: today's card is all there is.
    data = record_switch(left, date(2027, 1, 10))
    billing = PeriodBilling(MonthCardCache())
    assert billing.sheet_cards(data, date(2027, 1, 20)) == []
    contract = ("belvus", "belvus_flex_online", REGION_FLANDERS)
    billing._cards[contract] = (date(2027, 1, 20), january)
    assert billing.sheet_cards(data, date(2027, 1, 20)) == held
    household = Household(dso="fluvius_antwerpen", caliber="q10", annual_kwh=17_000.0)
    asked: Any = network_sheet.ensure_network_sheet
    for card, reads in ((_parse(NOVEMBER), 0), (january, 1)):
        quote = await quote_contract(
            AsyncMock(),
            replace(belvus.EXTRACTOR, fetch_index=None),
            "belvus_flex_online",
            REGION_FLANDERS,
            household,
            "2027-01",
            IndexCache(),
            use_archive=False,
            card=card,
        )
        assert quote.annual_cost is not None
        assert asked.await_count == reads


def test_card_of_another_product_is_refused() -> None:
    with pytest.raises(ExtractorError):
        _parse(SEPTEMBER, "belvus_smart_plus")


def test_only_flanders() -> None:
    with pytest.raises(ExtractorError):
        belvus.parse_snapshot("belvus_flex_online", REGION_WALLONIA, _card(SEPTEMBER), "url")


def test_index_value_is_the_month_before_the_card() -> None:
    assert belvus.index_value(_card(SEPTEMBER)) == ("2026-08", pytest.approx(61.729))
    assert belvus.index_value(_card(AUGUST)) == ("2026-07", pytest.approx(53.075))
    # "laatst gekende waarde van Belpex TTF-DAM 12/2025: €27,652/MWh"; the
    # card's table is not read, its footnote is still the card's own.
    assert belvus.index_value(_card(JANUARY)) == ("2025-12", pytest.approx(27.652))
    # From October 2026: "laatst gekende waarde van TTF RLP-M 9/2026: €75,35/MWh".
    assert belvus.index_value(_card(OCTOBER)) == ("2026-09", pytest.approx(75.35))


def test_index_value_naming_another_month_is_dropped() -> None:
    text = _card(SEPTEMBER).replace("TTF-DAM 8/2026", "TTF-DAM 8/2036")
    assert belvus.index_value(text) is None


def test_listing_gives_every_month_newest_first() -> None:
    page = fixture_page("belvus", "historische-tariefkaarten.html")
    flex = belvus._CONTRACTS_BY_ID["belvus_flex_online"]
    months = belvus.listed_months(page, flex)
    assert months[0] == date(2026, 9, 1)
    assert months[-1] == date(2026, 1, 1)
    assert len(months) == 9
    smart = belvus._CONTRACTS_BY_ID["belvus_smart_plus"]
    assert belvus.listed_months(page, smart)[0] == date(2026, 9, 1)


def test_a_folder_that_is_no_month_is_skipped() -> None:
    flex = belvus._CONTRACTS_BY_ID["belvus_flex_online"]
    page = "".join(
        f'<a href="/public/tariefkaarten/{month}/Tariefkaart_FlexOnline_GAS.pdf">'
        for month in ("2026-13", "2026-00", "0000-09", "2026-09")
    )
    assert belvus.listed_months(page, flex) == [date(2026, 9, 1)]


async def test_fetch_reads_the_newest_listed_card() -> None:
    with (
        patch.object(
            belvus,
            "fetch_text",
            AsyncMock(return_value=fixture_page("belvus", "historische-tariefkaarten.html")),
        ),
        patch.object(belvus, "fetch_pdf_text", AsyncMock(return_value=_card(SEPTEMBER))) as card,
    ):
        snap = await belvus.fetch(AsyncMock(), "belvus_flex_online", REGION_FLANDERS)
    url = "https://www.belvus.be/public/tariefkaarten/2026-09/Tariefkaart_FlexOnline_GAS.pdf"
    assert card.call_args.args[1] == url
    assert snap.source_url == url
    assert snap.supplier == "belvus"


async def test_fetch_for_month_builds_the_folder_url() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(belvus, "fetch_pdf_text", AsyncMock(return_value=_card(AUGUST))) as card,
    ):
        snap = await belvus.fetch_for_month(
            AsyncMock(), "belvus_flex_online", REGION_FLANDERS, date(2026, 8, 1)
        )
    assert snap is not None
    assert snap.valid_until == date(2026, 8, 31)
    assert card.call_args.args[1] == (
        "https://www.belvus.be/public/tariefkaarten/2026-08/Tariefkaart_FlexOnline_GAS.pdf"
    )


async def test_fetch_for_month_refuses_a_card_for_another_month() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(belvus, "fetch_pdf_text", AsyncMock(return_value=_card(SEPTEMBER))),
    ):
        assert (
            await belvus.fetch_for_month(
                AsyncMock(), "belvus_flex_online", REGION_FLANDERS, date(2026, 8, 1)
            )
            is None
        )


async def test_fetch_for_month_missing_folder_is_none() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(
            belvus, "fetch_pdf_text", AsyncMock(side_effect=ExtractorError("HTTP 404 fetching x"))
        ),
    ):
        assert (
            await belvus.fetch_for_month(
                AsyncMock(), "belvus_smart_plus", REGION_FLANDERS, date(2025, 12, 1)
            )
            is None
        )


async def test_fetch_for_month_raises_on_a_transient_failure() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(
            belvus, "fetch_pdf_text", AsyncMock(side_effect=ExtractorError("HTTP 503 fetching x"))
        ),
        pytest.raises(ExtractorError),
    ):
        await belvus.fetch_for_month(
            AsyncMock(), "belvus_flex_online", REGION_FLANDERS, date(2026, 8, 1)
        )


async def test_fetch_for_month_does_not_ask_for_the_future() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(belvus, "fetch_pdf_text", AsyncMock()) as card,
    ):
        snap = await belvus.fetch_for_month(
            AsyncMock(), "belvus_flex_online", REGION_FLANDERS, date(2026, 10, 1)
        )
    assert snap is None
    card.assert_not_called()


async def test_fetch_for_month_counts_months_in_brussels_time() -> None:
    """22:30 UTC on 30 September is already October in Brussels, so October
    is this month rather than a month ahead."""
    with (
        freeze_time(datetime(2026, 9, 30, 22, 30)),
        patch.object(belvus, "fetch_pdf_text", AsyncMock(return_value=_card(SEPTEMBER))) as card,
    ):
        await belvus.fetch_for_month(
            AsyncMock(), "belvus_flex_online", REGION_FLANDERS, date(2026, 10, 1)
        )
    assert card.call_args.args[1] == (
        "https://www.belvus.be/public/tariefkaarten/2026-10/Tariefkaart_FlexOnline_GAS.pdf"
    )


@pytest.mark.parametrize(
    ("today", "read"), [(datetime(2027, 3, 10, 12), 9), (datetime(2028, 1, 5, 12), 0)]
)
async def test_fetch_index_reads_the_cards_from_january_of_last_year(
    today: datetime, read: int
) -> None:
    """The price history can be backfilled from January of last year, so
    every card listed from then on is read, and none before."""
    urls: list[str] = []

    async def pdf(_session: object, url: str) -> str:
        urls.append(url)
        if "/2026-09/" in url:
            return _card(SEPTEMBER)
        if "/2026-08/" in url:
            return _card(AUGUST)
        raise ExtractorError("HTTP 404 fetching x")

    with (
        freeze_time(today),
        patch.object(
            belvus,
            "fetch_text",
            AsyncMock(return_value=fixture_page("belvus", "historische-tariefkaarten.html")),
        ),
        patch.object(belvus, "fetch_pdf_text", AsyncMock(side_effect=pdf)),
    ):
        if not read:
            with pytest.raises(ExtractorError, match="no card"):
                await belvus.fetch_index(AsyncMock())
            assert urls == []
            return
        table = await belvus.fetch_index(AsyncMock())
    assert len(urls) == read
    assert table == {
        "TTF_RLP": {"2026-08": pytest.approx(61.729), "2026-07": pytest.approx(53.075)}
    }


@pytest.mark.parametrize(
    ("error", "kept"),
    [
        ("HTTP 404 fetching the July card", True),
        ("network error fetching the July card: empty answer", True),
        ("network error fetching x: timeout", False),
    ],
)
async def test_fetch_index_passes_over_a_dead_card_link(error: str, kept: bool) -> None:
    """A July card the listing links but the site no longer serves, or serves
    empty, and the older ones: August and September still give their values.
    A site that is down fails, and one that serves every card empty with an
    error that may pass."""

    async def pdf(_session: object, url: str) -> str:
        if "/2026-09/" in url:
            return _card(SEPTEMBER)
        if "/2026-08/" in url:
            return _card(AUGUST)
        raise ExtractorError(error)

    with (
        freeze_time(datetime(2026, 10, 15, 12)),
        patch.object(
            belvus,
            "fetch_text",
            AsyncMock(return_value=fixture_page("belvus", "historische-tariefkaarten.html")),
        ),
        patch.object(belvus, "fetch_pdf_text", AsyncMock(side_effect=pdf)),
    ):
        if not kept:
            with pytest.raises(ExtractorError, match="network"):
                await belvus.fetch_index(AsyncMock())
            return
        table = await belvus.fetch_index(AsyncMock())
        with (
            patch.object(belvus, "fetch_pdf_text", AsyncMock(side_effect=ExtractorError(error))),
            pytest.raises(ExtractorError) as none_read,
        ):
            await belvus.fetch_index(AsyncMock())
    assert set(table["TTF_RLP"]) == {"2026-08", "2026-07"}
    assert is_transient_fetch_error(str(none_read.value)) is error.endswith("empty answer")


def _pages(
    current: str | None, history: str | None = "historische-tariefkaarten.html"
) -> AsyncMock:
    """``fetch_text`` answering the history page and the current cards page
    with the fixtures ``history`` and ``current``, or a 503 for None."""
    fixtures = {belvus._LISTING_URL: history, belvus._CURRENT_URL: current}

    async def page(_session: object, url: str, **_kw: object) -> str:
        name = fixtures[url]
        if name is None:
            raise ExtractorError(f"HTTP 503 fetching {url}")
        return fixture_page("belvus", name)

    return AsyncMock(side_effect=page)


async def test_fetch_reads_the_card_the_current_cards_page_links() -> None:
    """On 3 November 2026 /diensten linked the November cards while the
    history page still ended with October, and the fetch, reading the
    history page alone, served October's card. The newest month either page
    links is read. The history fixture ends with September."""
    with (
        patch.object(belvus, "fetch_text", _pages("diensten.html")),
        patch.object(belvus, "fetch_pdf_text", AsyncMock(return_value=_card(NOVEMBER))) as card,
    ):
        snap = await belvus.fetch(AsyncMock(), "belvus_flex_online", REGION_FLANDERS)
    assert card.call_args.args[1] == (
        "https://www.belvus.be/public/tariefkaarten/2026-11/Tariefkaart_FlexOnline_GAS.pdf"
    )
    assert snap.publication_label == "2026-11"


async def test_a_current_cards_page_that_fails_leaves_the_history() -> None:
    with (
        patch.object(belvus, "fetch_text", _pages(None)),
        patch.object(belvus, "fetch_pdf_text", AsyncMock(return_value=_card(SEPTEMBER))) as card,
    ):
        await belvus.fetch(AsyncMock(), "belvus_flex_online", REGION_FLANDERS)
    assert card.call_args.args[1] == (
        "https://www.belvus.be/public/tariefkaarten/2026-09/Tariefkaart_FlexOnline_GAS.pdf"
    )


async def test_a_history_page_that_fails_leaves_the_current_cards() -> None:
    """A history page that does not answer once failed the fetch, though
    /diensten linked the card."""
    with (
        patch.object(belvus, "fetch_text", _pages("diensten.html", None)),
        patch.object(belvus, "fetch_pdf_text", AsyncMock(return_value=_card(NOVEMBER))) as card,
    ):
        snap = await belvus.fetch(AsyncMock(), "belvus_flex_online", REGION_FLANDERS)
    assert card.call_args.args[1] == (
        "https://www.belvus.be/public/tariefkaarten/2026-11/Tariefkaart_FlexOnline_GAS.pdf"
    )
    assert snap.publication_label == "2026-11"


async def test_both_pages_failing_raises_the_history_pages_error() -> None:
    with (
        patch.object(belvus, "fetch_text", _pages(None, None)),
        patch.object(belvus, "fetch_pdf_text", AsyncMock()) as card,
        pytest.raises(ExtractorError, match="historische-tariefkaarten"),
    ):
        await belvus.fetch(AsyncMock(), "belvus_flex_online", REGION_FLANDERS)
    card.assert_not_called()


async def test_fetch_index_reads_the_value_the_current_card_names() -> None:
    """The November card names October's TTF_RLP, which no card on the
    history page names while it ends before November."""

    async def pdf(_session: object, url: str) -> str:
        if "/2026-11/" in url:
            return _card(NOVEMBER)
        if "/2026-09/" in url:
            return _card(SEPTEMBER)
        raise ExtractorError("HTTP 404 fetching x")

    with (
        freeze_time(datetime(2026, 11, 3, 12)),
        patch.object(belvus, "fetch_text", _pages("diensten.html")),
        patch.object(belvus, "fetch_pdf_text", AsyncMock(side_effect=pdf)),
    ):
        table = await belvus.fetch_index(AsyncMock())
    assert table["TTF_RLP"]["2026-10"] == pytest.approx(88.059)
    assert table["TTF_RLP"]["2026-08"] == pytest.approx(61.729)


def test_extractor() -> None:
    extractor = belvus.EXTRACTOR
    assert extractor.id == "belvus"
    assert [c.id for c in extractor.contracts] == ["belvus_flex_online", "belvus_smart_plus"]
    assert extractor.regions() == frozenset({REGION_FLANDERS})
    assert all(c.kind == "indexed" for c in extractor.contracts)
    assert extractor.fetch_index is not None
