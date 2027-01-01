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

"""Elegant gas tariff card extractor.

Elegant sells in Flanders only ("Sinds 2012 voor iedereen in Vlaanderen").
Its listing page, https://www.elegant.be/tariefkaarten, is server-rendered
Next.js. Since 1 October 2026 it links the current residential cards at a
stable address, overwritten in place. Since 2 November 2026 the file names
the product with spaces ("Zeker & Vast Gas"), the "&" written "\\u0026" in
the page's JSON, and since 1 January 2027 percent-encoded:

    https://cdn.elegant.be/Pricing/TariffCharts/Current/<Product> Gas_Residential.pdf

Before, the name ran together ("ZekerVastGas"), as the archive's offer keys
still do. Before October, it linked the cards as DatoCMS assets, which is
still understood:

    https://www.datocms-assets.com/198110/<upload id>-<product>gas_residential[-<MMYY>].pdf

The upload id is the upload's Unix time and cannot be guessed, so the
listing is read rather than a URL built.

Three products: Flex (open-ended) and ComfortFlex (one year) print the same
formula figure for figure, "(1,0250 x TTFDAM + 0,470) x 1,06", in c EUR/kWh
against the index in c EUR/kWh and with the VAT inside. The index is the
RLP-weighted TTF Day Ahead End Of Day value of the delivery month, which the
card calls TTFDAMRLP in its footnote and TTFDAM in the formula. The monthly
price it prints is the formula at the last known value, which the footnote
names ("de waarde van augustus 2026. Deze bedroeg 6,166 c EUR/kWh"). Zeker &
Vast is a one-year fixed price.

Since 1 January 2027 the listing and the archive hold two other products,
both for one year: Budget Fix at a fixed price, and Budget Flex, "(1,0300 x
TTFDAMREK + 0,470) x 1,06". TTFDAMREK is the plain mean of the month's TTF
End Of Day values, not the RLP-weighted one: 73,50 EUR/MWh for December 2026
where TTFDAM gives 66,02.

Past cards come from the archive the site's tarief-archief page queries:
the tRPC call ``tariefArchief.search`` returns the product offers in force on
a date, each with a ``tariffChartUrl`` that ``/api/tarief-archief/tariff-chart``
turns into the PDF. Zeker & Vast is reissued within a month when its price
moves (March 2026 has offers dated the 1st, the 6th and the 21st, 5,11, 5,61
and 7,54 c EUR/kWh, titled "Zeker & Vast", "Zeker & Vast 06/03/2026" and
"Zeker & Vast 21.03.26"). Elegant's archive gives a month's card as the one
in force on its first day, and the card archive its last capture of the
month; a household that names the day it signed, or the day supply started,
is billed on the card in force that day (``fetch_on_day``). The current
product keys start on 8 November 2025, so December 2025 is the first month
read; before that the offers carry other product keys (BEGreenFlexGas and the
like) and a combined electricity and gas card, which this does not read.

The index values come from the same site's ``energyExchanges`` tRPC calls
behind elegant.be/indexatie, the page the card refers to: one row per
delivery month. The answer names no unit; its 61,66 for August 2026 where
the card prints 6,166 c EUR/kWh makes it EUR/MWh.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from urllib.parse import quote

import aiohttp

from ..const import DSO_FLUVIUS_MIDDEN_VLAANDEREN, REGION_FLANDERS
from ._messages import error_text
from ._minimum_fee import minimum_fee
from ._network import (
    FLUVIUS_LABELS,
    T1_FIXED,
    T1_PROP,
    T2_FIXED,
    T2_PROP,
    excise_bands,
    printed_contribution,
    read_dsos,
    require_region,
)
from ._parse import (
    finite_number,
    fold_accents,
    formula_gives,
    month_date,
    require_contract,
    stated_unit,
    to_float,
)
from ._pdf import (
    MONTH_NAMES,
    fetch_pdf_text_layout,
    fetch_text,
    head_freshness_key,
    is_transient_fetch_error,
    printed_vat_rate,
)
from ._rates import Contract, FixedRates, IndexedRates, TariffKind
from ._validity import day_card, end_of_month, month_card
from .base import (
    DsoOverlay,
    ExtractorError,
    IndexTable,
    SupplierExtractor,
    SupplierSnapshot,
    TaxOverlay,
    no_card_listed,
)

_LOGGER = logging.getLogger(__name__)

_SITE = "https://www.elegant.be"
_LISTING_URL = f"{_SITE}/tariefkaarten"
_CURRENT_URL = "https://cdn.elegant.be/Pricing/TariffCharts/Current"
_ARCHIVE_SEARCH_URL = f"{_SITE}/api/trpc/tariefArchief.search"
_ARCHIVE_CHART_URL = f"{_SITE}/api/tarief-archief/tariff-chart"
_LIST_INDEXES_URL = f"{_SITE}/api/trpc/energyExchanges.listIndexes"
_GET_RATES_URL = f"{_SITE}/api/trpc/energyExchanges.getRates"
# The index of Flex and ComfortFlex, and Budget Flex's.
_INDEXES = ("TTFDAM", "TTFDAMREK")


@dataclass(frozen=True)
class _ContractDef:
    contract_id: str
    label: str
    kind: TariffKind
    # The product as the card's second line names it.
    name: str
    # The DatoCMS file name token, "<token>gas_residential".
    token: str
    # The archive's product offer key, "<key>_<YYYYMMDD>".
    archive_key: str
    # The current card's file name as the listing links it,
    # "<file>_Residential.pdf".
    file: str


_CONTRACTS: tuple[_ContractDef, ...] = (
    _ContractDef("elegant_flex", "Elegant Flex", "indexed", "Flex", "flex", "FlexGas", "Flex Gas"),
    _ContractDef(
        "elegant_comfortflex",
        "Elegant ComfortFlex",
        "indexed",
        "ComfortFlex",
        "comfortflex",
        "ComfortFlexGas",
        "ComfortFlex Gas",
    ),
    _ContractDef(
        "elegant_zeker_vast",
        "Elegant Zeker & Vast",
        "fixed",
        "Zeker & Vast",
        "zekervast",
        "ZekerVastGas",
        "Zeker & Vast Gas",
    ),
    _ContractDef(
        "elegant_budget_flex",
        "Elegant Budget Flex",
        "indexed",
        "Budget Flex",
        "budgetflex",
        "BudgetFlexGas",
        "Budget Flex Gas",
    ),
    _ContractDef(
        "elegant_budget_fix",
        "Elegant Budget Fix",
        "fixed",
        "Budget Fix",
        "budgetfix",
        "BudgetFixGas",
        "Budget Fix Gas",
    ),
)
_CONTRACTS_BY_ID = {c.contract_id: c for c in _CONTRACTS}


def _contract(contract_id: str, region: str) -> _ContractDef:
    contract = require_contract(_CONTRACTS_BY_ID, contract_id, "Elegant")
    if region != REGION_FLANDERS:
        raise ExtractorError(f"Elegant {contract_id}: not sold in region {region!r}")
    return contract


def _current_url(contract: _ContractDef) -> str:
    return f"{_CURRENT_URL}/{quote(contract.file)}_Residential.pdf"


def _card_url(html: str, contract: _ContractDef) -> str:
    """The residential gas card the listing links for ``contract``: its
    stable address, or else the DatoCMS asset uploaded last.

    The address and the upload id are directly followed by the product, so
    "Flex" cannot pick up the ComfortFlex card. The page carries the links
    in its JSON, where "&" is "\\u0026", or in its markup, where it is
    "&amp;", and a name's spaces as they are or as "%20".
    """
    listed = html.replace("\\u0026", "&").replace("&amp;", "&")
    current = _current_url(contract)
    if current in listed or f"{_CURRENT_URL}/{contract.file}_Residential.pdf" in listed:
        return current
    pattern = re.compile(
        rf"(https://www\.datocms-assets\.com/198110/(\d+)-{contract.token}"
        r"gas_residential(?:-\d{4})?\.pdf)"
    )
    found: dict[int, str] = {int(upload): url for url, upload in pattern.findall(html)}
    if not found:
        # Any name but an electricity card's, a gas card renamed being what
        # the search for a moved card reads off the listing.
        raise no_card_listed(
            f"Elegant: no {contract.name} gas card on the listing",
            re.search("(?<!electricity)_residential", html, re.IGNORECASE),
        )
    return found[max(found)]


async def fetch(session: aiohttp.ClientSession, contract_id: str, region: str) -> SupplierSnapshot:
    """The card the listing links today."""
    contract = _contract(contract_id, region)
    url = _card_url(await fetch_text(session, _LISTING_URL), contract)
    return await _read(session, contract_id, region, url)


async def _read(
    session: aiohttp.ClientSession, contract_id: str, region: str, url: str
) -> SupplierSnapshot:
    text = await fetch_pdf_text_layout(session, url)
    return parse_snapshot(contract_id, region, text, source_url=url)


async def probe(session: aiohttp.ClientSession, contract_id: str, region: str) -> str | None:
    """The listing's ETag, which changes when the page is regenerated with
    new card links, and the current card's Last-Modified, which changes when
    the card at its stable address is overwritten."""
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None or region != REGION_FLANDERS:
        return None
    listing = await head_freshness_key(session, _LISTING_URL, prefer=("ETag",))
    card = await head_freshness_key(session, _current_url(contract))
    if listing is None and card is None:
        return None
    return f"{listing} {card}"


def _trpc_params(query: dict[str, Any]) -> dict[str, str]:
    """A tRPC GET query in the batch form the site's own pages send."""
    return {"batch": "1", "input": json.dumps({"0": query})}


def _trpc_data(body: str, label: str) -> dict[str, Any]:
    """The ``result.data`` object of a one-call tRPC batch answer, or raise."""
    try:
        data = json.loads(body)[0]["result"]["data"]
    except (ValueError, KeyError, IndexError, TypeError, RecursionError) as err:
        # RecursionError: an answer nested deeper than the decoder's stack.
        raise ExtractorError(f"Elegant: unexpected {label} answer") from err
    if not isinstance(data, dict):
        raise ExtractorError(f"Elegant: unexpected {label} answer")
    return data


def _trpc_list(body: str, key: str, label: str) -> list[Any]:
    """The list under ``key`` in a tRPC answer, empty where it is missing."""
    items = _trpc_data(body, label).get(key)
    if items is None:
        return []
    if not isinstance(items, list):
        raise ExtractorError(f"Elegant: unexpected {label} answer")
    return items


def _archived_chart_path(body: str, contract: _ContractDef) -> str | None:
    """The ``tariffChartUrl`` of ``contract`` in an archive search answer,
    or None where the date has no offer for it."""
    offers = _trpc_data(body, "archive search").get("productOffers")
    if not isinstance(offers, list):
        raise ExtractorError("Elegant: archive search answer has no offer list")
    for offer in offers:
        if not isinstance(offer, dict):
            continue
        key = str(offer.get("productOfferKey", ""))
        if key.split("_", 1)[0] == contract.archive_key and "tariffChartUrl" in offer:
            return str(offer["tariffChartUrl"])
    return None


async def fetch_for_month(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    year_month: date,
) -> SupplierSnapshot | None:
    """The card in force on the first day of ``year_month``, or None.

    A month the archive has no offer for, or only a legacy one, is None; so
    is a card that names another month. A transient failure raises so the
    month cache retries it.
    """
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None or region != REGION_FLANDERS:
        return None
    first = year_month.replace(day=1)
    return await month_card(_read_on(session, contract, region, first), first)


async def fetch_on_day(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    day: date,
) -> SupplierSnapshot | None:
    """The card in force on ``day``, or None, as :func:`fetch_for_month`
    gives the first day's, but a failure that may pass raises (``day_card``)."""
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None or region != REGION_FLANDERS:
        return None
    return await day_card(_read_on(session, contract, region, day), day.replace(day=1))


async def _read_on(
    session: aiohttp.ClientSession, contract: _ContractDef, region: str, day: date
) -> SupplierSnapshot | None:
    query = {"date": f"{day:%Y-%m-%d}", "energyType": "Gas", "customerType": "Residential"}
    body = await fetch_text(session, _ARCHIVE_SEARCH_URL, params=_trpc_params(query))
    path = _archived_chart_path(body, contract)
    if path is None:
        return None
    # Half a surrogate pair, which the answer's JSON can hold, is asked for as
    # "?": an address that has no card.
    url = f"{_ARCHIVE_CHART_URL}?tariffChartPath={quote(path, safe='', errors='replace')}"
    return await _read(session, contract.contract_id, region, url)


def parse_index_id(body: str, index: str) -> int:
    """The id the index list gives ``index``, the name the formula prints.

    Looked up by name rather than kept as a number: the id is the site's
    database key, and a renumbering would otherwise hand back another
    index's values without a word.
    """
    for entry in _trpc_list(body, "indexes", "index list"):
        if isinstance(entry, dict) and entry.get("name") == index and "id" in entry:
            try:
                return int(entry["id"])
            except (TypeError, ValueError) as err:
                raise ExtractorError(f"Elegant: {index} has no usable id") from err
    raise ExtractorError(f"Elegant: index list has no {index}")


def parse_rates(body: str, index: str) -> dict[str, float]:
    """The values of ``index`` by delivery month, in EUR/MWh.

    Only rows spanning one calendar month count. The answer can carry stray
    ones: in September 2026 the rates filtered on 2026 ended with a one-day
    row for 1 January holding December's value, which read by its start
    would have replaced January's.
    """
    values: dict[str, float] = {}
    for rate in _trpc_list(body, "rates", "index rates"):
        try:
            start = datetime.fromisoformat(rate["startDate"]).date()
            end = datetime.fromisoformat(rate["endDate"]).date()
            price = finite_number(rate["price"])
        except (KeyError, TypeError, ValueError):
            continue
        if price is None:
            # A string, a boolean, NaN or an infinity is no index value.
            continue
        following = date(start.year + start.month // 12, start.month % 12 + 1, 1)
        if start.day == 1 and end == following:
            values[f"{start:%Y-%m}"] = price
    if not values:
        raise ExtractorError(f"Elegant: no monthly {index} value published")
    return values


async def fetch_index(session: aiohttp.ClientSession) -> IndexTable:
    """Elegant's published TTFDAM and TTFDAMREK values. One that the site no
    longer gives is left out, so that the other still prices the contracts
    on it. A failure that may pass raises, for both to be asked again."""
    listing = await fetch_text(
        session, _LIST_INDEXES_URL, params=_trpc_params({"energyType": "Gas"})
    )
    table: IndexTable = {}
    for index in _INDEXES:
        try:
            query = {"exchangeId": parse_index_id(listing, index)}
            body = await fetch_text(session, _GET_RATES_URL, params=_trpc_params(query))
            table[index] = parse_rates(body, index)
        except ExtractorError as err:
            if is_transient_fetch_error(str(err)):
                raise
            _LOGGER.warning("%s values not read: %s", index, error_text(err))
    if not table:
        raise ExtractorError(f"Elegant: no value of {' or '.join(_INDEXES)} could be read")
    return table


def parse_snapshot(
    contract_id: str,
    region: str,
    text: str,
    *,
    source_url: str = _LISTING_URL,
) -> SupplierSnapshot:
    """Parse one card's text as pdfplumber lays it out."""
    contract = _contract(contract_id, region)
    card_month = _check_heading(text, contract)
    return SupplierSnapshot(
        supplier="elegant",
        contract=contract_id,
        energy=_energy(text, contract),
        dsos=_dsos(text),
        taxes=TaxOverlay(
            excise_bands=_excise(text),
            energy_contribution=_energy_contribution(text, card_month),
            card_vat_rate=printed_vat_rate(text, _VAT_RE),
        ),
        source_url=source_url,
        publication_label=f"{card_month:%Y-%m}",
        valid_until=end_of_month(card_month.year, card_month.month),
        minimum_fee=minimum_fee(text),
    )


# "Tariefkaart Aardgas", the product ("Flex", or "Flex 09.26" on an archived
# card, "Zeker & Vast 06/03/2026" or "Zeker & Vast 21.03.26" on a reissue
# within the month), then "Variabel Onbepaalde duur Versie september 2026
# Particulier". The name ends on a character that is no space: lazily, the
# spaces after it were scanned again from every one of them, in time growing
# with their square. A name of spaces only, which it could also be, names
# no product, and such a heading is passed over rather than read.
_HEADING_RE = re.compile(
    r"Tariefkaart Aardgas\s*\n(?P<name>[^\n]*?\S)"
    r"(?:\s+\d{2}[./]\d{2}(?:[./]\d{2}(?:\d{2})?)?)?\s*\n"
    r"[^\n]*?Versie\s+(?P<month>[A-Za-z]+)\s+(?P<year>\d{4})\s+(?P<segment>\w+)"
)


def _check_heading(text: str, contract: _ContractDef) -> date:
    """The card month, once the card is shown to be the product's own.

    Flex and ComfortFlex print the same figures, so nothing below the
    heading would tell one card from the other.
    """
    match = _HEADING_RE.search(text)
    month = MONTH_NAMES.get(fold_accents(match.group("month"))) if match else None
    if match is None or month is None:
        raise ExtractorError("Elegant: card heading not found")
    if match.group("name") != contract.name or match.group("segment") != "Particulier":
        raise ExtractorError(
            f"Elegant: card is for {match.group('name')} {match.group('segment')}, "
            f"not {contract.name} Particulier"
        )
    return month_date(match.group("year"), month, "Elegant")


_VAT_RE = re.compile(r"Prijzen inclusief (\d+)\s*% btw")
_FEE_RE = re.compile(r"Vaste vergoeding \(€/jaar\)\(\d+\)\s+(\d+,\d+)")
_PRICE_RE = re.compile(r"\(c€/kWh\)\s+(\d+,\d+)\s+Maandelijkse prijzen")
_FORMULA_RE = re.compile(
    rf"\((?P<factor>\d+,\d+)\s*x\s*(?P<index>{'|'.join(_INDEXES)})\s*\+\s*"
    r"(?P<base>\d+,\d+)\)\s*x\s*(?P<vat>\d+,\d+)"
)
# The formula's heading, "Formule(2) (c€/kWh)", is the line above it, and the
# footnote it points to names the TTFDAM value the monthly price is worked out
# at: "namelijk de waarde van oktober 2026. Deze bedroeg 8,838 c€/kWh", the one
# such sentence on a card. On every card from December 2025 to November 2026
# both say c€/kWh. The heading starts 20 characters ahead of the formula on
# every one of them and is the only "Formule" on a card, so its reach is
# wide: pdfplumber joins whatever a card prints beside the heading onto its
# line, and a label there would otherwise push it out of reach. The
# sentence's unit ends 728 to 733 characters behind the formula, past the
# first footnote, whose length the card is free to change, and 1545 behind it
# on Budget Flex, whose footnotes stand below the tables: as the sentence is
# printed once, the reach picks nothing out and is about twice that, so a
# longer footnote is still read. Each pattern takes a unit only, slash and
# all, so neither the footnote mark nor the figure's own digits pass for
# one. The figure is taken whole: tried back digit by digit, a long run of
# them was read again from each.
_FORMULA_UNIT_RE = re.compile(r"Formule(?:\(\d+\))?\s*\(([^()/\n]*/[^()\n]*)\)")
_FORMULA_UNIT_REACH = 300
_INDEX_UNIT_RE = re.compile(r"Deze bedroeg\s+(?>\d+(?:[.,]\d+)*)\s*([^\s./]*/[^\s.]*)")
_INDEX_UNIT_REACH = 3000
_UNIT = "c€/kWh"
# A formula restated under a heading left as it was still reads, so the
# formula also has to give back the monthly price at the TTFDAM value the
# footnote names. On the 22 Flex and ComfortFlex rows of December 2025 to
# November 2026 it does within 0,145%, the rounding of a price printed to
# the hundredth down to the lowest of them, 3,47. Only a price under 1
# c€/kWh rounds by more than the tolerance. A formula on another scale, or
# its factor alone ten times off, misses by 78% or more (January 2026's
# factor read as a tenth of itself), and its base alone by 4,4% or more
# (November 2026's 0,470 read as a tenth of itself).
_INDEX_VALUE_RE = re.compile(r"Deze bedroeg\s+(\d+[.,]\d+)")
_FORMULA_TOLERANCE = 5e-3


def _energy(text: str, contract: _ContractDef) -> FixedRates | IndexedRates:
    fee = _FEE_RE.search(text)
    price = _PRICE_RE.search(text)
    if fee is None or price is None:
        raise ExtractorError("Elegant: energy price or fixed fee not found")
    if contract.kind == "fixed":
        return FixedRates(
            price=to_float(price.group(1)) / 100.0, yearly_fixed_fee=to_float(fee.group(1))
        )
    formula = _FORMULA_RE.search(text)
    if formula is None:
        raise ExtractorError(f"Elegant: {' or '.join(_INDEXES)} formula not found")
    index = formula.group("index")
    _require_units(text, formula.span(), index)
    # c EUR/kWh against an index in c EUR/kWh: per EUR/MWh of index the factor
    # takes another tenth. The VAT is the multiplier the formula prints.
    vat = to_float(formula.group("vat"))
    rates = IndexedRates(
        factor=to_float(formula.group("factor")) * vat / 1000.0,
        base=to_float(formula.group("base")) * vat / 100.0,
        index=index,
        price=to_float(price.group(1)) / 100.0,
        yearly_fixed_fee=to_float(fee.group(1)),
        formula=formula.group(0),
    )
    _require_price(text, formula.end(), rates)
    return rates


def _require_units(text: str, formula: tuple[int, int], index: str) -> None:
    """Refuse a formula whose card states it, or the index it multiplies, in
    another unit than c€/kWh, or in none: read on the c€/kWh scale, a
    restated formula would come out ten times off and still parse."""
    for stated, unit in (
        ("formula", stated_unit(text, _FORMULA_UNIT_RE, formula, before=_FORMULA_UNIT_REACH)),
        (index, stated_unit(text, _INDEX_UNIT_RE, formula, after=_INDEX_UNIT_REACH)),
    ):
        if unit != _UNIT:
            raise ExtractorError(
                f"Elegant: the card states its {stated} in {unit or 'no unit'}, expected {_UNIT}"
            )


def _require_price(text: str, end: int, rates: IndexedRates) -> None:
    """Refuse a formula that does not give the monthly price back at the
    index value the footnote names, in the reach behind the formula's
    ``end`` where _require_units read its unit: a formula restated under a
    heading left as it was would come out ten times off and still parse."""
    stated = _INDEX_VALUE_RE.search(text, end, end + _INDEX_UNIT_REACH)
    if stated is None:
        raise ExtractorError(
            f"Elegant: the card names no {rates.index} value to check its formula on"
        )
    # c EUR/kWh as printed, EUR/MWh as the factor takes it.
    value = to_float(stated.group(1)) * 10.0
    if not formula_gives(
        rates.price, rates.factor, value, rates.base, tolerance=_FORMULA_TOLERANCE
    ):
        raise ExtractorError(
            f"Elegant: {rates.formula} gives {rates.at(value) * 100:.2f} c€/kWh at {rates.index} "
            f"{value:.2f} €/MWh, not the {rates.price * 100:.2f} printed"
        )


# "Fluvius Antwerpen 15,68 2,26 83,22 0,91": per tier "vast (€/jaar)" then
# "var (c€/kWh)". The card abbreviates one area, "Fluvius Midden-Vl.", too
# far from the full name for the label matching to take it.
_COLUMNS = (T1_FIXED, T1_PROP, T2_FIXED, T2_PROP)
_LABELS = {**FLUVIUS_LABELS, "Fluvius Midden-Vl.": DSO_FLUVIUS_MIDDEN_VLAANDEREN}
# Printed once below the table for every DSO.
_METERING_RE = re.compile(r"Tarief databeheer\s+(\d+,\d+)\s*€/jaar")
_TRANSPORT_RE = re.compile(r"Transportkosten\s+(\d+,\d+)\s*c€/kWh")


def _dsos(text: str) -> dict[str, DsoOverlay]:
    metering = _METERING_RE.search(text)
    transport = _TRANSPORT_RE.search(text)
    if metering is None or transport is None:
        raise ExtractorError("Elegant: data management or transport line not found")
    dsos = read_dsos(
        text,
        _LABELS,
        _COLUMNS,
        supplier="Elegant",
        after="Nettarieven",
        before="Tarief databeheer",
        transport=to_float(transport.group(1)) / 100.0,
        metering=to_float(metering.group(1)),
    )
    require_region(dsos, REGION_FLANDERS, "Elegant")
    return dsos


_EXCISE_LOW_RE = re.compile(r"Verbruik 0 - 12000 kWh\s+(\d+,\d+)\s*c€/kWh")
_EXCISE_HIGH_RE = re.compile(r"Verbruik > 12000 kWh\s+(\d+,\d+)\s*c€/kWh")


def _excise(text: str) -> tuple[tuple[float | None, float], ...]:
    low = _EXCISE_LOW_RE.search(text)
    high = _EXCISE_HIGH_RE.search(text)
    if low is None or high is None:
        raise ExtractorError("Elegant: federal excise rows not found")
    return excise_bands(to_float(low.group(1)) / 100.0, to_float(high.group(1)) / 100.0)


_CONTRIBUTION_RE = re.compile(r"Energiebijdrage\s+(\d+,\d+)\s*c€/kWh")


def _energy_contribution(text: str, card_month: date) -> float:
    """Printed 0,00000 since August 2026, when the law zeroed it, and
    0,10577 before; only a card from before has to print it."""
    match = _CONTRIBUTION_RE.search(text)
    return printed_contribution(
        None if match is None else match.group(1), card_month, supplier="Elegant"
    )


EXTRACTOR = SupplierExtractor(
    id="elegant",
    label="Elegant",
    contracts=tuple(
        Contract(
            id=c.contract_id,
            label=c.label,
            kind=c.kind,
            regions=frozenset({REGION_FLANDERS}),
        )
        for c in _CONTRACTS
    ),
    fetch=fetch,
    probe=probe,
    fetch_for_month=fetch_for_month,
    fetch_on_day=fetch_on_day,
    fetch_index=fetch_index,
    sweep_cost_s=3.0,
)
