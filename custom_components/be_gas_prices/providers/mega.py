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

"""Mega gas tariff card extractor.

Mega publishes one card per (product, region) on its own CDN:

    https://my.mega.be/resources/tarif/Mega-FR-NG-B2C-<BX|VL|WL>-<MMYYYY>-<Suffix>.pdf

The suffix carries the product and, on most products, the day and month the
card took effect ("Smart0109", "Cosy0809", "Zen0109-Fixed"), while a few
carry no date at all ("Prepaid", "Offpeak-Bi-Var"). It cannot be predicted,
and gas suffixes are not the electricity ones (Online Flex is "Online0109"
here, "Online0109-Green" there), so the current card is found on the public
listing, https://www.mega.be/fr/energie/cartes-tarifaires, where every card
link carries a ``data-product-element="<Product>"`` attribute. The same links are
what discover reads for the live check.

The CDN keeps past months under the same grammar, which is the archive
(Smart Flex reaches back to January 2024 at least). The listing points at
the latest issue of a month, and Mega reissues some cards mid-month, most
with the same tariff and another first-year ristourne, some with another
price: Smart Fixed was 5,02 c EUR/kWh up to 5 March 2026 and 5,73 from the
6th, 7,60 up to 21 April and 6,59 from the 22nd. A reissue's day does not
carry over to other months, so a past month's days are asked for one by one,
the last one first. Mega put the date in the name product by product (Smart
Fixed's in May 2024, Online Flex's in September 2025), and a month without a
dated card is asked for by the name without one. The CDN answers a name it
has no card for with a web page, under HTTP 200.

Every figure is 6% VAT inclusive. The Flex products index monthly on the
arithmetic mean of the EGSI day-ahead and weekend assessments of ZTP or TTF
over the delivery month, known only once the month is over. The formula is
printed excluding VAT, in c EUR/kWh with the index in c EUR/kWh ("ZTP x 1,08
+ 1,15 c EUR/kWh"). The headline price is a forecast over the next twelve
months; the card also prints its formula at the last month the index is
known for ("pour le mois de aout 2026 ... Compteur mono-horaire : 8.28"),
which is the price read here. Mega publishes both indices month by month on
its indexation page as "ZTP mensuel" and "TTF1", in EUR/kWh excluding VAT.
The July to September 2026 cards print the formula at the page's value to
the card's rounding; the October 2026 ZTP cards print 0,02 to 0,03 c EUR/kWh
under it, the TTF ones still match.

The first-year ristourne most cards offer (a c EUR/kWh reduction, a fixed
fee reduction, or both) is a credit over the first contract year, granted
from the first advance invoice on the October 2026 cards and after twelve
or fourteen months, capped at 848 EUR, on the cards before them. It is not
part of the tariff, so it is not read.

Mega's CDN sends the cards with a bogus "Content-Encoding: UTF-8" header,
which aiohttp ignores as an encoding it does not know.

Off-peak Flex, Off-peak Fixed, Prepaid Flex and Prepaid Fixed left the
listing and the product pages on 30 October 2026, in every region. A
household on one is priced on its last card, October's, and its past months
are built off that card's name, since the listing no longer links one.

Zen Fixed was off the listing in the first days of November 2026, in every
region, while the fixed-price page still sold it and the CDN served its card.
A card so dropped is built off the last listed one's name, moved to this month.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import date

import aiohttp
from homeassistant.util import dt as dt_util

from ..const import (
    DSO_RESA,
    DSO_SIBELGA,
    OSP_Q10_LOW,
    REGION_BRUSSELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
)
from ._minimum_fee import minimum_fee
from ._network import (
    FLUVIUS_LABELS,
    FLUVIUS_MERGED,
    METERING,
    ORES_LABELS,
    T1_FIXED,
    T1_PROP,
    T2_FIXED,
    T2_PROP,
    T3_FIXED,
    T3_PROP,
    excise_bands,
    osp_table,
    read_dsos,
    require_region,
    signing_dsos,
)
from ._parse import (
    SIGN_CHARS,
    elements,
    html_cells,
    in_tag,
    month_date,
    parse_sign,
    require_contract,
    to_float,
)
from ._pdf import (
    MAX_INDEX_PAGE_BYTES,
    fetch_pdf_text,
    fetch_text,
    head_headers,
    is_missing_card_error,
    printed_vat_rate,
)
from ._rates import ALL_REGIONS, Contract, FixedRates, IndexedRates, TariffKind
from ._validity import day_card, end_of_month, future_month, month_card
from .base import (
    DsoOverlay,
    ExtractorError,
    IndexTable,
    SupplierExtractor,
    SupplierSnapshot,
    TaxOverlay,
    no_card_listed,
    stand_in_name,
)

_LISTING_URL = "https://www.mega.be/fr/energie/cartes-tarifaires"
_INDEX_URL = "https://www.mega.be/fr/energie/indexation-de-nos-produits-variables"
_CARD_BASE = "https://my.mega.be/resources/tarif/Mega-FR-NG-B2C-"

_REGION_TO_CODE: dict[str, str] = {
    REGION_FLANDERS: "VL",
    REGION_WALLONIA: "WL",
    REGION_BRUSSELS: "BX",
}


@dataclass(frozen=True)
class _ContractDef:
    contract_id: str
    label: str
    kind: TariffKind
    listing_name: str  # the data-product-element value on the listing
    card_name: str  # the name the card prints, less its term ("2Y")
    regions: frozenset[str] = ALL_REGIONS
    # The first day Mega no longer sold it.
    withdrawn: date | None = None
    # The name past the region code of the last card the listing linked,
    # which stands in for the listing's link once the listing drops the
    # product: a withdrawn one, or one Mega still sells and publishes.
    last_card: str = ""


# The day the listing stopped linking Off-peak Flex and Fixed and Prepaid
# Flex and Fixed, whose October 2026 cards are their last.
_OFFPEAK_PREPAID_WITHDRAWN = date(2026, 10, 30)

# Every residential gas product on the listing, and the ones it dropped, still
# offered to the households on them. There is no Dynamic gas card, and
# Off-peak Impact has a Walloon card only, priced like Off-peak Flex. The
# listing also links two SME cards, which are professional and not listed
# here.
_CONTRACTS: tuple[_ContractDef, ...] = (
    _ContractDef("mega_smart_flex", "Mega Smart Flex", "indexed", "Smart Flex", "Smart Flex"),
    _ContractDef("mega_cosy_flex", "Mega Cosy Flex", "indexed", "Cosy Flex", "Cosy Flex"),
    _ContractDef("mega_online_flex", "Mega Online Flex", "indexed", "Online Flex", "Online Flex"),
    _ContractDef(
        "mega_prepaid_flex",
        "Mega Prepaid Flex",
        "indexed",
        "Prepaid Flex",
        "Prepaid Flex",
        withdrawn=_OFFPEAK_PREPAID_WITHDRAWN,
        last_card="102026-Prepaid",
    ),
    _ContractDef(
        "mega_offpeak_flex",
        "Mega Off-peak Flex",
        "indexed",
        "Off-peak Flex",
        "Offpeak Flex",
        withdrawn=_OFFPEAK_PREPAID_WITHDRAWN,
        last_card="102026-Offpeak-Bi-Var",
    ),
    _ContractDef(
        "mega_offpeak_impact",
        "Mega Off-peak Impact",
        "indexed",
        "Off-peak Impact",
        "Offpeak Impact Flex",
        regions=frozenset({REGION_WALLONIA}),
        # Off the listing with the January 2027 cards, while the CDN has its
        # card of that month, "valables pour tout contrat signé en 01/2027".
        last_card="122026-Offpeak-Impact-Var",
    ),
    _ContractDef("mega_smart_fixed", "Mega Smart Fixed", "fixed", "Smart Fixed", "Smart Fixed"),
    _ContractDef("mega_cosy_fixed", "Mega Cosy Fixed", "fixed", "Cosy Fixed", "Cosy Fixed"),
    _ContractDef("mega_online_fixed", "Mega Online Fixed", "fixed", "Online Fixed", "Online Fixed"),
    _ContractDef(
        "mega_prepaid_fixed",
        "Mega Prepaid Fixed",
        "fixed",
        "Prepaid Fixed",
        "Prepaid Fixed",
        withdrawn=_OFFPEAK_PREPAID_WITHDRAWN,
        last_card="102026-Prepaid0110-Fix",
    ),
    _ContractDef(
        "mega_offpeak_fixed",
        "Mega Off-peak Fixed",
        "fixed",
        "Off-peak Fixed",
        "Offpeak Fixed",
        withdrawn=_OFFPEAK_PREPAID_WITHDRAWN,
        last_card="102026-Offpeak-Bi0110-Fix",
    ),
    # Off the listing with the first November 2026 cards, in every region,
    # while the fixed-price page still sold it and the CDN served its November
    # card under October's name moved a month. Back on it by 5 November; the
    # last card still stands in should it go again.
    _ContractDef(
        "mega_zen_fixed",
        "Mega Zen Fixed",
        "fixed",
        "Zen Fixed",
        "Zen Fixed",
        last_card="102026-Zen0110-Fix",
    ),
)
_CONTRACTS_BY_ID = {c.contract_id: c for c in _CONTRACTS}


def _region_code(contract: _ContractDef, region: str) -> str:
    if region not in contract.regions:
        raise ExtractorError(f"Mega {contract.contract_id}: not sold in region {region!r}")
    return _REGION_TO_CODE[region]


def _listed_url(listing: str, contract: _ContractDef, code: str) -> str | None:
    """The link the listing carries for ``contract``'s gas card in the
    region ``code``, pinned to that segment, so the electricity card and
    the other regions' links of the same product never match. Looked for
    in the element's tag as :func:`parse_catalog` reads the listing."""
    element = re.compile(r'data-product-element="' + re.escape(contract.listing_name) + '"')
    link = re.compile(r'href="(' + re.escape(_CARD_BASE) + code + r'-\d{6}-[^"]+\.pdf)"')
    found = next(in_tag(listing, element, link), None)
    return None if found is None else found[1].group(1)


def card_url(listing: str, contract_id: str, region: str) -> str:
    """The URL of the card the listing links for ``contract_id`` in ``region``.

    Mega drops one region's block of a product from the listing now and then
    while still publishing its card: the electricity listing lost Dynamic
    Wallonia overnight in July 2026. The regional cards differ only by their
    -B2C-<code>- segment, so another region's link is rewritten for it. That
    is a guess at the URL: a card not published there fails its download,
    and a card of another region fails ``require_region``.

    A product no region links any more takes its ``last_card``, moved to
    this month, as Zen Fixed did when the first November 2026 listing dropped
    it. A card Mega did not publish under that name fails on the CDN's stub.
    """
    contract = require_contract(_CONTRACTS_BY_ID, contract_id, "Mega")
    code = _region_code(contract, region)
    url = _listed_url(listing, contract, code)
    if url is not None:
        return url
    for other in _REGION_TO_CODE.values():
        sibling = None if other == code else _listed_url(listing, contract, other)
        if sibling is not None:
            return sibling.replace(f"-NG-B2C-{other}-", f"-NG-B2C-{code}-", 1)
    if contract.last_card:
        first = dt_util.now().date().replace(day=1)
        return issued_urls(_last_card_url(contract, code), first)[0]
    raise no_card_listed(
        f"Mega {contract_id}: no {code} card on the listing", _CARD_BASE in listing
    )


# Every product whose listing element links a residential gas card; the SME
# cards are -NG-B2B- and the electricity ones -EL-. The link is looked for
# in the element's tag with in_tag: a pattern lazily spanning the tag looked
# to the next ">" again from every element, and 100 kB of elements that no
# ">" followed took 5 s.
_LISTED_ELEMENT_RE = re.compile(r'data-product-element="([^"]+)"')
_LISTED_LINK_RE = re.compile(r'href="' + re.escape(_CARD_BASE))


def parse_catalog(listing: str) -> set[str]:
    """The gas products the listing links a card for, by contract id; a
    product no contract is gets ``mega_<words>``.

    A product read off its ``last_card`` is counted as long as it is sold:
    the listing dropped Zen Fixed for the first days of November 2026 while
    the fixed-price page still sold it, and that is no news.
    """
    by_name = {c.listing_name: c.contract_id for c in _CONTRACTS}
    names = [element[1] for element, _link in in_tag(listing, _LISTED_ELEMENT_RE, _LISTED_LINK_RE)]
    listed = {
        by_name.get(name, "mega_" + "_".join(re.findall(r"[a-z0-9]+", name.lower())))
        for name in names
    }
    return listed | {c.contract_id for c in _CONTRACTS if c.last_card and c.withdrawn is None}


async def discover(session: aiohttp.ClientSession) -> set[str]:
    """The gas products Mega sells today, as its listing links them."""
    return parse_catalog(await fetch_text(session, _LISTING_URL))


def _last_card_url(contract: _ContractDef, code: str) -> str:
    """The last card the listing linked for ``contract`` in the region ``code``."""
    return f"{_CARD_BASE}{code}-{contract.last_card}.pdf"


# The "-MMYYYY-" segment, looked for in the file name before its ".pdf":
# "(?=[^/]*\.pdf$)" after the segment looked along the rest of the URL again
# from every such segment, in time growing with their square.
_URL_MONTH_RE = re.compile(r"-(\d{2})(\d{4})-")


def issued_urls(current: str, until: date) -> list[str]:
    """The URLs the product of ``current`` can have a card at for ``until``'s
    month, issued on that day first and on the 1st after it, then the one
    without an issue date.

    Both months in the filename move: the ``-MMYYYY-`` segment and the month
    of the suffix's issue date, which a link may still have of an earlier
    month ("012027-Smart0112"). A suffix with no date is the month's only
    name.
    """
    match = None
    if current.endswith(".pdf"):
        match = _URL_MONTH_RE.search(current, current.rfind("/") + 1, len(current) - 4)
    if match is None:
        raise ExtractorError(f"Mega: no month in card URL {current}")
    product, *variant = re.split(
        r"(?<=[A-Za-z])\d{2}(?:0[1-9]|1[0-2])(?=[-.])", current[match.end() :], maxsplit=1
    )
    name = f"{current[: match.start()]}-{until:%m%Y}-{product}"
    if not variant:
        return [name]
    issues = [f"{day:02d}{until:%m}" for day in range(until.day, 0, -1)]
    return [f"{name}{issue}{variant[0]}" for issue in (*issues, "")]


# How many names are asked at once.
_BATCH = 8


async def _is_filed(session: aiohttp.ClientSession, url: str) -> bool:
    """Whether the CDN has a card at ``url``: it answers any other name with
    a web page. A failure that does not say raises, since taken for a missing
    card it would hide the last one."""
    try:
        headers = await head_headers(session, url)
    except ExtractorError as err:
        if not is_missing_card_error(str(err)):
            raise
        return False
    return "text/html" not in headers.get("Content-Type", "").lower()


async def _last_issue(session: aiohttp.ClientSession, current: str, until: date) -> str | None:
    """The URL of the last card Mega issued in ``until``'s month up to that
    day for the product of ``current``, or None where it has none."""
    urls = issued_urls(current, until)
    for at in range(0, len(urls), _BATCH):
        batch = urls[at : at + _BATCH]
        answers = await asyncio.gather(
            *(_is_filed(session, url) for url in batch), return_exceptions=True
        )
        for url, answer in zip(batch, answers, strict=True):
            if isinstance(answer, BaseException):
                raise answer
            if answer:
                return url
    return None


async def fetch(session: aiohttp.ClientSession, contract_id: str, region: str) -> SupplierSnapshot:
    """The card the listing links today for ``contract_id`` in ``region``.

    The listing of 1 January 2027 had moved the month in its links and not
    the issue dates: "012027-Smart0112" led to a page saying the card was
    being generated, while January's card stood under "012027-Smart0101". So
    where the link has no card, the last one issued this month is read."""
    contract = require_contract(_CONTRACTS_BY_ID, contract_id, "Mega")
    if contract.withdrawn is not None:
        raise ExtractorError(
            f"Mega withdrew {contract.label} on {contract.withdrawn:%Y-%m-%d}: "
            "only its past cards are read"
        )
    url = card_url(await fetch_text(session, _LISTING_URL), contract_id, region)
    if not await _is_filed(session, url):
        url = await _last_issue(session, url, dt_util.now().date()) or url
    return await _read(session, contract_id, region, url)


async def _read(
    session: aiohttp.ClientSession, contract_id: str, region: str, url: str
) -> SupplierSnapshot:
    return parse_snapshot(contract_id, region, await fetch_pdf_text(session, url), source_url=url)


async def _read_issued(
    session: aiohttp.ClientSession, contract_id: str, region: str, until: date
) -> SupplierSnapshot | None:
    """The last card issued in ``until``'s month up to that day, its URL
    built off the listing's current one, or off a withdrawn product's last
    card."""
    contract = require_contract(_CONTRACTS_BY_ID, contract_id, "Mega")
    if contract.withdrawn is None:
        current = card_url(await fetch_text(session, _LISTING_URL), contract_id, region)
    else:
        current = _last_card_url(contract, _region_code(contract, region))
    url = await _last_issue(session, current, until)
    return None if url is None else await _read(session, contract_id, region, url)


async def fetch_for_month(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    year_month: date,
) -> SupplierSnapshot | None:
    """The card Mega published for a past month, the last one where it
    reissued it, or None. For the running month, asked for once the listing
    links the next one's card, the last one issued by today.

    A month ahead of Home Assistant's clock is refused rather than asked
    for. A transient failure raises so the month cache retries it; any other
    failure is a month with no card, and a card naming another month than
    the one asked for is refused too.
    """
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None or region not in contract.regions:
        return None
    if future_month(year_month):
        return None
    last = min(end_of_month(year_month.year, year_month.month), dt_util.now().date())
    return await month_card(_read_issued(session, contract_id, region, last), year_month)


async def fetch_on_day(
    session: aiohttp.ClientSession, contract_id: str, region: str, day: date
) -> SupplierSnapshot | None:
    """The card in force on ``day``, for a contract signed that day in a
    month whose card was reissued, or None where Mega has none: a failure
    that may pass raises (``day_card``)."""
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None or region not in contract.regions:
        return None
    return await day_card(_read_issued(session, contract_id, region, day), day.replace(day=1))


_FIG = r"\d+(?:[.,]\d+)?"
# What separates a label from its figure: a line break up to pypdf 7.1,
# which put every piece the card draws on a line of its own, a space from
# 7.2, which keeps the pieces of one line together. Taken whole, as
# LINE_BREAK is, before a figure that cannot begin with a space.
_GAP = r"(?>\s+)"


def parse_snapshot(
    contract_id: str, region: str, text: str, *, source_url: str = _LISTING_URL
) -> SupplierSnapshot:
    """Parse one regional card's text as pypdf extracts it."""
    contract = require_contract(_CONTRACTS_BY_ID, contract_id, "Mega")
    _region_code(contract, region)
    flat = " ".join(text.split())
    _check_product(text, contract)
    card_month = _card_month(flat)
    vat_rate = printed_vat_rate(flat, r"TVA\s+(\d+(?:[.,]\d+)?)\s*%\s+incluse")
    if vat_rate is None:
        raise ExtractorError("Mega: VAT statement not found")
    bands, contribution = _excise(text, flat)
    return SupplierSnapshot(
        supplier="mega",
        contract=contract_id,
        energy=_energy(text, flat, contract, 1.0 + vat_rate),
        dsos=signing_dsos(lambda: _dsos(text, region), card_month, FLUVIUS_MERGED),
        taxes=TaxOverlay(
            excise_bands=bands,
            energy_contribution=contribution,
            connection_fee=_connection_fee(text) if region == REGION_WALLONIA else 0.0,
            osp_by_caliber=_osp(text) if region == REGION_BRUSSELS else None,
            card_vat_rate=vat_rate,
        ),
        source_url=source_url,
        publication_label=f"{card_month:%Y-%m}",
        valid_until=end_of_month(card_month.year, card_month.month),
        minimum_fee=minimum_fee(text),
    )


# "Gaz naturel / Smart Flex 2Y / (Variable)" up to pypdf 7.1, "Gaz naturel
# Smart Flex 2Y (Variable)" from 7.2. The term is not part of the name: the
# January 2025 card printed "Smart Flex" alone. The name is what follows
# "Gaz naturel" up to the end of its line or the parenthesis, taken whole
# and at most 80 characters, so that a search tried from every "Gaz
# naturel" of a long line does not scan it to the end again each time.
_PRODUCT_RE = re.compile(r"Gaz naturel(?>\s+)(?>([^\n(]{1,80}))(?>\s*)\((?:Variable|Fixe)\)")
# The term after the name, from the first space before it: tried from
# every space of a run, it was scanned to the end of the run again.
_TERM_RE = re.compile(r"(?<!\s)\s+\d+Y$")


def _check_product(text: str, contract: _ContractDef) -> None:
    """Refuse a card printed for another product than ``contract``.

    An archive URL is built rather than linked, so the card it lands on is
    checked for the product it prices before any figure is trusted.
    """
    match = _PRODUCT_RE.search(text)
    if match is None:
        raise ExtractorError("Mega: product name not found")
    printed = _TERM_RE.sub("", match.group(1).strip())
    if printed != contract.card_name:
        raise ExtractorError(f"Mega {contract.contract_id}: card is for {printed!r}")


_CARD_MONTH_RE = re.compile(r"Prix du mois (\d{2})/(\d{4})")


def _card_month(flat: str) -> date:
    """The month the card is for: "Prix du mois 09/2026"."""
    match = _CARD_MONTH_RE.search(flat)
    if match is None or not 1 <= int(match.group(1)) <= 12:
        raise ExtractorError("Mega: card month not found")
    return month_date(match.group(2), match.group(1), "Mega")


_PRICE_RE = re.compile(rf"Coût énergie \(c€/kWh\){_GAP}({_FIG})\s*\n")
_FEE_RE = re.compile(rf"Redevance fixe \(€/an\){_GAP}({_FIG})\s*\n")
# Since January 2027 the formula starts with the yearly fee before VAT, the one
# the energy block prints with it: "66,04€ + ZTP x 1,08 + 1,6 c€/kWh" beside
# "Redevance fixe (€/an) 70".
_FORMULA_RE = re.compile(
    rf"formule tarifaire pour le gaz est la suivante \(HTVA\) ?: "
    rf"(?:(?P<fee>{_FIG}) ?€ \+ )?"
    rf"(?P<formula>(?P<index>ZTP|TTF)1? x (?P<factor>{_FIG}) "
    rf"(?P<sign>[{SIGN_CHARS}]) (?P<base>{_FIG}) c€/kWh)"
)
# The index the formula names, as the card defines it. The January 2024 card
# calls it TTF1 in the formula, as the indexation page does, and TTF there. It has to be the
# definition of the series Mega's indexation page publishes under the name
# mapped below, or the price would be resolved against another index.
_INDEX_DEFINITION_RE = re.compile(
    r"moyenne arithmétique des cotations journalières Day Ahead et Weekend "
    r"(ZTP|TTF) \(EGSI\) durant le mois de fourniture"
)
ZTP_EGSI = "ZTP mensuel"
TTF_EGSI = "TTF1"
_INDEX_NAMES: dict[str, str] = {"ZTP": ZTP_EGSI, "TTF": TTF_EGSI}
# "Les derniers prix constates ... pour le mois de aout 2026 (...) sont les
# suivants (c EUR/kWh) : Compteur mono-horaire : 8.28." The label wraps at
# its hyphen.
_LAST_KNOWN_RE = re.compile(
    rf"derniers prix constatés .{{0,600}}?sont les suivants \(c€/kWh\) : "
    rf"Compteur mono- ?horaire : ({_FIG})"
)


def _energy(text: str, flat: str, contract: _ContractDef, vat: float) -> FixedRates | IndexedRates:
    price = _PRICE_RE.search(text)
    fee = _FEE_RE.search(text)
    if price is None or fee is None:
        raise ExtractorError("Mega: energy price block not found")
    yearly_fee = to_float(fee.group(1))
    headline = to_float(price.group(1))
    # Zen Fixed's card for January 2026, the month before Mega first sold it,
    # is a draft: 0 for the price and for the fee.
    if headline == 0:
        raise ExtractorError("Mega: the card's energy price is 0")
    if contract.kind == "fixed":
        return FixedRates(price=headline / 100.0, yearly_fixed_fee=yearly_fee)

    formula = _FORMULA_RE.search(flat)
    definition = _INDEX_DEFINITION_RE.search(flat)
    if formula is None or definition is None:
        raise ExtractorError("Mega: indexation formula not found")
    if formula["index"] != definition.group(1):
        raise ExtractorError("Mega: the formula and its index definition disagree")
    if formula["fee"] and abs(to_float(formula["fee"]) * vat - yearly_fee) > 0.02:
        raise ExtractorError("Mega: the formula and the energy block disagree on the yearly fee")
    # The price at the last month the index is known for is a fact; the
    # headline is a twelve-month forecast, kept for a card that stops
    # printing the other.
    last_known = _LAST_KNOWN_RE.search(flat)
    printed = to_float(last_known.group(1)) if last_known else headline
    base = parse_sign(formula["sign"]) * to_float(formula["base"])
    return IndexedRates(
        # c EUR/kWh on an index in c EUR/kWh is EUR/kWh per 1000 EUR/MWh.
        factor=to_float(formula["factor"]) / 1000.0 * vat,
        base=base / 100.0 * vat,
        index=_INDEX_NAMES[formula["index"]],
        price=printed / 100.0,
        yearly_fixed_fee=yearly_fee,
        formula=formula["formula"],
    )


# The distribution table as the header prints it: the three proportional
# terms (c EUR/kWh) then the three fixed ones (EUR/year), then Flanders's
# data management or Brussels's yearly metering fee. Wallonia has neither.
_TIERS = (T1_PROP, T2_PROP, T3_PROP, T1_FIXED, T2_FIXED, T3_FIXED)
_COLUMNS: dict[str, tuple[str, ...]] = {
    REGION_FLANDERS: (*_TIERS, METERING),
    REGION_WALLONIA: _TIERS,
    REGION_BRUSSELS: (*_TIERS, METERING),
}
_LABELS: dict[str, dict[str, str]] = {
    REGION_FLANDERS: FLUVIUS_LABELS,
    REGION_WALLONIA: {**ORES_LABELS, "RESA": DSO_RESA},
    REGION_BRUSSELS: {"Sibelga": DSO_SIBELGA},
}
_FIGURE_LINE_RE = re.compile(_FIG)
# The figure ends the line, or from pypdf 7.2 runs into the footnote some
# cards print on the same line: "Coût du transport 0.165(1) Ces prix".
_TRANSPORT_RE = re.compile(rf"Coût du transport{_GAP}({_FIG})(?![\d.,])")


def _table_rows(text: str) -> str:
    """The distribution table with each row on one line.

    pypdf up to 7.1 gives one cell per line, 7.2 a row per line, the label
    first and wrapped where it is long ("ORES (Brabant" / "wallon)",
    "Fluvius Halle-" / "Vilvoorde"). A figure joins the row above it, and a
    line after a label left open by a hyphen or a parenthesis completes that
    label. The header's own wrapped lines end up as rows of the wrong width,
    which the readers skip.
    """
    start = text.find("Prix de la distribution et du transport")
    end = text.find("Taxes, redevances", start)
    if start < 0 or end < 0:
        raise ExtractorError("Mega: distribution table not found")
    # Each row as the pieces it is joined from, with the parentheses it has
    # opened and not closed counted as they come: a row grown and counted
    # again whole at every line of a label left open took time growing with
    # the square of the table, 4 s for 100 kB.
    rows: list[list[str]] = []
    open_label = False
    unclosed = 0
    for raw in text[start:end].splitlines():
        line = raw.strip()
        if not line:
            continue
        if rows and _FIGURE_LINE_RE.fullmatch(line):
            rows[-1].append(" " + line)
        elif open_label:
            rows[-1].append(line if rows[-1][-1].endswith("-") else " " + line)
        else:
            rows.append([line])
            unclosed = 0
        unclosed += line.count("(") - line.count(")")
        open_label = line.endswith("-") or unclosed > 0
    return "\n".join("".join(row) for row in rows)


def _dsos(text: str, region: str) -> dict[str, DsoOverlay]:
    # Transport is one Fluxys figure, printed once for every DSO.
    transport = _TRANSPORT_RE.search(text)
    if transport is None:
        raise ExtractorError("Mega: transport cost not found")
    dsos = read_dsos(
        _table_rows(text),
        _LABELS[region],
        _COLUMNS[region],
        supplier="Mega",
        transport=to_float(transport.group(1)) / 100.0,
    )
    require_region(dsos, region, "Mega")
    return dsos


# One excise row per slice, followed on the cards printed before August 2026
# by the energy contribution in a column of its own.
_EXCISE_ROW = rf"{_GAP}({_FIG})(?:{_GAP}({_FIG}))?\s*\n"
_EXCISE_LOW_RE = re.compile(r"Consommation entre 0 et 12\.000 kWh" + _EXCISE_ROW)
_EXCISE_HIGH_RE = re.compile(r"Consommation de plus de 12\.000 kWh" + _EXCISE_ROW)
_CONTRIBUTION_ZERO = "La contribution énergétique est fixée à 0"


def _excise(text: str, flat: str) -> tuple[tuple[tuple[float | None, float], ...], float]:
    """The excise bands and the energy contribution, both in EUR/kWh.

    A card without the contribution column states the levy is zero, and
    one stating neither is a layout change rather than a zero.
    """
    low = _EXCISE_LOW_RE.search(text)
    high = _EXCISE_HIGH_RE.search(text)
    if low is None or high is None:
        raise ExtractorError("Mega: federal excise rows not found")
    bands = excise_bands(to_float(low.group(1)) / 100.0, to_float(high.group(1)) / 100.0)
    if low.group(2) != high.group(2):
        raise ExtractorError("Mega: the energy contribution differs between the slices")
    if low.group(2) is not None:
        return bands, to_float(low.group(2)) / 100.0
    if _CONTRIBUTION_ZERO not in flat:
        raise ExtractorError("Mega: energy contribution not found")
    return bands, 0.0


_CONNECTION_FEE_RE = re.compile(rf"Redevance de raccordement{_GAP}({_FIG})\s*\n")


def _connection_fee(text: str) -> float:
    """The Walloon connection fee as printed. The law's fee is billed
    whatever a card prints, so a card without the row reads as zero rather
    than being refused."""
    match = _CONNECTION_FEE_RE.search(text)
    return 0.0 if match is None else to_float(match.group(1)) / 100.0


# "6 ou 10 m / 3 / /heure* / 3.56" up to pypdf 7.1, "6 ou 10 m3/heure* 3.56"
# from 7.2: the caliber, its unit, the footnote marks, then the amount.
_OSP_AMOUNT_RE = re.compile(rf"/heure\**{_GAP}({_FIG})\s*$", re.MULTILINE)
# Between the smallest caliber's levy for a month, 0,29 EUR in January 2024,
# and for a year, 3,43 that March.
_OSP_YEARLY_FROM = 1.0


def _osp(text: str) -> dict[str, float]:
    """The Brussels levy in EUR/year.

    The cards up to June 2024 head the table "(€/mois)", but only those up to
    February print a month's amounts under it: from March they are a year's,
    which the heading says from July. So the heading counts only over amounts
    too small to be a year's.
    """
    start = text.find("Obligations de Service Public")
    end = text.find("Lorsque la dernière consommation", start)
    if start < 0 or end < 0:
        raise ExtractorError("Mega: Brussels levy table not found")
    table = text[start:end]
    amounts = [to_float(value) for value in _OSP_AMOUNT_RE.findall(table)]
    levy = osp_table(amounts, supplier="Mega")
    if "(€/mois)" in table and levy[OSP_Q10_LOW] < _OSP_YEARLY_FROM:
        return {caliber: amount * 12.0 for caliber, amount in levy.items()}
    return levy


# One row of the index page and the series it is of, found from its opening
# to its closing (_parse.elements): "<tr data-line=...>(.*?)</tr>" scanned to
# the end of the page from every row no closing followed, 26 s over 72 kB.
# A row naming no series is the heading of a table, "Du | Au | Prix €/kWh
# (htva)", whose last cell is the only statement of the unit and VAT basis
# of the values under it. They are read under that heading alone: a table
# headed in c€/kWh or €/MWh would come out a hundred or a thousand times
# off, as Engie's index did when its page gained a table in c€/kWh.
_INDEX_ROW_RE = re.compile(r'<tr(?: data-line="([^"]+)"|(?=[\s>]))')
_INDEX_ROW_END_RE = re.compile("</tr>")
_INDEX_HEADING = "Prix €/kWh (htva)"
_MONTH_START_RE = re.compile(r"01-(0[1-9]|1[0-2])-(\d{4})")
_INDEX_VALUE_RE = re.compile(r"€\s*(\d+[.,]\d+)")


def parse_index_page(page: str) -> IndexTable:
    """Mega's monthly ZTP and TTF values, by delivery month, in EUR/MWh.

    One row per month, newest first: "01-08-2026 | 01-09-2026 | EUR0.0617121"
    in EUR/kWh excluding VAT. A row that does not run from the first of a
    month to the first of the next is not a monthly value and is skipped,
    and so is every row of a table headed in another unit.
    """
    table: IndexTable = {name: {} for name in _INDEX_NAMES.values()}
    heading: str | None = None
    for opened, row, _closed in elements(page, _INDEX_ROW_RE, _INDEX_ROW_END_RE):
        name = opened.group(1)
        cells = html_cells(row)
        if name is None:
            heading = cells[-1] if cells else None
            continue
        if name not in table or heading != _INDEX_HEADING:
            continue
        if len(cells) != 3:
            continue
        start = _MONTH_START_RE.fullmatch(cells[0])
        end = _MONTH_START_RE.fullmatch(cells[1])
        value = _INDEX_VALUE_RE.fullmatch(cells[2])
        if start is None or end is None or value is None:
            continue
        year, month = int(start.group(2)), int(start.group(1))
        if (int(end.group(2)), int(end.group(1))) != (year + month // 12, month % 12 + 1):
            continue
        table[name][f"{year}-{month:02d}"] = to_float(value.group(1)) * 1000.0
    missing = sorted(name for name, values in table.items() if not values)
    if missing:
        raise ExtractorError(
            f"Mega: index values not found: {', '.join(missing)} (read under the "
            f"heading {_INDEX_HEADING!r} only)"
        )
    return table


async def fetch_index(session: aiohttp.ClientSession) -> IndexTable:
    """Mega's published gas index values."""
    return parse_index_page(await fetch_text(session, _INDEX_URL, limit=MAX_INDEX_PAGE_BYTES))


async def lent_index(session: aiohttp.ClientSession, series: str, index: str) -> IndexTable:
    """Mega's values of ``series``, the monthly mean of EEX's day-ahead and
    weekend EGSI prices, as the stand-in of ``index``, which a supplier whose
    formula names that mean publishes no value of (``stand_in_name``)."""
    return {stand_in_name(index): (await fetch_index(session))[series]}


EXTRACTOR = SupplierExtractor(
    id="mega",
    label="Mega",
    contracts=tuple(
        Contract(
            id=c.contract_id,
            label=c.label,
            kind=c.kind,
            regions=c.regions,
            withdrawn=c.withdrawn,
            # The listing: "Mega commercialise ses produits à Bruxelles
            # uniquement aux clients professionnels ou par l'intermédiaire
            # d'achats groupés".
            unranked=frozenset({REGION_BRUSSELS}),
        )
        for c in _CONTRACTS
    ),
    fetch=fetch,
    fetch_for_month=fetch_for_month,
    fetch_on_day=fetch_on_day,
    fetch_index=fetch_index,
    discover=discover,
    sweep_cost_s=2.1,
)
