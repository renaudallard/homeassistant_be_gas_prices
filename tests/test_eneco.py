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

"""Eneco gas card extractor, against the September 2026 cards and the
archive issues back to March 2022."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime
from functools import cache
from unittest.mock import AsyncMock, patch

import pytest
from freezegun import freeze_time

from custom_components.be_gas_prices.bill import IndexValue, bill_month, contract_leg, index_for
from custom_components.be_gas_prices.compare import IndexCache, quote_contract, quoted_leg
from custom_components.be_gas_prices.const import (
    CALIBER_Q10,
    DSO_FLUVIUS_HALLE_VILVOORDE,
    DSO_FLUVIUS_KEMPEN,
    DSO_FLUVIUS_MIDDEN_VLAANDEREN,
    DSO_ORES,
    DSO_RESA,
    FLUVIUS_KEYS,
    REGION_BRUSSELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
    TIER_T1,
    TIER_T2,
)
from custom_components.be_gas_prices.providers import eneco
from custom_components.be_gas_prices.providers._parse import to_float
from custom_components.be_gas_prices.providers._rates import EnergyRates, FixedRates, IndexedRates
from custom_components.be_gas_prices.providers.base import (
    CardNotListedError,
    ExtractorError,
    IndexTable,
    SupplierSnapshot,
    stand_in_name,
)
from custom_components.be_gas_prices.running_costs import Household
from tests import FIXTURES, approx, fixture_page, fixture_text

_CDN = "https://cdn.eneco.be/downloads/nl/general/tk"
_FLEX_2609 = "BC_032_012609_NL_ENECO_GAS_FLEX.pdf"
_FLEX_ONE_2609 = "BC_032_012609_NL_ENECO_GAS_FLEX_ONE.pdf"
_FIX_2609 = "BC_032_012609_NL_ENECO_GAS_FIX.pdf"
_FIX_ONE_2610 = "BC_032_012610_NL_ENECO_GAS_FIX_ONE.pdf"
_FLEX_2608 = "BC_032_012608_NL_ENECO_GAS_FLEX.pdf"
_FLEX_2604 = "BC_032_012604_NL_ENECO_GAS_FLEX.pdf"
_FLEX_2611 = "BC_032_012611_NL_ENECO_GAS_FLEX.pdf"
_FLEX_2412 = "BC_032_012412_NL_ENECO_GAS_FLEX.pdf"
_FLEX_2210 = "BC_032_012210_NL_ENECO_GAS_FLEX.pdf"
_FLEX_2209 = "BC_032_012209_NL_ENECO_GAS_FLEX.pdf"
_FLEX_2207 = "BC_032_012207_NL_ENECO_GAS_FLEX.pdf"
_FLEX_2203 = "BC_032_012203_NL_ENECO_GAS_FLEX.pdf"
_FLEX_2701 = "BC_032_112701_NL_ENECO_GAS_FLEX.pdf"
_FLEX_ONE_WALLONIA_2701 = "BC_032_212701_NL_ENECO_GAS_FLEX_ONE.pdf"
_INDEX_PDF = "indexatieparameters-aardgas.pdf"
_ACQ = "https://cdn.eneco.be/downloads/nl/b2c/acq"
# The current indexation PDF and the older one as Eneco served them on 24
# November 2026: the current one starts in January 2024, the older one in
# January 2023.
_INDEX_PDFS_2611 = {
    f"{_ACQ}/indexatieparameters-aardgas-oud.pdf": "indexatieparameters-aardgas-oud.pdf",
    f"{_ACQ}/indexatieparameters-aardgas.pdf": "indexatieparameters-aardgas_2026-11.pdf",
}


def _card(name: str) -> str:
    return fixture_text("eneco", name)


def _parse(contract: str, region: str, name: str) -> SupplierSnapshot:
    return eneco.parse_snapshot(contract, region, _card(name), f"{_CDN}/{name}")


@cache
def _index_text() -> str:
    return eneco.index_table_text((FIXTURES / "eneco" / _INDEX_PDF).read_bytes())


@cache
def _index_table() -> IndexTable:
    return eneco.parse_index_text(_index_text())


@cache
def _rendered_index(name: str) -> str:
    return eneco.index_table_text((FIXTURES / "eneco" / name).read_bytes())


async def _fetched_index(old: Callable[[str], str] = lambda text: text) -> IndexTable:
    """What fetch_index reads off the two PDFs of November 2026, the older
    one's text passed through ``old``."""

    async def rendered(_session: object, url: str, **_kwargs: object) -> str:
        text = _rendered_index(_INDEX_PDFS_2611[url])
        return old(text) if url.endswith("-oud.pdf") else text

    with patch.object(eneco, "fetch_pdf_rendered", rendered):
        return await eneco.fetch_index(AsyncMock())


@pytest.mark.parametrize("region", [REGION_FLANDERS, REGION_WALLONIA])
def test_flex_is_priced_at_the_last_known_index(region: str) -> None:
    """TTFDAW-RLP-M is only known once the month is over, so the Maandprijs
    is the formula at the last value, footnoted "08/2026: €61,6374/MWh"."""
    snap = _parse("eneco_aardgas_flex", region, _FLEX_2609)
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "TTFDAW-RLP-M"
    assert not energy.settled
    assert energy.period == "month"
    assert energy.price == pytest.approx(0.0767)
    assert energy.yearly_fixed_fee == pytest.approx(65.0)
    # "(0,1 X TTFDAW-RLP-M + 1,074) X 1,06" in c EUR/kWh: the printed 1,06
    # is applied once, not grossed up again.
    assert energy.formula == "(0,1 X TTFDAW-RLP-M + 1,074) X 1,06"
    assert energy.factor == pytest.approx(0.001 * 1.06)
    assert energy.base == pytest.approx(0.01074 * 1.06)
    assert energy.at(61.6374) == pytest.approx(0.0767, abs=5e-5)
    assert snap.publication_label == "2026-09"
    assert snap.valid_until == date(2026, 9, 30)
    assert snap.source_url == f"{_CDN}/{_FLEX_2609}"
    assert snap.taxes.card_vat_rate == pytest.approx(0.06)
    assert snap.taxes.vat_rate == 0.0


def test_flex_one_has_its_own_base() -> None:
    """Same layout, factor and fee as Flex, a lower base: "(0,1 X
    TTFDAW-RLP-M + 0,437) X 1,06", 7,00 at the same footnoted value."""
    energy = _parse("eneco_aardgas_flex_one", REGION_FLANDERS, _FLEX_ONE_2609).energy
    assert isinstance(energy, IndexedRates)
    assert energy.factor == pytest.approx(0.001 * 1.06)
    assert energy.base == pytest.approx(0.00437 * 1.06)
    assert energy.price == pytest.approx(0.07)
    assert energy.yearly_fixed_fee == pytest.approx(65.0)
    assert energy.at(61.6374) == pytest.approx(0.07, abs=5e-5)


def test_vast_is_fixed() -> None:
    # "65,00 9,13" under "VASTE VERGOEDING (€/jaar) VERBRUIK (€cent/kWh)".
    snap = _parse("eneco_aardgas_vast", REGION_WALLONIA, _FIX_2609)
    assert snap.energy == FixedRates(price=approx(0.0913), yearly_fixed_fee=65.0)
    assert snap.publication_label == "2026-09"


@pytest.mark.parametrize(("region", "dsos"), [(REGION_FLANDERS, 8), (REGION_WALLONIA, 2)])
def test_fix_one_is_fixed(region: str, dsos: int) -> None:
    # "65,00 9,07", a year fixed, sold from October 2026 beside Vast.
    snap = _parse("eneco_aardgas_fix_one", region, _FIX_ONE_2610)
    assert snap.energy == FixedRates(price=approx(0.0907), yearly_fixed_fee=65.0)
    assert snap.publication_label == "2026-10"
    assert len(snap.dsos) == dsos


def test_january_2027_s_flemish_flex_is_on_the_average_index() -> None:
    """ "(0,1 X TTFDAH-AVG-M + 1,074) X 1,06", 8,85 at "12/2026: €72,75/MWh",
    the name broken over two lines in the small print."""
    snap = _parse("eneco_aardgas_flex", REGION_FLANDERS, _FLEX_2701)
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "TTFDAH-AVG-M"
    assert energy.period == "month"
    assert energy.price == pytest.approx(0.0885)
    assert energy.yearly_fixed_fee == pytest.approx(65.0)
    assert energy.factor == pytest.approx(0.001 * 1.06)
    assert energy.base == pytest.approx(0.01074 * 1.06)
    assert energy.at(72.75) == pytest.approx(0.0885, abs=5e-5)
    assert snap.publication_label == "2027-01"
    assert snap.valid_until == date(2027, 1, 31)
    # The fee is by the day now: "pro rata het aantal leveringsdagen".
    assert snap.minimum_fee is None
    assert set(snap.dsos) == FLUVIUS_KEYS
    # "(INTERGEM) 15,43 2,24 81,97 0,91 19,59", "0,172 €cent/kWh".
    midden = snap.dsos[DSO_FLUVIUS_MIDDEN_VLAANDEREN]
    assert midden.tiers[TIER_T1].fixed_per_year == pytest.approx(15.43)
    assert midden.tiers[TIER_T2].proportional == pytest.approx(0.0091)
    assert midden.metering_per_year == pytest.approx(19.59)
    assert midden.transport == pytest.approx(0.00172)
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.012073)),
        (None, pytest.approx(0.012974)),
    )


def test_january_2027_s_walloon_flex_one() -> None:
    snap = _parse("eneco_aardgas_flex_one", REGION_WALLONIA, _FLEX_ONE_WALLONIA_2701)
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    # "8,27 Maandprijs", "(0,1 X TTFDAH-AVG-M + 0,525) X 1,06".
    assert energy.index == "TTFDAH-AVG-M"
    assert energy.price == pytest.approx(0.0827)
    assert energy.base == pytest.approx(0.00525 * 1.06)
    assert set(snap.dsos) == {DSO_ORES, DSO_RESA}
    # As printed, about 3% under ORES's tariff of 2027, 33,97 and 4,66 in T1:
    # "ORES (Namur) 33,25 4,52 148,20 2,31 -", "TECTEO RESA 35,21 5,18 124,25 2,82 -".
    assert snap.dsos[DSO_ORES].tiers[TIER_T1].proportional == pytest.approx(0.0452)
    assert snap.dsos[DSO_RESA].tiers[TIER_T2].fixed_per_year == pytest.approx(124.25)
    assert snap.taxes.connection_fee == pytest.approx(0.000075)


@pytest.mark.parametrize(
    ("contract", "region", "name"),
    [
        ("eneco_aardgas_flex", REGION_WALLONIA, _FLEX_2701),
        ("eneco_aardgas_flex_one", REGION_FLANDERS, _FLEX_ONE_WALLONIA_2701),
    ],
)
def test_a_card_of_the_other_region_is_refused(contract: str, region: str, name: str) -> None:
    with pytest.raises(ExtractorError, match="DSO rows not found"):
        _parse(contract, region, name)


@pytest.mark.parametrize(
    ("contract", "name"),
    [
        ("eneco_aardgas_flex", _FLEX_ONE_2609),
        ("eneco_aardgas_flex_one", _FLEX_2609),
        ("eneco_aardgas_flex", _FIX_2609),
        ("eneco_aardgas_fix_one", _FIX_2609),
        ("eneco_aardgas_vast", _FIX_ONE_2610),
    ],
)
def test_card_of_another_product_is_refused(contract: str, name: str) -> None:
    """Flex and Flex One print the same layout, so only the title tells them
    apart."""
    with pytest.raises(ExtractorError, match="titled"):
        _parse(contract, REGION_FLANDERS, name)


def test_a_line_of_spaces_is_read_past_in_time() -> None:
    """The wrapped-label pattern once scanned the spaces after a label again
    from every one of them: 64 kB of them after the real card took seconds.
    The card still reads as it does alone."""
    card = _card(_FLEX_2609)
    started = time.monotonic()
    snap = eneco.parse_snapshot(
        "eneco_aardgas_flex", REGION_FLANDERS, card + "\nA" + " " * 64000 + "\nx\n", "url"
    )
    assert time.monotonic() - started < 1.0
    assert snap == eneco.parse_snapshot("eneco_aardgas_flex", REGION_FLANDERS, card, "url")


@pytest.mark.parametrize(
    ("contract", "name", "crafted"),
    [
        ("eneco_aardgas_vast", _FIX_2609, "VERBRUIK" + "\n" * 32000 + "x\n"),
        (
            "eneco_aardgas_flex",
            _FLEX_2609,
            "VERBRUIK\n(€cent/kWh)\n60,00\n7,20" + " " * 32000 + "x\n",
        ),
        (
            "eneco_aardgas_flex",
            _FLEX_2210,
            "VERBRUIK\n(€cent/kWh)\n52,56\n22,74" + " " * 32000 + "x\n",
        ),
    ],
    ids=["blank lines after the heading", "spaces before a label", "spaces on a 2022 card"],
)
def test_crafted_energy_blocks_are_read_past_in_time(
    contract: str, name: str, crafted: str
) -> None:
    """The energy patterns once split a run of blank lines after "VERBRUIK",
    or of spaces where a label's ">" bullet may stand, every way before
    failing: such a block below the card's title took 5,9 s.
    The cards still read as they do alone."""
    card = _card(name)
    title, rest = card.split("\n", 1)
    started = time.monotonic()
    snap = eneco.parse_snapshot(contract, REGION_FLANDERS, f"{title}\n{crafted}{rest}", "url")
    assert time.monotonic() - started < 1.0
    assert snap == eneco.parse_snapshot(contract, REGION_FLANDERS, card, "url")


def test_flanders_rows_include_the_wrapped_label() -> None:
    snap = _parse("eneco_aardgas_flex", REGION_FLANDERS, _FLEX_2609)
    assert set(snap.dsos) == FLUVIUS_KEYS
    # "FLUVIUS MIDDEN VLAANDEREN" / "(INTERGEM) 16,33 2,32 86,71 0,91 18,92",
    # the one label pypdf wraps.
    midden = snap.dsos[DSO_FLUVIUS_MIDDEN_VLAANDEREN]
    assert midden.tiers[TIER_T1].fixed_per_year == pytest.approx(16.33)
    assert midden.tiers[TIER_T1].proportional == pytest.approx(0.0232)
    assert midden.tiers[TIER_T2].fixed_per_year == pytest.approx(86.71)
    assert midden.tiers[TIER_T2].proportional == pytest.approx(0.0091)
    assert midden.metering_per_year == pytest.approx(18.92)
    # Transport is the Fluxys note: "0,165 €cent/kWh (incl. btw)".
    assert midden.transport == pytest.approx(0.00165)
    assert set(midden.tiers) == {TIER_T1, TIER_T2}
    # "FLUVIUS HALLE VILVOORDE 17,59 2,50 93,38 0,98 18,92"
    halle = snap.dsos[DSO_FLUVIUS_HALLE_VILVOORDE]
    assert halle.tiers[TIER_T1].fixed_per_year == pytest.approx(17.59)
    assert halle.tiers[TIER_T1].proportional == pytest.approx(0.025)
    assert halle.tiers[TIER_T2].fixed_per_year == pytest.approx(93.38)
    assert halle.tiers[TIER_T2].proportional == pytest.approx(0.0098)
    # "FLUVIUS KEMPEN (IVEKA) 16,17 2,27 85,83 0,88 18,92" is Fluvius Kempen.
    kempen = snap.dsos[DSO_FLUVIUS_KEMPEN]
    assert kempen.tiers[TIER_T1].proportional == pytest.approx(0.0227)
    assert kempen.tiers[TIER_T2].fixed_per_year == pytest.approx(85.83)
    assert snap.taxes.connection_fee == 0.0
    assert snap.taxes.osp_by_caliber is None


def test_wallonia_table_collapses_the_ores_sub_areas() -> None:
    snap = _parse("eneco_aardgas_flex", REGION_WALLONIA, _FLEX_2609)
    assert set(snap.dsos) == {DSO_ORES, DSO_RESA}
    # "ORES (Namur) 31,91 4,29 140,93 2,21 -": no metering in Wallonia.
    ores = snap.dsos[DSO_ORES]
    assert ores.tiers[TIER_T1].fixed_per_year == pytest.approx(31.91)
    assert ores.tiers[TIER_T1].proportional == pytest.approx(0.0429)
    assert ores.tiers[TIER_T2].fixed_per_year == pytest.approx(140.93)
    assert ores.tiers[TIER_T2].proportional == pytest.approx(0.0221)
    assert ores.metering_per_year == 0.0
    assert ores.transport == pytest.approx(0.00165)
    # "TECTEO RESA 34,59 4,64 122,05 2,53 -"
    resa = snap.dsos[DSO_RESA]
    assert resa.tiers[TIER_T1].fixed_per_year == pytest.approx(34.59)
    assert resa.tiers[TIER_T1].proportional == pytest.approx(0.0464)
    assert resa.tiers[TIER_T2].fixed_per_year == pytest.approx(122.05)
    assert resa.tiers[TIER_T2].proportional == pytest.approx(0.0253)


def test_wallonia_levies() -> None:
    snap = _parse("eneco_aardgas_flex", REGION_WALLONIA, _FLEX_2609)
    # "Aansluitingsvergoeding < 1 GWh 0,0075 €cent/kWh", VAT exempt.
    assert snap.taxes.connection_fee == pytest.approx(0.000075)
    # "Verbruik tussen 0 en 12.000 kWh 1,0929 0,0000" and "Verbruik >
    # 12.000 kWh 1,1830 0,0000".
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.010929)),
        (None, pytest.approx(0.01183)),
    )
    assert snap.taxes.energy_contribution == 0.0
    assert snap.taxes.osp_by_caliber is None


def test_pre_august_levies_are_read_as_printed() -> None:
    """The April 2026 card prints the excise and energy contribution of its
    time; the law override corrects a delivery month later, not the parser."""
    taxes = _parse("eneco_aardgas_flex", REGION_WALLONIA, _FLEX_2604).taxes
    # "Verbruik tussen 0 en 12.000 kWh 0,8724 0,1058", "> 12.000 kWh 0,9864
    # 0,1058".
    assert taxes.excise_bands == (
        (12000.0, pytest.approx(0.008724)),
        (None, pytest.approx(0.009864)),
    )
    assert taxes.energy_contribution == pytest.approx(0.001058)


def test_card_without_the_walloon_connection_fee_is_read() -> None:
    """The law's fee is billed whatever a card prints."""
    text = _card(_FLEX_2609).replace("Aansluitingsvergoeding", "Aansluiting")
    for region in (REGION_WALLONIA, REGION_FLANDERS):
        snap = eneco.parse_snapshot("eneco_aardgas_flex", region, text, "")
        assert snap.taxes.connection_fee == 0.0


def test_card_without_the_transport_note_fails_loud() -> None:
    text = _card(_FLEX_2609).replace("raamt Fluxys", "raamt")
    with pytest.raises(ExtractorError, match="transport"):
        eneco.parse_snapshot("eneco_aardgas_flex", REGION_FLANDERS, text, "")


def test_card_that_lost_its_formula_fails_loud() -> None:
    text = _card(_FLEX_2609).replace("TTFDAW-RLP-M +", "TTF +")
    with pytest.raises(ExtractorError, match="formula"):
        eneco.parse_snapshot("eneco_aardgas_flex", REGION_FLANDERS, text, "")


_FLEX_FORMULA_ROW = "(0,1 X TTFDAW-RLP-M + 1,074) X 1,06 Tariefformule\n"
_NETWORK_TITLE = "(doorgestort aan jouw netbeheerder)\nNetbeheerder\n"


def _flex_energy(text: str) -> IndexedRates:
    energy = eneco.parse_snapshot("eneco_aardgas_flex", REGION_FLANDERS, text, "").energy
    assert isinstance(energy, IndexedRates)
    return energy


@pytest.mark.parametrize(
    ("restate", "error"),
    [
        pytest.param(
            lambda text: text.replace(
                _FLEX_FORMULA_ROW, "VERBRUIK \n(€/MWh)\n" + _FLEX_FORMULA_ROW
            ),
            "states its formula in €/MWh",
            id="under a heading of its own in another unit",
        ),
        pytest.param(
            lambda text: text.replace(_FLEX_FORMULA_ROW, "").replace(
                _NETWORK_TITLE, _NETWORK_TITLE + _FLEX_FORMULA_ROW
            ),
            "states its formula in no unit",
            id="out of the price table",
        ),
    ],
)
def test_a_formula_away_from_its_heading_is_refused(
    restate: Callable[[str], str], error: str
) -> None:
    """The formula is the last row under "VERBRUIK (€cent/kWh)". A card
    restating that heading loses its Maandprijs and is refused already; a
    formula stated under another unit, or out of the price table, would
    still have been read on the €cent scale."""
    text = _card(_FLEX_2609)
    assert text.count(_FLEX_FORMULA_ROW) == 1
    assert text.count(_NETWORK_TITLE) == 1
    energy = _flex_energy(text)
    assert energy.factor == pytest.approx(0.001 * 1.06)
    assert energy.base == pytest.approx(0.01074 * 1.06)
    with pytest.raises(ExtractorError, match=re.escape(error)):
        _flex_energy(restate(text))


def test_a_price_table_with_one_more_row_still_reads() -> None:
    """The heading is looked for far enough ahead of the formula that the
    table can take another row or two above it."""
    text = _card(_FLEX_2609)
    assert text.count("7,67 Maandprijs\n") == 1
    longer = text.replace(
        "7,67 Maandprijs\n", "7,67 Maandprijs\n7,59 Maandprijs bij domiciliëring\n"
    )
    energy = _flex_energy(longer)
    assert energy.factor == pytest.approx(0.001 * 1.06)
    assert energy.price == pytest.approx(0.0767)


_FACTOR_TEN_TIMES = ("(0,1 X TTFDAW-RLP-M", "(1 X TTFDAW-RLP-M")
_INDEX_IN_CENTS = ("(08/2026: €61,6374/MWh)", "(08/2026: 6,16374 c€/kWh)")


@pytest.mark.parametrize(
    ("restatements", "error"),
    [
        pytest.param([_FACTOR_TEN_TIMES], "the card prints 7.67", id="factor"),
        pytest.param([("+ 1,074)", "+ 10,74)")], "the card prints 7.67", id="base"),
        pytest.param(
            [_FACTOR_TEN_TIMES, ("+ 1,074)", "+ 10,74)")],
            "the card prints 7.67",
            id="whole formula",
        ),
        pytest.param(
            [_FACTOR_TEN_TIMES, _INDEX_IN_CENTS],
            "names no TTFDAW-RLP-M value in €/MWh",
            id="index in c€/kWh",
        ),
    ],
)
def test_a_formula_or_index_restated_misses_its_maandprijs(
    restatements: list[tuple[str, str]], error: str
) -> None:
    """The card states the index's unit only in the small print naming the
    value its Maandprijs is worked out at, 61,6374 €/MWh, which the formula
    has to give 7,67 back at. One restating the index alone in c€/kWh, its
    factor ten times larger, would still read under the €cent heading and
    bill about nine times too much."""
    text = _card(_FLEX_2609)
    assert _flex_energy(text).at(61.6374) == pytest.approx(0.0767, abs=5e-5)
    for printed, restated in restatements:
        assert text.count(printed) == 1
        text = text.replace(printed, restated)
    with pytest.raises(ExtractorError, match=re.escape(error)):
        _flex_energy(text)


@pytest.mark.parametrize(("printed", "kept"), [("7,64", True), ("7,63", False)])
def test_the_maandprijs_is_held_within_half_a_percent(printed: str, kept: bool) -> None:
    """The formula gives 7,672 at 61,6374: a Maandprijs of 7,64 is within
    0,5% of it, 7,63 is not. Every archived card is within 0,13%."""
    text = _card(_FLEX_2609)
    assert text.count("7,67 Maandprijs") == 1
    text = text.replace("7,67 Maandprijs", f"{printed} Maandprijs")
    if kept:
        assert _flex_energy(text).price == pytest.approx(to_float(printed) / 100)
    else:
        with pytest.raises(
            ExtractorError, match=re.escape(f"the card prints {printed.replace(',', '.')}")
        ):
            _flex_energy(text)


def test_pre_2025_card_reads_for_wallonia_only() -> None:
    """The December 2024 card still lists Gaselwest, Iveka and the other
    Fluvius DSOs that merged away, so no Flemish household's network can be
    priced on it, but a Flemish contract signed on it is priced on its energy
    leg. Its Walloon rows and its ">" bulleted energy block read."""
    flemish = _parse("eneco_aardgas_flex", REGION_FLANDERS, _FLEX_2412)
    assert flemish.dsos == {}
    assert flemish.energy == _parse("eneco_aardgas_flex", REGION_WALLONIA, _FLEX_2412).energy
    snap = _parse("eneco_aardgas_flex", REGION_WALLONIA, _FLEX_2412)
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    # "5,84 > Maandprijs", "(0,1 X TTFDAW-RLP-M + 1,098) X 1,06", footnoted
    # "11/2024: €44,1632/MWh", which prices 5,8452: the card rounds it down.
    assert energy.price == pytest.approx(0.0584)
    assert energy.base == pytest.approx(0.01098 * 1.06)
    assert energy.at(44.1632) == pytest.approx(0.0584, abs=6e-5)
    # "ORES (Brabant Wallon) 25,74 3,80 104,68 1,86 -" and "TECTEO - RESA
    # 33,37 3,71 117,77 2,02 -", with 2024's "0,162 €cent/kWh" transport.
    ores = snap.dsos[DSO_ORES]
    assert ores.tiers[TIER_T1].fixed_per_year == pytest.approx(25.74)
    assert ores.tiers[TIER_T2].proportional == pytest.approx(0.0186)
    assert ores.transport == pytest.approx(0.00162)
    assert snap.dsos[DSO_RESA].tiers[TIER_T2].fixed_per_year == pytest.approx(117.77)
    assert snap.publication_label == "2024-12"


@pytest.mark.parametrize(
    ("name", "printed", "fee", "base", "value"),
    [
        # "52,56", "22,74 > Geschatte jaarprijs", "21,84 > Kwartaalprijs",
        # "(0,1 X TTFDAW-RLP + 1,07) X 1,06", "3de kwartaal 2022: €195,2918/MWh".
        (_FLEX_2210, 21.84, 52.56, 1.07, 195.2918),
        # The Kwartaalprijs above the estimate, "2de kwartaal 2022: €96,3300/MWh".
        (_FLEX_2209, 11.22, 52.56, 0.955, 96.33),
        # No estimate.
        (_FLEX_2207, 11.10, 52.56, 0.835, 96.33),
    ],
)
@pytest.mark.parametrize("region", [REGION_FLANDERS, REGION_WALLONIA])
def test_a_flex_card_before_april_2023_reads_its_quarterly_leg(
    region: str, name: str, printed: float, fee: float, base: float, value: float
) -> None:
    """Before April 2023 Flex indexed per quarter on TTFDAW-RLP and printed a
    Kwartaalprijs. Only its energy leg is read: the network and levy tables
    are of a layout no later card uses."""
    snap = _parse("eneco_aardgas_flex", region, name)
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "TTFDAW-RLP"
    assert energy.period == "quarter"
    assert not energy.settled
    assert energy.price == pytest.approx(printed / 100)
    assert energy.yearly_fixed_fee == pytest.approx(fee)
    assert energy.factor == pytest.approx(0.001 * 1.06)
    assert energy.base == pytest.approx(base / 100 * 1.06)
    assert energy.at(value) == pytest.approx(printed / 100, abs=5e-5)
    assert snap.dsos == {}
    assert snap.taxes.excise_bands == ()
    assert snap.taxes.card_vat_rate == pytest.approx(0.06)
    # "BC_032_012210_...": issue 01, then the card's year and month.
    assert snap.publication_label == f"20{name[9:11]}-{name[11:13]}"


@pytest.mark.parametrize(
    ("restate", "error"),
    [
        pytest.param(
            lambda text: text.replace("TTFDAW-RLP +", "TTFDAW-S41 +"),
            "TTFDAW-RLP formula not found",
            id="TTFDAW-S41, as before 2022",
        ),
        pytest.param(
            lambda text: text.replace("TTFDAW-RLP +", "TTFDAW-RLP-M +"),
            "TTFDAW-RLP formula not found",
            id="the monthly index",
        ),
        pytest.param(
            lambda text: text.replace("21,84 > Kwartaalprijs", "2,18 > Kwartaalprijs"),
            "where the card prints 2.18",
            id="a price the formula does not give",
        ),
    ],
)
def test_a_quarterly_card_off_its_index_is_refused(
    restate: Callable[[str], str], error: str
) -> None:
    with pytest.raises(ExtractorError, match=re.escape(error)):
        eneco.parse_snapshot("eneco_aardgas_flex", REGION_WALLONIA, restate(_card(_FLEX_2210)), "")


def test_a_flex_card_at_21_percent_vat_is_refused() -> None:
    """January to March 2022 priced at 21% VAT, "(0,1 X TTFDAW-RLP + 0,794)
    X 1,21": no month since is billed at that rate."""
    with pytest.raises(ExtractorError, match=re.escape("carries X 1,21")):
        _parse("eneco_aardgas_flex", REGION_WALLONIA, _FLEX_2203)


def test_brussels_is_refused() -> None:
    with pytest.raises(ExtractorError, match="not sold"):
        _parse("eneco_aardgas_flex", REGION_BRUSSELS, _FLEX_2609)


def test_unknown_contract_is_refused() -> None:
    with pytest.raises(ExtractorError):
        _parse("eneco_power_flex", REGION_FLANDERS, _FLEX_2609)


def test_contracts_are_sold_in_flanders_and_wallonia() -> None:
    by_id = {c.id: c for c in eneco.EXTRACTOR.contracts}
    assert {c: by_id[c].kind for c in by_id} == {
        "eneco_aardgas_vast": "fixed",
        "eneco_aardgas_fix_one": "fixed",
        "eneco_aardgas_flex": "indexed",
        "eneco_aardgas_flex_one": "indexed",
    }
    assert all(c.regions == {REGION_FLANDERS, REGION_WALLONIA} for c in by_id.values())


def test_listing_links_each_product_once() -> None:
    listing = fixture_page("eneco", "listing_nl.html")
    assert eneco.card_url(listing, "eneco_aardgas_flex", REGION_FLANDERS) == f"{_CDN}/{_FLEX_2609}"
    assert (
        eneco.card_url(listing, "eneco_aardgas_flex_one", REGION_FLANDERS)
        == f"{_CDN}/{_FLEX_ONE_2609}"
    )
    assert eneco.card_url(listing, "eneco_aardgas_vast", REGION_FLANDERS) == f"{_CDN}/{_FIX_2609}"
    with pytest.raises(ExtractorError, match="GAS_FLEX_ONE"):
        eneco.card_url(
            listing.replace("GAS_FLEX_ONE", "GAS_X"), "eneco_aardgas_flex_one", REGION_FLANDERS
        )


def test_fix_never_takes_the_fix_one_card() -> None:
    # The October 2026 listing links both; the closing ".pdf" tells them apart.
    fix_one = f"{_CDN}/{_FIX_ONE_2610}"
    listing = f'<a href="{fix_one}">Fix One</a> <a href="{_CDN}/{_FIX_2609}">Vast</a>'
    assert eneco.card_url(listing, "eneco_aardgas_vast", REGION_FLANDERS) == f"{_CDN}/{_FIX_2609}"
    assert eneco.card_url(listing, "eneco_aardgas_fix_one", REGION_FLANDERS) == fix_one
    with pytest.raises(ExtractorError, match="GAS_FIX_ONE"):
        eneco.card_url(f'<a href="{_CDN}/{_FIX_2609}">', "eneco_aardgas_fix_one", REGION_FLANDERS)


@pytest.mark.parametrize(("region", "issue"), [(REGION_FLANDERS, "11"), (REGION_WALLONIA, "21")])
@pytest.mark.parametrize(
    ("contract", "token"),
    [
        ("eneco_aardgas_fix_one", "FIX_ONE"),
        ("eneco_aardgas_flex", "FLEX"),
        ("eneco_aardgas_flex_one", "FLEX_ONE"),
    ],
)
def test_the_january_2027_listing_links_a_card_per_region(
    contract: str, token: str, region: str, issue: str
) -> None:
    listing = fixture_page("eneco", "listing_nl_2027-01.html")
    url = f"{_CDN}/BC_032_{issue}2701_NL_ENECO_GAS_{token}.pdf"
    assert eneco.card_url(listing, contract, region) == url
    with pytest.raises(CardNotListedError, match=f"GAS_{token} card for {region}"):
        eneco.card_url(listing.replace(url, ""), contract, region)


def test_aardgas_vast_is_withdrawn() -> None:
    withdrawn = {c.id: c.withdrawn for c in eneco.EXTRACTOR.contracts if c.withdrawn is not None}
    assert withdrawn == {"eneco_aardgas_vast": date(2026, 10, 30)}


async def test_a_withdrawn_product_is_not_fetched_but_its_past_months_are() -> None:
    """Vast left the listing on 30 October 2026: its past issues are still
    built off the CDN's names, which the listing never gave."""
    listing = AsyncMock(return_value=fixture_page("eneco", "listing_nl.html"))
    fetched = AsyncMock(return_value=_card(_FIX_2609))
    with (
        freeze_time(datetime(2026, 11, 15, 12)),
        patch.object(eneco, "fetch_text", listing),
        patch.object(eneco, "fetch_pdf_text", fetched),
    ):
        with pytest.raises(ExtractorError, match="Eneco withdrew Eneco Aardgas Vast on 2026-10-30"):
            await eneco.fetch(AsyncMock(), "eneco_aardgas_vast", REGION_WALLONIA)
        snap = await eneco.fetch_for_month(
            AsyncMock(), "eneco_aardgas_vast", REGION_WALLONIA, date(2026, 9, 1)
        )
    listing.assert_not_called()
    assert snap is not None
    assert snap.publication_label == "2026-09"
    assert fetched.call_args.args[1] == f"{_CDN}/{_FIX_2609}"


async def test_fetch_reads_the_card_the_listing_links() -> None:
    with (
        patch.object(
            eneco, "fetch_text", AsyncMock(return_value=fixture_page("eneco", "listing_nl.html"))
        ),
        patch.object(
            eneco, "fetch_pdf_text", AsyncMock(return_value=_card(_FLEX_ONE_2609))
        ) as fetched,
    ):
        snap = await eneco.fetch(AsyncMock(), "eneco_aardgas_flex_one", REGION_WALLONIA)
    assert fetched.call_args.args[1] == f"{_CDN}/{_FLEX_ONE_2609}"
    assert snap.source_url == f"{_CDN}/{_FLEX_ONE_2609}"
    assert snap.contract == "eneco_aardgas_flex_one"


async def test_fetch_for_month_builds_the_issue_url() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(eneco, "fetch_pdf_text", AsyncMock(return_value=_card(_FLEX_2608))) as fetched,
    ):
        snap = await eneco.fetch_for_month(
            AsyncMock(), "eneco_aardgas_flex", REGION_FLANDERS, date(2026, 8, 1)
        )
    assert fetched.call_args.args[1] == f"{_CDN}/{_FLEX_2608}"
    assert snap is not None
    assert snap.valid_until == date(2026, 8, 31)
    assert snap.source_url == f"{_CDN}/{_FLEX_2608}"


@pytest.mark.parametrize(
    ("month", "region", "issue"),
    [
        (date(2026, 12, 1), REGION_WALLONIA, "012612"),
        (date(2027, 1, 1), REGION_FLANDERS, "112701"),
        (date(2027, 1, 1), REGION_WALLONIA, "212701"),
    ],
)
async def test_fetch_for_month_asks_for_the_region_s_card_from_january_2027(
    month: date, region: str, issue: str
) -> None:
    fetched = AsyncMock(side_effect=ExtractorError("HTTP 404 fetching it"))
    with freeze_time("2027-02-10"), patch.object(eneco, "fetch_pdf_text", fetched):
        assert await eneco.fetch_for_month(AsyncMock(), "eneco_aardgas_flex", region, month) is None
    assert fetched.call_args.args[1] == f"{_CDN}/BC_032_{issue}_NL_ENECO_GAS_FLEX.pdf"


async def test_fetch_for_month_reads_a_card_before_april_2023() -> None:
    """October 2022's Flex card, on which Eneco still bills the contracts
    signed on it."""
    with (
        freeze_time(datetime(2026, 11, 24, 12)),
        patch.object(eneco, "fetch_pdf_text", AsyncMock(return_value=_card(_FLEX_2210))) as fetched,
    ):
        snap = await eneco.fetch_for_month(
            AsyncMock(), "eneco_aardgas_flex", REGION_WALLONIA, date(2022, 10, 1)
        )
    assert fetched.call_args.args[1] == f"{_CDN}/{_FLEX_2210}"
    assert snap is not None
    assert snap.valid_until == date(2022, 10, 31)
    assert isinstance(snap.energy, IndexedRates)
    assert snap.energy.index == "TTFDAW-RLP"


async def test_fetch_for_month_takes_the_month_in_brussels_time() -> None:
    """Half past midnight on 1 September in Brussels is still 31 August in
    UTC. September is this month, not one ahead, so its card is asked for."""
    with (
        freeze_time(datetime(2026, 8, 31, 22, 30)),
        patch.object(eneco, "fetch_pdf_text", AsyncMock(return_value=_card(_FLEX_2609))) as fetched,
    ):
        snap = await eneco.fetch_for_month(
            AsyncMock(), "eneco_aardgas_flex", REGION_WALLONIA, date(2026, 9, 1)
        )
    assert snap is not None
    assert fetched.call_args.args[1] == f"{_CDN}/{_FLEX_2609}"


async def test_fetch_for_month_refuses_a_card_for_another_month() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(eneco, "fetch_pdf_text", AsyncMock(return_value=_card(_FLEX_2609))),
    ):
        assert (
            await eneco.fetch_for_month(
                AsyncMock(), "eneco_aardgas_flex", REGION_FLANDERS, date(2026, 8, 1)
            )
            is None
        )


async def test_fetch_for_month_raises_on_a_transient_failure() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(
            eneco, "fetch_pdf_text", AsyncMock(side_effect=ExtractorError("HTTP 503 fetching x"))
        ),
        pytest.raises(ExtractorError),
    ):
        await eneco.fetch_for_month(
            AsyncMock(), "eneco_aardgas_flex", REGION_FLANDERS, date(2026, 8, 1)
        )


async def test_fetch_for_month_before_a_product_existed_is_no_card() -> None:
    """Flex One was first issued in September 2026: August answers 404."""
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(
            eneco, "fetch_pdf_text", AsyncMock(side_effect=ExtractorError("HTTP 404 fetching x"))
        ) as fetched,
    ):
        assert (
            await eneco.fetch_for_month(
                AsyncMock(), "eneco_aardgas_flex_one", REGION_FLANDERS, date(2026, 8, 1)
            )
            is None
        )
    assert fetched.call_args.args[1] == f"{_CDN}/BC_032_012608_NL_ENECO_GAS_FLEX_ONE.pdf"


async def test_fetch_for_month_does_not_ask_for_the_future_or_brussels() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(eneco, "fetch_pdf_text", AsyncMock()) as fetched,
    ):
        assert (
            await eneco.fetch_for_month(
                AsyncMock(), "eneco_aardgas_flex", REGION_FLANDERS, date(2026, 10, 1)
            )
            is None
        )
        assert (
            await eneco.fetch_for_month(
                AsyncMock(), "eneco_aardgas_flex", REGION_BRUSSELS, date(2026, 8, 1)
            )
            is None
        )
    fetched.assert_not_awaited()


def test_index_pdf_places_each_figure_under_its_heading() -> None:
    """Rows with empty cells print fewer figures than there are columns:
    "Juli 2026 52,99 45,11 45,75" is TTFDAW-RLP-M, TTF103 and TTF303."""
    lines = _index_text().splitlines()
    assert lines[0] == "TTF-DAHW TTFDAW-RLP TTFDAW-RLP-M ZTP-S41 ZTP-S31 TTF103 TTF303"
    assert "Juli 2026 - - 52,99 - - 45,11 45,75" in lines
    assert "Januari 2023 54,06 55,18 - 54,31 54,31 119,23 135,49" in lines
    table = _index_table()
    monthly = table["TTFDAW-RLP-M"]
    assert monthly["2026-08"] == pytest.approx(61.64)
    assert monthly["2026-07"] == pytest.approx(52.99)
    assert monthly["2023-03"] == pytest.approx(44.79)
    # Not yet published: September 2026, and the months before the index.
    assert "2026-09" not in monthly
    assert "2023-02" not in monthly
    assert table["TTF103"]["2026-09"] == pytest.approx(45.11)
    assert table["TTF303"]["2026-09"] == pytest.approx(45.75)
    assert table["ZTP-S41"]["2026-06"] == pytest.approx(45.63)
    assert "2026-07" not in table["TTF-DAHW"]


def test_published_index_reproduces_the_cards() -> None:
    """The indexation PDF rounds to two decimals what the card footnotes to
    four (61,64 for 61,6374), and prices the month the same to the cent."""
    monthly = _index_table()["TTFDAW-RLP-M"]
    for name, month, price in ((_FLEX_2609, "2026-08", 0.0767), (_FLEX_2608, "2026-07", 0.0676)):
        energy = _parse("eneco_aardgas_flex", REGION_FLANDERS, name).energy
        assert isinstance(energy, IndexedRates)
        assert energy.at(monthly[month]) == pytest.approx(price, abs=5e-5)


def test_index_text_without_the_monthly_column_fails_loud() -> None:
    with pytest.raises(ExtractorError):
        eneco.parse_index_text(_index_text().replace("TTFDAW-RLP-M", "TTFDAW-RLP-Q"))


async def test_fetch_index_reads_the_indexation_pdf() -> None:
    with patch.object(
        eneco, "fetch_pdf_rendered", AsyncMock(return_value=_index_text())
    ) as fetched:
        table = await eneco.fetch_index(AsyncMock())
    assert [call.args[1] for call in fetched.call_args_list] == [
        "https://cdn.eneco.be/downloads/nl/b2c/acq/indexatieparameters-aardgas.pdf",
        "https://cdn.eneco.be/downloads/nl/b2c/acq/indexatieparameters-aardgas-oud.pdf",
    ]
    assert fetched.call_args.kwargs["render"] is eneco.index_table_text
    assert table["TTFDAW-RLP-M"]["2026-08"] == pytest.approx(61.64)


async def test_fetch_index_reads_the_months_the_current_pdf_dropped() -> None:
    """The current PDF of November 2026 starts in January 2024; the older
    one goes on giving 2023, a month both print being the current one's."""
    table = await _fetched_index()
    assert table["TTFDAW-RLP"]["2023-01"] == pytest.approx(55.18)
    assert table["TTFDAW-RLP"]["2023-12"] == pytest.approx(39.78)
    assert table["TTFDAW-RLP-M"]["2023-03"] == pytest.approx(44.79)
    assert table["TTFDAW-RLP-M"]["2026-10"] == pytest.approx(88.29)
    assert "2026-10" not in table["TTFDAW-RLP"]
    altered = await _fetched_index(
        lambda text: text.replace("Februari 2024 27,47 27,60", "Februari 2024 27,47 99,99")
    )
    assert altered["TTFDAW-RLP"]["2024-02"] == pytest.approx(27.60)


async def test_the_older_pdf_failing_leaves_the_current_one_s_months() -> None:
    """The older PDF only gives months before any priced today: one that
    answers 404 or no longer reads costs those, not the current values."""

    def missing(_text: str) -> str:
        raise ExtractorError("HTTP 404 fetching it")

    for old in (missing, lambda _text: "nothing like a table"):
        table = await _fetched_index(old)
        assert table["TTFDAW-RLP-M"]["2026-10"] == pytest.approx(88.29)
        assert "2023-03" not in table["TTFDAW-RLP-M"]
        assert table["TTFDAW-RLP"]["2025-10"] == pytest.approx(29.82)


async def test_q4_2025_is_the_value_eneco_bills() -> None:
    """The PDFs of November 2026 print 65,26 for Q4 2025; the bill, 29,82."""
    for month in ("2025-10", "2025-11", "2025-12"):
        assert (await _fetched_index())["TTFDAW-RLP"][month] == pytest.approx(29.82)
    # The rest of the column, and the monthly one, are as printed.
    assert (await _fetched_index())["TTFDAW-RLP"]["2025-09"] == pytest.approx(32.37)
    assert (await _fetched_index())["TTFDAW-RLP-M"]["2025-10"] == pytest.approx(31.95)


# Eneco's yearly bills to a Walloon household on Flex signed on the October
# 2022 card, the energy excluding VAT in c€/kWh and the TTFDAW-RLP they
# print beside it: "0,100 x TTFDAHW-RLP + 1,070".
_BILLED_2210 = [
    ("2024-02", 3.82996),  # 01/01/24-31/03/24, 27,60
    ("2025-02", 5.81542),  # 06/01-31/03/25, 47,45
    ("2025-05", 4.59959),  # 01/04-30/06/25, 35,29
    ("2025-08", 4.30706),  # 01/07-30/09/25, 32,37
    ("2025-11", 4.05168),  # 01/10-16/12/25, 29,82, pinned (_BILLED_INDEX)
]


async def _billed_on_2210(month: str) -> tuple[float, str]:
    """The energy price of ``month`` excluding VAT in c€/kWh and the month
    of the index it is priced at, for a Walloon contract signed on the
    October 2022 card. The card of the month only sets the network and the
    levies; December 2024's stands in for each."""
    signed = _parse("eneco_aardgas_flex", REGION_WALLONIA, _FLEX_2210)
    bill = bill_month(
        month=month,
        card=_parse("eneco_aardgas_flex", REGION_WALLONIA, _FLEX_2412),
        energy_for=lambda card, vat: contract_leg(card.energy, signed.energy, {}, vat),
        table=await _fetched_index(),
        dso=DSO_ORES,
        annual_kwh=17_000.0,
        caliber=CALIBER_Q10,
        kwh=1000.0,
        days=30,
        days_in_year=365,
    )
    assert bill.index is not None
    return bill.breakdown.energy / 1.06 * 100, bill.index.month


@pytest.mark.parametrize(("month", "billed"), _BILLED_2210)
async def test_a_contract_on_the_october_2022_card_is_billed_its_quarter(
    month: str, billed: float
) -> None:
    """Eneco bills it on that card's formula, at the quarter's TTFDAW-RLP, not
    on each month's card. A bill prints five decimals off a value the PDF
    prints to two, and a hundredth of a EUR/MWh of it is 0,001 c€/kWh. Q4
    2025 is the value the bill prints, every edition read from September
    2026 on printing a later quarter's in its cells (docs/providers/eneco.md)."""
    price, index_month = await _billed_on_2210(month)
    assert index_month == month
    assert price == pytest.approx(billed, abs=1e-3)


async def test_a_quarter_not_over_is_billed_at_its_months_means() -> None:
    """TTFDAW-RLP prints a quarter's value once it is over. Until then the
    months of that quarter take TTFDAW-RLP-M's, the same mean by the month,
    and stay provisional; every quarter printed keeps its own."""
    table = await _fetched_index()
    newest = max(table["TTFDAW-RLP"])
    lent = {m: v for m, v in table["TTFDAW-RLP-M"].items() if m > newest}
    assert lent
    assert table[stand_in_name("TTFDAW-RLP")] == lent
    month = min(lent)
    assert index_for(table, "TTFDAW-RLP", month) == IndexValue(lent[month], month, stand_in=True)
    assert index_for(table, "TTFDAW-RLP", newest) == IndexValue(table["TTFDAW-RLP"][newest], newest)


def test_the_october_2022_card_s_fee_is_billed() -> None:
    """52,56 a year, which the bills print as 49,58710 excluding VAT."""
    signed = _parse("eneco_aardgas_flex", REGION_WALLONIA, _FLEX_2210).energy
    own = _parse("eneco_aardgas_flex", REGION_WALLONIA, _FLEX_2412).energy
    leg = contract_leg(own, signed, {}, 0.06)
    assert leg.yearly_fixed_fee == pytest.approx(52.56)
    assert leg.yearly_fixed_fee / 1.06 == pytest.approx(49.58710, abs=5e-3)


@pytest.mark.parametrize("month", ["2026-11", "2026-12"])
@pytest.mark.parametrize("newest", ["2026-09", "2026-06"], ids=["quarter before", "older"])
async def test_a_contract_on_the_october_2022_card_is_compared_as_it_is_billed(
    month: str, newest: str
) -> None:
    """The comparison quotes the contract on November 2026's card at what
    its running costs bill: Q3 2026's TTFDAW-RLP, the quarter before the one
    quoted, or the newest quarter published where that is older, never the
    21,84 c€/kWh the signing card printed in 2022. TTFDAW-RLP-M, the card's
    own index, says nothing of it."""
    signed = _parse("eneco_aardgas_flex", REGION_WALLONIA, _FLEX_2210).energy
    card = _parse("eneco_aardgas_flex", REGION_WALLONIA, _FLEX_2611)
    fetched = await _fetched_index()
    quarterly = {key: value for key, value in fetched["TTFDAW-RLP"].items() if key <= newest}
    table = {"TTFDAW-RLP": quarterly, "TTFDAW-RLP-M": fetched["TTFDAW-RLP-M"]}
    household = Household(dso=DSO_ORES, caliber=CALIBER_Q10, annual_kwh=17_000.0)
    running = bill_month(
        month=month,
        card=card,
        energy_for=lambda c, vat: contract_leg(c.energy, signed, {}, vat),
        table=table,
        dso=DSO_ORES,
        annual_kwh=17_000.0,
        caliber=CALIBER_Q10,
        kwh=17_000.0,
        days=365,
        days_in_year=365,
    )
    assert running.index is not None and running.index.month == newest
    extractor = replace(eneco.EXTRACTOR, fetch_index=AsyncMock(return_value=table))

    async def quoted(leg: EnergyRates) -> float | None:
        quote = await quote_contract(
            AsyncMock(),
            extractor,
            "eneco_aardgas_flex",
            REGION_WALLONIA,
            household,
            month,
            IndexCache(),
            use_archive=False,
            card=replace(card, energy=leg),
        )
        assert quote.provisional
        return quote.annual_cost

    leg = contract_leg(card.energy, signed, {}, 0.06)
    assert isinstance(leg, IndexedRates) and leg.period == "quarter"
    assert await quoted(quoted_leg(card.energy, leg, table, month)) == pytest.approx(running.total)
    # The quarter before is quoted as published, whatever price the leg
    # carries.
    if newest == "2026-09":
        assert await quoted(leg) == pytest.approx(running.total)


def test_the_listing_names_the_gas_products_sold() -> None:
    """The listing of 30 September 2026 still linked Vast and not yet Fix
    One; the one of 5 November links the three products sold. A token no
    contract has is named after it."""
    assert eneco.parse_catalog(fixture_page("eneco", "listing_nl.html")) == {
        "eneco_aardgas_vast",
        "eneco_aardgas_flex",
        "eneco_aardgas_flex_one",
    }
    november = fixture_page("eneco", "listing_nl_2026-11.html")
    assert eneco.parse_catalog(november) == {
        "eneco_aardgas_fix_one",
        "eneco_aardgas_flex",
        "eneco_aardgas_flex_one",
    }
    renamed = november.replace("ENECO_GAS_FLEX_ONE", "ENECO_GAS_GREEN")
    assert eneco.parse_catalog(renamed) == {
        "eneco_aardgas_fix_one",
        "eneco_aardgas_flex",
        "eneco_aardgas_green",
    }


def test_card_names_that_never_close_are_read_past_in_time() -> None:
    """A token of any length took in the names after it and was read back
    from each: 144 kB of them in front of the listing took 34 s. The
    listing still names what it does alone, a token of the longest length
    read included."""
    page = fixture_page("eneco", "listing_nl_2026-11.html")
    started = time.monotonic()
    found = eneco.parse_catalog("BC___NL_ENECO_GAS_" * 8000 + page)
    assert time.monotonic() - started < 1.0
    assert found == eneco.parse_catalog(page)
    longest = "X" * 32
    assert eneco.parse_catalog(f"BC_032_012611_NL_ENECO_GAS_{longest}.pdf") == {
        f"eneco_aardgas_{longest.lower()}"
    }
    assert eneco.parse_catalog(f"BC_032_012611_NL_ENECO_GAS_{longest}X.pdf") == set()


async def test_discover_reads_the_listing() -> None:
    assert eneco.EXTRACTOR.discover is eneco.discover
    page = fixture_page("eneco", "listing_nl_2026-11.html")
    with patch.object(eneco, "fetch_text", AsyncMock(return_value=page)) as fetched:
        found = await eneco.discover(AsyncMock())
    assert fetched.call_args.args[1] == "https://eneco.be/nl/elektriciteit-gas/tariefkaarten/"
    assert "eneco_aardgas_fix_one" in found


def test_a_table_of_the_new_index_alone_is_filed_under_it() -> None:
    """Under the heading of the table above it, its figures would be read as
    the weighted index."""
    table = eneco.parse_index_text(
        "TTFDAW-RLP TTFDAW-RLP-M\nDecember 2026 88,45 72,30\n"
        "TTFDAH-AVG-M\nDecember 2026 72,75\nJanuari 2027 70,10"
    )
    assert table == {
        "TTFDAW-RLP": {"2026-12": 88.45},
        "TTFDAW-RLP-M": {"2026-12": 72.30},
        "TTFDAH-AVG-M": {"2026-12": 72.75, "2027-01": 70.10},
    }
    word = {"text": "72,75", "x0": 200.0, "x1": 220.0}
    assert eneco._place([word], [80.0], "December 2026") == ["72,75"]
    with pytest.raises(ExtractorError, match="fits no column"):
        eneco._place([word, word], [80.0], "December 2026")
