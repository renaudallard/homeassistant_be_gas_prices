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

"""OCTA+ gas card extractor, against the October 2026 cards of the range
sold from that month, Smart Variable's September card and the January 2027
cards of the range and layout after it."""

from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import quote_plus

import pytest
from freezegun import freeze_time

from custom_components.be_gas_prices.bill import IndexValue, index_for
from custom_components.be_gas_prices.compare import IndexCache, candidates, quote_contract
from custom_components.be_gas_prices.const import (
    DSO_FLUVIUS_KEMPEN,
    DSO_FLUVIUS_WEST,
    DSO_ORES,
    DSO_RESA,
    FLUVIUS_KEYS,
    REGION_BRUSSELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
    TIER_T1,
    TIER_T2,
)
from custom_components.be_gas_prices.month_cards import current_card
from custom_components.be_gas_prices.providers import octaplus
from custom_components.be_gas_prices.providers._pdf import render_through
from custom_components.be_gas_prices.providers._rates import FixedRates, IndexedRates
from custom_components.be_gas_prices.providers.base import ExtractorError, SupplierSnapshot
from custom_components.be_gas_prices.running_costs import Household
from tests import FIXTURES, approx, fixture_page, fixture_text

_LISTING = "https://srv.octaplus.be/websiterest/getTarifArchive"
_SHEET = "https://srv.octaplus.be/websiterest/getTariffSheet"
BOOSTFLEX_WL = "G_OCTA_BOOSTFLEX_RE_WL_FR.pdf"
ECOBOOSTFLEX_VL = "G_OCTA_ECOBOOSTFLEX_RE_VL_FR.pdf"
# November's, whose formula is stated in c€/kWh.
ECOBOOSTFLEX_VL_NOVEMBER = "G_OCTA_ECOBOOSTFLEX_RE_VL_FR_2026-11.pdf"
BASICONLINE_VL = "G_OCTA_BASICONLINE_RE_VL_FR.pdf"
BOOSTFIX_WL = "G_OCTA_BOOSTFIX_RE_WL_FR.pdf"
# November's, whose heading reads "BOOST FIX - GAZ" where October's has
# "GAZ BOOST FIX".
BOOSTFIX_WL_NOVEMBER = "G_OCTA_BOOSTFIX_RE_WL_FR_2026-11.pdf"
ECOBOOSTFIX_VL = "G_OCTA_ECOBOOSTFIX_RE_VL_FR.pdf"
# Smart Variable's card for October, put up on 30 September, and September's.
SMARTVARIABLE_WL = "G_OCTA_SMARTVARIABLE_RE_WL_FR.pdf"
SMARTVARIABLE_VL_SEPTEMBER = "G_OCTA_SMARTVARIABLE_RE_VL_FR.pdf"


# January 2027's: "BOOST FLEX" over "GAZ", no month in a banner, and an index
# of another name.
BOOSTFLEX_WL_JANUARY = "2027-01 G OCTA+BOOSTFLEX RE WL FR.pdf"
BOOSTFLEXPLUS_VL_JANUARY = "2027-01 G OCTA+BOOSTFLEXPLUS RE VL FR.pdf"
BASICONLINE_VL_JANUARY = "2027-01 G OCTA+BASICONLINE RE VL FR.pdf"
SMARTVARIABLE_VL_JANUARY = "2027-01 G OCTA+SMARTVARIABLE RE VL FR.pdf"
BOOSTFIXPLUS_WL_JANUARY = "2027-01 G OCTA+BOOSTFIXPLUS RE WL FR.pdf"


def _card(name: str) -> str:
    return fixture_text("octaplus", name, "layout")


def _v_test(month: str) -> float:
    """The forward value the variable cards price their estimate on: the last
    column ("ZTP Consommation moyenne ponderee") of paramètres_forward_fr.pdf."""
    text = fixture_text("octaplus", "paramètres_forward_fr.pdf", "layout")
    match = re.search(rf"^{re.escape(month)} .* (\d+,\d+)$", text, re.MULTILINE)
    assert match is not None
    return float(match.group(1).replace(",", "."))


def test_boost_flex_is_indexed_on_ztp_rlp_m() -> None:
    snap = octaplus.parse_snapshot("octaplus_boostflex", REGION_WALLONIA, _card(BOOSTFLEX_WL))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "ZTP RLP M"
    # Known only once the delivery month is over.
    assert not energy.settled
    assert energy.period == "month"
    # "ZTP RLP M * 1,020 + 3,200" in EUR/MWh excluding VAT, grossed up by 6%.
    assert energy.factor == pytest.approx(0.001020 * 1.06)
    assert energy.base == pytest.approx(0.003200 * 1.06)
    assert energy.formula == "ZTP RLP M * 1,020 + 3,200"
    # "Coût du gaz (c€/kWh) 7,82", the twelve-month estimate, and the fee.
    assert energy.price == pytest.approx(0.0782)
    assert energy.yearly_fixed_fee == pytest.approx(65.0)
    assert snap.publication_label == "2026-10"
    assert snap.valid_until == date(2026, 10, 31)
    assert snap.source_url == "https://files.octaplus.be/tariffs/" + BOOSTFLEX_WL
    # "TVAC" and no rate anywhere on the card.
    assert snap.taxes.card_vat_rate is None
    assert snap.taxes.vat_rate == 0.0


@pytest.mark.parametrize(
    ("contract", "region", "name", "factor", "base", "price", "fee"),
    [
        # "GAZ ECO BOOST FLEX", "ZTP RLP M * 1,010 + 16,910".
        ("octaplus_ecoboostflex", REGION_FLANDERS, ECOBOOSTFLEX_VL, 1.010, 16.910, 0.092, 150.0),
        # "GAZ BASIC ONLINE", "ZTP RLP M * 1,020 + 1,940".
        ("octaplus_basiconline", REGION_FLANDERS, BASICONLINE_VL, 1.020, 1.940, 0.0768, 40.0),
    ],
)
def test_the_other_indexed_products(
    contract: str, region: str, name: str, factor: float, base: float, price: float, fee: float
) -> None:
    energy = octaplus.parse_snapshot(contract, region, _card(name)).energy
    assert isinstance(energy, IndexedRates)
    assert energy.factor == pytest.approx(factor / 1000 * 1.06)
    assert energy.base == pytest.approx(base / 1000 * 1.06)
    assert energy.price == pytest.approx(price)
    assert energy.yearly_fixed_fee == pytest.approx(fee)


def test_smart_variable_formula_is_spelled_differently() -> None:
    """ "ZTP RLP M* 1,15+ 10 EUR/MWh", with no HTVA; the estimate below shows
    it is excluding VAT like the others."""
    snap = octaplus.parse_snapshot(
        "octaplus_smartvariable", REGION_FLANDERS, _card(SMARTVARIABLE_VL_SEPTEMBER)
    )
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.factor == pytest.approx(0.00115 * 1.06)
    assert energy.base == pytest.approx(0.010 * 1.06)
    assert energy.price == pytest.approx(0.0864)
    assert energy.yearly_fixed_fee == pytest.approx(160.0)


def test_printed_estimate_is_the_formula_at_the_v_test_value() -> None:
    """The card says its price is the formula at the current V-test value,
    published at octaplus.be/prixattendus: 62,209 EUR/MWh for 09/2026."""
    energy = octaplus.parse_snapshot(
        "octaplus_smartvariable", REGION_FLANDERS, _card(SMARTVARIABLE_VL_SEPTEMBER)
    ).energy
    assert isinstance(energy, IndexedRates)
    assert energy.at(_v_test("09/2026")) == pytest.approx(energy.price, abs=5e-5)


def test_the_november_2026_formula_is_read_in_cents() -> None:
    """From November the cards state the formula in c€/kWh, "en cEUR/kWh HTVA :
    ZTP RLP M * 1,010 + 1,6910" where October printed "1,010 + 16,910" in
    EUR/MWh, and say a parameter published in EUR/MWh, as the index is, is
    divided by 10 first. Read as EUR/MWh, the base came out ten times too
    small. The printed estimate, 11,34 c€/kWh, is the formula at the month's
    V-test value."""
    energy = octaplus.parse_snapshot(
        "octaplus_ecoboostflex", REGION_FLANDERS, _card(ECOBOOSTFLEX_VL_NOVEMBER)
    ).energy
    assert isinstance(energy, IndexedRates)
    assert energy.factor == pytest.approx(1.010 / 1000 * 1.06)
    assert energy.base == pytest.approx(1.6910 / 100 * 1.06)
    assert energy.price == pytest.approx(0.1134)
    assert energy.at(_v_test("11/2026")) == pytest.approx(energy.price, abs=5e-5)


@pytest.mark.parametrize("unit", ["cEUR/MWh", "EUR/kWh"])
def test_a_formula_in_a_unit_no_card_has_used_fails_loud(unit: str) -> None:
    text = _card(ECOBOOSTFLEX_VL_NOVEMBER).replace("en cEUR/kWh HTVA", f"en {unit} HTVA")
    with pytest.raises(ExtractorError, match="formula in"):
        octaplus.parse_snapshot("octaplus_ecoboostflex", REGION_FLANDERS, text)


@pytest.mark.parametrize(
    "worded", ["", "hors TVA", "(cEUR/kWh, HTVA)", "HTVA, en cEUR/kWh", "en EURcent/kWh HTVA"]
)
def test_a_formula_whose_unit_is_not_found_fails_loud(worded: str) -> None:
    """Read as EUR/MWh for want of a statement, a base in c€/kWh came out a
    tenth of itself: 9,73 c€/kWh where the card's own estimate is 11,34."""
    stated = "en cEUR/kWh HTVA"
    text = _card(ECOBOOSTFLEX_VL_NOVEMBER)
    assert text.count(stated) == 1
    with pytest.raises(ExtractorError, match="no unit stated"):
        octaplus.parse_snapshot(
            "octaplus_ecoboostflex", REGION_FLANDERS, text.replace(stated, worded)
        )


@pytest.mark.parametrize(
    ("contract", "region", "name", "price", "fee"),
    [
        ("octaplus_boostfix", REGION_WALLONIA, BOOSTFIX_WL, 0.0881, 110.0),
        ("octaplus_ecoboostfix", REGION_FLANDERS, ECOBOOSTFIX_VL, 0.1002, 150.0),
    ],
)
def test_fixed_cards(contract: str, region: str, name: str, price: float, fee: float) -> None:
    snap = octaplus.parse_snapshot(contract, region, _card(name))
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.price == pytest.approx(price)
    assert snap.energy.yearly_fixed_fee == pytest.approx(fee)
    assert snap.publication_label == "2026-10"


def test_flanders_table() -> None:
    snap = octaplus.parse_snapshot("octaplus_ecoboostfix", REGION_FLANDERS, _card(ECOBOOSTFIX_VL))
    assert set(snap.dsos) == FLUVIUS_KEYS
    # "Fluvius West 19,03 2,69 101,02 1,05 18,92 0,165"
    west = snap.dsos[DSO_FLUVIUS_WEST]
    assert west.tiers[TIER_T1].fixed_per_year == pytest.approx(19.03)
    assert west.tiers[TIER_T1].proportional == pytest.approx(0.0269)
    assert west.tiers[TIER_T2].fixed_per_year == pytest.approx(101.02)
    assert west.tiers[TIER_T2].proportional == pytest.approx(0.0105)
    assert west.metering_per_year == pytest.approx(18.92)
    assert west.transport == pytest.approx(0.00165)
    assert set(west.tiers) == {TIER_T1, TIER_T2}
    # "Fluvius Kempen 16,17 2,27 85,83 0,88 18,92 0,165"
    kempen = snap.dsos[DSO_FLUVIUS_KEMPEN]
    assert kempen.tiers[TIER_T1].proportional == pytest.approx(0.0227)
    assert kempen.tiers[TIER_T2].fixed_per_year == pytest.approx(85.83)


def test_wallonia_table_collapses_the_ores_sub_areas() -> None:
    snap = octaplus.parse_snapshot("octaplus_boostflex", REGION_WALLONIA, _card(BOOSTFLEX_WL))
    assert set(snap.dsos) == {DSO_ORES, DSO_RESA}
    # "RESA 34,59 4,64 122,05 2,53 - 0,165"
    resa = snap.dsos[DSO_RESA]
    assert resa.tiers[TIER_T1].fixed_per_year == pytest.approx(34.59)
    assert resa.tiers[TIER_T1].proportional == pytest.approx(0.0464)
    assert resa.tiers[TIER_T2].fixed_per_year == pytest.approx(122.05)
    assert resa.tiers[TIER_T2].proportional == pytest.approx(0.0253)
    assert resa.transport == pytest.approx(0.00165)
    assert resa.metering_per_year == 0.0
    # "ORES (Namur) 31,91 4,29 140,93 2,21 - 0,165", the same on all five rows.
    ores = snap.dsos[DSO_ORES]
    assert ores.tiers[TIER_T1].fixed_per_year == pytest.approx(31.91)
    assert ores.tiers[TIER_T1].proportional == pytest.approx(0.0429)
    assert ores.tiers[TIER_T2].fixed_per_year == pytest.approx(140.93)
    assert ores.tiers[TIER_T2].proportional == pytest.approx(0.0221)


def test_walloon_levies_as_printed() -> None:
    """ "Consommation entre 0 & 12.000 kWh 1,0929 0,1058 0,0075" and
    "Consommation > 12.000 kWh 1,1830 0,00": the excise, the energy
    contribution the law zeroed in August but the card still prints, and
    the connection fee."""
    taxes = octaplus.parse_snapshot(
        "octaplus_boostflex", REGION_WALLONIA, _card(BOOSTFLEX_WL)
    ).taxes
    [(low_upper, low), (high_upper, high)] = taxes.excise_bands
    assert (low_upper, high_upper) == (12000.0, None)
    assert (low, high) == pytest.approx((0.010929, 0.01183))
    assert taxes.energy_contribution == pytest.approx(0.001058)
    assert taxes.connection_fee == pytest.approx(0.000075)
    assert taxes.osp_by_caliber is None


def test_flemish_card_has_no_connection_fee() -> None:
    taxes = octaplus.parse_snapshot(
        "octaplus_ecoboostfix", REGION_FLANDERS, _card(ECOBOOSTFIX_VL)
    ).taxes
    assert taxes.excise_bands[0][1] == pytest.approx(0.010929)
    assert taxes.connection_fee == 0.0


def test_flemish_card_read_for_wallonia_fails_loud() -> None:
    """The Flemish card prints both DSO tables but no connection fee."""
    with pytest.raises(ExtractorError, match="connection fee"):
        octaplus.parse_snapshot("octaplus_ecoboostfix", REGION_WALLONIA, _card(ECOBOOSTFIX_VL))


def test_brussels_is_not_sold() -> None:
    with pytest.raises(ExtractorError):
        octaplus.parse_snapshot("octaplus_boostflex", REGION_BRUSSELS, _card(BOOSTFLEX_WL))


@pytest.mark.parametrize(
    ("contract", "name", "named"),
    [
        # Two products whose headings share every word but one.
        ("octaplus_ecoboostflex", BOOSTFLEX_WL, "BOOST FLEX"),
        ("octaplus_boostfix", BOOSTFLEX_WL, "BOOST FLEX"),
        ("octaplus_boostflex", SMARTVARIABLE_WL, "SMARTVARIABLE"),
    ],
)
def test_card_of_another_product_is_refused(contract: str, name: str, named: str) -> None:
    with pytest.raises(ExtractorError, match=f"the card is for {named}"):
        octaplus.parse_snapshot(contract, REGION_WALLONIA, _card(name))


def test_the_november_2026_heading_puts_the_product_first() -> None:
    """The November cards open with "BOOST FIX - GAZ", which a heading read
    only as "GAZ <product>" refused on every card."""
    snap = octaplus.parse_snapshot(
        "octaplus_boostfix", REGION_WALLONIA, _card(BOOSTFIX_WL_NOVEMBER)
    )
    assert isinstance(snap.energy, FixedRates)
    assert snap.energy.price == pytest.approx(0.1159)
    assert snap.energy.yearly_fixed_fee == pytest.approx(110.0)
    assert snap.publication_label == "2026-11"
    with pytest.raises(ExtractorError, match="the card is for BOOST FIX"):
        octaplus.parse_snapshot(
            "octaplus_ecoboostfix", REGION_WALLONIA, _card(BOOSTFIX_WL_NOVEMBER)
        )


@pytest.mark.parametrize(
    ("contract", "name", "factor", "base", "price", "fee"),
    [
        # "ZTP M * 1,020 + 0,3200", a line of the other column in between.
        ("octaplus_boostflex", BOOSTFLEX_WL_JANUARY, 1.020, 0.3200, 0.0684, 65.0),
        ("octaplus_boostflexplus", BOOSTFLEXPLUS_VL_JANUARY, 1.010, 1.6910, 0.0823, 150.0),
        ("octaplus_smartvariable", SMARTVARIABLE_VL_JANUARY, 1.150, 1.0000, 0.0839, 160.0),
        # Only the rest of the line is the other column's.
        ("octaplus_basiconline", BASICONLINE_VL_JANUARY, 1.010, 0.1860, 0.0663, 10.0),
    ],
)
def test_the_january_2027_variable_cards(
    contract: str, name: str, factor: float, base: float, price: float, fee: float
) -> None:
    """They index on "ZTP M", a plain mean where the cards before named the
    weighted ZTP RLP M, and break the formula over two lines beside another
    column. No V-test value was published for them: the four printed
    estimates are their formulas at one and the same value, 60,11 EUR/MWh."""
    region = REGION_WALLONIA if " WL " in name else REGION_FLANDERS
    snap = octaplus.parse_snapshot(contract, region, _card(name))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "ZTP M"
    assert not energy.settled
    assert energy.formula == f"ZTP M * {factor:.3f} + {base:.4f}".replace(".", ",")
    assert energy.factor == pytest.approx(factor / 1000 * 1.06)
    assert energy.base == pytest.approx(base / 100 * 1.06)
    assert energy.price == pytest.approx(price)
    assert energy.at(60.11) == pytest.approx(price, abs=5e-5)
    assert energy.yearly_fixed_fee == pytest.approx(fee)
    assert snap.publication_label == "2027-01"
    assert snap.valid_until == date(2027, 1, 31)
    # Billed by the day, as the law has it for a contract signed since.
    assert snap.minimum_fee is None


def test_a_january_2027_fixed_card() -> None:
    """ "BOOST FIX PLUS" over "GAZ", "Coût du gaz (c€/kWh) 9,57", and the 2026
    network terms still: "RESA 34,59 4,64 122,05 2,53 - 0,165"."""
    snap = octaplus.parse_snapshot(
        "octaplus_boostfixplus", REGION_WALLONIA, _card(BOOSTFIXPLUS_WL_JANUARY)
    )
    assert snap.energy == FixedRates(price=approx(0.0957), yearly_fixed_fee=150.0)
    assert snap.publication_label == "2027-01"
    assert snap.valid_until == date(2027, 1, 31)
    assert snap.minimum_fee is None
    assert set(snap.dsos) == {DSO_ORES, DSO_RESA}
    assert snap.dsos[DSO_RESA].tiers[TIER_T2].proportional == pytest.approx(0.0253)
    # "Consommation entre 0 & 12.000 kWh 1,0929 0,1058 0,0075"
    assert snap.taxes.excise_bands[0][1] == pytest.approx(0.010929)
    assert snap.taxes.connection_fee == pytest.approx(0.000075)
    with pytest.raises(ExtractorError, match="the card is for BOOST FIX PLUS"):
        octaplus.parse_snapshot(
            "octaplus_boostfix", REGION_WALLONIA, _card(BOOSTFIXPLUS_WL_JANUARY)
        )


def test_a_january_2027_card_without_its_days_has_no_month() -> None:
    text = _card(BOOSTFLEX_WL_JANUARY)
    assert text.count("du 01/01/2027 au") == 1
    with pytest.raises(ExtractorError, match="card month not found"):
        octaplus.parse_snapshot(
            "octaplus_boostflex", REGION_WALLONIA, text.replace("du 01/01/2027 au", "")
        )


def test_a_formula_broken_after_ztp_rlp_is_not_read_on_the_plain_mean() -> None:
    """The weighted index broken over two lines the same way would otherwise
    lose its "RLP"."""
    text = _card(BOOSTFLEX_WL_JANUARY)
    broken = "HTVA : ZTP\n"
    assert text.count(broken) == 1
    with pytest.raises(ExtractorError, match="formula not found"):
        octaplus.parse_snapshot(
            "octaplus_boostflex", REGION_WALLONIA, text.replace(broken, "HTVA : ZTP RLP\n")
        )


def test_a_malformed_heading_line_is_passed_over_at_once() -> None:
    """A line of a word run ended by a double space and another word, which
    the heading pattern once took exponential time over, is no heading, in
    any of the three forms."""
    run = "a" * 40 + "  \tb"
    text = f"GAZ {run}\n{run} - GAZ\n{run}\nGAZ\n" + _card(BOOSTFLEX_WL)
    started = time.monotonic()
    snap = octaplus.parse_snapshot("octaplus_boostflex", REGION_WALLONIA, text)
    assert time.monotonic() - started < 1.0
    assert snap.publication_label == "2026-10"


def test_a_formula_printed_with_decimal_points_is_read_whole() -> None:
    text = _card(BOOSTFLEX_WL).replace("* 1,020 + 3,200", "* 1.020 + 3.200")
    energy = octaplus.parse_snapshot("octaplus_boostflex", REGION_WALLONIA, text).energy
    assert isinstance(energy, IndexedRates)
    assert energy.factor == pytest.approx(0.001020 * 1.06)
    assert energy.base == pytest.approx(0.003200 * 1.06)


def test_card_that_lost_its_formula_fails_loud() -> None:
    text = _card(BOOSTFLEX_WL).replace("ZTP RLP M *", "ZTP RLP *")
    with pytest.raises(ExtractorError, match="formula"):
        octaplus.parse_snapshot("octaplus_boostflex", REGION_WALLONIA, text)


def test_regions_and_kinds() -> None:
    """The range sold from January 2027; Flux, Eco Flux, Fixed and Eco Fixed
    were withdrawn in October 2026 and the two Eco Boost products in January,
    and are still offered to a household under contract on one."""
    by_id = {c.id: c for c in octaplus.EXTRACTOR.contracts}
    assert {cid for cid, c in by_id.items() if c.withdrawn is None} == {
        "octaplus_basiconline",
        "octaplus_boostflex",
        "octaplus_boostflexplus",
        "octaplus_smartvariable",
        "octaplus_boostfix",
        "octaplus_boostfixplus",
    }
    assert {c.regions for c in by_id.values()} == {frozenset({REGION_FLANDERS, REGION_WALLONIA})}
    assert by_id["octaplus_smartvariable"].kind == "indexed"
    assert by_id["octaplus_boostfix"].kind == "fixed"
    for cid, kind, withdrawn in (
        ("octaplus_flux", "indexed", date(2026, 10, 1)),
        ("octaplus_ecoflux", "indexed", date(2026, 10, 1)),
        ("octaplus_fixed", "fixed", date(2026, 10, 1)),
        ("octaplus_ecofixed", "fixed", date(2026, 10, 1)),
        ("octaplus_ecoboostflex", "indexed", date(2027, 1, 1)),
        ("octaplus_ecoboostfix", "fixed", date(2027, 1, 1)),
    ):
        assert by_id[cid].withdrawn == withdrawn
        assert by_id[cid].kind == kind


def test_a_withdrawn_contract_is_never_a_comparison_candidate() -> None:
    """Nobody can be quoted into a product no longer sold."""
    for region in (REGION_FLANDERS, REGION_WALLONIA):
        offered = {
            contract for extractor, contract in candidates(region) if extractor.id == "octaplus"
        }
        assert "octaplus_boostflex" in offered
        assert offered.isdisjoint(
            {"octaplus_flux", "octaplus_fixed", "octaplus_ecoboostflex", "octaplus_ecoboostfix"}
        )


async def test_a_withdrawn_contract_is_quoted_under_its_label() -> None:
    """An entry on Flux is not loaded: the comparison quotes it by name, and
    its row reads as the contract it was."""
    quote = await quote_contract(
        AsyncMock(),
        octaplus.EXTRACTOR,
        "octaplus_flux",
        REGION_FLANDERS,
        Household(dso="fluvius_imewo", caliber="q10", annual_kwh=17000.0),
        "2026-10",
        IndexCache(),
        use_archive=False,
    )
    assert quote.label == "OCTA+ Flux"
    assert quote.error


async def test_fetch_uses_the_file_name_the_tariff_page_links() -> None:
    text = _card(BOOSTFIX_WL)
    with patch.object(octaplus, "fetch_pdf_text_layout", AsyncMock(return_value=text)) as fetched:
        snap = await octaplus.fetch(AsyncMock(), "octaplus_boostfix", REGION_WALLONIA)
    url = "https://files.octaplus.be/tariffs/" + BOOSTFIX_WL
    assert fetched.call_args.args[1] == url
    assert snap.source_url == url


async def test_probe_heads_the_card() -> None:
    """The month is in the key, so a card read before its month began is
    read again once it begins."""
    with (
        freeze_time(datetime(2026, 9, 30, 21, 59)),
        patch.object(
            octaplus, "head_freshness_key", AsyncMock(return_value="Wed, 30 Sep 2026")
        ) as head,
    ):
        probed = AsyncMock(), "octaplus_smartvariable", REGION_FLANDERS
        assert await octaplus.probe(*probed) == "Wed, 30 Sep 2026 2026-09"
        with freeze_time(datetime(2026, 9, 30, 22, 1)):
            assert await octaplus.probe(*probed) == "Wed, 30 Sep 2026 2026-10"
    assert head.call_args.args[1] == (
        "https://files.octaplus.be/tariffs/G_OCTA_SMARTVARIABLE_RE_VL_FR.pdf"
    )


_SEPTEMBER_ARCHIVE = {
    "AnneeMois=202609": "getTarifArchive_WL_202609_G_RE.json",
    "RequestedPDF=2026-09+G+OCTA%2BSMARTVARIABLE+RE+WL+FR.pdf": (
        "getTariffSheet_2026-09 G OCTA+SMARTVARIABLE RE WL FR.json"
    ),
}


async def test_the_running_month_s_card_stands_in_for_one_put_up_early() -> None:
    """On 30 September afternoon Smart Variable's card online is already
    October's: fetch returns it as it stands, which the card archive stores,
    and an installation is priced on September's from OCTA+'s archive."""
    online = AsyncMock(return_value=_card(SMARTVARIABLE_WL))
    archive = AsyncMock(side_effect=_archive(_SEPTEMBER_ARCHIVE))
    with (
        patch.object(octaplus, "fetch_pdf_text_layout", online),
        patch.object(octaplus, "fetch_text", archive),
    ):
        snap = await octaplus.fetch(AsyncMock(), "octaplus_smartvariable", REGION_WALLONIA)
        assert snap.publication_label == "2026-10"
        archive.assert_not_called()
        snap, source = await current_card(
            AsyncMock(),
            octaplus.EXTRACTOR,
            "octaplus_smartvariable",
            REGION_WALLONIA,
            "2026-09",
            use_archive=False,
        )
        assert (snap.publication_label, source) == ("2026-09", "live")
        # "Coût du gaz (c€/kWh) 8,64" on the September card, 9,49 on October's.
        assert snap.energy.price == pytest.approx(0.0864)
        archive.reset_mock()
        snap, _source = await current_card(
            AsyncMock(),
            octaplus.EXTRACTOR,
            "octaplus_smartvariable",
            REGION_WALLONIA,
            "2026-10",
            use_archive=False,
        )
        assert snap.publication_label == "2026-10"
        archive.assert_not_called()


async def test_a_card_put_up_early_is_kept_over_another_month_s() -> None:
    """The archive answering with another month's card is no stand-in."""
    online = AsyncMock(return_value=_card(SMARTVARIABLE_WL))
    august = octaplus.parse_snapshot(
        "octaplus_smartvariable", REGION_WALLONIA, _card(SMARTVARIABLE_WL)
    )
    august = replace(august, publication_label="2026-08", valid_until=date(2026, 8, 31))
    stub = replace(octaplus.EXTRACTOR, fetch_for_month=AsyncMock(return_value=august))
    with patch.object(octaplus, "fetch_pdf_text_layout", online):
        snap, _source = await current_card(
            AsyncMock(),
            stub,
            "octaplus_smartvariable",
            REGION_WALLONIA,
            "2026-09",
            use_archive=False,
        )
    assert snap.publication_label == "2026-10"


async def test_a_card_put_up_early_is_kept_when_the_archive_has_none() -> None:
    online = AsyncMock(return_value=_card(SMARTVARIABLE_WL))
    with (
        patch.object(octaplus, "fetch_pdf_text_layout", online),
        patch.object(octaplus, "fetch_text", AsyncMock(side_effect=_archive({}))),
    ):
        snap, _source = await current_card(
            AsyncMock(),
            octaplus.EXTRACTOR,
            "octaplus_smartvariable",
            REGION_WALLONIA,
            "2026-09",
            use_archive=False,
        )
    assert snap.publication_label == "2026-10"


async def test_an_archive_down_is_no_reason_to_price_the_month_on_the_next_card() -> None:
    """September's card from the archive is asked again on the next tick,
    rather than the rest of September being priced on October's."""
    online = AsyncMock(return_value=_card(SMARTVARIABLE_WL))
    stub = replace(
        octaplus.EXTRACTOR,
        fetch_for_month=AsyncMock(side_effect=ExtractorError("HTTP 503 fetching x")),
    )
    with (
        patch.object(octaplus, "fetch_pdf_text_layout", online),
        pytest.raises(ExtractorError, match="503"),
    ):
        await current_card(
            AsyncMock(),
            stub,
            "octaplus_smartvariable",
            REGION_WALLONIA,
            "2026-09",
            use_archive=False,
        )


def test_index_table_reads_ztp_rlp_by_delivery_month() -> None:
    table = octaplus.parse_index(fixture_text("octaplus", "paramètres_gaz_fr.pdf", "layout"))
    values = table["ZTP RLP M"]
    # "08/2026 53,734 45,112 61,729 61,899 -": the fourth column.
    assert values["2026-08"] == pytest.approx(61.899)
    assert values["2026-07"] == pytest.approx(53.043)
    assert values["2024-11"] == pytest.approx(44.32)
    assert values["2024-07"] == pytest.approx(32.037)
    # September is not over: "09/2026 61,479 45,112 - - -".
    assert "2026-09" not in values
    assert len(values) == 26
    # The third column, which June 2026's Eco Flux card names.
    assert table["TTF RLP M"]["2026-08"] == pytest.approx(61.729)
    assert table["TTF RLP M"]["2026-06"] == pytest.approx(45.076)
    assert "2026-09" not in table["TTF RLP M"]


def test_index_table_reads_rows_with_blank_cells() -> None:
    """The upload of 30 November 2026 leaves the columns not out yet blank
    instead of printing "-": "10/2026 75,482 75,241 88,059 87,893" and
    "12/2026 87,577 75,241"."""
    table = octaplus.parse_index(
        fixture_text("octaplus", "paramètres_gaz_fr_2026-11.pdf", "layout")
    )
    values = table["ZTP RLP M"]
    assert values["2026-09"] == pytest.approx(75.318)
    assert values["2026-10"] == pytest.approx(87.893)
    assert values["2026-11"] == pytest.approx(89.214)
    assert "2026-12" not in values
    assert table["TTF RLP M"]["2026-10"] == pytest.approx(88.059)
    assert table["TTF RLP M"]["2026-11"] == pytest.approx(88.652)
    assert "2026-12" not in table["TTF RLP M"]


def test_index_row_with_one_monthly_column_blank_is_not_read() -> None:
    """A row printing only one of TTF RLP and ZTP RLP does not say which it
    is: the month is left out of both rather than read into the wrong one."""
    text = fixture_text("octaplus", "paramètres_gaz_fr_2026-11.pdf", "layout")
    printed = "11/2026 85,973 75,241 88,652 89,214"
    assert text.count(printed) == 1
    table = octaplus.parse_index(text.replace(printed, "11/2026 85,973 75,241 89,214"))
    assert "2026-11" not in table["ZTP RLP M"]
    assert "2026-11" not in table["TTF RLP M"]
    assert table["ZTP RLP M"]["2026-10"] == pytest.approx(87.893)


async def test_the_plain_mean_is_octaplus_s_own_from_january_2026() -> None:
    """The upload of 31 December 2026 gives ZTP M a column before the
    quarterly ZTP RLP, blank on the rows of 2025: "12/2025 30,874 32,943
    27,652 27,805 29,217" ends on the quarter's, "12/2026 87,577 75,241
    72,508 71,964 72,202 80,804" has both."""
    page = AsyncMock(
        return_value=fixture_text("octaplus", "paramètres_gaz_fr_2027-01.pdf", "layout")
    )
    with patch.object(octaplus, "fetch_pdf_text_layout", page):
        table = await octaplus.fetch_index(AsyncMock())
    assert set(table) == {"TTF RLP M", "ZTP RLP M", "ZTP M"}
    assert sorted(table["ZTP M"]) == [f"2026-{month:02d}" for month in range(1, 13)]
    assert len(table["ZTP RLP M"]) == len(table["TTF RLP M"]) == 24
    assert table["ZTP M"]["2026-01"] == pytest.approx(34.50)
    assert index_for(table, "ZTP M", "2026-12") == IndexValue(72.202, "2026-12")
    assert index_for(table, "ZTP M", "2027-01") == IndexValue(72.202, "2026-12")
    assert index_for(table, "ZTP RLP M", "2026-12") == IndexValue(71.964, "2026-12")
    assert index_for(table, "TTF RLP M", "2025-12") == IndexValue(27.652, "2025-12")


@pytest.mark.parametrize(
    ("row", "mean"),
    [
        # The quarter not over, as 10/2026 stood in November.
        ("11/2026 85,973 75,241 88,652 89,214 89,591", 89.591),
        ("11/2026 85,973 75,241 88,652 89,214 89,591 -", 89.591),
        # The quarterly value the quarter's other months end on.
        ("11/2026 85,973 75,241 88,652 89,214 80,804", None),
        # As 45,624 in two months of a quarter and 45,625 in the third.
        ("11/2026 85,973 75,241 88,652 89,214 80,805", None),
        ("11/2026 85,973 75,241 88,652 89,214 - 80,804", None),
        ("11/2026 85,973 75,241 88,652 89,214", None),
    ],
)
def test_a_row_without_its_last_columns_tells_them_apart(row: str, mean: float | None) -> None:
    text = fixture_text("octaplus", "paramètres_gaz_fr_2027-01.pdf", "layout")
    printed = "11/2026 85,973 75,241 88,652 89,214 89,591 80,804"
    assert text.count(printed) == 1
    table = octaplus.parse_index(text.replace(printed, row))
    assert table["ZTP M"].get("2026-11") == (None if mean is None else pytest.approx(mean))
    assert table["ZTP RLP M"]["2026-11"] == pytest.approx(89.214)
    assert table["ZTP M"]["2026-10"] == pytest.approx(85.64)


def test_june_eco_flux_card_indexes_on_ttf_rlp() -> None:
    """ "TTF RLP M * 1,010 + 19,910" in EUR/MWh excluding VAT, where July's
    card prints the same figures on ZTP RLP M."""
    snap = octaplus.parse_snapshot(
        "octaplus_ecoflux", REGION_WALLONIA, _card("2026-06 G OCTA+ECOFLUX RE WL FR.pdf")
    )
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "TTF RLP M"
    assert energy.formula == "TTF RLP M * 1,010 + 19,910"
    assert energy.factor == pytest.approx(1.010 / 1000 * 1.06)
    assert energy.base == pytest.approx(19.910 / 1000 * 1.06)
    assert snap.publication_label == "2026-06"


@pytest.mark.parametrize(
    ("name", "heading"),
    [
        ("paramètres_gaz_fr_2026-11.pdf", "ZTP RLP Trimestre "),
        ("paramètres_gaz_fr_2027-01.pdf", "Mois Trimestre Mois Mois Trimestre "),
    ],
)
@pytest.mark.parametrize("values", ["", " 85,644"])
def test_an_index_table_with_one_more_column_fails_loud(
    name: str, heading: str, values: str
) -> None:
    """Added after the last one, a column's rows matched no row of the table
    and were left out, so the series ended without a word."""
    text = fixture_text("octaplus", name, "layout")
    assert octaplus.parse_index(text)
    flat = " ".join(text.split())
    wider = flat.replace(heading, f"{heading}ZTP Consommation moyenne ", 1)
    assert wider != flat
    wider = re.sub(r"(10/2026(?: \d+,\d+)+)", rf"\1{values}", wider)
    with pytest.raises(ExtractorError, match="heading not found"):
        octaplus.parse_index(wider)


def test_index_table_with_another_heading_fails_loud() -> None:
    text = fixture_text("octaplus", "paramètres_gaz_fr.pdf", "layout")
    with pytest.raises(ExtractorError):
        octaplus.parse_index(text.replace("ZTP RLP Mois", "ZTP Mois"))


@pytest.mark.parametrize(
    ("restated", "refusal"),
    [
        # In c€/kWh, as the cards' formulas were restated in November 2026,
        # every value would price a tenth.
        ("les indices (c€/kWh HTVA) avec", "states c€/kWh HTVA, expected €/MWh HTVA"),
        # Including VAT.
        ("les indices (€/MWh TVAC) avec", "states €/MWh TVAC, expected €/MWh HTVA"),
        ("les indices avec", "states no unit, expected €/MWh HTVA"),
    ],
)
def test_index_document_stating_another_unit_is_refused(restated: str, refusal: str) -> None:
    """The table carries no unit: the document's opening sentence states it,
    "basée sur les indices (€/MWh HTVA)", and the values are read under it
    alone."""
    text = fixture_text("octaplus", "paramètres_gaz_fr.pdf", "layout")
    printed = "les indices (€/MWh HTVA) avec"
    assert text.count(printed) == 1
    with pytest.raises(ExtractorError, match=re.escape(refusal)):
        octaplus.parse_index(text.replace(printed, restated))


def test_index_document_stating_a_second_unit_is_refused() -> None:
    """A second table in another unit, as Engie's page gained in November
    2026, would overwrite the first one's rows: a document stating two
    units is not read."""
    text = fixture_text("octaplus", "paramètres_gaz_fr.pdf", "layout")
    again = "\nLa formule est basée sur les indices (c€/kWh HTVA)\n08/2026 5,3734 4,5112 6,1729 6,1899 -"
    with pytest.raises(ExtractorError, match="states c€/kWh HTVA, €/MWh HTVA, expected"):
        octaplus.parse_index(text + again)


def _archive(pages: dict[str, str]) -> Callable[..., Any]:
    """A fetch_text stand-in answering each URL with a fixture page: the
    listing by region and month, the sheet by card name."""

    async def fetch(_session: Any, url: str, **_kwargs: Any) -> str:
        for key, name in pages.items():
            if key in url:
                return fixture_page("octaplus", name)
        raise ExtractorError(f"HTTP 404 fetching {url}")

    return fetch


@pytest.mark.parametrize("payload", ["n0t b@se64", "Fichier non trouvé"])
def test_an_archive_sheet_that_is_not_base64_is_an_extractor_error(payload: str) -> None:
    """Text that is not ASCII raises a plain ValueError out of b64decode,
    which the month cache would not catch."""
    reply = json.dumps({"Response": {"TariffSheet": f"data:application/pdf;base64,{payload}"}})
    with pytest.raises(ExtractorError, match="bad base64"):
        octaplus._archive_pdf(reply, "G_OCTA_BOOSTFLEX_RE_WL_FR")


async def test_fetch_for_month_reads_the_archived_card_through_the_render_hook() -> None:
    rendered: list[tuple[str, str]] = []

    async def hook(variant: str, url: str, payload: bytes, render: Callable[[bytes], str]) -> str:
        rendered.append((variant, url))
        return render(payload)

    pages = {
        "AnneeMois=202610": "getTarifArchive_WL_202610_G_RE.json",
        "RequestedPDF=2026-10+G+OCTA%2BBOOSTFLEX+RE+WL+FR.pdf": (
            "getTariffSheet_2026-10 G OCTA+BOOSTFLEX RE WL FR.json"
        ),
    }
    fetched = AsyncMock(side_effect=_archive(pages))
    with patch.object(octaplus, "fetch_text", fetched), render_through(hook):
        snap = await octaplus.fetch_for_month(
            AsyncMock(), "octaplus_boostflex", REGION_WALLONIA, date(2026, 10, 1)
        )
    assert snap is not None
    assert snap.publication_label == "2026-10"
    assert snap.valid_until == date(2026, 10, 31)
    assert snap.energy.price == pytest.approx(0.0782)
    listing = fetched.call_args_list[0].args[1]
    assert listing == (
        f"{_LISTING}?Lang=FR&Region=WL&AnneeMois=202610&Nrj=G&Canal=website&TypeContrat=RE"
    )
    sheet = f"{_SHEET}?Canal=website&RequestedPDF=2026-10+G+OCTA%2BBOOSTFLEX+RE+WL+FR.pdf"
    assert fetched.call_args_list[1].args[1] == sheet
    assert rendered == [("layout", sheet)]
    assert snap.source_url == sheet


async def test_a_withdrawn_product_s_past_card_is_read_from_the_archive() -> None:
    """Fixed was withdrawn in October 2026, but a household that signed in
    July is billed on July's card, which the archive still serves."""
    pages = {
        "AnneeMois=202607": "getTarifArchive_WL_202607_G_RE.json",
        "RequestedPDF=2026-07+G+OCTA%2BFIXED+RE+WL+FR.pdf": (
            "getTariffSheet_2026-07 G OCTA+FIXED RE WL FR.json"
        ),
    }
    with patch.object(octaplus, "fetch_text", AsyncMock(side_effect=_archive(pages))):
        snap = await octaplus.fetch_for_month(
            AsyncMock(), "octaplus_fixed", REGION_WALLONIA, date(2026, 7, 1)
        )
    assert snap is not None
    assert snap.publication_label == "2026-07"
    assert snap.energy.price == pytest.approx(0.0567)
    assert snap.energy.yearly_fixed_fee == pytest.approx(65.0)


async def test_fetch_for_month_reads_a_sheet_the_archive_does_not_hold_as_none() -> None:
    """A name the sheet endpoint does not hold is answered 200 with "Ok":
    "False", which is no card rather than a failed fetch."""
    pages = {
        "AnneeMois=202610": "getTarifArchive_WL_202610_G_RE.json",
        "RequestedPDF=": "getTariffSheet_missing.json",
    }
    fetched = AsyncMock(side_effect=_archive(pages))
    with patch.object(octaplus, "fetch_text", fetched):
        assert (
            await octaplus.fetch_for_month(
                AsyncMock(), "octaplus_boostfix", REGION_WALLONIA, date(2026, 10, 1)
            )
            is None
        )
    assert (
        "RequestedPDF=2026-10+G+OCTA%2BBOOSTFIX+RE+WL+FR.pdf" in fetched.call_args_list[1].args[1]
    )


async def test_a_product_the_listing_never_names_is_asked_by_its_plain_name() -> None:
    """The listing has never named Basic Online, while the sheet endpoint
    serves its card under the plain name."""
    payload = base64.b64encode((FIXTURES / "octaplus" / BASICONLINE_VL).read_bytes()).decode()
    sheet = json.dumps(
        {"Response": {"Ok": "True", "TariffSheet": f"data:application/pdf;base64,{payload}"}}
    )
    listing = fixture_page("octaplus", "getTarifArchive_VL_202610_G_RE.json")
    assert "BASICONLINE" not in listing

    async def fetch(_session: Any, url: str, **_kwargs: Any) -> str:
        if url.startswith(_LISTING):
            return listing
        if "RequestedPDF=2026-10+G+OCTA%2BBASICONLINE+RE+VL+FR.pdf" in url:
            return sheet
        raise ExtractorError(f"HTTP 404 fetching {url}")

    with patch.object(octaplus, "fetch_text", AsyncMock(side_effect=fetch)):
        snap = await octaplus.fetch_for_month(
            AsyncMock(), "octaplus_basiconline", REGION_FLANDERS, date(2026, 10, 1)
        )
    assert snap is not None
    assert snap.publication_label == "2026-10"
    assert snap.energy.price == pytest.approx(0.0768)
    assert snap.energy.yearly_fixed_fee == pytest.approx(40.0)


def test_the_january_2027_listing_names_the_plus_products() -> None:
    """It lists the two Plus products and neither Eco Boost one any more, and
    a name that is another's with "PLUS" after it is not taken for it."""
    listing = json.loads(fixture_page("octaplus", "getTarifArchive_VL_202701_G_RE.json"))
    names = [row["NomPdf"] for row in listing["Response"]]
    month = date(2027, 1, 1)
    for contract in octaplus._CONTRACTS:
        plain = f"2027-01 G OCTA+{contract.slug} RE VL FR.pdf"
        sold = contract.withdrawn is None and contract.slug != "BASICONLINE"
        assert (plain in names) == sold
        assert octaplus._pick_archive_name(names, contract, "VL", month) == plain


def test_an_archive_name_the_listing_lacks_is_the_plain_name() -> None:
    contract = octaplus._CONTRACTS_BY_ID["octaplus_basiconline"]
    names = ["2026-10 G OCTA+BOOSTFIX RE VL FR.pdf"]
    plain = "2026-10 G OCTA+BASICONLINE RE VL FR.pdf"
    assert octaplus._pick_archive_name(names, contract, "VL", date(2026, 10, 1)) == plain


def _sheets(*names: str) -> Callable[..., Any]:
    """A fetch_text stand-in answering the sheet endpoint for each card
    named, off its PDF fixture."""

    async def fetch(_session: Any, url: str, **_kwargs: Any) -> str:
        for name in names:
            if quote_plus(name) in url:
                payload = (FIXTURES / "octaplus" / name).read_bytes()
                encoded = base64.b64encode(payload).decode()
                sheet = f"data:application/pdf;base64,{encoded}"
                return json.dumps({"Response": {"Ok": "True", "TariffSheet": sheet}})
        raise ExtractorError(f"HTTP 404 fetching {url}")

    return fetch


@pytest.mark.parametrize(
    ("day", "price", "name"),
    [
        (date(2026, 3, 15), 0.0550, "2026-03 G OCTA+FIXED RE VL FR.pdf"),
        (date(2026, 3, 16), 0.0639, "2026-03 G OCTA+FIXEDD RE VL FR.pdf"),
    ],
)
async def test_the_day_signed_picks_march_2026_s_card(day: date, price: float, name: str) -> None:
    """The archive lists March 2026's Fixed card as the revision valid from
    16 March and still serves the one of the days before under the plain
    name: a household naming the day it signed is billed that day's."""
    listed = "2026-03 G OCTA+FIXEDD RE VL FR.pdf"
    fetched = AsyncMock(side_effect=_sheets(listed, "2026-03 G OCTA+FIXED RE VL FR.pdf"))
    with (
        patch.object(octaplus, "_archive_name", AsyncMock(return_value=listed)),
        patch.object(octaplus, "fetch_text", fetched),
    ):
        snap = await octaplus.fetch_on_day(AsyncMock(), "octaplus_fixed", REGION_FLANDERS, day)
    assert snap is not None
    assert snap.publication_label == "2026-03"
    assert snap.energy == FixedRates(price=approx(price), yearly_fixed_fee=65.0)
    assert snap.source_url.endswith(quote_plus(name))
    # The revision is read first; the earlier card only when the day is before it.
    assert fetched.await_count == (2 if day.day < 16 else 1)


def test_an_archive_name_with_a_doubled_letter_is_taken_when_it_is_the_only_one() -> None:
    """March 2026 listed its fixed cards as FIXEDD and ECOFIXEDD."""
    contract = octaplus._CONTRACTS_BY_ID["octaplus_boostfix"]
    doubled = "2026-03 G OCTA+BOOSTFIXX RE WL FR.pdf"
    names = [doubled, "2026-03 G OCTA+ECOBOOSTFIX RE WL FR.pdf"]
    assert octaplus._pick_archive_name(names, contract, "WL", date(2026, 3, 1)) == doubled
    twice = [*names, "2026-03 G OCTA+BOOSSTFIX RE WL FR.pdf"]
    assert octaplus._pick_archive_name(twice, contract, "WL", date(2026, 3, 1)) is None


async def test_fetch_for_month_refuses_a_card_for_another_month() -> None:
    """The July listing names the card, but the sheet answers September's."""
    pages = {
        "AnneeMois=202607": "getTarifArchive_WL_202607_G_RE.json",
        "RequestedPDF=": "getTariffSheet_2026-09 G OCTA+SMARTVARIABLE RE WL FR.json",
    }
    with patch.object(octaplus, "fetch_text", AsyncMock(side_effect=_archive(pages))):
        assert (
            await octaplus.fetch_for_month(
                AsyncMock(), "octaplus_smartvariable", REGION_WALLONIA, date(2026, 7, 1)
            )
            is None
        )


async def test_fetch_for_month_reads_the_older_template_for_its_energy_leg() -> None:
    """The May 2026 card is the template before the June redesign ("Tarif :
    Smart Variable"): its formula and fee read, no DSO row does."""
    pages = {
        "AnneeMois=202605": "getTarifArchive_WL_202605_G_RE.json",
        "RequestedPDF=": "getTariffSheet_2026-05 G OCTA+SMARTVARIABLE RE WL FR.json",
    }
    with patch.object(octaplus, "fetch_text", AsyncMock(side_effect=_archive(pages))):
        snap = await octaplus.fetch_for_month(
            AsyncMock(), "octaplus_smartvariable", REGION_WALLONIA, date(2026, 5, 1)
        )
    assert snap is not None
    assert snap.publication_label == "2026-05"
    assert snap.dsos == {}
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.price == pytest.approx(0.0625)
    assert energy.yearly_fixed_fee == pytest.approx(160.0)


def _older(contract: str, region: str, name: str) -> SupplierSnapshot:
    return octaplus.parse_older(contract, region, fixture_text("octaplus", name, "rows"))


def test_an_older_fixed_card_gives_its_price_and_fee() -> None:
    """ "o û t d u g a z 4 ,4 9" and "e d e v a n c e fix e (€ / a n ) 6 5
    ,0 0", spaced glyphs under drop capitals, a year guaranteed."""
    snap = _older("octaplus_fixed", REGION_FLANDERS, "2026-02 G OCTA+FIXED RE VL FR.pdf")
    assert snap.energy == FixedRates(price=approx(0.0449), yearly_fixed_fee=65.0)
    assert snap.publication_label == "2026-02"
    assert snap.dsos == {}
    with pytest.raises(ExtractorError, match="the card is for"):
        _older("octaplus_ecofixed", REGION_FLANDERS, "2026-02 G OCTA+FIXED RE VL FR.pdf")
    with pytest.raises(ExtractorError, match="card month"):
        _older("octaplus_fixed", REGION_WALLONIA, "2026-02 G OCTA+FIXED RE VL FR.pdf")


def test_an_older_walloon_card_whose_drop_capitals_swallow_a_letter_is_read() -> None:
    """The Walloon cards of July 2024 to June 2025 print "d e v a n c e fix e
    (€ / a n ) 6 5 ,0 0" and "û t d u g a z 6 ,8 1": the drop capitals take
    the letter before each label too. The Flemish card of the month prints
    the same 6,81."""
    snap = _older("octaplus_fixed", REGION_WALLONIA, "2024-07 G OCTA+FIXED RE WL FR.pdf")
    assert snap.energy == FixedRates(price=approx(0.0681), yearly_fixed_fee=65.0)
    assert snap.publication_label == "2024-07"


@pytest.mark.parametrize(
    ("contract", "region", "name", "price", "fee"),
    [
        ("octaplus_fixed", REGION_FLANDERS, "2026-03 G OCTA+FIXEDD RE VL FR.pdf", 0.0639, 65.0),
        (
            "octaplus_ecofixed",
            REGION_WALLONIA,
            "2026-03 G OCTA+ECOFIXEDD RE WL FR.pdf",
            0.0743,
            130.0,
        ),
    ],
)
def test_the_march_2026_revision_is_read(
    contract: str, region: str, name: str, price: float, fee: float
) -> None:
    """March 2026's fixed cards are a revision, "Tarif : Fixed - valable à
    partir du 16/03/2026", and the archive holds no card for the days before
    it; they were refused as a card for another product."""
    snap = _older(contract, region, name)
    assert snap.energy == FixedRates(price=approx(price), yearly_fixed_fee=fee)
    assert snap.publication_label == "2026-03"


def test_a_revision_of_another_month_is_refused() -> None:
    text = fixture_text("octaplus", "2026-03 G OCTA+FIXEDD RE VL FR.pdf", "rows")
    assert "valable à partir du 16/03/2026" in text
    with pytest.raises(ExtractorError, match="a revision of another month"):
        octaplus.parse_older(
            "octaplus_fixed", REGION_FLANDERS, text.replace("16/03/2026", "16/04/2026", 1)
        )
    with pytest.raises(ExtractorError, match="the card is for"):
        octaplus.parse_older("octaplus_ecofixed", REGION_FLANDERS, text)


def test_an_older_variable_card_is_priced_at_its_monthly_column() -> None:
    """ "Coût du gaz 3,67 3,86" under "Prix mensuels Prix estimés": the first
    is "ZTP RLP * 1,01 + 2,16 €/MWh" at August 2025's 32,18, with 6 %."""
    snap = _older("octaplus_flux", REGION_FLANDERS, "2025-09 G OCTA+FLUX RE VL FR.pdf")
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "ZTP RLP M"
    assert energy.price == pytest.approx(0.0367)
    assert energy.factor == pytest.approx(1.01 / 1000 * 1.06)
    assert energy.base == pytest.approx(2.16 / 1000 * 1.06)
    assert energy.at(32.18) == pytest.approx(0.0367, abs=5e-5)
    # A Smart Variable card leaves "(€/an)" off its fee.
    smart = _older(
        "octaplus_smartvariable", REGION_FLANDERS, "2025-12 G OCTA+SMARTVARIABLE RE VL FR.pdf"
    )
    assert smart.energy.yearly_fixed_fee == pytest.approx(160.0)
    assert smart.energy.price == pytest.approx(0.0471)


async def test_fetch_for_month_raises_on_a_transient_failure() -> None:
    with (
        patch.object(
            octaplus,
            "fetch_text",
            AsyncMock(side_effect=ExtractorError("HTTP 503 fetching x")),
        ),
        pytest.raises(ExtractorError),
    ):
        await octaplus.fetch_for_month(
            AsyncMock(), "octaplus_boostflex", REGION_WALLONIA, date(2026, 10, 1)
        )


async def test_fetch_for_month_asks_nothing_for_brussels() -> None:
    fetched = AsyncMock()
    with patch.object(octaplus, "fetch_text", fetched):
        assert (
            await octaplus.fetch_for_month(
                AsyncMock(), "octaplus_boostflex", REGION_BRUSSELS, date(2026, 10, 1)
            )
            is None
        )
    fetched.assert_not_called()


async def test_a_withdrawn_product_has_no_current_card() -> None:
    """Its file went on serving September's card after October 2026, which
    must not be read as the current one."""
    session = AsyncMock()
    with pytest.raises(ExtractorError, match="OCTA\\+ withdrew OCTA\\+ Fixed on 2026-10-01"):
        await octaplus.fetch(session, "octaplus_fixed", REGION_FLANDERS)
    assert await octaplus.probe(session, "octaplus_fixed", REGION_FLANDERS) is None
    session.get.assert_not_called()
    session.head.assert_not_called()


def test_the_tariff_page_names_the_gas_products_sold() -> None:
    """The residential gas cards of 5 November 2026, the Brussels
    professional ones and the electricity ones left out. Until October the
    page also linked Flux, withdrawn since as the Eco Boost products are; a
    slug no contract has is named after it."""
    page = fixture_page("octaplus", "tarifs_2026-11.html")
    sold = {
        "octaplus_basiconline",
        "octaplus_boostflex",
        "octaplus_ecoboostflex",
        "octaplus_smartvariable",
        "octaplus_boostfix",
        "octaplus_ecoboostfix",
    }
    assert octaplus.parse_catalog(page) == sold
    older = page.replace("G_OCTA_BOOSTFLEX_RE_WL_FR", "G_OCTA_FLUX_RE_WL_FR", 1)
    assert octaplus.parse_catalog(older) == sold | {"octaplus_flux"}
    renamed = page.replace("G_OCTA_SMARTVARIABLE_RE", "G_OCTA_SMARTFLEX_RE")
    assert octaplus.parse_catalog(renamed) == sold - {"octaplus_smartvariable"} | {
        "octaplus_smartflex"
    }


async def test_discover_reads_the_tariff_page() -> None:
    assert octaplus.EXTRACTOR.discover is octaplus.discover
    page = fixture_page("octaplus", "tarifs_2026-11.html")
    with patch.object(octaplus, "fetch_text", AsyncMock(return_value=page)) as fetched:
        found = await octaplus.discover(AsyncMock())
    assert fetched.call_args.args[1] == "https://www.octaplus.be/fr/electricite-gaz-naturel/tarifs"
    assert "octaplus_boostflex" in found
