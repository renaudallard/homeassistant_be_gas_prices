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

"""EnergyVision and Brusol gas card extractor, against the 2026 cards."""

from __future__ import annotations

import time
from collections.abc import Iterator
from dataclasses import replace
from datetime import date, datetime
from unittest.mock import AsyncMock, patch

import pytest
from freezegun import freeze_time

from custom_components.be_gas_prices import excise_law, tarbel
from custom_components.be_gas_prices.bill import IndexValue, index_for
from custom_components.be_gas_prices.compare import Quote, candidates
from custom_components.be_gas_prices.compare_table import quote_table
from custom_components.be_gas_prices.const import (
    DSO_FLUVIUS_ANTWERPEN,
    DSO_FLUVIUS_MIDDEN_VLAANDEREN,
    DSO_ORES,
    DSO_RESA,
    DSO_SIBELGA,
    FLUVIUS_KEYS,
    REGION_BRUSSELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
    TIER_T1,
    TIER_T2,
    TIER_T3,
)
from custom_components.be_gas_prices.contract_periods import last_month_sold
from custom_components.be_gas_prices.flow_steps import _contracts_for
from custom_components.be_gas_prices.network_sheet import takes_network_sheet
from custom_components.be_gas_prices.pricing import PricingError, compute_breakdown
from custom_components.be_gas_prices.providers import EXTRACTORS, energyvision
from custom_components.be_gas_prices.providers._pdf import is_transient_fetch_error
from custom_components.be_gas_prices.providers._rates import Contract, FixedRates, IndexedRates
from custom_components.be_gas_prices.providers._resolve import resolve_for_delivery
from custom_components.be_gas_prices.providers.base import ExtractorError, SupplierExtractor
from tests import approx, energyvision_left_brussels, fixture_page, fixture_text

_GSG = "energyvision_gas"
_GS1JVG = "energyvision_gas_1_jaar_vast"
_GGSG = "energyvision_gas_goedkope_groene_stroom"


def _card(name: str) -> str:
    return fixture_text("energyvision", name, "layout")


def test_the_goedkope_groene_stroom_gas_card_reads_as_gsg() -> None:
    """GGSG, November 2026: GSG's card under another title, with no welcome
    credit amount. Price, formula, fee, levies and network read as on GSG's
    card of the same month."""
    ggsg = energyvision.parse_snapshot(_GGSG, REGION_FLANDERS, _card("EV-1126-GGSG-nl.pdf"))
    gsg = energyvision.parse_snapshot(_GSG, REGION_FLANDERS, _card("EV-1126-GSG-nl.pdf"))
    energy = ggsg.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "ZTP-RLP-M"
    assert energy.price == pytest.approx(0.1012)
    assert energy.yearly_fixed_fee == pytest.approx(50.0)
    assert energy.factor == pytest.approx(1.02 * 1.06 / 1000)
    assert energy.base == pytest.approx(4.5 * 1.06 / 1000)
    assert ggsg.publication_label == "2026-11"
    assert ggsg.contract == _GGSG
    assert isinstance(gsg.energy, IndexedRates)
    assert energy.price == gsg.energy.price
    assert energy.at(80.0) == gsg.energy.at(80.0)
    assert ggsg.taxes == gsg.taxes
    assert ggsg.dsos == gsg.dsos


def test_the_walloon_goedkope_groene_stroom_gas_card_is_read() -> None:
    """GGSG, Wallonia, December 2026 (EV-1226-GGSG-WAL-fr): the Walloon GSG
    card's formula, fee and levies under GGSG's name."""
    snap = energyvision.parse_snapshot(_GGSG, REGION_WALLONIA, _card("EV-1226-GGSG-WAL-fr.pdf"))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "ZTP-RLP-M"
    assert energy.price == pytest.approx(0.0897)
    assert energy.yearly_fixed_fee == pytest.approx(70.0)
    assert energy.factor == pytest.approx(1.02 * 1.06 / 1000)
    assert energy.base == pytest.approx(4.5 * 1.06 / 1000)
    assert snap.publication_label == "2026-12"
    assert set(snap.dsos) == {DSO_ORES, DSO_RESA}
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.0109286)),
        (None, pytest.approx(0.0118296)),
    )
    assert snap.taxes.energy_contribution == 0.0
    # Printed ten times the regulated fee, as on the other Walloon cards.
    assert snap.taxes.connection_fee == pytest.approx(0.00075)


def test_variable_card_prints_the_vnr_estimate() -> None:
    snap = energyvision.parse_snapshot(_GSG, REGION_FLANDERS, _card("EV-0926-GSG-nl.pdf"))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "ZTP-RLP-M"
    assert not energy.settled
    # "Fossiel gas – variabel 7,20€cent/kWh", "Vaste vergoeding 50 €/jaar".
    assert energy.price == pytest.approx(0.072)
    assert energy.yearly_fixed_fee == pytest.approx(50.0)
    # "1,02 x ZTP-RLP-M + 4,5 EUR/MWh", excluding VAT, grossed by the 6%.
    assert energy.factor == pytest.approx(1.02 * 1.06 / 1000)
    assert energy.base == pytest.approx(4.5 * 1.06 / 1000)
    # The printed price is the formula at the VNR estimate the parameter
    # document gives beside August (62,209), not at August's realised 61,822.
    assert energy.at(62.209) == pytest.approx(0.0720, abs=5e-5)
    assert energy.at(61.822) == pytest.approx(0.0716, abs=5e-5)
    assert snap.publication_label == "2026-09"
    assert snap.valid_until == date(2026, 9, 30)
    assert snap.taxes.card_vat_rate == pytest.approx(0.06)


def test_crafted_excise_and_levy_lines_are_read_past_in_time() -> None:
    """The excise and Brussels levy patterns once tried every "12.000" or
    "m3/h" of a line, scanning the rest of it again from each: such lines
    beside the real cards took seconds. The cards still read as they do
    alone."""
    card = _card("EV-0926-GSG-nl.pdf")
    brussels = _card("brusol/EV-0926-GSG-BXL-nl.pdf")
    excise = "Verbruik tussen 0 & 12.000 kWh 1,5\nVerbruik " + "12.000 " * 8000 + "\n"
    started = time.monotonic()
    snap = energyvision.parse_snapshot(_GSG, REGION_FLANDERS, excise + card)
    levied = energyvision.parse_snapshot(
        _GSG, REGION_BRUSSELS, brussels + "\n<= " + "m3/h " * 16000 + "\n"
    )
    assert time.monotonic() - started < 1.0
    assert snap == energyvision.parse_snapshot(_GSG, REGION_FLANDERS, card)
    assert levied == energyvision.parse_snapshot(_GSG, REGION_BRUSSELS, brussels)


@pytest.mark.parametrize(
    ("contract", "name", "crafted"),
    [
        (_GSG, "EV-0926-GSG-nl.pdf", "1" * 8000 + "\n"),
        (
            _GS1JVG,
            "EV-0926-GS1JVG-nl.pdf",
            "Verbruik tussen 0 & 12.000 kWh 1," + "1" * 64000 + "\n",
        ),
    ],
    ids=["a run of digits", "an excise rate of many decimals"],
)
def test_long_runs_of_digits_are_read_past_in_time(contract: str, name: str, crafted: str) -> None:
    """The formula pattern once tried every digit of a run as the start of
    its factor, and the excise pattern every count of the first rate's
    decimals, reading the rest of the run or of the line again each time:
    in front of the real cards these took 4,8 s and 9,7 s. The cards
    still read as they do alone."""
    card = _card(name)
    started = time.monotonic()
    snap = energyvision.parse_snapshot(contract, REGION_FLANDERS, crafted + card)
    assert time.monotonic() - started < 1.0
    assert snap == energyvision.parse_snapshot(contract, REGION_FLANDERS, card)


def test_fixed_card() -> None:
    snap = energyvision.parse_snapshot(_GS1JVG, REGION_FLANDERS, _card("EV-0926-GS1JVG-nl.pdf"))
    # "Fossiel gas – vast 7,96€cent/kWh", "Vaste vergoeding 75 €/jaar".
    assert snap.energy == FixedRates(price=approx(0.0796), yearly_fixed_fee=75.0)


def test_flanders_table_and_levies() -> None:
    snap = energyvision.parse_snapshot(_GSG, REGION_FLANDERS, _card("EV-0926-GSG-nl.pdf"))
    assert set(snap.dsos) == FLUVIUS_KEYS
    # "FLUVIUS ANTWERPEN 15,68 2,25641 83,22 0,90569 562,63 0,58608 18,92 0,165"
    antwerpen = snap.dsos[DSO_FLUVIUS_ANTWERPEN]
    assert antwerpen.tiers[TIER_T1].fixed_per_year == pytest.approx(15.68)
    assert antwerpen.tiers[TIER_T1].proportional == pytest.approx(0.0225641)
    assert antwerpen.tiers[TIER_T2].fixed_per_year == pytest.approx(83.22)
    assert antwerpen.tiers[TIER_T2].proportional == pytest.approx(0.0090569)
    assert antwerpen.tiers[TIER_T3].fixed_per_year == pytest.approx(562.63)
    assert antwerpen.tiers[TIER_T3].proportional == pytest.approx(0.0058608)
    assert antwerpen.metering_per_year == pytest.approx(18.92)
    assert antwerpen.transport == pytest.approx(0.00165)
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.0109286)),
        (None, pytest.approx(0.0118296)),
    )
    assert snap.taxes.energy_contribution == 0.0
    assert snap.taxes.connection_fee == 0.0
    assert snap.taxes.osp_by_caliber is None


def test_wallonia_table_is_proportional_first() -> None:
    snap = energyvision.parse_snapshot(_GSG, REGION_WALLONIA, _card("EV-0926-GSG-WAL-fr.pdf"))
    assert set(snap.dsos) == {DSO_ORES, DSO_RESA}
    # "BRABANT WALLON 4,28 31,91 2,20 140,93 1,63 889,48 0,165", the same on
    # all five ORES rows; the CWaPE grid says 4,28944, the card cuts it.
    ores = snap.dsos[DSO_ORES]
    assert ores.tiers[TIER_T1].proportional == pytest.approx(0.0428)
    assert ores.tiers[TIER_T1].fixed_per_year == pytest.approx(31.91)
    assert ores.tiers[TIER_T2].proportional == pytest.approx(0.022)
    assert ores.tiers[TIER_T2].fixed_per_year == pytest.approx(140.93)
    assert ores.tiers[TIER_T3].proportional == pytest.approx(0.0163)
    assert ores.tiers[TIER_T3].fixed_per_year == pytest.approx(889.48)
    assert ores.transport == pytest.approx(0.00165)
    assert ores.metering_per_year == 0.0
    # "TECTEO RESA 4,63 34,59 2,52 122,05 2,24 962,74 0,165"
    resa = snap.dsos[DSO_RESA]
    assert resa.tiers[TIER_T1].proportional == pytest.approx(0.0463)
    assert resa.tiers[TIER_T2].fixed_per_year == pytest.approx(122.05)
    assert snap.energy.price == pytest.approx(0.072)


def test_wallonia_connection_fee_is_read_as_printed() -> None:
    """ "Redevance de raccordement 0,07500 €cent/kWh": ten times the
    regulated 0,0075, a card error kept as printed."""
    taxes = energyvision.parse_snapshot(
        _GSG, REGION_WALLONIA, _card("EV-0926-GSG-WAL-fr.pdf")
    ).taxes
    assert taxes.connection_fee == pytest.approx(0.00075)
    assert taxes.excise_bands == (
        (12000.0, pytest.approx(0.0109286)),
        (None, pytest.approx(0.0118296)),
    )


def test_wallonia_fixed_card_prints_the_electricity_excise() -> None:
    """ "Accise spéciale 4,876 €cent/kWh" in place of the two gas bands is
    not read: the month is priced on the law's excise, or not at all."""
    snap = energyvision.parse_snapshot(_GS1JVG, REGION_WALLONIA, _card("EV-0926-GS1JVG-WAL-fr.pdf"))
    assert snap.energy == FixedRates(price=approx(0.0796), yearly_fixed_fee=75.0)
    assert snap.taxes.excise_bands == ()
    assert snap.taxes.connection_fee == pytest.approx(0.00075)
    billed = resolve_for_delivery(snap, date(2026, 9, 1))
    assert billed.taxes.excise_bands == (
        (12000.0, pytest.approx(0.0109286)),
        (None, pytest.approx(0.0118296)),
    )
    excise_law._HELD.clear()
    tarbel._HELD.clear()
    with pytest.raises(PricingError, match="no gas excise"):
        compute_breakdown(resolve_for_delivery(snap, date(2026, 9, 1)), DSO_ORES, 17_000.0, 0.0796)


def test_a_price_laid_out_with_a_blank_before_its_comma_is_read() -> None:
    """The Walloon fixed card of December 2026 prints "Gaz fossile – fixe
    8 ,50 €cent/kWh"."""
    snap = energyvision.parse_snapshot(_GS1JVG, REGION_WALLONIA, _card("EV-1226-GS1JVG-WAL-fr.pdf"))
    assert snap.energy == FixedRates(price=approx(0.085), yearly_fixed_fee=95.0)
    assert snap.publication_label == "2026-12"
    assert set(snap.dsos) == {DSO_ORES, DSO_RESA}


def test_the_walloon_connection_fee_is_billed_at_the_law() -> None:
    """The card's 0,075 c EUR/kWh is the low-voltage electricity rate; the
    Walloon order of 19 June 2003 sets 0,0075 for gas."""
    snap = energyvision.parse_snapshot(_GS1JVG, REGION_WALLONIA, _card("EV-0926-GS1JVG-WAL-fr.pdf"))
    billed = resolve_for_delivery(snap, date(2026, 9, 1))
    assert billed.taxes.connection_fee == pytest.approx(0.000075)
    # The order has no end: 2027 is billed the same.
    assert resolve_for_delivery(snap, date(2027, 1, 1)).taxes.connection_fee == pytest.approx(
        0.000075
    )


def test_brussels_card_reads_sibelga_and_the_levy() -> None:
    snap = energyvision.parse_snapshot(
        _GSG, REGION_BRUSSELS, _card("brusol/EV-0926-GSG-BXL-nl.pdf")
    )
    assert set(snap.dsos) == {DSO_SIBELGA}
    # "SIBELGA 1,99 15,90 1,45 43,07 0,81 1.001,55 0,165 24,96"
    sibelga = snap.dsos[DSO_SIBELGA]
    assert sibelga.tiers[TIER_T1].proportional == pytest.approx(0.0199)
    assert sibelga.tiers[TIER_T1].fixed_per_year == pytest.approx(15.90)
    assert sibelga.tiers[TIER_T2].proportional == pytest.approx(0.0145)
    assert sibelga.tiers[TIER_T2].fixed_per_year == pytest.approx(43.07)
    assert sibelga.tiers[TIER_T3].proportional == pytest.approx(0.0081)
    assert sibelga.tiers[TIER_T3].fixed_per_year == pytest.approx(1001.55)
    assert sibelga.transport == pytest.approx(0.00165)
    assert sibelga.metering_per_year == pytest.approx(24.96)
    # "<= 10 m3/h 2 3,56": the footnote digit is not the amount.
    assert snap.taxes.osp_by_caliber == {
        "q10_le5000": pytest.approx(3.56),
        "q10_gt5000": pytest.approx(12.59),
        "q16": pytest.approx(30.40),
        "q25": pytest.approx(75.18),
        "q40": pytest.approx(150.35),
        "q65": pytest.approx(376.00),
        "q100": pytest.approx(522.79),
        "q160": pytest.approx(671.36),
        "gt160": pytest.approx(970.41),
    }
    assert snap.energy.price == pytest.approx(0.072)
    assert snap.taxes.connection_fee == 0.0


def test_first_brusol_upload_of_august_has_the_old_levies() -> None:
    snap = energyvision.parse_snapshot(
        _GSG, REGION_BRUSSELS, _card("brusol/2026-07/EV-0826-GSG-BXL-nl.pdf")
    )
    assert snap.publication_label == "2026-08"
    # "Energiebijdrage 0,10577", "Verbruik boven 12.000 kWh 0,96229".
    assert snap.taxes.energy_contribution == pytest.approx(0.0010577)
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.0087238)),
        (None, pytest.approx(0.0096229)),
    )


def test_first_walloon_upload_of_august_prints_the_regulated_fee() -> None:
    snap = energyvision.parse_snapshot(_GSG, REGION_WALLONIA, _card("EV-0826-GSG-WAL-fr.pdf"))
    assert snap.publication_label == "2026-08"
    assert snap.energy.price == pytest.approx(0.0645)
    assert snap.taxes.connection_fee == pytest.approx(0.000075)
    assert snap.taxes.energy_contribution == pytest.approx(0.0010577)
    # "Consommation au-dessus de 12 000 kWh 0,96229"
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.0087238)),
        (None, pytest.approx(0.0096229)),
    )


@pytest.mark.parametrize(
    ("contract", "name"),
    [(_GSG, "EV-0826-GSG-WAL-fr_0.pdf"), (_GS1JVG, "EV-0826-GS1JVG-WAL-fr.pdf")],
)
def test_walloon_card_without_its_connection_fee_is_read(contract: str, name: str) -> None:
    """The August GSG re-upload the history page links and the August fixed
    card print no fee row. The law's fee is billed whatever a card prints,
    so the card still prices its month: an August signing on the fixed
    contract is billed 7,00 c EUR/kWh, not a later month's price."""
    snap = energyvision.parse_snapshot(contract, REGION_WALLONIA, _card(name))
    assert snap.publication_label == "2026-08"
    assert snap.taxes.connection_fee == 0.0
    billed = resolve_for_delivery(snap, date(2026, 8, 1))
    assert billed.taxes.connection_fee == pytest.approx(0.000075)
    if contract == _GS1JVG:
        assert snap.energy == FixedRates(price=approx(0.07), yearly_fixed_fee=75.0)


def test_a_card_from_before_the_transport_column_gives_its_energy_leg() -> None:
    """January 2026's fixed card prints no transport column, so no DSO row
    reads, but "ligt vast voor 1 jaar" at 3,94: a contract signed on it is
    priced on that, and a later card's table is refused when it fails."""
    text = _card("EV-0126-GS1JVG-nl.pdf")
    snap = energyvision.parse_snapshot("energyvision_gas_1_jaar_vast", REGION_FLANDERS, text)
    assert snap.energy == FixedRates(price=approx(0.0394), yearly_fixed_fee=75.0)
    assert snap.publication_label == "2026-01"
    assert snap.dsos == {}
    september = _card("EV-0926-GS1JVG-nl.pdf").replace("Vlaams Gewest", "x")
    with pytest.raises(ExtractorError, match="DSO rows not found"):
        energyvision.parse_snapshot("energyvision_gas_1_jaar_vast", REGION_FLANDERS, september)


def test_card_of_the_other_product_is_refused() -> None:
    with pytest.raises(ExtractorError):
        energyvision.parse_snapshot(_GS1JVG, REGION_FLANDERS, _card("EV-0926-GSG-nl.pdf"))
    with pytest.raises(ExtractorError):
        energyvision.parse_snapshot(_GSG, REGION_FLANDERS, _card("EV-0926-GS1JVG-nl.pdf"))


def test_card_of_another_region_is_refused() -> None:
    with pytest.raises(ExtractorError):
        energyvision.parse_snapshot(_GSG, REGION_WALLONIA, _card("EV-0926-GSG-nl.pdf"))
    with pytest.raises(ExtractorError):
        energyvision.parse_snapshot(_GS1JVG, REGION_BRUSSELS, _card("EV-0926-GS1JVG-nl.pdf"))


_EV_FILES = "https://www.energyvision.be/sites/default/files/inline-files/"
_BRUSOL_PAGE = (
    "https://www.brusol.be/nl/elektriciteit-en-gas/schrijf-je-in-voor-goedkope-stroom-van-brusol"
)
_SEPTEMBER = datetime(2026, 9, 15, 10)


@pytest.mark.parametrize(
    ("page", "url", "card", "month"),
    [
        (
            "brusol/signup-goedkope-stroom-nl.html",
            "https://www.brusol.be/sites/default/files/2026-08/EV-0926-GSG-BXL-nl.pdf",
            "brusol/EV-0926-GSG-BXL-nl.pdf",
            "2026-09",
        ),
        # The October page ends the card's href in a space.
        (
            "brusol/signup-goedkope-stroom-nl-2026-10.html",
            "https://www.brusol.be/sites/default/files/2026-09/EV-1026-GSG-BXL-nl.pdf",
            "brusol/EV-1026-GSG-BXL-nl.pdf",
            "2026-10",
        ),
    ],
)
async def test_fetch_reads_the_card_brusols_page_links(
    page: str, url: str, card: str, month: str
) -> None:
    listing = AsyncMock(return_value=fixture_page("energyvision", page))
    fetched = AsyncMock(return_value=_card(card))
    with (
        freeze_time(f"{month}-15 10:00:00"),
        patch.object(energyvision, "fetch_text", listing),
        patch.object(energyvision, "fetch_pdf_text_layout", fetched),
    ):
        snap = await energyvision.fetch(AsyncMock(), _GSG, REGION_BRUSSELS)
    assert listing.call_args.args[1] == _BRUSOL_PAGE
    assert fetched.call_args.args[1] == url
    assert snap.source_url == url
    assert snap.publication_label == month


async def test_a_brusol_link_off_its_own_site_is_passed_over() -> None:
    """Links to a newer card on other hosts, plain http and the household's
    network among them, as a page someone else wrote could give: the card
    Brusol links on its own site is the one read."""
    files = "/sites/default/files/2026-11/EV-1226-GSG-BXL-nl.pdf"
    elsewhere = "".join(
        f'<a href="{host}{files}">tariefkaart</a>'
        for host in (
            "http://192.168.1.1",
            "http://www.brusol.be",
            "https://www.brusol.be.example.com",
            "https://www.example.com",
        )
    )
    page = fixture_page("energyvision", "brusol/signup-goedkope-stroom-nl.html")
    fetched = AsyncMock(return_value=_card("brusol/EV-0926-GSG-BXL-nl.pdf"))
    with (
        freeze_time("2026-09-15 10:00:00"),
        patch.object(energyvision, "fetch_text", AsyncMock(return_value=elsewhere + page)),
        patch.object(energyvision, "fetch_pdf_text_layout", fetched),
    ):
        snap = await energyvision.fetch(AsyncMock(), _GSG, REGION_BRUSSELS)
    assert [call.args[1] for call in fetched.call_args_list] == [
        "https://www.brusol.be/sites/default/files/2026-08/EV-0926-GSG-BXL-nl.pdf"
    ]
    assert snap.publication_label == "2026-09"


# An href holding nothing but card names, 128 kB of them: the patterns that
# read an href and the name in it in one go read on to the closing quote
# again from every name, 15 s for the card's and 10 s for the document's.
def _href_of_names(name: str) -> str:
    return '<a href="/sites/default/files/' + name * (128 * 1024 // len(name)) + '">x</a>'


def test_an_href_of_card_names_is_read_past_in_time() -> None:
    page = fixture_page("energyvision", "brusol/signup-goedkope-stroom-nl.html")
    asked = energyvision._CONTRACTS_BY_ID[_GSG], "BXL-nl", _BRUSOL_PAGE
    started = time.monotonic()
    linked = energyvision._linked_card(_href_of_names("EV-0926-GSG-BXL-nl") + page, *asked)
    assert time.monotonic() - started < 1.0
    assert linked == energyvision._linked_card(page, *asked)
    assert linked == (
        "https://www.brusol.be/sites/default/files/2026-08/EV-0926-GSG-BXL-nl.pdf",
        date(2026, 9, 1),
    )


@pytest.mark.parametrize(
    ("uploaded", "read", "month"),
    [
        # November's card had sat in the 2026-10 folder since 30 October.
        (
            "https://www.brusol.be/sites/default/files/2026-10/EV-1126-GSG-BXL-nl.pdf",
            "https://www.brusol.be/sites/default/files/2026-10/EV-1126-GSG-BXL-nl.pdf",
            "2026-11",
        ),
        # Not uploaded yet: the card the page links.
        (
            None,
            "https://www.brusol.be/sites/default/files/2026-09/EV-1026-GSG-BXL-nl.pdf",
            "2026-10",
        ),
    ],
)
async def test_a_brusol_page_lagging_the_upload_is_read_past(
    uploaded: str | None, read: str, month: str
) -> None:
    """On 3 November 2026 Brusol's page still linked October's card, filed
    in 2026-09, while November's was in the 2026-10 folder. The fetch looks
    where this month's card would be filed before it takes the linked one."""
    cards = {
        "https://www.brusol.be/sites/default/files/2026-09/EV-1026-GSG-BXL-nl.pdf": (
            "brusol/EV-1026-GSG-BXL-nl.pdf"
        ),
    }
    if uploaded is not None:
        cards[uploaded] = "brusol/EV-1126-GSG-BXL-nl.pdf"
    asked: list[str] = []

    async def text(_session: object, url: str) -> str:
        asked.append(url)
        if url not in cards:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        return _card(cards[url])

    listing = AsyncMock(
        return_value=fixture_page("energyvision", "brusol/signup-goedkope-stroom-nl-2026-10.html")
    )
    with (
        freeze_time(datetime(2026, 11, 3, 8)),
        patch.object(energyvision, "fetch_text", listing),
        patch.object(energyvision, "fetch_pdf_text_layout", text),
    ):
        snap = await energyvision.fetch(AsyncMock(), _GSG, REGION_BRUSSELS)
    assert asked[0] == "https://www.brusol.be/sites/default/files/2026-11/EV-1126-GSG-BXL-nl.pdf"
    assert asked[-1] == read
    assert snap.source_url == read
    assert snap.publication_label == month


def _uploads(*names: str, down: str = "", root: str = _EV_FILES) -> AsyncMock:
    """A HEAD answering for the EnergyVision files ``names``, each with a
    Last-Modified of its own, failing for ``down`` as a site that is down
    fails, and 404 for any other. A name is the part of the URL after
    ``root``."""

    def head(_session: object, url: str) -> str:
        name = url.removeprefix(root)
        if name == down:
            raise ExtractorError(f"network error fetching {url}: reset")
        if name not in names:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        return f"stamp of {name}"

    return AsyncMock(side_effect=head)


def _asked(head: AsyncMock) -> list[str]:
    return [call.args[1].removeprefix(_EV_FILES) for call in head.call_args_list]


@pytest.mark.parametrize(
    ("contract", "region", "name"),
    [
        (_GSG, REGION_FLANDERS, "EV-0926-GSG-nl.pdf"),
        (_GSG, REGION_WALLONIA, "EV-0926-GSG-WAL-fr.pdf"),
        (_GS1JVG, REGION_FLANDERS, "EV-0926-GS1JVG-nl.pdf"),
        (_GS1JVG, REGION_WALLONIA, "EV-0926-GS1JVG-WAL-fr.pdf"),
    ],
)
async def test_fetch_finds_the_card_by_its_name(contract: str, region: str, name: str) -> None:
    """The listing links no card since 30 October 2026: its script asks for
    the month's name and the first two uploads after it, as the fetch does."""
    head = _uploads(name)
    fetched = AsyncMock(return_value=_card(name))
    with (
        freeze_time(_SEPTEMBER),
        patch.object(energyvision, "head_or_raise", head),
        patch.object(energyvision, "fetch_pdf_text_layout", fetched),
    ):
        snap = await energyvision.fetch(AsyncMock(), contract, region)
    stem = name.removesuffix(".pdf")
    assert _asked(head) == [name, f"{stem}_0.pdf", f"{stem}_1.pdf"]
    assert fetched.call_args.args[1] == _EV_FILES + name
    assert snap.source_url == _EV_FILES + name
    assert snap.publication_label == "2026-09"


@pytest.mark.parametrize(
    ("uploaded", "read", "asked"),
    [
        # Each upload after the first in turn, up to the first one missing.
        (("", "_0", "_1", "_2"), "_2", ("", "_0", "_1", "_2", "_3")),
        # A missing _0 is passed over, as the listing's script passes it.
        (("", "_1"), "_1", ("", "_0", "_1", "_2")),
        # A missing _1 ends the walk, whatever was uploaded after it.
        (("", "_0", "_2"), "_0", ("", "_0", "_1")),
        # No further than _9, the script's limit.
        (
            ("", *(f"_{n}" for n in range(11))),
            "_9",
            ("", *(f"_{n}" for n in range(10))),
        ),
    ],
)
async def test_fetch_reads_the_newest_upload(
    uploaded: tuple[str, ...], read: str, asked: tuple[str, ...]
) -> None:
    stem = "EV-0926-GSG-nl"
    head = _uploads(*(f"{stem}{suffix}.pdf" for suffix in uploaded))
    fetched = AsyncMock(return_value=_card(f"{stem}.pdf"))
    with (
        freeze_time(_SEPTEMBER),
        patch.object(energyvision, "head_or_raise", head),
        patch.object(energyvision, "fetch_pdf_text_layout", fetched),
    ):
        await energyvision.fetch(AsyncMock(), _GSG, REGION_FLANDERS)
    assert _asked(head) == [f"{stem}{suffix}.pdf" for suffix in asked]
    assert fetched.call_args.args[1] == f"{_EV_FILES}{stem}{read}.pdf"


async def test_fetch_reads_last_months_card_until_this_months_is_up() -> None:
    """Half past midnight on 1 October in Brussels, still 30 September in
    UTC: the month asked first is Home Assistant's. Each month is asked in
    inline-files, then in its upload folders."""
    head = _uploads("EV-0926-GSG-nl.pdf")
    folders = "https://www.energyvision.be/sites/default/files/"
    fetched = AsyncMock(return_value=_card("EV-0926-GSG-nl.pdf"))
    with (
        freeze_time(datetime(2026, 9, 30, 22, 30)),
        patch.object(energyvision, "head_or_raise", head),
        patch.object(energyvision, "fetch_pdf_text_layout", fetched),
    ):
        snap = await energyvision.fetch(AsyncMock(), _GSG, REGION_FLANDERS)
    october = [
        f"{where}EV-1026-GSG-nl{suffix}.pdf"
        for where in ("", f"{folders}2026-10/", f"{folders}2026-09/")
        for suffix in ("", "_0", "_1")
    ]
    assert _asked(head) == [
        *october,
        "EV-0926-GSG-nl.pdf",
        "EV-0926-GSG-nl_0.pdf",
        "EV-0926-GSG-nl_1.pdf",
    ]
    assert snap.publication_label == "2026-09"


async def test_fetch_without_a_card_this_month_or_the_month_before() -> None:
    fetched = AsyncMock()
    with (
        freeze_time(_SEPTEMBER),
        patch.object(energyvision, "head_or_raise", _uploads("EV-0726-GSG-nl.pdf")),
        patch.object(energyvision, "fetch_pdf_text_layout", fetched),
        pytest.raises(ExtractorError, match="no GSG nl card for 2026-09 or the month before"),
    ):
        await energyvision.fetch(AsyncMock(), _GSG, REGION_FLANDERS)
    fetched.assert_not_called()


async def test_fetch_raises_when_the_site_does_not_answer() -> None:
    """A name that fails for another reason than not being there is no
    month without a card: the fetch is tried again."""
    fetched = AsyncMock()
    with (
        freeze_time(_SEPTEMBER),
        patch.object(
            energyvision,
            "head_or_raise",
            _uploads("EV-0926-GSG-nl.pdf", down="EV-0926-GSG-nl_0.pdf"),
        ),
        patch.object(energyvision, "fetch_pdf_text_layout", fetched),
        pytest.raises(ExtractorError) as err,
    ):
        await energyvision.fetch(AsyncMock(), _GSG, REGION_FLANDERS)
    assert is_transient_fetch_error(str(err.value))
    fetched.assert_not_called()


async def test_probe_follows_the_current_card() -> None:
    """The listing's ETag no longer moves with a card: the key is the
    current card's name and Last-Modified, which a card uploaded again
    moves, and None when the site does not answer."""
    probed = AsyncMock(), _GSG, REGION_FLANDERS
    plain = "EV-0926-GSG-nl.pdf"
    with freeze_time(_SEPTEMBER):
        with patch.object(energyvision, "head_or_raise", _uploads(plain)):
            first = await energyvision.probe(*probed)
        with patch.object(energyvision, "head_or_raise", _uploads(plain, "EV-0926-GSG-nl_0.pdf")):
            again = await energyvision.probe(*probed)
        with patch.object(
            energyvision, "head_or_raise", _uploads(plain, down="EV-0926-GSG-nl_0.pdf")
        ):
            down = await energyvision.probe(*probed)
    assert first == f"{_EV_FILES}{plain} stamp of {plain}"
    assert again == f"{_EV_FILES}EV-0926-GSG-nl_0.pdf stamp of EV-0926-GSG-nl_0.pdf"
    assert down is None


async def test_the_probe_asks_where_the_listing_s_script_stops() -> None:
    """Each version in the first place that holds it, as the script finds
    it, and the second version in both upload folders: every upload is
    asked only for the card in force on a day."""
    head = _uploads("2026-12/EV-1226-GS1JVG-nl.pdf", root=_FILES)
    with freeze_time(datetime(2026, 12, 3, 10)), patch.object(energyvision, "head_or_raise", head):
        key = await energyvision.probe(AsyncMock(), _GS1JVG, REGION_FLANDERS)
    assert key == f"{_FILES}2026-12/EV-1226-GS1JVG-nl.pdf stamp of 2026-12/EV-1226-GS1JVG-nl.pdf"
    assert [call.args[1].removeprefix(_FILES) for call in head.call_args_list] == [
        "2026-12/EV-1226-GS1JVG-nl.pdf",
        "2026-12/EV-1226-GS1JVG-nl_0.pdf",
        "2026-12/EV-1226-GS1JVG-nl_1.pdf",
        "2026-12/EV-1226-GS1JVG-nl-2.pdf",
        "2026-11/EV-1226-GS1JVG-nl-2.pdf",
    ]


async def test_brussels_probe_heads_brusols_page() -> None:
    head = AsyncMock(return_value=None)
    with patch.object(energyvision, "head_freshness_key", head):
        assert await energyvision.probe(AsyncMock(), _GSG, REGION_BRUSSELS) is None
    assert head.call_args.args[1] == _BRUSOL_PAGE


async def test_fetch_for_month_builds_the_plain_name() -> None:
    fetched = AsyncMock(return_value=_card("EV-0826-GSG-WAL-fr.pdf"))
    with (
        patch.object(energyvision, "head_or_raise", _uploads("EV-0826-GSG-WAL-fr.pdf")),
        patch.object(energyvision, "fetch_pdf_text_layout", fetched),
    ):
        snap = await energyvision.fetch_for_month(
            AsyncMock(), _GSG, REGION_WALLONIA, date(2026, 8, 1)
        )
    assert snap is not None
    assert snap.valid_until == date(2026, 8, 31)
    assert fetched.call_args.args[1] == (
        "https://www.energyvision.be/sites/default/files/inline-files/EV-0826-GSG-WAL-fr.pdf"
    )


async def test_fetch_for_month_tries_both_brusol_upload_folders() -> None:
    fetched = AsyncMock(
        side_effect=[
            ExtractorError("HTTP 404 fetching x"),
            _card("brusol/2026-07/EV-0826-GSG-BXL-nl.pdf"),
        ]
    )
    with patch.object(energyvision, "fetch_pdf_text_layout", fetched):
        snap = await energyvision.fetch_for_month(
            AsyncMock(), _GSG, REGION_BRUSSELS, date(2026, 8, 1)
        )
    assert snap is not None
    assert snap.publication_label == "2026-08"
    assert [call.args[1] for call in fetched.call_args_list] == [
        "https://www.brusol.be/sites/default/files/2026-08/EV-0826-GSG-BXL-nl.pdf",
        "https://www.brusol.be/sites/default/files/2026-07/EV-0826-GSG-BXL-nl.pdf",
    ]


def test_from_november_2026_a_card_is_asked_in_the_upload_folders_first() -> None:
    """EnergyVision's listing has asked the delivery month's upload folder,
    then the month before's, then inline-files since its script of 2
    November 2026, and from its script of 16 November a later version in
    the upload folders alone. The months before were sold off inline-files,
    under the name the script lists where it is not the card's own, and the
    folders also hold their drafts, so they are asked there only where
    inline-files has none."""
    contract = energyvision._CONTRACTS_BY_ID[_GSG]
    card = contract.cards[REGION_FLANDERS]
    files = "https://www.energyvision.be/sites/default/files/"
    assert energyvision._places(contract, card, date(2026, 11, 1)) == (
        (
            f"{files}2026-11/EV-1126-GSG-nl.pdf",
            f"{files}2026-10/EV-1126-GSG-nl.pdf",
            f"{files}inline-files/EV-1126-GSG-nl.pdf",
        ),
    )
    assert energyvision._places(contract, card, date(2026, 11, 1), 2) == (
        (f"{files}2026-11/EV-1126-GSG-nl-2.pdf", f"{files}2026-10/EV-1126-GSG-nl-2.pdf"),
    )
    assert energyvision._places(contract, card, date(2026, 10, 1)) == (
        (f"{files}inline-files/EV-1026-GSG-nl.pdf",),
        (f"{files}2026-10/EV-1026-GSG-nl.pdf", f"{files}2026-09/EV-1026-GSG-nl.pdf"),
    )
    assert energyvision._places(contract, card, date(2026, 10, 1), 2) == ()
    assert energyvision._places(contract, card, date(2026, 1, 1))[0] == (
        f"{files}inline-files/EV-0126-GSG-nl.pdf",
        f"{files}inline-files/EV-0126-GSG-nl%20PDF.pdf",
    )
    brusol = contract.cards[REGION_BRUSSELS]
    assert energyvision._places(contract, brusol, date(2026, 11, 1), 2) == ()


@pytest.mark.parametrize(
    ("contract", "region", "name", "fee", "stated"),
    [
        (_GSG, REGION_FLANDERS, "EV-0127-GSG-nl.pdf", 50.0, None),
        (_GSG, REGION_WALLONIA, "EV-0127-GSG-fr.pdf", 70.0, None),
        (_GGSG, REGION_FLANDERS, "EV-0127-GGSG-nl.pdf", 50.0, 0.06),
        (_GGSG, REGION_WALLONIA, "EV-0127-GGSG-WAL-fr.pdf", 70.0, 0.06),
    ],
)
def test_the_january_2027_cards_are_read(
    contract: str, region: str, name: str, fee: float, stated: float | None
) -> None:
    """Every card of January 2027 prints the three regions' tables and names
    the index "M ZTP rek gem EOD EEX". Goedkope stroom's print their price
    and fee side by side, the formula broken up by the column beside it, and
    no VAT rate: the formula is grossed at a household's."""
    snap = energyvision.parse_snapshot(contract, region, _card(name))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "M ZTP rek gem EOD EEX"
    assert energy.formula == "1,02 x M ZTP rek gem EOD EEX + 4,5 EUR/MWh"
    assert energy.price == pytest.approx(0.0698)
    assert energy.yearly_fixed_fee == pytest.approx(fee)
    assert energy.factor == pytest.approx(1.02 * 1.06 / 1000)
    assert energy.base == pytest.approx(4.5 * 1.06 / 1000)
    assert energy.vat_grossed == (("factor", "base") if stated is None else ())
    # The regulator's estimate Frank's cards of the month stand on, 60,1009.
    assert round(energy.at(60.1009), 4) == pytest.approx(energy.price)
    assert snap.publication_label == "2027-01"
    assert snap.valid_until == date(2027, 1, 31)
    assert snap.taxes.card_vat_rate == stated
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.0109286)),
        (None, pytest.approx(0.0118296)),
    )
    assert snap.taxes.energy_contribution == 0.0
    assert snap.taxes.osp_by_caliber is None
    if region == REGION_FLANDERS:
        assert set(snap.dsos) == set(FLUVIUS_KEYS)
        assert snap.taxes.connection_fee == 0.0
        midden = snap.dsos[DSO_FLUVIUS_MIDDEN_VLAANDEREN]
        assert midden.metering_per_year == pytest.approx(19.59)
        assert midden.transport == pytest.approx(0.001484)
        assert midden.tiers[TIER_T1].fixed_per_year == pytest.approx(15.43)
        assert midden.tiers[TIER_T1].proportional == pytest.approx(0.0223983)
        assert midden.tiers[TIER_T2].fixed_per_year == pytest.approx(81.97)
        assert midden.tiers[TIER_T2].proportional == pytest.approx(0.0090945)
        assert midden.tiers[TIER_T3].fixed_per_year == pytest.approx(554.16)
        assert midden.tiers[TIER_T3].proportional == pytest.approx(0.0059466)
        return
    assert set(snap.dsos) == {DSO_ORES, DSO_RESA}
    # As printed, ten times the law's, which is what is billed.
    assert snap.taxes.connection_fee == pytest.approx(0.00075)
    ores, resa = snap.dsos[DSO_ORES], snap.dsos[DSO_RESA]
    assert (ores.metering_per_year, ores.transport) == (0.0, pytest.approx(0.00148))
    assert ores.tiers[TIER_T1].fixed_per_year == pytest.approx(33.97)
    assert ores.tiers[TIER_T1].proportional == pytest.approx(0.0466)
    assert ores.tiers[TIER_T2].fixed_per_year == pytest.approx(152.71)
    assert ores.tiers[TIER_T2].proportional == pytest.approx(0.0238)
    assert resa.tiers[TIER_T1].fixed_per_year == pytest.approx(35.21)
    assert resa.tiers[TIER_T3].proportional == pytest.approx(0.0252)


@pytest.mark.parametrize(
    ("contract", "region", "name"),
    [
        (_GSG, REGION_WALLONIA, "EV-0127-GSG-nl.pdf"),
        (_GSG, REGION_BRUSSELS, "EV-0127-GSG-nl.pdf"),
        (_GGSG, REGION_FLANDERS, "EV-0127-GSG-nl.pdf"),
        (_GS1JVG, REGION_FLANDERS, "EV-0127-GSG-nl.pdf"),
        (_GSG, REGION_FLANDERS, "EV-0127-GSG-fr.pdf"),
        (_GSG, REGION_BRUSSELS, "EV-0127-GSG-fr.pdf"),
        (_GSG, REGION_FLANDERS, "EV-0127-GGSG-nl.pdf"),
        (_GGSG, REGION_FLANDERS, "EV-0127-GGSG-WAL-fr.pdf"),
    ],
)
def test_a_january_2027_card_is_read_for_its_own_product_and_region(
    contract: str, region: str, name: str
) -> None:
    """Each card carries every region's tables, so read for another region it
    would bill that region's network under this one's fee."""
    with pytest.raises(ExtractorError, match="the card is"):
        energyvision.parse_snapshot(contract, region, _card(name))


def test_a_one_year_fixed_card_in_the_january_2027_layout() -> None:
    """Made up: the fixed gas card of January 2027 was not out on 31
    December. Its price row and title are the ones of that month's
    electricity cards ("Goedkope Stroom / 3 jaar vast")."""
    text = _card("EV-0127-GSG-nl.pdf")
    made = text.replace("nergieprijs - variabel", "nergieprijs - vast").replace(
        "Goedkope stroom – Gas", "Goedkope Stroom\n1 jaar vast"
    )
    snap = energyvision.parse_snapshot(_GS1JVG, REGION_FLANDERS, made)
    assert snap.energy == FixedRates(price=approx(0.0698), yearly_fixed_fee=approx(50.0))
    # The variable card's price under the fixed one's title.
    with pytest.raises(ExtractorError, match="variabel"):
        energyvision.parse_snapshot(
            _GS1JVG, REGION_FLANDERS, made.replace("nergieprijs - vast", "nergieprijs - variabel")
        )


@pytest.mark.parametrize(
    ("contract", "read"),
    [(_GSG, "EV-0127-GSG-fr.pdf"), (_GGSG, "EV-0127-GGSG-WAL-fr.pdf")],
)
async def test_the_french_card_of_january_2027_is_found_under_its_new_name(
    contract: str, read: str
) -> None:
    """GSG's French card dropped the WAL of its name in January 2027, GGSG's
    did not: December's, still under the old name, is passed over for it,
    by the running month's fetch and by the closed month's."""
    files = "https://www.energyvision.be/sites/default/files/"
    december = "2026-11/EV-1226-GSG-WAL-fr.pdf"
    head = _uploads(december, f"2026-12/{read}", root=files)

    async def modified(session: object, url: str) -> str:
        await head(session, url)
        return "Thu, 31 Dec 2026 12:28:55 GMT"

    with (
        patch.object(energyvision, "head_or_raise", modified),
        patch.object(energyvision, "later_in_force", AsyncMock(return_value=[])),
        patch.object(
            energyvision, "fetch_pdf_text_layout", AsyncMock(side_effect=lambda _s, _u: _card(read))
        ),
    ):
        with freeze_time(datetime(2027, 1, 2, 8)):
            snap = await energyvision.fetch(AsyncMock(), contract, REGION_WALLONIA)
        with freeze_time(datetime(2027, 2, 2, 8)):
            closed = await energyvision.fetch_for_month(
                AsyncMock(), contract, REGION_WALLONIA, date(2027, 1, 1)
            )
    assert snap.source_url == f"{files}2026-12/{read}"
    assert snap.publication_label == "2027-01"
    assert closed == snap


def test_a_walloon_card_is_asked_under_its_region_s_name_first() -> None:
    """The French card of both names is every region's, the WAL one Wallonia's
    own, and up to December 2026 there is no other."""
    card = energyvision._WALLONIA_CARD
    asked = [c.token for c in energyvision.cards_for(card, date(2027, 1, 1))]
    assert asked == ["WAL-fr", "fr"]
    assert energyvision.cards_for(card, date(2026, 12, 1)) == (card,)
    assert energyvision.cards_for(energyvision._FLANDERS_CARD, date(2027, 1, 1)) == (
        energyvision._FLANDERS_CARD,
    )


async def test_ggsg_s_october_card_is_read_from_the_upload_folder_it_sits_in() -> None:
    """Goedkope groene stroom's gas card of October 2026 is in 2026-09
    alone: inline-files answers 404 for it. The card asked is GGSG's own."""
    files = "https://www.energyvision.be/sites/default/files/"
    folder = "2026-09/EV-1026-GGSG-nl.pdf"
    read: list[str] = []

    async def text(_session: object, url: str) -> str:
        read.append(url)
        if url != files + folder:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        return _card("EV-1026-GGSG-nl.pdf")

    with (
        patch.object(energyvision, "head_or_raise", _uploads(folder, root=files)),
        patch.object(energyvision, "fetch_pdf_text_layout", text),
    ):
        snap = await energyvision.fetch_for_month(
            AsyncMock(),
            "energyvision_gas_goedkope_groene_stroom",
            REGION_FLANDERS,
            date(2026, 10, 1),
        )
    assert snap is not None and snap.publication_label == "2026-10"
    assert read == [f"{files}{folder}"]


async def test_a_november_card_in_an_upload_folder_alone_is_read() -> None:
    """The November cards sit in the upload folders as well as in
    inline-files, and on 3 November 2026 the inline copy of one of them, the
    Flemish 1.800 kWh electricity card, was gone. A card filed in its upload
    folder alone is still found, now and once its month is past."""
    files = "https://www.energyvision.be/sites/default/files/"
    folder = "2026-10/EV-1126-GSG-nl.pdf"
    head = _uploads(folder, root=files)
    read: list[str] = []

    async def text(_session: object, url: str) -> str:
        if url != files + folder:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        read.append(url)
        return _card("EV-1126-GSG-nl.pdf")

    with (
        patch.object(energyvision, "head_or_raise", head),
        patch.object(energyvision, "fetch_pdf_text_layout", text),
    ):
        with freeze_time(datetime(2026, 11, 3, 11)):
            current = await energyvision.fetch(AsyncMock(), _GSG, REGION_FLANDERS)
        with freeze_time(datetime(2026, 12, 10, 11)):
            past = await energyvision.fetch_for_month(
                AsyncMock(), _GSG, REGION_FLANDERS, date(2026, 11, 1)
            )
    assert current.publication_label == "2026-11"
    assert past is not None and past.publication_label == "2026-11"
    assert read == [files + folder, files + folder]


async def test_a_brusol_lookup_that_fails_falls_back_to_the_linked_card() -> None:
    """A site that does not answer for this month's folder is no reason to
    lose the card the page links."""
    linked = "https://www.brusol.be/sites/default/files/2026-09/EV-1026-GSG-BXL-nl.pdf"

    async def text(_session: object, url: str) -> str:
        if url != linked:
            raise ExtractorError(f"network error fetching {url}: timeout")
        return _card("brusol/EV-1026-GSG-BXL-nl.pdf")

    listing = AsyncMock(
        return_value=fixture_page("energyvision", "brusol/signup-goedkope-stroom-nl-2026-10.html")
    )
    with (
        freeze_time(datetime(2026, 11, 3, 8)),
        patch.object(energyvision, "fetch_text", listing),
        patch.object(energyvision, "fetch_pdf_text_layout", text),
    ):
        snap = await energyvision.fetch(AsyncMock(), _GSG, REGION_BRUSSELS)
    assert snap.source_url == linked
    assert snap.publication_label == "2026-10"


@pytest.mark.parametrize("filed", [True, False])
async def test_a_brusol_page_linking_no_dutch_card_reads_the_filed_one(filed: bool) -> None:
    """On 2 December 2026 Brusol's Dutch page linked December's card in
    English alone, while the Dutch one sat in its 2026-11 folder. The fetch
    reads it there, and fails as before where nothing is filed."""
    december = "https://www.brusol.be/sites/default/files/2026-11/EV-1226-GSG-BXL-nl.pdf"
    asked: list[str] = []

    async def text(_session: object, url: str) -> str:
        asked.append(url)
        if url != december or not filed:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        return _card("brusol/EV-1226-GSG-BXL-nl.pdf")

    listing = AsyncMock(
        return_value=fixture_page("energyvision", "brusol/signup-goedkope-stroom-nl-2026-12.html")
    )
    with (
        freeze_time(datetime(2026, 12, 2, 20)),
        patch.object(energyvision, "fetch_text", listing),
        patch.object(energyvision, "fetch_pdf_text_layout", text),
    ):
        if not filed:
            with pytest.raises(ExtractorError, match="no GSG BXL-nl card linked"):
                await energyvision.fetch(AsyncMock(), _GSG, REGION_BRUSSELS)
            assert not any("-en" in url for url in asked)
            return
        snap = await energyvision.fetch(AsyncMock(), _GSG, REGION_BRUSSELS)
    assert snap.source_url == december
    assert snap.publication_label == "2026-12"


_FILES = "https://www.energyvision.be/sites/default/files/"
# The Flemish one-year fixed card of November 2026 as energyvision.be held
# it on 13 November: uploaded on the 4th at 9,95 c EUR/kWh, twice, and again
# on the 10th, stamped "V10/11/2026", at 9,20.
_NOVEMBER_FIXED = {
    "2026-11/EV-1126-GS1JVG-nl.pdf": "Wed, 04 Nov 2026 11:28:55 GMT",
    "2026-11/EV-1126-GS1JVG-nl_0.pdf": "Wed, 04 Nov 2026 11:29:02 GMT",
    "2026-11/EV-1126-GS1JVG-nl_1.pdf": "Tue, 10 Nov 2026 15:26:10 GMT",
}


def _dated(stamps: dict[str, str]) -> AsyncMock:
    """A HEAD answering each file of ``stamps`` with its Last-Modified and
    404 for any other."""

    def head(_session: object, url: str) -> str:
        name = url.removeprefix(_FILES)
        if name not in stamps:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        return stamps[name]

    return AsyncMock(side_effect=head)


async def _november_fixed(_session: object, url: str) -> str:
    """The first November card under the plain name and ``_0``, the second
    under ``_1``."""
    return _card(f"EV-1126-GS1JVG-nl{'_1' if url.endswith('_1.pdf') else ''}.pdf")


@pytest.mark.parametrize(
    ("day", "upload", "price"),
    [
        # Signed before the card was up: the month's first card.
        (date(2026, 11, 2), "", 0.0995),
        (date(2026, 11, 4), "_0", 0.0995),
        (date(2026, 11, 9), "_0", 0.0995),
        (date(2026, 11, 10), "_1", 0.092),
        (date(2026, 11, 30), "_1", 0.092),
    ],
)
async def test_a_card_uploaded_again_is_read_by_the_day_signed(
    day: date, upload: str, price: float
) -> None:
    with (
        patch.object(energyvision, "head_or_raise", _dated(_NOVEMBER_FIXED)),
        patch.object(energyvision, "fetch_pdf_text_layout", _november_fixed),
    ):
        snap = await energyvision.fetch_on_day(AsyncMock(), _GS1JVG, REGION_FLANDERS, day)
    assert snap is not None
    assert snap.source_url == f"{_FILES}2026-11/EV-1126-GS1JVG-nl{upload}.pdf"
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.price == pytest.approx(price)
    assert snap.publication_label == "2026-11"
    assert energyvision.EXTRACTOR.fetch_on_day is energyvision.fetch_on_day


# The one-year fixed card of November 2026 as energyvision.be holds it since
# the 16th: the second version, "-2", up on the 10th at 9,20, and the first
# at 9,95 under the plain name once more on the 16th.
_NOVEMBER_VERSIONS = _NOVEMBER_FIXED | {
    "2026-11/EV-1126-GS1JVG-nl-2.pdf": "Tue, 10 Nov 2026 14:59:09 GMT",
    "2026-11/EV-1126-GS1JVG-nl-2_0.pdf": "Tue, 10 Nov 2026 15:20:00 GMT",
    "2026-11/EV-1126-GS1JVG-nl-2_1.pdf": "Tue, 10 Nov 2026 15:24:33 GMT",
    "2026-11/EV-1126-GS1JVG-nl_2.pdf": "Mon, 16 Nov 2026 09:55:40 GMT",
}


async def _november_versions(_session: object, url: str) -> str:
    """The first version under the plain names, the second under "-2"."""
    second = "-2" in url.rsplit("/", 1)[-1] or url.endswith("_1.pdf")
    return _card(f"EV-1126-GS1JVG-nl{'_1' if second else ''}.pdf")


@pytest.mark.parametrize(
    ("day", "read", "price"),
    [
        (date(2026, 11, 9), "EV-1126-GS1JVG-nl_0.pdf", 0.0995),
        (date(2026, 11, 10), "EV-1126-GS1JVG-nl-2_1.pdf", 0.092),
        (date(2026, 11, 20), "EV-1126-GS1JVG-nl-2_1.pdf", 0.092),
    ],
)
async def test_the_highest_version_of_a_card_is_the_one_in_force(
    day: date, read: str, price: float
) -> None:
    """Not the newest upload: the first version put up again on the 16th
    is below the second, which the listing goes on showing."""
    with (
        patch.object(energyvision, "head_or_raise", _dated(_NOVEMBER_VERSIONS)),
        patch.object(energyvision, "fetch_pdf_text_layout", _november_versions),
    ):
        snap = await energyvision.fetch_on_day(AsyncMock(), _GS1JVG, REGION_FLANDERS, day)
        month = await energyvision.fetch_for_month(
            AsyncMock(), _GS1JVG, REGION_FLANDERS, date(2026, 11, 1)
        )
        with freeze_time(datetime(2026, 11, 20, 11)):
            current = await energyvision.fetch(AsyncMock(), _GS1JVG, REGION_FLANDERS)
    assert snap is not None
    assert snap.source_url == f"{_FILES}2026-11/{read}"
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.price == pytest.approx(price)
    assert month is not None and month.source_url == f"{_FILES}2026-11/EV-1126-GS1JVG-nl-2_1.pdf"
    assert current.source_url == month.source_url


# A card put up before its month began, as the November GSG cards were,
# and uploaded again within the month: Drupal files each upload under the
# month it is made in, so the second is the plain name in November's folder.
_BEFORE_ITS_MONTH = "2026-10/EV-1126-GS1JVG-nl.pdf"
_WITHIN_ITS_MONTH = "2026-11/EV-1126-GS1JVG-nl.pdf"
_TWO_FOLDERS = {
    _BEFORE_ITS_MONTH: "Fri, 30 Oct 2026 10:00:00 GMT",
    _WITHIN_ITS_MONTH: "Tue, 10 Nov 2026 15:26:10 GMT",
}


async def _two_folders(_session: object, url: str) -> str:
    second = url == _FILES + _WITHIN_ITS_MONTH
    return _card(f"EV-1126-GS1JVG-nl{'_1' if second else ''}.pdf")


@pytest.mark.parametrize(
    ("day", "upload", "price"),
    [
        (date(2026, 11, 1), _BEFORE_ITS_MONTH, 0.0995),
        (date(2026, 11, 5), _BEFORE_ITS_MONTH, 0.0995),
        (date(2026, 11, 9), _BEFORE_ITS_MONTH, 0.0995),
        (date(2026, 11, 10), _WITHIN_ITS_MONTH, 0.092),
        (date(2026, 11, 30), _WITHIN_ITS_MONTH, 0.092),
    ],
)
async def test_a_card_in_two_month_folders_is_read_by_the_day_signed(
    day: date, upload: str, price: float
) -> None:
    """The delivery month's folder, asked first, holds only the upload of
    the 10th: a day before it is priced on the card in the month before's
    folder, which was in force then, not on the first upload of the first
    folder that holds any."""
    with (
        patch.object(energyvision, "head_or_raise", _dated(_TWO_FOLDERS)),
        patch.object(energyvision, "fetch_pdf_text_layout", _two_folders),
    ):
        snap = await energyvision.fetch_on_day(AsyncMock(), _GS1JVG, REGION_FLANDERS, day)
    assert snap is not None
    assert snap.source_url == _FILES + upload
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.price == pytest.approx(price)


async def test_a_card_in_two_month_folders_reads_the_same_live_and_archived() -> None:
    """What ``fetch`` read on a day is what ``fetch_on_day`` gives for it
    afterwards, and the card ``fetch`` ends the month on is the month's."""
    asked = AsyncMock(), _GS1JVG, REGION_FLANDERS
    with patch.object(energyvision, "fetch_pdf_text_layout", _two_folders):
        before = {_BEFORE_ITS_MONTH: _TWO_FOLDERS[_BEFORE_ITS_MONTH]}
        with (
            freeze_time(datetime(2026, 11, 5, 11)),
            patch.object(energyvision, "head_or_raise", _dated(before)),
        ):
            fifth = await energyvision.fetch(*asked)
        with (
            freeze_time(datetime(2026, 11, 20, 11)),
            patch.object(energyvision, "head_or_raise", _dated(_TWO_FOLDERS)),
        ):
            twentieth = await energyvision.fetch(*asked)
            signed = await energyvision.fetch_on_day(*asked, date(2026, 11, 5))
            month = await energyvision.fetch_for_month(*asked, date(2026, 11, 1))
    assert fifth.source_url == _FILES + _BEFORE_ITS_MONTH
    assert signed == fifth
    assert twentieth.source_url == _FILES + _WITHIN_ITS_MONTH
    assert month == twentieth


async def test_a_day_before_every_upload_reads_the_earliest_of_all_folders() -> None:
    """A card published after its month began: the earliest upload, in
    whichever folder it sits, not the first of the folder asked first."""
    earliest = "inline-files/EV-1126-GS1JVG-nl.pdf"
    stamps = {
        _WITHIN_ITS_MONTH: "Tue, 10 Nov 2026 15:26:10 GMT",
        earliest: "Wed, 04 Nov 2026 11:28:55 GMT",
    }
    with (
        patch.object(energyvision, "head_or_raise", _dated(stamps)),
        patch.object(energyvision, "fetch_pdf_text_layout", _two_folders),
    ):
        snap = await energyvision.fetch_on_day(
            AsyncMock(), _GS1JVG, REGION_FLANDERS, date(2026, 11, 2)
        )
    assert snap is not None
    assert snap.source_url == _FILES + earliest


@pytest.mark.parametrize("stamp", ["", "Fri, 31 Dec 9999 23:59:59 GMT"], ids=["none", "9999"])
async def test_uploads_without_a_date_are_read_in_the_order_asked(stamp: str) -> None:
    """Nothing tells which was in force: each folder in the listing's
    order, its newest name first, as before. A date past the calendar's
    end in Belgium tells no more than none, and once failed the read with
    an OverflowError at every ask."""
    names = (
        "2026-11/EV-1126-GS1JVG-nl.pdf",
        "2026-11/EV-1126-GS1JVG-nl_0.pdf",
        "2026-10/EV-1126-GS1JVG-nl.pdf",
    )
    read: list[str] = []

    async def text(_session: object, url: str) -> str:
        read.append(url.removeprefix(_FILES))
        raise ExtractorError(f"HTTP 404 fetching {url}")

    stamps = dict.fromkeys(names, "Wed, 04 Nov 2026 11:28:55 GMT") | {names[2]: stamp}
    with (
        patch.object(energyvision, "head_or_raise", _dated(stamps)),
        patch.object(energyvision, "fetch_pdf_text_layout", text),
    ):
        snap = await energyvision.fetch_on_day(
            AsyncMock(), _GS1JVG, REGION_FLANDERS, date(2026, 11, 9)
        )
    assert snap is None
    assert read == [names[1], names[0], names[2]]


async def test_a_past_month_s_card_is_the_newest_upload_of_its_month() -> None:
    """What the listing showed while the month ran, and what fetch read
    then: the last upload made within it. One made after the month, as the
    October cards got on 1 and 2 November, is no card of the month's."""
    stamps = _NOVEMBER_FIXED | {"2026-11/EV-1126-GS1JVG-nl_2.pdf": "Wed, 02 Dec 2026 09:14:14 GMT"}
    with (
        patch.object(energyvision, "head_or_raise", _dated(stamps)),
        patch.object(energyvision, "fetch_pdf_text_layout", _november_fixed),
    ):
        snap = await energyvision.fetch_for_month(
            AsyncMock(), _GS1JVG, REGION_FLANDERS, date(2026, 11, 1)
        )
    assert snap is not None
    assert snap.source_url == f"{_FILES}2026-11/EV-1126-GS1JVG-nl_1.pdf"
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.price == pytest.approx(0.092)


async def test_an_upload_s_day_is_the_one_in_belgium() -> None:
    """23:30 GMT on the 9th is half past midnight on the 10th in Belgium."""
    stamps = _NOVEMBER_FIXED | {"2026-11/EV-1126-GS1JVG-nl_1.pdf": "Mon, 09 Nov 2026 23:30:00 GMT"}
    with (
        patch.object(energyvision, "head_or_raise", _dated(stamps)),
        patch.object(energyvision, "fetch_pdf_text_layout", _november_fixed),
    ):
        ninth = await energyvision.fetch_on_day(
            AsyncMock(), _GS1JVG, REGION_FLANDERS, date(2026, 11, 9)
        )
        tenth = await energyvision.fetch_on_day(
            AsyncMock(), _GS1JVG, REGION_FLANDERS, date(2026, 11, 10)
        )
    assert ninth is not None and ninth.source_url.endswith("EV-1126-GS1JVG-nl_0.pdf")
    assert tenth is not None and tenth.source_url.endswith("EV-1126-GS1JVG-nl_1.pdf")


@pytest.mark.parametrize(
    "failure",
    [
        "EnergyVision: energy price not found",
        "expected a PDF at https://x/card.pdf, got a web page",
    ],
)
async def test_an_upload_that_does_not_read_is_asked_again(failure: str) -> None:
    """A card that does not read, or a web page served in its place, is not
    taken for the upload before it: the month has no card for now, which
    the month cache asks again a day later. A signing day served a page
    fails, asked again at the next tick and named not read; one whose card
    does not parse has no card of its own."""

    async def text(session: object, url: str) -> str:
        if url.endswith("_1.pdf"):
            raise ExtractorError(failure)
        return await _november_fixed(session, url)

    with (
        patch.object(energyvision, "head_or_raise", _dated(_NOVEMBER_FIXED)),
        patch.object(energyvision, "fetch_pdf_text_layout", text),
    ):
        month = await energyvision.fetch_for_month(
            AsyncMock(), _GS1JVG, REGION_FLANDERS, date(2026, 11, 1)
        )
        if "web page" in failure:
            with pytest.raises(ExtractorError, match=failure):
                await energyvision.fetch_on_day(
                    AsyncMock(), _GS1JVG, REGION_FLANDERS, date(2026, 11, 20)
                )
        else:
            day = await energyvision.fetch_on_day(
                AsyncMock(), _GS1JVG, REGION_FLANDERS, date(2026, 11, 20)
            )
            assert day is None
    assert month is None


async def test_an_upload_gone_since_it_was_listed_leaves_the_one_before_it() -> None:
    async def text(session: object, url: str) -> str:
        if url.endswith("_1.pdf"):
            raise ExtractorError(f"HTTP 404 fetching {url}")
        return await _november_fixed(session, url)

    with (
        patch.object(energyvision, "head_or_raise", _dated(_NOVEMBER_FIXED)),
        patch.object(energyvision, "fetch_pdf_text_layout", text),
    ):
        snap = await energyvision.fetch_for_month(
            AsyncMock(), _GS1JVG, REGION_FLANDERS, date(2026, 11, 1)
        )
    assert snap is not None
    assert snap.source_url == f"{_FILES}2026-11/EV-1126-GS1JVG-nl_0.pdf"


async def test_a_month_before_november_2026_is_read_off_its_uploads_in_inline_files() -> None:
    """Sold off inline-files, where a card was uploaded again within its
    month and October's again on 1 and 2 November: the month is the newest
    upload made in it, a day the newest made by then, an upload made after
    the month none of its cards, and the upload folders, which hold drafts,
    are not asked."""
    stamps = {
        "inline-files/EV-0926-GS1JVG-nl.pdf": "Tue, 01 Sep 2026 08:00:00 GMT",
        "inline-files/EV-0926-GS1JVG-nl_0.pdf": "Tue, 15 Sep 2026 08:00:00 GMT",
        "inline-files/EV-0926-GS1JVG-nl_1.pdf": "Mon, 02 Nov 2026 09:00:00 GMT",
    }
    head = _dated(stamps)
    fetched = AsyncMock(return_value=_card("EV-0926-GS1JVG-nl.pdf"))
    asked = AsyncMock(), _GS1JVG, REGION_FLANDERS
    with (
        patch.object(energyvision, "head_or_raise", head),
        patch.object(energyvision, "fetch_pdf_text_layout", fetched),
    ):
        month = await energyvision.fetch_for_month(*asked, date(2026, 9, 1))
        day = await energyvision.fetch_on_day(*asked, date(2026, 9, 10))
    assert month is not None and month.publication_label == "2026-09"
    assert month.source_url == f"{_FILES}inline-files/EV-0926-GS1JVG-nl_0.pdf"
    assert day is not None and day.source_url == f"{_FILES}inline-files/EV-0926-GS1JVG-nl.pdf"
    assert not any("/2026-0" in call.args[1] for call in head.call_args_list)


# The Flemish one-year fixed card of March 2026 as energyvision.be holds it:
# up on the 1st at 4,35 c EUR/kWh under its own name, and on the 2nd at 4,77
# under the name the listing's script lists, " (1)", uploaded again on 1
# April; the Walloon one at 3,94 and again on the 2nd at 4,77 under its own
# name.
_MARCH_FIXED = {
    "inline-files/EV-0326-GS1JVG-nl.pdf": "Sun, 01 Mar 2026 11:35:12 GMT",
    "inline-files/EV-0326-GS1JVG-nl_0.pdf": "Sun, 01 Mar 2026 11:40:00 GMT",
    "inline-files/EV-0326-GS1JVG-nl%20%281%29.pdf": "Mon, 02 Mar 2026 14:03:19 GMT",
    "inline-files/EV-0326-GS1JVG-nl%20%281%29_0.pdf": "Mon, 02 Mar 2026 14:03:30 GMT",
    "inline-files/EV-0326-GS1JVG-nl%20%281%29_1.pdf": "Mon, 02 Mar 2026 14:05:00 GMT",
    "inline-files/EV-0326-GS1JVG-nl%20%281%29_2.pdf": "Wed, 01 Apr 2026 13:58:14 GMT",
    "inline-files/EV-0326-GS1JVG-WAL-fr.pdf": "Sun, 01 Mar 2026 11:36:06 GMT",
    "inline-files/EV-0326-GS1JVG-WAL-fr_0.pdf": "Sun, 01 Mar 2026 11:36:20 GMT",
    "inline-files/EV-0326-GS1JVG-WAL-fr_1.pdf": "Mon, 02 Mar 2026 16:06:00 GMT",
    "inline-files/EV-0326-GS1JVG-WAL-fr_2.pdf": "Mon, 02 Mar 2026 16:06:30 GMT",
    "inline-files/EV-0326-GS1JVG-WAL-fr_3.pdf": "Mon, 02 Mar 2026 16:07:05 GMT",
    "inline-files/EV-0326-GS1JVG-WAL-fr_4.pdf": "Wed, 01 Apr 2026 14:01:10 GMT",
}


async def _march_fixed(_session: object, url: str) -> str:
    """The cards of the 1st under the plain names and _0, those of the 2nd
    under every later upload: September 2026's cards of each region, read
    for their month and price alone."""
    first = url.endswith(
        ("GS1JVG-nl.pdf", "GS1JVG-nl_0.pdf", "GS1JVG-WAL-fr.pdf", "GS1JVG-WAL-fr_0.pdf")
    )
    if "WAL" in url:
        text = _card("EV-0926-GS1JVG-WAL-fr.pdf").replace("septembre 2026", "mars 2026")
        return text.replace("7,96", "3,94" if first else "4,77")
    text = _card(f"EV-1126-GS1JVG-nl{'' if first else '_1'}.pdf")
    return text.replace("november 2026", "maart 2026").replace(
        "9,95" if first else "9,20", "4,35" if first else "4,77"
    )


@pytest.mark.parametrize(
    ("region", "day", "read", "price"),
    [
        (REGION_FLANDERS, date(2026, 3, 1), "EV-0326-GS1JVG-nl_0.pdf", 0.0435),
        (REGION_FLANDERS, date(2026, 3, 20), "EV-0326-GS1JVG-nl%20%281%29_1.pdf", 0.0477),
        (REGION_FLANDERS, date(2026, 3, 31), "EV-0326-GS1JVG-nl%20%281%29_1.pdf", 0.0477),
        (REGION_WALLONIA, date(2026, 3, 1), "EV-0326-GS1JVG-WAL-fr_0.pdf", 0.0394),
        (REGION_WALLONIA, date(2026, 3, 20), "EV-0326-GS1JVG-WAL-fr_3.pdf", 0.0477),
    ],
)
async def test_march_2026_s_fixed_card_is_the_one_in_force_on_the_day(
    region: str, day: date, read: str, price: float
) -> None:
    """Read at 4,35 and 3,94 for the whole month off the plain names, where
    the listing shows the cards of the 2nd at 4,77: the Flemish one under
    the name it lists, the Walloon one uploaded again."""
    with (
        patch.object(energyvision, "head_or_raise", _dated(_MARCH_FIXED)),
        patch.object(energyvision, "fetch_pdf_text_layout", _march_fixed),
    ):
        snap = await energyvision.fetch_on_day(AsyncMock(), _GS1JVG, region, day)
    assert snap is not None
    assert snap.source_url == f"{_FILES}inline-files/{read}"
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.price == pytest.approx(price)


async def test_fetch_for_month_refuses_a_card_for_another_month() -> None:
    with (
        patch.object(energyvision, "head_or_raise", _uploads("EV-0826-GSG-nl.pdf")),
        patch.object(
            energyvision,
            "fetch_pdf_text_layout",
            AsyncMock(return_value=_card("EV-0926-GSG-nl.pdf")),
        ),
    ):
        assert (
            await energyvision.fetch_for_month(AsyncMock(), _GSG, REGION_FLANDERS, date(2026, 8, 1))
            is None
        )


async def test_fetch_for_month_raises_on_a_transient_failure() -> None:
    with (
        patch.object(energyvision, "head_or_raise", _uploads("EV-0826-GSG-nl.pdf")),
        patch.object(
            energyvision,
            "fetch_pdf_text_layout",
            AsyncMock(side_effect=ExtractorError("network error fetching x: reset")),
        ),
        pytest.raises(ExtractorError),
    ):
        await energyvision.fetch_for_month(AsyncMock(), _GSG, REGION_FLANDERS, date(2026, 8, 1))


async def test_fetch_for_month_has_no_brussels_fixed_card() -> None:
    fetched = AsyncMock()
    with patch.object(energyvision, "fetch_pdf_text_layout", fetched):
        assert (
            await energyvision.fetch_for_month(
                AsyncMock(), _GS1JVG, REGION_BRUSSELS, date(2026, 8, 1)
            )
            is None
        )
    fetched.assert_not_called()


@pytest.fixture
def left_brussels() -> Iterator[SupplierExtractor]:
    extractor: SupplierExtractor = energyvision_left_brussels()
    with patch.dict(EXTRACTORS, {extractor.id: extractor}):
        yield extractor


def test_goedkope_stroom_gas_is_still_sold_in_brussels() -> None:
    """EnergyVision leaves Brussels from 31 December 2026: until then GSG is
    sold there as in the other regions."""
    gsg = next(c for c in energyvision.EXTRACTOR.contracts if c.id == _GSG)
    assert gsg.withdrawn is None
    assert gsg.withdrawn_regions == ()
    assert ("energyvision", _GSG) in {(e.id, c) for e, c in candidates(REGION_BRUSSELS)}


def test_a_product_withdrawn_in_brussels_alone(left_brussels: SupplierExtractor) -> None:
    """Withdrawn in Brussels while still sold in Flanders and Wallonia: only
    in Brussels is it left out of the comparison and the contracts a
    household is quoted into, December its last card there."""
    gsg = next(c for c in left_brussels.contracts if c.id == _GSG)
    assert gsg.withdrawn is None
    assert gsg.withdrawn_in(REGION_BRUSSELS) == date(2026, 12, 31)
    assert gsg.withdrawn_in(REGION_FLANDERS) is None
    assert gsg.withdrawn_in(REGION_WALLONIA) is None
    assert last_month_sold(left_brussels, _GSG, REGION_BRUSSELS) == "2026-12"
    assert last_month_sold(left_brussels, _GSG, REGION_FLANDERS) is None
    for region, sold in ((REGION_BRUSSELS, False), (REGION_FLANDERS, True)):
        assert (("energyvision", _GSG) in {(e.id, c) for e, c in candidates(region)}) is sold
        assert (_GSG in {c.id for c in _contracts_for("energyvision", region)}) is sold
        assert _GSG in {c.id for c in _contracts_for("energyvision", region, withdrawn=True)}


def test_the_comparison_table_marks_a_product_withdrawn_in_brussels_there_only(
    left_brussels: SupplierExtractor,
) -> None:
    own = Quote(
        "energyvision", _GSG, "EnergyVision Goedkope stroom - Gas", 1500.0, 0.08, 190.0, True, False
    )
    assert "Goedkope stroom - Gas †" in quote_table([own], own=own, region=REGION_BRUSSELS)
    assert "†" not in quote_table([own], own=own, region=REGION_FLANDERS)


def test_a_later_withdrawal_everywhere_keeps_the_earlier_regional_day() -> None:
    """Withdrawn in Brussels on 31 December 2026, then everywhere on 1 March
    2027: Brussels' last card stays December's, the other regions' February's."""
    contract = Contract(
        id="x",
        label="x",
        kind="indexed",
        withdrawn=date(2027, 3, 1),
        withdrawn_regions=((REGION_BRUSSELS, date(2026, 12, 31)),),
    )
    assert contract.withdrawn_in(REGION_BRUSSELS) == date(2026, 12, 31)
    assert contract.withdrawn_in(REGION_FLANDERS) == date(2027, 3, 1)
    assert contract.withdrawn_in(None) == date(2027, 3, 1)
    assert Contract(id="y", label="y", kind="fixed").withdrawn_in(REGION_BRUSSELS) is None


def test_the_last_brussels_card_takes_the_next_years_network_off_the_sheet(
    left_brussels: SupplierExtractor,
) -> None:
    """The December 2026 card of a household left on a product withdrawn in
    Brussels prices 2027 with Sibelga's 2027 sheet; a Flemish card is
    replaced by 2027's."""
    brussels = energyvision.parse_snapshot(
        _GSG, REGION_BRUSSELS, _card("brusol/EV-0926-GSG-BXL-nl.pdf")
    )
    flanders = energyvision.parse_snapshot(_GSG, REGION_FLANDERS, _card("EV-1126-GSG-nl.pdf"))
    for card, takes in ((brussels, True), (flanders, False)):
        last = replace(card, valid_until=date(2026, 12, 31))
        assert takes_network_sheet(last, 2027) is takes
        assert takes_network_sheet(last, 2026) is False


def test_index_document_gas_table() -> None:
    table = energyvision.parse_index_document(_card("EV-0926-Indexatieparameters-nl.pdf"))
    values = table["ZTP-RLP-M"]
    assert values["2026-08"] == pytest.approx(61.822)
    assert values["2026-07"] == pytest.approx(52.996)
    # "Maart 2026 50.358 54.080", with dots.
    assert values["2026-03"] == pytest.approx(50.358)
    # The first months print "/ /", the ones to come nothing.
    assert min(values) == "2024-09"
    assert max(values) == "2026-08"
    assert len(values) == 24


async def test_fetch_index_follows_the_page_link() -> None:
    fetched = AsyncMock(return_value=_card("EV-0926-Indexatieparameters-nl.pdf"))
    with (
        patch.object(
            energyvision,
            "fetch_text",
            AsyncMock(return_value=fixture_page("energyvision", "indexatieparameters.html")),
        ),
        patch.object(energyvision, "fetch_pdf_text_layout", fetched),
    ):
        table = await energyvision.fetch_index(AsyncMock())
    assert fetched.call_args.args[1] == (
        "https://www.energyvision.be/sites/default/files/inline-files/"
        "EV-0926-Indexatieparameters-nl.pdf"
    )
    assert table["ZTP-RLP-M"]["2026-08"] == pytest.approx(61.822)
    # What the cards of January 2027 call it is priced on the same values.
    assert index_for(table, "M ZTP rek gem EOD EEX", "2026-08") == IndexValue(
        table["ZTP-RLP-M"]["2026-08"], "2026-08", stand_in=True
    )


async def test_an_href_of_document_names_is_read_past_in_time() -> None:
    page = fixture_page("energyvision", "indexatieparameters.html")
    fetched = AsyncMock(return_value=_card("EV-0926-Indexatieparameters-nl.pdf"))
    crafted = _href_of_names("EV-0926-Indexatieparameters-nl")
    with (
        patch.object(energyvision, "fetch_text", AsyncMock(return_value=crafted + page)),
        patch.object(energyvision, "fetch_pdf_text_layout", fetched),
    ):
        started = time.monotonic()
        table = await energyvision.fetch_index(AsyncMock())
        assert time.monotonic() - started < 1.0
    assert fetched.call_args.args[1] == (
        "https://www.energyvision.be/sites/default/files/inline-files/"
        "EV-0926-Indexatieparameters-nl.pdf"
    )
    assert table["ZTP-RLP-M"]["2026-08"] == pytest.approx(61.822)


_INDEX_ELSEWHERE = (
    '<a href="http://192.168.1.1/sites/default/files/x/EV-1126-Indexatieparameters-nl.pdf">x</a>'
    '<a href="https://www.example.com/sites/default/files/EV-1126-Indexatieparameters-nl.pdf">'
    "x</a>"
)


async def test_fetch_index_reads_only_a_document_on_energyvisions_site() -> None:
    page = fixture_page("energyvision", "indexatieparameters.html")
    fetched = AsyncMock(return_value=_card("EV-0926-Indexatieparameters-nl.pdf"))
    with (
        patch.object(energyvision, "fetch_text", AsyncMock(return_value=_INDEX_ELSEWHERE + page)),
        patch.object(energyvision, "fetch_pdf_text_layout", fetched),
    ):
        table = await energyvision.fetch_index(AsyncMock())
    assert [call.args[1] for call in fetched.call_args_list] == [
        "https://www.energyvision.be/sites/default/files/inline-files/"
        "EV-0926-Indexatieparameters-nl.pdf"
    ]
    assert table["ZTP-RLP-M"]["2026-08"] == pytest.approx(61.822)
    fetched.reset_mock()
    with (
        patch.object(energyvision, "fetch_text", AsyncMock(return_value=_INDEX_ELSEWHERE)),
        patch.object(energyvision, "fetch_pdf_text_layout", fetched),
        pytest.raises(ExtractorError, match="no parameter document linked"),
    ):
        await energyvision.fetch_index(AsyncMock())
    fetched.assert_not_called()


def test_regions_follow_the_published_cards() -> None:
    by_id = {c.id: c for c in energyvision.EXTRACTOR.contracts}
    assert by_id[_GSG].regions == frozenset({REGION_FLANDERS, REGION_WALLONIA, REGION_BRUSSELS})
    assert by_id[_GSG].kind == "indexed"
    assert by_id[_GS1JVG].regions == frozenset({REGION_FLANDERS, REGION_WALLONIA})
    assert by_id[_GS1JVG].kind == "fixed"
    assert by_id[_GGSG].regions == frozenset({REGION_FLANDERS, REGION_WALLONIA})
    assert by_id[_GGSG].kind == "indexed"
    assert by_id[_GGSG].label == "EnergyVision Goedkope groene stroom - Gas"


@pytest.mark.parametrize(
    ("contract", "region", "name"),
    [
        (_GSG, REGION_FLANDERS, "brusol/EV-0926-GSG-BXL-nl.pdf"),
        (_GGSG, REGION_FLANDERS, "EV-1126-GSG-nl.pdf"),
        (_GSG, REGION_FLANDERS, "EV-1126-GGSG-nl.pdf"),
        (_GSG, REGION_WALLONIA, "EV-0926-GSG-nl.pdf"),
        (_GGSG, REGION_WALLONIA, "EV-0926-GSG-WAL-fr.pdf"),
        (_GSG, REGION_WALLONIA, "EV-1226-GGSG-WAL-fr.pdf"),
        (_GGSG, REGION_FLANDERS, "EV-1226-GGSG-WAL-fr.pdf"),
    ],
)
def test_a_card_printing_another_product_or_region_is_refused(
    contract: str, region: str, name: str
) -> None:
    """Each card prints its own name, "EV-0926-GSG-BXL-nl": read as another
    product or region it would bill that card's figures."""
    with pytest.raises(ExtractorError, match="EnergyVision: the card is"):
        energyvision.parse_snapshot(contract, region, _card(name))


@pytest.mark.parametrize(
    ("printed", "factor"),
    [("1,02 x", 1.02), ("1 ,02 x", 1.02), ("1.02 x", None), ("1, 02 x", None)],
)
def test_a_formula_s_factor_is_not_read_from_its_middle(printed: str, factor: float | None) -> None:
    """The Walloon fixed card of December 2026 lays its price out as
    "8 ,50"; a factor so printed read as 2, or 02."""
    text = _card("EV-0926-GSG-nl.pdf")
    assert "1,02 x ZTP-RLP-M" in text
    text = text.replace("1,02 x ZTP-RLP-M", f"{printed} ZTP-RLP-M")
    if factor is None:
        with pytest.raises(ExtractorError, match="formula"):
            energyvision.parse_snapshot(_GSG, REGION_FLANDERS, text)
        return
    energy = energyvision.parse_snapshot(_GSG, REGION_FLANDERS, text).energy
    assert isinstance(energy, IndexedRates)
    assert energy.factor == pytest.approx(factor * 1.06 / 1000)
