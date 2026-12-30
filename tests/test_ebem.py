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

"""EBEM gas card extractor, against the September 2026 card."""

from __future__ import annotations

import re
import time
from collections.abc import Iterable
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.be_gas_prices.const import (
    DSO_FLUVIUS_ANTWERPEN,
    DSO_FLUVIUS_HALLE_VILVOORDE,
    DSO_FLUVIUS_IMEWO,
    DSO_FLUVIUS_KEMPEN,
    FLUVIUS_KEYS,
    REGION_BRUSSELS,
    REGION_FLANDERS,
    TIER_T1,
    TIER_T2,
    TIER_T3,
)
from custom_components.be_gas_prices.providers import ebem
from custom_components.be_gas_prices.providers._parse import to_float
from custom_components.be_gas_prices.providers._rates import IndexedRates
from custom_components.be_gas_prices.providers.base import ExtractorError
from tests import fixture_page, fixture_text

SEPTEMBER = "ebem_tariefkaart-gas-09-2026.pdf"
AUGUST = "ebem_tariefkaart-gas-08-2026.pdf"
DECEMBER_2025 = "ebem_tariefkaart-gas-12-2025.pdf"
PARAMETERS = "ebem_parameters_indexen-09-2026.pdf"


def _card(name: str) -> str:
    return fixture_text("ebem", name, "layout")


def test_aardgas_variabel_is_priced_at_the_previous_months_index() -> None:
    snap = ebem.parse_snapshot("ebem_variable", REGION_FLANDERS, _card(SEPTEMBER))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "ZTP-RLP0"
    assert not energy.settled
    # "0,105 ZTP +0,675 7,1661 c EUR/kWh 7,5961 c EUR/kWh 7,2070 ... 7,6394":
    # the price including VAT at last month's index, not the VNR estimate.
    assert energy.price == pytest.approx(0.075961)
    # "Vaste vergoeding 66,04 EUR/jaar 70,00 EUR/jaar".
    assert energy.yearly_fixed_fee == pytest.approx(70.0)
    assert energy.factor == pytest.approx(0.00105 * 1.06)
    assert energy.base == pytest.approx(0.00675 * 1.06)
    # "Vorige maand bedroeg deze index 61,82".
    assert energy.at(61.82) == pytest.approx(0.075961, abs=5e-7)
    assert snap.publication_label == "2026-09"
    assert snap.valid_until == date(2026, 9, 30)
    assert snap.taxes.card_vat_rate == pytest.approx(0.06)
    assert snap.taxes.vat_rate == 0.0


def test_a_long_run_of_digits_is_read_past_in_time() -> None:
    """The price row pattern once tried every digit of a run as the start of
    its first figure, reading to the end of the run each time: 32 000 digits
    below the product's heading took 7,3 s. The card still reads as it does
    alone."""
    card = _card(SEPTEMBER)
    below = card.index("\n", card.index("TARIEFKAART EBEM Aardgas Variabel")) + 1
    crafted = card[:below] + "1" * 32000 + "\n" + card[below:]
    started = time.monotonic()
    snap = ebem.parse_snapshot("ebem_variable", REGION_FLANDERS, crafted)
    assert time.monotonic() - started < 1.0
    assert snap == ebem.parse_snapshot("ebem_variable", REGION_FLANDERS, card)


def test_gas_plus_shares_the_pdf_with_its_own_formula() -> None:
    snap = ebem.parse_snapshot("ebem_gas_plus", REGION_FLANDERS, _card(SEPTEMBER))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    # "0,105 ZTP +0,625 7,1161 c EUR/kWh 7,5431 EUR/kWh": the unit typo on the
    # second figure is tolerated.
    assert energy.price == pytest.approx(0.075431)
    assert energy.yearly_fixed_fee == pytest.approx(60.0)
    assert energy.base == pytest.approx(0.00625 * 1.06)
    assert energy.at(61.82) == pytest.approx(0.075431, abs=5e-7)
    assert snap.publication_label == "2026-09"


def test_august_card() -> None:
    energy = ebem.parse_snapshot("ebem_variable", REGION_FLANDERS, _card(AUGUST)).energy
    assert isinstance(energy, IndexedRates)
    # "6,6122 c EUR/kWh" incl. VAT at July's 52,98.
    assert energy.price == pytest.approx(0.066122)
    assert energy.at(52.98) == pytest.approx(0.066122, abs=5e-7)


@pytest.mark.parametrize(
    ("contract", "printed", "restated"),
    [
        # The base, then the factor, ten times off: a formula restated in
        # another unit reads that way.
        ("ebem_variable", "0,105 ZTP +0,675", "0,105 ZTP +0,0675"),
        ("ebem_variable", "0,105 ZTP +0,675", "1,05 ZTP +0,675"),
        # G@S+'s cent figure under "€/kWh" printed in euros.
        ("ebem_gas_plus", "7,5431 €/kWh", "0,075431 €/kWh"),
    ],
)
def test_a_formula_that_misses_the_printed_price_is_refused(
    contract: str, printed: str, restated: str
) -> None:
    """The card states no unit for its formula, so at the previous month's
    index it has to give back the price printed beside it."""
    text = _card(SEPTEMBER)
    energy = ebem.parse_snapshot(contract, REGION_FLANDERS, text).energy
    assert isinstance(energy, IndexedRates)
    assert energy.at(61.82) == pytest.approx(energy.price, abs=5e-7)
    assert text.count(printed) == 1
    with pytest.raises(ExtractorError, match="gives"):
        ebem.parse_snapshot(contract, REGION_FLANDERS, text.replace(printed, restated))


@pytest.mark.parametrize(("printed", "kept"), [("7,6029", True), ("7,6045", False)])
def test_the_formula_check_allows_a_tenth_of_a_percent(printed: str, kept: bool) -> None:
    """7,5961 is right to the fourth decimal; 0,09% off still reads, 0,11%
    off does not. The widest gap on the archive is 0,023%."""
    text = _card(SEPTEMBER).replace("7,5961 c€/kWh", f"{printed} c€/kWh")
    if kept:
        energy = ebem.parse_snapshot("ebem_variable", REGION_FLANDERS, text).energy
        assert isinstance(energy, IndexedRates)
        assert energy.price == pytest.approx(to_float(printed) / 100)
    else:
        with pytest.raises(ExtractorError, match="gives"):
            ebem.parse_snapshot("ebem_variable", REGION_FLANDERS, text)


def test_a_formula_worked_out_in_euros_is_refused() -> None:
    """The formula and all four figures restated in €/kWh give each other
    back, so only the unit of the formula's own figure shows it."""
    printed = "0,105 ZTP +0,675 7,1661 c€/kWh 7,5961 c€/kWh 7,2070 c€/kWh 7,6394 c€/kWh"
    restated = "0,00105 ZTP +0,00675 0,071661 €/kWh 0,075961 €/kWh 0,072070 €/kWh 0,076394 €/kWh"
    text = _card(SEPTEMBER)
    assert text.count(printed) == 1
    with pytest.raises(ExtractorError, match=r"worked out in €/kWh, expected c€/kWh"):
        ebem.parse_snapshot("ebem_variable", REGION_FLANDERS, text.replace(printed, restated))


def test_the_euro_misprint_is_tolerated_on_the_first_figure() -> None:
    """G@S+ prints its second figure under "€/kWh" for c€/kWh. The same slip
    on the first figure, still a figure in cents, reads as the card does."""
    text = _card(SEPTEMBER)
    printed = "7,1161 c€/kWh 7,5431 €/kWh"
    assert text.count(printed) == 1
    misprinted = text.replace(printed, "7,1161 €/kWh 7,5431 €/kWh")
    assert ebem.parse_snapshot("ebem_gas_plus", REGION_FLANDERS, misprinted) == (
        ebem.parse_snapshot("ebem_gas_plus", REGION_FLANDERS, text)
    )


def test_a_card_without_the_previous_months_index_is_refused() -> None:
    text = _card(SEPTEMBER).replace("Vorige maand bedroeg", "Vorige maand was")
    with pytest.raises(ExtractorError, match="previous month's index"):
        ebem.parse_snapshot("ebem_variable", REGION_FLANDERS, text)


def test_the_previous_months_index_is_read_with_a_dot() -> None:
    """The network table prints "17.59" with a dot, so the index may too."""
    card = _card(SEPTEMBER)
    assert card.count("index 61,82.") == 1
    text = card.replace("index 61,82.", "index 61.82.")
    expected = ebem.parse_snapshot("ebem_variable", REGION_FLANDERS, card)
    assert ebem.parse_snapshot("ebem_variable", REGION_FLANDERS, text) == expected


def test_a_card_without_the_product_block_is_refused() -> None:
    text = _card(SEPTEMBER).replace("TARIEFKAART EBEM G@S+", "TARIEFKAART EBEM Webonly")
    with pytest.raises(ExtractorError):
        ebem.parse_snapshot("ebem_gas_plus", REGION_FLANDERS, text)


def test_dso_table() -> None:
    snap = ebem.parse_snapshot("ebem_variable", REGION_FLANDERS, _card(SEPTEMBER))
    assert set(snap.dsos) == FLUVIUS_KEYS
    # "Fluvius Antwerpen 15,68 2,26 83,22 0,91 562,63 0,59 18,92 1,65": fixed
    # before proportional, three tiers, transport in EUR/MWh.
    antwerpen = snap.dsos[DSO_FLUVIUS_ANTWERPEN]
    assert antwerpen.tiers[TIER_T1].fixed_per_year == pytest.approx(15.68)
    assert antwerpen.tiers[TIER_T1].proportional == pytest.approx(0.0226)
    assert antwerpen.tiers[TIER_T2].fixed_per_year == pytest.approx(83.22)
    assert antwerpen.tiers[TIER_T2].proportional == pytest.approx(0.0091)
    assert antwerpen.tiers[TIER_T3].fixed_per_year == pytest.approx(562.63)
    assert antwerpen.tiers[TIER_T3].proportional == pytest.approx(0.0059)
    assert antwerpen.metering_per_year == pytest.approx(18.92)
    assert antwerpen.transport == pytest.approx(0.00165)
    # "Fluvius Halle Vilvoorde 17.59 2,50 ...": a dot for the decimal comma.
    assert snap.dsos[DSO_FLUVIUS_HALLE_VILVOORDE].tiers[TIER_T1].fixed_per_year == (
        pytest.approx(17.59)
    )
    # "Fluvius Imewo 18,61 2,62 98,81 ..." with a 7 under the 2,62: 2,627.
    imewo = snap.dsos[DSO_FLUVIUS_IMEWO]
    assert imewo.tiers[TIER_T1].proportional == pytest.approx(0.02627)
    assert imewo.tiers[TIER_T1].fixed_per_year == pytest.approx(18.61)
    assert imewo.tiers[TIER_T2].fixed_per_year == pytest.approx(98.81)
    # "Fluvius Kempen 16,17 2,12 ...": read as printed, although every other
    # supplier and Fluvius itself print 2,27 (2,27489).
    kempen = snap.dsos[DSO_FLUVIUS_KEMPEN]
    assert kempen.tiers[TIER_T1].proportional == pytest.approx(0.0212)
    assert kempen.tiers[TIER_T1].fixed_per_year == pytest.approx(16.17)


def test_a_figure_printed_whole_takes_no_digit_from_below() -> None:
    """December 2025's 2,45 has nothing under it, and a 2,627 on one line
    is read as it stands."""
    december = ebem.parse_snapshot("ebem_variable", REGION_FLANDERS, _card(DECEMBER_2025))
    imewo = december.dsos[DSO_FLUVIUS_IMEWO]
    assert imewo.tiers[TIER_T1].proportional == pytest.approx(0.0245)
    text = _card(SEPTEMBER)
    assert text.count("Fluvius Imewo 18,61 2,62 98,81") == 1
    whole = text.replace("Fluvius Imewo 18,61 2,62 98,81", "Fluvius Imewo 18,61 2,627 98,81")
    snap = ebem.parse_snapshot("ebem_variable", REGION_FLANDERS, whole)
    assert snap.dsos[DSO_FLUVIUS_IMEWO].tiers[TIER_T1].proportional == pytest.approx(0.02627)


def test_levies_as_printed() -> None:
    snap = ebem.parse_snapshot("ebem_variable", REGION_FLANDERS, _card(SEPTEMBER))
    # "0-12 MWh 1,09286 c EUR/kWh", "12-20.000 MWh 1,18296 c EUR/kWh".
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.0109286)),
        (None, pytest.approx(0.0118296)),
    )
    # "Huishoudelijk: 0,00000 c EUR/kWh".
    assert snap.taxes.energy_contribution == 0.0
    assert snap.taxes.connection_fee == 0.0
    assert snap.taxes.osp_by_caliber is None


def test_the_contribution_row_is_needed_only_before_august_2026() -> None:
    """The law zeroed the levy in August 2026, so a card may drop the row; an
    earlier card without it is a layout change."""
    text = _card(SEPTEMBER).replace("Huishoudelijk:", "x")
    snap = ebem.parse_snapshot("ebem_variable", REGION_FLANDERS, text)
    assert snap.taxes.energy_contribution == 0.0
    with pytest.raises(ExtractorError, match="energy contribution"):
        ebem.parse_snapshot(
            "ebem_variable",
            REGION_FLANDERS,
            _card(DECEMBER_2025).replace("Huishoudelijk:", "x"),
        )


def test_december_2025_card_and_its_split_figure() -> None:
    """ "Fluvius Antwerpen 14,24 2,10 75 ,60 ..." still reads as 75,60."""
    snap = ebem.parse_snapshot("ebem_variable", REGION_FLANDERS, _card(DECEMBER_2025))
    assert snap.publication_label == "2025-12"
    antwerpen = snap.dsos[DSO_FLUVIUS_ANTWERPEN]
    assert antwerpen.tiers[TIER_T2].fixed_per_year == pytest.approx(75.60)
    assert antwerpen.tiers[TIER_T1].proportional == pytest.approx(0.0210)
    assert antwerpen.metering_per_year == pytest.approx(18.56)
    assert snap.taxes.energy_contribution == pytest.approx(0.00105764)
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.0087238)),
        (None, pytest.approx(0.0094309)),
    )


def test_only_flanders() -> None:
    with pytest.raises(ExtractorError):
        ebem.parse_snapshot("ebem_variable", REGION_BRUSSELS, _card(SEPTEMBER))
    assert all(c.regions == {REGION_FLANDERS} for c in ebem.EXTRACTOR.contracts)


def test_parameters_document() -> None:
    values = ebem.parse_parameters(fixture_text("ebem", PARAMETERS, "layout"))["ZTP-RLP0"]
    # "augustus 171,65214 29,2231 augustus 37,52 32,05 61,82".
    assert values["2024-08"] == pytest.approx(37.52)
    assert values["2025-08"] == pytest.approx(32.05)
    assert values["2026-08"] == pytest.approx(61.82)
    assert values["2024-01"] == pytest.approx(29.94)
    # "juni ... juni 34,08 35,66 44,70".
    assert values["2026-06"] == pytest.approx(44.70)
    # "september ... 36,25 31,95 ...................".
    assert "2026-09" not in values
    assert len(values) == 32


def test_october_parameters_document_corrects_the_heading() -> None:
    """From October 2026 the column reads "Argus ZTP-RLP", which the
    simulator's "Geschatte ZTP" table above it must not be taken for."""
    text = fixture_text("ebem", "ebem_parameters_indexen-10-2026.pdf", "layout")
    assert "Argus ZTP-RPL" not in text
    values = ebem.parse_parameters(text)["ZTP-RLP0"]
    # "september 232,04318 34,72795 september 36,25 31,95 75,26".
    assert values["2026-09"] == pytest.approx(75.26)
    assert values["2026-08"] == pytest.approx(61.82)


def test_a_month_not_over_may_have_no_cell_at_all() -> None:
    """December 2025's document left the running year's cell blank where
    later ones print dots."""
    text = fixture_text("ebem", PARAMETERS, "layout")
    assert re.search(r" \.{3,}$", text, re.MULTILINE)
    blank = re.sub(r" \.{3,}$", "", text, flags=re.MULTILINE)
    assert ebem.parse_parameters(blank) == ebem.parse_parameters(text)


def test_a_row_short_of_a_figure_a_later_month_has_is_refused() -> None:
    text = fixture_text("ebem", PARAMETERS, "layout")
    assert text.count(" 44,70\n") == 1
    with pytest.raises(ExtractorError, match="unexpected Argus ZTP-RLP row"):
        ebem.parse_parameters(text.replace(" 44,70\n", "\n"))


def test_parameters_agree_with_the_cards() -> None:
    """Each card's "vorige maand" figure is the parameters' previous month."""
    values = ebem.parse_parameters(fixture_text("ebem", PARAMETERS, "layout"))["ZTP-RLP0"]
    assert "index 61,82" in _card(SEPTEMBER)
    assert values["2026-08"] == pytest.approx(61.82)
    assert "index 52,98" in _card(AUGUST)
    assert values["2026-07"] == pytest.approx(52.98)
    assert "index 29,90" in _card(DECEMBER_2025)
    assert values["2025-11"] == pytest.approx(29.90)


async def test_fetch_takes_the_newest_gas_card() -> None:
    with (
        patch.object(
            ebem, "fetch_text", AsyncMock(return_value=fixture_page("ebem", "tarieven.html"))
        ),
        patch.object(
            ebem, "fetch_pdf_text_layout", AsyncMock(return_value=_card(SEPTEMBER))
        ) as fetched,
    ):
        snap = await ebem.fetch(AsyncMock(), "ebem_gas_plus", REGION_FLANDERS)
    assert fetched.call_args.args[1] == (
        "https://www.ebem.be/media/y3vfcgeh/ebem_tariefkaart-gas-09-2026.pdf"
    )
    assert snap.source_url == fetched.call_args.args[1]


def test_a_listing_name_whose_month_is_no_month_is_skipped() -> None:
    """A name such as "...gas-13-2026.pdf" leaves the other cards readable
    rather than raising out of the listing."""
    page = fixture_page("ebem", "tarieven.html") + (
        '<a href="/media/x/ebem_tariefkaart-gas-13-2026.pdf">x</a>'
        '<a href="/media/x/ebem_tariefkaart-gas-00-2026.pdf">x</a>'
    )
    assert ebem._latest(ebem._gas_cards(page), "gas card") == [
        "https://www.ebem.be/media/y3vfcgeh/ebem_tariefkaart-gas-09-2026.pdf"
    ]


def test_a_listing_of_thousands_of_cards_of_one_month_is_read_in_time() -> None:
    """A megabyte of links took 5 s on the event loop: each was looked up in
    the list of those before it."""
    names = [f"/media/{n:x}/ebem_tariefkaart-gas-12-2026.pdf" for n in range(18_000)]
    page = "".join(f'<a href="{name}">' for name in [*names, names[0]])
    started = time.monotonic()
    cards = ebem._gas_cards(page)
    assert time.monotonic() - started < 1.0
    assert cards == {date(2026, 12, 1): ["https://www.ebem.be" + name for name in names]}


# The announced cards of January 2027, one per product and per kind of
# customer. Their names are made up: EBEM had not given them.
_SPLIT_NAMES = {
    "gas-variabel-huishoudelijk": ("Aardgas Variabel", 6),
    "gas-variabel-kleinzakelijk": ("Aardgas Variabel", 21),
    "g@s-plus-huishoudelijk": ("G@S+", 6),
    "g@s-plus-kleinzakelijk": ("G@S+", 21),
}


def _split_card(title: str, rate: int) -> str:
    """September's card cut down to one product at one VAT rate."""
    text = _card(SEPTEMBER)
    blocks = text[text.index("TARIEFKAART EBEM Aardgas") : text.index("Nettarieven aardgas")]
    first, second = blocks.split("TARIEFKAART EBEM G@S+")
    block = first if title == "Aardgas Variabel" else "TARIEFKAART EBEM G@S+" + second
    block = block.replace("INCL. BTW 6%", f"INCL. BTW {rate}%")
    return block + text[text.index("Nettarieven aardgas") :]


def _split_listing(names: Iterable[str]) -> str:
    links = "".join(
        f'<a href="/media/{number}/ebem_tariefkaart-{name}-10-2026.pdf">x</a>'
        for number, name in enumerate(names)
    )
    electricity = '<a href="/media/e/ebem_tariefkaart-elek-huishoudelijk-11-2026.pdf">x</a>'
    return fixture_page("ebem", "tarieven.html") + links + electricity


async def _split_pdf(_session: object, url: str) -> str:
    name = url.rpartition("/ebem_tariefkaart-")[2].removesuffix("-10-2026.pdf")
    return _split_card(*_SPLIT_NAMES[name])


@pytest.mark.parametrize(
    ("contract", "name"),
    [
        ("ebem_variable", "gas-variabel-huishoudelijk"),
        ("ebem_gas_plus", "g@s-plus-huishoudelijk"),
    ],
)
@pytest.mark.parametrize("turn", range(4))
async def test_a_card_per_product_and_customer_is_told_by_what_it_prints(
    contract: str, name: str, turn: int
) -> None:
    """In whatever order the listing links them, each product is read off
    its own household card."""
    names = [*_SPLIT_NAMES][turn:] + [*_SPLIT_NAMES][:turn]
    with (
        patch.object(ebem, "fetch_text", AsyncMock(return_value=_split_listing(names))),
        patch.object(ebem, "fetch_pdf_text_layout", _split_pdf),
    ):
        snap = await ebem.fetch(AsyncMock(), contract, REGION_FLANDERS)
    assert f"/ebem_tariefkaart-{name}-" in snap.source_url
    assert snap.taxes.card_vat_rate == pytest.approx(0.06)
    expected = ebem.parse_snapshot(contract, REGION_FLANDERS, _card(SEPTEMBER))
    assert (snap.energy, snap.dsos) == (expected.energy, expected.dsos)


@pytest.mark.parametrize(
    ("names", "found"),
    [
        (["gas-variabel-kleinzakelijk", "g@s-plus-huishoudelijk"], "0 of the 2"),
        (["gas-variabel-huishoudelijk"] * 2, "2 of the 2"),
    ],
)
async def test_a_month_without_one_household_card_of_the_product_is_refused(
    names: list[str], found: str
) -> None:
    with (
        patch.object(ebem, "fetch_text", AsyncMock(return_value=_split_listing(names))),
        patch.object(ebem, "fetch_pdf_text_layout", _split_pdf),
        pytest.raises(ExtractorError, match=found),
    ):
        await ebem.fetch(AsyncMock(), "ebem_variable", REGION_FLANDERS)


async def test_a_lone_small_business_card_is_refused() -> None:
    listing = _split_listing(["gas-variabel-kleinzakelijk"])
    with (
        patch.object(ebem, "fetch_text", AsyncMock(return_value=listing)),
        patch.object(ebem, "fetch_pdf_text_layout", _split_pdf),
        pytest.raises(ExtractorError, match="21% VAT, a business's"),
    ):
        await ebem.fetch(AsyncMock(), "ebem_variable", REGION_FLANDERS)


@pytest.mark.parametrize(
    "failure",
    ["HTTP 404 fetching x", "expected a PDF at x, got 0 bytes of something else"],
    ids=["dead link", "empty file"],
)
@pytest.mark.parametrize("turn", range(4))
async def test_another_product_s_broken_card_does_not_hide_the_household_s(
    failure: str, turn: int
) -> None:
    names = [*_SPLIT_NAMES][turn:] + [*_SPLIT_NAMES][:turn]

    async def one_broken(session: object, url: str) -> str:
        if "g@s-plus-huishoudelijk" in url:
            raise ExtractorError(failure)
        return await _split_pdf(session, url)

    with (
        patch.object(ebem, "fetch_text", AsyncMock(return_value=_split_listing(names))),
        patch.object(ebem, "fetch_pdf_text_layout", one_broken),
    ):
        snap = await ebem.fetch(AsyncMock(), "ebem_variable", REGION_FLANDERS)
        assert "gas-variabel-huishoudelijk" in snap.source_url
        # Its own, which the ones that read are not, is told as it failed.
        with pytest.raises(ExtractorError, match=f"^{failure}$"):
            await ebem.fetch(AsyncMock(), "ebem_gas_plus", REGION_FLANDERS)


async def test_the_first_of_several_unread_cards_is_the_failure_told() -> None:
    names = [f"gas-{word}" for word in ("een", "twee", "drie")]
    broken = AsyncMock(side_effect=[ExtractorError(f"HTTP 404 fetching {name}") for name in names])
    with (
        patch.object(ebem, "fetch_text", AsyncMock(return_value=_split_listing(names))),
        patch.object(ebem, "fetch_pdf_text_layout", broken),
        pytest.raises(ExtractorError, match="gas-een"),
    ):
        await ebem.fetch(AsyncMock(), "ebem_variable", REGION_FLANDERS)
    assert broken.await_count == len(names)


async def test_a_card_that_does_not_answer_is_not_a_card_missing() -> None:
    """Which card it was cannot be told, so the month is asked again."""
    down = AsyncMock(side_effect=ExtractorError("HTTP 503 fetching x"))
    with (
        patch.object(ebem, "fetch_text", AsyncMock(return_value=_split_listing(_SPLIT_NAMES))),
        patch.object(ebem, "fetch_pdf_text_layout", down),
        pytest.raises(ExtractorError, match="503"),
    ):
        await ebem.fetch(AsyncMock(), "ebem_variable", REGION_FLANDERS)


async def test_fetch_for_month_resolves_the_card_of_that_month() -> None:
    with (
        patch.object(
            ebem, "fetch_text", AsyncMock(return_value=fixture_page("ebem", "tarieven.html"))
        ),
        patch.object(
            ebem, "fetch_pdf_text_layout", AsyncMock(return_value=_card(AUGUST))
        ) as fetched,
    ):
        snap = await ebem.fetch_for_month(
            AsyncMock(), "ebem_variable", REGION_FLANDERS, date(2026, 8, 1)
        )
    assert snap is not None
    assert snap.valid_until == date(2026, 8, 31)
    assert fetched.call_args.args[1] == (
        "https://www.ebem.be/media/ugwfbd1t/ebem_tariefkaart-gas-08-2026.pdf"
    )


async def test_fetch_for_month_refuses_a_card_for_another_month() -> None:
    with (
        patch.object(
            ebem, "fetch_text", AsyncMock(return_value=fixture_page("ebem", "tarieven.html"))
        ),
        patch.object(ebem, "fetch_pdf_text_layout", AsyncMock(return_value=_card(SEPTEMBER))),
    ):
        assert (
            await ebem.fetch_for_month(
                AsyncMock(), "ebem_variable", REGION_FLANDERS, date(2026, 8, 1)
            )
            is None
        )


async def test_fetch_for_month_skips_the_names_before_2025() -> None:
    """ "gas-10-2024_web2.pdf" is not a card this reads: None, no download."""
    fetched = AsyncMock()
    with (
        patch.object(
            ebem, "fetch_text", AsyncMock(return_value=fixture_page("ebem", "tarieven.html"))
        ),
        patch.object(ebem, "fetch_pdf_text_layout", fetched),
    ):
        assert (
            await ebem.fetch_for_month(
                AsyncMock(), "ebem_variable", REGION_FLANDERS, date(2024, 10, 1)
            )
            is None
        )
    fetched.assert_not_called()


async def test_fetch_for_month_raises_on_a_transient_failure() -> None:
    with (
        patch.object(
            ebem, "fetch_text", AsyncMock(side_effect=ExtractorError("network error fetching x"))
        ),
        pytest.raises(ExtractorError),
    ):
        await ebem.fetch_for_month(AsyncMock(), "ebem_variable", REGION_FLANDERS, date(2026, 8, 1))


async def test_fetch_index_reads_the_linked_parameters_document() -> None:
    with (
        patch.object(
            ebem, "fetch_text", AsyncMock(return_value=fixture_page("ebem", "tarieven.html"))
        ),
        patch.object(
            ebem,
            "fetch_pdf_text_layout",
            AsyncMock(return_value=fixture_text("ebem", PARAMETERS, "layout")),
        ) as fetched,
    ):
        table = await ebem.fetch_index(AsyncMock())
    assert fetched.call_args.args[1] == (
        "https://www.ebem.be/media/v35p3zj2/ebem_parameters_indexen-09-2026.pdf"
    )
    assert table["ZTP-RLP0"]["2026-08"] == pytest.approx(61.82)
