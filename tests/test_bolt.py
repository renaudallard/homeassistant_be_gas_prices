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

"""Bolt gas card extractor, against the August and September 2026 fixed cards,
the June, September and October 2026 variable cards and the listing."""

from __future__ import annotations

import time
from datetime import UTC, date, datetime
from typing import Any
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from freezegun import freeze_time
from homeassistant.util import dt as dt_util

from custom_components.be_gas_prices.bill import index_for
from custom_components.be_gas_prices.const import (
    DSO_FLUVIUS_ANTWERPEN,
    DSO_FLUVIUS_WEST,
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
)
from custom_components.be_gas_prices.providers import bolt
from custom_components.be_gas_prices.providers._rates import FixedRates, IndexedRates
from custom_components.be_gas_prices.providers.base import (
    CardNotListedError,
    ExtractorError,
    SupplierSnapshot,
    TaxOverlay,
    stand_in_name,
)
from tests import fixture_page, fixture_text

# pdfplumber takes about 45 seconds to lay out one Bolt card on a Raspberry
# Pi, most of it loading the vector art, and the first test to read a card
# pays for it.
pytestmark = pytest.mark.timeout(180)

_FIX_202609 = "fix_res_ng_fr_202609.pdf"
_FIX_202608 = "fix_res_ng_fr_202608.pdf"
_PLENTY_202609 = "plenty_fix_res_ng_fr_202609.pdf"
_VAR_14 = "bolt_res_ng_fr_14.pdf"
_VAR_13 = "bolt_res_ng_fr_13.pdf"
# The second June 2026 card, whose Flanders rows and levy column are missing
# from its text.
_VAR_12 = "bolt_res_ng_fr_12.pdf"
_VAR_11 = "bolt_res_ng_fr_11.pdf"
# The first card printed for one region, on Bolt's CDN since 21 December 2026.
_ONLINE_202701 = "online_res_ng_fr_vlg_20270101.pdf"
_VAR_URL = "https://files.boltenergie.be/pricelists/var/bolt_res_ng_fr_{}.pdf"
_LISTING_202610 = "listing_fr_20261007.html"
_BELGIUM = ZoneInfo("Europe/Brussels")


def _card(name: str) -> str:
    return fixture_text("bolt", name, "layout")


def _fixed(snap: SupplierSnapshot) -> tuple[float, float]:
    """A fixed card's price and yearly fee."""
    assert isinstance(snap.energy, FixedRates)
    return snap.energy.price, snap.energy.yearly_fixed_fee


def _single_rate(taxes: TaxOverlay) -> float:
    """The excise of a card printing one rate for every volume."""
    [(upper, rate)] = taxes.excise_bands
    assert upper is None
    return rate


def test_bolt_fixe_price_and_monthly_fee() -> None:
    snap = bolt.parse_snapshot("bolt_fix", REGION_FLANDERS, _card(_FIX_202609))
    # "Prix mensuel 8,02" c EUR/kWh and "€ 8,99 / mois".
    assert _fixed(snap) == pytest.approx((0.0802, 8.99 * 12))
    assert snap.publication_label == "2026-09"
    assert snap.valid_until == date(2026, 9, 30)
    # "TTC", and no rate stated.
    assert snap.taxes.card_vat_rate is None
    assert snap.taxes.vat_rate == 0.0


@pytest.mark.parametrize(
    "line",
    [
        "Carte Tarifaire x " * 8000,
        "Carte Tarifaire x" + " " * 64000 + "y",
        "Carte tarifaire de consommation x " * 8000,
        "Carte tarifaire de consommation x" + " " * 64000 + "y",
        "Carte tarifaire de consommation x Flandres Gaz Résidentiel" + " " * 64000 + "y",
    ],
    ids=[
        "many headings",
        "a long run of spaces",
        "many headings of one region",
        "a long run of spaces after the product",
        "a long run of spaces after the region",
    ],
)
def test_a_crafted_heading_line_is_read_past_in_time(line: str) -> None:
    """The heading pattern once tried every "Carte Tarifaire" of a line, and
    every place in a run of spaces to end the product's name, each scanning
    the rest of the line again: such a line put in front of the real card
    took a minute or more. The card still reads as it does alone."""
    card = _card(_FIX_202609)
    started = time.monotonic()
    snap = bolt.parse_snapshot("bolt_fix", REGION_FLANDERS, line + "\n" + card)
    assert time.monotonic() - started < 1.0
    assert snap == bolt.parse_snapshot("bolt_fix", REGION_FLANDERS, card)


def test_plenty_fixe_differs_by_its_fee() -> None:
    snap = bolt.parse_snapshot("bolt_plenty_fix", REGION_WALLONIA, _card(_PLENTY_202609))
    # "€ 3,99 / mois".
    assert _fixed(snap) == pytest.approx((0.0802, 3.99 * 12))


@pytest.mark.parametrize(
    ("restated", "price", "refusal"),
    [
        # In €/kWh the price would read a hundredth of itself, in €/MWh ten
        # times itself.
        ("gros (€/kWh)", "0,0802", "price unit '€/kWh'"),
        ("gros (€/MWh)", "80,20", "price unit '€/MWh'"),
        # No unit, where every card states one.
        ("gros", "8,02", "price unit None"),
    ],
)
@pytest.mark.parametrize(
    ("contract", "region", "name"),
    [
        # The legend is printed behind the price on Bolt Fixe, ahead of it
        # on Bolt Plenty Fixe.
        ("bolt_fix", REGION_FLANDERS, _FIX_202609),
        ("bolt_plenty_fix", REGION_WALLONIA, _PLENTY_202609),
    ],
)
def test_fixed_card_stating_another_price_unit_is_refused(
    contract: str, region: str, name: str, restated: str, price: str, refusal: str
) -> None:
    """The fixed price is read as c€/kWh off the legend of its chart, "Gaz
    provenant du marché de gros (c€/kWh)"."""
    text = _card(name)
    assert _fixed(bolt.parse_snapshot(contract, region, text))[0] == pytest.approx(0.0802)
    for printed, other in (
        ("gros (c€/kWh)", restated),
        ("Prix mensuel 8,02", f"Prix mensuel {price}"),
    ):
        assert text.count(printed) == 1
        text = text.replace(printed, other)
    with pytest.raises(ExtractorError, match=refusal):
        bolt.parse_snapshot(contract, region, text)


def test_a_price_unit_past_its_reach_is_no_unit() -> None:
    """The legend is looked for within 300 characters of the price: moved
    to the end of the card it states nothing for it."""
    text = _card(_FIX_202609)
    legend = "Gaz provenant du marché de gros (c€/kWh)\n"
    assert text.count(legend) == 1
    with pytest.raises(ExtractorError, match="price unit None"):
        bolt.parse_snapshot("bolt_fix", REGION_FLANDERS, text.replace(legend, "") + legend)


def test_card_of_the_other_product_is_refused() -> None:
    with pytest.raises(ExtractorError, match="the card is for Bolt Fixe"):
        bolt.parse_snapshot("bolt_plenty_fix", REGION_FLANDERS, _card(_FIX_202609))


# The older two-page template of the fixed cards, January 2025 to March 2026.
_OLDER_FIX = "fix_res_ng_fr_202511.pdf"
_OLDER_PLENTY = "plenty_fix_res_ng_fr_202603.pdf"


@pytest.mark.parametrize(
    ("contract", "name", "month", "price", "fee"),
    [
        # "Coût de l'énergie Simple c€4,62/kWh", "Abonnement €10,99/mois".
        ("bolt_fix", _OLDER_FIX, "2025-11", 0.0462, 10.99),
        # March's card is for "01/03/2026-13/03/2026", "€5,99/mois".
        ("bolt_plenty_fix", _OLDER_PLENTY, "2026-03", 0.0457, 5.99),
    ],
)
def test_an_older_fixed_card_is_read_whole(
    contract: str, name: str, month: str, price: float, fee: float
) -> None:
    """The fixed cards up to March 2026 are a two-page layout with another
    title, the levies before the network table and footnote stars on the
    excise and connection rows. They were refused as having no title; each
    prints its own year's network table, so it is read whole."""
    text = _card(name)
    for region in (REGION_FLANDERS, REGION_WALLONIA, REGION_BRUSSELS):
        snap = bolt.parse_snapshot(contract, region, text)
        assert _fixed(snap) == pytest.approx((price, fee * 12))
        assert snap.publication_label == month
        assert _single_rate(snap.taxes) == pytest.approx(0.008724)
        assert snap.taxes.energy_contribution == pytest.approx(0.001058)
        assert snap.taxes.connection_fee == (
            pytest.approx(0.000075) if region == REGION_WALLONIA else 0.0
        )
    flanders = bolt.parse_snapshot(contract, REGION_FLANDERS, text)
    assert set(flanders.dsos) == FLUVIUS_KEYS
    brussels = bolt.parse_snapshot(contract, REGION_BRUSSELS, text)
    assert brussels.taxes.osp_by_caliber is not None
    assert len(brussels.taxes.osp_by_caliber) == 8


@pytest.mark.parametrize(
    ("name", "month", "price"),
    [
        # January to May 2025: the formula table's heading "(€/MWh - HTVA)"
        # ends the line of the energy contribution's values.
        ("fix_res_ng_fr_202505.pdf", "2025-05", 0.0498),
        # June and July 2025 also print the price without its slash,
        # "Coût de l'énergie Simple c€5,32kWh".
        ("fix_res_ng_fr_202506.pdf", "2025-06", 0.0532),
    ],
)
def test_the_older_fixed_cards_of_2025_are_read(name: str, month: str, price: float) -> None:
    """Both were refused, the price or the contribution row not found, which
    left a household signed on them without its signing card."""
    text = _card(name)
    for region in (REGION_FLANDERS, REGION_WALLONIA, REGION_BRUSSELS):
        snap = bolt.parse_snapshot("bolt_fix", region, text)
        assert _fixed(snap) == pytest.approx((price, 10.99 * 12))
        assert snap.publication_label == month
        # The table prints 0,0572 where its footnote gives 0,8724 and 0,9532;
        # the law's rate is billed for these months.
        assert _single_rate(snap.taxes) == pytest.approx(0.000572)
        assert snap.taxes.energy_contribution == pytest.approx(0.001058)
        assert snap.taxes.connection_fee == (
            pytest.approx(0.000075) if region == REGION_WALLONIA else 0.0
        )
    flanders = bolt.parse_snapshot("bolt_fix", REGION_FLANDERS, text)
    assert set(flanders.dsos) == FLUVIUS_KEYS
    antwerpen = flanders.dsos["fluvius_antwerpen"]
    assert antwerpen.tiers["t1"].proportional == pytest.approx(0.021)
    assert antwerpen.metering_per_year == pytest.approx(18.56)


def test_the_older_table_is_of_its_own_year() -> None:
    """November 2025's card prints 2025's Antwerpen rates, "2,10 14,24 0,87
    75,60 0,1654 18,56", and March 2026's the 2026 ones the April card
    prints, "2,257 15,68 0,905 83,22 0,1654 18,92"."""
    november = bolt.parse_snapshot("bolt_fix", REGION_FLANDERS, _card(_OLDER_FIX)).dsos
    march = bolt.parse_snapshot("bolt_plenty_fix", REGION_FLANDERS, _card(_OLDER_PLENTY)).dsos
    for dsos, (prop, fixed, metering) in (
        (november, (0.021, 14.24, 18.56)),
        (march, (0.02257, 15.68, 18.92)),
    ):
        antwerpen = dsos["fluvius_antwerpen"]
        assert antwerpen.tiers["t1"].proportional == pytest.approx(prop)
        assert antwerpen.tiers["t1"].fixed_per_year == pytest.approx(fixed)
        assert antwerpen.metering_per_year == pytest.approx(metering)


def test_an_older_card_is_held_to_its_product() -> None:
    text = _card(_OLDER_FIX)
    with pytest.raises(ExtractorError, match="the card is for Bolt Fixe"):
        bolt.parse_snapshot("bolt_plenty_fix", REGION_FLANDERS, text)
    # Version 10 of the variable cards is the same layout, titled January
    # 2025, and its table is that year's: not read.
    variable = text.replace("Bolt Fixe - gaz", "Bolt Variable - gaz", 1)
    with pytest.raises(ExtractorError, match="older variable card is not read"):
        bolt.parse_snapshot("bolt_variable", REGION_FLANDERS, variable)
    with pytest.raises(ExtractorError, match="levy row"):
        bolt.parse_snapshot(
            "bolt_fix", REGION_FLANDERS, text.replace("Accise fédérale **", "Accise", 1)
        )


@pytest.mark.parametrize(
    ("day", "price", "suffix"),
    [
        (date(2026, 3, 13), 0.0457, "202603"),
        (date(2026, 3, 14), 0.0642, "202603_2"),
    ],
)
async def test_the_day_signed_picks_march_2026_s_card(day: date, price: float, suffix: str) -> None:
    """Bolt split March 2026 in two fixed cards, "01/03/2026-13/03/2026"
    under the month's name and "14/03/2026-31/03/2026" under "_2": a
    household naming the day it signed is billed that day's."""
    cards = {
        "plenty_fix_res_ng_fr_202603.pdf": _OLDER_PLENTY,
        "plenty_fix_res_ng_fr_202603_2.pdf": "plenty_fix_res_ng_fr_202603_2.pdf",
    }

    async def read(_session: Any, url: str, **_kwargs: Any) -> str:
        name = url.rsplit("/", 1)[1]
        if name not in cards:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        return _card(cards[name])

    with patch.object(bolt, "fetch_pdf_text_layout", AsyncMock(side_effect=read)):
        snap = await bolt.fetch_on_day(AsyncMock(), "bolt_plenty_fix", REGION_WALLONIA, day)
        assert snap is not None
        assert _fixed(snap) == pytest.approx((price, 5.99 * 12))
        assert snap.publication_label == "2026-03"
        assert snap.source_url.endswith(f"plenty_fix_res_ng_fr_{suffix}.pdf")
        # A day the first card is not for, with no second card, has none.
        del cards["plenty_fix_res_ng_fr_202603_2.pdf"]
        assert (
            await bolt.fetch_on_day(
                AsyncMock(), "bolt_plenty_fix", REGION_WALLONIA, date(2026, 3, 20)
            )
            is None
        )


async def test_a_past_month_reissued_is_the_card_of_its_last_day() -> None:
    """March 2026 without a day signed: the card in force as the month
    ended, the one ``fetch`` read then, and what the 31st gives."""
    cards = {
        "plenty_fix_res_ng_fr_202603.pdf": _OLDER_PLENTY,
        "plenty_fix_res_ng_fr_202603_2.pdf": "plenty_fix_res_ng_fr_202603_2.pdf",
    }

    async def read(_session: Any, url: str, **_kwargs: Any) -> str:
        return _card(cards[url.rsplit("/", 1)[1]])

    asked = AsyncMock(), "bolt_plenty_fix", REGION_WALLONIA
    with patch.object(bolt, "fetch_pdf_text_layout", AsyncMock(side_effect=read)):
        snap = await bolt.fetch_for_month(*asked, date(2026, 3, 1))
        assert snap is not None
        assert snap.source_url.endswith("plenty_fix_res_ng_fr_202603_2.pdf")
        assert _fixed(snap) == pytest.approx((0.0642, 5.99 * 12))
        assert snap.publication_label == "2026-03"
        assert snap == await bolt.fetch_on_day(*asked, date(2026, 3, 31))


def test_flanders_table_skips_the_old_fluvius_rows() -> None:
    snap = bolt.parse_snapshot("bolt_fix", REGION_FLANDERS, _card(_FIX_202609))
    assert set(snap.dsos) == FLUVIUS_KEYS
    # "Fluvius Antwerpen 2,257 15,68 0,905 83,22 0,1654 18,92": proportional
    # before fixed within each tier.
    antwerpen = snap.dsos[DSO_FLUVIUS_ANTWERPEN]
    assert antwerpen.tiers[TIER_T1].proportional == pytest.approx(0.02257)
    assert antwerpen.tiers[TIER_T1].fixed_per_year == pytest.approx(15.68)
    assert antwerpen.tiers[TIER_T2].proportional == pytest.approx(0.00905)
    assert antwerpen.tiers[TIER_T2].fixed_per_year == pytest.approx(83.22)
    assert antwerpen.transport == pytest.approx(0.001654)
    assert antwerpen.metering_per_year == pytest.approx(18.92)
    # "Fluvius-West 2,695 19,03 1,055 101,02 ...", not the leftover
    # "Fluvius (Gaselwest) - - - - 0,1654 -" row above it.
    west = snap.dsos[DSO_FLUVIUS_WEST]
    assert west.tiers[TIER_T1].proportional == pytest.approx(0.02695)
    assert west.tiers[TIER_T2].fixed_per_year == pytest.approx(101.02)


def test_wallonia_table_as_printed() -> None:
    """Bolt's ORES and RESA mid-tier terms differ from the 2026 grid (4,289,
    2,206 and 2,529); the card is read as printed."""
    snap = bolt.parse_snapshot("bolt_fix", REGION_WALLONIA, _card(_FIX_202609))
    assert set(snap.dsos) == {DSO_ORES, DSO_RESA}
    # "ORES (Namur) 4,198 31,91 2,115 140,93 0,1654 -" on all five rows.
    ores = snap.dsos[DSO_ORES]
    assert ores.tiers[TIER_T1].proportional == pytest.approx(0.04198)
    assert ores.tiers[TIER_T1].fixed_per_year == pytest.approx(31.91)
    assert ores.tiers[TIER_T2].proportional == pytest.approx(0.02115)
    assert ores.tiers[TIER_T2].fixed_per_year == pytest.approx(140.93)
    assert ores.transport == pytest.approx(0.001654)
    assert ores.metering_per_year == 0.0
    # "TECTEO RESA 4,640 34,59 2,259 122,05 0,1654 -"
    resa = snap.dsos[DSO_RESA]
    assert resa.tiers[TIER_T1].proportional == pytest.approx(0.0464)
    assert resa.tiers[TIER_T1].fixed_per_year == pytest.approx(34.59)
    assert resa.tiers[TIER_T2].proportional == pytest.approx(0.02259)
    assert resa.tiers[TIER_T2].fixed_per_year == pytest.approx(122.05)


def test_walloon_levies() -> None:
    taxes = bolt.parse_snapshot("bolt_fix", REGION_WALLONIA, _card(_FIX_202609)).taxes
    # "Accise fédérale (c€/kWh) 1,09286 1,09286 1,09286": one rate, no band.
    assert _single_rate(taxes) == pytest.approx(0.0109286)
    # "Contribution sur l'énergie (c€/kWh) 2 - - -"
    assert taxes.energy_contribution == 0.0
    # "Redevance de raccordement (c€/kWh) 3 - 0,00750 -"
    assert taxes.connection_fee == pytest.approx(0.0000750)
    assert taxes.osp_by_caliber is None


def test_brussels_row_and_levy_table() -> None:
    snap = bolt.parse_snapshot("bolt_fix", REGION_BRUSSELS, _card(_FIX_202609))
    # "SIBELGA 1,990 15,90 1,447 43,07 0,165 24,95"
    sibelga = snap.dsos[DSO_SIBELGA]
    assert sibelga.tiers[TIER_T1].proportional == pytest.approx(0.0199)
    assert sibelga.tiers[TIER_T1].fixed_per_year == pytest.approx(15.90)
    assert sibelga.tiers[TIER_T2].proportional == pytest.approx(0.01447)
    assert sibelga.tiers[TIER_T2].fixed_per_year == pytest.approx(43.07)
    assert sibelga.transport == pytest.approx(0.00165)
    assert sibelga.metering_per_year == pytest.approx(24.95)
    assert snap.taxes.connection_fee == 0.0
    # Eight rows, none above 160 m3/h; 12,54 where the ordinance's table and
    # the other cards say 12,59.
    assert snap.taxes.osp_by_caliber == pytest.approx(
        {
            "q10_le5000": 3.56,
            "q10_gt5000": 12.54,
            "q16": 30.40,
            "q25": 75.18,
            "q40": 150.35,
            "q65": 376.00,
            "q100": 522.79,
            "q160": 671.36,
        }
    )


def test_august_card_spells_its_month_aout_and_prints_the_old_levies() -> None:
    snap = bolt.parse_snapshot("bolt_fix", REGION_FLANDERS, _card(_FIX_202608))
    assert snap.publication_label == "2026-08"
    assert snap.valid_until == date(2026, 8, 31)
    assert _fixed(snap) == pytest.approx((0.0731, 8.99 * 12))
    # Still the rates before 1 August: excise 0,8724, contribution 0,1058.
    assert _single_rate(snap.taxes) == pytest.approx(0.008724)
    assert snap.taxes.energy_contribution == pytest.approx(0.001058)


def test_levy_row_missing_a_value_fails_loud() -> None:
    """The footnote digit must not slide into the Flanders column."""
    text = _card(_FIX_202609).replace(
        "Contribution sur l'énergie (c€/kWh) 2\n -\n -\n -",
        "Contribution sur l'énergie (c€/kWh) 2\n -\n -",
    )
    for region in (REGION_FLANDERS, REGION_WALLONIA):
        with pytest.raises(ExtractorError, match="Contribution"):
            bolt.parse_snapshot("bolt_fix", region, text)


def test_june_card_without_flanders_reads_wallonia_and_brussels() -> None:
    """Version 12 prints no Fluvius rows, and its levy rows hold two values,
    Wallonia's and Brussels'. Its formula is read as printed; its printed
    price, 5,16, is version 11's formula at the same TTF; its own formula
    gives 5,60, 8,6% more, which the formula check allows the cards titled
    June 2026."""
    text = _card(_VAR_12)
    with pytest.raises(ExtractorError, match="DSO rows not found"):
        bolt.parse_snapshot("bolt_variable", REGION_FLANDERS, text)
    for region in (REGION_WALLONIA, REGION_BRUSSELS):
        snap = bolt.parse_snapshot("bolt_variable", region, text)
        assert snap.publication_label == "2026-06"
        assert _indexed(snap).formula == "TTF * 1,09 + 10,90"
        assert _indexed(snap).yearly_fixed_fee == pytest.approx(10.99 * 12)
        # "Accise fédérale (c€/kWh) 0,8724 0,8724", "Contribution sur
        # l'énergie (c€/kWh) 2 0,1058 0,1058"
        assert _single_rate(snap.taxes) == pytest.approx(0.008724)
        assert snap.taxes.energy_contribution == pytest.approx(0.001058)
    # "Redevance de raccordement (c€/kWh) 3 0,00750 -"
    wallonia = bolt.parse_snapshot("bolt_variable", REGION_WALLONIA, text)
    assert wallonia.taxes.connection_fee == pytest.approx(0.0000750)
    assert sorted(wallonia.dsos) == [DSO_ORES, DSO_RESA]


def test_registered_products() -> None:
    kinds = {c.id: c.kind for c in bolt.EXTRACTOR.contracts}
    assert kinds == {
        "bolt_fix": "fixed",
        "bolt_plenty_fix": "fixed",
        "bolt_variable": "indexed",
        "bolt_variable_online": "indexed",
        "bolt_plenty_variable": "indexed",
        "bolt_plenty_variable_online": "indexed",
    }
    assert {c.regions for c in bolt.EXTRACTOR.contracts} == {frozenset(REGIONS)}
    assert bolt.EXTRACTOR.fetch_index is not None


async def test_fetch_takes_the_card_the_listing_links() -> None:
    text = _card(_PLENTY_202609)
    with (
        patch.object(
            bolt, "fetch_text", AsyncMock(return_value=fixture_page("bolt", "listing_fr.html"))
        ),
        patch.object(bolt, "fetch_pdf_text_layout", AsyncMock(return_value=text)) as fetched,
    ):
        snap = await bolt.fetch(AsyncMock(), "bolt_plenty_fix", REGION_BRUSSELS)
    url = "https://files.boltenergie.be/pricelists/fix/plenty_fix_res_ng_fr_202609.pdf"
    assert fetched.call_args.args[1] == url
    assert snap.source_url == url


async def test_probe_heads_the_linked_card() -> None:
    with (
        patch.object(
            bolt, "fetch_text", AsyncMock(return_value=fixture_page("bolt", "listing_fr.html"))
        ),
        patch.object(
            bolt, "head_freshness_key", AsyncMock(return_value="Mon, 14 Sep 2026")
        ) as head,
    ):
        assert await bolt.probe(AsyncMock(), "bolt_fix", REGION_FLANDERS) == "Mon, 14 Sep 2026"
    assert head.call_args.args[1] == (
        "https://files.boltenergie.be/pricelists/fix/fix_res_ng_fr_202609.pdf"
    )


_FIX_FILES = "https://files.boltenergie.be/pricelists/fix/"
_VAR_FILES = "https://files.boltenergie.be/pricelists/var/"


@pytest.mark.parametrize(
    ("linked", "current"),
    [
        # Both cards of the month linked, then the second alone.
        (("202609", "202609_2"), "202609_2"),
        (("202609_2",), "202609_2"),
        (("202609_3", "202609_2"), "202609_3"),
        # The newest month, whatever an earlier one was reissued as.
        (("202608_2", "202609"), "202609"),
    ],
)
async def test_a_fixed_card_reissued_within_its_month_is_the_current_one(
    linked: tuple[str, ...], current: str
) -> None:
    """Bolt filed the second card of March 2026 under the month with "_2".
    Linked so, it was no card to the listing's pattern: the first card
    stayed the current one, or the listing was read as linking none."""
    listing = "".join(
        f'<a href="{_FIX_FILES}plenty_fix_res_ng_fr_{suffix}.pdf">Plenty Fixe</a>'
        for suffix in linked
    )
    url = f"{_FIX_FILES}plenty_fix_res_ng_fr_{current}.pdf"
    text = _card(_PLENTY_202609)
    with (
        patch.object(bolt, "fetch_text", AsyncMock(return_value=listing)),
        patch.object(bolt, "fetch_pdf_text_layout", AsyncMock(return_value=text)) as fetched,
        patch.object(bolt, "head_freshness_key", AsyncMock(return_value="stamp")) as head,
    ):
        snap = await bolt.fetch(AsyncMock(), "bolt_plenty_fix", REGION_BRUSSELS)
        assert await bolt.probe(AsyncMock(), "bolt_plenty_fix", REGION_BRUSSELS) == "stamp"
    assert fetched.call_args.args[1] == url
    assert snap.source_url == url
    assert head.call_args.args[1] == url


async def test_a_variable_version_takes_no_reissue() -> None:
    """A version is a number alone: a name with another after it is not
    read as version 13 reissued, nor as version 132."""
    listing = "".join(
        f'<a href="{_VAR_FILES}bolt_res_ng_fr_{version}.pdf">Bolt Variable</a>'
        for version in ("13", "13_2")
    )
    with (
        patch.object(bolt, "fetch_text", AsyncMock(return_value=listing)),
        patch.object(bolt, "head_freshness_key", AsyncMock(return_value="stamp")) as head,
    ):
        await bolt.probe(AsyncMock(), "bolt_variable", REGION_FLANDERS)
    assert head.call_args.args[1] == f"{_VAR_FILES}bolt_res_ng_fr_13.pdf"


_CDN = "https://cdn.prod.backend.boltenergie.be/pdf/bolt/pricelists/2026/"
_LISTING_202612 = "listing_fr_20261218.html"


@pytest.mark.parametrize(
    ("contract", "region", "name"),
    [
        # Plenty is linked under each region.
        ("bolt_plenty_fix", REGION_BRUSSELS, "plenty_fix_res_ng_fr_bru_20261201.pdf"),
        ("bolt_plenty_variable", REGION_WALLONIA, "plenty_res_ng_fr_wal_20261201.pdf"),
        # Bolt's own products under Flanders alone.
        ("bolt_fix", REGION_WALLONIA, "fix_res_ng_fr_vlg_20261201.pdf"),
        ("bolt_variable_online", REGION_BRUSSELS, "online_res_ng_fr_vlg_20261201.pdf"),
        ("bolt_variable", REGION_FLANDERS, "bolt_res_ng_fr_vlg_20261201.pdf"),
    ],
)
async def test_probe_heads_the_card_the_listing_links_on_the_cdn(
    contract: str, region: str, name: str
) -> None:
    """From 18 December 2026 the listing links no card on
    files.boltenergie.be, only on the CDN: Plenty under each region and
    Bolt's own products under Flanders."""
    with (
        patch.object(
            bolt, "fetch_text", AsyncMock(return_value=fixture_page("bolt", _LISTING_202612))
        ),
        patch.object(bolt, "head_freshness_key", AsyncMock(return_value="stamp")) as head,
    ):
        assert await bolt.probe(AsyncMock(), contract, region) == "stamp"
    assert head.call_args.args[1] == _CDN + name


async def test_fetch_reads_the_cdn_card() -> None:
    with (
        patch.object(
            bolt, "fetch_text", AsyncMock(return_value=fixture_page("bolt", _LISTING_202612))
        ),
        patch.object(
            bolt, "fetch_pdf_text_layout", AsyncMock(return_value=_card(_PLENTY_202609))
        ) as fetched,
    ):
        snap = await bolt.fetch(AsyncMock(), "bolt_plenty_fix", REGION_WALLONIA)
    url = _CDN + "plenty_fix_res_ng_fr_wal_20261201.pdf"
    assert fetched.call_args.args[1] == url
    assert snap.source_url == url


@pytest.mark.parametrize(
    ("now", "stamp"),
    [
        # 23:30 UTC on 31 December is already 1 January in Belgium.
        (datetime(2026, 12, 31, 22, 59, tzinfo=UTC), "20261201"),
        (datetime(2026, 12, 31, 23, 30, tzinfo=UTC), "20270101"),
    ],
)
async def test_fetch_takes_no_cdn_card_ahead_of_its_day(now: datetime, stamp: str) -> None:
    """A card linked before the day its name dates it by is not in force
    yet, for a variable card as for a fixed one."""
    listing = "".join(
        f'<a href="{_CDN}bolt_res_ng_fr_vlg_{day}.pdf">' for day in ("20261201", "20270101")
    )
    with (
        freeze_time(now),
        patch.object(bolt, "fetch_text", AsyncMock(return_value=listing)),
        patch.object(bolt, "head_freshness_key", AsyncMock(return_value="x")) as head,
    ):
        await bolt.probe(AsyncMock(), "bolt_variable", REGION_FLANDERS)
    assert head.call_args.args[1] == f"{_CDN}bolt_res_ng_fr_vlg_{stamp}.pdf"


@freeze_time("2027-01-05 12:00:00+01:00")
async def test_january_2027_is_read_off_the_flemish_card_in_flanders_alone() -> None:
    """The first card of one region, linked beside December's: the current
    card and the month's in Flanders. Wallonia is offered the same card, the
    one linked, and has none of its own."""
    listing = "".join(
        f'<a href="{_CDN}online_res_ng_fr_vlg_{day}.pdf">' for day in ("20261201", "20270101")
    )
    with (
        patch.object(bolt, "fetch_text", AsyncMock(return_value=listing)),
        patch.object(
            bolt,
            "fetch_pdf_text",
            AsyncMock(return_value=fixture_text("bolt", _ONLINE_202701, "plain")),
        ),
        patch.object(bolt, "fetch_pdf_text_layout", AsyncMock(return_value=_card(_ONLINE_202701))),
    ):
        current = await bolt.fetch(AsyncMock(), "bolt_variable_online", REGION_FLANDERS)
        month = await bolt.fetch_for_month(
            AsyncMock(), "bolt_variable_online", REGION_FLANDERS, date(2027, 1, 1)
        )
        signed = await bolt.fetch_on_day(
            AsyncMock(), "bolt_variable_online", REGION_FLANDERS, date(2027, 1, 3)
        )
        with pytest.raises(CardNotListedError, match="the card is for flanders, not wallonia"):
            await bolt.fetch(AsyncMock(), "bolt_variable_online", REGION_WALLONIA)
        walloon = await bolt.fetch_for_month(
            AsyncMock(), "bolt_variable_online", REGION_WALLONIA, date(2027, 1, 1)
        )
    assert current.source_url == f"{_CDN}online_res_ng_fr_vlg_20270101.pdf"
    assert current.publication_label == "2027-01"
    assert month == signed == current
    assert walloon is None


async def test_a_cdn_card_linked_only_ahead_of_its_day_is_no_current_card() -> None:
    # A card not listed yet, which is a card missing, not a layout changed.
    listing = f'<a href="{_CDN}bolt_res_ng_fr_vlg_20270101.pdf">'
    with (
        freeze_time(datetime(2026, 12, 20, 12, tzinfo=UTC)),
        patch.object(bolt, "fetch_text", AsyncMock(return_value=listing)),
        patch.object(bolt, "fetch_pdf_text_layout", AsyncMock()) as fetched,
        pytest.raises(CardNotListedError, match="bolt gas card is linked from 2027-01-01"),
    ):
        await bolt.fetch(AsyncMock(), "bolt_variable", REGION_FLANDERS)
    fetched.assert_not_called()


async def test_a_listing_linking_no_card_at_all_is_a_layout_changed() -> None:
    with (
        patch.object(bolt, "fetch_text", AsyncMock(return_value="<html></html>")),
        pytest.raises(ExtractorError, match="links no bolt gas card") as raised,
    ):
        await bolt.fetch(AsyncMock(), "bolt_variable", REGION_FLANDERS)
    assert not isinstance(raised.value, CardNotListedError)


def test_a_cdn_link_is_the_newest_of_its_region_and_dated_by_a_real_day() -> None:
    listing = "".join(
        f'<a href="{_CDN}fix_res_ng_fr_{name}.pdf">'
        for name in ("vlg_20270101", "bru_20261201", "bru_20261399", "wal_2026120")
    )
    contract = bolt._CONTRACTS_BY_ID["bolt_fix"]
    assert bolt._cdn_card(listing, contract, REGION_BRUSSELS) == (
        _CDN + "fix_res_ng_fr_bru_20261201.pdf",
        date(2026, 12, 1),
    )
    # No link of Wallonia's own: the newest of another region.
    assert bolt._cdn_card(listing, contract, REGION_WALLONIA) == (
        _CDN + "fix_res_ng_fr_vlg_20270101.pdf",
        date(2027, 1, 1),
    )
    # Dated by a day: the January card is not yet in force on 31 December.
    assert bolt._cdn_card(listing, contract, REGION_WALLONIA, date(2026, 12, 31)) == (
        _CDN + "fix_res_ng_fr_bru_20261201.pdf",
        date(2026, 12, 1),
    )
    assert bolt._cdn_card(listing, contract, REGION_WALLONIA, date(2026, 11, 30)) is None
    assert (
        bolt._cdn_card(listing, bolt._CONTRACTS_BY_ID["bolt_plenty_fix"], REGION_WALLONIA) is None
    )


async def test_a_month_of_files_boltenergie_reads_there_whatever_the_listing() -> None:
    """The listing names no version any more: the walk starts at the last
    one filed there, and the fixed month is read by its name."""
    snap, titles, layout = await _variable_month(
        {14: _VAR_14, 13: _VAR_13}, date(2026, 9, 1), _LISTING_202612
    )
    assert snap is not None and snap.publication_label == "2026-09"
    assert [c.args[1] for c in titles.call_args_list] == [_VAR_URL.format(14), _VAR_URL.format(13)]
    assert layout.call_args.args[1] == _VAR_URL.format(13)
    with (
        patch.object(
            bolt, "fetch_text", AsyncMock(return_value=fixture_page("bolt", _LISTING_202612))
        ),
        patch.object(
            bolt, "fetch_pdf_text_layout", AsyncMock(return_value=_card(_FIX_202609))
        ) as fetched,
    ):
        fixed = await bolt.fetch_for_month(
            AsyncMock(), "bolt_fix", REGION_FLANDERS, date(2026, 9, 1)
        )
    assert fixed is not None
    assert fetched.call_args.args[1] == f"{_FIX_FILES}fix_res_ng_fr_202609.pdf"


async def _on_the_cdn(
    contract: str, stamp: str, ask: date, *, titled: str = _VAR_13
) -> tuple[SupplierSnapshot | None, AsyncMock]:
    """The card of ``ask``, a month where it is a 1st and a day otherwise,
    where the CDN alone serves it: from September 2026, as if
    files.boltenergie.be stopped at August, with the listing linking the
    cards dated ``stamp``, one or several joined by commas."""
    slug = bolt._CONTRACTS_BY_ID[contract].slug
    listing = "".join(
        f'<a href="{_CDN}{slug}_res_ng_fr_vlg_{one}.pdf">' for one in stamp.split(",")
    )
    card = _FIX_202609 if contract == "bolt_fix" else titled
    layout = AsyncMock(return_value=_card(card))
    with (
        patch.object(bolt, "_FILES_LAST_MONTH", date(2026, 8, 1)),
        patch.object(bolt, "fetch_text", AsyncMock(return_value=listing)),
        patch.object(
            bolt, "fetch_pdf_text", AsyncMock(return_value=fixture_text("bolt", card, "plain"))
        ),
        patch.object(bolt, "fetch_pdf_text_layout", layout),
    ):
        if ask.day == 1:
            snap = await bolt.fetch_for_month(AsyncMock(), contract, REGION_WALLONIA, ask)
        else:
            snap = await bolt.fetch_on_day(AsyncMock(), contract, REGION_WALLONIA, ask)
    return snap, layout


@pytest.mark.parametrize(
    ("stamp", "ask", "read"),
    [
        # The month's card, at the end of the month and on a day of it.
        ("20260901", date(2026, 9, 1), True),
        ("20260901", date(2026, 9, 9), True),
        # Reissued on the 14th: an earlier day was on a card no one serves.
        ("20260914", date(2026, 9, 10), False),
        ("20260914", date(2026, 9, 20), True),
        # The next month's card is no card of this one, unless this one's
        # is linked beside it.
        ("20261001", date(2026, 9, 1), False),
        ("20260901,20261001", date(2026, 9, 1), True),
        ("20260901,20261001", date(2026, 9, 30), True),
    ],
)
async def test_a_fixed_card_past_files_boltenergie_is_the_current_one_of_its_month(
    stamp: str, ask: date, read: bool
) -> None:
    snap, layout = await _on_the_cdn("bolt_fix", stamp, ask)
    if read:
        assert snap is not None and snap.publication_label == "2026-09"
        assert snap.source_url == f"{_CDN}fix_res_ng_fr_vlg_{stamp.split(',')[0]}.pdf"
    else:
        assert snap is None
        layout.assert_not_called()


@pytest.mark.parametrize(
    ("titled", "stamp", "ask", "read"),
    [
        # Titled September: in force in September and on a day of it.
        (_VAR_13, "20260901", date(2026, 9, 1), True),
        (_VAR_13, "20260901", date(2026, 9, 9), True),
        # Titled October: September's card was another, the archive's.
        (_VAR_14, "20260901", date(2026, 9, 1), False),
        (_VAR_14, "20260901", date(2026, 9, 9), False),
        # Dated the 15th: a day before it was on a card no one serves.
        (_VAR_13, "20260915", date(2026, 9, 9), False),
        (_VAR_13, "20260915", date(2026, 9, 20), True),
        # Dated in an earlier month and not replaced since.
        (_VAR_13, "20260801", date(2026, 9, 9), True),
        # Titled September and still current in October, as June 2026's card
        # was through July and August.
        (_VAR_13, "20260901", date(2026, 10, 1), True),
        (_VAR_13, "20260901", date(2026, 10, 20), True),
    ],
)
async def test_a_variable_card_past_files_boltenergie_is_the_current_one_while_in_force(
    titled: str, stamp: str, ask: date, read: bool
) -> None:
    snap, layout = await _on_the_cdn("bolt_variable", stamp, ask, titled=titled)
    if read:
        assert snap is not None
        assert snap.source_url == f"{_CDN}bolt_res_ng_fr_vlg_{stamp}.pdf"
    else:
        assert snap is None
        layout.assert_not_called()


@pytest.mark.parametrize(
    ("ask", "source"),
    [
        # From the CDN card's date on, its card, the month's at its end
        # too; before it, the old host's.
        (date(2026, 9, 20), f"{_CDN}fix_res_ng_fr_vlg_20260914.pdf"),
        (date(2026, 9, 1), f"{_CDN}fix_res_ng_fr_vlg_20260914.pdf"),
        (date(2026, 9, 10), f"{_FIX_FILES}fix_res_ng_fr_202609.pdf"),
    ],
)
async def test_the_month_the_listing_moved_asks_the_cdn_then_files_boltenergie(
    ask: date, source: str
) -> None:
    """The listing moved on 18 December 2026, within the last month
    files.boltenergie.be holds: a card the CDN dates by then is in force,
    and the old host's otherwise. Here as if that month were September."""
    listing = f'<a href="{_CDN}fix_res_ng_fr_vlg_20260914.pdf">'
    with (
        patch.object(bolt, "_FILES_LAST_MONTH", date(2026, 9, 1)),
        patch.object(bolt, "fetch_text", AsyncMock(return_value=listing)),
        patch.object(bolt, "fetch_pdf_text_layout", AsyncMock(return_value=_card(_FIX_202609))),
    ):
        if ask.day == 1:
            snap = await bolt.fetch_for_month(AsyncMock(), "bolt_fix", REGION_WALLONIA, ask)
        else:
            snap = await bolt.fetch_on_day(AsyncMock(), "bolt_fix", REGION_WALLONIA, ask)
    assert snap is not None and snap.source_url == source


async def test_a_cdn_card_of_another_month_leaves_the_month_to_files_boltenergie() -> None:
    """A card the CDN dates in the month that names another month, as one
    put up at its end for the next might, is no card of the month: the old
    host's is read after it."""
    cdn = f"{_CDN}fix_res_ng_fr_vlg_20260930.pdf"
    files = f"{_FIX_FILES}fix_res_ng_fr_202609.pdf"

    async def layout(session: object, url: str, **_kw: object) -> str:
        return _card({cdn: _FIX_202608, files: _FIX_202609}[url])

    with (
        patch.object(bolt, "_FILES_LAST_MONTH", date(2026, 9, 1)),
        patch.object(bolt, "fetch_text", AsyncMock(return_value=f'<a href="{cdn}">')),
        patch.object(bolt, "fetch_pdf_text_layout", AsyncMock(side_effect=layout)),
    ):
        snap = await bolt.fetch_on_day(AsyncMock(), "bolt_fix", REGION_WALLONIA, date(2026, 9, 30))
    assert snap is not None
    assert (snap.source_url, snap.publication_label) == (files, "2026-09")


@pytest.mark.parametrize(
    ("now", "stamp", "read"),
    [
        # September's card is not up yet: it comes dated the 1st.
        (datetime(2026, 9, 3, 9, tzinfo=_BELGIUM), "20260801", False),
        (datetime(2026, 9, 4, 9, tzinfo=_BELGIUM), "20260901", True),
        # None came in September: the one before was in force all along,
        # which is known once the month is over in Belgium.
        (datetime(2026, 9, 30, 21, 30, tzinfo=UTC), "20260801", False),
        (datetime(2026, 9, 30, 22, 30, tzinfo=UTC), "20260801", True),
    ],
    ids=["not up yet", "up", "last evening", "month over"],
)
async def test_a_variable_card_of_the_month_before_settles_no_day_of_a_running_month(
    now: datetime, stamp: str, read: bool
) -> None:
    """Supply began on 2 September. Asked the day after, the card linked was
    the one before September's, and was kept for good when that one came."""
    titled = _VAR_13 if stamp == "20260901" else _VAR_12
    with freeze_time(now):
        snap, _layout = await _on_the_cdn("bolt_variable", stamp, date(2026, 9, 2), titled=titled)
    assert (snap is not None) is read


@pytest.mark.parametrize(
    ("titled", "source"),
    [
        (_VAR_13, f"{_CDN}bolt_res_ng_fr_vlg_20260901.pdf"),
        # Not in force in the month: the old host's walk answers.
        (_VAR_14, _VAR_URL.format(13)),
    ],
)
async def test_a_variable_month_the_listing_moved_asks_the_cdn_then_the_walk(
    titled: str, source: str
) -> None:
    cdn = f"{_CDN}bolt_res_ng_fr_vlg_20260901.pdf"
    walk = _versions({14: _VAR_14, 13: _VAR_13})

    async def titles(session: object, url: str, **kw: object) -> str:
        if url == cdn:
            return fixture_text("bolt", titled, "plain")
        return str(await walk(session, url, **kw))

    layout = AsyncMock(return_value=_card(_VAR_13))
    with (
        patch.object(bolt, "_FILES_LAST_MONTH", date(2026, 9, 1)),
        patch.object(bolt, "fetch_text", AsyncMock(return_value=f'<a href="{cdn}">')),
        patch.object(bolt, "fetch_pdf_text", AsyncMock(side_effect=titles)),
        patch.object(bolt, "fetch_pdf_text_layout", layout),
    ):
        month = await bolt.fetch_for_month(
            AsyncMock(), "bolt_variable", REGION_WALLONIA, date(2026, 9, 1)
        )
        day = await bolt.fetch_on_day(
            AsyncMock(), "bolt_variable", REGION_WALLONIA, date(2026, 9, 9)
        )
    assert month is not None and month.source_url == source
    assert day is not None and day.source_url == source


async def test_fetch_for_month_builds_the_month_url() -> None:
    with patch.object(
        bolt, "fetch_pdf_text_layout", AsyncMock(return_value=_card(_FIX_202608))
    ) as fetched:
        snap = await bolt.fetch_for_month(
            AsyncMock(), "bolt_fix", REGION_WALLONIA, date(2026, 8, 1)
        )
    assert snap is not None
    assert snap.publication_label == "2026-08"
    assert fetched.call_args.args[1] == (
        "https://files.boltenergie.be/pricelists/fix/fix_res_ng_fr_202608.pdf"
    )


async def test_fetch_for_month_refuses_a_card_for_another_month() -> None:
    with patch.object(bolt, "fetch_pdf_text_layout", AsyncMock(return_value=_card(_FIX_202608))):
        assert (
            await bolt.fetch_for_month(AsyncMock(), "bolt_fix", REGION_WALLONIA, date(2026, 7, 1))
            is None
        )


async def test_fetch_for_month_without_a_card_is_none() -> None:
    with patch.object(
        bolt,
        "fetch_pdf_text_layout",
        AsyncMock(side_effect=ExtractorError("HTTP 404 fetching x")),
    ):
        assert (
            await bolt.fetch_for_month(AsyncMock(), "bolt_fix", REGION_FLANDERS, date(2026, 10, 1))
            is None
        )


async def test_fetch_for_month_raises_on_a_transient_failure() -> None:
    with (
        patch.object(
            bolt,
            "fetch_pdf_text_layout",
            AsyncMock(side_effect=ExtractorError("network error fetching x: TimeoutError")),
        ),
        pytest.raises(ExtractorError),
    ):
        await bolt.fetch_for_month(AsyncMock(), "bolt_fix", REGION_FLANDERS, date(2026, 8, 1))


def _indexed(snap: SupplierSnapshot) -> IndexedRates:
    assert isinstance(snap.energy, IndexedRates)
    return snap.energy


def test_variable_card_formula_reproduces_its_printed_price() -> None:
    snap = bolt.parse_snapshot("bolt_variable", REGION_FLANDERS, _card(_VAR_14))
    energy = _indexed(snap)
    # "Simple 65,38 €/MWh TTF *1,049 + 10,10" (EUR/MWh, HTVA), grossed by 6%.
    assert energy.formula == "TTF *1,049 + 10,10"
    assert energy.index == "TTF"
    assert energy.factor == pytest.approx(1.049 / 1000 * 1.06)
    assert energy.base == pytest.approx(10.10 / 1000 * 1.06)
    assert not energy.settled
    # "Prix mensuel 8,34" is the formula at the 65,38 the card prints.
    assert energy.price == pytest.approx(0.0834)
    assert energy.at(65.38) == pytest.approx(energy.price, abs=0.00005)
    assert snap.publication_label == "2026-10"
    # In force until Bolt publishes the next version.
    assert snap.valid_until is None
    assert snap.taxes.card_vat_rate is None


@pytest.mark.parametrize(
    ("contract", "name", "fee"),
    [
        ("bolt_variable", _VAR_14, 8.99),
        ("bolt_variable_online", "online_res_ng_fr_14.pdf", 5.99),
        ("bolt_plenty_variable", "plenty_res_ng_fr_14.pdf", 3.99),
        ("bolt_plenty_variable_online", "plenty_online_res_ng_fr_14.pdf", 0.99),
    ],
)
def test_variable_products_differ_by_their_fee(contract: str, name: str, fee: float) -> None:
    energy = _indexed(bolt.parse_snapshot(contract, REGION_WALLONIA, _card(name)))
    assert energy.formula == "TTF *1,049 + 10,10"
    assert energy.price == pytest.approx(0.0834)
    assert energy.yearly_fixed_fee == pytest.approx(fee * 12)


def test_variable_card_prints_the_fixed_card_tables() -> None:
    text = _card(_VAR_14)
    flanders = bolt.parse_snapshot("bolt_variable", REGION_FLANDERS, text)
    assert set(flanders.dsos) == FLUVIUS_KEYS
    wallonia = bolt.parse_snapshot("bolt_variable", REGION_WALLONIA, text)
    assert wallonia.dsos[DSO_ORES].tiers[TIER_T1].proportional == pytest.approx(0.04198)
    assert wallonia.taxes.connection_fee == pytest.approx(0.0000750)
    brussels = bolt.parse_snapshot("bolt_variable", REGION_BRUSSELS, text)
    assert brussels.dsos[DSO_SIBELGA].metering_per_year == pytest.approx(24.95)
    assert brussels.taxes.osp_by_caliber is not None
    assert brussels.taxes.osp_by_caliber["q10_gt5000"] == pytest.approx(12.54)
    assert _single_rate(brussels.taxes) == pytest.approx(0.0109286)


def test_variable_card_of_the_other_product_is_refused() -> None:
    with pytest.raises(ExtractorError, match="the card is for Bolt Variable"):
        bolt.parse_snapshot("bolt_variable_online", REGION_FLANDERS, _card(_VAR_14))


@pytest.mark.parametrize(
    ("restated", "refusal"),
    [
        # In c€/kWh, as OCTA+ restated its formulas in November 2026: read as
        # EUR/MWh, the base would be a tenth of what it is.
        ("Formule tarifaire (c€/kWh, HTVA)", "formula unit 'c€/kWh, HTVA'"),
        # Including VAT, the formula would be grossed a second time.
        ("Formule tarifaire (€/MWh, TVAC)", "formula unit '€/MWh, TVAC'"),
        # No unit, where every card states one.
        ("Formule tarifaire", "formula unit None"),
    ],
)
def test_variable_card_stating_another_formula_unit_is_refused(restated: str, refusal: str) -> None:
    text = _card(_VAR_14)
    energy = _indexed(bolt.parse_snapshot("bolt_variable", REGION_FLANDERS, text))
    assert energy.factor == pytest.approx(1.049 / 1000 * 1.06)
    assert energy.base == pytest.approx(10.10 / 1000 * 1.06)
    heading = "Formule tarifaire (€/MWh, HTVA)"
    assert text.count(heading) == 1
    with pytest.raises(ExtractorError, match=refusal):
        bolt.parse_snapshot("bolt_variable", REGION_FLANDERS, text.replace(heading, restated))


@pytest.mark.parametrize(
    "restated",
    [
        # The whole formula in c€/kWh, as OCTA+ restated its own in November
        # 2026, under the heading left as it was.
        "TTF *0,1049 + 1,010",
        # The factor alone ten times off.
        "TTF *10,49 + 10,10",
        "TTF *0,1049 + 10,10",
        # The base with its sign turned.
        "TTF *1,049 - 10,10",
        # The base alone a tenth of itself, as a formula restated in c€/kWh
        # on a TTF in c€/kWh would read, and no base at all.
        "TTF *1,049 + 1,010",
        "TTF *1,049 + 0,00",
    ],
)
def test_variable_card_formula_that_misses_its_printed_price_is_refused(restated: str) -> None:
    """The heading states the formula's unit, which a formula restated
    under it leaves true: at the TTF value printed before it, 65,38, the
    formula has to give back the "Prix mensuel" 8,34."""
    text = _card(_VAR_14)
    printed = "TTF *1,049 + 10,10"
    assert text.count(printed) == 1
    assert _indexed(bolt.parse_snapshot("bolt_variable", REGION_FLANDERS, text)).formula == printed
    with pytest.raises(ExtractorError, match=r"gives .* at TTF 65.38 €/MWh, not the 8.34 printed"):
        bolt.parse_snapshot("bolt_variable", REGION_FLANDERS, text.replace(printed, restated))


@pytest.mark.parametrize("restated", ["TTF *1,049 + 1,010", "TTF *1,049 + 0,00"])
def test_a_base_slip_is_refused_at_a_high_ttf_too(restated: str) -> None:
    """The share a base read a tenth of itself moves the price by shrinks as
    the TTF printed rises: 11,5% at 65,38 and 9,6% at 80,00, where a bound
    of 10% let it through. The same card as it would print at 80,00, (80 x
    1,049 + 10,10) / 10 x 1,06 = 9,97, reads; with its base slipped it is
    refused."""
    text = _card(_VAR_14)
    for printed, at_80 in (("Simple 65,38 €/MWh", "Simple 80,00 €/MWh"), ("8,34", "9,97")):
        assert printed in text
        text = text.replace(printed, at_80)
    snap = bolt.parse_snapshot("bolt_variable", REGION_FLANDERS, text)
    assert _indexed(snap).price == pytest.approx(0.0997)
    with pytest.raises(ExtractorError, match=r"gives .* at TTF 80.0 €/MWh, not the 9.97 printed"):
        bolt.parse_snapshot(
            "bolt_variable", REGION_FLANDERS, text.replace("TTF *1,049 + 10,10", restated)
        )


def test_only_a_june_2026_card_may_miss_its_printed_price_by_more() -> None:
    """Version 12's printed price is version 11's, 8,6% under its own
    formula. The same gap on a card of another month is a card misread."""
    text = _card(_VAR_12)
    assert bolt.parse_snapshot("bolt_variable", REGION_WALLONIA, text).publication_label == (
        "2026-06"
    )
    assert "Juin 2026" in text
    with pytest.raises(ExtractorError, match=r"not the 5\.16 printed"):
        bolt.parse_snapshot(
            "bolt_variable", REGION_WALLONIA, text.replace("Juin 2026", "Juillet 2026")
        )


def test_a_card_of_one_region_is_read_whole() -> None:
    """January 2027's card: "€ 5,99/ mois 10,04 c€/kWh", "7,861 c€/kWh 1,054
    × TTF + 1,190" excluding VAT, 2027's network and the excise alone."""
    snap = bolt.parse_snapshot("bolt_variable_online", REGION_FLANDERS, _card(_ONLINE_202701))
    energy = _indexed(snap)
    assert energy.index == "TTF"
    assert energy.formula == "1,054 × TTF + 1,190"
    assert energy.factor == pytest.approx(1.054 / 1000 * 1.06)
    # In c€/kWh, 11,90 €/MWh.
    assert energy.base == pytest.approx(11.90 / 1000 * 1.06)
    assert energy.price == pytest.approx(0.1004)
    assert energy.at(78.61) == pytest.approx(energy.price, abs=0.00005)
    assert energy.yearly_fixed_fee == pytest.approx(5.99 * 12)
    assert snap.publication_label == "2027-01"
    assert snap.valid_until is None
    assert snap.minimum_fee is None
    assert set(snap.dsos) == FLUVIUS_KEYS
    # "Fluvius Antwerpen 2,218 15,20 0,908 80,69 0,1654 19,59"
    antwerpen = snap.dsos["fluvius_antwerpen"]
    assert antwerpen.tiers[TIER_T1].proportional == pytest.approx(0.02218)
    assert antwerpen.tiers[TIER_T1].fixed_per_year == pytest.approx(15.20)
    assert antwerpen.tiers[TIER_T2].proportional == pytest.approx(0.00908)
    assert antwerpen.tiers[TIER_T2].fixed_per_year == pytest.approx(80.69)
    assert antwerpen.metering_per_year == pytest.approx(19.59)
    assert _single_rate(snap.taxes) == pytest.approx(0.0109286)
    assert snap.taxes.energy_contribution == 0.0
    assert snap.taxes.connection_fee == 0.0


@pytest.mark.parametrize("region", [REGION_WALLONIA, REGION_BRUSSELS])
def test_a_card_of_another_region_is_no_card_of_this_one(region: str) -> None:
    """No layout changed: the listing links no card for the region."""
    with pytest.raises(CardNotListedError, match=f"the card is for flanders, not {region}"):
        bolt.parse_snapshot("bolt_variable_online", region, _card(_ONLINE_202701))


def test_a_card_of_one_region_is_held_to_its_product() -> None:
    with pytest.raises(ExtractorError, match="the card is for Bolt Variable Online"):
        bolt.parse_snapshot("bolt_variable", REGION_FLANDERS, _card(_ONLINE_202701))


def test_a_walloon_card_of_one_region_prints_its_own_levies() -> None:
    """As January's card would read for Wallonia: its networks, and the
    connection fee it has to print."""
    text = _card(_ONLINE_202701)
    network = _card(_VAR_14)
    rows = network[
        network.index("Distribution et transport") : network.index("Taxes et redevances")
    ]
    start, end = text.index("Distribution et transport"), text.index("Taxes et redevances")
    text = (text[:start] + rows + text[end:]).replace("Flandres Gaz", "Wallonie Gaz")
    with pytest.raises(ExtractorError, match="Redevance de raccordement"):
        bolt.parse_snapshot("bolt_variable_online", REGION_WALLONIA, text)
    excise = "Accise fédérale (c€/kWh)"
    assert text.count(excise) == 1
    text = text.replace(excise, f"Redevance de raccordement (c€/kWh)\n 0,00750\n{excise}")
    snap = bolt.parse_snapshot("bolt_variable_online", REGION_WALLONIA, text)
    assert set(snap.dsos) == {DSO_ORES, DSO_RESA}
    assert snap.taxes.connection_fee == pytest.approx(0.0000750)
    assert _single_rate(snap.taxes) == pytest.approx(0.0109286)


def test_a_brussels_card_of_one_region_has_to_print_its_levy_table() -> None:
    """As January's card would read for Brussels."""
    text = _card(_ONLINE_202701)
    earlier = _card(_VAR_14)
    rows = earlier[
        earlier.index("Distribution et transport") : earlier.index("Taxes et redevances")
    ]
    start, end = text.index("Distribution et transport"), text.index("Taxes et redevances")
    text = (text[:start] + rows + text[end:]).replace("Flandres Gaz", "Bruxelles Gaz")
    with pytest.raises(ExtractorError, match="Brussels levy table not found"):
        bolt.parse_snapshot("bolt_variable_online", REGION_BRUSSELS, text)
    levy = earlier[earlier.index("Obligations de service publique") :]
    levy = levy[: levy.index("Informations sur les éléments")]
    heading = "Informations sur les composantes"
    assert text.count(heading) == 1
    text = text.replace(heading, levy + heading)
    snap = bolt.parse_snapshot("bolt_variable_online", REGION_BRUSSELS, text)
    assert set(snap.dsos) == {DSO_SIBELGA}
    assert snap.taxes.osp_by_caliber is not None
    assert len(snap.taxes.osp_by_caliber) == 8
    assert snap.taxes.osp_by_caliber["q10_gt5000"] == pytest.approx(12.54)


def test_a_card_of_one_region_may_print_the_energy_contribution() -> None:
    """January's leaves the row out; one that prints it is read or refused."""
    text = _card(_ONLINE_202701)
    excise = "Accise fédérale (c€/kWh)"
    assert text.count(excise) == 1

    def printing(value: str) -> TaxOverlay:
        row = f"Contribution sur l'énergie (c€/kWh)\n{value}\n{excise}"
        return bolt.parse_snapshot(
            "bolt_variable_online", REGION_FLANDERS, text.replace(excise, row)
        ).taxes

    assert printing(" 0,1058").energy_contribution == pytest.approx(0.001058)
    assert printing(" -").energy_contribution == 0.0
    with pytest.raises(ExtractorError, match="Contribution"):
        printing("")


def test_a_fixed_card_of_one_region_reads_its_price_and_ends_with_its_month() -> None:
    """January's card as a fixed product would print it: no such card was out
    when the layout was read."""
    text = _card(_ONLINE_202701).replace("Bolt Variable Online", "Bolt Fixe")
    snap = bolt.parse_snapshot("bolt_fix", REGION_FLANDERS, text)
    assert _fixed(snap) == pytest.approx((0.1004, 5.99 * 12))
    assert snap.valid_until == date(2027, 1, 31)


@pytest.mark.parametrize(
    ("printed", "restated", "refusal"),
    [
        # The formula restated in €/MWh as the cards before, and its base alone.
        ("7,861 c€/kWh", "78,61 €/MWh", "formula not found"),
        ("TTF + 1,190", "TTF + 11,90", "not the 10.04 printed"),
        ("TTF + 1,190", "TTF + 0,119", "not the 10.04 printed"),
        ("TTF + 1,190", "TTF - 1,190", "not the 10.04 printed"),
        ("1,054 × TTF", "0,1054 × TTF", "not the 10.04 printed"),
        # Including VAT, the formula would be grossed a second time.
        ("Formule tarifaire (HTVA)", "Formule tarifaire (TTC)", "formula basis 'TTC'"),
        ("Formule tarifaire (HTVA)", "Formule tarifaire", "formula basis None"),
        ("10,04 c€/kWh", "0,1004 €/kWh", "price or platform fee not found"),
    ],
)
def test_a_card_of_one_region_stating_another_scale_is_refused(
    printed: str, restated: str, refusal: str
) -> None:
    text = _card(_ONLINE_202701)
    assert text.count(printed) == 1
    with pytest.raises(ExtractorError, match=refusal):
        bolt.parse_snapshot(
            "bolt_variable_online", REGION_FLANDERS, text.replace(printed, restated)
        )


async def test_fetch_takes_the_variable_version_the_listing_links() -> None:
    with (
        patch.object(
            bolt, "fetch_text", AsyncMock(return_value=fixture_page("bolt", _LISTING_202610))
        ),
        patch.object(
            bolt,
            "fetch_pdf_text_layout",
            AsyncMock(return_value=_card("online_res_ng_fr_14.pdf")),
        ) as fetched,
    ):
        snap = await bolt.fetch(AsyncMock(), "bolt_variable_online", REGION_FLANDERS)
    url = "https://files.boltenergie.be/pricelists/var/online_res_ng_fr_14.pdf"
    assert fetched.call_args.args[1] == url
    assert snap.source_url == url


async def test_probe_heads_the_linked_variable_card() -> None:
    with (
        patch.object(
            bolt, "fetch_text", AsyncMock(return_value=fixture_page("bolt", _LISTING_202610))
        ),
        patch.object(bolt, "head_freshness_key", AsyncMock(return_value="x")) as head,
    ):
        await bolt.probe(AsyncMock(), "bolt_plenty_variable_online", REGION_FLANDERS)
    assert head.call_args.args[1] == (
        "https://files.boltenergie.be/pricelists/var/plenty_online_res_ng_fr_14.pdf"
    )


def _versions(served: dict[int, str | Exception]) -> AsyncMock:
    """fetch_pdf_text serving each version's card read by pypdf, or raising."""

    async def fetch(_session: object, url: str, **_kw: object) -> str:
        for version, card in served.items():
            if url == _VAR_URL.format(version):
                if isinstance(card, Exception):
                    raise card
                return fixture_text("bolt", card, "plain")
        raise ExtractorError(f"HTTP 404 fetching {url}")

    return AsyncMock(side_effect=fetch)


async def _variable_month(
    served: dict[int, str | Exception], year_month: date, listing: str = _LISTING_202610
) -> tuple[SupplierSnapshot | None, AsyncMock, AsyncMock]:
    titles = _versions(served)
    layout = AsyncMock(side_effect=lambda _s, url, **_kw: _card(url.rsplit("/", 1)[1]))
    with (
        patch.object(bolt, "fetch_text", AsyncMock(return_value=fixture_page("bolt", listing))),
        patch.object(bolt, "fetch_pdf_text", titles),
        patch.object(bolt, "fetch_pdf_text_layout", layout),
    ):
        snap = await bolt.fetch_for_month(AsyncMock(), "bolt_variable", REGION_WALLONIA, year_month)
    return snap, titles, layout


async def test_past_month_is_the_newest_version_titled_for_it_or_before() -> None:
    snap, titles, layout = await _variable_month(
        {14: _VAR_14, 13: _VAR_13, 12: _VAR_12}, date(2026, 9, 1)
    )
    assert snap is not None
    assert snap.publication_label == "2026-09"
    # September's "Prix mensuel 6,18" at "Simple 45,91 €/MWh TTF *1,049 + 10,10".
    assert _indexed(snap).price == pytest.approx(0.0618)
    assert _indexed(snap).at(45.91) == pytest.approx(0.0618, abs=0.00005)
    assert [c.args[1] for c in titles.call_args_list] == [_VAR_URL.format(14), _VAR_URL.format(13)]
    assert layout.call_args.args[1] == _VAR_URL.format(13)


async def test_a_month_without_a_card_of_its_own_takes_the_one_before() -> None:
    """No card is titled July 2026: the June one was in force. A number Bolt
    did not publish is passed over."""
    snap, titles, layout = await _variable_month({14: _VAR_14, 12: _VAR_12}, date(2026, 7, 1))
    assert snap is not None
    assert snap.publication_label == "2026-06"
    assert _indexed(snap).formula == "TTF * 1,09 + 10,90"
    assert [c.args[1] for c in titles.call_args_list] == [
        _VAR_URL.format(14),
        _VAR_URL.format(13),
        _VAR_URL.format(12),
    ]
    assert layout.call_args.args[1] == _VAR_URL.format(12)


@pytest.mark.parametrize(
    ("day", "version", "formula"),
    [
        (date(2026, 6, 2), 11, "TTF * 1,0302 + 9,013"),
        (date(2026, 6, 10), 11, "TTF * 1,0302 + 9,013"),
        (date(2026, 6, 21), 11, "TTF * 1,0302 + 9,013"),
        (date(2026, 6, 22), 12, "TTF * 1,09 + 10,90"),
        (date(2026, 6, 30), 12, "TTF * 1,09 + 10,90"),
    ],
)
async def test_a_signing_day_takes_the_version_uploaded_by_then(
    day: date, version: int, formula: str
) -> None:
    """Bolt issued two versions titled June 2026, version 11 on the 4th and
    version 12 on the 22nd: a contract signed on the 10th was on version
    11, one signed on the 25th on version 12, and one signed before the
    first upload on the first."""
    uploaded = {
        _VAR_URL.format(12): "Mon, 22 Jun 2026 09:37:12 GMT",
        _VAR_URL.format(11): "Thu, 04 Jun 2026 07:50:42 GMT",
    }
    # Bolt still serves version 10, of the older template, whose title is not
    # read: it ends the walk below June's versions.
    titles = _versions({14: _VAR_14, 13: _VAR_13, 12: _VAR_12, 11: _VAR_11, 10: _FIX_202609})
    layout = AsyncMock(side_effect=lambda _s, url, **_kw: _card(url.rsplit("/", 1)[1]))
    with (
        patch.object(
            bolt, "fetch_text", AsyncMock(return_value=fixture_page("bolt", _LISTING_202610))
        ),
        patch.object(bolt, "fetch_pdf_text", titles),
        patch.object(bolt, "fetch_pdf_text_layout", layout),
        patch.object(bolt, "head_or_raise", AsyncMock(side_effect=lambda _s, url: uploaded[url])),
    ):
        snap = await bolt.fetch_on_day(AsyncMock(), "bolt_variable", REGION_WALLONIA, day)
    assert snap is not None
    assert _indexed(snap).formula == formula
    assert layout.call_args.args[1] == _VAR_URL.format(version)


@pytest.mark.parametrize("day", [date(2026, 6, 25), date(2026, 8, 20)])
async def test_a_flemish_signing_day_on_a_card_without_its_network_has_none(day: date) -> None:
    """Version 12, June's second, prints no Flemish network, so it does not
    parse in Flanders: a day signed on it has no card of its own, as a month
    has, and is not asked again every hour for good."""
    uploaded = {
        _VAR_URL.format(12): "Mon, 22 Jun 2026 09:37:12 GMT",
        _VAR_URL.format(11): "Thu, 04 Jun 2026 07:50:42 GMT",
    }
    titles = _versions({14: _VAR_14, 13: _VAR_13, 12: _VAR_12, 11: _VAR_11, 10: _FIX_202609})
    layout = AsyncMock(side_effect=lambda _s, url, **_kw: _card(url.rsplit("/", 1)[1]))
    with (
        patch.object(
            bolt, "fetch_text", AsyncMock(return_value=fixture_page("bolt", _LISTING_202610))
        ),
        patch.object(bolt, "fetch_pdf_text", titles),
        patch.object(bolt, "fetch_pdf_text_layout", layout),
        patch.object(bolt, "head_or_raise", AsyncMock(side_effect=lambda _s, url: uploaded[url])),
    ):
        flanders = await bolt.fetch_on_day(AsyncMock(), "bolt_variable", REGION_FLANDERS, day)
        wallonia = await bolt.fetch_on_day(AsyncMock(), "bolt_variable", REGION_WALLONIA, day)
    assert flanders is None
    assert wallonia is not None and _indexed(wallonia).formula == "TTF * 1,09 + 10,90"


async def test_a_signing_day_in_a_month_of_one_version_reads_it_unheaded() -> None:
    """September 2026 has one version: it is read, and no upload date is
    asked for."""
    titles = _versions({14: _VAR_14, 13: _VAR_13, 12: _VAR_12})
    layout = AsyncMock(side_effect=lambda _s, url, **_kw: _card(url.rsplit("/", 1)[1]))
    head = AsyncMock()
    with (
        patch.object(
            bolt, "fetch_text", AsyncMock(return_value=fixture_page("bolt", _LISTING_202610))
        ),
        patch.object(bolt, "fetch_pdf_text", titles),
        patch.object(bolt, "fetch_pdf_text_layout", layout),
        patch.object(bolt, "head_or_raise", head),
    ):
        snap = await bolt.fetch_on_day(
            AsyncMock(), "bolt_variable", REGION_WALLONIA, date(2026, 9, 9)
        )
        july = await bolt.fetch_on_day(
            AsyncMock(), "bolt_variable", REGION_WALLONIA, date(2026, 7, 9)
        )
    assert snap is not None and snap.publication_label == "2026-09"
    assert july is not None and july.publication_label == "2026-06"
    head.assert_not_called()


async def test_a_version_that_does_not_read_is_no_month_before_it() -> None:
    """Version 12, June's, served as a web page: the month is not taken
    off version 11, which would be kept for good, but has no answer and
    is asked again; a number Bolt did not publish is still passed over."""
    page = ExtractorError(f"expected a PDF at {_VAR_URL.format(12)}, got a web page")
    snap, titles, layout = await _variable_month(
        {14: _VAR_14, 12: page, 11: _VAR_11}, date(2026, 7, 1)
    )
    assert snap is None
    assert [c.args[1] for c in titles.call_args_list] == [
        _VAR_URL.format(14),
        _VAR_URL.format(13),
        _VAR_URL.format(12),
    ]
    layout.assert_not_called()


async def test_a_signing_day_with_a_version_served_as_a_page_raises() -> None:
    """Of June's two versions, the 22nd's does not read: a day signed then
    is not priced on version 11 but fails, so the month cache asks again at
    the next tick and the services name the month as not read."""
    page = ExtractorError(f"expected a PDF at {_VAR_URL.format(12)}, got a web page")
    titles = _versions({14: _VAR_14, 13: _VAR_13, 12: page, 11: _VAR_11, 10: _FIX_202609})
    with (
        patch.object(
            bolt, "fetch_text", AsyncMock(return_value=fixture_page("bolt", _LISTING_202610))
        ),
        patch.object(bolt, "fetch_pdf_text", titles),
        patch.object(bolt, "fetch_pdf_text_layout", layout := AsyncMock()),
        patch.object(bolt, "head_or_raise", AsyncMock()),
        pytest.raises(ExtractorError, match="got a web page"),
    ):
        await bolt.fetch_on_day(AsyncMock(), "bolt_variable", REGION_WALLONIA, date(2026, 6, 25))
    layout.assert_not_called()


async def test_a_title_not_read_stops_the_walk() -> None:
    snap, titles, layout = await _variable_month({14: _VAR_14, 13: _FIX_202609}, date(2026, 7, 1))
    assert snap is None
    assert titles.call_count == 2
    layout.assert_not_called()


async def test_the_walk_asks_no_more_versions_than_its_cap() -> None:
    """A listing that links version 1000, as one someone else wrote could,
    with every version answering 404: the walk asks the 36 from 1000 down,
    not a thousand."""
    listing = '<a href="https://files.boltenergie.be/pricelists/var/bolt_res_ng_fr_1000.pdf">'
    titles = _versions({})
    with (
        patch.object(bolt, "fetch_text", AsyncMock(return_value=listing)),
        patch.object(bolt, "fetch_pdf_text", titles),
        patch.object(bolt, "fetch_pdf_text_layout", AsyncMock()) as layout,
    ):
        snap = await bolt.fetch_for_month(
            AsyncMock(), "bolt_variable", REGION_WALLONIA, date(2026, 9, 1)
        )
    assert snap is None
    assert [c.args[1] for c in titles.call_args_list] == [
        _VAR_URL.format(version) for version in range(1000, 964, -1)
    ]
    layout.assert_not_called()


async def test_the_walk_raises_on_a_transient_failure() -> None:
    with pytest.raises(ExtractorError):
        await _variable_month(
            {14: ExtractorError("network error fetching x: TimeoutError")}, date(2026, 9, 1)
        )


def test_index_is_the_listing_series_for_the_months_that_are_over() -> None:
    table = bolt.parse_index(fixture_page("bolt", _LISTING_202610), date(2026, 10, 7), _BELGIUM)
    values = table["TTF"]
    # "2026-08-31T22:00:00+00:00" is September in Belgium, in EUR/kWh.
    assert values["2026-09"] == pytest.approx(75.3495763449174)
    assert values["2026-08"] == pytest.approx(61.7310277897321)
    assert min(values) == "2025-05"
    assert max(values) == "2026-09"
    assert len(values) == 17


def test_running_month_forward_value_is_left_out() -> None:
    """On 29 September the series held 76,01 for September, which became
    75,35 once the month was over."""
    values = bolt.parse_index(fixture_page("bolt", "listing_fr.html"), date(2026, 9, 29), _BELGIUM)[
        "TTF"
    ]
    assert max(values) == "2026-08"


@pytest.mark.parametrize("day", [1, 2])
def test_the_month_just_closed_is_not_final_on_the_first_two_days(day: int) -> None:
    """Bolt's value for October 2026 read 87,87 on 1 November and 88,06
    from the 2nd: until the 3rd the month just closed is filed beside the
    series, which bills it and keeps the month provisional."""
    table = bolt.parse_index(fixture_page("bolt", _LISTING_202610), date(2026, 10, day), _BELGIUM)
    assert max(table["TTF"]) == "2026-08"
    assert table[stand_in_name("TTF")] == {"2026-09": pytest.approx(75.3495763449174)}
    billed = index_for(table, "TTF", "2026-09")
    assert billed is not None
    assert billed.value == pytest.approx(75.3495763449174)
    assert billed.month == "2026-09"
    assert billed.stand_in


def test_the_month_just_closed_is_final_from_the_third() -> None:
    table = bolt.parse_index(fixture_page("bolt", _LISTING_202610), date(2026, 10, 3), _BELGIUM)
    assert set(table) == {"TTF"}
    billed = index_for(table, "TTF", "2026-09")
    assert billed is not None and not billed.stand_in


def test_listing_without_the_series_fails_loud() -> None:
    with pytest.raises(ExtractorError, match="no price history"):
        bolt.parse_index("<html></html>", date(2026, 10, 7), _BELGIUM)


async def test_fetch_index_uses_belgiums_month() -> None:
    with (
        patch.object(
            bolt, "fetch_text", AsyncMock(return_value=fixture_page("bolt", _LISTING_202610))
        ) as listing,
        freeze_time(datetime(2026, 10, 7, 12)),
    ):
        table = await bolt.fetch_index(AsyncMock())
    assert listing.call_args.args[1] == "https://www.boltenergie.be/fr/listes-des-prix"
    assert max(table["TTF"]) == "2026-09"


async def test_index_months_are_belgian_whatever_home_assistants_zone() -> None:
    """In UTC "2026-08-31T22:00:00+00:00" is still August; read that way,
    September would take October's forward value."""
    dt_util.set_default_time_zone(UTC)
    with (
        patch.object(
            bolt, "fetch_text", AsyncMock(return_value=fixture_page("bolt", _LISTING_202610))
        ),
        freeze_time(datetime(2026, 10, 7, 12, tzinfo=UTC)),
    ):
        values = (await bolt.fetch_index(AsyncMock()))["TTF"]
    assert values["2026-08"] == pytest.approx(61.7310277897321)
    assert values["2026-09"] == pytest.approx(75.3495763449174)


async def test_running_month_is_belgiums_east_of_it() -> None:
    """At 23:30 on 31 October in Brussels it is already November in
    Helsinki, while the series still holds October's forward value."""
    dt_util.set_default_time_zone(ZoneInfo("Europe/Helsinki"))
    page = fixture_page("bolt", _LISTING_202610)
    with (
        patch.object(bolt, "fetch_text", AsyncMock(return_value=page)),
        freeze_time(datetime(2026, 10, 31, 22, 30, tzinfo=UTC)),
    ):
        values = (await bolt.fetch_index(AsyncMock()))["TTF"]
    assert max(values) == "2026-09"


def test_a_date_without_its_offset_is_refused() -> None:
    page = fixture_page("bolt", _LISTING_202610)
    gas = page.index('"gas":[')
    page = page[:gas] + page[gas:].replace("2026-08-31T22:00:00+00:00", "2026-08-31T22:00:00", 1)
    with pytest.raises(ExtractorError, match="2026-08-31T22:00:00"):
        bolt.parse_index(page, date(2026, 10, 7), _BELGIUM)


@pytest.mark.parametrize(
    "figure",
    [
        "NaN",
        "Infinity",
        "-Infinity",
        "1e999",
        "1e306",
        pytest.param("1" + "0" * 400, id="an integer past any float"),
        "true",
        '"0.07"',
    ],
)
def test_a_price_that_is_no_finite_number_is_refused(figure: str) -> None:
    """The JSON reader takes NaN, Infinity and a figure past any float for
    numbers, and 1e306 EUR/kWh is past one in EUR/MWh. Filed, the store wrote
    each as null, which no later start could read."""
    page = (
        '{"priceHistory":{"gas":[{"date":"2026-07-31T22:00:00+00:00","price":0.0617},'
        f'{{"date":"2026-08-31T22:00:00+00:00","price":{figure}}}]}}}}'
    )
    with pytest.raises(ExtractorError, match="unexpected gas price history row"):
        bolt.parse_index(page, date(2026, 10, 7), _BELGIUM)
