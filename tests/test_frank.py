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

"""Frank Energie gas card extractor, against the September 2026 cards."""

from __future__ import annotations

import json
import re
import time
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest
from freezegun import freeze_time

from custom_components.be_gas_prices.bill import IndexValue, index_for
from custom_components.be_gas_prices.const import (
    DSO_FLUVIUS_ANTWERPEN,
    DSO_FLUVIUS_KEMPEN,
    DSO_FLUVIUS_WEST,
    FLUVIUS_KEYS,
    REGION_FLANDERS,
    REGION_WALLONIA,
    TIER_T1,
    TIER_T2,
    TIER_T3,
)
from custom_components.be_gas_prices.providers import frank, octaplus
from custom_components.be_gas_prices.providers._rates import IndexedRates
from custom_components.be_gas_prices.providers.base import ExtractorError, add_renamed
from custom_components.be_gas_prices.snapshot_codec import snapshot_from_json, snapshot_to_json
from tests import fixture_page, fixture_text

# pdfplumber takes 25 to 30 seconds over one of these cards on a Raspberry
# Pi, and the archive test reads two.
pytestmark = pytest.mark.timeout(180)

_PREFIX = "Frank Energie Tariefkaart "
STANDARD = _PREFIX + "Gas ZTP September 2026.pdf"
HV = _PREFIX + "Gas HV September 2026.pdf"
JN = _PREFIX + "Gas JN September 2026.pdf"
SLIM = _PREFIX + "Gas SL September 2026.pdf"
KORTING = _PREFIX + "Gas VT September 2026.pdf"
JULY = _PREFIX + "Gas ZTP Juli 2026.pdf"
MARCH = _PREFIX + "Gas ZTP Maart 2026.pdf"
JANUARY = _PREFIX + "Gas ZTP Januari 2026.pdf"
JANUARY_V2 = _PREFIX + "Gas ZTP Januari 2026 v2.pdf"
JANUARY_SL = _PREFIX + "Elektriciteit Gas ZTP SL Januari 2026.pdf"
# The November 2026 JN card Frank uploaded last on 30 October and the October
# card its waiver names, both listed in the Sanity answer of 4 November 2026,
# and Frank's first gas Plus card.
JN_NOVEMBER = _PREFIX + "Gas ZTP JN November 2026.pdf"
JN_OCTOBER = _PREFIX + "Gas ZTP JN Oktober 2026.pdf"
PLUS_NOVEMBER = _PREFIX + "Gas ZTP Plus November 2026.pdf"
# Frank's first cards in the wording of January 2027.
STANDARD_2027 = _PREFIX + "Gas ZTP Januari 2027.pdf"
JN_2027 = _PREFIX + "Gas ZTP JN Januari 2027.pdf"

SEPTEMBER_CARDS = {
    "frank_variable": STANDARD,
    "frank_variable_hv": HV,
    "frank_variable_jn": JN,
    "frank_variable_slim": SLIM,
    "frank_variable_korting": KORTING,
}

# Frank's cards do not print the index value their expected price is
# computed on. EBEM's cards print the same VNR estimate ("Geschatte ZTP
# (simulator)"): 62,20917 EUR/MWh for September 2026, 39,37696 for July and
# 27,11155 for January, and Frank's printed prices come out of it exactly.
VNR_SEPTEMBER = 62.20917


def _card(name: str) -> str:
    return fixture_text("frank", name, "layout")


def _assets() -> str:
    return fixture_page("frank", "sanity_gas_assets.json")


def _url(name: str) -> str:
    rows = json.loads(_assets())["result"]
    return str(next(r["url"] for r in rows if r["originalFilename"] == name))


def _assets_nov() -> str:
    return fixture_page("frank", "sanity_gas_assets_nov.json")


def _url_nov(name: str) -> str:
    """The newest upload of ``name``: the answer is newest first."""
    rows = json.loads(_assets_nov())["result"]
    return str(next(r["url"] for r in rows if r["originalFilename"] == name))


@pytest.mark.parametrize(
    ("contract", "price", "factor", "base", "fee"),
    [
        # "(0,1000 x M ZTP RLP0N EOD EEX + 0,46) x 1,06", 2,92 EUR/maand, 7,0818.
        ("frank_variable", 0.070818, 0.1, 0.46, 2.92),
        # "+ 0,2", 8,50 EUR/maand, 6,8062.
        ("frank_variable_hv", 0.068062, 0.1, 0.2, 8.50),
        # "(0,1010 x ... + 0,44)", 2,17 EUR/maand, 7,1265.
        ("frank_variable_jn", 0.071265, 0.101, 0.44, 2.17),
        ("frank_variable_slim", 0.070818, 0.1, 0.46, 2.92),
        ("frank_variable_korting", 0.070818, 0.1, 0.46, 2.92),
    ],
)
def test_each_tier_reads_its_formula(
    contract: str, price: float, factor: float, base: float, fee: float
) -> None:
    snap = frank.parse_snapshot(contract, REGION_FLANDERS, _card(SEPTEMBER_CARDS[contract]))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "M ZTP RLP0N EOD EEX"
    assert not energy.settled
    # The expected price "volgens methode VNR voor september 2026".
    assert energy.price == pytest.approx(price)
    # EURct/kWh with the index in EUR/MWh, times the formula's own 1,06.
    assert energy.factor == pytest.approx(factor / 100.0 * 1.06)
    assert energy.base == pytest.approx(base / 100.0 * 1.06)
    # Printed per month.
    assert energy.yearly_fixed_fee == pytest.approx(fee * 12)
    assert energy.at(VNR_SEPTEMBER) == pytest.approx(price, abs=5e-7)
    assert snap.publication_label == "2026-09"
    assert snap.valid_until == date(2026, 9, 30)
    assert snap.taxes.card_vat_rate == pytest.approx(0.06)
    assert snap.taxes.vat_rate == 0.0


def test_the_october_standard_card_drops_contract_from_its_title() -> None:
    """ "Tariefkaart gas variabel — oktober 2026", re-uploaded on 1 October
    without the word "contract"."""
    text = _card(_PREFIX + "Gas ZTP Oktober 2026.pdf")
    assert text.lstrip().startswith("Tariefkaart gas variabel — oktober 2026")
    snap = frank.parse_snapshot("frank_variable", REGION_FLANDERS, text)
    assert snap.publication_label == "2026-10"
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.base == pytest.approx(0.46 / 100.0 * 1.06)
    with pytest.raises(ExtractorError):
        frank.parse_snapshot("frank_variable_slim", REGION_FLANDERS, text)


def test_the_re_uploaded_october_standard_card_names_no_tier() -> None:
    """ "Frank Energie Variabel — oktober 2026", re-uploaded on 2 October
    with the figures of the card it replaced."""
    text = _card(_PREFIX + "Gas ZTP Oktober 2026 v2.pdf")
    assert text.lstrip().startswith("Frank Energie Variabel — oktober 2026")
    snap = frank.parse_snapshot("frank_variable", REGION_FLANDERS, text)
    assert snap.publication_label == "2026-10"
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.factor == pytest.approx(0.1 / 100.0 * 1.06)
    assert energy.base == pytest.approx(0.46 / 100.0 * 1.06)
    assert energy.yearly_fixed_fee == pytest.approx(2.92 * 12)
    for other in ("frank_variable_hv", "frank_variable_jn", "frank_variable_korting"):
        with pytest.raises(ExtractorError):
            frank.parse_snapshot(other, REGION_FLANDERS, text)


def test_the_october_korting_card_is_titled_vt() -> None:
    """ "Frank Energie Variabel — VT ZTP — oktober 2026": the tier is named as
    its file always was, with the same formula and fee."""
    text = _card(_PREFIX + "Gas ZTP VT Oktober 2026.pdf")
    snap = frank.parse_snapshot("frank_variable_korting", REGION_FLANDERS, text)
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.factor == pytest.approx(0.1 / 100.0 * 1.06)
    assert energy.base == pytest.approx(0.46 / 100.0 * 1.06)
    assert energy.yearly_fixed_fee == pytest.approx(2.92 * 12)
    assert snap.publication_label == "2026-10"
    with pytest.raises(ExtractorError):
        frank.parse_snapshot("frank_variable_hv", REGION_FLANDERS, text)


@pytest.mark.parametrize("contract", sorted(SEPTEMBER_CARDS))
@pytest.mark.parametrize("card", sorted(SEPTEMBER_CARDS))
def test_a_tier_refuses_every_other_tiers_card(contract: str, card: str) -> None:
    """The title is the only place a card names its tier."""
    text = _card(SEPTEMBER_CARDS[card])
    if contract == card:
        assert frank.parse_snapshot(contract, REGION_FLANDERS, text).contract == contract
    else:
        with pytest.raises(ExtractorError):
            frank.parse_snapshot(contract, REGION_FLANDERS, text)


def test_dso_table_rebuilt_from_one_figure_per_line() -> None:
    snap = frank.parse_snapshot("frank_variable", REGION_FLANDERS, _card(STANDARD))
    assert set(snap.dsos) == FLUVIUS_KEYS
    # "Antwerpen / 18,92 / 0,1654 / 2,26 / 15,68 / 0,91 / 83,22": databeheer,
    # transport, then proportional before fixed within each tier.
    antwerpen = snap.dsos[DSO_FLUVIUS_ANTWERPEN]
    assert antwerpen.metering_per_year == pytest.approx(18.92)
    assert antwerpen.transport == pytest.approx(0.001654)
    assert antwerpen.tiers[TIER_T1].proportional == pytest.approx(0.0226)
    assert antwerpen.tiers[TIER_T1].fixed_per_year == pytest.approx(15.68)
    assert antwerpen.tiers[TIER_T2].proportional == pytest.approx(0.0091)
    assert antwerpen.tiers[TIER_T2].fixed_per_year == pytest.approx(83.22)
    assert TIER_T3 not in antwerpen.tiers
    assert snap.dsos[DSO_FLUVIUS_KEMPEN].tiers[TIER_T1].proportional == pytest.approx(0.0227)
    # West shares its line with its first figure.
    west = snap.dsos[DSO_FLUVIUS_WEST]
    assert west.metering_per_year == pytest.approx(18.92)
    assert west.tiers[TIER_T2].proportional == pytest.approx(0.0106)
    assert west.tiers[TIER_T2].fixed_per_year == pytest.approx(101.02)


def test_levies_as_printed() -> None:
    snap = frank.parse_snapshot("frank_variable", REGION_FLANDERS, _card(STANDARD))
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.0109286)),
        (None, pytest.approx(0.0118296)),
    )
    # No contribution row from August 2026, the month the law zeroed it.
    assert snap.taxes.energy_contribution == 0.0
    assert snap.taxes.connection_fee == 0.0
    assert snap.taxes.osp_by_caliber is None


def test_july_card_still_prints_the_contribution() -> None:
    snap = frank.parse_snapshot("frank_variable", REGION_FLANDERS, _card(JULY))
    assert snap.publication_label == "2026-07"
    assert snap.taxes.energy_contribution == pytest.approx(0.001057)
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.008724)),
        (None, pytest.approx(0.009332)),
    )
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.at(39.37696) == pytest.approx(0.046616, abs=5e-7)


def test_a_card_before_august_without_the_contribution_is_refused() -> None:
    text = _card(JULY).replace("Bijdrage op Energie", "Bijdrage")
    with pytest.raises(ExtractorError):
        frank.parse_snapshot("frank_variable", REGION_FLANDERS, text)


def test_slim_title_as_sl_and_the_title_wins_over_the_sentence() -> None:
    """January 2026: the title's tier reads "SL", the price line "VREG",
    and the sentence under the title "getekend in december 2026"."""
    snap = frank.parse_snapshot("frank_variable_slim", REGION_FLANDERS, _card(JANUARY_SL))
    assert snap.publication_label == "2026-01"
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.price == pytest.approx(0.033614)
    assert energy.at(27.11155) == pytest.approx(0.033614, abs=5e-7)


def test_the_clipped_march_2026_cards_are_refused() -> None:
    """Every line lost its last character: "maart 202", "2,9" for 2,92."""
    with pytest.raises(ExtractorError):
        frank.parse_snapshot("frank_variable", REGION_FLANDERS, _card(MARCH))


def test_only_flanders() -> None:
    with pytest.raises(ExtractorError):
        frank.parse_snapshot("frank_variable", REGION_WALLONIA, _card(STANDARD))
    assert all(c.regions == {REGION_FLANDERS} for c in frank.EXTRACTOR.contracts)


def test_index_page() -> None:
    values = frank.parse_index_page(fixture_page("frank", "voorwaarden_nl.html"))[
        "M ZTP RLP0N EOD EEX"
    ]
    assert values["2026-08"] == pytest.approx(61.9)
    assert values["2026-07"] == pytest.approx(53.04)
    assert values["2025-02"] == pytest.approx(51.09)
    assert values["2023-08"] == pytest.approx(33.2083)
    assert "2026-09" not in values
    assert len(values) == 37


async def test_fetch_takes_the_newest_month_of_the_tier() -> None:
    with (
        patch.object(frank, "fetch_text", AsyncMock(return_value=_assets())),
        patch.object(frank, "fetch_pdf_text_layout", AsyncMock(return_value=_card(HV))) as fetched,
    ):
        snap = await frank.fetch(AsyncMock(), "frank_variable_hv", REGION_FLANDERS)
    assert fetched.call_args.args[1] == _url(HV)
    assert snap.source_url == _url(HV)
    assert snap.publication_label == "2026-09"


async def test_a_long_file_name_is_read_past_in_time() -> None:
    """A name of "Gas" over and over with no month, the shape the file name
    pattern once ran to the end of from every "Gas": 32 kB of it in the
    Sanity answer held the event loop for 19,5 s. The tier's card is still
    the one the real rows give."""
    answer = json.loads(_assets())
    answer["result"].insert(
        0,
        {
            "originalFilename": "Gas " * 8000,
            "url": "https://cdn.sanity.io/files/8navd656/production-be/x.pdf",
            "_createdAt": "2026-10-30T00:00:00Z",
        },
    )
    with (
        patch.object(frank, "fetch_text", AsyncMock(return_value=json.dumps(answer))),
        patch.object(frank, "fetch_pdf_text_layout", AsyncMock(return_value=_card(HV))) as fetched,
    ):
        started = time.monotonic()
        await frank.fetch(AsyncMock(), "frank_variable_hv", REGION_FLANDERS)
        assert time.monotonic() - started < 1.0
    assert fetched.call_args.args[1] == _url(HV)


@freeze_time("2026-11-06 12:00:00+01:00")
@pytest.mark.parametrize(
    "url",
    [
        "https://192.168.1.1/files/8navd656/production-be/x.pdf",
        "http://cdn.sanity.io/files/8navd656/production-be/x.pdf",
        "https://cdn.sanity.io.example.net/files/8navd656/production-be/x.pdf",
        "https://cdn.sanity.io@192.168.1.1/files/8navd656/production-be/x.pdf",
        "https://cdn.sanity.io/files/anotherid/production-be/x.pdf",
    ],
)
async def test_a_card_link_off_the_datasets_files_is_passed_over(url: str) -> None:
    """Every gas upload Sanity lists is a file of the dataset the query
    reads, on cdn.sanity.io. A link anywhere else, which a tampered answer
    could give to reach a host on the household's network, is never fetched,
    even as the tier's newest month."""
    answer = json.loads(_assets())
    answer["result"].insert(
        0,
        {
            "originalFilename": _PREFIX + "Gas ZTP HV Oktober 2026.pdf",
            "url": url,
            "_createdAt": "2026-10-30T13:59:39Z",
        },
    )
    with (
        patch.object(frank, "fetch_text", AsyncMock(return_value=json.dumps(answer))),
        patch.object(frank, "fetch_pdf_text_layout", AsyncMock(return_value=_card(HV))) as fetched,
    ):
        snap = await frank.fetch(AsyncMock(), "frank_variable_hv", REGION_FLANDERS)
    assert [call.args[1] for call in fetched.call_args_list] == [_url(HV)]
    assert snap.publication_label == "2026-09"


@freeze_time("2026-08-31 12:00:00+02:00")
async def test_fetch_keeps_the_running_month_until_the_next_one_begins() -> None:
    """September's cards were uploaded on 31 August: that day is still
    priced on August's."""
    august = _PREFIX + "Gas ZTP HV  Augustus 2026.pdf"
    with (
        patch.object(frank, "fetch_text", AsyncMock(return_value=_assets())),
        patch.object(frank, "fetch_pdf_text_layout", AsyncMock(return_value=_card(HV))) as fetched,
    ):
        await frank.fetch(AsyncMock(), "frank_variable_hv", REGION_FLANDERS)
    assert fetched.call_args.args[1] == _url(august)


def test_the_korting_tier_is_withdrawn_in_november_2026() -> None:
    """Frank uploaded no November 2026 card for Korting (VT) while its other
    tiers had theirs on 30 October, and its conditions page lists theirs
    alone on 4 November."""
    withdrawn = {c.id: c.withdrawn for c in frank.EXTRACTOR.contracts if c.withdrawn is not None}
    assert withdrawn == {"frank_variable_korting": date(2026, 11, 1)}


async def test_a_withdrawn_tier_is_not_fetched_but_its_past_months_are() -> None:
    """Households on Korting keep its last card: nothing asks Sanity for a
    current one, and a past month is still read off its own upload."""
    queried = AsyncMock(return_value=_assets())
    fetched = AsyncMock(return_value=_card(KORTING))
    with (
        patch.object(frank, "fetch_text", queried),
        patch.object(frank, "fetch_pdf_text_layout", fetched),
    ):
        with pytest.raises(
            ExtractorError,
            match="Frank Energie withdrew Frank Energie Gas Variabel Korting on 2026-11-01",
        ):
            await frank.fetch(AsyncMock(), "frank_variable_korting", REGION_FLANDERS)
        queried.assert_not_called()
        snap = await frank.fetch_for_month(
            AsyncMock(), "frank_variable_korting", REGION_FLANDERS, date(2026, 9, 1)
        )
    assert snap is not None
    assert snap.publication_label == "2026-09"
    assert fetched.call_args.args[1] == _url(KORTING)


@freeze_time("2026-11-04 12:00:00+01:00")
async def test_the_november_jn_card_bills_the_subscription_it_waives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The November 2026 JN card prints its subscription as 0,00 and waives
    it for a contract's first twelve months, after which the October card's
    applies: its 2,17 a month is billed, twelve months of it waived for a
    contract signed on the card, and the October card is read once."""
    monkeypatch.setattr(frank, "_NAMED_FEES", {})
    texts = {_url_nov(JN_NOVEMBER): _card(JN_NOVEMBER), _url_nov(JN_OCTOBER): _card(JN_OCTOBER)}
    fetched = AsyncMock(side_effect=lambda _s, url: texts[url])
    with (
        patch.object(frank, "fetch_text", AsyncMock(return_value=_assets_nov())),
        patch.object(frank, "fetch_pdf_text_layout", fetched),
    ):
        snap = await frank.fetch(AsyncMock(), "frank_variable_jn", REGION_FLANDERS)
        again = await frank.fetch(AsyncMock(), "frank_variable_jn", REGION_FLANDERS)
    assert snap.publication_label == "2026-11"
    assert snap.energy.yearly_fixed_fee == pytest.approx(2.17 * 12)
    assert snap.fee_waived_months == 12
    assert again == snap
    assert [call.args[1] for call in fetched.call_args_list] == [
        _url_nov(JN_NOVEMBER),
        _url_nov(JN_OCTOBER),
        _url_nov(JN_NOVEMBER),
    ]
    # Stored with its waiver, which a card waiving nothing does not carry.
    blob = snapshot_to_json(snap)
    assert blob["fee_waived_months"] == 12
    assert snapshot_from_json(blob) == snap
    older = {key: value for key, value in blob.items() if key != "fee_waived_months"}
    assert snapshot_from_json({**older, "schema": 2}).fee_waived_months == 0


@freeze_time("2026-11-04 12:00:00+01:00")
async def test_a_waiver_over_more_months_than_two_digits_is_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A count no card prints would push the waiver's end past any date the
    bill can reach: the card is refused as one whose footnote is not read."""
    monkeypatch.setattr(frank, "_NAMED_FEES", {})
    text, n = re.subn(
        r"eerste(\s+)12(\s+)maanden", r"eerste\g<1>120\g<2>maanden", _card(JN_NOVEMBER)
    )
    assert n == 1
    with (
        patch.object(frank, "fetch_text", AsyncMock(return_value=_assets_nov())),
        patch.object(frank, "fetch_pdf_text_layout", AsyncMock(return_value=text)),
        pytest.raises(ExtractorError, match="footnote not read"),
    ):
        await frank.fetch(AsyncMock(), "frank_variable_jn", REGION_FLANDERS)


@pytest.mark.parametrize(
    "named", ["Gas ZTP - HV - Oktober 2026", "Gas ZTP - JN - November 2026", "Gas ZTP - JN"]
)
@freeze_time("2026-11-04 12:00:00+01:00")
async def test_a_waiver_naming_no_earlier_card_of_its_tier_is_refused(
    monkeypatch: pytest.MonkeyPatch, named: str
) -> None:
    """Another tier's card, the card itself or no month: the subscription
    billed after the waiver would be a guess, and naming its own month the
    card would be asked for itself."""
    monkeypatch.setattr(frank, "_NAMED_FEES", {})
    text = _card(JN_NOVEMBER).replace("Gas ZTP - JN - Oktober 2026", named)
    queried = AsyncMock(return_value=_assets_nov())
    with (
        patch.object(frank, "fetch_text", queried),
        patch.object(frank, "fetch_pdf_text_layout", AsyncMock(return_value=text)),
        pytest.raises(ExtractorError, match="waives its subscription in a way not priced"),
    ):
        await frank.fetch(AsyncMock(), "frank_variable_jn", REGION_FLANDERS)
    assert queried.await_count == 1


@pytest.mark.parametrize(
    ("printed", "lowered"),
    [
        # Lowered to 1,00 a month and printed so: read as a waiver, twelve
        # months would be billed none of that 1,00.
        ("1,00*", "€ 1,00 per maand"),
        # The footnote and the figure above it disagreeing, either way.
        ("0,00*", "€ 1,00 per maand"),
        ("1,00*", "€ 0,00 per maand"),
    ],
)
@freeze_time("2026-11-04 12:00:00+01:00")
async def test_a_subscription_lowered_to_another_amount_than_nothing_is_refused(
    monkeypatch: pytest.MonkeyPatch, printed: str, lowered: str
) -> None:
    """The footnote says what the subscription is lowered to, "verlaagd naar
    € 0,00 per maand", under a printed "0,00*". Only that is a waiver: the
    waived months are billed no subscription at all."""
    monkeypatch.setattr(frank, "_NAMED_FEES", {})
    card = _card(JN_NOVEMBER)
    footnote = "verlaagd naar € 0,00 per maand"
    assert card.count("0,00*") == 1 and card.count(footnote) == 1
    text = card.replace("0,00*", printed).replace(footnote, f"verlaagd naar {lowered}")
    with (
        patch.object(frank, "fetch_text", AsyncMock(return_value=_assets_nov())),
        patch.object(frank, "fetch_pdf_text_layout", AsyncMock(return_value=text)),
        pytest.raises(ExtractorError, match="waives its subscription in a way not priced"),
    ):
        await frank.fetch(AsyncMock(), "frank_variable_jn", REGION_FLANDERS)


@pytest.mark.parametrize(
    ("printed", "worded"),
    [
        # The footnote worded another way, its mark left.
        ("0,00*", "Gedurende het eerste jaar van het contract betaal je geen"),
        ("0,00*", "korting op je abonnement"),
        # The mark gone with it.
        ("0,00", "korting op je abonnement"),
        # A subscription printed, under a footnote no longer read.
        ("2,17*", "korting op je abonnement"),
    ],
)
@freeze_time("2026-11-04 12:00:00+01:00")
async def test_a_subscription_under_a_footnote_not_read_is_refused(
    monkeypatch: pytest.MonkeyPatch, printed: str, worded: str
) -> None:
    """Read as it stands, "0,00*" with its waiver reworded billed every JN
    household, those past their first year too, no subscription at all."""
    monkeypatch.setattr(frank, "_NAMED_FEES", {})
    card = _card(JN_NOVEMBER)
    waiver = "maandelijkse korting op de abonnementskosten"
    assert card.count("0,00*") == 1 and waiver in " ".join(card.split())
    text = re.sub(r"maandelijkse\s+korting\s+op\s+de\s+abonnementskosten", worded, card)
    text = text.replace("0,00*", printed)
    with (
        patch.object(frank, "fetch_text", AsyncMock(return_value=_assets_nov())),
        patch.object(frank, "fetch_pdf_text_layout", AsyncMock(return_value=text)),
        pytest.raises(ExtractorError, match="with a footnote not read"),
    ):
        await frank.fetch(AsyncMock(), "frank_variable_jn", REGION_FLANDERS)


def test_the_plus_card_reads_as_the_standard_tier_from_november_2026() -> None:
    """Frank's first gas Plus card, its tier titled "Plus ZTP" for November
    2026: the standard tier's formula and 2,92 a month, read for Plus
    alone."""
    assert "frank_variable_plus" in {c.id for c in frank.EXTRACTOR.contracts}
    snap = frank.parse_snapshot("frank_variable_plus", REGION_FLANDERS, _card(PLUS_NOVEMBER))
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.factor == pytest.approx(0.1 / 100.0 * 1.06)
    assert energy.base == pytest.approx(0.46 / 100.0 * 1.06)
    assert energy.yearly_fixed_fee == pytest.approx(2.92 * 12)
    assert snap.valid_until == date(2026, 11, 30)
    assert snap.fee_waived_months == 0
    assert set(snap.dsos) == set(FLUVIUS_KEYS)
    with pytest.raises(ExtractorError):
        frank.parse_snapshot("frank_variable", REGION_FLANDERS, _card(PLUS_NOVEMBER))
    with pytest.raises(ExtractorError):
        frank.parse_snapshot("frank_variable_plus", REGION_FLANDERS, _card(STANDARD))


def test_the_january_2027_card_reads_under_its_new_index_name() -> None:
    """The cards of January 2027 name the index "M ZTP rek gem EOD EEX" and
    head the text below the network table "Informatie over je tariefformule",
    and they set no fee for leaving early."""
    text = _card(STANDARD_2027)
    snap = frank.parse_snapshot("frank_variable", REGION_FLANDERS, text)
    energy = snap.energy
    assert isinstance(energy, IndexedRates)
    assert energy.index == "M ZTP rek gem EOD EEX"
    assert energy.formula == (
        "Formule Gasprijs: (0,1000 x M ZTP rek gem EOD EEX + 0,46) x 1,06 in EURct/kWh"
    )
    assert energy.factor == pytest.approx(0.1 / 100.0 * 1.06)
    assert energy.base == pytest.approx(0.46 / 100.0 * 1.06)
    assert energy.price == pytest.approx(0.068583)
    assert energy.yearly_fixed_fee == pytest.approx(2.92 * 12)
    assert snap.publication_label == "2027-01"
    assert snap.valid_until == date(2027, 1, 31)
    assert snap.minimum_fee is None
    assert snap.taxes.excise_bands == (
        (12000.0, pytest.approx(0.0120734)),
        (None, pytest.approx(0.0129744)),
    )
    assert set(snap.dsos) == set(FLUVIUS_KEYS)
    antwerpen = snap.dsos[DSO_FLUVIUS_ANTWERPEN]
    assert antwerpen.metering_per_year == pytest.approx(19.59)
    assert antwerpen.transport == pytest.approx(0.001717)
    assert antwerpen.tiers[TIER_T1].proportional == pytest.approx(0.0222)
    assert antwerpen.tiers[TIER_T1].fixed_per_year == pytest.approx(15.20)
    assert antwerpen.tiers[TIER_T2].proportional == pytest.approx(0.0091)
    assert antwerpen.tiers[TIER_T2].fixed_per_year == pytest.approx(80.69)


def test_an_index_under_a_name_not_seen_is_refused() -> None:
    """A name no card has printed is not taken for either of the two."""
    text = _card(STANDARD_2027).replace("rek gem", "gem")
    with pytest.raises(ExtractorError, match="formula"):
        frank.parse_snapshot("frank_variable", REGION_FLANDERS, text)


@freeze_time("2027-01-02 12:00:00+01:00")
async def test_the_january_2027_jn_card_still_names_october_s_subscription(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(frank, "_NAMED_FEES", {})
    files = "https://cdn.sanity.io/files/8navd656/production-be/"
    october, january = f"{files}october.pdf", f"{files}january.pdf"
    listed = [
        {"originalFilename": JN_2027, "url": january, "_createdAt": "2026-12-30T13:38:59Z"},
        {"originalFilename": JN_OCTOBER, "url": october, "_createdAt": "2026-09-30T08:00:00Z"},
    ]
    texts = {january: _card(JN_2027), october: _card(JN_OCTOBER)}
    with (
        patch.object(frank, "fetch_text", AsyncMock(return_value=json.dumps({"result": listed}))),
        patch.object(
            frank, "fetch_pdf_text_layout", AsyncMock(side_effect=lambda _s, url: texts[url])
        ),
    ):
        snap = await frank.fetch(AsyncMock(), "frank_variable_jn", REGION_FLANDERS)
    assert snap.publication_label == "2027-01"
    assert snap.energy.price == pytest.approx(0.069008)
    assert snap.energy.yearly_fixed_fee == pytest.approx(2.17 * 12)
    assert snap.fee_waived_months == 12


async def test_fetch_for_month_skips_an_upload_carrying_another_tier() -> None:
    """ "Gas ZTP Januari 2026 v2.pdf" is the Korting card, uploaded after the
    standard tier's own January card."""
    texts = {_url(JANUARY_V2): _card(JANUARY_V2), _url(JANUARY): _card(JANUARY)}
    with (
        patch.object(frank, "fetch_text", AsyncMock(return_value=_assets())) as queried,
        patch.object(
            frank, "fetch_pdf_text_layout", AsyncMock(side_effect=lambda _s, url: texts[url])
        ) as fetched,
    ):
        snap = await frank.fetch_for_month(
            AsyncMock(), "frank_variable", REGION_FLANDERS, date(2026, 1, 1)
        )
    assert snap is not None
    assert snap.source_url == _url(JANUARY)
    assert snap.valid_until == date(2026, 1, 31)
    assert [call.args[1] for call in fetched.call_args_list] == [_url(JANUARY_V2), _url(JANUARY)]
    query = queried.call_args.kwargs["params"]["query"]
    assert 'match "*Januari*"' in query
    assert 'match "*2026*"' in query


async def test_fetch_for_month_refuses_a_card_for_another_month() -> None:
    with (
        patch.object(frank, "fetch_text", AsyncMock(return_value=_assets())),
        patch.object(frank, "fetch_pdf_text_layout", AsyncMock(return_value=_card(STANDARD))),
    ):
        assert (
            await frank.fetch_for_month(
                AsyncMock(), "frank_variable", REGION_FLANDERS, date(2026, 8, 1)
            )
            is None
        )


async def test_fetch_for_month_of_a_clipped_card_is_none() -> None:
    with (
        patch.object(frank, "fetch_text", AsyncMock(return_value=_assets())),
        patch.object(frank, "fetch_pdf_text_layout", AsyncMock(return_value=_card(MARCH))),
    ):
        assert (
            await frank.fetch_for_month(
                AsyncMock(), "frank_variable", REGION_FLANDERS, date(2026, 3, 1)
            )
            is None
        )


async def test_fetch_for_month_raises_on_a_transient_failure() -> None:
    with (
        patch.object(frank, "fetch_text", AsyncMock(side_effect=ExtractorError("HTTP 503 x"))),
        pytest.raises(ExtractorError),
    ):
        await frank.fetch_for_month(
            AsyncMock(), "frank_variable", REGION_FLANDERS, date(2026, 8, 1)
        )


@freeze_time("2026-09-15 12:00:00+02:00")
async def test_probe_is_the_newest_upload_time_and_the_running_month() -> None:
    with patch.object(frank, "fetch_text", AsyncMock(return_value=_assets())):
        assert (
            await frank.probe(AsyncMock(), "frank_variable", REGION_FLANDERS)
            == "2026-08-31T08:17:54Z 2026-09"
        )
    with patch.object(frank, "fetch_text", AsyncMock(side_effect=ExtractorError("HTTP 503 x"))):
        assert await frank.probe(AsyncMock(), "frank_variable", REGION_FLANDERS) is None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_fetch_index_reads_the_terms_page() -> None:
    """August is on the page in September: OCTA+ is not asked."""
    with (
        patch.object(
            frank,
            "fetch_text",
            AsyncMock(return_value=fixture_page("frank", "voorwaarden_nl.html")),
        ) as fetched,
        patch.object(octaplus, "published_index", AsyncMock()) as lender,
    ):
        table = await frank.fetch_index(AsyncMock())
    assert fetched.call_args.args[1] == "https://www.frankenergie.be/nl/voorwaarden"
    assert table["M ZTP RLP0N EOD EEX"]["2026-08"] == pytest.approx(61.9)
    assert set(table) == {"M ZTP RLP0N EOD EEX", "M ZTP rek gem EOD EEX stand-in"}
    lender.assert_not_awaited()


@pytest.mark.freeze_time("2027-02-03 10:00:00+01:00")
async def test_the_renamed_index_is_priced_on_the_one_before_until_frank_publishes_it() -> None:
    """The cards of January 2027 are priced on Frank's RLP0N values, and on
    OCTA+'s after its newest, provisional; a column under the new name wins
    the months it gives."""
    page = fixture_page("frank", "voorwaarden_nl.html")
    lent = {"ZTP RLP M": {"2026-08": 61.899, "2027-01": 58.2}}
    old, new = "M ZTP RLP0N EOD EEX", "M ZTP rek gem EOD EEX"
    with patch.object(octaplus, "published_index", AsyncMock(return_value=lent)):
        with patch.object(frank, "fetch_text", AsyncMock(return_value=page)):
            before = await frank.fetch_index(AsyncMock())
        # The column beside it under the new name, as a page to come might.
        renamed = page.replace("M TTF RLP0N EOD EEX", new)
        assert renamed != page
        with patch.object(frank, "fetch_text", AsyncMock(return_value=renamed)):
            after = await frank.fetch_index(AsyncMock())
    assert index_for(before, new, "2026-08") == IndexValue(61.9, "2026-08", stand_in=True)
    assert index_for(before, new, "2027-01") == IndexValue(58.2, "2027-01", stand_in=True)
    assert index_for(before, old, "2026-08") == IndexValue(61.9, "2026-08")
    month = max(after[new])
    assert index_for(after, new, month) == IndexValue(after[new][month], month)
    assert after[new] != after[old]
    assert after[old] == before[old]
    assert index_for(after, new, "2027-01") == IndexValue(58.2, "2027-01", stand_in=True)


def test_the_renamed_index_takes_the_months_before_its_first_too() -> None:
    """A new installation has no table of before the first value under the new
    name, and January's months would have none at all."""
    old, new = "M ZTP RLP0N EOD EEX", "M ZTP rek gem EOD EEX"
    table = {old: {"2026-12": 88.0, "2027-01": 58.2, "2027-02": 55.0}, new: {"2027-02": 54.8}}
    add_renamed(table, old, new)
    assert index_for(table, new, "2027-01") == IndexValue(58.2, "2027-01", stand_in=True)
    assert index_for(table, new, "2027-02") == IndexValue(54.8, "2027-02")
    assert index_for(table, new, "2027-03") == IndexValue(54.8, "2027-02")


def test_a_page_with_the_renamed_index_alone_is_read() -> None:
    page = fixture_page("frank", "voorwaarden_nl.html").replace(
        "M ZTP RLP0N EOD EEX", "M ZTP rek gem EOD EEX"
    )
    table = frank.parse_index_page(page)
    assert set(table) == {"M ZTP rek gem EOD EEX"}
    assert table["M ZTP rek gem EOD EEX"]["2026-08"] == pytest.approx(61.9)


@pytest.mark.freeze_time("2026-11-15 10:00:00+01:00")
async def test_months_frank_has_not_published_take_octaplus_s_value() -> None:
    page = AsyncMock(return_value=fixture_page("frank", "voorwaarden_nl.html"))
    lent = {"ZTP RLP M": {"2026-08": 61.899, "2026-09": 75.318, "2026-10": 87.893}}
    with (
        patch.object(frank, "fetch_text", page),
        patch.object(octaplus, "published_index", AsyncMock(return_value=lent)),
    ):
        table = await frank.fetch_index(AsyncMock())
    index = "M ZTP RLP0N EOD EEX"
    assert index_for(table, index, "2026-08") == IndexValue(61.9, "2026-08")
    assert index_for(table, index, "2026-10") == IndexValue(87.893, "2026-10", stand_in=True)


@pytest.mark.parametrize("err", [ExtractorError("HTTP 503 fetching x"), ValueError("x")])
@pytest.mark.freeze_time("2026-11-15 10:00:00+01:00")
async def test_octaplus_out_of_reach_leaves_frank_s_own_values(err: Exception) -> None:
    page = fixture_page("frank", "voorwaarden_nl.html")
    with (
        patch.object(frank, "fetch_text", AsyncMock(return_value=page)),
        patch.object(octaplus, "published_index", AsyncMock(side_effect=err)),
    ):
        table = await frank.fetch_index(AsyncMock())
    own = frank.parse_index_page(page)
    assert table == {**own, "M ZTP rek gem EOD EEX stand-in": own["M ZTP RLP0N EOD EEX"]}


def test_the_terms_page_links_the_gas_tiers_sold() -> None:
    """The page of 29 September 2026 links Korting's VT card and no Plus,
    the page of 5 November links Plus's and no VT."""
    tiers = {"frank_variable", "frank_variable_hv", "frank_variable_jn", "frank_variable_slim"}
    september = frank.parse_catalog(fixture_page("frank", "voorwaarden_nl.html"))
    assert september == tiers | {"frank_variable_korting"}
    november = frank.parse_catalog(fixture_page("frank", "voorwaarden_nl_2026-11.html"))
    assert november == tiers | {"frank_variable_plus"}


def test_a_gas_card_no_contract_reads_is_named() -> None:
    page = fixture_page("frank", "voorwaarden_nl_2026-11.html")
    page = page.replace("(ZTP) Plus", "(ZTP) Flex").replace("Gas Variabel (ZTP) Slim", "Gas Vast")
    found = frank.parse_catalog(page)
    assert {"frank_variable_flex", "frank_gas_vast"} <= found
    assert not found & {"frank_variable_plus", "frank_variable_slim"}


async def test_discover_reads_the_terms_page() -> None:
    assert frank.EXTRACTOR.discover is frank.discover
    page = fixture_page("frank", "voorwaarden_nl_2026-11.html")
    with patch.object(frank, "fetch_text", AsyncMock(return_value=page)) as fetched:
        found = await frank.discover(AsyncMock())
    assert fetched.call_args.args[1] == "https://www.frankenergie.be/nl/voorwaarden"
    assert "frank_variable_plus" in found


def test_a_file_month_spelled_with_a_unicode_look_alike_is_no_month() -> None:
    """Unicode case folding matches "ſ" for "s", which no month name reads."""
    assert frank._file_month("Gas Variabel ſeptember 2026") is None
    assert frank._file_month("Gas Variabel september 2026") == ("Variabel", date(2026, 9, 1))
