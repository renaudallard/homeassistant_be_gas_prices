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

"""Sparki gas card extractor, against the September 2026 cards."""

from __future__ import annotations

import re
import time
from datetime import date, datetime
from unittest.mock import AsyncMock, patch

import pytest
from freezegun import freeze_time

from custom_components.be_gas_prices.bill import IndexValue, index_for
from custom_components.be_gas_prices.const import (
    DSO_FLUVIUS_ANTWERPEN,
    DSO_FLUVIUS_ZENNE_DIJLE,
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
from custom_components.be_gas_prices.providers import mega, sparki
from custom_components.be_gas_prices.providers._rates import IndexedRates
from custom_components.be_gas_prices.providers.base import (
    CardNotReadableError,
    ExtractorError,
    SupplierSnapshot,
    stand_in_name,
)
from tests import approx, fixture_page, fixture_text

SS_NL = "Sparki_Tariefkaart_september_Particulier_SelfService_Gas_NL.pdf"
SS_FR = "Sparki_Tariefkaart_september_Particulier_SelfService_Gas_FR.pdf"
AYS_NL = "Sparki_Tariefkaart_september_Particulier_AtYourService_Gas_NL.pdf"
SS_NL_AUGUST = "Sparki_Tariefkaart_augustus_Particulier_SelfService_Gas_NL.pdf"
SS_NL_OCTOBER = "Sparki_Tariefkaart_oktober_Particulier_SelfService_Gas_NL.pdf"
AYS_FR_OCTOBER = "Sparki_Tariefkaart_oktober_Particulier_AtYourService_Gas_FR.pdf"
WD_NL = "Sparki_Tariefkaart_december_Particulier_SelfServiceWinterdeal_Gas_NL.pdf"
WD_FR = "Sparki_Tariefkaart_december_Particulier_SelfServiceWinterdeal_Gas_FR.pdf"
WINTERDEAL = "sparki_self_service_winterdeal"
UPLOADS = "https://sparki.be/wp-content/uploads"


def _card(name: str) -> str:
    return fixture_text("sparki", name, "layout")


def test_the_formula_is_read_with_the_price_printed() -> None:
    """ "21,20 7,79 Geschatte maandprijs", and the formula the month is
    billed on, VAT inclusive as printed."""
    snap = sparki.parse_snapshot("sparki_self_service", REGION_FLANDERS, _card(SS_NL), "url")
    assert snap.energy == IndexedRates(
        factor=approx(0.00105 * 1.06),
        base=approx(0.008 * 1.06),
        index="TTF EGSI EEX DA",
        price=approx(0.0779),
        yearly_fixed_fee=approx(21.20),
        formula="((0,105*TTF)+0,8)*1,06",
        settled=False,
    )
    assert snap.publication_label == "2026-09"
    assert snap.valid_until == date(2026, 9, 30)


@pytest.mark.parametrize(
    ("name", "region", "units", "figures"),
    [
        (SS_NL, REGION_FLANDERS, "€/jaar c€/kWh", "21,20 7,79 Geschatte maandprijs"),
        (SS_FR, REGION_WALLONIA, "€/an c€/kWh", "21,20 7,79 Prix mensuel estimé"),
    ],
)
@pytest.mark.parametrize(
    ("restated", "fee", "price"),
    [
        # In €/MWh the price would read ten times itself.
        ("{fee} €/MWh", "21,20", "77,90"),
        # A month, the fee would read a twelfth of itself.
        ("€/maand {price}", "1,77", "7,79"),
        # No units, where every card states them.
        ("", "21,20", "7,79"),
    ],
)
def test_a_card_headed_in_other_units_is_refused(
    name: str, region: str, units: str, figures: str, restated: str, fee: str, price: str
) -> None:
    """The line above the fee and the price is the only statement of their
    units and is read with them."""
    text = _card(name)
    printed = f"\n{units}\n{figures}"
    assert text.count(printed) == 1
    fee_unit, price_unit = units.split()
    heading = restated.format(fee=fee_unit, price=price_unit)
    other = f"\n{heading}\n{figures.replace('21,20', fee).replace('7,79', price)}"
    with pytest.raises(ExtractorError, match="fee and price are headed"):
        sparki.parse_snapshot("sparki_self_service", region, text.replace(printed, other), "url")


@pytest.mark.parametrize(
    "line",
    ["formule x " * 8000, "formule x " + "TTF " * 8000],
    ids=["many formulas", "many TTF"],
)
def test_a_crafted_formula_line_is_read_past_in_time(line: str) -> None:
    """The formula pattern once tried every "formule" of a line, and after
    each every "TTF", scanning the rest of the line again from each: such a
    line put in front of the real card took seconds. The card still reads
    as it does alone."""
    card = _card(SS_NL)
    started = time.monotonic()
    snap = sparki.parse_snapshot("sparki_self_service", REGION_FLANDERS, line + "\n" + card, "url")
    assert time.monotonic() - started < 1.0
    assert snap == sparki.parse_snapshot("sparki_self_service", REGION_FLANDERS, card, "url")


def test_product_names_no_closing_quote_follows_are_refused_in_time() -> None:
    """The product pattern once looked to the end of the text again from
    every opening quote that no closing one followed: 8 000 of them took
    9,0 s to be refused."""
    started = time.monotonic()
    with pytest.raises(ExtractorError, match="card is not for"):
        sparki.parse_snapshot("sparki_self_service", REGION_FLANDERS, "product “x" * 8000, "url")
    assert time.monotonic() - started < 1.0


@pytest.mark.parametrize(
    ("contract", "region", "name", "fee"),
    [
        ("sparki_self_service", REGION_FLANDERS, SS_NL_OCTOBER, 21.20),
        ("sparki_at_your_service", REGION_WALLONIA, AYS_FR_OCTOBER, 89.04),
    ],
)
def test_october_cards_reworded(contract: str, region: str, name: str, fee: float) -> None:
    """October 2026: "Tariefkaart gas oktober 2026", the product "Self
    service", and a formula that names its index with spaces in it."""
    snap = sparki.parse_snapshot(contract, region, _card(name), "url")
    assert snap.energy == IndexedRates(
        factor=approx(0.00105 * 1.06),
        base=approx(0.008 * 1.06),
        index="TTF EGSI EEX DA",
        price=approx(0.0854),
        yearly_fixed_fee=approx(fee),
        formula="((0,105* TTF EGSI EEX DA)+0,8)*1,06",
        settled=False,
    )
    assert snap.publication_label == "2026-10"


def test_printed_price_is_the_formula_at_the_vnr_estimate() -> None:
    """The NL card prints the index its price is "based on the VNR
    methodology": 6,24 c EUR/kWh, 62,4 EUR/MWh, which gives the 7,79 printed.
    A forward estimate, not a month's settled value."""
    text = _card(SS_NL)
    match = re.search(r"VNR methodologie\s+(\d+,\d+) c€/kWh", text)
    assert match is not None
    vnr = float(match.group(1).replace(",", ".")) * 10.0
    assert vnr == pytest.approx(62.4)
    energy = sparki.parse_snapshot("sparki_self_service", REGION_FLANDERS, text, "url").energy
    assert isinstance(energy, IndexedRates)
    # ((0,105*TTF)+0,8)*1,06 in c EUR/kWh, TTF in EUR/MWh.
    assert energy.price * 100.0 == pytest.approx((0.105 * vnr + 0.8) * 1.06, abs=0.005)
    assert energy.at(vnr) == pytest.approx(energy.price, abs=5e-5)


@pytest.mark.parametrize(
    "formula",
    [
        # Another VAT rate than the card states, another index, another shape.
        "((0,105*TTF)+0,8)*1,21",
        "((0,105*TTF103)+0,8)*1,06",
        "((1,05*TTF in c€/kWh)+0,8)*1,06",
        "(0,105*TTF)+0,8",
    ],
)
def test_a_formula_worded_otherwise_is_refused(formula: str) -> None:
    text = _card(SS_NL)
    assert text.count("((0,105*TTF)+0,8)*1,06") == 1
    with pytest.raises(ExtractorError, match="formula"):
        sparki.parse_snapshot(
            "sparki_self_service",
            REGION_FLANDERS,
            text.replace("((0,105*TTF)+0,8)*1,06", formula),
            "url",
        )


async def test_the_index_is_mega_s_egsi_mean_and_stays_provisional() -> None:
    """Sparki publishes none, so no month is ever its own value."""
    page = fixture_page("mega", "indexation-de-nos-produits-variables.html")
    with patch.object(mega, "fetch_text", AsyncMock(return_value=page)):
        table = await sparki.fetch_index(AsyncMock())
    august = mega.parse_index_page(page)["TTF1"]["2026-08"]
    assert table.keys() == {stand_in_name("TTF EGSI EEX DA")}
    value = index_for(table, "TTF EGSI EEX DA", "2026-08")
    assert value == IndexValue(august, "2026-08", stand_in=True)


def test_at_your_service_differs_by_its_fee() -> None:
    energy = sparki.parse_snapshot(
        "sparki_at_your_service", REGION_FLANDERS, _card(AYS_NL), "url"
    ).energy
    assert energy.price == pytest.approx(0.0779)
    assert energy.yearly_fixed_fee == pytest.approx(89.04)


def test_flanders_table_and_levies() -> None:
    snap = sparki.parse_snapshot("sparki_self_service", REGION_FLANDERS, _card(SS_NL), "url")
    assert set(snap.dsos) == FLUVIUS_KEYS
    # "Fluvius Antwerpen 15,68 2,257 83,22 0,905 562,63 0,586 18,92 0,165"
    antwerpen = snap.dsos[DSO_FLUVIUS_ANTWERPEN]
    assert antwerpen.tiers[TIER_T1].fixed_per_year == pytest.approx(15.68)
    assert antwerpen.tiers[TIER_T1].proportional == pytest.approx(0.02257)
    assert antwerpen.tiers[TIER_T2].fixed_per_year == pytest.approx(83.22)
    assert antwerpen.tiers[TIER_T2].proportional == pytest.approx(0.00905)
    assert antwerpen.tiers[TIER_T3].fixed_per_year == pytest.approx(562.63)
    assert antwerpen.tiers[TIER_T3].proportional == pytest.approx(0.00586)
    assert antwerpen.metering_per_year == pytest.approx(18.92)
    assert antwerpen.transport == pytest.approx(0.00165)
    # "Fluvius Zenne-Dijle 18,40 2,602 97,72 1,017 660,65 0,641 18,92 0,165"
    zd = snap.dsos[DSO_FLUVIUS_ZENNE_DIJLE]
    assert zd.tiers[TIER_T1].fixed_per_year == pytest.approx(18.40)
    assert zd.tiers[TIER_T2].proportional == pytest.approx(0.01017)
    assert zd.tiers[TIER_T3].proportional == pytest.approx(0.00641)
    taxes = snap.taxes
    # Pre-August 2026 figures, read as printed; "0.9864" has a decimal point.
    assert taxes.excise_bands == (
        (12000.0, pytest.approx(0.0087338)),
        (None, pytest.approx(0.009864)),
    )
    assert taxes.energy_contribution == pytest.approx(0.0010577)
    assert taxes.connection_fee == 0.0
    assert taxes.vat_rate == 0.0
    assert taxes.card_vat_rate == pytest.approx(0.06)


def test_wallonia_card() -> None:
    snap = sparki.parse_snapshot("sparki_self_service", REGION_WALLONIA, _card(SS_FR), "url")
    assert snap.energy.price == pytest.approx(0.0779)
    assert snap.publication_label == "2026-09"
    assert set(snap.dsos) == {DSO_ORES, DSO_RESA}
    # "ORES (Brabant Wallon) 31,91 4,289 140,93 2,206 889,48 1,639 0,165", the
    # same on all five sub-area rows.
    ores = snap.dsos[DSO_ORES]
    assert ores.tiers[TIER_T1].fixed_per_year == pytest.approx(31.91)
    assert ores.tiers[TIER_T1].proportional == pytest.approx(0.04289)
    assert ores.tiers[TIER_T2].fixed_per_year == pytest.approx(140.93)
    assert ores.tiers[TIER_T2].proportional == pytest.approx(0.02206)
    assert ores.tiers[TIER_T3].proportional == pytest.approx(0.01639)
    assert ores.metering_per_year == 0.0
    assert ores.transport == pytest.approx(0.00165)
    # "TECTEO - RESA 34,59 4,640 122,05 2,529 962,74 2,241 0,165"
    resa = snap.dsos[DSO_RESA]
    assert resa.tiers[TIER_T2].fixed_per_year == pytest.approx(122.05)
    assert resa.tiers[TIER_T2].proportional == pytest.approx(0.02529)
    # "Redevance raccordement 0,00750" c EUR/kWh.
    assert snap.taxes.connection_fee == pytest.approx(0.000075)
    assert snap.taxes.energy_contribution == pytest.approx(0.0010577)
    assert snap.taxes.card_vat_rate == pytest.approx(0.06)


@pytest.mark.parametrize(("region", "name"), [(REGION_FLANDERS, WD_NL), (REGION_WALLONIA, WD_FR)])
def test_winterdeal_card(region: str, name: str) -> None:
    """December 2026: "Self service Winterdeal" on the Dutch card, "Self
    service Offre d’hiver" on the French one, whose region sentence breaks
    the line inside "particuliers en Wallonie"."""
    snap = sparki.parse_snapshot(WINTERDEAL, region, _card(name), "url")
    assert snap.energy == IndexedRates(
        factor=approx(0.00101 * 1.06),
        base=approx(0.0045 * 1.06),
        index="TTF EGSI EEX DA",
        price=approx(0.089),
        yearly_fixed_fee=approx(10.0),
        formula="((0,101* TTF EGSI EEX DA)+0,45)*1,06",
        settled=False,
    )
    assert snap.publication_label == "2026-12"
    if region == REGION_WALLONIA:
        assert set(snap.dsos) == {DSO_ORES, DSO_RESA}
        assert snap.taxes.connection_fee == pytest.approx(0.000075)
    else:
        assert set(snap.dsos) == FLUVIUS_KEYS


def test_winterdeal_and_self_service_cards_are_kept_apart() -> None:
    """Each product refuses the other's card, and the listing gives each its
    own files."""
    with pytest.raises(ExtractorError, match="Self Service"):
        sparki.parse_snapshot("sparki_self_service", REGION_FLANDERS, _card(WD_NL), "url")
    with pytest.raises(ExtractorError, match="Self Service"):
        sparki.parse_snapshot("sparki_self_service", REGION_WALLONIA, _card(WD_FR), "url")
    with pytest.raises(ExtractorError, match="Winterdeal"):
        sparki.parse_snapshot(WINTERDEAL, REGION_FLANDERS, _card(SS_NL_OCTOBER), "url")
    with pytest.raises(ExtractorError, match="Winterdeal"):
        sparki.parse_snapshot(WINTERDEAL, REGION_WALLONIA, _card(SS_FR), "url")
    page = fixture_page("sparki", "tariefkaarten-202612.html")
    for region, language in ((REGION_FLANDERS, "NL"), (REGION_WALLONIA, "FR")):
        winterdeal = sparki.listed_cards(page, sparki._CONTRACTS_BY_ID[WINTERDEAL], region)
        assert winterdeal == [
            (
                month,
                f"{UPLOADS}/2026/{number}/Sparki_Tariefkaart_{month}"
                f"_Particulier_SelfServiceWinterdeal_Gas_{language}.pdf",
            )
            for month, number in (("december", "12"), ("november", "11"))
        ]
        self_service = sparki.listed_cards(
            page, sparki._CONTRACTS_BY_ID["sparki_self_service"], region
        )
        assert len(self_service) == 9
        assert all(f"_SelfService_Gas_{language}.pdf" in url for _, url in self_service)


def test_card_for_another_product_or_region_is_refused() -> None:
    with pytest.raises(ExtractorError, match="Self Service"):
        sparki.parse_snapshot("sparki_self_service", REGION_FLANDERS, _card(AYS_NL), "url")
    with pytest.raises(ExtractorError, match="wallonia"):
        sparki.parse_snapshot("sparki_self_service", REGION_WALLONIA, _card(SS_NL), "url")
    with pytest.raises(ExtractorError):
        sparki.parse_snapshot("sparki_self_service", REGION_BRUSSELS, _card(SS_NL), "url")


def test_walloon_card_without_its_levies_rows_is_read() -> None:
    """The law sets the connection fee and, from August 2026, a contribution
    of zero, whatever a card prints."""
    text = _card(SS_FR).replace("Redevance raccordement", "Redevance")
    text = text.replace("Cotisation sur l", "x")
    snap = sparki.parse_snapshot("sparki_self_service", REGION_WALLONIA, text, "url")
    assert snap.taxes.connection_fee == 0.0
    assert snap.taxes.energy_contribution == 0.0


def test_listing_newest_first_per_product_and_language() -> None:
    page = fixture_page("sparki", "tariefkaarten.html")
    self_service = sparki._CONTRACTS_BY_ID["sparki_self_service"]
    cards = sparki.listed_cards(page, self_service, REGION_FLANDERS)
    assert cards[0] == (
        "september",
        f"{UPLOADS}/2026/09/Sparki_Tariefkaart_september_Particulier_SelfService_Gas_NL.pdf",
    )
    # April to September; the April to June cards were uploaded in July.
    assert [month for month, _ in cards] == [
        "september",
        "augustus",
        "juli",
        "juni",
        "mei",
        "april",
    ]
    assert cards[-1][1].startswith(f"{UPLOADS}/2026/07/")
    french = sparki.listed_cards(page, self_service, REGION_WALLONIA)
    assert french[0][1].endswith("_september_Particulier_SelfService_Gas_FR.pdf")


async def test_fetch_reads_the_newest_card() -> None:
    with (
        patch.object(
            sparki,
            "fetch_text",
            AsyncMock(return_value=fixture_page("sparki", "tariefkaarten.html")),
        ),
        patch.object(
            sparki, "fetch_pdf_text_layout", AsyncMock(return_value=_card(AYS_NL))
        ) as card,
    ):
        snap = await sparki.fetch(AsyncMock(), "sparki_at_your_service", REGION_FLANDERS)
    url = f"{UPLOADS}/2026/09/Sparki_Tariefkaart_september_Particulier_AtYourService_Gas_NL.pdf"
    assert card.call_args.args[1] == url
    assert snap.source_url == url


async def test_fetch_for_month_finds_the_month_by_name() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(
            sparki,
            "fetch_text",
            AsyncMock(return_value=fixture_page("sparki", "tariefkaarten.html")),
        ),
        patch.object(
            sparki, "fetch_pdf_text_layout", AsyncMock(return_value=_card(SS_NL_AUGUST))
        ) as card,
    ):
        snap = await sparki.fetch_for_month(
            AsyncMock(), "sparki_self_service", REGION_FLANDERS, date(2026, 8, 1)
        )
    assert snap is not None
    assert snap.valid_until == date(2026, 8, 31)
    assert snap.energy.price == pytest.approx(0.0702)
    assert card.call_args.args[1] == (
        f"{UPLOADS}/2026/08/Sparki_Tariefkaart_augustus_Particulier_SelfService_Gas_NL.pdf"
    )


async def test_fetch_for_month_reads_past_another_year_s_unreadable_card() -> None:
    """In September 2027 the listing links a September card for each year;
    the 2027 one failing to read does not hide the 2026 one."""
    name = "Sparki_Tariefkaart_september_Particulier_SelfService_Gas_NL.pdf"
    listing = "".join(f'<a href="{UPLOADS}/{year}/09/{name}">x</a>' for year in (2027, 2026))

    async def pdf(_session: object, url: str) -> str:
        if "/2027/" in url:
            raise CardNotReadableError("card has no text layer")
        return _card(SS_NL)

    with (
        freeze_time(datetime(2027, 9, 15, 12)),
        patch.object(sparki, "fetch_text", AsyncMock(return_value=listing)),
        patch.object(sparki, "fetch_pdf_text_layout", AsyncMock(side_effect=pdf)),
    ):
        snap = await sparki.fetch_for_month(
            AsyncMock(), "sparki_self_service", REGION_FLANDERS, date(2026, 9, 1)
        )
    assert snap is not None
    assert snap.valid_until == date(2026, 9, 30)


@pytest.mark.parametrize("empty", ["2027", "2026"])
async def test_fetch_for_month_reads_past_an_empty_card(empty: str) -> None:
    """One year's September card served empty does not hide the other's; the
    one asked for served empty is asked again, not taken for none."""
    name = "Sparki_Tariefkaart_september_Particulier_SelfService_Gas_NL.pdf"
    listing = "".join(f'<a href="{UPLOADS}/{year}/09/{name}">x</a>' for year in (2027, 2026))

    async def pdf(_session: object, url: str) -> str:
        if f"/{empty}/" in url:
            raise ExtractorError(f"network error fetching {url}: empty answer")
        return _card(SS_NL).replace("2026", url.split("/")[-3])

    async def read() -> SupplierSnapshot | None:
        return await sparki.fetch_for_month(
            AsyncMock(), "sparki_self_service", REGION_FLANDERS, date(2026, 9, 1)
        )

    with (
        freeze_time(datetime(2027, 9, 15, 12)),
        patch.object(sparki, "fetch_text", AsyncMock(return_value=listing)),
        patch.object(sparki, "fetch_pdf_text_layout", AsyncMock(side_effect=pdf)),
    ):
        if empty == "2026":
            with pytest.raises(ExtractorError, match="empty answer"):
                await read()
            return
        snap = await read()
    assert snap is not None
    assert snap.valid_until == date(2026, 9, 30)


async def test_fetch_for_month_refuses_a_card_for_another_month() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(
            sparki,
            "fetch_text",
            AsyncMock(return_value=fixture_page("sparki", "tariefkaarten.html")),
        ),
        patch.object(sparki, "fetch_pdf_text_layout", AsyncMock(return_value=_card(SS_NL))),
    ):
        assert (
            await sparki.fetch_for_month(
                AsyncMock(), "sparki_self_service", REGION_FLANDERS, date(2026, 8, 1)
            )
            is None
        )


async def test_fetch_for_month_before_the_listing_is_none() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(
            sparki,
            "fetch_text",
            AsyncMock(return_value=fixture_page("sparki", "tariefkaarten.html")),
        ),
        patch.object(sparki, "fetch_pdf_text_layout", AsyncMock()) as card,
    ):
        assert (
            await sparki.fetch_for_month(
                AsyncMock(), "sparki_self_service", REGION_FLANDERS, date(2026, 3, 1)
            )
            is None
        )
    card.assert_not_called()


async def test_fetch_for_month_raises_on_a_transient_failure() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(
            sparki, "fetch_text", AsyncMock(side_effect=ExtractorError("HTTP 503 fetching x"))
        ),
        pytest.raises(ExtractorError),
    ):
        await sparki.fetch_for_month(
            AsyncMock(), "sparki_self_service", REGION_FLANDERS, date(2026, 8, 1)
        )


async def test_fetch_for_month_does_not_ask_for_the_future() -> None:
    with (
        freeze_time(datetime(2026, 9, 15, 12)),
        patch.object(sparki, "fetch_text", AsyncMock()) as listing,
    ):
        assert (
            await sparki.fetch_for_month(
                AsyncMock(), "sparki_self_service", REGION_FLANDERS, date(2026, 10, 1)
            )
            is None
        )
    listing.assert_not_called()


def test_extractor() -> None:
    extractor = sparki.EXTRACTOR
    assert extractor.id == "sparki"
    assert [c.id for c in extractor.contracts] == [
        "sparki_self_service",
        WINTERDEAL,
        "sparki_at_your_service",
    ]
    assert extractor.regions() == frozenset({REGION_FLANDERS, REGION_WALLONIA})
    assert all(c.kind == "indexed" for c in extractor.contracts)
    assert extractor.fetch_index is sparki.fetch_index
