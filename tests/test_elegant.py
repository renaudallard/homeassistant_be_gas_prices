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

"""Elegant gas card extractor, against its cards of September 2026 and after."""

from __future__ import annotations

import json
import time
from datetime import date
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import quote, unquote

import pytest

from custom_components.be_gas_prices.const import (
    DSO_FLUVIUS_ANTWERPEN,
    DSO_FLUVIUS_MIDDEN_VLAANDEREN,
    FLUVIUS_KEYS,
    REGION_BRUSSELS,
    REGION_FLANDERS,
    TIER_T1,
    TIER_T2,
)
from custom_components.be_gas_prices.providers import elegant
from custom_components.be_gas_prices.providers._parse import to_float
from custom_components.be_gas_prices.providers._rates import FixedRates, IndexedRates
from custom_components.be_gas_prices.providers.base import CardNotListedError, ExtractorError
from tests import approx, fixture_page, fixture_text

_FLEX = "1788722319-flexgas_residential-0926.pdf"
_COMFORTFLEX = "1788722310-comfortflexgas_residential-0926.pdf"
_ZEKER_VAST = "1788722331-zekervastgas_residential-0926.pdf"
_ARCHIVED_FLEX = "archive_FlexGas_20260301.pdf"
_FLEX_OCTOBER = "1790833226-flexgas_residential.pdf"
_BUDGET_FLEX = "Budget Flex Gas_Residential_2027-01.pdf"
_BUDGET_FIX = "Budget Fix Gas_Residential_2027-01.pdf"
_INDEX_LIST = "energyExchanges.listIndexes_Gas_2027-01.json"


def _card(name: str) -> str:
    return fixture_text("elegant", name, "layout")


@pytest.mark.parametrize(
    ("contract", "name"),
    [("elegant_flex", _FLEX), ("elegant_comfortflex", _COMFORTFLEX)],
)
def test_variable_cards_price_at_the_last_known_value(contract: str, name: str) -> None:
    snap = elegant.parse_snapshot(contract, REGION_FLANDERS, _card(name))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "TTFDAM"
    assert not energy.settled
    # "(c€/kWh) 7,20 Maandelijkse prijzen", "Vaste vergoeding (€/jaar)(1) 75,00".
    assert energy.price == pytest.approx(0.072)
    assert energy.yearly_fixed_fee == pytest.approx(75.0)
    # "(1,0250 x TTFDAM + 0,470) x 1,06" with TTFDAM in c EUR/kWh, VAT inside.
    assert energy.factor == pytest.approx(1.025 * 1.06 / 1000)
    assert energy.base == pytest.approx(0.470 * 1.06 / 100)
    # "de waarde van augustus 2026. Deze bedroeg 6,166 c€/kWh" is 61,66
    # EUR/MWh and reproduces the printed 7,20.
    assert energy.at(61.66) == pytest.approx(0.0720, abs=5e-5)
    assert snap.publication_label == "2026-09"
    assert snap.valid_until == date(2026, 9, 30)
    assert snap.taxes.card_vat_rate == pytest.approx(0.06)


@pytest.mark.parametrize(
    ("printed", "restated"),
    [
        ("Formule(2) (c€/kWh)", "Formule(2) (€/MWh)"),
        ("Formule(2) (c€/kWh)", "Formule(2)"),
        ("Deze bedroeg 6,166 c€/kWh", "Deze bedroeg 61,66 €/MWh"),
        ("Deze bedroeg 6,166 c€/kWh", "Deze bedroeg 6,166"),
    ],
)
def test_a_card_stating_another_unit_is_refused(printed: str, restated: str) -> None:
    """The formula's heading and the TTFDAM value its footnote names are in
    c€/kWh on every card. Read on that scale, a card stating either in
    another unit, or in none, would come out ten times off."""
    text = _card(_FLEX)
    assert text.count(printed) == 1
    energy = elegant.parse_snapshot("elegant_flex", REGION_FLANDERS, text).energy
    assert isinstance(energy, IndexedRates)
    assert energy.factor == pytest.approx(1.025 * 1.06 / 1000)
    assert energy.base == pytest.approx(0.470 * 1.06 / 100)
    with pytest.raises(ExtractorError, match="expected c€/kWh"):
        elegant.parse_snapshot("elegant_flex", REGION_FLANDERS, text.replace(printed, restated))


def test_a_longer_first_footnote_still_reads_the_index_unit() -> None:
    """The footnote naming the TTFDAM value comes after the one on the fixed
    fee. That one growing by a few lines moves the sentence further from the
    formula, but it is still the card's only such sentence and still read."""
    text = _card(_FLEX)
    end = "zes maanden verschuldigd is."
    assert text.count(end) == 1
    longer = text.replace(end, end + " De vaste vergoeding wordt maandelijks aangerekend." * 6)
    energy = elegant.parse_snapshot("elegant_flex", REGION_FLANDERS, longer).energy
    assert isinstance(energy, IndexedRates)
    assert energy.factor == pytest.approx(1.025 * 1.06 / 1000)


def test_a_heading_further_from_its_formula_is_still_read() -> None:
    """The heading starts 20 characters ahead of the formula on every card.
    A line of 20 characters or more printed between them, as a label beside
    the heading would be, pushed it out of the reach it once had."""
    text = _card(_FLEX)
    heading = "Formule(2) (c€/kWh)\n"
    assert text.count(heading) == 1
    beside = text.replace(heading, heading + "x" * 200 + "\n")
    energy = elegant.parse_snapshot("elegant_flex", REGION_FLANDERS, beside).energy
    assert isinstance(energy, IndexedRates)
    assert energy.factor == pytest.approx(1.025 * 1.06 / 1000)


@pytest.mark.parametrize(
    "restated",
    [
        # The whole formula in €/MWh, under the heading left as it was.
        "(10,250 x TTFDAM + 4,70) x 1,06",
        # The factor, then the base, alone ten times off.
        "(10,250 x TTFDAM + 0,470) x 1,06",
        "(1,0250 x TTFDAM + 0,047) x 1,06",
    ],
)
def test_a_formula_that_misses_its_monthly_price_is_refused(restated: str) -> None:
    """The heading states the formula's unit, which a formula restated under
    it leaves true: at the 6,166 c€/kWh its footnote names, the formula has
    to give back the monthly 7,20."""
    text = _card(_FLEX)
    printed = "(1,0250 x TTFDAM + 0,470) x 1,06"
    assert text.count(printed) == 1
    with pytest.raises(
        ExtractorError, match=r"gives .* at TTFDAM 61.66 €/MWh, not the 7.20 printed"
    ):
        elegant.parse_snapshot("elegant_flex", REGION_FLANDERS, text.replace(printed, restated))


@pytest.mark.parametrize(("printed", "kept"), [("7,23", True), ("7,24", False)])
def test_the_formula_check_allows_half_a_percent(printed: str, kept: bool) -> None:
    """At 6,166 the formula gives 7,1974: 7,23 is 0,45% off and still reads,
    7,24 is 0,59% off and does not. The widest gap on the archive is
    0,145%, January 2026's 3,47."""
    text = _card(_FLEX).replace("(c€/kWh) 7,20 Maandelijkse", f"(c€/kWh) {printed} Maandelijkse")
    if kept:
        energy = elegant.parse_snapshot("elegant_flex", REGION_FLANDERS, text).energy
        assert isinstance(energy, IndexedRates)
        assert energy.price == pytest.approx(to_float(printed) / 100)
    else:
        with pytest.raises(ExtractorError, match="gives"):
            elegant.parse_snapshot("elegant_flex", REGION_FLANDERS, text)


def test_zeker_vast_is_fixed() -> None:
    snap = elegant.parse_snapshot("elegant_zeker_vast", REGION_FLANDERS, _card(_ZEKER_VAST))
    assert snap.energy == FixedRates(price=approx(0.0803), yearly_fixed_fee=120.0)
    assert snap.publication_label == "2026-09"


def test_dso_table_and_the_lines_below_it() -> None:
    snap = elegant.parse_snapshot("elegant_flex", REGION_FLANDERS, _card(_FLEX))
    assert set(snap.dsos) == FLUVIUS_KEYS
    # "Fluvius Antwerpen 15,68 2,26 83,22 0,91", then "Tarief databeheer 18,92
    # €/jaar" and "Transportkosten 0,17 c€/kWh" for every DSO.
    antwerpen = snap.dsos[DSO_FLUVIUS_ANTWERPEN]
    assert antwerpen.tiers[TIER_T1].fixed_per_year == pytest.approx(15.68)
    assert antwerpen.tiers[TIER_T1].proportional == pytest.approx(0.0226)
    assert antwerpen.tiers[TIER_T2].fixed_per_year == pytest.approx(83.22)
    assert antwerpen.tiers[TIER_T2].proportional == pytest.approx(0.0091)
    assert antwerpen.metering_per_year == pytest.approx(18.92)
    # Rounded on the card; the Fluxys term is 0,16536.
    assert antwerpen.transport == pytest.approx(0.0017)
    # "Fluvius Midden-Vl. 16,33 2,32 86,71 0,91"
    midden = snap.dsos[DSO_FLUVIUS_MIDDEN_VLAANDEREN]
    assert midden.tiers[TIER_T1].fixed_per_year == pytest.approx(16.33)
    assert midden.tiers[TIER_T1].proportional == pytest.approx(0.0232)
    assert midden.tiers[TIER_T2].proportional == pytest.approx(0.0091)


def test_levies() -> None:
    taxes = elegant.parse_snapshot("elegant_flex", REGION_FLANDERS, _card(_FLEX)).taxes
    # "Verbruik 0 - 12000 kWh 1,093 c€/kWh", "Verbruik > 12000 kWh 1,183 c€/kWh"
    assert taxes.excise_bands == ((12000.0, pytest.approx(0.01093)), (None, pytest.approx(0.01183)))
    assert taxes.energy_contribution == 0.0
    assert taxes.connection_fee == 0.0
    assert taxes.osp_by_caliber is None


@pytest.mark.parametrize(
    ("name", "price"),
    [
        ("archive_ZekerVastGas_20260301.pdf", 0.0511),
        ("archive_ZekerVastGas_20260306.pdf", 0.0561),
        ("archive_ZekerVastGas_20260321.pdf", 0.0754),
    ],
)
def test_zeker_vast_reissued_within_march(name: str, price: float) -> None:
    """Titled "Zeker & Vast", "Zeker & Vast 06/03/2026" and "Zeker & Vast
    21.03.26", each valid from its own day of March."""
    snap = elegant.parse_snapshot("elegant_zeker_vast", REGION_FLANDERS, _card(name))
    assert snap.energy == FixedRates(price=approx(price), yearly_fixed_fee=120.0)
    assert snap.publication_label == "2026-03"


def test_the_contribution_row_is_needed_only_before_august_2026() -> None:
    """The law zeroed the levy in August 2026, so a card may drop the row; an
    earlier card without it is a layout change."""
    text = _card(_FLEX).replace("Energiebijdrage", "x")
    snap = elegant.parse_snapshot("elegant_flex", REGION_FLANDERS, text)
    assert snap.taxes.energy_contribution == 0.0
    with pytest.raises(ExtractorError, match="energy contribution"):
        elegant.parse_snapshot(
            "elegant_flex",
            REGION_FLANDERS,
            _card(_ARCHIVED_FLEX).replace("Energiebijdrage", "x"),
        )


def test_archived_march_card() -> None:
    snap = elegant.parse_snapshot("elegant_flex", REGION_FLANDERS, _card(_ARCHIVED_FLEX))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.formula == "(1,0249 x TTFDAM + 0,435) x 1,06"
    assert energy.price == pytest.approx(0.0407)
    # "de waarde van februari 2026. Deze bedroeg 3,318 c€/kWh"
    assert energy.at(33.18) == pytest.approx(0.0407, abs=5e-5)
    assert snap.publication_label == "2026-03"
    assert snap.taxes.energy_contribution == pytest.approx(0.0010577)
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.00872)),
        (None, pytest.approx(0.00962)),
    )


def test_flex_card_is_not_the_comfortflex_one() -> None:
    """The two print the same figures; only the heading tells them apart."""
    with pytest.raises(ExtractorError):
        elegant.parse_snapshot("elegant_comfortflex", REGION_FLANDERS, _card(_FLEX))


def test_a_product_line_holding_a_run_of_spaces_is_read_past_in_time() -> None:
    """The heading pattern once tried every space of a run on the product's
    line as the end of its name, scanning the rest of the run from each:
    16 000 spaces in a heading in front of the real card took 9,4 s. The
    card still reads as it does alone."""
    card = _card(_FLEX)
    heading = "Tariefkaart Aardgas\nFlex" + " " * 16000 + "x\n"
    started = time.monotonic()
    snap = elegant.parse_snapshot("elegant_flex", REGION_FLANDERS, heading + card)
    assert time.monotonic() - started < 1.0
    assert snap == elegant.parse_snapshot("elegant_flex", REGION_FLANDERS, card)


def test_other_region_is_refused() -> None:
    with pytest.raises(ExtractorError):
        elegant.parse_snapshot("elegant_flex", REGION_BRUSSELS, _card(_FLEX))


@pytest.mark.parametrize(
    ("contract", "name"),
    [
        ("elegant_flex", _FLEX),
        ("elegant_comfortflex", _COMFORTFLEX),
        ("elegant_zeker_vast", _ZEKER_VAST),
    ],
)
def test_listing_links_each_product(contract: str, name: str) -> None:
    html = fixture_page("elegant", "tariefkaarten.html")
    assert elegant._card_url(html, elegant._CONTRACTS_BY_ID[contract]) == (
        "https://www.datocms-assets.com/198110/" + name
    )


@pytest.mark.parametrize(
    ("contract", "name"),
    [
        ("elegant_flex", "1790833226-flexgas_residential.pdf"),
        ("elegant_comfortflex", "1790833226-comfortflexgas_residential.pdf"),
        ("elegant_zeker_vast", "1790833226-zekervastgas_residential.pdf"),
    ],
)
def test_listing_without_the_month_suffix(contract: str, name: str) -> None:
    """Since October 2026 the links name no month."""
    html = fixture_page("elegant", "tariefkaarten_2026-10.html")
    assert elegant._card_url(html, elegant._CONTRACTS_BY_ID[contract]) == (
        "https://www.datocms-assets.com/198110/" + name
    )


@pytest.mark.parametrize(
    ("contract", "name"),
    [
        ("elegant_flex", "Flex%20Gas"),
        ("elegant_comfortflex", "ComfortFlex%20Gas"),
        ("elegant_zeker_vast", "Zeker%20%26%20Vast%20Gas"),
    ],
)
def test_listing_with_the_stable_addresses(contract: str, name: str) -> None:
    """Since 1 October 2026 the listing links fixed addresses, which name
    the product with spaces since 2 November, the "&" written "\\u0026" in
    the page's JSON."""
    html = fixture_page("elegant", "tariefkaarten_2026-11.html")
    assert "datocms-assets.com/198110/1790833226-flexgas" not in html
    assert "Current/Zeker \\u0026 Vast Gas_Residential.pdf" in html
    assert elegant._card_url(html, elegant._CONTRACTS_BY_ID[contract]) == (
        f"https://cdn.elegant.be/Pricing/TariffCharts/Current/{name}_Residential.pdf"
    )


def test_a_stable_address_in_markup_is_read_too() -> None:
    """In the page's markup rather than its JSON the "&" is "&amp;"."""
    html = (
        '<a href="https://cdn.elegant.be/Pricing/TariffCharts/Current/'
        'Zeker &amp; Vast Gas_Residential.pdf">card</a>'
    )
    assert elegant._card_url(html, elegant._CONTRACTS_BY_ID["elegant_zeker_vast"]) == (
        "https://cdn.elegant.be/Pricing/TariffCharts/Current/"
        "Zeker%20%26%20Vast%20Gas_Residential.pdf"
    )


@pytest.mark.parametrize(
    ("page", "listed"),
    [
        ("", False),
        ('<html><a href="/contact">Site en maintenance</a></html>', False),
        (f'<a href="https://www.datocms-assets.com/198110/{_FLEX}">Flex</a>', True),
        ('<a href="https://elegant.be/x/FlexGas_Residential.pdf">Flex</a>', True),
        # Renamed, which the search for a moved card reads off the listing.
        ('<a href="https://elegant.be/Current/Zeker%20Gaz_Residential.pdf">x</a>', True),
        # The electricity cards alone, as either address spells them.
        ('<a href="https://elegant.be/Current/Flex%20Electricity_Residential.pdf">x</a>', False),
        ("https://www.datocms-assets.com/198110/1-flexelectricity_residential-0926.pdf", False),
    ],
)
def test_a_page_without_a_card_is_not_a_card_not_listed(page: str, listed: bool) -> None:
    """A blank or maintenance page says nothing of the product; a listing of
    the other ones says it is not sold."""
    contract = elegant._CONTRACTS_BY_ID["elegant_zeker_vast"]
    with pytest.raises(ExtractorError) as err:
        elegant._card_url(page, contract)
    assert isinstance(err.value, CardNotListedError) is listed


async def test_probe_follows_the_listing_and_the_card() -> None:
    keys = {
        "https://www.elegant.be/tariefkaarten": "listing-1",
        "https://cdn.elegant.be/Pricing/TariffCharts/Current/Flex%20Gas_Residential.pdf": "card-1",
    }

    async def head(_session: Any, url: str, **_kwargs: Any) -> str | None:
        return keys.get(url)

    with patch.object(elegant, "head_freshness_key", head):
        assert await elegant.probe(AsyncMock(), "elegant_flex", REGION_FLANDERS) == (
            "listing-1 card-1"
        )
        keys.clear()
        assert await elegant.probe(AsyncMock(), "elegant_flex", REGION_FLANDERS) is None


def test_the_last_upload_wins() -> None:
    old = "https://www.datocms-assets.com/198110/1788722319-flexgas_residential-0926.pdf"
    new = "https://www.datocms-assets.com/198110/1790833226-flexgas_residential.pdf"
    contract = elegant._CONTRACTS_BY_ID["elegant_flex"]
    assert elegant._card_url(f'"{new}" "{old}"', contract) == new
    assert elegant._card_url(f'"{old}" "{new}"', contract) == new


def test_october_flex_card() -> None:
    snap = elegant.parse_snapshot("elegant_flex", REGION_FLANDERS, _card(_FLEX_OCTOBER))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    # "(c€/kWh) 8,68 Maandelijkse prijzen" at "september 2026. Deze bedroeg
    # 7,531 c€/kWh".
    assert energy.price == pytest.approx(0.0868)
    assert energy.at(75.31) == pytest.approx(0.0868, abs=5e-5)
    assert snap.publication_label == "2026-10"


async def test_fetch_reads_the_card_the_listing_links() -> None:
    fetched = AsyncMock(return_value=_card(_COMFORTFLEX))
    with (
        patch.object(
            elegant,
            "fetch_text",
            AsyncMock(return_value=fixture_page("elegant", "tariefkaarten.html")),
        ),
        patch.object(elegant, "fetch_pdf_text_layout", fetched),
    ):
        snap = await elegant.fetch(AsyncMock(), "elegant_comfortflex", REGION_FLANDERS)
    assert fetched.call_args.args[1] == "https://www.datocms-assets.com/198110/" + _COMFORTFLEX
    assert snap.source_url == fetched.call_args.args[1]
    assert snap.publication_label == "2026-09"


def _query(call: Any) -> Any:
    """The tRPC input a mocked fetch_text call sent."""
    params = call.kwargs["params"]
    assert params["batch"] == "1"
    return json.loads(params["input"])["0"]


async def test_fetch_for_month_asks_the_archive_for_the_first_of_the_month() -> None:
    search = AsyncMock(return_value=fixture_page("elegant", "archive_search_2026-03-15_gas.json"))
    chart = AsyncMock(return_value=_card(_ARCHIVED_FLEX))
    with (
        patch.object(elegant, "fetch_text", search),
        patch.object(elegant, "fetch_pdf_text_layout", chart),
    ):
        snap = await elegant.fetch_for_month(
            AsyncMock(), "elegant_flex", REGION_FLANDERS, date(2026, 3, 1)
        )
    assert snap is not None
    assert snap.valid_until == date(2026, 3, 31)
    assert _query(search.call_args) == {
        "date": "2026-03-01",
        "energyType": "Gas",
        "customerType": "Residential",
    }
    offer = json.loads(fixture_page("elegant", "archive_search_2026-03-15_gas.json"))[0]
    path = offer["result"]["data"]["productOffers"][0]["tariffChartUrl"]
    assert "FlexGas_20260301" in path
    assert chart.call_args.args[1] == (
        "https://www.elegant.be/api/tarief-archief/tariff-chart?tariffChartPath="
        + quote(path, safe="")
    )


async def test_an_archived_address_holding_half_a_surrogate_pair_has_no_card() -> None:
    """It raised UnicodeEncodeError, which no caller expects of a card."""
    answer = fixture_page("elegant", "archive_search_2026-03-15_gas.json")
    search = AsyncMock(return_value=answer.replace("FlexGas_20260301", "FlexGas_\\ud800"))
    chart = AsyncMock(side_effect=ExtractorError("HTTP 404 fetching x"))
    with (
        patch.object(elegant, "fetch_text", search),
        patch.object(elegant, "fetch_pdf_text_layout", chart),
    ):
        month = date(2026, 3, 1)
        found = await elegant.fetch_for_month(AsyncMock(), "elegant_flex", REGION_FLANDERS, month)
    assert found is None
    assert "FlexGas_%3F" in chart.call_args.args[1]


async def test_fetch_on_day_asks_the_archive_for_the_day_signed() -> None:
    """The archive answers the offers in force on the day: on the 25th
    March's third Zeker & Vast card, not the 1st's."""
    search = AsyncMock(return_value=fixture_page("elegant", "archive_search_2026-03-25_gas.json"))
    chart = AsyncMock(return_value=_card("archive_ZekerVastGas_20260321.pdf"))
    with (
        patch.object(elegant, "fetch_text", search),
        patch.object(elegant, "fetch_pdf_text_layout", chart),
    ):
        snap = await elegant.fetch_on_day(
            AsyncMock(), "elegant_zeker_vast", REGION_FLANDERS, date(2026, 3, 25)
        )
    assert snap is not None
    assert snap.energy == FixedRates(price=approx(0.0754), yearly_fixed_fee=120.0)
    assert _query(search.call_args)["date"] == "2026-03-25"
    assert "ZekerVastGas_20260321" in unquote(chart.call_args.args[1])
    assert elegant.EXTRACTOR.fetch_on_day is elegant.fetch_on_day


async def test_fetch_for_month_refuses_another_products_card() -> None:
    """Zeker & Vast's offer is found, but a Flex card behind it is refused."""
    chart = AsyncMock(return_value=_card(_ARCHIVED_FLEX))
    with (
        patch.object(
            elegant,
            "fetch_text",
            AsyncMock(return_value=fixture_page("elegant", "archive_search_2026-03-15_gas.json")),
        ),
        patch.object(elegant, "fetch_pdf_text_layout", chart),
    ):
        assert (
            await elegant.fetch_for_month(
                AsyncMock(), "elegant_zeker_vast", REGION_FLANDERS, date(2026, 3, 1)
            )
            is None
        )
    assert "ZekerVastGas_20260306" in chart.call_args.args[1]


async def test_fetch_for_month_refuses_a_card_for_another_month() -> None:
    with (
        patch.object(
            elegant,
            "fetch_text",
            AsyncMock(return_value=fixture_page("elegant", "archive_search_2026-03-15_gas.json")),
        ),
        patch.object(
            elegant, "fetch_pdf_text_layout", AsyncMock(return_value=_card(_ARCHIVED_FLEX))
        ),
    ):
        assert (
            await elegant.fetch_for_month(
                AsyncMock(), "elegant_flex", REGION_FLANDERS, date(2026, 4, 1)
            )
            is None
        )


async def test_fetch_for_month_skips_the_legacy_products() -> None:
    chart = AsyncMock()
    with (
        patch.object(
            elegant,
            "fetch_text",
            AsyncMock(return_value=fixture_page("elegant", "archive_search_2025-06-15_gas.json")),
        ),
        patch.object(elegant, "fetch_pdf_text_layout", chart),
    ):
        assert (
            await elegant.fetch_for_month(
                AsyncMock(), "elegant_flex", REGION_FLANDERS, date(2025, 6, 1)
            )
            is None
        )
    chart.assert_not_called()


async def test_fetch_for_month_raises_on_a_transient_failure() -> None:
    with (
        patch.object(
            elegant, "fetch_text", AsyncMock(side_effect=ExtractorError("HTTP 503 fetching x"))
        ),
        pytest.raises(ExtractorError),
    ):
        await elegant.fetch_for_month(
            AsyncMock(), "elegant_flex", REGION_FLANDERS, date(2026, 3, 1)
        )


def test_index_is_found_by_name() -> None:
    assert (
        elegant.parse_index_id(
            fixture_page("elegant", "energyExchanges.listIndexes_Gas.json"), "TTFDAM"
        )
        == 2
    )


@pytest.mark.parametrize(
    ("parse", "key"), [(elegant.parse_index_id, "indexes"), (elegant.parse_rates, "rates")]
)
def test_an_index_answer_that_is_no_list_is_an_extractor_error(parse: Any, key: str) -> None:
    body = json.dumps([{"result": {"data": {key: 2}}}])
    with pytest.raises(ExtractorError, match="unexpected"):
        parse(body, "TTFDAM")


@pytest.mark.parametrize("parse", [elegant.parse_index_id, elegant.parse_rates])
def test_an_index_answer_nested_past_the_decoder_s_depth_is_an_extractor_error(parse: Any) -> None:
    """The JSON decoder raises RecursionError on it, which is no ValueError."""
    with pytest.raises(ExtractorError, match=r"^Elegant: unexpected index (list|rates) answer$"):
        parse("[" * 100_000, "TTFDAM")


@pytest.mark.parametrize("value", [None, "x", [2]])
def test_an_index_id_that_is_no_number_is_an_extractor_error(value: object) -> None:
    body = json.dumps([{"result": {"data": {"indexes": [{"name": "TTFDAM", "id": value}]}}}])
    with pytest.raises(ExtractorError, match="no usable id"):
        elegant.parse_index_id(body, "TTFDAM")


def test_index_rates_by_delivery_month() -> None:
    values = elegant.parse_rates(
        fixture_page("elegant", "energyExchanges.getRates_2.json"), "TTFDAM"
    )
    # The values the September and March cards name, 6,166 and 3,318 c€/kWh.
    assert values["2026-08"] == pytest.approx(61.6623084)
    assert values["2026-02"] == pytest.approx(33.1830827)
    assert "2026-09" not in values


def test_index_rates_ignore_a_row_that_is_not_a_month() -> None:
    """The answer filtered on 2026 ends with a one-day row for 1 January
    carrying December's 27,65."""
    values = elegant.parse_rates(
        fixture_page("elegant", "energyExchanges.getRates_2_2026.json"), "TTFDAM"
    )
    assert values["2026-01"] == pytest.approx(34.2627172)
    assert len(values) == 8


@pytest.mark.parametrize(
    "figure", ["NaN", "Infinity", "-Infinity", "1e999", "true", '"nan"', '"inf"', '"61.66"', "null"]
)
def test_an_index_rate_that_is_no_finite_number_is_left_out(figure: str) -> None:
    """Only a JSON number is a value: the month of anything else has none,
    rather than a NaN or an infinity the store would write as null."""
    rates = (
        '{"startDate":"2026-08-01T06:00:00+02:00","endDate":"2026-09-01T06:00:00+02:00",'
        '"price":61.66},'
        '{"startDate":"2026-09-01T06:00:00+02:00","endDate":"2026-10-01T06:00:00+02:00",'
        f'"price":{figure}}}'
    )
    body = f'[{{"result":{{"data":{{"rates":[{rates}]}}}}}}]'
    assert elegant.parse_rates(body, "TTFDAM") == {"2026-08": 61.66}


def _index_site(
    answers: dict[str, str | ExtractorError], *, listing: str = _INDEX_LIST
) -> AsyncMock:
    """Elegant's two index calls: its list, then the rates by exchange id."""

    async def fetch(_session: Any, url: str, *, params: dict[str, str]) -> str:
        if url.endswith("listIndexes"):
            assert json.loads(params["input"]) == {"0": {"energyType": "Gas"}}
            return fixture_page("elegant", listing)
        answer = answers[str(json.loads(params["input"])["0"]["exchangeId"])]
        if isinstance(answer, ExtractorError):
            raise answer
        return fixture_page("elegant", answer)

    return AsyncMock(side_effect=fetch)


_RATES: dict[str, str | ExtractorError] = {
    "2": "energyExchanges.getRates_2.json",
    "14": "energyExchanges.getRates_14.json",
}


async def test_fetch_index_reads_both_series_under_their_own_id() -> None:
    with patch.object(elegant, "fetch_text", _index_site(_RATES)):
        table = await elegant.fetch_index(AsyncMock())
    assert set(table) == {"TTFDAM", "TTFDAMREK"}
    assert table["TTFDAM"]["2026-08"] == pytest.approx(61.6623084)
    assert table["TTFDAMREK"]["2026-08"] == pytest.approx(61.463677)
    # "de waarde van december 2026. Deze bedroeg 7,350 c€/kWh"
    assert table["TTFDAMREK"]["2026-12"] == pytest.approx(73.5044643)


async def test_an_index_the_site_drops_leaves_the_other_read(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The list of September 2026 has no TTFDAMREK: TTFDAM still prices the
    contracts on it, and the log names the one that is missing."""
    site = _index_site(_RATES, listing="energyExchanges.listIndexes_Gas.json")
    with patch.object(elegant, "fetch_text", site):
        table = await elegant.fetch_index(AsyncMock())
    assert set(table) == {"TTFDAM"}
    assert "TTFDAMREK values not read: Elegant: index list has no TTFDAMREK" in caplog.text


@pytest.mark.parametrize("failing", ["2", "14"])
async def test_an_index_that_may_answer_later_has_both_asked_again(failing: str) -> None:
    """A table without one series would stand for twelve hours."""
    answers = {**_RATES, failing: ExtractorError("HTTP 503 fetching x")}
    with (
        patch.object(elegant, "fetch_text", _index_site(answers)),
        pytest.raises(ExtractorError, match="HTTP 503"),
    ):
        await elegant.fetch_index(AsyncMock())


async def test_no_index_read_at_all_is_an_error() -> None:
    gone = ExtractorError("HTTP 404 fetching x")
    with (
        patch.object(elegant, "fetch_text", _index_site({"2": gone, "14": gone})),
        pytest.raises(ExtractorError, match="no value of TTFDAM or TTFDAMREK"),
    ):
        await elegant.fetch_index(AsyncMock())


def test_budget_flex_is_priced_on_the_plain_mean() -> None:
    snap = elegant.parse_snapshot("elegant_budget_flex", REGION_FLANDERS, _card(_BUDGET_FLEX))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    # "(1,0300 x TTFDAMREK + 0,470) x 1,06", "(c€/kWh) 8,52 Maandelijkse
    # prijzen" and not the 7,05 of the estimated year price below it.
    assert energy.index == "TTFDAMREK"
    assert energy.factor == pytest.approx(1.03 * 1.06 / 1000)
    assert energy.base == pytest.approx(0.470 * 1.06 / 100)
    assert energy.price == pytest.approx(0.0852)
    assert energy.yearly_fixed_fee == pytest.approx(75.0)
    rates = elegant.parse_rates(
        fixture_page("elegant", "energyExchanges.getRates_14.json"), "TTFDAMREK"
    )
    assert energy.at(rates["2026-12"]) == pytest.approx(0.0852, abs=5e-5)
    assert snap.publication_label == "2027-01"
    assert snap.valid_until == date(2027, 1, 31)


def test_budget_fix_is_fixed() -> None:
    snap = elegant.parse_snapshot("elegant_budget_fix", REGION_FLANDERS, _card(_BUDGET_FIX))
    assert snap.energy == FixedRates(price=approx(0.0784), yearly_fixed_fee=120.0)
    assert snap.publication_label == "2027-01"


@pytest.mark.parametrize(
    ("contract", "name"),
    [("elegant_budget_flex", "Budget Flex"), ("elegant_budget_fix", "Budget Fix")],
)
def test_the_january_2027_cards_figures(contract: str, name: str) -> None:
    """Both cards print the same network table and levies, no
    "Energiebijdrage" row any more, and bill the yearly fee "pro rata van de
    looptijd", with no minimum."""
    text = _card(f"{name} Gas_Residential_2027-01.pdf")
    assert "Energiebijdrage" not in text
    snap = elegant.parse_snapshot(contract, REGION_FLANDERS, text)
    assert set(snap.dsos) == FLUVIUS_KEYS
    # "Fluvius Antwerpen 15,20 2,22 80,69 0,91"
    antwerpen = snap.dsos[DSO_FLUVIUS_ANTWERPEN]
    assert antwerpen.tiers[TIER_T1].fixed_per_year == pytest.approx(15.20)
    assert antwerpen.tiers[TIER_T1].proportional == pytest.approx(0.0222)
    assert antwerpen.tiers[TIER_T2].fixed_per_year == pytest.approx(80.69)
    assert antwerpen.tiers[TIER_T2].proportional == pytest.approx(0.0091)
    assert antwerpen.metering_per_year == pytest.approx(19.59)
    assert antwerpen.transport == pytest.approx(0.0017)
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.01207)),
        (None, pytest.approx(0.01297)),
    )
    assert snap.taxes.energy_contribution == 0.0
    assert snap.taxes.card_vat_rate == pytest.approx(0.06)
    assert snap.minimum_fee is None


@pytest.mark.parametrize(
    ("contract", "name"),
    [("elegant_budget_flex", "Budget%20Flex%20Gas"), ("elegant_budget_fix", "Budget%20Fix%20Gas")],
)
def test_listing_with_percent_encoded_names(contract: str, name: str) -> None:
    """Since 1 January 2027 the listing spells the spaces "%20"."""
    html = fixture_page("elegant", "tariefkaarten_2027-01.html")
    card = f"https://cdn.elegant.be/Pricing/TariffCharts/Current/{name}_Residential.pdf"
    assert card in html
    assert elegant._card_url(html, elegant._CONTRACTS_BY_ID[contract]) == card


async def test_the_archive_gives_january_2027_s_budget_cards() -> None:
    answer = fixture_page("elegant", "archive_search_2027-01-01_gas.json")
    chart = AsyncMock(return_value=_card(_BUDGET_FLEX))
    with (
        patch.object(elegant, "fetch_text", AsyncMock(return_value=answer)),
        patch.object(elegant, "fetch_pdf_text_layout", chart),
    ):
        snap = await elegant.fetch_for_month(
            AsyncMock(), "elegant_budget_flex", REGION_FLANDERS, date(2027, 1, 1)
        )
    assert snap is not None and snap.publication_label == "2027-01"
    assert "BudgetFlexGas_20270101" in unquote(chart.call_args.args[1])


def test_contracts() -> None:
    by_id = {c.id: c for c in elegant.EXTRACTOR.contracts}
    assert {c: by_id[c].kind for c in by_id} == {
        "elegant_flex": "indexed",
        "elegant_comfortflex": "indexed",
        "elegant_zeker_vast": "fixed",
        "elegant_budget_flex": "indexed",
        "elegant_budget_fix": "fixed",
    }
    assert by_id["elegant_zeker_vast"].label == "Elegant Zeker & Vast"
    assert all(c.regions == frozenset({REGION_FLANDERS}) for c in by_id.values())
