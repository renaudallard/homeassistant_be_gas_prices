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

"""Luminus gas card extractor, against the September and October 2026 cards."""

from __future__ import annotations

import calendar
import time
from collections.abc import Callable
from datetime import date, datetime
from functools import cache
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from freezegun import freeze_time

from custom_components.be_gas_prices.bill import IndexValue, index_for
from custom_components.be_gas_prices.const import (
    DSO_FLUVIUS_ANTWERPEN,
    DSO_FLUVIUS_KEMPEN,
    DSO_ORES,
    DSO_RESA,
    FLUVIUS_KEYS,
    REGION_BRUSSELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
    TIER_T1,
    TIER_T2,
    TIER_T3,
)
from custom_components.be_gas_prices.providers import _pdf, luminus
from custom_components.be_gas_prices.providers._pdf import fetch_pdf_text
from custom_components.be_gas_prices.providers._rates import FixedRates, IndexedRates
from custom_components.be_gas_prices.providers.base import ExtractorError
from tests import FIXTURES, approx, fixture_page, fixture_text

_COMFYFLEX_W = "LUMINUS_PL_202609_ZGR2A0_FR_WAL_ComfyFlex_Gas_1_year_Online_Sales_Luminusbe.pdf"
_COMFYFLEX_V = "LUMINUS_PL_202609_ZGR2A0_FR_FLA_ComfyFlex_Gas_1_year_Online_Sales_Luminusbe.pdf"
_COMFYFLEX_PLUS_W = (
    "LUMINUS_PL_202609_ZGR2A0I_FR_WAL_ComfyFlex_Gas_1_year_Online_Sales_Luminusbe.pdf"
)
_MAXXFLEX_W = "LUMINUS_PL_202609_ZGR2A2X_FR_WAL_MaxxFlex_Gas_2_year_Online_Sales_Luminusbe.pdf"
_MAXXFLEX_V = "LUMINUS_PL_202609_ZGR2A2X_FR_FLA_MaxxFlex_Gas_2_year_Online_Sales_Luminusbe.pdf"
_BASICFLEX_W = "LUMINUS_PL_202609_ZGR1A0D_FR_WAL_BasicFlex_Gas_0_year_Online_Sales_Luminusbe.pdf"
_COMFY_W = "LUMINUS_PL_202609_ZGR2B0_FR_WAL_Comfy_Gas_0_year_Online_Sales_Luminusbe.pdf"
_COMFY_PLUS_W = "LUMINUS_PL_202609_ZGR2B0I_FR_WAL_Comfy_Gas_0_year_Online_Sales_Luminusbe.pdf"
_MAXXFIX_W = "LUMINUS_PL_202609_ZGR2B2X_FR_WAL_MaxxFix_Gas_2_year_Online_Sales_Luminusbe.pdf"
_BASICFIX_W = "LUMINUS_PL_202609_ZGR1B2D_FR_WAL_BasicFix_Gas_2_year_Online_Sales_Luminusbe.pdf"
_COMFYFLEX_2025 = (
    "LUMINUS_PL_202512_ZGR2A0_FR_FLA_ComfyFlex_Gas_1_year_Direct_Mail_Archive_Price_Lists.pdf"
)
_BASICFIX_2025 = (
    "LUMINUS_PL_202512_ZGR1B2D_FR_FLA_BasicFix_Gas_2_year_Direct_Mail_Archive_Price_Lists.pdf"
)
_COMFYFLEX_W_OCTOBER = "current_ComfyFlex_Gaz_Wallonia_2026-10.pdf"
_BASICFIX_V_OCTOBER = "current_BasicFix_Gaz_Flanders_2026-10.pdf"
_COMFYFLEX_W_JANUARY = "current_ComfyFlex_Gaz_Wallonia_2027-01.pdf"
_COMFYFLEX_V_JANUARY = "current_ComfyFlex_Gaz_Flanders_2027-01.pdf"
_MAXXFLEX_W_JANUARY = "current_MaxxFlex_Gaz_Wallonia_2027-01.pdf"
_BASICFIX_V_JANUARY = "current_BasicFix_Gaz_Flanders_2027-01.pdf"
_ARCHIVE_AUGUST = "archive_ComfyFlex_Gaz_Wallonia_2026-08.pdf"
_ARCHIVE_FEBRUARY = "archive_ComfyFlex_Gaz_Wallonia_2026-02.pdf"
_ARCHIVE_PRODUCTS = "archive_products_Gas_Wallonia_2026-08.json"
_INDEX_PDF = "file-52a69f0e2a8fdd2905723e58474ddc38bd49de04-pdf.pdf"
_INDEX_PAGE = "parametres-d-indexation_fr.html"

# The card prints its formula coefficients rounded ("Les montants mentionnes
# sont arrondis") and its price to 0,01 c EUR/kWh, so the formula at the named
# index lands within 0,01 c EUR/kWh of the printed price, not exactly on it.
_ROUNDING = 1e-4


def _card(name: str) -> str:
    return fixture_text("luminus", name)


@cache
def _index_text() -> str:
    """pdfplumber takes seconds on the index PDF, so it is read once."""
    return luminus.index_table_text((FIXTURES / "luminus" / _INDEX_PDF).read_bytes())


def test_february_2026_card_without_the_tarif_heading_is_read() -> None:
    """The February 2026 indexed cards go from the tax block's footnotes
    straight on to the VAT note, with no "INFORMATION SUR VOTRE TARIF"."""
    text = _card(_ARCHIVE_FEBRUARY)
    assert "INFORMATION SUR VOTRE TARIF" not in text
    snap = luminus.parse_snapshot("luminus_comfyflex", REGION_WALLONIA, text)
    assert snap.publication_label == "2026-02"
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    # "0,1000 x TTF DAHW + 0,0000 x TTF 1-0-3 + 1,8688", excluding VAT.
    assert energy.base == pytest.approx(0.018688 * 1.06)
    assert snap.taxes.energy_contribution == pytest.approx(0.001058)
    assert snap.taxes.connection_fee == pytest.approx(0.000075)
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.008724)),
        (None, pytest.approx(0.009623)),
    )


def test_comfyflex_indexes_quarterly_on_ttf_dahw() -> None:
    """The printed price is the formula at the last closed quarter's value
    ("TTF DAHW = 45,65 EUR/MWh (valeur de l'indice du 2ieme trimestre 2026)"),
    known only once the quarter is over."""
    snap = luminus.parse_snapshot("luminus_comfyflex", REGION_WALLONIA, _card(_COMFYFLEX_W))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "TTF DAHW"
    assert energy.period == "quarter"
    assert not energy.settled
    assert energy.price == pytest.approx(0.0700)
    assert energy.yearly_fixed_fee == pytest.approx(50.0)
    # "0,1004 x TTF DAHW + 0,0000 x TTF 1-0-3 + 2,0204" in c EUR/kWh excluding
    # VAT, grossed up by the card's 6%.
    assert energy.factor == pytest.approx(0.001004 * 1.06)
    assert energy.base == pytest.approx(0.020204 * 1.06)
    assert energy.formula == "0,1004 x TTF DAHW + 0,0000 x TTF 1-0-3 + 2,0204"
    assert energy.at(45.65) == pytest.approx(0.0700, abs=_ROUNDING)
    assert snap.publication_label == "2026-09"
    assert snap.valid_until == date(2026, 9, 30)
    assert snap.taxes.card_vat_rate == pytest.approx(0.06)


def test_flanders_card_prices_the_energy_differently() -> None:
    snap = luminus.parse_snapshot("luminus_comfyflex", REGION_FLANDERS, _card(_COMFYFLEX_V))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    # "+ 1,8004" against Wallonia's 2,0204, on the same index value.
    assert energy.base == pytest.approx(0.018004 * 1.06)
    assert energy.price == pytest.approx(0.0677)
    assert energy.at(45.65) == pytest.approx(0.0677, abs=_ROUNDING)


def test_comfyflex_plus_is_its_own_card() -> None:
    snap = luminus.parse_snapshot(
        "luminus_comfyflex_plus", REGION_WALLONIA, _card(_COMFYFLEX_PLUS_W)
    )
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.base == pytest.approx(0.023954 * 1.06)
    assert energy.price == pytest.approx(0.0740)
    assert energy.at(45.65) == pytest.approx(0.0740, abs=_ROUNDING)


@pytest.mark.parametrize(
    ("name", "region", "base", "price"),
    [
        # "TTF DAH M = 61,438 EUR/MWh (valeur de l'indice de aout 2026)",
        # "0,1001 x TTF DAH M + 1,5650".
        (_MAXXFLEX_W, REGION_WALLONIA, 0.015650, 0.0818),
        # "+ 1,3450": 7,9446 at the rounded coefficients against 7,95 printed.
        (_MAXXFLEX_V, REGION_FLANDERS, 0.013450, 0.0795),
    ],
)
def test_maxxflex_indexes_on_the_delivery_month(
    name: str, region: str, base: float, price: float
) -> None:
    snap = luminus.parse_snapshot("luminus_maxxflex", region, _card(name))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "TTF DAH M"
    assert energy.period == "month"
    assert not energy.settled
    assert energy.factor == pytest.approx(0.001001 * 1.06)
    assert energy.base == pytest.approx(base * 1.06)
    assert energy.price == pytest.approx(price)
    assert energy.at(61.438) == pytest.approx(price, abs=_ROUNDING)


def test_basicflex_indexes_on_the_rlp_weighted_month() -> None:
    snap = luminus.parse_snapshot("luminus_basicflex", REGION_WALLONIA, _card(_BASICFLEX_W))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    # "TTF DAH RLP M = 61,637 EUR/MWh", "0,1001 x TTF DAH RLP M + 0,5609".
    assert energy.index == "TTF DAH RLP M"
    assert energy.period == "month"
    assert energy.base == pytest.approx(0.005609 * 1.06)
    assert energy.price == pytest.approx(0.0714)
    assert energy.yearly_fixed_fee == pytest.approx(20.0)
    assert energy.at(61.637) == pytest.approx(0.0714, abs=_ROUNDING)


@pytest.mark.parametrize(
    ("contract", "name", "price", "fee"),
    [
        ("luminus_comfy", _COMFY_W, 0.0960, 50.0),
        ("luminus_comfy_plus", _COMFY_PLUS_W, 0.1003, 50.0),
        ("luminus_maxxfix", _MAXXFIX_W, 0.0902, 50.0),
        ("luminus_basicfix", _BASICFIX_W, 0.0768, 20.0),
    ],
)
def test_fixed_cards(contract: str, name: str, price: float, fee: float) -> None:
    snap = luminus.parse_snapshot(contract, REGION_WALLONIA, _card(name))
    assert snap.energy == FixedRates(price=approx(price), yearly_fixed_fee=fee)


def test_october_2026_titles_without_the_brand_are_read() -> None:
    """From October 2026 the title drops the brand: "ComfyFlex Gaz(octobre
    2026)", "BasicFix Online Gaz(octobre 2026)"."""
    text = _card(_COMFYFLEX_W_OCTOBER)
    assert "ComfyFlex Gaz(octobre 2026)" in text
    assert "Luminus ComfyFlex Gaz(" not in text
    snap = luminus.parse_snapshot("luminus_comfyflex", REGION_WALLONIA, text)
    assert snap.publication_label == "2026-10"
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.price == pytest.approx(0.0700)
    assert energy.yearly_fixed_fee == 50.0
    # "0,1004 x TTF DAHW + 0,0000 x TTF 1-0-3 + 2,0204", excluding VAT.
    assert energy.base == pytest.approx(0.020204 * 1.06)
    snap = luminus.parse_snapshot("luminus_basicfix", REGION_FLANDERS, _card(_BASICFIX_V_OCTOBER))
    assert snap.publication_label == "2026-10"
    assert snap.energy == FixedRates(price=approx(0.0870), yearly_fixed_fee=20.0)
    with pytest.raises(ExtractorError, match="card is for"):
        luminus.parse_snapshot("luminus_maxxfix", REGION_FLANDERS, _card(_BASICFIX_V_OCTOBER))


@pytest.mark.parametrize(
    ("contract", "region", "name", "price", "base", "index", "value"),
    [
        # "0,1004 x TTF DAHW + 2,0204" at "TTF DAHW = 63,233 EUR/MWh".
        ("comfyflex", REGION_WALLONIA, _COMFYFLEX_W_JANUARY, 0.0887, 0.020204, "TTF DAHW", 63.233),
        ("comfyflex", REGION_FLANDERS, _COMFYFLEX_V_JANUARY, 0.0864, 0.018004, "TTF DAHW", 63.233),
        # "0,1001 x TTF DAH M + 1,5650" at "TTF DAH M = 88,933 EUR/MWh".
        ("maxxflex", REGION_WALLONIA, _MAXXFLEX_W_JANUARY, 0.1110, 0.015650, "TTF DAH M", 88.933),
    ],
)
def test_the_january_2027_price_sheets_are_read(
    contract: str, region: str, name: str, price: float, base: float, index: str, value: float
) -> None:
    """From January 2027 a card is a product sheet and a price sheet, titled
    "ComfyFlex GazFiche tarifaire : consommation • Janvier 2027 • Tarif :
    variable", and only the first names the region."""
    snap = luminus.parse_snapshot(f"luminus_{contract}", region, _card(name))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert (energy.index, energy.price) == (index, pytest.approx(price))
    assert energy.base == pytest.approx(base * 1.06)
    assert energy.yearly_fixed_fee == 50.0
    # Not the "Estimation annuelle" on the two lines below it.
    assert energy.at(value) == pytest.approx(price, abs=_ROUNDING)
    assert snap.publication_label == "2027-01"
    assert snap.valid_until == date(2027, 1, 31)
    # The fee is by the day: "uniquement au prorata du nombre de jours".
    assert snap.minimum_fee is None


def test_the_january_2027_fixed_card_is_read() -> None:
    snap = luminus.parse_snapshot("luminus_basicfix", REGION_FLANDERS, _card(_BASICFIX_V_JANUARY))
    assert snap.energy == FixedRates(price=approx(0.0756), yearly_fixed_fee=20.0)
    assert snap.minimum_fee is None


def test_the_january_2027_network_and_levies_are_read() -> None:
    snap = luminus.parse_snapshot("luminus_comfyflex", REGION_WALLONIA, _card(_COMFYFLEX_W_JANUARY))
    assert set(snap.dsos) == {DSO_ORES, DSO_RESA}
    # "ORES (Namur) 4,66 33,97 2,38 152,71 1,76 968,00 0,1717".
    ores = snap.dsos[DSO_ORES]
    assert [ores.tiers[t].proportional for t in (TIER_T1, TIER_T2, TIER_T3)] == pytest.approx(
        [0.0466, 0.0238, 0.0176]
    )
    assert [ores.tiers[t].fixed_per_year for t in (TIER_T1, TIER_T2, TIER_T3)] == pytest.approx(
        [33.97, 152.71, 968.0]
    )
    assert ores.transport == pytest.approx(0.001717)
    # "Droit d'accise special (*)" has no unit and stands first: "1,2073",
    # "-", "0,0075".
    assert snap.taxes.excise_bands == ((12000.0, approx(0.012073)), (None, approx(0.012974)))
    assert snap.taxes.energy_contribution == 0.0
    assert snap.taxes.connection_fee == pytest.approx(0.000075)
    flemish = luminus.parse_snapshot(
        "luminus_comfyflex", REGION_FLANDERS, _card(_COMFYFLEX_V_JANUARY)
    )
    assert set(flemish.dsos) == set(FLUVIUS_KEYS)
    # "Fluvius Kempen 2,09 15,03 0,79 79,82 0,49 539,59 0,1717".
    kempen = flemish.dsos[DSO_FLUVIUS_KEMPEN]
    assert kempen.tiers[TIER_T1].proportional == pytest.approx(0.0209)
    assert kempen.tiers[TIER_T3].fixed_per_year == pytest.approx(539.59)
    assert flemish.taxes.connection_fee == 0.0


def test_a_january_2027_card_of_another_product_or_region_is_refused() -> None:
    text = _card(_COMFYFLEX_W_JANUARY)
    with pytest.raises(ExtractorError, match="card is for 'ComfyFlex'"):
        luminus.parse_snapshot("luminus_comfyflex_plus", REGION_WALLONIA, text)
    with pytest.raises(ExtractorError, match="card is for WAL, not FL"):
        luminus.parse_snapshot("luminus_comfyflex", REGION_FLANDERS, text)
    for nameless in (text.replace("Region : Wallonie\n", ""), text.replace("Wallonie\n", "Est\n")):
        assert nameless != text
        with pytest.raises(ExtractorError, match="region of the card not found"):
            luminus.parse_snapshot("luminus_comfyflex", REGION_WALLONIA, nameless)


@pytest.mark.parametrize(
    ("contract", "name"),
    [
        # The file names do not tell Comfy+ from Comfy; only the title does.
        ("luminus_comfy_plus", _COMFY_W),
        ("luminus_comfy", _COMFY_PLUS_W),
        # What the endpoint serves for the electricity-only "dynamic" slug.
        ("luminus_comfyflex", _MAXXFLEX_W),
    ],
)
def test_card_for_another_product_is_refused(contract: str, name: str) -> None:
    with pytest.raises(ExtractorError, match="card is for"):
        luminus.parse_snapshot(contract, REGION_WALLONIA, _card(name))


def test_card_for_another_region_is_refused() -> None:
    with pytest.raises(ExtractorError, match="not FL"):
        luminus.parse_snapshot("luminus_comfyflex", REGION_FLANDERS, _card(_COMFYFLEX_W))
    with pytest.raises(ExtractorError, match="not sold"):
        luminus.parse_snapshot("luminus_comfyflex", REGION_BRUSSELS, _card(_COMFYFLEX_W))


def test_unknown_contract_is_refused() -> None:
    with pytest.raises(ExtractorError):
        luminus.parse_snapshot("luminus_dynamic", REGION_WALLONIA, _card(_MAXXFLEX_W))


def test_wallonia_table_collapses_the_ores_sub_areas() -> None:
    snap = luminus.parse_snapshot("luminus_comfyflex", REGION_WALLONIA, _card(_COMFYFLEX_W))
    assert set(snap.dsos) == {DSO_ORES, DSO_RESA}
    # "ORES (Brabant Wallon) 4,29 31,91 2,21 140,93 1,64 889,48 0,1654": the
    # variable term before the fixed one in each tier.
    ores = snap.dsos[DSO_ORES]
    assert ores.tiers[TIER_T1].proportional == pytest.approx(0.0429)
    assert ores.tiers[TIER_T1].fixed_per_year == pytest.approx(31.91)
    assert ores.tiers[TIER_T2].proportional == pytest.approx(0.0221)
    assert ores.tiers[TIER_T2].fixed_per_year == pytest.approx(140.93)
    assert ores.tiers[TIER_T3].proportional == pytest.approx(0.0164)
    assert ores.tiers[TIER_T3].fixed_per_year == pytest.approx(889.48)
    assert ores.transport == pytest.approx(0.001654)
    assert ores.metering_per_year == 0.0
    # "TECTEO RESA 4,64 34,59 2,53 122,05 2,24 962,74 0,1654"
    resa = snap.dsos[DSO_RESA]
    assert resa.tiers[TIER_T1].proportional == pytest.approx(0.0464)
    assert resa.tiers[TIER_T1].fixed_per_year == pytest.approx(34.59)
    assert resa.tiers[TIER_T2].fixed_per_year == pytest.approx(122.05)
    assert resa.tiers[TIER_T3].fixed_per_year == pytest.approx(962.74)


def test_wallonia_levies() -> None:
    snap = luminus.parse_snapshot("luminus_comfyflex", REGION_WALLONIA, _card(_COMFYFLEX_W))
    # "0-12.000 kWh : 1,0929 c EUR/kWh, >= 12.001 kWh : 1,1830 c EUR/kWh"
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.010929)),
        (None, pytest.approx(0.011830)),
    )
    # "Cotisation sur l'energie" printed as a dash, the connection fee 0,0075.
    assert snap.taxes.energy_contribution == 0.0
    assert snap.taxes.connection_fee == pytest.approx(0.000075)
    assert snap.taxes.osp_by_caliber is None
    assert snap.taxes.vat_rate == 0.0


def test_flanders_table_has_every_fluvius_area_and_no_data_management() -> None:
    snap = luminus.parse_snapshot("luminus_comfyflex", REGION_FLANDERS, _card(_COMFYFLEX_V))
    assert set(snap.dsos) == FLUVIUS_KEYS
    # "Fluvius Kempen 2,27 16,17 0,88 85,83 0,55 580,25 0,1654"
    kempen = snap.dsos[DSO_FLUVIUS_KEMPEN]
    assert kempen.tiers[TIER_T1].proportional == pytest.approx(0.0227)
    assert kempen.tiers[TIER_T1].fixed_per_year == pytest.approx(16.17)
    assert kempen.tiers[TIER_T2].proportional == pytest.approx(0.0088)
    assert kempen.tiers[TIER_T2].fixed_per_year == pytest.approx(85.83)
    assert kempen.tiers[TIER_T3].proportional == pytest.approx(0.0055)
    assert kempen.tiers[TIER_T3].fixed_per_year == pytest.approx(580.25)
    assert kempen.transport == pytest.approx(0.001654)
    # The 2026 cards print no databeheer column.
    assert kempen.metering_per_year == 0.0
    assert snap.taxes.connection_fee == 0.0
    assert snap.taxes.excise_bands[0] == (12000.0, pytest.approx(0.010929))


@pytest.mark.parametrize(
    ("region", "metering", "connection_fee"),
    [(REGION_FLANDERS, 18.56, 0.0), (REGION_WALLONIA, 0.0, 0.000075)],
)
def test_2025_card_serves_both_regions(region: str, metering: float, connection_fee: float) -> None:
    """Until December 2025 one card covered Flanders and Wallonia, with a data
    management column and one run of tax figures per region."""
    snap = luminus.parse_snapshot("luminus_comfyflex", region, _card(_COMFYFLEX_2025))
    assert snap.publication_label == "2025-12"
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    # "TTF DAHW = 32,44 EUR/MWh", "0,1000 x TTF DAHW + 0,0000 x TTF 1-0-3 + 1,6933"
    assert energy.price == pytest.approx(0.0523)
    assert energy.at(32.44) == pytest.approx(0.0523, abs=_ROUNDING)
    # "Fluvius Antwerpen 2,10 14,24 0,87 75,60 0,58 511,10 0,1654 18,56" and
    # "ORES (Brabant Wallon) 4,04 30,86 2,04 135,42 1,50 853,33 0,1654 -".
    key = DSO_FLUVIUS_ANTWERPEN if region == REGION_FLANDERS else DSO_ORES
    dso = snap.dsos[key]
    assert dso.metering_per_year == pytest.approx(metering)
    assert dso.tiers[TIER_T1].fixed_per_year == pytest.approx(
        14.24 if region == REGION_FLANDERS else 30.86
    )
    # The pre-August 2026 levies, read as printed: the law override is applied
    # for the delivery month later.
    assert snap.taxes.energy_contribution == pytest.approx(0.001058)
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.008724)),
        (None, pytest.approx(0.009431)),
    )
    assert snap.taxes.connection_fee == pytest.approx(connection_fee)


def test_2025_title_without_the_online_marker_is_the_same_product() -> None:
    """The December 2025 card is titled "Luminus BasicFix Gaz", the product
    the 2026 cards title "BasicFix Online Gaz"."""
    snap = luminus.parse_snapshot("luminus_basicfix", REGION_FLANDERS, _card(_BASICFIX_2025))
    assert snap.energy == FixedRates(price=approx(0.0531), yearly_fixed_fee=20.0)


def test_forward_term_weighted_in_fails_loud() -> None:
    text = _card(_COMFYFLEX_W).replace("0,0000  x  TTF 1-0-3", "0,0100  x  TTF 1-0-3")
    with pytest.raises(ExtractorError, match="TTF 1-0-3"):
        luminus.parse_snapshot("luminus_comfyflex", REGION_WALLONIA, text)


@pytest.mark.parametrize(
    ("printed", "restated"),
    [
        # The base, then the factor, ten times off: a formula restated in
        # another unit reads that way.
        ("+  1,5650", "+  0,1565"),
        ("0,1001  x", "1,0010  x"),
    ],
)
def test_a_formula_that_misses_the_printed_price_is_refused(printed: str, restated: str) -> None:
    """The card states no unit for its formula, so at the index value it
    opens with the formula has to give back the price it prints."""
    text = _card(_MAXXFLEX_W)
    energy = luminus.parse_snapshot("luminus_maxxflex", REGION_WALLONIA, text).energy
    assert isinstance(energy, IndexedRates)
    assert energy.base == pytest.approx(0.015650 * 1.06)
    assert text.count(printed) == 1
    with pytest.raises(ExtractorError, match="gives"):
        luminus.parse_snapshot("luminus_maxxflex", REGION_WALLONIA, text.replace(printed, restated))


@pytest.mark.parametrize(("printed", "kept"), [("8,21", True), ("8,22", False)])
def test_the_formula_check_allows_half_a_percent(printed: str, kept: bool) -> None:
    """At 61,438 the formula gives 8,1778 for the 8,18 printed: 8,21 is
    0,39% off and still reads, 8,22 is 0,51% off and does not."""
    text = _card(_MAXXFLEX_W).replace("Énergie (c€/kWh) 8,18", f"Énergie (c€/kWh) {printed}")
    if kept:
        energy = luminus.parse_snapshot("luminus_maxxflex", REGION_WALLONIA, text).energy
        assert isinstance(energy, IndexedRates)
        assert energy.price == pytest.approx(float(printed.replace(",", ".")) / 100)
    else:
        with pytest.raises(ExtractorError, match="gives"):
            luminus.parse_snapshot("luminus_maxxflex", REGION_WALLONIA, text)


@pytest.mark.parametrize(
    ("edits", "message"),
    [
        # The value in c€/kWh, then with the factor restated to match it:
        # that formula still gives the printed price back at 6,1438.
        ([("61,438 €/MWh", "6,1438 c€/kWh")], "TTF DAH M value stated in c€/kWh, expected €/MWh"),
        (
            [("61,438 €/MWh", "6,1438 c€/kWh"), ("0,1001  x", "1,0010  x")],
            "TTF DAH M value stated in c€/kWh, expected €/MWh",
        ),
        ([("Index (HTVA) :  TTF DAH M", "Index (HTVA) :  TTF DAHW")], "no TTF DAH M value"),
    ],
)
def test_a_card_without_the_formulas_index_value_is_refused(
    edits: list[tuple[str, str]], message: str
) -> None:
    """The value is stated in EUR/MWh on every card so far, and for the
    index the formula names; one in another unit or for another index is
    not one the formula can be checked at."""
    text = _card(_MAXXFLEX_W)
    for printed, restated in edits:
        assert text.count(printed) == 1
        text = text.replace(printed, restated)
    with pytest.raises(ExtractorError, match=message):
        luminus.parse_snapshot("luminus_maxxflex", REGION_WALLONIA, text)


def test_the_index_value_is_read_with_a_dot() -> None:
    card = _card(_MAXXFLEX_W)
    text = card.replace("61,438 €/MWh", "61.438 €/MWh")
    expected = luminus.parse_snapshot("luminus_maxxflex", REGION_WALLONIA, card)
    assert luminus.parse_snapshot("luminus_maxxflex", REGION_WALLONIA, text) == expected


def test_walloon_card_without_connection_fee_fails_loud() -> None:
    text = _card(_COMFYFLEX_W).replace("\n0,0075\n", "\n-\n")
    with pytest.raises(ExtractorError, match="connection fee"):
        luminus.parse_snapshot("luminus_comfyflex", REGION_WALLONIA, text)


def test_index_pdf_places_each_figure_under_its_year() -> None:
    """The quarterly table leaves Q3 and Q4 2026 empty; read as text alone
    "Q3 35,320 32,436" would not say which two years they are."""
    lines = _index_text().splitlines()
    assert lines[0] == "TTFDAHW 2024 2025 2026"
    assert "Q2 31,539 35,358 45,649" in lines
    assert "Q3 35,320 32,436 -" in lines
    assert "TTFDAH RLP M 2024 2025 2026" in lines
    assert "Août 37,614 32,154 61,637" in lines


def _index_word(text: str, x0: float, top: float) -> dict[str, object]:
    return {"text": text, "x0": x0, "x1": x0 + 20.0, "top": top, "upright": True}


def _index_pdf(words: list[dict[str, object]]) -> SimpleNamespace:
    """A one-page document as pdfplumber hands its words over."""
    return SimpleNamespace(pages=[SimpleNamespace(extract_words=lambda: words)])


def test_an_index_page_of_titles_above_one_heading_is_rendered_in_time() -> None:
    """Each title above a year heading has its table read out of every
    word of the page: 4 000 of them took 5,4 s, in a render thread the
    fetch budget cannot stop. The render stops at a title's second table,
    which the parse refuses as it did the 4 000."""
    titles = [_index_word("TTFDAHW", 10.0, 10.0) for _ in range(4000)]
    years = [_index_word("2025", 30.0, 30.0), _index_word("2026", 60.0, 30.0)]
    started = time.monotonic()
    text = luminus._render_index(_index_pdf(titles + years))
    assert time.monotonic() - started < 1.0
    assert text.splitlines() == ["TTFDAHW 2025 2026"] * 2
    with pytest.raises(ExtractorError, match="two TTFDAHW tables"):
        luminus.parse_index_text(text)


def test_an_index_page_of_titles_far_from_its_headings_is_rendered_in_time() -> None:
    """Each title was held against every year heading of its page to find
    one just below it: 4 000 titles and 4 000 headings, none near a title,
    took 24 s. With one heading in reach of the last title its table is
    still the one rendered."""
    titles = [_index_word("TTFDAHW", 10.0 + n, 10.0) for n in range(4000)]
    years = [
        _index_word(year, x0, 500.0 + 10.0 * n)
        for n in range(4000)
        for year, x0 in (("2025", 30.0), ("2026", 60.0))
    ]
    started = time.monotonic()
    assert luminus._render_index(_index_pdf(titles + years)) == ""
    assert time.monotonic() - started < 1.0
    # The last title starts at 4009, the reach to the right of it ends at 4069.
    near = [_index_word("2025", 4069.0, 30.0), _index_word("2026", 4099.0, 30.0)]
    below = [_index_word("Q1", 4020.0, 40.0), _index_word("30,5", 4069.0, 40.0)]
    text = luminus._render_index(_index_pdf(titles + years + near + below))
    assert text.splitlines() == ["TTFDAHW 2025 2026", "Q1 30,5 -"]


def test_index_table_holds_the_values_the_cards_name() -> None:
    table = luminus.parse_index_text(_index_text())
    assert set(table) == {"TTF DAHW", "TTF DAH M", "TTF DAH RLP M"}
    # Q2 2026 fills its three months; the ComfyFlex card prints it as 45,65.
    for month in ("2026-04", "2026-05", "2026-06"):
        assert table["TTF DAHW"][month] == pytest.approx(45.649)
    assert "2026-07" not in table["TTF DAHW"]
    # The values the MaxxFlex and BasicFlex cards name for August 2026.
    assert table["TTF DAH M"]["2026-08"] == pytest.approx(61.438)
    assert table["TTF DAH RLP M"]["2026-08"] == pytest.approx(61.637)
    assert table["TTF DAH M"]["2024-01"] == pytest.approx(29.921)
    assert "2026-09" not in table["TTF DAH M"]


@pytest.mark.parametrize(
    ("contract", "name"),
    [
        ("luminus_comfyflex", _COMFYFLEX_W),
        ("luminus_maxxflex", _MAXXFLEX_W),
        ("luminus_basicflex", _BASICFLEX_W),
    ],
)
def test_card_index_names_are_the_published_ones(contract: str, name: str) -> None:
    energy = luminus.parse_snapshot(contract, REGION_WALLONIA, _card(name)).energy
    assert isinstance(energy, IndexedRates)
    assert energy.index in luminus.parse_index_text(_index_text())


def test_index_rows_of_the_wrong_period_are_refused() -> None:
    with pytest.raises(ExtractorError):
        luminus.parse_index_text("TTFDAHM 2025 2026\nQ1 30,000 31,000")


def test_indexation_page_links_the_index_pdf() -> None:
    assert luminus.parse_index_page(fixture_page("luminus", _INDEX_PAGE)) == (
        "https://www.luminus.be/api-next/download/"
        "?fileId=file-52a69f0e2a8fdd2905723e58474ddc38bd49de04-pdf&openFile=true"
    )


def test_indexation_page_links_the_index_pdf_after_its_loading_wrapper() -> None:
    """From November 2026 the label follows an empty loading wrapper span."""
    page = fixture_page("luminus", "parametres-d-indexation_fr-202611.html")
    assert luminus.parse_index_page(page) == (
        "https://www.luminus.be/api-next/download/"
        "?fileId=file-9fd95011ec5925ac698ffb86f5e815ba364687e5-pdf&openFile=true"
    )


def test_index_links_a_run_of_span_tags_is_read_past_in_time() -> None:
    """Span tags before the label are let through: a run of them with no
    label is not scanned again from every ">"."""
    page = 'href="/api-next/download/?fileId=file-a-pdf">' + "<span>" * 50000
    started = time.monotonic()
    with pytest.raises(ExtractorError, match="0 index PDF links"):
        luminus.parse_index_page(page)
    assert time.monotonic() - started < 1.0


def test_index_links_no_tag_end_follows_are_read_past_in_time() -> None:
    """The index PDF's link was looked for with a pattern running on to the
    end of the link's tag, from every link again: 8 000 links that no ">"
    ended took 4,2 s."""
    page = 'href="/api-next/download/?fileId=file-a-pdf"' * 8000
    started = time.monotonic()
    with pytest.raises(ExtractorError, match="0 index PDF links"):
        luminus.parse_index_page(page)
    assert time.monotonic() - started < 1.0


def test_a_long_run_of_digits_after_the_index_heading_is_read_past_in_time() -> None:
    """The formula pattern once tried every digit of a run as the start of
    its factor, reading to the end of the run each time: 32 000 digits after
    an "Index (HTVA)" heading in front of the real card took 7,3 s. The
    card still reads as it does alone."""
    card = _card(_COMFYFLEX_W)
    started = time.monotonic()
    snap = luminus.parse_snapshot(
        "luminus_comfyflex", REGION_WALLONIA, "Index (HTVA) " + "1" * 32000 + "\n" + card
    )
    assert time.monotonic() - started < 1.0
    assert snap == luminus.parse_snapshot("luminus_comfyflex", REGION_WALLONIA, card)


async def test_fetch_index_follows_the_page_link() -> None:
    with (
        patch.object(
            luminus,
            "fetch_text",
            AsyncMock(return_value=fixture_page("luminus", _INDEX_PAGE)),
        ),
        patch.object(luminus, "fetch_pdf_rendered", AsyncMock(return_value=_index_text())) as pdf,
    ):
        table = await luminus.fetch_index(AsyncMock())
    assert "file-52a69f0e2a8fdd2905723e58474ddc38bd49de04-pdf" in pdf.call_args.args[1]
    assert table["TTF DAH M"]["2026-07"] == pytest.approx(53.206)
    # The third quarter is not over: July and August are billed at their own
    # means until TTF DAHW gives the quarter's.
    assert max(table["TTF DAHW"]) == "2026-06"
    july = index_for(table, "TTF DAHW", "2026-07")
    assert july == IndexValue(table["TTF DAH M"]["2026-07"], "2026-07", stand_in=True)
    june = index_for(table, "TTF DAHW", "2026-06")
    assert june == IndexValue(table["TTF DAHW"]["2026-06"], "2026-06")


def test_a_closed_quarter_is_the_mean_of_its_months() -> None:
    """What the running quarter's months are billed on in the meantime."""
    table = luminus.parse_index_text(_index_text())
    quarters = {m for m in table["TTF DAHW"] if m[5:] in ("01", "04", "07", "10")}
    compared = 0
    for first in quarters:
        year, month = int(first[:4]), int(first[5:])
        months = [f"{year}-{n:02d}" for n in range(month, month + 3)]
        if not all(m in table["TTF DAH M"] for m in months):
            continue
        days = [calendar.monthrange(year, n)[1] for n in range(month, month + 3)]
        mean = sum(table["TTF DAH M"][m] * d for m, d in zip(months, days, strict=True))
        assert mean / sum(days) == pytest.approx(table["TTF DAHW"][first], abs=0.002)
        compared += 1
    assert compared >= 8


async def test_fetch_builds_the_regional_url() -> None:
    with patch.object(
        luminus, "fetch_pdf_text", AsyncMock(return_value=_card(_COMFYFLEX_V))
    ) as fetched:
        snap = await luminus.fetch(AsyncMock(), "luminus_comfyflex", REGION_FLANDERS)
    url = fetched.call_args.args[1]
    assert url == (
        "https://www.luminus.be/api-next/get-pricelist/"
        "?documentSlug=comfyflex&energyType=gas&language=fr&tabValue=Flanders"
    )
    assert snap.source_url == url


async def test_probe_reads_the_content_md5() -> None:
    with patch.object(luminus, "head_freshness_key", AsyncMock(return_value="t5+6ZUFZ")) as head:
        assert await luminus.probe(AsyncMock(), "luminus_comfy_plus", REGION_WALLONIA) == "t5+6ZUFZ"
    assert "documentSlug=comfy-plus" in head.call_args.args[1]
    assert head.call_args.kwargs["prefer"] == ("Content-MD5",)
    assert await luminus.probe(AsyncMock(), "luminus_comfy", REGION_BRUSSELS) is None


async def test_fetch_for_month_resolves_the_archive_product() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(
            luminus,
            "fetch_text",
            AsyncMock(return_value=fixture_page("luminus", _ARCHIVE_PRODUCTS)),
        ) as listed,
        patch.object(
            luminus, "fetch_pdf_text", AsyncMock(return_value=_card(_ARCHIVE_AUGUST))
        ) as fetched,
    ):
        snap = await luminus.fetch_for_month(
            AsyncMock(), "luminus_comfyflex", REGION_WALLONIA, date(2026, 8, 1)
        )
    assert snap is not None
    assert snap.valid_until == date(2026, 8, 31)
    assert listed.call_args.args[1] == (
        "https://www.luminus.be/api/pricelist/products?language=FR"
        "&customerSegment=Residential&energyType=Gas&region=Wallonia&signing=2026-08"
    )
    # "Luminus ComfyFlex Gaz" in the list, not "Luminus ComfyFlex+ Gaz".
    assert fetched.call_args.args[1] == (
        "https://www.luminus.be/api/pricelist/pdf?language=FR"
        "&productId=a1p0800000BygAeAAJ&date=2026-08&region=Wallonia&inline=true"
    )


async def test_fetch_for_month_refuses_a_card_for_another_month() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(
            luminus,
            "fetch_text",
            AsyncMock(return_value=fixture_page("luminus", _ARCHIVE_PRODUCTS)),
        ),
        patch.object(luminus, "fetch_pdf_text", AsyncMock(return_value=_card(_ARCHIVE_AUGUST))),
    ):
        assert (
            await luminus.fetch_for_month(
                AsyncMock(), "luminus_comfyflex", REGION_WALLONIA, date(2026, 7, 1)
            )
            is None
        )


async def test_fetch_for_month_raises_on_a_transient_failure() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(
            luminus, "fetch_text", AsyncMock(side_effect=ExtractorError("HTTP 503 fetching x"))
        ),
        pytest.raises(ExtractorError),
    ):
        await luminus.fetch_for_month(
            AsyncMock(), "luminus_maxxflex", REGION_FLANDERS, date(2026, 8, 1)
        )


async def test_fetch_for_month_is_none_for_a_card_that_is_not_there() -> None:
    """The PDF endpoint answers "Pdf not available" as JSON under a 200."""
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(
            luminus,
            "fetch_text",
            AsyncMock(return_value=fixture_page("luminus", _ARCHIVE_PRODUCTS)),
        ),
        patch.object(
            luminus,
            "fetch_pdf_text",
            AsyncMock(
                side_effect=ExtractorError("expected a PDF at x, got 0 bytes of something else")
            ),
        ),
    ):
        assert (
            await luminus.fetch_for_month(
                AsyncMock(), "luminus_maxxfix", REGION_WALLONIA, date(2026, 8, 1)
            )
            is None
        )


async def test_fetch_for_month_does_not_ask_for_the_future() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(luminus, "fetch_text", AsyncMock()) as listed,
    ):
        assert (
            await luminus.fetch_for_month(
                AsyncMock(), "luminus_comfy", REGION_WALLONIA, date(2026, 10, 1)
            )
            is None
        )
    listed.assert_not_called()


async def test_fetch_for_month_takes_the_month_in_brussels_time() -> None:
    """At 22:30 UTC on 30 September it is already 1 October in Brussels, so
    October is the current month and is asked for."""
    with (
        freeze_time(datetime(2026, 9, 30, 22, 30)),
        patch.object(
            luminus,
            "fetch_text",
            AsyncMock(return_value=fixture_page("luminus", _ARCHIVE_PRODUCTS)),
        ) as listed,
        patch.object(
            luminus,
            "fetch_pdf_text",
            AsyncMock(
                side_effect=ExtractorError("expected a PDF at x, got 0 bytes of something else")
            ),
        ),
    ):
        await luminus.fetch_for_month(
            AsyncMock(), "luminus_comfy", REGION_WALLONIA, date(2026, 10, 1)
        )
    assert "signing=2026-10" in listed.call_args.args[1]


_BASICFLEX_V_NOVEMBER = "archive_BasicFlex_Gaz_Flanders_2026-11.pdf"
_PRODUCTS_BY_MONTH = {
    "2026-10": "archive_products_Gas_Flanders_2026-10.json",
    "2026-11": "archive_products_Gas_Flanders_2026-11.json",
}
_LIVE_404 = "HTTP 404 fetching https://www.luminus.be/api-next/get-pricelist/"
# Luminus's answer for a card it does not have: '"Pdf not available."'.
_NO_PDF = "expected a PDF at x, got 20 bytes of something else"


def _products(session: object, url: str, **kwargs: object) -> str:
    return fixture_page("luminus", _PRODUCTS_BY_MONTH[url.split("signing=")[1]])


def _basicflex_cards(old_id_card: str | None) -> Callable[..., str]:
    """BasicFlex as Luminus served it in November 2026: nothing at the address
    nor under the November list's id, and ``old_id_card`` under October's."""

    def serve(session: object, url: str, **kwargs: object) -> str:
        if "get-pricelist" in url:
            raise ExtractorError(_LIVE_404)
        if "productId=a1p0800000CEbfNAAT&" in url and old_id_card is not None:
            return _card(old_id_card)
        raise ExtractorError(_NO_PDF)

    return serve


async def test_a_card_missing_at_its_address_is_read_from_the_archive() -> None:
    """In November 2026 BasicFlex's address answered 404: its new product id
    had no card, while the October list's id still served November's."""
    with (
        freeze_time(datetime(2026, 11, 1, 12)),
        patch.object(luminus, "fetch_text", AsyncMock(side_effect=_products)) as listed,
        patch.object(
            luminus,
            "fetch_pdf_text",
            AsyncMock(side_effect=_basicflex_cards(_BASICFLEX_V_NOVEMBER)),
        ) as fetched,
    ):
        snap = await luminus.fetch(AsyncMock(), "luminus_basicflex", REGION_FLANDERS)
    assert snap.valid_until == date(2026, 11, 30)
    assert snap.source_url == (
        "https://www.luminus.be/api/pricelist/pdf?language=FR"
        "&productId=a1p0800000CEbfNAAT&date=2026-11&region=Flanders&inline=true"
    )
    assert [c.args[1].split("signing=")[1] for c in listed.call_args_list] == [
        "2026-11",
        "2026-10",
    ]
    asked = [c.args[1] for c in fetched.call_args_list]
    assert "productId=a1paa000002QbZ5AAK&date=2026-11&" in asked[1]
    assert asked[2] == snap.source_url


async def test_an_empty_card_under_the_new_id_is_read_under_the_old_one() -> None:
    """An empty file is no card, as the 404 it may as well have been: taken
    for a site that does not answer, it kept the good one from being asked."""
    served = _basicflex_cards(_BASICFLEX_V_NOVEMBER)

    async def serve(session: Any, url: str, **kwargs: Any) -> str:
        if "productId=a1paa000002QbZ5AAK&" in url:
            return await fetch_pdf_text(session, url)
        return served(session, url)

    with (
        freeze_time(datetime(2026, 11, 1, 12)),
        patch.object(luminus, "fetch_text", AsyncMock(side_effect=_products)),
        patch.object(luminus, "fetch_pdf_text", AsyncMock(side_effect=serve)),
        patch.object(_pdf, "fetch_bytes", AsyncMock(return_value=b"")) as empty,
    ):
        snap = await luminus.fetch(AsyncMock(), "luminus_basicflex", REGION_FLANDERS)
    empty.assert_awaited_once()
    assert snap.valid_until == date(2026, 11, 30)
    assert "productId=a1p0800000CEbfNAAT&" in snap.source_url


async def test_a_card_missing_from_the_archive_too_fails_as_missing() -> None:
    """With no card under either id the address's 404 is what the entry sees,
    so it reads as a card not published yet."""
    with (
        freeze_time(datetime(2026, 11, 1, 12)),
        patch.object(luminus, "fetch_text", AsyncMock(side_effect=_products)),
        patch.object(luminus, "fetch_pdf_text", AsyncMock(side_effect=_basicflex_cards(None))),
        pytest.raises(ExtractorError, match=r"^HTTP 404"),
    ):
        await luminus.fetch(AsyncMock(), "luminus_basicflex", REGION_FLANDERS)


async def test_an_archived_card_of_another_month_does_not_stand_in() -> None:
    """The card found must name the running month: September's does not."""
    with (
        freeze_time(datetime(2026, 11, 1, 12)),
        patch.object(luminus, "fetch_text", AsyncMock(side_effect=_products)),
        patch.object(
            luminus, "fetch_pdf_text", AsyncMock(side_effect=_basicflex_cards(_BASICFLEX_W))
        ),
        pytest.raises(ExtractorError, match=r"^HTTP 404"),
    ):
        await luminus.fetch(AsyncMock(), "luminus_basicflex", REGION_WALLONIA)


async def test_a_transient_failure_at_the_address_asks_no_archive() -> None:
    with (
        patch.object(luminus, "fetch_text", AsyncMock()) as listed,
        patch.object(
            luminus, "fetch_pdf_text", AsyncMock(side_effect=ExtractorError("HTTP 503 fetching x"))
        ),
        pytest.raises(ExtractorError, match="HTTP 503"),
    ):
        await luminus.fetch(AsyncMock(), "luminus_basicflex", REGION_FLANDERS)
    listed.assert_not_called()


def test_every_product_is_sold_in_flanders_and_wallonia() -> None:
    by_id = {c.id: c for c in luminus.EXTRACTOR.contracts}
    assert len(by_id) == 8
    for contract in by_id.values():
        assert contract.regions == frozenset({REGION_FLANDERS, REGION_WALLONIA})
    assert by_id["luminus_basicflex"].label == "Luminus BasicFlex Online"
    assert by_id["luminus_comfyflex_plus"].kind == "indexed"
    assert by_id["luminus_comfy_plus"].kind == "fixed"
