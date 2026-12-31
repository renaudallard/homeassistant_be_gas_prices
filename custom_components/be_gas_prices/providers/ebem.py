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

"""EBEM gas tariff card extractor.

EBEM (Merksplas) sells two residential gas products in Flanders, both
open-ended and variable: Aardgas Variabel and G@S+, the web-only one. They
share one monthly PDF, linked from the tariff page under an opaque media
folder that changes with every file:

    https://www.ebem.be/tarieven/
        /media/<hash>/ebem_tariefkaart-gas-MM-YYYY.pdf

From January 2027 each product, and household and small business, have a
card of their own (the law of 12 July 2026), named with the month last:

        /media/<hash>/ebem_tariefkaart-aardgas-variabel-27_01-hh-YYYY-MM.pdf

Every gas card of the month is read, and the one that heads its block with
the product and is priced at a household's VAT rate is taken.

The same page keeps every past month, which makes it the archive. Names
before 2025 break the pattern (``gas-10-2024_web2.pdf``,
``gas-09-20244_web.pdf``, ``gas-mei-2023_web.pdf``), and those cards print
the Fluvius areas that no longer exist, so they are left alone.

Both products index on ZTP weighted by the average Flemish RLP ("ZTP" over
"RLP0" in the formula cell): 0,105 ZTP + base in c EUR/kWh excluding VAT,
with ZTP in EUR/MWh. The card cannot know the delivery month's value ("Voor
de huidige maand is deze index nog niet gekend"), so it prints the formula
at the previous month's value ("Vorige maand bedroeg deze index 61,82"),
excluding and including VAT, and again at a VNR estimate. The first is the
figure at a known index and is what is read. The cards from January 2027
write the same formula on the index in c EUR/kWh, "1,050 * Index + 0,675",
the index being "D ZTP EOD EEX" with the volume spread over the days by the
RLP0, which is the same weighting.

The realised values are in EBEM's own parameters document, linked from the
same page (``ebem_parameters_indexen-MM-YYYY.pdf``), page 4, column
"ZTP-RLP0" ("ZTP-RPL" until September 2026). Every month from December
2024 to August 2026 it holds is the figure the following card names as the
previous month's.

The network table is printed VAT inclusive with transport in EUR/MWh, in
c EUR/kWh from January 2027.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

import aiohttp

from ..const import REGION_FLANDERS
from ._network import (
    FLUVIUS_LABELS,
    METERING,
    T1_FIXED,
    T1_PROP,
    T2_FIXED,
    T2_PROP,
    T3_FIXED,
    T3_PROP,
    TRANSPORT,
    TRANSPORT_MWH,
    excise_bands,
    printed_contribution,
    read_dsos,
    require_region,
)
from ._parse import (
    NUMBER_START,
    SIGN_CHARS,
    fold_accents,
    formula_gives,
    month_date,
    parse_sign,
    require_contract,
    to_float,
)
from ._pdf import (
    MONTH_NAMES,
    fetch_pdf_text_layout,
    fetch_text,
    is_transient_fetch_error,
    printed_vat_rate,
)
from ._rates import Contract, IndexedRates
from ._validity import end_of_month, month_card
from .base import (
    DsoOverlay,
    ExtractorError,
    IndexTable,
    SupplierExtractor,
    SupplierSnapshot,
    TaxOverlay,
)

_LISTING_URL = "https://www.ebem.be/tarieven/"
_SITE = "https://www.ebem.be"
# "ebem_tariefkaart-gas-12-2026.pdf", "ebem_tariefkaart-elek-12-2026.pdf":
# what the card is about, then its month; from January 2027 the year first,
# "ebem_tariefkaart-gas-27_01-hh-2027-01.pdf".
_CARD_RE = re.compile(
    r'href="(/media/[^"]+/ebem_tariefkaart-([^"/]{1,80})[-_]'
    r'(?:(\d{2})-(\d{4})|(\d{4})-(\d{2}))\.pdf)"'
)
_PARAMETERS_RE = re.compile(r'href="(/media/[^"]+/ebem_parameters_indexen-(\d{2})-(\d{4})\.pdf)"')

# The index as EBEM defines it ("De gewogen parameter ZTP-RLP0"), and the
# name fetch_index files it under.
_INDEX = "ZTP-RLP0"

_REGIONS = frozenset({REGION_FLANDERS})


@dataclass(frozen=True)
class _ContractDef:
    contract_id: str
    label: str
    title: str  # how the card heads the product's block


_CONTRACTS: tuple[_ContractDef, ...] = (
    _ContractDef("ebem_variable", "EBEM Aardgas Variabel", "Aardgas Variabel"),
    _ContractDef("ebem_gas_plus", "EBEM G@S+", "G@S+"),
)
_CONTRACTS_BY_ID = {c.contract_id: c for c in _CONTRACTS}


def _by_month(found: Iterable[tuple[str, str, str]]) -> dict[date, list[str]]:
    """Documents of the listing, as path, month and year, by month, each
    once: the newest is linked twice. A name that is no month ("-13-2026",
    "-09-0000") is skipped rather than failing the listing."""
    links: dict[date, dict[str, None]] = {}
    for path, month, year in found:
        try:
            links.setdefault(month_date(year, month, "EBEM"), {})[_SITE + path] = None
        except ExtractorError:
            continue
    return {month: list(urls) for month, urls in links.items()}


def _gas_cards(page: str) -> dict[date, list[str]]:
    return _by_month(
        (path, month or later, year or first)
        for path, what, month, year, first, later in _CARD_RE.findall(page)
        if "gas" in what.lower().replace("@", "a")
    )


def _latest(links: dict[date, list[str]], what: str) -> list[str]:
    if not links:
        raise ExtractorError(f"EBEM: no {what} linked on {_LISTING_URL}")
    return links[max(links)]


def _region(region: str) -> None:
    if region != REGION_FLANDERS:
        raise ExtractorError(f"EBEM: gas is not sold in region {region!r}")


async def fetch(session: aiohttp.ClientSession, contract_id: str, region: str) -> SupplierSnapshot:
    """The newest card on the listing, read for ``contract_id``."""
    require_contract(_CONTRACTS_BY_ID, contract_id, "EBEM")
    _region(region)
    urls = _latest(_gas_cards(await fetch_text(session, _LISTING_URL)), "gas card")
    return await _read(session, contract_id, region, urls)


async def _read(
    session: aiohttp.ClientSession, contract_id: str, region: str, urls: list[str]
) -> SupplierSnapshot:
    """The product's card among one month's gas cards. Two that could be it
    are refused rather than one picked. One that cannot be read, a dead link
    or an empty file, is taken for another product's where the product's own
    reads. Where it does not, the first failure is the one told. A transient
    failure raises, the month being asked again for it."""
    contract = _CONTRACTS_BY_ID[contract_id]
    cards: list[tuple[str, str]] = []
    unread: ExtractorError | None = None
    for url in urls:
        try:
            cards.append((url, await fetch_pdf_text_layout(session, url)))
        except ExtractorError as err:
            if is_transient_fetch_error(str(err)):
                raise
            unread = unread or err
    if len(urls) > 1:
        cards = [(url, text) for url, text in cards if _household_card(text, contract)]
    if not cards and unread is not None:
        raise unread
    if len(cards) != 1:
        raise ExtractorError(
            f"EBEM: {len(cards)} of the {len(urls)} gas cards of the month are"
            f" {contract.title}'s for households, expected one"
        )
    url, text = cards[0]
    return parse_snapshot(contract_id, region, text, source_url=url)


def _household_card(text: str, contract: _ContractDef) -> bool:
    """Whether a card has the product's block, priced at a household's rate."""
    try:
        block, _network = _split(text, contract)
    except ExtractorError:
        return False
    rate = printed_vat_rate(block, *_VAT_RES)
    return rate is not None and rate < _BUSINESS_VAT


async def _read_month(
    session: aiohttp.ClientSession, contract_id: str, region: str, year_month: date
) -> SupplierSnapshot | None:
    page = await fetch_text(session, _LISTING_URL)
    urls = _gas_cards(page).get(date(year_month.year, year_month.month, 1))
    if urls is None:
        return None
    return await _read(session, contract_id, region, urls)


async def fetch_for_month(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    year_month: date,
) -> SupplierSnapshot | None:
    """The card EBEM published for ``year_month``, or None.

    The listing names each card by its month, so no clock is involved. A
    month it does not link is a month with no card; only a transient failure
    raises, so the month cache retries it. A card naming another month than
    its file name is refused.
    """
    if contract_id not in _CONTRACTS_BY_ID or region != REGION_FLANDERS:
        return None
    return await month_card(_read_month(session, contract_id, region, year_month), year_month)


def parse_snapshot(
    contract_id: str, region: str, text: str, *, source_url: str = _LISTING_URL
) -> SupplierSnapshot:
    """Parse one card's text as pdfplumber lays it out."""
    contract = require_contract(_CONTRACTS_BY_ID, contract_id, "EBEM")
    _region(region)
    block, network = _split(text, contract)
    card_month = _card_month(block, contract)
    vat_rate = printed_vat_rate(block, *_VAT_RES)
    if vat_rate is None:
        raise ExtractorError("EBEM: VAT rate not found")
    if vat_rate >= _BUSINESS_VAT:
        raise ExtractorError(
            f"EBEM: {contract.title} card is priced at {vat_rate:.0%} VAT, a business's"
        )
    return SupplierSnapshot(
        supplier="ebem",
        contract=contract_id,
        energy=_energy(block, 1.0 + vat_rate),
        dsos=_dsos(network),
        taxes=TaxOverlay(
            excise_bands=_excise(network),
            energy_contribution=_energy_contribution(network, card_month),
            card_vat_rate=vat_rate,
        ),
        source_url=source_url,
        publication_label=f"{card_month:%Y-%m}",
        valid_until=end_of_month(card_month.year, card_month.month),
    )


_HEADING = "TARIEFKAART EBEM "
_HEADING_RE = re.compile(_HEADING, re.IGNORECASE)
_NETWORK = "Nettarieven aardgas"


def _split(text: str, contract: _ContractDef) -> tuple[str, str]:
    """The product's own block of the card, and the shared network and tax
    part below both blocks.

    Each block runs from its "TARIEFKAART EBEM <product>" heading
    ("Tariefkaart EBEM G@s+" from January 2027, alone on its card) to the next
    heading or to the network table, whichever comes first, so a block never
    lends the other product its formula.
    """
    heading = re.search(re.escape(_HEADING + contract.title), text, re.IGNORECASE)
    network = text.find(_NETWORK)
    if heading is None or network < heading.start():
        raise ExtractorError(f"EBEM: no {contract.title} block on the card")
    following = _HEADING_RE.search(text, heading.end(), network)
    end = network if following is None else following.start()
    return text[heading.start() : end], text[network:]


# "TARIEFKAART EBEM Aardgas Variabel_26_04 september 2026", a version code
# glued to the product; the 2025 cards put a dash before the month
# ("G@S+_24_01 - januari 2025"). From January 2027 it is on the line below,
# "Tariefkaart EBEM G@s+ 27_01 particulieren", "Versie 2027 G01 – januari
# 2027".
_MONTH_RE = re.compile(
    r"(?:\S*\s+(?:-\s+)?|[^\n]*\nVersie \d{4} \w+ – )([a-z]+)\s+(\d{4})\b", re.IGNORECASE
)


def _card_month(block: str, contract: _ContractDef) -> date:
    match = _MONTH_RE.match(block, len(_HEADING + contract.title))
    month = MONTH_NAMES.get(fold_accents(match.group(1))) if match else None
    if match is None or month is None:
        raise ExtractorError(f"EBEM: {contract.title} card month not found")
    return month_date(match.group(2), month, "EBEM")


# "INCL. BTW 6%", "incl. 6% BTW" from January 2027.
_VAT_RES = (re.compile(r"INCL\.\s*BTW\s*(\d+)\s*%"), re.compile(r"incl\. (\d+)% BTW"))
# What a business pays on gas; a household pays 6%.
_BUSINESS_VAT = 0.21
# "0,105 ZTP +0,675 7,1661 c€/kWh 7,5961 c€/kWh 7,2070 c€/kWh 7,6394 c€/kWh":
# the formula, then the price excluding and including VAT at the previous
# month's index, then both at the VNR estimate. G@S+ prints its second figure
# as "7,5431 €/kWh" and some months drop the space before the unit.
_UNIT = r"\s*c?€/kWh\s+"
_ENERGY_RE = re.compile(
    NUMBER_START + r"(\d+,\d+)\s*ZTP\s*([" + SIGN_CHARS + r"])\s*(\d+,\d+)\s+"
    r"(\d+,\d+)\s*(c?€/kWh)\s+(\d+,\d+)" + _UNIT + r"(\d+,\d+)" + _UNIT + r"(\d+,\d+)"
)
# The card states no unit for the formula itself. Its first figure is the
# formula worked out, excluding VAT, and every card from January 2025 to
# November 2026 prints it in c€/kWh: the only unit the formula is read in.
# A formula restated in €/kWh together with its prices would still give them
# back, so this unit is what refuses it. G@S+'s misprint of its second
# figure's unit could as well land on the first, so "€/kWh" is taken there
# for a figure the size of a price in c€/kWh: one or more. Every card from
# January 2025 to November 2026 prints 3,5472 to 9,9308 there, and a euro
# per kWh would be ten times the dearest of them, so a figure restated in
# €/kWh falls under one.
_FORMULA_UNIT = "c€/kWh"
_CENT_SIZED = 1.0
# "Vorige maand bedroeg deze index 61,82", the index the first two prices are
# worked out at. The card's right-hand column ("ONBEPAALDE DUUR") cuts into
# the sentence, before or after "index", so words may lie between it and the
# value but no figure. Every card prints the value with a comma; a dot is
# read too, as the same card prints "17.59" in its network table.
_PREVIOUS_INDEX_RE = re.compile(r"Vorige maand bedroeg deze\D{0,40}(\d+[.,]\d+)")
# The formula grossed by the printed rate has to give back the price
# including VAT at that index, so a misread rate or price is refused too.
# Every card from January 2025 to November 2026 passes within 0,023%:
# September 2025's Aardgas Variabel prints 4,2817 for 4,2827, the others are
# right to the fourth decimal. A base read ten times off misses by more than
# 5,6% on them, a factor by far more.
_FORMULA_TOLERANCE = 0.001
# "Vaste vergoeding 66,04 €/jaar 70,00 €/jaar", excluding then including VAT.
_FEE_RE = re.compile(r"Vaste vergoeding\s+(\d+,\d+)\s*€/jaar\s+(\d+,\d+)\s*€/jaar")

# One row from January 2027, "66,0377 70,00 1,050 * Index + 0,675 8,2068
# 8,6992 6,9853 7,4044": the fee, the formula, the price at the previous
# month's index and at the VNR estimate, each pair excluding and including
# VAT, under headings in €/jaar and c€/kWh.
_ROW_RE = re.compile(
    r"^\d+,\d+ (\d+,\d+) (\d+,\d+) \* Index ([" + SIGN_CHARS + r"]) (\d+,\d+)"
    r" \d+,\d+ (\d+,\d+) \d+,\d+ (\d+,\d+)$",
    re.MULTILINE,
)
_ROW_HEADING = (
    "VASTE VERGOEDING (€/jaar) TARIEFFORMULE (c€/kWh) GESCHATTE JAARPRIJS (c€/kWh)\n"
    "VORIGE MAAND (c€/kWh)\n"
)
# The price of each day by the volume the RLP0 gives it: the ZTP-RLP0 of the
# cards before.
_DAILY_RE = re.compile(
    r"De toegepaste index is D ZTP EOD EEX\..{0,300}?op basis van het RLP0 profiel", re.DOTALL
)
# "De rekenkundig gemiddelde waarde van de index voor de voorbije maand was
# 7,1971 c€/kWh. De voorspelling van de VNR voor de komende 12 maanden
# bedraagt 6,009788 c€/kWh."
_VALUES_RE = re.compile(
    r"voorbije maand was\s+(\d+,\d+) c€/kWh\. De voorspelling van de VNR voor de komende"
    r" 12 maanden\s+bedraagt\s+(\d+,\d+) c€/kWh"
)
# How far the price at the previous month's index may be off the formula:
# both products' cards of January 2027 print it 0,3% under, as at 7,1731
# where they name 7,1971. The one at the estimate is right to the last
# figure, and is held to the tolerance of the cards before.
_PREVIOUS_TOLERANCE = 0.01


def _row_energy(block: str, vat: float) -> IndexedRates | None:
    """The energy of a card from January 2027, or None on one without its
    row. Its index is in c EUR/kWh, which the factor is put on EUR/MWh
    from."""
    row = _ROW_RE.search(block)
    if row is None:
        return None
    values = _VALUES_RE.search(block)
    if values is None or _ROW_HEADING not in block or _DAILY_RE.search(block) is None:
        raise ExtractorError("EBEM: the formula's units or its index not found")
    fee, slope, sign, constant, price, estimate = row.groups()
    base = parse_sign(sign) * to_float(constant)
    rates = IndexedRates(
        factor=to_float(slope) / 1000.0 * vat,
        base=base / 100.0 * vat,
        index=_INDEX,
        price=to_float(price) / 100.0,
        yearly_fixed_fee=to_float(fee),
        formula=f"{slope} D ZTP EOD EEX {sign} {constant} c€/kWh excl. BTW",
    )
    printed = (rates.price, to_float(estimate) / 100.0)
    allowed = (_PREVIOUS_TOLERANCE, _FORMULA_TOLERANCE)
    for figure, value, tolerance in zip(printed, values.groups(), allowed, strict=True):
        index = to_float(value) * 10.0
        if not formula_gives(figure, rates.factor, index, rates.base, tolerance=tolerance):
            raise ExtractorError(
                f"EBEM: {rates.formula} gives {rates.at(index) * 100:.4f} c€/kWh incl. BTW"
                f" at index {value}, not the {figure * 100:.4f} printed"
            )
    return rates


def _energy(block: str, vat: float) -> IndexedRates:
    if (rates := _row_energy(block, vat)) is not None:
        return rates
    energy = _ENERGY_RE.search(block)
    fee = _FEE_RE.search(block)
    if energy is None or fee is None:
        raise ExtractorError("EBEM: energy price row or fixed fee not found")
    if energy.group(5) != _FORMULA_UNIT and to_float(energy.group(4)) < _CENT_SIZED:
        raise ExtractorError(
            f"EBEM: formula worked out in {energy.group(5)}, expected {_FORMULA_UNIT}"
        )
    base = parse_sign(energy.group(2)) * to_float(energy.group(3))
    rates = IndexedRates(
        # c EUR/kWh per EUR/MWh of ZTP, excluding VAT, grossed by the card's
        # printed rate.
        factor=to_float(energy.group(1)) / 100.0 * vat,
        base=base / 100.0 * vat,
        index=_INDEX,
        price=to_float(energy.group(6)) / 100.0,
        yearly_fixed_fee=to_float(fee.group(2)),
        formula=f"{energy.group(1)} ZTP {energy.group(2)}{energy.group(3)} c€/kWh excl. BTW",
    )
    previous = _PREVIOUS_INDEX_RE.search(block)
    if previous is None:
        raise ExtractorError("EBEM: previous month's index not found")
    value = to_float(previous.group(1))
    if not formula_gives(
        rates.price, rates.factor, value, rates.base, tolerance=_FORMULA_TOLERANCE
    ):
        raise ExtractorError(
            f"EBEM: {rates.formula} gives {rates.at(value) * 100:.4f} c€/kWh incl. BTW"
            f" at index {value}, not the {rates.price * 100:.4f} printed"
        )
    return rates


# "NETBEHEERDER | T1 VAST VARIABEL | T2 VAST VARIABEL | T3 VAST VARIABEL |
# TARIEF DATABEHEER | TRANSPORT EUR/MWh": fixed before proportional within
# each tier.
# From January 2027 transport is in c€/kWh like the terms beside it.
_COLUMNS = (T1_FIXED, T1_PROP, T2_FIXED, T2_PROP, T3_FIXED, T3_PROP, METERING)
_TRANSPORT_UNITS = {"€/MWh": TRANSPORT_MWH, "c€/kWh": TRANSPORT}
_TRANSPORT_RE = re.compile(
    r"^NETBEHEERDER VAST .* DATABEHEER (€/MWh)$|^(?:€/jaar c€/kWh ){3}€/jaar (c€/kWh)$",
    re.MULTILINE,
)
# The 2025 cards print Antwerpen's T2 fixed term as "75 ,60", which would
# split into two cells.
_SPLIT_DECIMAL_RE = re.compile(r"(\d) ,(\d)")
# The 2026 cards print Imewo's T1 proportional term, 2,627, over two lines:
# the 7 stands under the cell, at its left edge, and comes out of the text
# as a line of its own below the row.
_WRAPPED_DIGIT_RE = re.compile(r"^(Fluvius Imewo \d+,\d+ \d+,\d\d)( [\d., ]+)\n(\d)$", re.MULTILINE)


def _dsos(network: str) -> dict[str, DsoOverlay]:
    network = _SPLIT_DECIMAL_RE.sub(r"\1,\2", network)
    unit = _TRANSPORT_RE.search(network)
    if unit is None:
        raise ExtractorError("EBEM: the unit of the transport term not found")
    dsos = read_dsos(
        _WRAPPED_DIGIT_RE.sub(r"\1\3\2", network),
        FLUVIUS_LABELS,
        (*_COLUMNS, _TRANSPORT_UNITS[unit.group(1) or unit.group(2)]),
        supplier="EBEM",
        after="NETBEHEERDER",
        before="Belastingen, heffingen",
    )
    require_region(dsos, REGION_FLANDERS, "EBEM")
    return dsos


# "Staffel Huishoudelijk (incl BTW) 0-12 MWh 1,09286 c€/kWh ... 12-20.000 MWh
# 1,18296 c€/kWh", each on its own line between the lines of a paragraph;
# "0 - 12.000 kWh" and "12.000 kWh- 20.000 MWh" from January 2027, with the
# contribution on the line below its heading.
_EXCISE_LOW_RE = re.compile(r"^(?:0-12 MWh|0 - 12\.000 kWh) (\d+,\d+) c€/kWh$", re.MULTILINE)
_EXCISE_HIGH_RE = re.compile(r"^12(?:|\.000 kWh) ?- ?20\.000 MWh (\d+,\d+) c€/kWh$", re.MULTILINE)
_CONTRIBUTION_RE = re.compile(
    r"(?:Huishoudelijk:|^ENERGIEBIJDRAGE$)\s*(\d+,\d+)\s*c€/kWh", re.MULTILINE
)


def _excise(network: str) -> tuple[tuple[float | None, float], ...]:
    low = _EXCISE_LOW_RE.search(network)
    high = _EXCISE_HIGH_RE.search(network)
    if low is None or high is None:
        raise ExtractorError("EBEM: federal excise rows not found")
    return excise_bands(to_float(low.group(1)) / 100.0, to_float(high.group(1)) / 100.0)


def _energy_contribution(network: str, card_month: date) -> float:
    match = _CONTRIBUTION_RE.search(network)
    return printed_contribution(
        None if match is None else match.group(1), card_month, supplier="EBEM"
    )


# ---- index values ------------------------------------------------------------

# "ZTP-RPL" until the September 2026 document, "ZTP-RLP0" from October, after
# the "Argus" of the TTF101 table beside it. The bare "ZTP-RLP" is no anchor: it is in the text above the
# table and would lead to the simulator's estimates.
_INDEX_HEADING_RE = re.compile(r"Argus ZTP-R(?:PL|LP)\b")
# "maand 2022 2023 maand 2024 2025 2026": the ZTP-RLP0 table is the second one.
_YEARS_RE = re.compile(r"^maand (?:\d{4} )+maand ((?:\d{4} ?)+)$", re.MULTILINE)
_EMPTY_RE = re.compile(r"\.{3,}")


def parse_parameters(text: str) -> IndexTable:
    """The ZTP-RLP0 table of EBEM's parameters document, in EUR/MWh.

    Page 4 prints it to the right of the TTF101 table, one line per month
    for both: "juni 93,05595 31,32900 juni 34,08 35,66 44,70". Its values
    follow the month name's second occurrence, one per year heading, with a
    run of dots, or nothing (December 2025's document), for a month not over
    yet. Such a month is one of the last year, so what is missing is missing
    at the end, and no later month holds more figures than an earlier one.
    """
    heading = _INDEX_HEADING_RE.search(text)
    years = _YEARS_RE.search(text, heading.start()) if heading is not None else None
    if years is None:
        raise ExtractorError("EBEM: Argus ZTP-RLP table not found")
    headings = years.group(1).split()
    values: dict[str, float] = {}
    most = len(headings)
    for line in text[years.end() :].splitlines():
        words = line.split()
        month = MONTH_NAMES.get(words[0]) if words else None
        if month is None:
            if values:
                break
            continue
        cells = words[words.index(words[0], 1) + 1 :] if words.count(words[0]) == 2 else []
        filled = [cell for cell in cells if not _EMPTY_RE.fullmatch(cell)]
        if (
            not cells
            or len(cells) > len(headings)
            or cells[: len(filled)] != filled
            or len(filled) > most
        ):
            raise ExtractorError(f"EBEM: unexpected Argus ZTP-RLP row {line!r}")
        most = len(filled)
        for year, cell in zip(headings, filled, strict=False):
            values[f"{year}-{month:02d}"] = to_float(cell)
    if not values:
        raise ExtractorError("EBEM: Argus ZTP-RLP table is empty")
    return {_INDEX: values}


async def fetch_index(session: aiohttp.ClientSession) -> IndexTable:
    """EBEM's published ZTP-RLP0 values, from its newest parameters document."""
    page = await fetch_text(session, _LISTING_URL)
    urls = _latest(_by_month(_PARAMETERS_RE.findall(page)), "parameters document")
    return parse_parameters(await fetch_pdf_text_layout(session, urls[-1]))


EXTRACTOR = SupplierExtractor(
    id="ebem",
    label="EBEM",
    contracts=tuple(
        Contract(id=c.contract_id, label=c.label, kind="indexed", regions=_REGIONS)
        for c in _CONTRACTS
    ),
    fetch=fetch,
    fetch_for_month=fetch_for_month,
    fetch_index=fetch_index,
    sweep_cost_s=7.0,
)
