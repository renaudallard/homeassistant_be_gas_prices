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

"""TotalEnergies gas card extractor, against the September 2026 cards."""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from datetime import date, datetime
from unittest.mock import AsyncMock, patch

import pytest
from freezegun import freeze_time

from custom_components.be_gas_prices.bill import IndexValue, index_for, merged_index
from custom_components.be_gas_prices.const import (
    DSO_FLUVIUS_KEMPEN,
    DSO_ORES,
    DSO_RESA,
    DSO_SIBELGA,
    FLUVIUS_KEYS,
    REGION_BRUSSELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
    REGIONS,
    TIER_T1,
    TIER_T2,
    TIER_T3,
)
from custom_components.be_gas_prices.providers import totalenergies
from custom_components.be_gas_prices.providers._rates import FixedRates, IndexedRates
from custom_components.be_gas_prices.providers.base import (
    ExtractorError,
    IndexTable,
    SupplierSnapshot,
    stand_in_name,
)
from tests import approx, fixture_text

_HISTORY = "Historique-valeurs-parametres-gaz-produits-actuels-FR.pdf"
_LATEST = "https://totalenergies.be/static/marketing-documents/b2c/tariff-card/latest/"
_ARCHIVE = "https://totalenergies.be/static/marketing-documents/b2c/tariff-card/"


def _card(name: str) -> str:
    return fixture_text("totalenergies", name, "layout")


def _mycomfort(region: str, name: str) -> SupplierSnapshot:
    return totalenergies.parse_snapshot("totalenergies_mycomfort_variable", region, _card(name))


def test_a_levy_row_of_calibers_is_read_past_in_time() -> None:
    """A row naming "m³/h" over and over with no amount at its end, which
    the levy row pattern once tried every "m³/h" of against every place for
    the amount: 16 000 of them in the real card's levy table took 8,6 s. The
    card still reads as it does alone."""
    card = _card("MYCOMFORT_GAS_BXL_FR.pdf")
    start = totalenergies._OSP_START
    crafted = card.replace(start, start + "\n<= " + "m³/h " * 16000 + "\n", 1)
    assert crafted != card
    started = time.monotonic()
    snap = totalenergies.parse_snapshot(
        "totalenergies_mycomfort_variable", REGION_BRUSSELS, crafted
    )
    assert time.monotonic() - started < 1.0
    assert snap == totalenergies.parse_snapshot(
        "totalenergies_mycomfort_variable", REGION_BRUSSELS, card
    )


def test_vat_headings_no_condition_follows_are_refused_in_time() -> None:
    """The VAT pattern once looked to the end of the text again from every
    "TVA % incluse" that no "Conditions particulières" line followed: 280 kB
    of them took more than a minute."""
    started = time.monotonic()
    with pytest.raises(ExtractorError, match="VAT statement not found"):
        totalenergies._vat_rate("TVA % incluse\n" * 20000)
    assert time.monotonic() - started < 1.0


def test_mycomfort_variable_is_priced_at_the_last_known_ttf() -> None:
    """The card prints a forward estimate ("7,41 Tarif mensuel") and the formula
    at the last known TTF_M_RLP ("Compteur Simple : 7,33"); the latter is kept."""
    snap = _mycomfort(REGION_WALLONIA, "MYCOMFORT_GAS_WAL_FR.pdf")
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "TTF_M_RLP"
    assert not energy.settled
    assert energy.period == "month"
    assert energy.price == pytest.approx(0.0733)
    assert energy.yearly_fixed_fee == pytest.approx(90.0)
    # "0.1007 * TTF_M_RLP + 0.704" in c EUR/kWh excluding VAT, grossed up by
    # the card's 6%.
    assert energy.factor == pytest.approx(0.001007 * 1.06)
    assert energy.base == pytest.approx(0.00704 * 1.06)
    assert energy.formula == "0.1007 * TTF_M_RLP + 0.704"
    # The rotated side stamp reads "18 septembre 2025" backwards; the card
    # month is the heading's.
    assert snap.publication_label == "2026-09"
    assert snap.valid_until == date(2026, 9, 30)
    assert snap.taxes.card_vat_rate == pytest.approx(0.06)
    assert snap.taxes.vat_rate == 0.0
    assert snap.source_url == _LATEST + "MYCOMFORT_GAS_WAL_FR.pdf"


@pytest.mark.parametrize(
    ("region", "name", "price", "base"),
    [
        (REGION_FLANDERS, "MYCOMFORT_GAS_VL_FR.pdf", 0.0722, 0.00604),
        (REGION_BRUSSELS, "MYCOMFORT_GAS_BXL_FR.pdf", 0.0809, 0.0142),
    ],
)
def test_mycomfort_variable_base_differs_by_region(
    region: str, name: str, price: float, base: float
) -> None:
    energy = _mycomfort(region, name).energy
    assert isinstance(energy, IndexedRates)
    assert energy.price == pytest.approx(price)
    assert energy.factor == pytest.approx(0.001007 * 1.06)
    assert energy.base == pytest.approx(base * 1.06)
    assert energy.yearly_fixed_fee == pytest.approx(90.0)


@pytest.mark.parametrize(
    ("contract", "name", "price", "fee", "factor", "base"),
    [
        (
            "totalenergies_myessential_variable",
            "MYESSENTIAL_GAS_WAL_FR.pdf",
            0.0724,
            35.0,
            0.1009,
            0.604,
        ),
        ("totalenergies_gaz_variable", "GAZ-VARIABLE_GAS_WAL_FR.pdf", 0.0733, 100.0, 0.1007, 0.704),
        ("totalenergies_impact_variable", "IMPACT_GAS_WAL_FR.pdf", 0.0733, 100.0, 0.1007, 0.704),
    ],
)
def test_variable_products(
    contract: str, name: str, price: float, fee: float, factor: float, base: float
) -> None:
    snap = totalenergies.parse_snapshot(contract, REGION_WALLONIA, _card(name))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.price == pytest.approx(price)
    assert energy.yearly_fixed_fee == pytest.approx(fee)
    assert energy.factor == pytest.approx(factor / 100 * 1.06)
    assert energy.base == pytest.approx(base / 100 * 1.06)
    assert snap.publication_label == "2026-09"


def test_october_gaz_variable_leaves_its_indicative_price_blank() -> None:
    """The first October 2026 issue prints "Compteur Simple : € cent/kWh"
    with no figure, and its fee as "100": the estimate, "8,12 Tarif
    mensuel", is the only price it prints."""
    text = _card("2026_10_GAZ-VARIABLE_GAS_WAL_FR.pdf")
    snap = totalenergies.parse_snapshot("totalenergies_gaz_variable", REGION_WALLONIA, text)
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.price == pytest.approx(0.0812)
    assert energy.yearly_fixed_fee == pytest.approx(100.0)
    assert energy.factor == pytest.approx(0.1007 / 100 * 1.06)
    assert energy.base == pytest.approx(0.704 / 100 * 1.06)
    assert snap.publication_label == "2026-10"


def test_october_myessential_prints_its_estimate_with_a_dot() -> None:
    """ "8.03 Tarif mensuel" above "35", where the other cards print a comma."""
    text = _card("2026_10_MYESSENTIAL_GAS_WAL_FR.pdf")
    assert "8.03 Tarif mensuel" in text
    snap = totalenergies.parse_snapshot("totalenergies_myessential_variable", REGION_WALLONIA, text)
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    # The indicative price, "Compteur Simple : 8,69", is printed again.
    assert energy.price == pytest.approx(0.0869)
    assert energy.yearly_fixed_fee == pytest.approx(35.0)
    assert energy.factor == pytest.approx(0.1009 / 100 * 1.06)
    assert energy.base == pytest.approx(0.604 / 100 * 1.06)
    assert snap.publication_label == "2026-10"


def test_an_indicative_price_printed_with_a_dot_is_read() -> None:
    """The estimate was printed with a dot once ("8.03 Tarif mensuel"). An
    indicative price printed so is still the card's price, not the blank one
    the estimate, 7,41 here, stands in for."""
    card = _card("MYCOMFORT_GAS_WAL_FR.pdf")
    dotted = card.replace("Compteur Simple : 7,33", "Compteur Simple : 7.33", 1)
    assert dotted != card
    assert "7,41 Tarif mensuel" in card
    snap = totalenergies.parse_snapshot("totalenergies_mycomfort_variable", REGION_WALLONIA, dotted)
    assert isinstance(snap.energy, IndexedRates)
    assert snap.energy.price == pytest.approx(0.0733)
    assert snap == _mycomfort(REGION_WALLONIA, "MYCOMFORT_GAS_WAL_FR.pdf")


@pytest.mark.parametrize(
    ("contract", "region", "name", "price", "fee"),
    [
        ("totalenergies_gaz_fixed", REGION_WALLONIA, "GAZ-FIXE_GAS_WAL_FR.pdf", 0.0845, 100.0),
        (
            "totalenergies_mycomfort_fixed",
            REGION_WALLONIA,
            "MYCOMFORT-FIXED_GAS_WAL_FR.pdf",
            0.0845,
            90.0,
        ),
        (
            "totalenergies_myessential_fixed",
            REGION_WALLONIA,
            "MYESSENTIAL-FIXED_GAS_WAL_FR.pdf",
            0.0835,
            35.0,
        ),
        (
            "totalenergies_mycomfort_fixed",
            REGION_FLANDERS,
            "MYCOMFORT-FIXED_GAS_VL_FR.pdf",
            0.0835,
            90.0,
        ),
        (
            "totalenergies_mycomfort_fixed",
            REGION_BRUSSELS,
            "MYCOMFORT-FIXED_GAS_BXL_FR.pdf",
            0.0921,
            90.0,
        ),
    ],
)
def test_fixed_cards(contract: str, region: str, name: str, price: float, fee: float) -> None:
    """The fee then the price on one row, "90,00 8,45 Tarif annuel". The Gaz
    Fixe stamp reads "février 2026" backwards, which must not date the card."""
    snap = totalenergies.parse_snapshot(contract, region, _card(name))
    assert snap.energy == FixedRates(price=approx(price), yearly_fixed_fee=fee)
    assert snap.publication_label == "2026-09"
    assert snap.taxes.card_vat_rate == pytest.approx(0.06)


@pytest.mark.parametrize(
    ("contract", "region", "name", "index_month"),
    [
        (
            "totalenergies_mycomfort_variable",
            REGION_WALLONIA,
            "MYCOMFORT_GAS_WAL_FR.pdf",
            "2026-08",
        ),
        ("totalenergies_mycomfort_variable", REGION_FLANDERS, "MYCOMFORT_GAS_VL_FR.pdf", "2026-08"),
        (
            "totalenergies_mycomfort_variable",
            REGION_BRUSSELS,
            "MYCOMFORT_GAS_BXL_FR.pdf",
            "2026-08",
        ),
        (
            "totalenergies_myessential_variable",
            REGION_WALLONIA,
            "MYESSENTIAL_GAS_WAL_FR.pdf",
            "2026-08",
        ),
        ("totalenergies_gaz_variable", REGION_WALLONIA, "GAZ-VARIABLE_GAS_WAL_FR.pdf", "2026-08"),
        ("totalenergies_impact_variable", REGION_WALLONIA, "IMPACT_GAS_WAL_FR.pdf", "2026-08"),
        (
            "totalenergies_mycomfort_variable",
            REGION_WALLONIA,
            "2026_8_MYCOMFORT_GAS_WAL_FR.pdf",
            "2026-07",
        ),
        (
            "totalenergies_gaz_variable",
            REGION_WALLONIA,
            "2026_3_GAZ-VARIABLE_GAS_WAL_FR.pdf",
            "2026-02",
        ),
    ],
)
def test_printed_price_is_the_formula_at_the_previous_month(
    contract: str, region: str, name: str, index_month: str
) -> None:
    """The indicative price is the card's own formula at the previous month's
    TTF_M_RLP as TotalEnergies publishes it, to the card's two decimals."""
    energy = totalenergies.parse_snapshot(contract, region, _card(name)).energy
    history = totalenergies.parse_index_history(_card(_HISTORY))
    assert isinstance(energy, IndexedRates)
    assert energy.at(history["TTF_M_RLP"][index_month]) == pytest.approx(energy.price, abs=5e-5)


def test_march_card_formula_spelling_and_stale_excise() -> None:
    """The March 2026 card wrote "0.1007*TTFM_RLP+0,67" and printed the excise
    of the time (0,87 / 0,96), which is read as printed."""
    snap = totalenergies.parse_snapshot(
        "totalenergies_gaz_variable", REGION_WALLONIA, _card("2026_3_GAZ-VARIABLE_GAS_WAL_FR.pdf")
    )
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "TTF_M_RLP"
    assert energy.base == pytest.approx(0.0067 * 1.06)
    assert energy.price == pytest.approx(0.0425)
    assert snap.publication_label == "2026-03"
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.0087)),
        (None, pytest.approx(0.0096)),
    )


def test_wallonia_table_collapses_the_ores_sub_areas() -> None:
    snap = _mycomfort(REGION_WALLONIA, "MYCOMFORT_GAS_WAL_FR.pdf")
    assert set(snap.dsos) == {DSO_ORES, DSO_RESA}
    # "RESA SA 4,64 2,53 2,24 34,59 122,05 962,74 0,17 0,00 0,01 0,11": all
    # proportional terms first, then the fixed ones.
    resa = snap.dsos[DSO_RESA]
    assert resa.tiers[TIER_T1].proportional == pytest.approx(0.0464)
    assert resa.tiers[TIER_T2].proportional == pytest.approx(0.0253)
    assert resa.tiers[TIER_T3].proportional == pytest.approx(0.0224)
    assert resa.tiers[TIER_T1].fixed_per_year == pytest.approx(34.59)
    assert resa.tiers[TIER_T2].fixed_per_year == pytest.approx(122.05)
    assert resa.tiers[TIER_T3].fixed_per_year == pytest.approx(962.74)
    assert resa.transport == pytest.approx(0.0017)
    assert resa.metering_per_year == 0.0
    # "ORES (Namur - Namen) 4,29 2,21 1,64 31,91 140,93 889,48 ..." on all five
    # sub-area rows.
    ores = snap.dsos[DSO_ORES]
    assert ores.tiers[TIER_T1].proportional == pytest.approx(0.0429)
    assert ores.tiers[TIER_T2].fixed_per_year == pytest.approx(140.93)
    assert ores.tiers[TIER_T3].fixed_per_year == pytest.approx(889.48)


def test_wallonia_levies_are_read_as_printed() -> None:
    """The card rounds: excise 1,09 / 1,18, connection fee 0,01 c EUR/kWh, and
    it still prints the energy contribution at 0,11 in the DSO table."""
    taxes = _mycomfort(REGION_WALLONIA, "MYCOMFORT_GAS_WAL_FR.pdf").taxes
    assert taxes.excise_bands == ((12000.0, pytest.approx(0.0109)), (None, pytest.approx(0.0118)))
    assert taxes.energy_contribution == pytest.approx(0.0011)
    assert taxes.connection_fee == pytest.approx(0.0001)
    assert taxes.osp_by_caliber is None


def test_flanders_table_carries_the_data_management_fee() -> None:
    snap = _mycomfort(REGION_FLANDERS, "MYCOMFORT_GAS_VL_FR.pdf")
    assert set(snap.dsos) == FLUVIUS_KEYS
    # "Fluvius Kempen 2,27 0,88 0,55 16,16 85,83 580,25 0,17 18,92 0,11"
    kempen = snap.dsos[DSO_FLUVIUS_KEMPEN]
    assert kempen.tiers[TIER_T1].proportional == pytest.approx(0.0227)
    assert kempen.tiers[TIER_T2].proportional == pytest.approx(0.0088)
    assert kempen.tiers[TIER_T3].proportional == pytest.approx(0.0055)
    assert kempen.tiers[TIER_T1].fixed_per_year == pytest.approx(16.16)
    assert kempen.tiers[TIER_T2].fixed_per_year == pytest.approx(85.83)
    assert kempen.tiers[TIER_T3].fixed_per_year == pytest.approx(580.25)
    assert kempen.transport == pytest.approx(0.0017)
    assert kempen.metering_per_year == pytest.approx(18.92)
    assert snap.taxes.connection_fee == 0.0
    assert snap.taxes.energy_contribution == pytest.approx(0.0011)
    assert snap.taxes.osp_by_caliber is None


def test_brussels_card_reads_the_per_meter_levy() -> None:
    snap = _mycomfort(REGION_BRUSSELS, "MYCOMFORT_GAS_BXL_FR.pdf")
    # "SIBELGA 1,99 1,45 0,81 15,90 43,07 1001,55 0,17 24,96 0,11"
    sibelga = snap.dsos[DSO_SIBELGA]
    assert sibelga.tiers[TIER_T1].proportional == pytest.approx(0.0199)
    assert sibelga.tiers[TIER_T2].proportional == pytest.approx(0.0145)
    assert sibelga.tiers[TIER_T3].proportional == pytest.approx(0.0081)
    assert sibelga.tiers[TIER_T1].fixed_per_year == pytest.approx(15.90)
    assert sibelga.tiers[TIER_T2].fixed_per_year == pytest.approx(43.07)
    assert sibelga.tiers[TIER_T3].fixed_per_year == pytest.approx(1001.55)
    assert sibelga.transport == pytest.approx(0.0017)
    assert sibelga.metering_per_year == pytest.approx(24.96)
    assert snap.taxes.energy_contribution == pytest.approx(0.0011)
    assert snap.taxes.connection_fee == 0.0
    # "<= 10 m³/h 5 3,56": the 5 and 6 are footnote marks, not amounts.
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


def test_card_of_another_product_is_refused() -> None:
    with pytest.raises(ExtractorError, match="myComfort Variable"):
        totalenergies.parse_snapshot(
            "totalenergies_myessential_variable",
            REGION_WALLONIA,
            _card("MYCOMFORT_GAS_WAL_FR.pdf"),
        )


_ELECTRICITY_CARD = "2026_2_MYCOMFORT-FIXED_GAS_WAL_FR.pdf"


def test_an_electricity_card_under_the_gas_name_is_refused() -> None:
    """The archived February 2026 myComfort Fixe gas card of Wallonia is the
    electricity card, byte for byte, under the gas card's heading. It was
    refused only for a VAT line its layout moved."""
    text = _card(_ELECTRICITY_CARD)
    assert "TotalEnergies myComfort Fixe\nfévrier 2026\n" in text
    with pytest.raises(ExtractorError, match="an electricity card served under the gas"):
        totalenergies.parse_snapshot("totalenergies_mycomfort_fixed", REGION_WALLONIA, text)


async def test_fetch_for_month_takes_an_electricity_card_for_no_card() -> None:
    text = _card(_ELECTRICITY_CARD)
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(totalenergies, "fetch_pdf_text_layout", AsyncMock(return_value=text)),
    ):
        assert (
            await totalenergies.fetch_for_month(
                AsyncMock(), "totalenergies_mycomfort_fixed", REGION_WALLONIA, date(2026, 2, 1)
            )
            is None
        )


def test_card_of_another_region_is_refused() -> None:
    with pytest.raises(ExtractorError):
        _mycomfort(REGION_FLANDERS, "MYCOMFORT_GAS_WAL_FR.pdf")


def test_impact_is_not_sold_outside_wallonia() -> None:
    with pytest.raises(ExtractorError):
        totalenergies.parse_snapshot(
            "totalenergies_impact_variable", REGION_BRUSSELS, _card("IMPACT_GAS_WAL_FR.pdf")
        )


def test_unknown_contract_is_refused() -> None:
    with pytest.raises(ExtractorError):
        totalenergies.parse_snapshot(
            "totalenergies_mydynamic", REGION_WALLONIA, _card("MYCOMFORT_GAS_WAL_FR.pdf")
        )


@pytest.mark.parametrize(
    ("printed", "damaged"),
    [
        ("TVA % incluse", "TVA incluse"),
        ("Formule tarifaire", "Formule"),
        ("Tarif mensuel", "Tarif"),
        ("> 12.000 kWh", "plus de 12.000 kWh"),
        ("RESA SA", "RESA"),
    ],
)
def test_card_missing_a_mandatory_figure_fails_loud(printed: str, damaged: str) -> None:
    text = _card("MYCOMFORT_GAS_WAL_FR.pdf").replace(printed, damaged)
    with pytest.raises(ExtractorError):
        totalenergies.parse_snapshot("totalenergies_mycomfort_variable", REGION_WALLONIA, text)


@pytest.mark.parametrize(
    ("restated", "refusal"),
    [
        # Per MWh, the factor and the base would both be read ten times too
        # large.
        ("(€/MWh)", "formula unit '€/MWh'"),
        # No unit, where every card states one: the fee column's "(€/an)",
        # then the nearest heading, is not the formula's.
        ("", "formula unit None"),
    ],
)
def test_variable_card_stating_another_unit_is_refused(restated: str, refusal: str) -> None:
    text = _card("MYCOMFORT_GAS_WAL_FR.pdf")
    energy = _mycomfort(REGION_WALLONIA, "MYCOMFORT_GAS_WAL_FR.pdf").energy
    assert isinstance(energy, IndexedRates)
    assert energy.factor == pytest.approx(0.001007 * 1.06)
    assert energy.base == pytest.approx(0.00704 * 1.06)
    # The consumption column's heading, then the fee column's.
    headings = "\n(c€/kWh)\n(€/an)\n"
    assert text.count(headings) == 1
    with pytest.raises(ExtractorError, match=refusal):
        totalenergies.parse_snapshot(
            "totalenergies_mycomfort_variable",
            REGION_WALLONIA,
            text.replace(headings, f"\n{restated}\n(€/an)\n"),
        )


@pytest.mark.parametrize(
    ("contract", "name"),
    [
        ("totalenergies_mycomfort_fixed", "MYCOMFORT-FIXED_GAS_WAL_FR.pdf"),
        ("totalenergies_mycomfort_variable", "MYCOMFORT_GAS_WAL_FR.pdf"),
    ],
)
@pytest.mark.parametrize("restated", ["\n(€/MWh)\n(€/an)\n", "\n(c€/kWh)\n(€/mois)\n"])
def test_a_price_or_fee_under_another_heading_is_refused(
    contract: str, name: str, restated: str
) -> None:
    """The price is printed under "(c€/kWh)" and the fee under "(€/an)":
    restated per MWh or per month, either would be billed ten or twelve
    times out."""
    text = _card(name)
    headings = "\n(c€/kWh)\n(€/an)\n"
    assert text.count(headings) == 1
    totalenergies.parse_snapshot(contract, REGION_WALLONIA, text)
    with pytest.raises(ExtractorError, match="unit"):
        totalenergies.parse_snapshot(contract, REGION_WALLONIA, text.replace(headings, restated))


def test_index_history_reads_the_three_indices_by_delivery_month() -> None:
    table = totalenergies.parse_index_history(_card(_HISTORY))
    assert set(table) == {"TTF_M_RLP", "ZTP_M_RLP", "ZTP_Q_RLP"}
    # "08/2026 61,662 61,824": the quarter is not over, so no ZTP_Q_RLP yet.
    assert table["TTF_M_RLP"]["2026-08"] == pytest.approx(61.662)
    assert table["ZTP_M_RLP"]["2026-08"] == pytest.approx(61.824)
    assert "2026-08" not in table["ZTP_Q_RLP"]
    # "06/2026 44,983 44,696 45,453": the quarterly value on each of its months.
    assert table["TTF_M_RLP"]["2026-06"] == pytest.approx(44.983)
    for month in ("2026-04", "2026-05", "2026-06"):
        assert table["ZTP_Q_RLP"][month] == pytest.approx(45.453)
    # From "06/2024 34,174 34,084 30,165" to August 2026, and no September yet.
    assert table["TTF_M_RLP"]["2024-06"] == pytest.approx(34.174)
    assert len(table["TTF_M_RLP"]) == 27
    assert "2026-09" not in table["TTF_M_RLP"]


def test_index_history_with_another_column_order_is_refused() -> None:
    text = _card(_HISTORY).replace("TTF_M_RLP* ZTP_M_RLP*", "ZTP_M_RLP* TTF_M_RLP*")
    with pytest.raises(ExtractorError):
        totalenergies.parse_index_history(text)


@pytest.mark.parametrize(
    ("restated", "refusal"),
    [
        # In c€/kWh every value would price a tenth.
        ("indiqués en c€/kWh HTVA.", "states c€/kWh HTVA, expected €/MWh HTVA"),
        # Including VAT.
        ("indiqués en €/MWh TVAC.", "states €/MWh TVAC, expected €/MWh HTVA"),
        ("indiqués hors TVA.", "states no unit, expected €/MWh HTVA"),
    ],
)
def test_index_history_stating_another_unit_is_refused(restated: str, refusal: str) -> None:
    """The table carries no unit: the document states it under its title,
    "Les prix sont indiqués en €/MWh HTVA.", and the values are read under
    it alone."""
    text = _card(_HISTORY)
    printed = "indiqués en €/MWh HTVA."
    assert text.count(printed) == 1
    assert totalenergies.parse_index_history(text)["TTF_M_RLP"]["2026-08"] == pytest.approx(61.662)
    with pytest.raises(ExtractorError, match=refusal):
        totalenergies.parse_index_history(text.replace(printed, restated))


def test_index_history_stating_a_second_unit_is_refused() -> None:
    """A second table in another unit, as Engie's page gained in November
    2026, would overwrite the first one's rows: a document stating two
    units is not read."""
    again = "\nLes prix sont indiqués en c€/kWh HTVA.\n08/2026 6,1662 6,1824"
    with pytest.raises(ExtractorError, match="states c€/kWh HTVA, €/MWh HTVA, expected"):
        totalenergies.parse_index_history(_card(_HISTORY) + again)


_GAK = "Historique-valeurs-parametres-gaz-GAK-FR.pdf"


def test_group_purchase_history_reads_its_one_column() -> None:
    """ "PÉRIODE", "TTF_M_RLP*" alone on its line, then "10/2026 84,011": the
    copy of 30 November 2026, two months ahead of the main history."""
    values = totalenergies.parse_gak_history(_card(_GAK))
    assert values["2026-10"] == pytest.approx(84.011)
    assert values["2026-09"] == pytest.approx(75.31)
    assert values["2024-06"] == pytest.approx(34.174)
    assert len(values) == 29
    # Each read under its own header alone.
    with pytest.raises(ExtractorError, match="header"):
        totalenergies.parse_index_history(_card(_GAK))
    with pytest.raises(ExtractorError, match="header"):
        totalenergies.parse_gak_history(_card(_HISTORY))
    with pytest.raises(ExtractorError, match="states c€/kWh HTVA"):
        totalenergies.parse_gak_history(
            _card(_GAK).replace("indiqués en €/MWh HTVA.", "indiqués en c€/kWh HTVA.")
        )


def _documents(gak: str | ExtractorError) -> AsyncMock:
    """``fetch_pdf_text_layout`` answering the main history and, for the
    group purchase one, ``gak``: its text, or the error raised. No card
    answers."""

    async def read(_session: object, url: str) -> str:
        if url == totalenergies._INDEX_URL:
            return _card(_HISTORY)
        if "/tariff-card/" in url:
            raise ExtractorError("HTTP 503 fetching x")
        assert url == totalenergies._GAK_URL
        if isinstance(gak, ExtractorError):
            raise gak
        return gak

    return AsyncMock(side_effect=read)


@pytest.mark.freeze_time("2026-11-10 10:00:00+01:00")
async def test_fetch_index_adds_the_group_purchase_months_after_the_history() -> None:
    """The main history ended with August 2026 into December; the group
    purchase one, the same values on all 27 months both give, ran to
    October."""
    main = totalenergies.parse_index_history(_card(_HISTORY))
    with patch.object(totalenergies, "fetch_pdf_text_layout", _documents(_card(_GAK))):
        table = await totalenergies.fetch_index(AsyncMock())
    assert table["TTF_M_RLP"] == {
        **main["TTF_M_RLP"],
        "2026-09": pytest.approx(75.31),
        "2026-10": pytest.approx(84.011),
    }
    assert table["ZTP_M_RLP"] == main["ZTP_M_RLP"]
    assert table["ZTP_Q_RLP"] == main["ZTP_Q_RLP"]


@pytest.mark.parametrize(
    "damage",
    [
        # One month both give, differing: not the same series.
        ("\n08/2026 61,662\n", "\n08/2026 61,700\n"),
        # Not read: down, served as a web page, or not the one-column table.
        ExtractorError("HTTP 503 fetching x"),
        ExtractorError("expected a PDF at x, got a web page"),
        ("\nTTF_M_RLP*\n", "\nTTF_M_RLP* ZTP_M_RLP*\n"),
    ],
)
@pytest.mark.freeze_time("2026-09-10 10:00:00+02:00")
async def test_fetch_index_keeps_the_history_alone_without_a_usable_group_purchase_one(
    damage: tuple[str, str] | ExtractorError,
) -> None:
    gak: str | ExtractorError
    if isinstance(damage, tuple):
        assert _card(_GAK).count(damage[0]) == 1
        gak = _card(_GAK).replace(*damage)
    else:
        gak = damage
    with patch.object(totalenergies, "fetch_pdf_text_layout", _documents(gak)):
        table = await totalenergies.fetch_index(AsyncMock())
    assert table == totalenergies.parse_index_history(_card(_HISTORY))
    assert max(table["TTF_M_RLP"]) == "2026-08"


def test_a_variable_card_gives_the_index_it_was_priced_at() -> None:
    """December 2026's cards, at November's value: Elegant published 88,555
    of the same series."""
    text = _card("2026_12_MYCOMFORT-SMART_GAS_WAL_FR.pdf")
    value = totalenergies.card_index("totalenergies_mycomfort_smart", text)
    assert value == ("TTF_M_RLP", "2026-11", pytest.approx(88.555, abs=0.05))


def test_a_card_whose_index_was_published_gives_it_back() -> None:
    table = totalenergies.parse_gak_history(_card(_GAK))
    text = _card("2026_8_MYCOMFORT_GAS_WAL_FR.pdf")
    value = totalenergies.card_index("totalenergies_mycomfort_variable", text)
    assert value == ("TTF_M_RLP", "2026-07", pytest.approx(table["2026-07"], abs=0.05))


def test_a_card_that_left_its_price_blank_gives_no_index() -> None:
    """The first October 2026 issue prints only the yearly estimate."""
    text = _card("2026_12_MYCOMFORT-SMART_GAS_WAL_FR.pdf")
    blank, count = re.subn(r"(Compteur Simple\s*:)\s*\d+[.,]\d+", r"\1", text)
    assert count == 1
    assert totalenergies.card_index("totalenergies_mycomfort_smart", blank) is None


@pytest.mark.parametrize("card", ["read", "down"])
@pytest.mark.freeze_time("2026-12-10 10:00:00+01:00")
async def test_a_month_not_published_takes_the_value_of_the_card(card: str) -> None:
    """Neither history has November in December: the Walloon card gives it,
    provisional, and a card out of reach leaves October's."""
    read, asked = _cards({"latest": _DOWN if card == "down" else _gaz_variable("2026-12")})
    with patch.object(totalenergies, "fetch_pdf_text_layout", read):
        table = await totalenergies.fetch_index(AsyncMock())
    assert asked == ["latest"]
    november = index_for(table, "TTF_M_RLP", "2026-11")
    assert november is not None
    if card == "down":
        assert (november.month, november.stand_in) == ("2026-10", False)
    else:
        assert (november.month, november.stand_in) == ("2026-11", True)
        assert november.value == pytest.approx(88.555, abs=0.05)
    assert index_for(table, "TTF_M_RLP", "2026-10") == IndexValue(84.011, "2026-10")


@pytest.mark.freeze_time("2027-01-10 10:00:00+01:00")
async def test_the_plain_mean_of_a_january_card_stands_in_for_the_weighted_index() -> None:
    """January 2027's card was priced at December's TTF_M. A contract signed
    on an earlier card stays on TTF_M_RLP, whose last value is October's:
    December is priced on the card's value, not settled on it."""
    read, _asked = _cards({"latest": _gaz_variable("2027-01")})
    with patch.object(totalenergies, "fetch_pdf_text_layout", read):
        table = await totalenergies.fetch_index(AsyncMock())
    plain = index_for(table, "TTF_M", "2026-12")
    assert plain == IndexValue(approx(72.5, abs=0.05), "2026-12", stand_in=True)
    assert index_for(table, "TTF_M", "2027-01") == plain
    assert index_for(table, "TTF_M_RLP", "2026-12") == plain
    assert max(table["TTF_M_RLP"]) == "2026-10"


@pytest.mark.freeze_time("2027-02-20 10:00:00+01:00")
async def test_a_published_value_takes_over_from_the_one_lent() -> None:
    """The group purchase history reaches December: that value is final, and
    January's, which it lacks, is still the card's. An entry that held the
    one lent for December is moved off it as well."""
    read, _asked = _cards({"latest": _gaz_variable("2027-02"), "2027_1": _gaz_variable("2027-01")})

    parse = totalenergies.parse_gak_history

    def published(text: str) -> dict[str, float]:
        return {**parse(text), "2026-11": 88.6, "2026-12": 72.9}

    with patch.object(totalenergies, "fetch_pdf_text_layout", read):
        before = await totalenergies.fetch_index(AsyncMock())
        with patch.object(totalenergies, "parse_gak_history", published):
            after = await totalenergies.fetch_index(AsyncMock())
    lent = index_for(before, "TTF_M_RLP", "2026-12")
    assert lent == IndexValue(approx(72.5, abs=0.05), "2026-12", stand_in=True)
    for table in (after, merged_index(before, after, "2027-02")):
        assert index_for(table, "TTF_M_RLP", "2026-12") == IndexValue(72.9, "2026-12")
        january = index_for(table, "TTF_M_RLP", "2027-01")
        assert january is not None
        assert (january.month, january.stand_in) == ("2027-01", True)
        # The value of one index settles nothing of the other.
        plain = index_for(table, "TTF_M", "2026-12")
        assert plain is not None
        assert plain.stand_in


@pytest.fixture(autouse=True)
def _no_kept_card_values() -> Iterator[None]:
    totalenergies._kept_card_indices.clear()
    yield
    totalenergies._kept_card_indices.clear()


_DOWN = ExtractorError("HTTP 503 fetching x")
_NO_CARD = ExtractorError("expected a PDF at x, got a web page")


def _gaz_variable(month: str) -> str:
    """Gaz Variable's Walloon card as of ``month``: December's own layout up
    to December 2026, January's after."""
    if month <= "2026-12":
        text = _card("2026_12_MYCOMFORT-SMART_GAS_WAL_FR.pdf").replace(
            "TotalEnergies myComfort Smart\n", "TotalEnergies Gaz Variable\n"
        )
        heading = "\ndécembre 2026\n"
    else:
        text = _card("2027_1_GAZ-VARIABLE_GAS_WAL_FR.pdf")
        heading = "\njanvier 2027\n"
    assert heading in text
    year, number = month.split("-")
    names = ("janvier", "février", "mars", "avril", "novembre", "décembre")
    name = dict(zip(("01", "02", "03", "04", "11", "12"), names, strict=True))[number]
    return text.replace(heading, f"\n{name} {year}\n")


def _cards(answers: dict[str, str | ExtractorError]) -> tuple[AsyncMock, list[str]]:
    """``fetch_pdf_text_layout`` answering both histories, and Gaz Variable's
    Walloon cards by "latest" or "2026_12"; any other card is no PDF. The
    list names the cards asked for."""
    asked: list[str] = []

    async def read(_session: object, url: str) -> str:
        if url == totalenergies._INDEX_URL:
            return _card(_HISTORY)
        if url == totalenergies._GAK_URL:
            return _card(_GAK)
        name = url.removeprefix(_ARCHIVE).replace("latest/", "latest_")
        assert name.endswith("_GAZ-VARIABLE_GAS_WAL_FR.pdf")
        which = name.removesuffix("_GAZ-VARIABLE_GAS_WAL_FR.pdf")
        asked.append(which)
        answer = answers.get(which, _NO_CARD)
        if isinstance(answer, ExtractorError):
            raise answer
        return answer

    return AsyncMock(side_effect=read), asked


def _borrowed(table: IndexTable, index: str) -> dict[str, float]:
    return table.get(stand_in_name(index), {})


@pytest.mark.freeze_time("2027-01-02 18:00:00+01:00")
async def test_november_s_value_is_read_off_december_s_kept_card() -> None:
    """January's card took December's place at the live address on 2 January,
    both histories at October still: November's TTF_M_RLP is on the copy kept
    of December's. November's card, at a value the history has, is not read."""
    read, asked = _cards(
        {
            "latest": _gaz_variable("2027-01"),
            "2026_12": _gaz_variable("2026-12"),
            "2026_11": _gaz_variable("2026-11"),
        }
    )
    with patch.object(totalenergies, "fetch_pdf_text_layout", read):
        table = await totalenergies.fetch_index(AsyncMock())
    assert asked == ["latest", "2026_12"]
    assert _borrowed(table, "TTF_M_RLP") == {
        "2026-11": pytest.approx(88.555, abs=0.05),
        "2026-12": pytest.approx(72.5, abs=0.05),
    }
    assert _borrowed(table, "TTF_M") == {"2026-12": pytest.approx(72.5, abs=0.05)}
    december = index_for(table, "TTF_M_RLP", "2026-12")
    assert december is not None
    assert (december.month, december.stand_in) == ("2026-12", True)


@pytest.mark.freeze_time("2027-03-10 10:00:00+01:00")
async def test_kept_cards_are_read_once_and_this_month_s_every_time() -> None:
    """Four cards at most; a second read asks for this month's alone."""
    read, asked = _cards(
        {
            "latest": _gaz_variable("2027-03"),
            "2027_2": _gaz_variable("2027-02"),
            "2027_1": _gaz_variable("2027-01"),
            "2026_12": _gaz_variable("2026-12"),
        }
    )
    with patch.object(totalenergies, "fetch_pdf_text_layout", read):
        first = await totalenergies.fetch_index(AsyncMock())
        assert asked == ["latest", "2027_2", "2027_1", "2026_12"]
        asked.clear()
        assert await totalenergies.fetch_index(AsyncMock()) == first
    assert asked == ["latest"]
    assert sorted(_borrowed(first, "TTF_M")) == ["2026-12", "2027-01", "2027-02"]
    assert sorted(_borrowed(first, "TTF_M_RLP")) == ["2026-11", "2026-12", "2027-01", "2027-02"]


@pytest.mark.freeze_time("2027-04-10 10:00:00+02:00")
async def test_no_more_than_four_cards_are_read_for_their_values() -> None:
    read, asked = _cards(
        {
            "latest": _gaz_variable("2027-04"),
            "2027_3": _gaz_variable("2027-03"),
            "2027_2": _gaz_variable("2027-02"),
            "2027_1": _gaz_variable("2027-01"),
            "2026_12": _gaz_variable("2026-12"),
        }
    )
    with patch.object(totalenergies, "fetch_pdf_text_layout", read):
        table = await totalenergies.fetch_index(AsyncMock())
    assert asked == ["latest", "2027_3", "2027_2", "2027_1"]
    assert sorted(_borrowed(table, "TTF_M")) == ["2026-12", "2027-01", "2027-02", "2027-03"]


@pytest.mark.parametrize(
    ("latest", "january", "asked_for", "plain", "weighted"),
    [
        # January's copy is missing or another month's card: passed over.
        ("2027-02", _NO_CARD, ["latest", "2027_1", "2026_12"], ["2027-01"], ["2026-11"]),
        ("2027-02", "2027-02", ["latest", "2027_1", "2026_12"], ["2027-01"], ["2026-11"]),
        # The site stops answering: what was read stands.
        ("2027-02", _DOWN, ["latest", "2027_1"], ["2027-01"], []),
        # This month's card does not read: the copies still do.
        (
            _NO_CARD,
            "2027-01",
            ["latest", "2027_1", "2026_12"],
            ["2026-12"],
            ["2026-11"],
        ),
        (_DOWN, "2027-01", ["latest"], [], []),
        # Early in the month the live card is still the month before's.
        ("2027-01", "2027-01", ["latest", "2026_12"], ["2026-12"], ["2026-11"]),
    ],
)
@pytest.mark.freeze_time("2027-02-02 10:00:00+01:00")
async def test_a_card_that_does_not_read_costs_its_own_month_alone(
    latest: str | ExtractorError,
    january: str | ExtractorError,
    asked_for: list[str],
    plain: list[str],
    weighted: list[str],
) -> None:
    def text(card: str | ExtractorError) -> str | ExtractorError:
        return card if isinstance(card, ExtractorError) else _gaz_variable(card)

    read, asked = _cards(
        {
            "latest": text(latest),
            "2027_1": text(january),
            "2026_12": _gaz_variable("2026-12"),
        }
    )
    with patch.object(totalenergies, "fetch_pdf_text_layout", read):
        table = await totalenergies.fetch_index(AsyncMock())
    assert asked == asked_for
    assert sorted(_borrowed(table, "TTF_M")) == plain
    assert sorted(_borrowed(table, "TTF_M_RLP")) == [*weighted, *plain]
    # A copy that gave nothing of its own month is asked for again.
    kept = {url.rsplit("/", 1)[1].split("_GAZ")[0] for url in totalenergies._kept_card_indices}
    assert kept == {
        name
        for name in asked_for
        if name != "latest" and not (name == "2027_1" and january != "2027-01")
    }


@pytest.mark.parametrize(
    ("contract", "region", "name", "formula", "factor", "base", "price", "fee"),
    [
        (
            "totalenergies_gaz_variable",
            REGION_WALLONIA,
            "2027_1_GAZ-VARIABLE_GAS_WAL_FR.pdf",
            "0.1008 * TTF_M + 0.814",
            0.1008,
            0.814,
            0.0861,
            100.0,
        ),
        (
            "totalenergies_mycomfort_variable",
            REGION_FLANDERS,
            "2027_1_MYCOMFORT_GAS_VL_FR.pdf",
            "0.1008 * TTF_M + 0.714",
            0.1008,
            0.714,
            0.085,
            90.0,
        ),
        (
            "totalenergies_myessential_variable",
            REGION_BRUSSELS,
            "2027_1_MYESSENTIAL_GAS_BXL_FR.pdf",
            "0.1012 * TTF_M + 1.51",
            0.1012,
            1.51,
            0.0938,
            35.0,
        ),
    ],
)
def test_january_2027_cards_are_priced_on_the_plain_mean(
    contract: str,
    region: str,
    name: str,
    formula: str,
    factor: float,
    base: float,
    price: float,
    fee: float,
) -> None:
    """ "0.1008 * TTF_M + 0.814 Formule tarifaire", the index "M TTF rek gem
    EOD EEX", a plain mean. Every card solves to one December value, 72,5."""
    snap = totalenergies.parse_snapshot(contract, region, _card(name))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert (energy.index, energy.formula) == ("TTF_M", formula)
    assert energy.factor == pytest.approx(factor / 100 * 1.06)
    assert energy.base == pytest.approx(base / 100 * 1.06)
    assert energy.price == pytest.approx(price)
    assert energy.yearly_fixed_fee == pytest.approx(fee)
    assert (energy.price - energy.base) / energy.factor == pytest.approx(72.5, abs=0.06)
    assert snap.publication_label == "2027-01"


def test_january_2027_cards_print_the_year_s_network_and_levies() -> None:
    """RESA's row with the trucked-gas supplement, as printed; the Brussels
    levy of a small meter above 5 000 kWh up from 12,59 to 12,97."""
    walloon = totalenergies.parse_snapshot(
        "totalenergies_gaz_variable",
        REGION_WALLONIA,
        _card("2027_1_GAZ-VARIABLE_GAS_WAL_FR.pdf"),
    )
    assert walloon.dsos[DSO_ORES].tiers[TIER_T1].proportional == pytest.approx(0.0466)
    assert walloon.dsos[DSO_RESA].tiers[TIER_T1].proportional == pytest.approx(0.0580)
    assert walloon.taxes.excise_bands == (
        (12000.0, pytest.approx(0.0121)),
        (None, pytest.approx(0.0130)),
    )
    brussels = totalenergies.parse_snapshot(
        "totalenergies_myessential_variable",
        REGION_BRUSSELS,
        _card("2027_1_MYESSENTIAL_GAS_BXL_FR.pdf"),
    )
    assert brussels.taxes.osp_by_caliber is not None
    assert brussels.taxes.osp_by_caliber["q10_gt5000"] == pytest.approx(12.97)


def test_group_purchase_months_need_a_month_in_common() -> None:
    table = {"TTF_M_RLP": {"2026-08": 61.662}}
    with pytest.raises(ExtractorError, match="shares no month"):
        totalenergies.with_later_months(table, {"2026-09": 75.31})
    assert totalenergies.with_later_months(table, {"2026-08": 61.662, "2026-09": 75.31}) == {
        "TTF_M_RLP": {"2026-08": 61.662, "2026-09": 75.31}
    }


def test_regions_follow_the_cards_totalenergies_publishes() -> None:
    by_id = {c.id: c for c in totalenergies.EXTRACTOR.contracts}
    assert by_id["totalenergies_impact_variable"].regions == frozenset({REGION_WALLONIA})
    assert by_id["totalenergies_mycomfort_variable"].regions == frozenset(REGIONS)
    assert by_id["totalenergies_mycomfort_variable"].label == "TotalEnergies myComfort Variable"
    assert by_id["totalenergies_gaz_fixed"].kind == "fixed"


async def test_fetch_reads_the_latest_card_of_the_region() -> None:
    text = _card("MYCOMFORT_GAS_VL_FR.pdf")
    with patch.object(totalenergies, "fetch_pdf_text_layout", AsyncMock(return_value=text)) as got:
        snap = await totalenergies.fetch(
            AsyncMock(), "totalenergies_mycomfort_variable", REGION_FLANDERS
        )
    assert got.call_args.args[1] == _LATEST + "MYCOMFORT_GAS_VL_FR.pdf"
    assert snap.source_url == _LATEST + "MYCOMFORT_GAS_VL_FR.pdf"


async def test_probe_heads_the_latest_card() -> None:
    with patch.object(
        totalenergies, "head_freshness_key", AsyncMock(return_value="Tue, 01 Sep 2026")
    ) as head:
        key = await totalenergies.probe(AsyncMock(), "totalenergies_gaz_fixed", REGION_BRUSSELS)
        assert key == "Tue, 01 Sep 2026"
        assert head.call_args.args[1] == _LATEST + "GAZ-FIXE_GAS_BXL_FR.pdf"
        assert (
            await totalenergies.probe(AsyncMock(), "totalenergies_impact_variable", REGION_FLANDERS)
            is None
        )
        assert head.call_count == 1


@pytest.mark.parametrize(
    ("region", "code", "printed", "base", "fixed"),
    [
        (REGION_FLANDERS, "VL", 0.1018, 0.684, 0.0889),
        (REGION_WALLONIA, "WAL", 0.1028, 0.784, 0.0899),
        (REGION_BRUSSELS, "BXL", 0.1104, 1.5, 0.0975),
    ],
)
def test_mycomfort_smart_cards_of_december_2026(
    region: str, code: str, printed: float, base: float, fixed: float
) -> None:
    """myComfort Smart and Smart Fixe, sold from December 2026: one price,
    no bands, on the myComfort layout. Each variable card's indicative price
    is its formula at November's TTF_M_RLP, 88,5 to 88,6 EUR/MWh in all three
    regions ((10,18 / 1,06 - 0,684) / 0,1007 in Flanders), and neither card
    is read as the other."""
    variable = totalenergies.parse_snapshot(
        "totalenergies_mycomfort_smart", region, _card(f"2026_12_MYCOMFORT-SMART_GAS_{code}_FR.pdf")
    )
    energy = variable.energy
    assert isinstance(energy, IndexedRates)
    assert energy.price == pytest.approx(printed)
    assert energy.yearly_fixed_fee == pytest.approx(90.0)
    assert energy.factor == pytest.approx(0.1007 / 100 * 1.06)
    assert energy.base == pytest.approx(base / 100 * 1.06)
    # The factor is per EUR/MWh, so the price less the base solves to it.
    assert 88.4 < (printed - energy.base) / energy.factor < 88.7
    assert variable.publication_label == "2026-12"
    fixed_text = _card(f"2026_12_MYCOMFORT-SMART-FIXED_GAS_{code}_FR.pdf")
    snap = totalenergies.parse_snapshot("totalenergies_mycomfort_smart_fixed", region, fixed_text)
    assert snap.energy == FixedRates(price=approx(fixed), yearly_fixed_fee=90.0)
    assert snap.publication_label == "2026-12"
    with pytest.raises(ExtractorError):
        totalenergies.parse_snapshot("totalenergies_mycomfort_smart", region, fixed_text)
    with pytest.raises(ExtractorError):
        totalenergies.parse_snapshot("totalenergies_mycomfort_fixed", region, fixed_text)


def test_impact_is_withdrawn_in_december_2026() -> None:
    """No December 2026 card came for Impact Variable, and the listing
    stopped linking it in mid-December, its November card left up."""
    withdrawn = {
        c.id: c.withdrawn for c in totalenergies.EXTRACTOR.contracts if c.withdrawn is not None
    }
    assert withdrawn == {"totalenergies_impact_variable": date(2026, 12, 1)}


async def test_a_withdrawn_product_is_not_fetched_but_its_past_months_are() -> None:
    """Households on Impact keep its last card: the live address, which still
    served November's on 15 December 2026, is not read as current, and a past
    month is still read off the copy kept of it."""
    text = _card("IMPACT_GAS_WAL_FR.pdf")
    with (
        freeze_time(datetime(2026, 12, 15, 12)),
        patch.object(totalenergies, "fetch_pdf_text_layout", AsyncMock(return_value=text)) as got,
    ):
        with pytest.raises(
            ExtractorError,
            match="TotalEnergies withdrew TotalEnergies Impact Variable on 2026-12-01",
        ):
            await totalenergies.fetch(AsyncMock(), "totalenergies_impact_variable", REGION_WALLONIA)
        got.assert_not_called()
        snap = await totalenergies.fetch_for_month(
            AsyncMock(), "totalenergies_impact_variable", REGION_WALLONIA, date(2026, 9, 1)
        )
    assert got.call_args.args[1] == _ARCHIVE + "2026_9_IMPACT_GAS_WAL_FR.pdf"
    assert snap is not None and snap.publication_label == "2026-09"


async def test_fetch_for_month_asks_for_the_unpadded_month() -> None:
    text = _card("2026_8_MYCOMFORT_GAS_WAL_FR.pdf")
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(totalenergies, "fetch_pdf_text_layout", AsyncMock(return_value=text)) as got,
    ):
        snap = await totalenergies.fetch_for_month(
            AsyncMock(), "totalenergies_mycomfort_variable", REGION_WALLONIA, date(2026, 8, 1)
        )
    assert got.call_args.args[1] == _ARCHIVE + "2026_8_MYCOMFORT_GAS_WAL_FR.pdf"
    assert snap is not None
    assert snap.valid_until == date(2026, 8, 31)
    assert snap.source_url == _ARCHIVE + "2026_8_MYCOMFORT_GAS_WAL_FR.pdf"
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.price == pytest.approx(0.0641)


async def test_fetch_for_month_refuses_a_card_for_another_month() -> None:
    text = _card("MYCOMFORT_GAS_WAL_FR.pdf")
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(totalenergies, "fetch_pdf_text_layout", AsyncMock(return_value=text)),
    ):
        assert (
            await totalenergies.fetch_for_month(
                AsyncMock(), "totalenergies_mycomfort_variable", REGION_WALLONIA, date(2026, 8, 1)
            )
            is None
        )


async def test_fetch_for_month_raises_on_a_transient_failure() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(
            totalenergies,
            "fetch_pdf_text_layout",
            AsyncMock(side_effect=ExtractorError("HTTP 503 fetching x")),
        ),
        pytest.raises(ExtractorError),
    ):
        await totalenergies.fetch_for_month(
            AsyncMock(), "totalenergies_gaz_fixed", REGION_WALLONIA, date(2026, 8, 1)
        )


async def test_fetch_for_month_treats_the_soft_404_as_no_card() -> None:
    """A month the archive does not hold answers 200 with an HTML page."""
    soft_404 = ExtractorError("expected a PDF at x, got a web page")
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(totalenergies, "fetch_pdf_text_layout", AsyncMock(side_effect=soft_404)),
    ):
        assert (
            await totalenergies.fetch_for_month(
                AsyncMock(), "totalenergies_gaz_fixed", REGION_WALLONIA, date(2025, 1, 1)
            )
            is None
        )


async def test_fetch_for_month_follows_the_brussels_clock() -> None:
    """At 00:30 on 1 October in Brussels a UTC host is still in September. The
    October card may be asked for, and the September one it gets is refused."""
    text = _card("MYCOMFORT_GAS_WAL_FR.pdf")
    with (
        freeze_time(datetime(2026, 9, 30, 22, 30)),
        patch.object(totalenergies, "fetch_pdf_text_layout", AsyncMock(return_value=text)) as got,
    ):
        snap = await totalenergies.fetch_for_month(
            AsyncMock(), "totalenergies_mycomfort_variable", REGION_WALLONIA, date(2026, 10, 1)
        )
    assert got.call_args.args[1] == _ARCHIVE + "2026_10_MYCOMFORT_GAS_WAL_FR.pdf"
    assert snap is None


async def test_fetch_for_month_does_not_ask_for_the_future_or_an_unsold_region() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(totalenergies, "fetch_pdf_text_layout", AsyncMock()) as got,
    ):
        assert (
            await totalenergies.fetch_for_month(
                AsyncMock(), "totalenergies_gaz_fixed", REGION_WALLONIA, date(2026, 10, 1)
            )
            is None
        )
        assert (
            await totalenergies.fetch_for_month(
                AsyncMock(), "totalenergies_impact_variable", REGION_FLANDERS, date(2026, 8, 1)
            )
            is None
        )
    got.assert_not_called()
