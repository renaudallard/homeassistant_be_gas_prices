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

"""Sparki gas card extractor.

Sparki lists its cards on https://sparki.be/elektriciteit-gas/tariefkaarten/,
newest month first, as WordPress uploads:

    https://sparki.be/wp-content/uploads/<YYYY>/<MM>/
        Sparki_Tariefkaart_<month>_Particulier_<product>_Gas_<NL|FR>.pdf

with the Dutch month name on both languages and no year. The upload folder
is not the price month (the April to June cards were uploaded in July), so
the card is found on the listing and dated by its own text. The listing keeps
every month since April 2026, which makes it the archive. The NL card is for
Flanders, the FR card for Wallonia; there is no Brussels card. The product is
SelfService, AtYourService or, from November 2026, SelfServiceWinterdeal, a
one-year contract on a formula of its own, "Self service Winterdeal" on the
Dutch card and "Self service Offre d’hiver" on the French one.

The formula, "((0,105* TTF EGSI EEX DA)+0,8)*1,06" (c EUR/kWh, VAT
inclusive, the index in EUR/MWh), names EEX's day-ahead TTF index from
October 2026 on and only "TTF" before; neither the card, the general
conditions (which defer to the card) nor the site say how it is averaged, and
Sparki publishes no values. The printed "Geschatte maandprijs" is no month's
price: the NL card says it is based on the VNR methodology and prints the
value used, "6,24 c€/kWh", 62,4 EUR/MWh, a twelve-month estimate. So the
formula is priced at the closest index published, the mean of the delivery
month's EGSI TTF prices as Mega gives it (``mega.lent_index``), and every
month priced on it is provisional.

The NL card also says "Onbalanskosten en transportkosten voor gas zijn in de
prijs inbegrepen" while its network table prints the Fluxys transport rate;
the table is read as printed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

import aiohttp

from ..const import DSO_RESA, REGION_FLANDERS, REGION_WALLONIA
from . import mega
from ._messages import shown_text
from ._network import (
    FLUVIUS_LABELS,
    METERING,
    ORES_LABELS,
    T1_FIXED,
    T1_PROP,
    T2_FIXED,
    T2_PROP,
    T3_FIXED,
    T3_PROP,
    TRANSPORT,
    excise_bands,
    printed_contribution,
    read_dsos,
    require_region,
)
from ._parse import elements, fold_accents, require_contract, search_once_per_line, to_float
from ._pdf import (
    MONTH_NAMES,
    NL_MONTHS,
    fetch_pdf_text_layout,
    fetch_text,
    is_transient_fetch_error,
    printed_vat_rate,
)
from ._rates import Contract, IndexedRates
from ._validity import end_of_month, future_month, month_card, site_down
from .base import (
    DsoOverlay,
    ExtractorError,
    IndexTable,
    SupplierExtractor,
    SupplierSnapshot,
    TaxOverlay,
    no_card_listed,
)

_LISTING_URL = "https://sparki.be/elektriciteit-gas/tariefkaarten/"

_LANGUAGE = {REGION_FLANDERS: "NL", REGION_WALLONIA: "FR"}
# How each card says which region it is for.
_REGION_TEXT = {
    REGION_FLANDERS: "particulieren in Vlaanderen",
    REGION_WALLONIA: "particuliers en Wallonie",
}


@dataclass(frozen=True)
class _ContractDef:
    contract_id: str
    label: str
    products: tuple[str, ...]  # as the cards name it
    file: str  # as the file name spells it


_CONTRACTS: tuple[_ContractDef, ...] = (
    _ContractDef("sparki_self_service", "Sparki Self Service", ("Self Service",), "SelfService"),
    _ContractDef(
        "sparki_self_service_winterdeal",
        "Sparki Self Service Winterdeal",
        ("Self service Winterdeal", "Self service Offre d’hiver"),
        "SelfServiceWinterdeal",
    ),
    _ContractDef(
        "sparki_at_your_service", "Sparki At Your Service", ("At Your Service",), "AtYourService"
    ),
)
_CONTRACTS_BY_ID = {c.contract_id: c for c in _CONTRACTS}


def listed_cards(page: str, contract: _ContractDef, region: str) -> list[tuple[str, str]]:
    """(month name, URL) of every card of the listing for this product and
    region, in the listing's order."""
    pattern = (
        r'href="(https://sparki\.be/wp-content/uploads/\d{4}/\d{2}/Sparki_Tariefkaart_([a-z]+)'
        rf'_Particulier_{contract.file}_Gas_{_LANGUAGE[region]}\.pdf)"'
    )
    seen: set[str] = set()
    cards: list[tuple[str, str]] = []
    for url, month in re.findall(pattern, page):
        if url not in seen:
            seen.add(url)
            cards.append((month, url))
    return cards


def _contract(contract_id: str, region: str) -> _ContractDef:
    contract = require_contract(_CONTRACTS_BY_ID, contract_id, "Sparki")
    if region not in _LANGUAGE:
        raise ExtractorError(f"Sparki {contract_id}: not sold in region {region!r}")
    return contract


async def fetch(session: aiohttp.ClientSession, contract_id: str, region: str) -> SupplierSnapshot:
    """The newest card the listing links for the product and region."""
    contract = _contract(contract_id, region)
    page = await fetch_text(session, _LISTING_URL)
    cards = listed_cards(page, contract, region)
    if not cards:
        others = any(listed_cards(page, other, area) for other in _CONTRACTS for area in _LANGUAGE)
        raise no_card_listed(
            f"Sparki: no {contract.file} {_LANGUAGE[region]} gas card listed", others
        )
    return await _read(session, contract_id, region, cards[0][1])


async def _read(
    session: aiohttp.ClientSession, contract_id: str, region: str, url: str
) -> SupplierSnapshot:
    return parse_snapshot(contract_id, region, await fetch_pdf_text_layout(session, url), url)


async def _read_month(
    session: aiohttp.ClientSession, contract: _ContractDef, region: str, year_month: date
) -> SupplierSnapshot | None:
    name = NL_MONTHS[year_month.month - 1]
    wanted = end_of_month(year_month.year, year_month.month)
    empty: ExtractorError | None = None
    for month, url in listed_cards(await fetch_text(session, _LISTING_URL), contract, region):
        if month != name:
            continue
        try:
            snapshot = await _read(session, contract.contract_id, region, url)
        except ExtractorError as err:
            if site_down(str(err)):
                raise
            # Another year's card of the same name that cannot be read: the
            # one asked for may still be further down the listing.
            if is_transient_fetch_error(str(err)):
                empty = err
            continue
        if snapshot.valid_until == wanted:
            return snapshot
    if empty is not None:
        # It may have been the one asked for.
        raise empty
    return None


async def fetch_for_month(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    year_month: date,
) -> SupplierSnapshot | None:
    """The card the listing links for a past month, or None.

    The file name gives the month but not the year, so every card named
    after the month is read until one is dated ``year_month``. A month ahead
    of today in Home Assistant's zone is not asked for. A transient failure
    raises so the month cache retries it; any other failure is a month with
    no card.
    """
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None or region not in _LANGUAGE:
        return None
    if future_month(year_month):
        return None
    return await month_card(_read_month(session, contract, region, year_month), year_month)


_CARD_MONTH_RE = re.compile(
    r"(?:tariefkaart|carte tarifaire)\s+(?:gas\s+|gaz\s+)?([a-z]+)\s+(20\d{2})\b"
)


def _card_month(text: str) -> date:
    """ "Tariefkaart september 2026" or "Carte tarifaire septembre 2026", and
    from October 2026 "Tariefkaart gas oktober 2026" or "Carte tarifaire gaz
    octobre 2026"."""
    match = _CARD_MONTH_RE.search(fold_accents(text))
    month = MONTH_NAMES.get(match.group(1)) if match else None
    if match is None or month is None:
        raise ExtractorError("Sparki: card month not found")
    return date(int(match.group(2)), month, 1)


# 'product “Self Service”', 'produit “Self service”': the name, read from its
# opening quote to the first closing one after it (_parse.elements). Looked
# for from every opening that no closing quote followed, the pattern scanned
# to the end of the text from each.
_PRODUCT_OPEN_RE = re.compile(r"produ(?:ct|it)\s*“")
_PRODUCT_CLOSE_RE = re.compile("”")
_VAT_PATTERNS = (r"inclusief\s+(\d+)\s*%\s*BTW", r"TVA\s+(\d+)\s*%\s*comprise")
# "21,20 7,79 Geschatte maandprijs" under the line of its units, "€/jaar
# c€/kWh", "€/an c€/kWh" on the French card: the only statement of them, on
# every card since April 2026, and read with the figures. A price restated
# in €/MWh would read ten times itself, a fee restated a month a twelfth.
_PRICE_RE = re.compile(
    r"^([^\n]*)\n(\d+,\d+)\s+(\d+,\d+)\s+(?:Geschatte maandprijs|Prix mensuel estimé)",
    re.MULTILINE,
)
_UNITS = ("€/jaar c€/kWh", "€/an c€/kWh")
# "((0,105*TTF)+0,8)*1,06.", from October 2026 "((0,105* TTF EGSI EEX DA)+0,8)
# *1,06.": up to the full stop. The first "TTF" is taken for good, and the
# formula is tried after the first "formule" of a line only
# (search_once_per_line), which reads the same: a later "TTF" or "formule" on
# the line only leaves less of it to find the full stop in, and trying each
# took time growing with the square of the line.
_FORMULA_START_RE = re.compile(r"formule\s+")
_FORMULA_RE = re.compile(r"(\S(?>.*?TTF).*?)\.(?:\s|$)")
# Its figures, up to the VAT it is grossed by. The index in c€/kWh would be
# another formula, so any other wording is refused.
_FIGURES_RE = re.compile(
    r"\(\((\d+,\d+)\s*\*\s*TTF(?: EGSI EEX DA)?\)\s*\+\s*(\d+,\d+)\)\s*\*\s*(1,\d+)"
)
_INDEX = "TTF EGSI EEX DA"


def _energy(text: str, vat_rate: float) -> IndexedRates:
    """The formula, with the fee and the estimated monthly price: "21,20 7,79
    Geschatte maandprijs"."""
    price = _PRICE_RE.search(text)
    formula = search_once_per_line(text, _FORMULA_START_RE, _FORMULA_RE)
    if price is None or formula is None:
        raise ExtractorError("Sparki: price or formula not found")
    if " ".join(price.group(1).split()) not in _UNITS:
        raise ExtractorError(
            f"Sparki: fee and price are headed {shown_text(price.group(1))!r}, "
            f"expected {_UNITS[0]!r}"
        )
    figures = _FIGURES_RE.fullmatch(formula.group(1))
    if figures is None:
        raise ExtractorError(f"Sparki: formula {shown_text(formula.group(1))!r} not understood")
    vat = to_float(figures.group(3))
    if abs(vat - 1.0 - vat_rate) > 1e-9:
        raise ExtractorError(f"Sparki: formula grossed by {vat}, the card by {vat_rate:.0%}")
    return IndexedRates(
        factor=to_float(figures.group(1)) / 100.0 * vat,
        base=to_float(figures.group(2)) / 100.0 * vat,
        index=_INDEX,
        price=to_float(price.group(3)) / 100.0,
        yearly_fixed_fee=to_float(price.group(2)),
        formula=formula.group(1),
        settled=False,
    )


_FIGURE = r"\s+(\d+[.,]\d+)"
_CONTRIBUTION_RE = re.compile(
    r"(?:Bijdrage op de Energie|Cotisation sur l.énergie) \(c€/kWh\)" + _FIGURE
)
_EXCISE_LOW_RE = re.compile(r"(?:Verbruik tussen|Consommation entre) 0 & 12\.000 kWh" + _FIGURE)
_EXCISE_HIGH_RE = re.compile(r"(?:Verbruik|Consommation) > 12\.000 kWh" + _FIGURE)
_CONNECTION_FEE_RE = re.compile(r"Redevance raccordement" + _FIGURE)


def _taxes(text: str, region: str, vat_rate: float, card_month: date) -> TaxOverlay:
    """The levies, in c EUR/kWh on the card. The high excise band is printed
    with a decimal point ("0.9864"). The law's Walloon connection fee is
    billed whatever a card prints, so a Walloon card without the row reads as
    zero."""
    contribution = _CONTRIBUTION_RE.search(text)
    low = _EXCISE_LOW_RE.search(text)
    high = _EXCISE_HIGH_RE.search(text)
    if low is None or high is None:
        raise ExtractorError("Sparki: excise rows not found")
    connection_fee = 0.0
    fee = _CONNECTION_FEE_RE.search(text) if region == REGION_WALLONIA else None
    if fee is not None:
        connection_fee = to_float(fee.group(1)) / 100.0
    return TaxOverlay(
        excise_bands=excise_bands(to_float(low.group(1)) / 100.0, to_float(high.group(1)) / 100.0),
        energy_contribution=printed_contribution(
            None if contribution is None else contribution.group(1), card_month, supplier="Sparki"
        ),
        connection_fee=connection_fee,
        card_vat_rate=vat_rate,
    )


# Per tier the fixed term then the proportional one, then Flanders's data
# management and transport.
_COLUMNS: dict[str, tuple[str, ...]] = {
    REGION_FLANDERS: (T1_FIXED, T1_PROP, T2_FIXED, T2_PROP, T3_FIXED, T3_PROP, METERING, TRANSPORT),
    REGION_WALLONIA: (T1_FIXED, T1_PROP, T2_FIXED, T2_PROP, T3_FIXED, T3_PROP, TRANSPORT),
}
_LABELS: dict[str, dict[str, str]] = {
    REGION_FLANDERS: FLUVIUS_LABELS,
    REGION_WALLONIA: {**ORES_LABELS, "TECTEO - RESA": DSO_RESA},
}


def _dsos(text: str, region: str) -> dict[str, DsoOverlay]:
    dsos = read_dsos(text, _LABELS[region], _COLUMNS[region], supplier="Sparki")
    require_region(dsos, region, "Sparki")
    return dsos


def parse_snapshot(contract_id: str, region: str, text: str, source_url: str) -> SupplierSnapshot:
    """Parse one card's text as pdfplumber lays it out.

    The card names its product and region in its validity sentence ("geldig
    voor het product “Self Service” ... aan particulieren in Vlaanderen"); a
    card for another one is refused.
    """
    contract = _contract(contract_id, region)
    product = next(
        (
            name
            for _opened, name, _closed in elements(
                text, _PRODUCT_OPEN_RE, _PRODUCT_CLOSE_RE, attributes=False
            )
            if name
        ),
        None,
    )
    # "Self Service" until September 2026, "Self service" from October.
    if product is None or product.casefold() not in {p.casefold() for p in contract.products}:
        raise ExtractorError(f"Sparki: card is not for {contract.products[0]!r}")
    # The French Winterdeal card breaks the line inside the region's words.
    if _REGION_TEXT[region] not in " ".join(text.split()):
        raise ExtractorError(f"Sparki: card is not for {region}")
    vat_rate = printed_vat_rate(text, *_VAT_PATTERNS)
    if vat_rate is None:
        raise ExtractorError("Sparki: VAT statement not found")
    card_month = _card_month(text)
    return SupplierSnapshot(
        supplier="sparki",
        contract=contract_id,
        energy=_energy(text, vat_rate),
        dsos=_dsos(text, region),
        taxes=_taxes(text, region, vat_rate, card_month),
        source_url=source_url,
        publication_label=f"{card_month:%Y-%m}",
        valid_until=end_of_month(card_month.year, card_month.month),
    )


async def fetch_index(session: aiohttp.ClientSession) -> IndexTable:
    """Mega's EGSI TTF means, Sparki publishing none."""
    return await mega.lent_index(session, mega.TTF_EGSI, _INDEX)


EXTRACTOR = SupplierExtractor(
    id="sparki",
    label="Sparki",
    contracts=tuple(
        Contract(
            id=c.contract_id,
            label=c.label,
            kind="indexed",
            regions=frozenset(_LANGUAGE),
        )
        for c in _CONTRACTS
    ),
    fetch=fetch,
    fetch_for_month=fetch_for_month,
    fetch_index=fetch_index,
    sweep_cost_s=2.0,
)
