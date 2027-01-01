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

"""Mega gas card extractor, against the September 2026 cards."""

from __future__ import annotations

import re
import time
from datetime import date, datetime
from unittest.mock import AsyncMock, patch

import pytest
from freezegun import freeze_time

from custom_components.be_gas_prices.const import (
    DSO_FLUVIUS_ANTWERPEN,
    DSO_FLUVIUS_HALLE_VILVOORDE,
    DSO_FLUVIUS_KEMPEN,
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
from custom_components.be_gas_prices.providers import mega
from custom_components.be_gas_prices.providers._rates import FixedRates, IndexedRates
from custom_components.be_gas_prices.providers.base import (
    DsoOverlay,
    DsoTier,
    ExtractorError,
    SupplierSnapshot,
)
from tests import approx, fixture_page, fixture_text

_CDN = "https://my.mega.be/resources/tarif/"


def _card(name: str) -> str:
    return fixture_text("mega", f"Mega-FR-NG-B2C-{name}.pdf")


def _name(url: str) -> str:
    """A card's name past the "B2C-" of its URL."""
    return url.removeprefix(f"{_CDN}Mega-FR-NG-B2C-").removesuffix(".pdf")


def _cdn(*filed: str, down: str = "") -> AsyncMock:
    """A HEAD of Mega's CDN: a PDF for the cards ``filed``, the web page it
    answers any other name with, under HTTP 200 too, and a failure for
    ``down``."""

    async def head(_session: object, url: str) -> dict[str, str]:
        name = _name(url)
        if name == down:
            raise ExtractorError(f"network error fetching {url}: TimeoutError")
        return {"Content-Type": "application/pdf" if name in filed else "text/html; charset=utf-8"}

    return AsyncMock(side_effect=head)


def _index() -> dict[str, dict[str, float]]:
    return mega.parse_index_page(fixture_page("mega", "indexation-de-nos-produits-variables.html"))


def _overlay(prop: tuple[float, ...], fixed: tuple[float, ...], metering: float) -> DsoOverlay:
    """A DSO row as the card prints it: c EUR/kWh, EUR/year, EUR/year."""
    return DsoOverlay(
        tiers={
            tier: DsoTier(fixed_per_year=approx(f), proportional=approx(p / 100))
            for tier, p, f in zip((TIER_T1, TIER_T2, TIER_T3), prop, fixed, strict=True)
        },
        transport=approx(0.00165),
        metering_per_year=approx(metering),
    )


def test_smart_flex_is_priced_at_the_last_known_ztp() -> None:
    """The headline 8.34 is a twelve-month forecast; the card also prints its
    formula at August's index, 8.28, which is the figure kept."""
    snap = mega.parse_snapshot("mega_smart_flex", REGION_WALLONIA, _card("WL-092026-Smart0109"))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "ZTP mensuel"
    assert not energy.settled
    assert energy.period == "month"
    assert energy.price == pytest.approx(0.0828)
    assert energy.yearly_fixed_fee == pytest.approx(68.9)
    # "ZTP x 1,08 + 1,15 c EUR/kWh" excluding VAT, with ZTP in c EUR/kWh,
    # grossed up by the card's 6%.
    assert energy.formula == "ZTP x 1,08 + 1,15 c€/kWh"
    assert energy.factor == pytest.approx(1.08 / 1000 * 1.06)
    assert energy.base == pytest.approx(0.0115 * 1.06)
    # Mega's own August value, 0,0617121 EUR/kWh, gives back the printed 8.28.
    assert energy.at(61.7121) == pytest.approx(0.0828, abs=5e-5)
    assert snap.publication_label == "2026-09"
    assert snap.valid_until == date(2026, 9, 30)
    assert snap.taxes.card_vat_rate == pytest.approx(0.06)
    assert snap.taxes.vat_rate == 0.0


@pytest.mark.parametrize(
    ("contract", "name", "index", "formula", "price", "fee"),
    [
        (
            "mega_smart_flex",
            "WL-092026-Smart0109",
            "ZTP mensuel",
            "ZTP x 1,08 + 1,15 c€/kWh",
            0.0828,
            68.9,
        ),
        (
            "mega_cosy_flex",
            "WL-092026-Cosy0809",
            "ZTP mensuel",
            "ZTP x 1,08 + 1,15 c€/kWh",
            0.0828,
            106.0,
        ),
        (
            "mega_online_flex",
            "WL-092026-Online0109",
            "ZTP mensuel",
            "ZTP x 1,08 + 0,85 c€/kWh",
            0.0797,
            21.2,
        ),
        (
            "mega_prepaid_flex",
            "WL-092026-Prepaid",
            "ZTP mensuel",
            "ZTP x 1,08 + 0,20 c€/kWh",
            0.0728,
            42.4,
        ),
        (
            "mega_offpeak_flex",
            "WL-092026-Offpeak-Bi-Var",
            "TTF1",
            "TTF x 1,08 + 0,5 c€/kWh",
            0.0758,
            74.2,
        ),
        (
            "mega_offpeak_impact",
            "WL-092026-Offpeak-Impact-Var",
            "TTF1",
            "TTF x 1,08 + 0,5 c€/kWh",
            0.0758,
            74.2,
        ),
    ],
)
def test_flex_formula_reproduces_the_printed_price(
    contract: str, name: str, index: str, formula: str, price: float, fee: float
) -> None:
    """Every Flex card's price is its formula at the August value Mega
    publishes for the index it names, to the card's 0,01 c EUR/kWh."""
    energy = mega.parse_snapshot(contract, REGION_WALLONIA, _card(name)).energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == index
    assert energy.formula == formula
    assert energy.price == pytest.approx(price)
    assert energy.yearly_fixed_fee == pytest.approx(fee)
    assert energy.at(_index()[index]["2026-08"]) == pytest.approx(price, abs=5e-5)


def test_the_forecast_is_kept_when_the_last_known_price_is_missing() -> None:
    text = _card("WL-092026-Smart0109").replace("derniers prix constatés", "derniers prix")
    energy = mega.parse_snapshot("mega_smart_flex", REGION_WALLONIA, text).energy
    assert isinstance(energy, IndexedRates)
    assert energy.price == pytest.approx(0.0834)


@pytest.mark.parametrize(
    ("contract", "name", "price", "fee"),
    [
        ("mega_smart_fixed", "WL-092026-Smart0809-Fixed", 0.0808, 111.3),
        ("mega_cosy_fixed", "WL-092026-Cosy0109-Fixed", 0.0808, 143.1),
        ("mega_online_fixed", "WL-092026-Online0109-Fixed", 0.085, 58.3),
        ("mega_prepaid_fixed", "WL-092026-Prepaid0109-Fix", 0.0782, 47.7),
        ("mega_offpeak_fixed", "WL-092026-Offpeak-Bi0109-Fix", 0.0813, 74.2),
        ("mega_zen_fixed", "WL-092026-Zen0109-Fixed", 0.0792, 111.3),
    ],
)
def test_fixed_cards(contract: str, name: str, price: float, fee: float) -> None:
    snap = mega.parse_snapshot(contract, REGION_WALLONIA, _card(name))
    assert snap.energy == FixedRates(price=approx(price), yearly_fixed_fee=fee)
    assert snap.publication_label == "2026-09"


def test_a_draft_card_is_refused() -> None:
    """Zen Fixed's card for January 2026, before Mega sold it, prints its
    price and its fee as 0, with everything else in place."""
    draft = _card("WL-092026-Zen0109-Fixed")
    for label, figure in (("Coût énergie (c€/kWh)", "7.92"), ("Redevance fixe (€/an)", "111.3")):
        # An older pypdf puts the figure on a line of its own.
        printed = rf"({re.escape(label)}\s+){re.escape(figure)}\n"
        draft, changed = re.subn(printed, r"\g<1>0\n", draft)
        assert changed == 1
    with pytest.raises(ExtractorError, match="energy price is 0"):
        mega.parse_snapshot("mega_zen_fixed", REGION_WALLONIA, draft)


def test_wallonia_table_collapses_the_ores_sub_areas() -> None:
    snap = mega.parse_snapshot("mega_smart_flex", REGION_WALLONIA, _card("WL-092026-Smart0109"))
    assert set(snap.dsos) == {DSO_ORES, DSO_RESA}
    # "ORES (Brabant" / "wallon)" wraps above its row, then "4.29 2.21 1.64
    # 31.91 140.93 889.48", the same on all five sub-areas.
    assert snap.dsos[DSO_ORES] == _overlay((4.29, 2.21, 1.64), (31.91, 140.93, 889.48), 0.0)
    assert snap.dsos[DSO_RESA] == _overlay((4.64, 2.53, 2.24), (34.59, 122.05, 962.74), 0.0)


def test_wallonia_levies() -> None:
    snap = mega.parse_snapshot("mega_smart_flex", REGION_WALLONIA, _card("WL-092026-Smart0109"))
    # "Redevance de raccordement 0.0075" c EUR/kWh, VAT exempt.
    assert snap.taxes.connection_fee == pytest.approx(0.000075)
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.0109286)),
        (None, pytest.approx(0.0118296)),
    )
    # "La contribution energetique est fixee a 0 a partir du 1er aout 2026".
    assert snap.taxes.energy_contribution == 0.0
    assert snap.taxes.osp_by_caliber is None


def test_flanders_table_carries_the_data_management_fee() -> None:
    snap = mega.parse_snapshot("mega_smart_flex", REGION_FLANDERS, _card("VL-092026-Smart0109"))
    assert set(snap.dsos) == FLUVIUS_KEYS
    assert snap.dsos[DSO_FLUVIUS_ANTWERPEN] == _overlay(
        (2.26, 0.91, 0.59), (15.68, 83.22, 562.63), 18.92
    )
    # "Fluvius Halle-" / "Vilvoorde" wraps at its hyphen.
    assert snap.dsos[DSO_FLUVIUS_HALLE_VILVOORDE] == _overlay(
        (2.5, 0.98, 0.62), (17.59, 93.38, 631.27), 18.92
    )
    # Mega prints 16.16 where Fluvius and Engie print 16,17: read as printed.
    assert snap.dsos[DSO_FLUVIUS_KEMPEN].tiers[TIER_T1].fixed_per_year == pytest.approx(16.16)
    assert snap.taxes.connection_fee == 0.0
    assert snap.taxes.osp_by_caliber is None
    assert (
        snap.energy
        == mega.parse_snapshot(
            "mega_smart_flex", REGION_WALLONIA, _card("WL-092026-Smart0109")
        ).energy
    )


def test_brussels_card_reads_the_per_meter_levy() -> None:
    snap = mega.parse_snapshot("mega_smart_flex", REGION_BRUSSELS, _card("BX-092026-Smart0109"))
    assert set(snap.dsos) == {DSO_SIBELGA}
    # "Sibelga 1.99 1.45 0.81 15.9 43.07 1001.55 24.95", the last column the
    # yearly "Mesure et comptage".
    assert snap.dsos[DSO_SIBELGA] == _overlay((1.99, 1.45, 0.81), (15.9, 43.07, 1001.55), 24.95)
    assert snap.taxes.connection_fee == 0.0
    assert snap.taxes.osp_by_caliber == {
        "q10_le5000": pytest.approx(3.56),
        "q10_gt5000": pytest.approx(12.59),
        "q16": pytest.approx(30.4),
        "q25": pytest.approx(75.18),
        "q40": pytest.approx(150.35),
        "q65": pytest.approx(376.0),
        "q100": pytest.approx(522.79),
        "q160": pytest.approx(671.36),
        "gt160": pytest.approx(970.41),
    }


@pytest.mark.parametrize(
    ("name", "months", "amounts"),
    [
        (
            "BX-012024-Smart0101",
            12,
            (0.29, 0.99, 2.41, 5.94, 11.86, 29.66, 41.24, 52.97, 76.55),
        ),
        (
            "BX-032024-Smart0103",
            1,
            (3.43, 11.83, 28.87, 71.23, 142.34, 355.91, 494.94, 635.62, 918.64),
        ),
    ],
)
def test_a_levy_headed_per_month_is_read_as_a_years(
    name: str, months: int, amounts: tuple[float, ...]
) -> None:
    """January 2024 prints a month's amounts under "(€/mois)", March a year's
    under the same heading."""
    card = _card(name)
    assert "(€/mois)" in card
    levy = mega.parse_snapshot("mega_smart_flex", REGION_BRUSSELS, card).taxes.osp_by_caliber
    calibers = ("q10_le5000", "q10_gt5000", "q16", "q25", "q40", "q65", "q100", "q160", "gt160")
    assert levy == pytest.approx(
        {caliber: months * amount for caliber, amount in zip(calibers, amounts, strict=True)}
    )


def test_a_small_levy_headed_per_year_is_read_as_printed() -> None:
    """A levy cut under 1 EUR a year is no month's amount."""
    card = _card("BX-092026-Smart0109")
    heading = "Obligations de Service Public"
    before, table = card.split(heading, 1)
    assert "(€/an)" in table
    cut = before + heading + table.replace("3.56", "0.56", 1)
    levy = mega.parse_snapshot("mega_smart_flex", REGION_BRUSSELS, cut).taxes.osp_by_caliber
    assert levy is not None
    assert (levy["q10_le5000"], levy["q10_gt5000"]) == pytest.approx((0.56, 12.59))


def test_july_card_prints_the_old_excise_and_the_energy_contribution() -> None:
    """Before August 2026 the card prints the contribution beside each
    excise slice, and the Smart Flex formula carried a base of 1."""
    snap = mega.parse_snapshot("mega_smart_flex", REGION_WALLONIA, _card("WL-072026-Smart0107"))
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.0087238)),
        (None, pytest.approx(0.0098914)),
    )
    assert snap.taxes.energy_contribution == pytest.approx(0.0010577)
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.formula == "ZTP x 1,08 + 1 c€/kWh"
    # "pour le mois de juin 2026 ... 6.15", at June's 0,04443933 EUR/kWh.
    assert energy.price == pytest.approx(0.0615)
    assert energy.at(_index()["ZTP mensuel"]["2026-06"]) == pytest.approx(0.0615, abs=5e-5)
    assert snap.valid_until == date(2026, 7, 31)


def test_november_cosy_flex_is_indexed_to_the_monthly_ztp() -> None:
    """One excise column: the energy contribution is part of it since
    August 2026."""
    snap = mega.parse_snapshot("mega_cosy_flex", REGION_FLANDERS, _card("VL-112026-Cosy1711"))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "ZTP mensuel"
    assert energy.formula == "ZTP x 1,08 + 1,15 c€/kWh"
    assert energy.yearly_fixed_fee == 105.0
    # "pour le mois de octobre 2026 ... 11.02"
    assert energy.price == pytest.approx(0.1102)
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.0109286)),
        (None, pytest.approx(0.0118296)),
    )
    assert snap.taxes.energy_contribution == 0.0
    assert snap.valid_until == date(2026, 11, 30)


def test_april_cosy_flex_keeps_its_own_formula_and_fee() -> None:
    """Two excise columns: the energy contribution beside each slice."""
    snap = mega.parse_snapshot("mega_cosy_flex", REGION_FLANDERS, _card("VL-042026-Cosy0104"))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "ZTP mensuel"
    assert energy.formula == "ZTP x 1,08 + 1 c€/kWh"
    assert energy.yearly_fixed_fee == 90.1
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.0087238)),
        (None, pytest.approx(0.0098645)),
    )
    assert snap.taxes.energy_contribution == pytest.approx(0.0010577)
    assert snap.valid_until == date(2026, 4, 30)


@pytest.mark.parametrize("name", ["VL-112026-Cosy1711", "VL-042026-Cosy0104"])
def test_a_card_reads_alike_from_either_pypdf_layout(name: str) -> None:
    """pypdf up to 7.1 puts every piece a card draws on a line of its own,
    7.2 keeps the pieces of one line together. An install keeps the pypdf it
    has, so both are read, to the same figures, kept as 6.21.4 and 7.2.0 put
    them whatever pypdf the suite runs on."""
    old = fixture_page("mega", f"Mega-FR-NG-B2C-{name}.pypdf6.txt")
    new = fixture_page("mega", f"Mega-FR-NG-B2C-{name}.pypdf72.txt")
    assert "Gaz naturel\nCosy Flex" in old
    assert "Gaz naturel Cosy Flex" in new
    snap = mega.parse_snapshot("mega_cosy_flex", REGION_FLANDERS, _card(name))
    assert mega.parse_snapshot("mega_cosy_flex", REGION_FLANDERS, old) == snap
    assert mega.parse_snapshot("mega_cosy_flex", REGION_FLANDERS, new) == snap


def test_card_for_another_product_is_refused() -> None:
    with pytest.raises(ExtractorError, match="Smart Fixed"):
        mega.parse_snapshot("mega_zen_fixed", REGION_WALLONIA, _card("WL-092026-Smart0809-Fixed"))
    with pytest.raises(ExtractorError, match="Offpeak Impact Flex"):
        mega.parse_snapshot(
            "mega_offpeak_flex", REGION_WALLONIA, _card("WL-092026-Offpeak-Impact-Var")
        )


def test_card_for_another_region_is_refused() -> None:
    with pytest.raises(ExtractorError):
        mega.parse_snapshot("mega_smart_flex", REGION_BRUSSELS, _card("WL-092026-Smart0109"))
    with pytest.raises(ExtractorError):
        mega.parse_snapshot(
            "mega_offpeak_impact", REGION_FLANDERS, _card("WL-092026-Offpeak-Impact-Var")
        )


def test_unknown_contract_is_refused() -> None:
    with pytest.raises(ExtractorError):
        mega.parse_snapshot("mega_dynamic", REGION_WALLONIA, _card("WL-092026-Smart0109"))


@pytest.mark.parametrize(
    "missing",
    [
        "La formule tarifaire pour le gaz",
        "Weekend ZTP (EGSI)",
        "La contribution énergétique est fixée à 0",
        "Coût du transport",
        "Prix du",
    ],
)
def test_card_that_lost_a_mandatory_figure_fails_loud(missing: str) -> None:
    text = _card("WL-092026-Smart0109")
    assert missing in text
    with pytest.raises(ExtractorError):
        mega.parse_snapshot("mega_smart_flex", REGION_WALLONIA, text.replace(missing, "x"))


def test_walloon_card_without_the_connection_fee_is_read() -> None:
    """The law's fee is billed whatever a card prints."""
    text = _card("WL-092026-Smart0109").replace("Redevance de raccordement", "x")
    snap = mega.parse_snapshot("mega_smart_flex", REGION_WALLONIA, text)
    assert snap.taxes.connection_fee == 0.0


def _listing() -> str:
    return fixture_page("mega", "cartes-tarifaires.html")


@pytest.mark.parametrize(
    ("contract", "region", "name"),
    [
        ("mega_smart_flex", REGION_WALLONIA, "WL-092026-Smart0109"),
        ("mega_smart_flex", REGION_BRUSSELS, "BX-092026-Smart0109"),
        ("mega_cosy_flex", REGION_FLANDERS, "VL-092026-Cosy0809"),
        # The gas Online Flex card, not the electricity "Online0109-Green".
        ("mega_online_flex", REGION_WALLONIA, "WL-092026-Online0109"),
        ("mega_prepaid_flex", REGION_WALLONIA, "WL-092026-Prepaid"),
        ("mega_offpeak_impact", REGION_WALLONIA, "WL-092026-Offpeak-Impact-Var"),
        ("mega_offpeak_fixed", REGION_BRUSSELS, "BX-092026-Offpeak-Bi0109-Fix"),
        ("mega_zen_fixed", REGION_FLANDERS, "VL-092026-Zen0109-Fixed"),
    ],
)
def test_listing_links_the_gas_card(contract: str, region: str, name: str) -> None:
    assert mega.card_url(_listing(), contract, region) == f"{_CDN}Mega-FR-NG-B2C-{name}.pdf"


def test_elements_no_tag_end_follows_are_read_past_in_time() -> None:
    """The listing patterns once looked to the next ">" again from every
    product element: 200 kB of elements that none followed, put in front of
    the real listing, took more than a minute. The listing still reads as
    it does alone."""
    name = mega._CONTRACTS_BY_ID["mega_smart_flex"].listing_name
    listing = f'data-product-element="{name}" ' * 8000 + _listing()
    started = time.monotonic()
    url = mega.card_url(listing, "mega_smart_flex", REGION_WALLONIA)
    catalog = mega.parse_catalog(listing)
    assert time.monotonic() - started < 1.0
    assert url == mega.card_url(_listing(), "mega_smart_flex", REGION_WALLONIA)
    assert catalog == mega.parse_catalog(_listing())


def test_index_rows_no_closing_follows_are_read_past_in_time() -> None:
    """The index row pattern once looked to the end of the page again from
    every row that no "</tr>" followed: 72 kB of them took 26 s."""
    started = time.monotonic()
    with pytest.raises(ExtractorError, match="index values not found"):
        mega.parse_index_page('<tr data-line="ZTP mensuel">' * 20000)
    assert time.monotonic() - started < 1.0


_BLANK_LINES = "\n" * 16000


def test_figures_after_blank_lines_are_read_past_in_time() -> None:
    """The figure patterns once split a run of blank lines after their label
    every way before failing: 16 000 of them after each of six labels, put
    in front of the real card, took 42 s. The card still reads as it does
    alone."""
    labels = (
        "Coût énergie (c€/kWh)",
        "Redevance fixe (€/an)",
        "Coût du transport",
        "Redevance de raccordement",
        "Consommation entre 0 et 12.000 kWh",
        "Consommation de plus de 12.000 kWh",
    )
    card = _card("WL-092026-Smart0109")
    crafted = "".join(f"{label}{_BLANK_LINES}x\n" for label in labels)
    started = time.monotonic()
    snap = mega.parse_snapshot("mega_smart_flex", REGION_WALLONIA, crafted + card)
    assert time.monotonic() - started < 1.0
    assert snap == mega.parse_snapshot("mega_smart_flex", REGION_WALLONIA, card)


def test_levy_amounts_after_blank_lines_are_read_past_in_time() -> None:
    """The Brussels levy amount pattern once split a run of blank lines
    after "/heure" every way before failing: 16 000 of them in the real
    card's table took 7,0 s. The card still reads as it does alone."""
    card = _card("BX-092026-Smart0109")
    heading = "Obligations de Service Public"
    crafted = card.replace(heading, f"{heading}\n/heure{_BLANK_LINES}x", 1)
    started = time.monotonic()
    snap = mega.parse_snapshot("mega_smart_flex", REGION_BRUSSELS, crafted)
    assert time.monotonic() - started < 1.0
    assert snap == mega.parse_snapshot("mega_smart_flex", REGION_BRUSSELS, card)


def test_a_table_label_left_open_is_read_past_in_time() -> None:
    """Every line after a label left open by "(" joins its row, which was
    grown and counted again whole at each one: 50 000 lines at the end of
    the real card's distribution table took 4 s. The card still reads as it
    does alone, the row being of no DSO's width."""
    card = _card("WL-092026-Smart0109")
    closing = "Taxes, redevances"
    crafted = card.replace(closing, "ORES (\n" + "a\n" * 50000 + closing, 1)
    assert crafted != card
    started = time.monotonic()
    snap = mega.parse_snapshot("mega_smart_flex", REGION_WALLONIA, crafted)
    assert time.monotonic() - started < 1.0
    assert snap == mega.parse_snapshot("mega_smart_flex", REGION_WALLONIA, card)


def test_blank_lines_after_a_product_heading_are_read_past_in_time() -> None:
    """The product pattern once took each blank line after "Gaz naturel" for
    the name in turn, scanning the lines after it again from each: 32 000
    lines holding a space, in front of the real card, took 12 s. The card
    still reads as it does alone."""
    card = _card("WL-092026-Smart0109")
    started = time.monotonic()
    snap = mega.parse_snapshot(
        "mega_smart_flex", REGION_WALLONIA, "Gaz naturel" + "\n " * 32000 + "\n" + card
    )
    assert time.monotonic() - started < 1.0
    assert snap == mega.parse_snapshot("mega_smart_flex", REGION_WALLONIA, card)


def test_a_product_name_holding_a_run_of_spaces_is_read_past_in_time() -> None:
    """The term after the name was looked for from every space of a run in
    it, to the end of the run each time: a name holding 16 000 spaces took
    5,4 s to be refused. A name is at most 80 characters, so that one names
    no product and the card's own heading is read."""
    card = _card("WL-092026-Smart0109")
    text = "Gaz naturel\nSmart" + " " * 16000 + "Flex\n(Variable)\n" + card
    started = time.monotonic()
    snap = mega.parse_snapshot("mega_smart_flex", REGION_WALLONIA, text)
    assert time.monotonic() - started < 1.0
    assert snap == mega.parse_snapshot("mega_smart_flex", REGION_WALLONIA, card)


def test_product_headings_along_one_line_are_read_past_in_time() -> None:
    """Read to the end of its line, the name was scanned again from every
    "Gaz naturel" along it: 20 000 of them took 26 s on a Raspberry Pi."""
    card = _card("WL-092026-Smart0109")
    started = time.monotonic()
    snap = mega.parse_snapshot(
        "mega_smart_flex", REGION_WALLONIA, "Gaz naturel x" * 20000 + "\n" + card
    )
    assert time.monotonic() - started < 1.0
    assert snap == mega.parse_snapshot("mega_smart_flex", REGION_WALLONIA, card)


def test_a_card_url_of_many_month_segments_is_read_in_time() -> None:
    """The URL month pattern looked along the rest of the URL from every
    "-MMYYYY-" in it: 32 000 of them in a folder's name took 12 s. Only the
    file name is read for its month."""
    url = f"{_CDN}Mega-FR-NG-B2C-WL-092026-" + "-123456-" * 32000 + "/x.pdf"
    started = time.monotonic()
    with pytest.raises(ExtractorError, match="no month in card URL"):
        mega.issued_urls(url, date(2026, 8, 1))
    assert time.monotonic() - started < 1.0


def test_every_contract_is_on_the_listing_where_it_is_sold() -> None:
    for contract in mega.EXTRACTOR.contracts:
        if contract.withdrawn is not None:
            continue
        for region in contract.regions:
            assert "-NG-B2C-" in mega.card_url(_listing(), contract.id, region)
    with pytest.raises(ExtractorError):
        mega.card_url(_listing(), "mega_offpeak_impact", REGION_FLANDERS)


def test_the_products_dropped_on_30_october_are_withdrawn() -> None:
    withdrawn = {c.id: c.withdrawn for c in mega.EXTRACTOR.contracts if c.withdrawn is not None}
    assert withdrawn == dict.fromkeys(
        ("mega_prepaid_flex", "mega_offpeak_flex", "mega_prepaid_fixed", "mega_offpeak_fixed"),
        date(2026, 10, 30),
    )


async def test_a_withdrawn_product_is_not_fetched() -> None:
    listing = AsyncMock(return_value=_listing())
    with (
        patch.object(mega, "fetch_text", listing),
        pytest.raises(ExtractorError, match="Mega withdrew Mega Prepaid Flex on 2026-10-30"),
    ):
        await mega.fetch(AsyncMock(), "mega_prepaid_flex", REGION_WALLONIA)
    listing.assert_not_called()


@pytest.mark.parametrize(
    ("contract", "name"),
    [
        ("mega_prepaid_fixed", "WL-092026-Prepaid0109-Fix"),
        # No issue date in the name: the month's only one.
        ("mega_offpeak_flex", "WL-092026-Offpeak-Bi-Var"),
    ],
)
async def test_a_withdrawn_products_past_month_is_built_off_its_last_card(
    contract: str, name: str
) -> None:
    """The listing no longer links it: its October card's name is moved to
    the month asked for, as the listing's link would have been."""
    listing = AsyncMock(return_value=_listing())
    fetched = AsyncMock(return_value=_card(name))
    with (
        freeze_time(datetime(2026, 11, 15, 12)),
        patch.object(mega, "fetch_text", listing),
        patch.object(mega, "head_headers", _cdn(name)),
        patch.object(mega, "fetch_pdf_text", fetched),
    ):
        snap = await mega.fetch_for_month(AsyncMock(), contract, REGION_WALLONIA, date(2026, 9, 1))
    assert snap is not None
    assert snap.publication_label == "2026-09"
    assert fetched.call_args.args[1] == f"{_CDN}Mega-FR-NG-B2C-{name}.pdf"
    listing.assert_not_called()


def test_a_region_left_off_the_listing_is_rewritten_from_another() -> None:
    """The Walloon Smart Flex block gone for a day: the card is still where
    the other regions' links say, with the Walloon segment."""
    listing = _listing().replace(
        'href="https://my.mega.be/resources/tarif/Mega-FR-NG-B2C-WL-092026-Smart0109.pdf"',
        'href="https://my.mega.be/resources/tarif/removed.pdf"',
    )
    assert mega.card_url(listing, "mega_smart_flex", REGION_WALLONIA) == (
        f"{_CDN}Mega-FR-NG-B2C-WL-092026-Smart0109.pdf"
    )


def test_a_product_still_sold_off_the_listing_is_built_off_its_last_card() -> None:
    """The November 2026 listing dropped Zen Fixed in every region while Mega
    still sold it and published its card: October's name, moved to this
    month, stands in for the link."""
    listing = _listing().replace('data-product-element="Zen Fixed"', 'data-product-element="x"')
    with freeze_time(datetime(2026, 11, 15, 12)):
        url = mega.card_url(listing, "mega_zen_fixed", REGION_WALLONIA)
    assert url == f"{_CDN}Mega-FR-NG-B2C-WL-112026-Zen0111-Fix.pdf"


def test_a_product_no_region_lists_without_a_last_card_is_refused() -> None:
    listing = _listing().replace('data-product-element="Smart Flex"', 'data-product-element="x"')
    with pytest.raises(ExtractorError, match="no WL card on the listing"):
        mega.card_url(listing, "mega_smart_flex", REGION_WALLONIA)


@pytest.mark.parametrize(
    ("current", "until", "expected"),
    [
        (
            "WL-092026-Cosy0809",
            date(2026, 8, 3),
            ["Cosy0308", "Cosy0208", "Cosy0108", "Cosy"],
        ),
        ("WL-092026-Smart0809-Fixed", date(2026, 8, 1), ["Smart0108-Fixed", "Smart-Fixed"]),
        (
            "WL-092026-Offpeak-Bi0109-Fix",
            date(2026, 7, 1),
            ["Offpeak-Bi0107-Fix", "Offpeak-Bi-Fix"],
        ),
        # The listing's own month and another year.
        ("WL-092026-Zen0109-Fixed", date(2026, 9, 1), ["Zen0109-Fixed", "Zen-Fixed"]),
        ("WL-092026-Zen0109-Fixed", date(2025, 12, 1), ["Zen0112-Fixed", "Zen-Fixed"]),
        # An issue date of an earlier month than the link's.
        ("WL-012027-Smart1112-Fixed", date(2027, 1, 1), ["Smart0101-Fixed", "Smart-Fixed"]),
        ("WL-012027-Cosy1112", date(2026, 12, 2), ["Cosy0212", "Cosy0112", "Cosy"]),
        # No issue date in the suffix.
        ("WL-092026-Prepaid", date(2026, 8, 31), ["Prepaid"]),
        ("WL-092026-Offpeak-Bi-Var", date(2026, 8, 31), ["Offpeak-Bi-Var"]),
    ],
)
def test_the_names_a_months_cards_can_have(current: str, until: date, expected: list[str]) -> None:
    urls = mega.issued_urls(f"{_CDN}Mega-FR-NG-B2C-{current}.pdf", until)
    assert urls == [f"{_CDN}Mega-FR-NG-B2C-WL-{until:%m%Y}-{name}.pdf" for name in expected]


async def test_fetch_reads_the_card_the_listing_links() -> None:
    with (
        patch.object(mega, "fetch_text", AsyncMock(return_value=_listing())),
        patch.object(mega, "head_headers", _cdn("BX-092026-Smart0109")) as head,
        patch.object(
            mega, "fetch_pdf_text", AsyncMock(return_value=_card("BX-092026-Smart0109"))
        ) as fetched,
    ):
        snap = await mega.fetch(AsyncMock(), "mega_smart_flex", REGION_BRUSSELS)
    url = f"{_CDN}Mega-FR-NG-B2C-BX-092026-Smart0109.pdf"
    assert fetched.call_args.args[1] == url
    assert snap.source_url == url
    assert set(snap.dsos) == {DSO_SIBELGA}
    assert head.call_count == 1


def _january_listing() -> str:
    """The links as Mega had them on 1 January 2027: the month moved, the
    issue date still December's."""
    return _listing().replace("-092026-Smart0109.pdf", "-012027-Smart0112.pdf")


async def _january(head: AsyncMock, fetched: AsyncMock) -> SupplierSnapshot:
    with (
        freeze_time(datetime(2027, 1, 3, 12)),
        patch.object(mega, "fetch_text", AsyncMock(return_value=_january_listing())),
        patch.object(mega, "head_headers", head),
        patch.object(mega, "fetch_pdf_text", fetched),
    ):
        return await mega.fetch(AsyncMock(), "mega_smart_flex", REGION_WALLONIA)


async def test_a_link_to_no_card_is_read_under_the_month_s_issue_date() -> None:
    head = _cdn("WL-012027-Smart0101")
    snap = await _january(head, AsyncMock(return_value=_card("WL-012027-Smart0101")))
    assert _name(snap.source_url) == "WL-012027-Smart0101"
    assert snap.publication_label == "2027-01"
    assert [_name(call.args[1]) for call in head.call_args_list] == [
        "WL-012027-Smart0112",
        "WL-012027-Smart0301",
        "WL-012027-Smart0201",
        "WL-012027-Smart0101",
        "WL-012027-Smart",
    ]
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    # "66,04€ + ZTP x 1,08 + 1,6 c€/kWh" before VAT, "Redevance fixe (€/an) 70".
    assert (energy.index, energy.formula) == ("ZTP mensuel", "ZTP x 1,08 + 1,6 c€/kWh")
    assert energy.yearly_fixed_fee == pytest.approx(70.0)
    # "Compteur mono-horaire : 9.96", December's ZTP of 72,20 in the formula.
    assert energy.price == pytest.approx(0.0996)
    assert energy.at(72.20) == pytest.approx(energy.price, abs=5e-5)


def test_a_formula_with_another_yearly_fee_is_refused() -> None:
    text = _card("WL-012027-Smart0101")
    other = text.replace("66,04€", "70,00€")
    assert other != text
    with pytest.raises(ExtractorError, match="disagree on the yearly fee"):
        mega.parse_snapshot("mega_smart_flex", REGION_WALLONIA, other)


async def test_a_link_to_no_card_fails_as_one_where_the_month_has_none() -> None:
    """Brussels's Cosy cards were listed and not published."""
    missing = ExtractorError("expected a PDF at https://x, got a web page")
    fetched = AsyncMock(side_effect=missing)
    with pytest.raises(ExtractorError, match="got a web page"):
        await _january(_cdn(), fetched)
    assert _name(fetched.call_args.args[1]) == "WL-012027-Smart0112"


async def test_a_card_not_asked_for_is_no_card_missing() -> None:
    fetched = AsyncMock()
    with pytest.raises(ExtractorError, match="network error"):
        await _january(_cdn("WL-012027-Smart0101", down="WL-012027-Smart0201"), fetched)
    fetched.assert_not_called()


async def test_off_peak_impact_is_read_while_unlisted() -> None:
    """Off the listing with the January 2027 cards, its card on the CDN."""
    listing = _listing().replace('data-product-element="Off-peak Impact"', 'data-x="x"')
    name = "WL-012027-Offpeak-Impact-Var"
    with (
        freeze_time(datetime(2027, 1, 3, 12)),
        patch.object(mega, "fetch_text", AsyncMock(return_value=listing)),
        patch.object(mega, "head_headers", _cdn(name)),
        patch.object(mega, "fetch_pdf_text", AsyncMock(return_value=_card(name))),
    ):
        snap = await mega.fetch(AsyncMock(), "mega_offpeak_impact", REGION_WALLONIA)
    assert _name(snap.source_url) == name
    assert snap.publication_label == "2027-01"
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    # "TTF x 1,08 + 0,5 c€/kWh", "Compteur mono-horaire : 8.86", "(€/an) 75".
    assert energy.formula == "TTF x 1,08 + 0,5 c€/kWh"
    assert energy.price == pytest.approx(0.0886)
    assert energy.yearly_fixed_fee == pytest.approx(75.0)
    assert "mega_offpeak_impact" in mega.parse_catalog(listing)


async def test_fetch_for_month_reads_the_only_card_of_the_month() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(mega, "fetch_text", AsyncMock(return_value=_listing())),
        patch.object(mega, "head_headers", _cdn("WL-082026-Cosy0108")),
        patch.object(
            mega, "fetch_pdf_text", AsyncMock(return_value=_card("WL-082026-Cosy0108"))
        ) as fetched,
    ):
        snap = await mega.fetch_for_month(
            AsyncMock(), "mega_cosy_flex", REGION_WALLONIA, date(2026, 8, 1)
        )
    assert fetched.call_args.args[1] == f"{_CDN}Mega-FR-NG-B2C-WL-082026-Cosy0108.pdf"
    assert snap is not None
    assert snap.publication_label == "2026-08"
    assert snap.valid_until == date(2026, 8, 31)
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    # The August card's own formula, and its price at July's index.
    assert energy.formula == "ZTP x 1,08 + 1 c€/kWh"
    assert energy.at(_index()["ZTP mensuel"]["2026-07"]) == pytest.approx(0.0716, abs=5e-5)


# April 2026 as Mega's CDN has it: Cosy Flex issued on the 1st and the 8th.
_APRIL = ("VL-042026-Cosy0104", "VL-042026-Cosy0804")


async def _april(day: date | None, head: AsyncMock) -> str | None:
    """The name of the card of April 2026 read for ``day``, or for the
    month."""
    fetched = AsyncMock(return_value=_card("VL-042026-Cosy0104"))
    asked = (AsyncMock(), "mega_cosy_flex", REGION_FLANDERS)
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(mega, "fetch_text", AsyncMock(return_value=_listing())),
        patch.object(mega, "head_headers", head),
        patch.object(mega, "fetch_pdf_text", fetched),
    ):
        if day is None:
            snap = await mega.fetch_for_month(*asked, date(2026, 4, 1))
        else:
            snap = await mega.fetch_on_day(*asked, day)
    if snap is None:
        fetched.assert_not_called()
        return None
    assert snap.source_url == fetched.call_args.args[1]
    return _name(snap.source_url)


@pytest.mark.parametrize(
    ("day", "card"),
    [
        (None, "VL-042026-Cosy0804"),
        (date(2026, 4, 1), "VL-042026-Cosy0104"),
        (date(2026, 4, 7), "VL-042026-Cosy0104"),
        (date(2026, 4, 8), "VL-042026-Cosy0804"),
        (date(2026, 4, 30), "VL-042026-Cosy0804"),
    ],
)
async def test_a_reissued_card_counts_from_the_day_in_its_name(day: date | None, card: str) -> None:
    """Without a day the month's card is the last one issued in it, the one
    in force when the month ended."""
    head = _cdn(*_APRIL)
    assert await _april(day, head) == card
    # No name of a later day is asked for.
    last = 30 if day is None else day.day
    assert _name(head.call_args_list[0].args[1]) == f"VL-042026-Cosy{last:02d}04"
    assert mega.EXTRACTOR.fetch_on_day is mega.fetch_on_day


@pytest.mark.parametrize("day", [None, date(2026, 4, 20)])
async def test_a_card_without_a_day_in_its_name_is_read_where_none_has_one(
    day: date | None,
) -> None:
    """Mega put the day in Cosy Flex's name in March 2025. In March 2026 the
    CDN held Zen Fixed's cards under both: the ones with a day say which."""
    assert await _april(day, _cdn("VL-042026-Cosy")) == "VL-042026-Cosy"
    assert await _april(day, _cdn("VL-042026-Cosy", *_APRIL)) == "VL-042026-Cosy0804"


@pytest.mark.parametrize("day", [None, date(2026, 4, 20)])
async def test_a_month_mega_has_no_card_for(day: date | None) -> None:
    """Every name answered with a web page is no card, for a day too: taken
    for a failure that may pass, the day would be asked every hour."""
    head = _cdn()
    assert await _april(day, head) is None
    # Each day once, then the name without one.
    asked = [call.args[1] for call in head.call_args_list]
    assert len(set(asked)) == len(asked) == (31 if day is None else 21)


@pytest.mark.parametrize("day", [None, date(2026, 4, 20)])
async def test_a_later_name_that_does_not_answer_is_not_taken_for_missing(
    day: date | None,
) -> None:
    """The card of the 1st would be read for the month, and kept. A name
    from before the card in force says nothing of it."""
    with pytest.raises(ExtractorError, match="network error fetching"):
        await _april(day, _cdn(*_APRIL, down="VL-042026-Cosy1504"))
    assert await _april(day, _cdn(*_APRIL, down="VL-042026-Cosy0504")) == "VL-042026-Cosy0804"


async def test_a_404_is_a_card_missing() -> None:
    """What the archive's replay answers for a card its row did not read."""
    head = AsyncMock(side_effect=ExtractorError("HTTP 404 fetching x"))
    assert await _april(date(2026, 4, 20), head) is None


async def test_fetch_on_day_ignores_a_region_the_product_is_not_sold_in() -> None:
    for contract, region in (("mega_offpeak_impact", REGION_BRUSSELS), ("nope", REGION_WALLONIA)):
        assert await mega.fetch_on_day(AsyncMock(), contract, region, date(2026, 8, 5)) is None


async def test_fetch_for_month_counts_the_month_in_brussels_time() -> None:
    """Just after midnight on 1 September in Brussels a UTC host is still on
    31 August: September is the current month, not a future one."""
    with (
        freeze_time(datetime(2026, 8, 31, 22, 30)),
        patch.object(mega, "fetch_text", AsyncMock(return_value=_listing())),
        patch.object(mega, "head_headers", _cdn("WL-092026-Cosy0109", "WL-092026-Cosy0809")),
        patch.object(
            mega, "fetch_pdf_text", AsyncMock(return_value=_card("WL-092026-Cosy0809"))
        ) as fetched,
    ):
        snap = await mega.fetch_for_month(
            AsyncMock(), "mega_cosy_flex", REGION_WALLONIA, date(2026, 9, 1)
        )
    assert snap is not None
    # Nor is the card of the 8th in force yet.
    assert fetched.call_args.args[1] == f"{_CDN}Mega-FR-NG-B2C-WL-092026-Cosy0109.pdf"


async def test_fetch_for_month_refuses_a_card_for_another_month() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(mega, "fetch_text", AsyncMock(return_value=_listing())),
        patch.object(mega, "head_headers", _cdn("WL-082026-Smart0108")),
        patch.object(
            mega, "fetch_pdf_text", AsyncMock(return_value=_card("WL-092026-Smart0109"))
        ) as fetched,
    ):
        assert (
            await mega.fetch_for_month(
                AsyncMock(), "mega_smart_flex", REGION_WALLONIA, date(2026, 8, 1)
            )
            is None
        )
    fetched.assert_called_once()


@pytest.mark.parametrize("failing", ["fetch_text", "head_headers", "fetch_pdf_text"])
async def test_fetch_for_month_raises_on_a_transient_failure(failing: str) -> None:
    mocks = {
        "fetch_text": AsyncMock(return_value=_listing()),
        "head_headers": _cdn("WL-082026-Cosy0108"),
        "fetch_pdf_text": AsyncMock(return_value=_card("WL-082026-Cosy0108")),
    }
    mocks[failing] = AsyncMock(side_effect=ExtractorError("HTTP 503 fetching x"))
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.multiple(mega, **mocks),
        pytest.raises(ExtractorError, match="HTTP 503"),
    ):
        await mega.fetch_for_month(AsyncMock(), "mega_cosy_flex", REGION_WALLONIA, date(2026, 8, 1))


async def test_the_running_month_is_on_the_last_card_issued_by_today() -> None:
    """Asked for once the listing links the next month's card: one put up for
    a day to come is not in force."""
    head = _cdn("WL-092026-Smart0109", "WL-092026-Smart2809")
    with (
        freeze_time(datetime(2026, 9, 27, 12)),
        patch.object(mega, "fetch_text", AsyncMock(return_value=_listing())),
        patch.object(mega, "head_headers", head),
        patch.object(
            mega, "fetch_pdf_text", AsyncMock(return_value=_card("WL-092026-Smart0109"))
        ) as fetched,
    ):
        snap = await mega.fetch_for_month(
            AsyncMock(), "mega_smart_flex", REGION_WALLONIA, date(2026, 9, 1)
        )
    assert snap is not None
    assert _name(fetched.call_args.args[1]) == "WL-092026-Smart0109"
    assert _name(head.call_args_list[0].args[1]) == "WL-092026-Smart2709"


async def test_fetch_for_month_does_not_ask_for_the_future() -> None:
    listing = AsyncMock(return_value=_listing())
    with freeze_time(datetime(2026, 9, 15, 12)), patch.object(mega, "fetch_text", listing):
        assert (
            await mega.fetch_for_month(
                AsyncMock(), "mega_smart_flex", REGION_WALLONIA, date(2026, 10, 1)
            )
            is None
        )
    listing.assert_not_called()


async def test_fetch_for_month_ignores_a_region_the_product_is_not_sold_in() -> None:
    assert (
        await mega.fetch_for_month(
            AsyncMock(), "mega_offpeak_impact", REGION_BRUSSELS, date(2026, 8, 1)
        )
        is None
    )


def test_index_page_reads_both_series_by_delivery_month() -> None:
    table = _index()
    assert set(table) == {"ZTP mensuel", "TTF1"}
    # "01-08-2026 01-09-2026 EUR0.0617121" in EUR/kWh, kept in EUR/MWh.
    assert table["ZTP mensuel"]["2026-08"] == pytest.approx(61.7121)
    assert table["ZTP mensuel"]["2026-07"] == pytest.approx(53.26036)
    assert table["ZTP mensuel"]["2023-01"] == pytest.approx(62.00871)
    assert table["TTF1"]["2026-08"] == pytest.approx(61.54081)
    assert table["TTF1"]["2021-01"] == pytest.approx(20.33607)
    # One value per month, gap free, and September is not known yet.
    assert len(table["ZTP mensuel"]) == 44
    assert len(table["TTF1"]) == 68
    assert "2026-09" not in table["ZTP mensuel"]


@pytest.mark.parametrize(
    ("heading", "value"),
    [
        # A hundred and a thousand times off, read as €/kWh.
        ("Prix c€/kWh <small>(htva)</small>", "€6.17121"),
        ("Prix €/MWh <small>(htva)</small>", "€61.7121"),
        # Including VAT, or no heading for the column at all.
        ("Prix €/kWh <small>(tvac)</small>", "€0.0654148"),
        ("Prix", "€0.0617121"),
    ],
)
def test_index_page_headed_in_another_unit_is_refused(heading: str, value: str) -> None:
    """Each table is headed "Du | Au | Prix €/kWh (htva)", the only
    statement of the unit its values are in."""
    page = fixture_page("mega", "indexation-de-nos-produits-variables.html")
    printed = "Prix €/kWh <small>(htva)</small>"
    assert page.count(printed) == 14
    assert page.count("€0.0617121") == 1
    restated = page.replace(printed, heading).replace("€0.0617121", value)
    with pytest.raises(ExtractorError, match=r"index values not found: TTF1, ZTP mensuel \(read"):
        mega.parse_index_page(restated)


def test_index_table_printed_again_in_another_unit_is_not_read() -> None:
    """Engie's page gained a second table in c€/kWh in November 2026. The
    same on Mega's page, its ZTP table repeated in c€/kWh after the one in
    €/kWh, leaves every value as the first table gives it."""
    page = fixture_page("mega", "indexation-de-nos-produits-variables.html")
    start = page.rindex("<table", 0, page.index('data-line="ZTP mensuel"'))
    again = page[start : page.index("</table>", start) + len("</table>")]
    assert again.count("Prix €/kWh") == 1
    assert again.count("€0.0617121") == 1
    again = again.replace("Prix €/kWh", "Prix c€/kWh").replace("€0.0617121", "€6.17121")
    assert mega.parse_index_page(page + again) == mega.parse_index_page(page)
    assert mega.parse_index_page(page)["ZTP mensuel"]["2026-08"] == pytest.approx(61.7121)


def test_index_page_without_the_series_fails_loud() -> None:
    page = fixture_page("mega", "indexation-de-nos-produits-variables.html")
    with pytest.raises(ExtractorError, match="TTF1"):
        mega.parse_index_page(page.replace('data-line="TTF1"', 'data-line="gone"'))


async def test_fetch_index_reads_mega_s_page() -> None:
    page = fixture_page("mega", "indexation-de-nos-produits-variables.html")
    with patch.object(mega, "fetch_text", AsyncMock(return_value=page)) as fetched:
        table = await mega.fetch_index(AsyncMock())
    assert fetched.call_args.args[1] == mega._INDEX_URL
    assert table["TTF1"]["2026-07"] == pytest.approx(53.28965)


def test_contracts_and_regions() -> None:
    by_id = {c.id: c for c in mega.EXTRACTOR.contracts}
    assert len(by_id) == 12
    assert by_id["mega_offpeak_impact"].regions == frozenset({REGION_WALLONIA})
    assert by_id["mega_smart_flex"].regions == frozenset(
        {REGION_FLANDERS, REGION_WALLONIA, REGION_BRUSSELS}
    )
    assert {c.kind for c in by_id.values()} == {"fixed", "indexed"}
    assert sum(c.kind == "indexed" for c in by_id.values()) == 6
    assert not any(c.professional for c in by_id.values())


_SOLD = {
    "mega_smart_flex",
    "mega_cosy_flex",
    "mega_online_flex",
    "mega_offpeak_impact",
    "mega_smart_fixed",
    "mega_cosy_fixed",
    "mega_online_fixed",
    "mega_zen_fixed",
}


def test_the_listing_names_the_gas_products_sold() -> None:
    """Every product whose element links a residential gas card, the SME
    cards and the electricity ones left out. The listing of September 2026
    still linked the off-peak and prepaid products, withdrawn since."""
    assert mega.parse_catalog(fixture_page("mega", "cartes-tarifaires_2026-11.html")) == _SOLD
    assert mega.parse_catalog(fixture_page("mega", "cartes-tarifaires.html")) == _SOLD | {
        "mega_offpeak_flex",
        "mega_offpeak_fixed",
        "mega_prepaid_flex",
        "mega_prepaid_fixed",
    }


def test_a_product_read_off_its_last_card_is_sold_while_unlisted() -> None:
    """Zen Fixed left the listing for the first days of November 2026 while
    it was still sold; a name no contract has is named after it."""
    november = fixture_page("mega", "cartes-tarifaires_2026-11.html")
    unlisted = november.replace('data-product-element="Zen Fixed"', 'data-x="Zen Fixed"')
    assert unlisted != november
    assert mega.parse_catalog(unlisted) == _SOLD
    renamed = november.replace('data-product-element="Cosy Flex"', 'data-product-element="Cosy Go"')
    assert mega.parse_catalog(renamed) == _SOLD - {"mega_cosy_flex"} | {"mega_cosy_go"}


async def test_discover_reads_the_listing() -> None:
    assert mega.EXTRACTOR.discover is mega.discover
    page = fixture_page("mega", "cartes-tarifaires_2026-11.html")
    with patch.object(mega, "fetch_text", AsyncMock(return_value=page)) as fetched:
        assert await mega.discover(AsyncMock()) == _SOLD
    assert fetched.call_args.args[1] == "https://www.mega.be/fr/energie/cartes-tarifaires"


def test_the_formula_of_january_2024_names_ttf1() -> None:
    """The index under the name Mega's indexation page gives it, over the
    same definition: "TTF1 x 1,1 + 0,9 c€/kWh"."""
    text = _card("WL-092026-Offpeak-Bi-Var")
    assert "TTF x " in text
    as_printed = mega.parse_snapshot("mega_offpeak_flex", REGION_WALLONIA, text)
    january = text.replace("TTF x ", "TTF1 x ")
    read = mega.parse_snapshot("mega_offpeak_flex", REGION_WALLONIA, january)
    assert isinstance(read.energy, IndexedRates) and isinstance(as_printed.energy, IndexedRates)
    assert (read.energy.index, read.energy.factor, read.energy.base) == (
        "TTF1",
        as_printed.energy.factor,
        as_printed.energy.base,
    )
