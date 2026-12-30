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

"""energie.be gas card extractor, against the September 2026 cards."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web

from custom_components.be_gas_prices.const import (
    DSO_FLUVIUS_ANTWERPEN,
    DSO_FLUVIUS_KEMPEN,
    DSO_FLUVIUS_MIDDEN_VLAANDEREN,
    DSO_FLUVIUS_WEST,
    FLUVIUS_KEYS,
    REGION_FLANDERS,
    REGION_WALLONIA,
    TIER_T1,
    TIER_T2,
    TIER_T3,
)
from custom_components.be_gas_prices.providers import _pdf, energiebe
from custom_components.be_gas_prices.providers._pdf_render import extract_pdf_text
from custom_components.be_gas_prices.providers._rates import FixedRates, IndexedRates
from custom_components.be_gas_prices.providers.base import (
    CardNotReadableError,
    ExtractorError,
    SupplierSnapshot,
)
from tests import FIXTURES, approx, fixture_page, fixture_text
from tests.local_https import https_site

VARIABLE = "Energie_be_Gas_Particulier_18ddc53692.pdf"
FIXED = "VAST_Energie_be_RES_GAS_pdf_276e3f8ac3.pdf"
OCTOBER = "Oktober_Energie_be_Gas_Particulier_18ddc53692.pdf"
AUGUST = "Augustus_Tariefkaart_Energie_be_Variabel_NG_RES_3aa9f66512.pdf"
DECEMBER_2025 = "December_Tariefkaart_Energie_be_Variabel_NG_Res_632ae083c5.pdf"
NOVEMBER_2023 = "November_Tariefkaart_Variabel_Energie_be_GAS_RES_5108a3762e.pdf"
NOVEMBER_VARIABLE = "November_Energie_be_Gas_Particulier_18ddc53692.pdf"
NOVEMBER_FIXED = "November_VAST_Energie_be_RES_GAS_pdf_276e3f8ac3.pdf"


def _card(name: str) -> str:
    return fixture_text("energiebe", name, "layout")


def test_variable_card_reads_the_formula_and_its_vnr_price() -> None:
    snap = energiebe.parse_snapshot("energiebe_variable", REGION_FLANDERS, _card(VARIABLE))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "TTF_RLP"
    assert not energy.settled
    assert energy.period == "month"
    # "6,88" printed at "(1,014x TTF_RLP+ 0,16) c EUR/kWh" excl. btw, fee 35.
    assert energy.price == pytest.approx(0.0688)
    assert energy.yearly_fixed_fee == pytest.approx(35.0)
    # TTF_RLP is in c EUR/kWh, the index in EUR/MWh: 1,014 / 1000 per EUR/MWh.
    assert energy.factor == pytest.approx(1.014 / 1000.0 * 1.06)
    assert energy.base == pytest.approx(0.0016 * 1.06)
    # The card prices its month on the VNR estimate 6,24 c EUR/kWh.
    assert energy.at(62.4) == pytest.approx(0.0688, abs=5e-5)
    assert snap.publication_label == "2026-09"
    assert snap.valid_until == date(2026, 9, 30)
    # "Alle prijzen zijn inclusief btw" without a rate.
    assert snap.taxes.card_vat_rate is None
    assert snap.taxes.vat_rate == 0.0


def test_the_october_card_leaves_particulier_out_of_its_title() -> None:
    """ "Gas online – oktober 2026"."""
    text = _card(OCTOBER)
    assert "Gas online – oktober 2026" in text
    snap = energiebe.parse_snapshot("energiebe_variable", REGION_FLANDERS, text)
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.price == pytest.approx(0.076)
    assert energy.factor == pytest.approx(1.014 / 1000.0 * 1.06)
    assert energy.base == pytest.approx(0.0016 * 1.06)
    assert energy.yearly_fixed_fee == pytest.approx(35.0)
    assert snap.publication_label == "2026-10"
    with pytest.raises(ExtractorError):
        energiebe.parse_snapshot("energiebe_fixed", REGION_FLANDERS, text)


def test_the_factor_is_read_per_card() -> None:
    """August printed 1,025, September 1,014: a cohort's own card matters."""
    energy = energiebe.parse_snapshot("energiebe_variable", REGION_FLANDERS, _card(AUGUST)).energy
    assert isinstance(energy, IndexedRates)
    assert energy.factor == pytest.approx(1.025 / 1000.0 * 1.06)
    # "6,20" on the VNR estimate 5,55.
    assert energy.price == pytest.approx(0.062)
    assert energy.at(55.5) == pytest.approx(0.062, abs=5e-5)


@pytest.mark.parametrize(
    ("restatements", "refusal"),
    [
        # TTF_RLP restated in EUR/MWh, as EBEM and Ecofix print theirs: the
        # factor a tenth, the estimate ten times the figure.
        pytest.param(
            [("(1,014x TTF_RLP", "(0,1014x TTF_RLP"), ("6,24 c€/kWh.", "62,4 €/MWh.")],
            "no VNR estimate in c€/kWh",
            id="index in EUR/MWh",
        ),
        # The same with the estimate left as it was, and the factor ten
        # times the other way.
        pytest.param(
            [("(1,014x TTF_RLP", "(0,1014x TTF_RLP")],
            r"gives 0\.84 c€/kWh at the VNR estimate 6\.24 where the card prints 6\.88",
            id="factor a tenth",
        ),
        pytest.param(
            [("(1,014x TTF_RLP", "(10,14x TTF_RLP")],
            r"where the card prints 6\.88",
            id="factor ten times",
        ),
        # The base a tenth of itself, 2,2% of the price.
        pytest.param(
            [("TTF_RLP+ 0,16)", "TTF_RLP+ 0,016)")],
            r"gives 6\.72 c€/kWh at the VNR estimate 6\.24 where the card prints 6\.88",
            id="base a tenth",
        ),
        pytest.param(
            [("(VNR methodologie): 6,24 c€/kWh.", "(VNR methodologie).")],
            "no VNR estimate in c€/kWh",
            id="no estimate",
        ),
    ],
)
def test_a_formula_that_misses_its_printed_price_is_refused(
    restatements: list[tuple[str, str]], refusal: str
) -> None:
    """The formula's "c€/kWh" is its result's, not the index's: the formula
    has to give the printed 6,88 back at the estimate the card prints, 6,24
    c€/kWh, or the card is refused rather than read a tenth."""
    text = _card(VARIABLE)
    energy = energiebe.parse_snapshot("energiebe_variable", REGION_FLANDERS, text).energy
    assert isinstance(energy, IndexedRates)
    assert energy.formula == "formule (excl. btw): (1,014x TTF_RLP+ 0,16) c€/kWh"
    for printed, restated in restatements:
        assert text.count(printed) == 1
        text = text.replace(printed, restated)
    with pytest.raises(ExtractorError, match=refusal):
        energiebe.parse_snapshot("energiebe_variable", REGION_FLANDERS, text)


@pytest.mark.parametrize(("printed", "kept"), [("6,91", True), ("6,92", False)])
def test_the_printed_price_is_held_within_half_a_percent(printed: str, kept: bool) -> None:
    """The formula gives 6,877 at 6,24: a price printed 6,91 is within 0,5%
    of it, 6,92 is not. The cards held are within 0,24%."""
    text = _card(VARIABLE)
    assert text.count("Energieprijs\n6,88 formule") == 1
    text = text.replace("Energieprijs\n6,88 formule", f"Energieprijs\n{printed} formule")
    if kept:
        energy = energiebe.parse_snapshot("energiebe_variable", REGION_FLANDERS, text).energy
        assert energy.price == pytest.approx(float(printed.replace(",", ".")) / 100)
    else:
        with pytest.raises(ExtractorError, match=r"where the card prints 6\.92"):
            energiebe.parse_snapshot("energiebe_variable", REGION_FLANDERS, text)


def test_fixed_card() -> None:
    snap = energiebe.parse_snapshot("energiebe_fixed", REGION_FLANDERS, _card(FIXED))
    assert snap.energy == FixedRates(price=approx(0.0806), yearly_fixed_fee=35.0)
    assert snap.publication_label == "2026-09"


@pytest.mark.parametrize(
    ("unit", "price"),
    [("(€/kWh)", "0,0806"), ("(€/MWh)", "80,60"), ("", "8,06")],
)
def test_a_fixed_price_in_another_unit_is_refused(unit: str, price: str) -> None:
    """The price is read as c€/kWh, the unit every card prints under it. A
    card stating another one, or none, is refused: restated in €/kWh the
    price would read a hundredth of itself."""
    text = _card(FIXED)
    printed = "Energieprijs\n8,06 looptijd van het contract .\n(c€/kWh)\n"
    assert text.count(printed) == 1
    restated = f"Energieprijs\n{price} looptijd van het contract .\n{unit}\n"
    with pytest.raises(ExtractorError, match="energy price in c€/kWh"):
        energiebe.parse_snapshot(
            "energiebe_fixed", REGION_FLANDERS, text.replace(printed, restated)
        )


@pytest.mark.parametrize(
    ("contract", "name"),
    [("energiebe_fixed", VARIABLE), ("energiebe_variable", FIXED)],
)
def test_card_of_the_other_product_is_refused(contract: str, name: str) -> None:
    with pytest.raises(ExtractorError):
        energiebe.parse_snapshot(contract, REGION_FLANDERS, _card(name))


def test_dso_table() -> None:
    snap = energiebe.parse_snapshot("energiebe_variable", REGION_FLANDERS, _card(VARIABLE))
    assert set(snap.dsos) == FLUVIUS_KEYS
    # "Fluvius (Antwerpen ) 2,26 15,68 0,91 83,22 0,1654 18,92": proportional
    # before fixed within each tier.
    antwerpen = snap.dsos[DSO_FLUVIUS_ANTWERPEN]
    assert antwerpen.tiers[TIER_T1].proportional == pytest.approx(0.0226)
    assert antwerpen.tiers[TIER_T1].fixed_per_year == pytest.approx(15.68)
    assert antwerpen.tiers[TIER_T2].proportional == pytest.approx(0.0091)
    assert antwerpen.tiers[TIER_T2].fixed_per_year == pytest.approx(83.22)
    assert TIER_T3 not in antwerpen.tiers
    assert antwerpen.transport == pytest.approx(0.001654)
    assert antwerpen.metering_per_year == pytest.approx(18.92)
    # "Fluvius (Kempen) 2,27 16,17 0,88 85,83 ..."
    assert snap.dsos[DSO_FLUVIUS_KEMPEN].tiers[TIER_T1].proportional == pytest.approx(0.0227)
    # "Fluvius (West) 2,69 19,03 1,05 101,02 ..."
    assert snap.dsos[DSO_FLUVIUS_WEST].tiers[TIER_T2].fixed_per_year == pytest.approx(101.02)


def test_levies_as_printed() -> None:
    snap = energiebe.parse_snapshot("energiebe_variable", REGION_FLANDERS, _card(VARIABLE))
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.010929)),
        (None, pytest.approx(0.01183)),
    )
    assert snap.taxes.energy_contribution == 0.0
    assert snap.taxes.connection_fee == 0.0
    assert snap.taxes.osp_by_caliber is None


def test_the_contribution_row_is_needed_only_before_august_2026() -> None:
    """The law zeroed the levy in August 2026, so a card may drop the row; an
    earlier card without it is a layout change."""
    text = _card(VARIABLE).replace("Bijdrage op de Energie", "x")
    snap = energiebe.parse_snapshot("energiebe_variable", REGION_FLANDERS, text)
    assert snap.taxes.energy_contribution == 0.0
    with pytest.raises(ExtractorError, match="energy contribution"):
        energiebe.parse_snapshot(
            "energiebe_variable",
            REGION_FLANDERS,
            _card(DECEMBER_2025).replace("Bijdrage op de Energie", "x"),
        )


def test_december_2025_card() -> None:
    """The title has no "online" yet and the contribution prints "0, 1058"."""
    snap = energiebe.parse_snapshot("energiebe_variable", REGION_FLANDERS, _card(DECEMBER_2025))
    assert snap.publication_label == "2025-12"
    assert snap.taxes.energy_contribution == pytest.approx(0.001058)
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.008724)),
        (None, pytest.approx(0.009431)),
    )
    assert snap.dsos[DSO_FLUVIUS_KEMPEN].metering_per_year == pytest.approx(18.56)


def test_pre_2025_layout_is_refused() -> None:
    """November 2023: formula in EUR/MWh and the old Fluvius areas."""
    with pytest.raises(ExtractorError):
        energiebe.parse_snapshot("energiebe_variable", REGION_FLANDERS, _card(NOVEMBER_2023))


def test_only_flanders() -> None:
    with pytest.raises(ExtractorError):
        energiebe.parse_snapshot("energiebe_variable", REGION_WALLONIA, _card(VARIABLE))
    assert all(c.regions == {REGION_FLANDERS} for c in energiebe.EXTRACTOR.contracts)


def test_index_document() -> None:
    table = energiebe.parse_index_document(
        fixture_text("energiebe", "document_key_Indexation.pdf", "plain")
    )
    values = table["TTF_RLP"]
    # "Augustus 3,76 3,24 6,17" c EUR/kWh under 2024 2025 2026.
    assert values["2024-08"] == pytest.approx(37.6)
    assert values["2025-08"] == pytest.approx(32.4)
    assert values["2026-08"] == pytest.approx(61.7)
    assert values["2024-01"] == pytest.approx(30.0)
    # "September 3,63 3,20": 2026 has not reached September.
    assert values["2025-09"] == pytest.approx(32.0)
    assert "2026-09" not in values
    assert len(values) == 32


def test_the_october_2026_index_document() -> None:
    """The document served since October 2026: another heading, one row per
    line, and January's values before its label ("3,00 4,81 3,41Januari")."""
    values = energiebe.parse_index_document(
        fixture_text("energiebe", "Indexation_Parameters_5aad2d327b.pdf", "plain")
    )["TTF_RLP"]
    assert values["2024-01"] == pytest.approx(30.0)
    assert values["2025-01"] == pytest.approx(48.1)
    assert values["2026-01"] == pytest.approx(34.1)
    assert values["2026-02"] == pytest.approx(33.3)
    # "September 3,63 3,20 7,53".
    assert values["2026-09"] == pytest.approx(75.3)
    assert "2026-10" not in values
    assert len(values) == 33


def test_a_value_added_to_the_document_is_read_in_its_row() -> None:
    """The document of 3 November 2026 is October's file with October's
    value added to it: read by position the cell sits in its row
    ("Oktober 4,03 3,20 8,81"), where the plain text prints it after the
    page's footer, past the table."""
    name = "Indexation_Parameters_5aad2d327b_2026-11-03.pdf"
    values = energiebe.parse_index_document(fixture_text("energiebe", name, "layout"))["TTF_RLP"]
    assert values["2026-10"] == pytest.approx(88.1)
    assert values["2025-10"] == pytest.approx(32.0)
    assert "2026-11" not in values
    assert len(values) == 34
    plain = energiebe.parse_index_document(fixture_text("energiebe", name, "plain"))["TTF_RLP"]
    assert "2026-10" not in plain
    assert plain == {month: value for month, value in values.items() if month != "2026-10"}


@pytest.mark.parametrize(
    "name", ["document_key_Indexation.pdf", "Indexation_Parameters_5aad2d327b.pdf"]
)
def test_the_index_document_reads_the_same_by_position(name: str) -> None:
    assert energiebe.parse_index_document(
        fixture_text("energiebe", name, "layout")
    ) == energiebe.parse_index_document(fixture_text("energiebe", name, "plain"))


def test_an_index_row_with_more_values_than_years_is_refused() -> None:
    text = "TTF_RLP in c€/kWh (Per maand) - gas\n2025 2026\n4,81 3,41Januari\nFebruari 5,13 3,33 2,60\n"
    with pytest.raises(ExtractorError, match="more values than years"):
        energiebe.parse_index_document(text)


def test_the_realised_index_reprices_the_august_card() -> None:
    table = energiebe.parse_index_document(
        fixture_text("energiebe", "document_key_Indexation.pdf", "plain")
    )
    energy = energiebe.parse_snapshot("energiebe_variable", REGION_FLANDERS, _card(AUGUST)).energy
    assert isinstance(energy, IndexedRates)
    # (1,025 x 6,17 + 0,16) x 1,06 against the 6,20 printed on the estimate.
    assert energy.at(table["TTF_RLP"]["2026-08"]) == pytest.approx(0.0687331, abs=1e-7)


async def test_fetch_reads_the_gas_document_of_the_contract() -> None:
    session = AsyncMock()
    with (
        patch.object(
            energiebe,
            "fetch_text",
            AsyncMock(return_value=fixture_page("energiebe", "contracts.json")),
        ),
        patch.object(
            energiebe, "fetch_pdf_text_layout", AsyncMock(return_value=_card(FIXED))
        ) as fetched,
    ):
        snap = await energiebe.fetch(session, "energiebe_fixed", REGION_FLANDERS)
    url = fetched.call_args.args[1]
    assert url.endswith("/gas_fixed_residential_24f1c74b24_25af161f74.pdf")
    assert snap.source_url == url
    assert isinstance(snap.energy, FixedRates)


@pytest.mark.parametrize(
    ("contract", "name", "link"),
    [
        ("energiebe_fixed", NOVEMBER_FIXED, "/VAST_Energie_be_RES_GAS_pdf_276e3f8ac3.pdf"),
        ("energiebe_variable", NOVEMBER_VARIABLE, "/Energie_be_Gas_Particulier_18ddc53692.pdf"),
    ],
)
async def test_an_answer_of_before_december_2026_reads_the_tariff_document(
    contract: str, name: str, link: str
) -> None:
    """Until December 2026 the contracts endpoint named the gas card as the
    tariffDocument of contractTypeNgRes, as in the answers the card archive
    replays (gas #25). This is one it captured in November 2026."""
    with (
        patch.object(
            energiebe,
            "fetch_text",
            AsyncMock(return_value=fixture_page("energiebe", "contracts_2026-11.json")),
        ),
        patch.object(
            energiebe, "fetch_pdf_text_layout", AsyncMock(return_value=_card(name))
        ) as fetched,
        patch.object(
            energiebe,
            "fetch_pdf_text",
            AsyncMock(return_value=fixture_text("energiebe", name, "plain")),
        ),
    ):
        snap = await energiebe.fetch(AsyncMock(), contract, REGION_FLANDERS)
    assert fetched.call_args.args[1].endswith(link)
    assert snap.publication_label == "2026-11"


async def test_the_gas_document_wins_over_a_tariff_document() -> None:
    contracts = json.loads(fixture_page("energiebe", "contracts.json"))
    for row in contracts["contracts"]:
        if isinstance(gas := row.get("contractTypeNgRes"), dict):
            gas["tariffDocument"] = "https://energie.blob.core.windows.net/cms/assets/old.pdf"
    with (
        patch.object(energiebe, "fetch_text", AsyncMock(return_value=json.dumps(contracts))),
        patch.object(
            energiebe, "fetch_pdf_text_layout", AsyncMock(return_value=_card(FIXED))
        ) as fetched,
    ):
        await energiebe.fetch(AsyncMock(), "energiebe_fixed", REGION_FLANDERS)
    assert fetched.call_args.args[1].endswith("/gas_fixed_residential_24f1c74b24_25af161f74.pdf")


_ELSEWHERE = [
    "https://energie.blob.core.windows.net.example.com/cms/assets/x.pdf",
    "https://energie.blob.core.windows.net@example.com/cms/assets/x.pdf",
    "https://www.example.com/cms/assets/x.pdf",
    "https://192.168.1.1/cms/assets/x.pdf",
    "http://energie.blob.core.windows.net/cms/assets/x.pdf",
]


@pytest.mark.parametrize("link", _ELSEWHERE)
async def test_a_card_link_off_energiebes_storage_is_not_read(link: str) -> None:
    """The endpoints link every card on energie.be's storage account. An
    answer linking one anywhere else, as a compromised endpoint could, is a
    contract with no card and a month the archive does not hold."""
    contracts = json.loads(fixture_page("energiebe", "contracts.json"))
    for row in contracts["contracts"]:
        if isinstance(gas := row.get("contractTypeNgRes"), dict):
            gas["gasDocument"] = link
    archive = json.loads(fixture_page("energiebe", "tariff-cards_res_Variable.json"))
    for row in archive["tariffCards"]:
        row["gasDocument"] = link
    with (
        patch.object(
            energiebe,
            "fetch_text",
            AsyncMock(side_effect=[json.dumps(contracts), json.dumps(archive)]),
        ),
        patch.object(energiebe, "fetch_pdf_text_layout", AsyncMock()) as fetched,
    ):
        with pytest.raises(ExtractorError, match="no Fixed gas card"):
            await energiebe.fetch(AsyncMock(), "energiebe_fixed", REGION_FLANDERS)
        assert (
            await energiebe.fetch_for_month(
                AsyncMock(), "energiebe_variable", REGION_FLANDERS, date(2026, 8, 1)
            )
            is None
        )
    fetched.assert_not_called()


@pytest.mark.parametrize("link", _ELSEWHERE)
async def test_a_tariff_document_off_energiebes_storage_is_not_read(link: str) -> None:
    """The tariffDocument an answer of before December 2026 names is held to
    energie.be's storage account as the gasDocument is."""
    contracts = json.loads(fixture_page("energiebe", "contracts_2026-11.json"))
    for row in contracts["contracts"]:
        if isinstance(gas := row.get("contractTypeNgRes"), dict):
            gas["tariffDocument"] = link
    with (
        patch.object(energiebe, "fetch_text", AsyncMock(return_value=json.dumps(contracts))),
        patch.object(energiebe, "fetch_pdf_text_layout", AsyncMock()) as fetched,
        pytest.raises(ExtractorError, match="no Fixed gas card"),
    ):
        await energiebe.fetch(AsyncMock(), "energiebe_fixed", REGION_FLANDERS)
    fetched.assert_not_called()


async def test_an_endpoint_answer_past_its_cap_is_not_parsed(
    socket_enabled: None, tmp_path: Path
) -> None:
    """The contracts endpoint answers 6 kB. One of 300 kB is refused as it
    streams, before json.loads would hold the event loop on it."""
    body = fixture_page("energiebe", "contracts.json") + " " * 300_000

    async def contracts(request: web.Request) -> web.Response:
        return web.Response(text=body, content_type="application/json")

    app = web.Application()
    app.router.add_get("/api/v1/data/contracts", contracts)
    async with https_site(app, tmp_path) as site:
        with (
            patch.object(energiebe, "_CONTRACTS_URL", site.url("/api/v1/data/contracts")),
            patch.object(energiebe, "fetch_pdf_text_layout", AsyncMock()) as fetched,
            pytest.raises(ExtractorError, match=r"\(limit 262144\)"),
        ):
            await energiebe.fetch(site.session, "energiebe_fixed", REGION_FLANDERS)
    fetched.assert_not_called()


async def test_fetch_for_month_reads_the_archive_row() -> None:
    session = AsyncMock()
    listing = fixture_page("energiebe", "tariff-cards_res_Variable.json")
    with (
        patch.object(energiebe, "fetch_text", AsyncMock(return_value=listing)) as listed,
        patch.object(
            energiebe, "fetch_pdf_text_layout", AsyncMock(return_value=_card(AUGUST))
        ) as fetched,
    ):
        snap = await energiebe.fetch_for_month(
            session, "energiebe_variable", REGION_FLANDERS, date(2026, 8, 1)
        )
    assert snap is not None
    assert snap.valid_until == date(2026, 8, 31)
    assert listed.call_args.kwargs["params"] == {
        "isProfessional": "false",
        "tariffType": "Variable",
    }
    assert fetched.call_args.args[1].endswith(AUGUST)


@pytest.mark.parametrize(
    ("contract", "month", "card"),
    [
        # Each month's Fixed row before its Variable one.
        ("energiebe_variable", date(2026, 5, 1), "Mei_Tariefkaart_Energie_be_Variabel_NG_Res_"),
        # Variable before Fixed.
        ("energiebe_fixed", date(2026, 8, 1), "Augustus_Tariefkaart_Energie_be_Vast_NG_Res_"),
        # Dynamic, with no gas card, first.
        ("energiebe_variable", date(2026, 12, 1), "gas_variable_residential_"),
        ("energiebe_fixed", date(2026, 12, 1), "gas_fixed_residential_"),
    ],
)
async def test_the_archive_row_of_the_contracts_own_product_is_read(
    contract: str, month: date, card: str
) -> None:
    """The archive answered every product on 17 December 2026, whatever
    tariffType asked, in no fixed order within a month: the row naming the
    contract's own product is the one read."""
    listing = fixture_page("energiebe", "tariff-cards_res_2026-12-17.json")
    with patch.object(energiebe, "fetch_text", AsyncMock(return_value=listing)):
        url = await energiebe._archive_card_url(
            AsyncMock(), energiebe._CONTRACTS_BY_ID[contract], month
        )
    assert url is not None
    assert url.rsplit("/", 1)[1].startswith(card)


async def test_fetch_for_month_refuses_a_card_for_another_month() -> None:
    listing = fixture_page("energiebe", "tariff-cards_res_Variable.json")
    with (
        patch.object(energiebe, "fetch_text", AsyncMock(return_value=listing)),
        patch.object(energiebe, "fetch_pdf_text_layout", AsyncMock(return_value=_card(AUGUST))),
    ):
        assert (
            await energiebe.fetch_for_month(
                AsyncMock(), "energiebe_variable", REGION_FLANDERS, date(2026, 7, 1)
            )
            is None
        )


async def test_fetch_for_month_without_a_row_or_a_text_layer_is_none() -> None:
    listing = fixture_page("energiebe", "tariff-cards_res_Variable.json")
    unreadable = AsyncMock(side_effect=CardNotReadableError("card has no text layer"))
    with (
        patch.object(energiebe, "fetch_text", AsyncMock(return_value=listing)),
        patch.object(energiebe, "fetch_pdf_text_layout", unreadable),
    ):
        # The running month is never on the archive.
        assert (
            await energiebe.fetch_for_month(
                AsyncMock(), "energiebe_variable", REGION_FLANDERS, date(2026, 9, 1)
            )
            is None
        )
        # The 2025 cards up to November are page images.
        assert (
            await energiebe.fetch_for_month(
                AsyncMock(), "energiebe_variable", REGION_FLANDERS, date(2025, 6, 1)
            )
            is None
        )


async def test_fetch_for_month_raises_on_a_transient_failure() -> None:
    with (
        patch.object(
            energiebe,
            "fetch_text",
            AsyncMock(side_effect=ExtractorError("HTTP 503 fetching x")),
        ),
        pytest.raises(ExtractorError),
    ):
        await energiebe.fetch_for_month(
            AsyncMock(), "energiebe_variable", REGION_FLANDERS, date(2026, 8, 1)
        )


_INDEX_DOCUMENT = "Indexation_Parameters_5aad2d327b.pdf"
_INDEX_DOCUMENT_NOVEMBER = "Indexation_Parameters_5aad2d327b_2026-11-03.pdf"


def _index_text(name: str = _INDEX_DOCUMENT, reader: str = "layout") -> AsyncMock:
    return AsyncMock(return_value=fixture_text("energiebe", name, reader))


async def test_fetch_index_reads_the_indexation_document() -> None:
    """The October document ends with September, so the months after it are
    Trevion's, asked from October on, as a stand-in."""
    stand_in = AsyncMock(return_value={"2026-10": 88.05})
    with (
        patch.object(energiebe, "fetch_pdf_text_layout", _index_text()) as fetched,
        patch.object(energiebe, "fetch_pdf_text", AsyncMock()) as plain,
        patch.object(energiebe.trevion, "published_since", stand_in),
    ):
        table = await energiebe.fetch_index(AsyncMock())
    assert fetched.call_args.args[1].endswith("?key=Indexation")
    plain.assert_not_awaited()
    assert table["TTF_RLP"]["2026-09"] == pytest.approx(75.3)
    assert "2026-10" not in table["TTF_RLP"]
    assert table["TTF_RLP stand-in"] == {"2026-10": 88.05}
    assert stand_in.call_args.args[1] == date(2026, 10, 1)


async def test_fetch_index_reads_october_s_value_once_it_is_added() -> None:
    """The document of 3 November 2026 gives October itself, so Trevion is
    asked from November on and October is energie.be's own."""
    stand_in = AsyncMock(return_value={})
    with (
        patch.object(energiebe, "fetch_pdf_text_layout", _index_text(_INDEX_DOCUMENT_NOVEMBER)),
        patch.object(energiebe.trevion, "published_since", stand_in),
    ):
        table = await energiebe.fetch_index(AsyncMock())
    assert set(table) == {"TTF_RLP"}
    assert table["TTF_RLP"]["2026-10"] == pytest.approx(88.1)
    assert stand_in.call_args.args[1] == date(2026, 11, 1)


async def test_fetch_index_reads_the_plain_text_when_a_figure_comes_out_split() -> None:
    """pdfplumber splits a figure now and then ("11,2 1"); the table refuses
    the stray digit and the plain text is read instead."""
    split = fixture_text("energiebe", _INDEX_DOCUMENT, "layout").replace("7,53", "7,5 3")
    assert split != fixture_text("energiebe", _INDEX_DOCUMENT, "layout")
    with (
        patch.object(energiebe, "fetch_pdf_text_layout", AsyncMock(return_value=split)),
        patch.object(energiebe, "fetch_pdf_text", _index_text(reader="plain")) as plain,
        patch.object(energiebe.trevion, "published_since", AsyncMock(return_value={})),
    ):
        table = await energiebe.fetch_index(AsyncMock())
    plain.assert_awaited_once()
    assert table["TTF_RLP"]["2026-09"] == pytest.approx(75.3)


async def test_trevion_out_of_reach_leaves_energie_be_s_own_values() -> None:
    with (
        patch.object(energiebe, "fetch_pdf_text_layout", _index_text()),
        patch.object(
            energiebe.trevion,
            "published_since",
            AsyncMock(side_effect=ExtractorError("HTTP 503 fetching x")),
        ),
    ):
        table = await energiebe.fetch_index(AsyncMock())
    assert set(table) == {"TTF_RLP"}
    # Nothing from Trevion either when Trevion has no later month.
    with (
        patch.object(energiebe, "fetch_pdf_text_layout", _index_text()),
        patch.object(energiebe.trevion, "published_since", AsyncMock(return_value={})),
    ):
        assert set(await energiebe.fetch_index(AsyncMock())) == {"TTF_RLP"}


def _november(contract: str, name: str) -> SupplierSnapshot:
    """A card of the November 2026 template, read as fetch reads it."""
    return energiebe.parse_snapshot(
        contract, REGION_FLANDERS, _card(name), plain=fixture_text("energiebe", name, "plain")
    )


def test_the_november_2026_fixed_card_is_read() -> None:
    """From November 2026 the month has a title line of its own ("Tariefkaart
    november 2026 - Particulier", "Gas vast online") and the price and the
    standing charge share a row, which the layout reading prints as "35",
    "10,44", "€/jaar", "c€/kWh" on four lines. Such a card is read off its
    plain text, where each figure keeps its label."""
    snap = _november("energiebe_fixed", NOVEMBER_FIXED)
    assert snap.energy == FixedRates(price=approx(0.1044), yearly_fixed_fee=35.0)
    assert snap.publication_label == "2026-11"
    assert snap.valid_until == date(2026, 11, 30)
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.010929)),
        (None, pytest.approx(0.01183)),
    )
    assert snap.taxes.energy_contribution == 0.0


@pytest.mark.parametrize("restated", ["0,1044 €/kWh", "104,40 €/MWh", "10,44"])
def test_a_november_2026_price_in_another_unit_is_refused(restated: str) -> None:
    """On the plain reading the unit sits beside the price, "10,44 c€/kWh",
    and is held there."""
    layout = fixture_text("energiebe", NOVEMBER_FIXED, "layout")
    plain = fixture_text("energiebe", NOVEMBER_FIXED, "plain")
    assert plain.count("Energieprijs\n10,44 c€/kWh\n") == 1
    plain = plain.replace("Energieprijs\n10,44 c€/kWh\n", f"Energieprijs\n{restated}\n")
    with pytest.raises(ExtractorError, match="energy price in c€/kWh"):
        energiebe.parse_snapshot("energiebe_fixed", REGION_FLANDERS, layout, plain=plain)


def test_the_november_2026_variable_card_is_read() -> None:
    snap = _november("energiebe_variable", NOVEMBER_VARIABLE)
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    # "9,76" printed at "(1,014 x TTF_RLP+ 0,16) c€/kWh" excl. btw, fee 35.
    assert energy.price == pytest.approx(0.0976)
    assert energy.factor == pytest.approx(1.014 / 1000.0 * 1.06)
    assert energy.base == pytest.approx(0.0016 * 1.06)
    assert energy.yearly_fixed_fee == pytest.approx(35.0)
    assert snap.publication_label == "2026-11"


def test_a_november_2026_card_on_an_index_in_eur_mwh_is_refused() -> None:
    """The plain reading wraps the estimate's unit after its slash ("8,92
    c€/", "kWh."), and the formula is still held to the printed 9,76 at it.
    Restated on a TTF_RLP in EUR/MWh, the card would read a tenth."""
    layout = fixture_text("energiebe", NOVEMBER_VARIABLE, "layout")
    plain = fixture_text("energiebe", NOVEMBER_VARIABLE, "plain")
    for printed in ("(1,014 x TTF_RLP+ 0,16) c€/kWh", "8,92 c€/\nkWh."):
        assert plain.count(printed) == 1
    restated = plain.replace("(1,014 x TTF_RLP", "(0,1014 x TTF_RLP")
    with pytest.raises(ExtractorError, match=r"gives 1\.13 c€/kWh .* where the card prints 9\.76"):
        energiebe.parse_snapshot("energiebe_variable", REGION_FLANDERS, layout, plain=restated)
    restated = restated.replace("8,92 c€/\nkWh.", "89,2 €/MWh.")
    with pytest.raises(ExtractorError, match="no VNR estimate in c€/kWh"):
        energiebe.parse_snapshot("energiebe_variable", REGION_FLANDERS, layout, plain=restated)


@pytest.mark.parametrize("name", [NOVEMBER_FIXED, NOVEMBER_VARIABLE])
def test_the_november_2026_network_rows_are_read(name: str) -> None:
    """The plain reading wraps "Fluvius (Midden-" and "Vlaanderen)" over two
    lines above the row's figures, and the layout one prints "Fluvius
    (West)" under them."""
    contract = "energiebe_fixed" if name == NOVEMBER_FIXED else "energiebe_variable"
    snap = _november(contract, name)
    assert set(snap.dsos) == FLUVIUS_KEYS
    # "Fluvius (Midden-Vlaanderen) 2,32 16,33 0,91 86,71 0,1654 18,92"
    midden = snap.dsos[DSO_FLUVIUS_MIDDEN_VLAANDEREN]
    assert midden.tiers[TIER_T1].proportional == pytest.approx(0.0232)
    assert midden.tiers[TIER_T1].fixed_per_year == pytest.approx(16.33)
    assert midden.tiers[TIER_T2].fixed_per_year == pytest.approx(86.71)
    # "Fluvius (West) 2,69 19,03 1,05 101,02 0,1654 18,92"
    west = snap.dsos[DSO_FLUVIUS_WEST]
    assert west.tiers[TIER_T1].proportional == pytest.approx(0.0269)
    assert west.tiers[TIER_T2].fixed_per_year == pytest.approx(101.02)
    assert west.transport == pytest.approx(0.001654)
    assert west.metering_per_year == pytest.approx(18.92)


@pytest.mark.parametrize(
    ("contract", "name"),
    [("energiebe_fixed", NOVEMBER_VARIABLE), ("energiebe_variable", NOVEMBER_FIXED)],
)
def test_a_november_2026_card_of_the_other_product_is_refused(contract: str, name: str) -> None:
    """The product line under the title is what names the product."""
    with pytest.raises(ExtractorError, match=r"is not energie\.be"):
        _november(contract, name)


def test_a_november_2026_card_without_its_plain_text_is_refused() -> None:
    with pytest.raises(ExtractorError, match="plain text"):
        energiebe.parse_snapshot("energiebe_fixed", REGION_FLANDERS, _card(NOVEMBER_FIXED))


@pytest.mark.parametrize(("name", "plain_read"), [(NOVEMBER_FIXED, True), (FIXED, False)])
async def test_the_plain_text_is_fetched_for_the_november_2026_template_only(
    name: str, plain_read: bool
) -> None:
    """The plain reading is a second download of the card, so it is asked
    for only when the layout reading shows the November 2026 title."""
    plain = AsyncMock(return_value=fixture_text("energiebe", name, "plain"))
    with (
        patch.object(
            energiebe,
            "fetch_text",
            AsyncMock(return_value=fixture_page("energiebe", "contracts.json")),
        ),
        patch.object(energiebe, "fetch_pdf_text_layout", AsyncMock(return_value=_card(name))),
        patch.object(energiebe, "fetch_pdf_text", plain),
    ):
        snap = await energiebe.fetch(AsyncMock(), "energiebe_fixed", REGION_FLANDERS)
    assert plain.called is plain_read
    assert snap.publication_label == ("2026-11" if plain_read else "2026-09")


async def test_a_render_of_ours_logs_what_pypdf_skips_at_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The November 2026 cards write a few ToUnicode entries as five hex
    digits, which pypdf skips with a WARNING each time it reads them
    (electricity #165). Read by us, the card logs none of them above debug
    and its text is the same; read by anything else, pypdf logs them as
    before."""
    payload = (FIXTURES / "energiebe" / NOVEMBER_FIXED).read_bytes()
    caplog.set_level(logging.DEBUG)
    text = await _pdf.render_pdf("plain", "card", payload, extract_pdf_text)
    assert [
        r for r in caplog.records if r.name.startswith("pypdf") and r.levelno >= logging.WARNING
    ] == []
    assert any(
        r.name == _pdf.__name__ and r.levelno == logging.DEBUG and "Odd-length" in r.getMessage()
        for r in caplog.records
    )
    caplog.clear()
    assert await asyncio.to_thread(extract_pdf_text, payload) == text
    assert any(r.name == "pypdf._cmap" and r.levelno == logging.WARNING for r in caplog.records)


async def test_what_pypdf_skips_is_worded_only_where_it_is_shown(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A warning can quote megabytes of the card at each draw of a form:
    worded with nobody to read it, 2 000 of 10 MB took seconds."""
    worded: list[None] = []

    class _Quoted:
        def __str__(self) -> str:
            worded.append(None)
            return "x" * 400

    def render(_payload: bytes) -> str:
        logging.getLogger("pypdf.filters").warning("Ignoring %(value)s", {"value": _Quoted()})
        return "text"

    for level, lines in ((logging.INFO, 0), (logging.DEBUG, 1)):
        caplog.set_level(level, logger=_pdf.__name__)
        assert await _pdf.render_in_thread(render, b"") == "text"
        assert (len(worded), len(caplog.records)) == (lines, lines)
