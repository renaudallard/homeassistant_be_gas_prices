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

"""Engie Belgium gas tariff card extractor.

Engie publishes the current month's card per (product, region) through the
public document endpoint it uses for electricity:

    https://www.engie.be/api/engie/be/ms/pricing/v1/public/pricesAndConditionsPDF
        ?document=<CODE>&monthOffset=0&segment=R&language=F

A gas code reads ``G_<FAMILY>_R_GREY_C_<F|I>_<MM>_<V|W|B>_F``: every gas
family is GREY, F is fixed and I indexed, MM the contract term in months as
Engie writes it (00 for an open-ended one) and the region letter the regional
card. ``monthOffset`` counts months back, which makes the same endpoint the
archive.

The energy price is identical on the three regional cards; the DSO table and
the levies are not, so the configured region's card is read. Every figure is
6% VAT inclusive; the formula is printed excluding VAT and grossed up here.

Two kinds of variable product:

  - EASY Variable indexes on ZTP101, the average of month-ahead quotes taken
    in the month BEFORE delivery. Its value is known when the card is
    printed, and the card prices the month on it ("ZTP101 (Heren) du mois =
    61,7680 €/MWh, d'application pour Septembre 2026"), so its price is
    settled when the month it names is the card's own.
  - FLOW, EMPOWER, DIRECT ONLINE, BASIC ONLINE and the empty-house tariff
    index on ZTPDAM, the mean of the delivery month's day-ahead and weekend
    assessments, known only at month end. Their printed price is the formula
    at the last known value ("Août 2026: 61,5370 €/MWh").

Both indices are published on Engie's indexation page, month by month.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

import aiohttp
from homeassistant.util import dt as dt_util

from ..const import REGION_BRUSSELS, REGION_FLANDERS, REGION_WALLONIA
from ._messages import shown_text
from ._network import (
    FLUVIUS_LABELS,
    FLUVIUS_MERGED,
    METERING,
    ORES_LABELS,
    SKIP,
    T1_FIXED,
    T1_PROP,
    T2_FIXED,
    T2_PROP,
    T3_FIXED,
    T3_PROP,
    TRANSPORT,
    excise_bands,
    osp_table,
    printed_contribution,
    read_dsos,
    require_region,
    signing_dsos,
)
from ._parse import (
    LINE_BREAK,
    fold_accents,
    formula_gives,
    html_rows,
    month_date,
    require_contract,
    stated_unit,
    to_float,
)
from ._pdf import MAX_INDEX_PAGE_BYTES, MONTH_NAMES, fetch_pdf_text, fetch_text
from ._rates import Contract, FixedRates, IndexedRates, TariffKind
from ._validity import end_of_month, month_card
from .base import (
    DsoOverlay,
    ExtractorError,
    IndexTable,
    SupplierExtractor,
    SupplierSnapshot,
    TaxOverlay,
)

_API_URL = "https://www.engie.be/api/engie/be/ms/pricing/v1/public/pricesAndConditionsPDF"
_INDEX_URL = (
    "https://www.engie.be/fr/energie/electricite-gaz/prix-conditions/"
    "parametres-indexation/parametres-indexation-gaz"
)

_REGION_TO_CODE: dict[str, str] = {
    REGION_FLANDERS: "V",
    REGION_WALLONIA: "W",
    REGION_BRUSSELS: "B",
}


@dataclass(frozen=True)
class _ContractDef:
    contract_id: str
    label: str
    kind: TariffKind
    family: str
    rate: str  # F (fixed) or I (indexed) in the code
    months_per_region: dict[str, str]
    # A term Engie renumbered: the first month under the code above, and the
    # code each region's cards carried before it. The endpoint files a card
    # under the code of its own month only.
    renumbered: tuple[date, dict[str, str]] | None = None
    # A product Engie renamed: the first month under the family above, and
    # the family its cards carried before it, in their code and heading.
    renamed: tuple[date, str] | None = None


# Every residential gas product on Engie's conditions page. Dynamic has no gas
# card, Basic Online no Brussels one, and the social tariff is set by the CREG
# and assigned rather than chosen, so it is not listed.
_CONTRACTS: tuple[_ContractDef, ...] = (
    _ContractDef(
        "engie_easy_fixed",
        "Engie Easy Fixe",
        "fixed",
        "EASY",
        "F",
        {"V": "12", "W": "12", "B": "36"},
    ),
    _ContractDef(
        "engie_easy_variable",
        "Engie Easy Variable",
        "indexed",
        "EASY",
        "I",
        {"V": "12", "W": "12", "B": "36"},
    ),
    _ContractDef(
        "engie_flow",
        "Engie Flow",
        "indexed",
        "FLOW",
        "I",
        {"V": "24", "W": "24", "B": "48"},
        # The cards up to December 2024 are served under the shorter term
        # only; from January to September 2025 both codes serve the same card.
        renumbered=(date(2025, 1, 1), {"V": "12", "W": "12", "B": "36"}),
    ),
    _ContractDef(
        "engie_direct_online",
        "Engie Direct Online",
        "indexed",
        "DIRECT_ONLINE",
        "I",
        {"V": "12", "W": "12", "B": "36"},
        renamed=(date(2025, 12, 1), "DIRECT"),
    ),
    _ContractDef(
        "engie_basic_online",
        "Engie Basic Online",
        "indexed",
        "BASIC_ONLINE",
        "I",
        {"V": "24", "W": "24"},
        renamed=(date(2025, 12, 1), "BASIC"),
    ),
    _ContractDef(
        "engie_empower_fixed",
        "Engie Empower Fixe",
        "fixed",
        "EMPOWER",
        "F",
        {"V": "00", "W": "00", "B": "00"},
    ),
    _ContractDef(
        "engie_empower_variable",
        "Engie Empower Variable",
        "indexed",
        "EMPOWER",
        "I",
        {"V": "00", "W": "00", "B": "00"},
    ),
    _ContractDef(
        "engie_empty_house",
        "Engie Empty House",
        "indexed",
        "EMPTYHOUSE",
        "I",
        {"V": "36", "W": "36", "B": "36"},
        # A three-year product since November 2026 and open-ended before:
        # October's card and every one before it are served under "00" only.
        renumbered=(date(2026, 11, 1), {"V": "00", "W": "00", "B": "00"}),
    ),
)
_CONTRACTS_BY_ID = {c.contract_id: c for c in _CONTRACTS}
_CODE_TO_REGION = {code: region for region, code in _REGION_TO_CODE.items()}


def _family(contract: _ContractDef, month: date) -> str:
    """The family ``contract``'s card for ``month`` is filed under."""
    if contract.renamed is not None and month < contract.renamed[0]:
        return contract.renamed[1]
    return contract.family


def _document_url(contract: _ContractDef, region_code: str, month: date, month_offset: int) -> str:
    """The address of ``contract``'s card for ``month``, ``month_offset``
    months before the month the endpoint is in. The month picks the code,
    since a new name or a renumbered term moves it."""
    months = contract.months_per_region[region_code]
    if contract.renumbered is not None and month < contract.renumbered[0]:
        months = contract.renumbered[1][region_code]
    family = _family(contract, month)
    code = f"G_{family}_R_GREY_C_{contract.rate}_{months}_{region_code}_F"
    return f"{_API_URL}?document={code}&monthOffset={month_offset}&segment=R&language=F"


def _region_code(contract: _ContractDef, region: str) -> str:
    code = _REGION_TO_CODE.get(region)
    if code is None or code not in contract.months_per_region:
        raise ExtractorError(f"Engie {contract.contract_id}: not sold in region {region!r}")
    return code


async def fetch(session: aiohttp.ClientSession, contract_id: str, region: str) -> SupplierSnapshot:
    """The configured region's current card for ``contract_id``."""
    contract = require_contract(_CONTRACTS_BY_ID, contract_id, "Engie")
    # Home Assistant's date, as in fetch_for_month: the card archive replays a
    # card with the clock on the day it was read, so a card read before its
    # code changed is asked under the old one again.
    code = _region_code(contract, region)
    url = _document_url(contract, code, dt_util.now().date(), 0)
    return await _read(session, contract_id, region, url)


async def _read(
    session: aiohttp.ClientSession, contract_id: str, region: str, url: str
) -> SupplierSnapshot:
    return parse_snapshot(contract_id, region, await fetch_pdf_text(session, url), url)


async def fetch_for_month(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    year_month: date,
) -> SupplierSnapshot | None:
    """The card Engie published for a past month, or None.

    ``monthOffset`` is the calendar distance from the month the endpoint is
    in, taken in Home Assistant's zone: on a UTC host the OS clock is still
    on the previous month for the first hours of the 1st in Brussels. A
    month ahead of today is refused rather than sent. A transient failure
    raises so the month cache retries it; any other failure is a month with
    no card, and a card naming another month than the one asked for is
    refused too.
    """
    contract = _CONTRACTS_BY_ID.get(contract_id)
    code = _REGION_TO_CODE.get(region)
    if contract is None or code is None or code not in contract.months_per_region:
        return None
    today = dt_util.now().date()
    offset = (today.year - year_month.year) * 12 + (today.month - year_month.month)
    if offset < 0:
        return None
    url = _document_url(contract, code, year_month, offset)
    return await month_card(_read(session, contract_id, region, url), year_month)


def parse_snapshot(
    contract_id: str, region: str, text: str, source_url: str = _API_URL
) -> SupplierSnapshot:
    """Parse one regional card's text as pypdf extracts it."""
    contract = require_contract(_CONTRACTS_BY_ID, contract_id, "Engie")
    card_month = _card_month(text)
    _check_card(text, contract, _region_code(contract, region), card_month)
    vat_rate = _vat_rate(text)
    energy = _energy(text, contract, 1.0 + vat_rate, card_month)
    dsos = signing_dsos(lambda: _dsos(text, region), card_month, FLUVIUS_MERGED)
    return SupplierSnapshot(
        supplier="engie",
        contract=contract_id,
        energy=energy,
        dsos=dsos,
        taxes=TaxOverlay(
            excise_bands=_excise(text),
            energy_contribution=_energy_contribution(text, card_month),
            connection_fee=_connection_fee(text) if region == REGION_WALLONIA else 0.0,
            osp_by_caliber=_osp(text) if region == REGION_BRUSSELS else None,
            card_vat_rate=vat_rate,
        ),
        source_url=source_url,
        publication_label=f"{card_month:%Y-%m}",
        valid_until=end_of_month(card_month.year, card_month.month),
    )


# Each card opens on its product, "Flow (Type : Variable)" or "EASY Fixe 1
# an", the type left out on Empty House's older cards, and names its region.
# A card of another product or region would otherwise be billed, the older
# ones without a DSO row parsing clean as an energy leg.
_PRODUCT_NAMES = {
    "EASY": "easy",
    "FLOW": "flow",
    "DIRECT_ONLINE": "direct online",
    "DIRECT": "direct",
    "BASIC_ONLINE": "basic online",
    "BASIC": "basic",
    "EMPOWER": "empower",
    "EMPTYHOUSE": "tarif batiment vide",
}
_RATE_WORDS = {"F": "fixe", "I": "variable"}
_REGION_LINES = {
    "V": "Pour les particuliers en Région Flamande",
    "W": "Pour les particuliers en Région Wallonne",
    "B": "Pour les particuliers en Région de Bruxelles-Capitale",
}


def _check_card(text: str, contract: _ContractDef, region_code: str, card_month: date) -> None:
    """Refuse a card of another product, rate or region than ``contract``'s
    in ``region_code``, under the name it was sold by in ``card_month``."""
    first = next((line for line in text.splitlines() if line.strip()), "")
    heading = fold_accents(first).strip()
    rates = [rate for rate, word in _RATE_WORDS.items() if re.search(rf"\b{word}\b", heading)]
    if not heading.startswith(_PRODUCT_NAMES[_family(contract, card_month)]) or rates not in (
        [],
        [contract.rate],
    ):
        raise ExtractorError(f"Engie: the card is for {shown_text(first)!r}, not {contract.label}")
    regions = [code for code, line in _REGION_LINES.items() if line in text]
    if regions != [region_code]:
        raise ExtractorError(f"Engie: the card is not for {_REGION_LINES[region_code]!r}")


_CARD_MONTH_RE = re.compile(r"contrats conclus en\s+([A-Za-zÀ-ÿ]+)\s+(\d{4})")


def _card_month(text: str) -> date:
    """The month the card is for: "contrats conclus en Septembre 2026"."""
    match = _CARD_MONTH_RE.search(text)
    month = MONTH_NAMES.get(fold_accents(match.group(1))) if match else None
    if match is None or month is None:
        raise ExtractorError("Engie: card month not found")
    return month_date(match.group(2), month, "Engie")


_VAT_RE = re.compile(r"Prix,\s*(\d+(?:,\d+)?)\s*%\s*de tva comprise")


def _vat_rate(text: str) -> float:
    match = _VAT_RE.search(text)
    if match is None:
        raise ExtractorError("Engie: VAT statement not found")
    return to_float(match.group(1)) / 100.0


# "Redevance fixe (€/an)(11) Prix par kWh(1) (c€/kWh)" is a heading; the
# fixed card prints the two figures on the next line ("60,00 7,939"), the
# variable one prints the monthly price after "Prix mensuels" and the fee
# before a repeated "Prix par kWh". The heading is the only statement of
# the fee's unit, and of a fixed price's, so its two units are read with
# the figures: all 525 archived rows of April 2024 to November 2026 print
# it right above them, the fee in "€/an" and the price in "€cent/kWh" up to
# December 2025 and "c€/kWh" since, a footnote mark after the fee's unit
# from December 2025. A fixed price restated in €/MWh would read ten times
# itself and a fee restated a month a twelfth. pypdf 6.18 ends the
# heading's line before "Prix mensuels" and 6.20 runs the two together, so
# either is taken. Nothing here scans to the end of a line, so a line of
# headings costs its length once.
_HEADING = (
    r"Redevance fixe\s*\(([^()\n]*)\)(?:\(\d+\))?\s+Prix par kWh(?:\(\d+\))?\s*\(([^()\n]*)\)"
)
_FIXED_RE = re.compile(_HEADING + LINE_BREAK + r"(\d+,\d+)\s+(\d+,\d+)\s*\n")
_MONTHLY_RE = re.compile(
    _HEADING + rf"\s*Prix mensuels{LINE_BREAK}(\d+,\d+){LINE_BREAK}(\d+,\d+)\s+Prix par kWh"
)
_FEE_UNIT = "€/an"
_PRICE_UNITS = ("c€/kWh", "€cent/kWh")
_FORMULA_RE = re.compile(
    r"Prélèvement\s*:\s*(\d+,\d+)\s*\+\s*\(\s*(\d+,\d+)\s*x\s*(ZTP101|ZTP ?DAM)\s*\(Heren\)"
)
# Since October 2025 the formula is followed by "Le résultat de ces formules
# est un montant exprimé en c€/kWh.", printed once a card, whose unit ends 61
# or 62 characters behind it on all 228 archived rows for October 2025 on. It
# is the only statement of the formula's own unit: a formula and its price
# both restated in €/MWh still agree at the index value. So a card for that
# month or later printing none is refused as one stating another. The reach
# leaves a few lines of room, as a sentence beyond it now refuses a correct
# card; a card prints only one. The 147 rows of April 2024 to September 2025
# have no such sentence and state no unit near the formula, and a card for
# those months is read as they were.
_RESULT_UNIT_RE = re.compile(
    r"Le\s+résultat\s+de\s+ces\s+formules\s+est\s+un\s+montant\s+exprimé\s+en\s+([^\s.]+)"
)
_RESULT_UNIT = "c€/kWh"
_RESULT_REACH = 300
_RESULT_SINCE = date(2025, 10, 1)
# The index value the printed price is worked out at, once on every card, in
# the formula's footnote: "paramètre ZTP101 (Heren) du mois = 26,7440 €/MWh"
# and "dernière valeur du ZTPDAM (Heren) connue (Décembre 2024: 44,7170
# €/MWh)". Every card's formula is held to its printed price at that value,
# whether or not the card carries the sentence: the sentence says nothing of
# the index, and a card restating the index alone, in c€/kWh with its factor
# ten times larger, would still say c€/kWh there. The cards print the value
# with a comma; a dot, which other Belgian cards print in some figures, reads
# the same.
_INDEX_VALUE_RES = {
    "ZTP101": re.compile(r"ZTP101\s*\(Heren\)\s*du\s+mois\s*=\s*(\d+(?:[.,]\d+)?)\s*€/MWh"),
    "ZTPDAM": re.compile(
        r"ZTP ?DAM\s*\(Heren\)\s*connue\s*\([^():]*:\s*(\d+(?:[.,]\d+)?)\s*€/MWh\)"
    ),
}
# On the 375 archived rows of April 2024 to November 2026 the formula at that
# value gives the printed price back within 0,012%, the rounding of a price
# printed to three decimals, at most 0,015% down to the lowest of them, 3,357.
# Only a price under 1 c€/kWh rounds by more than the tolerance. A factor ten
# times off misses it by 53% or more, a base by 4,1% or more.
_RECOMPUTE_TOLERANCE = 5e-4


# "Le prix ci-dessus a été calculé sur la base du paramètre ZTP101 (Heren) du
# mois = 61,7680 €/MWh, d’application pour Septembre 2026."
_APPLIES_RE = re.compile(r"d.application pour\s+([A-Za-zÀ-ÿ]+)\s+(\d{4})")


def _priced_on_its_month(text: str, card_month: date) -> bool:
    """Whether the card states its ZTP101 value applies to its own month.
    The October 2026 card first went out priced on September's."""
    match = _APPLIES_RE.search(text)
    if match is None:
        return False
    month = MONTH_NAMES.get(fold_accents(match.group(1)))
    if month is None:
        return False
    try:
        return month_date(match.group(2), month, "Engie") == card_month
    except ExtractorError:
        return False


def _energy(
    text: str, contract: _ContractDef, vat: float, card_month: date
) -> FixedRates | IndexedRates:
    if contract.kind == "fixed":
        match = _FIXED_RE.search(text)
        if match is None:
            raise ExtractorError("Engie: fixed price block not found")
        _require_units(match)
        return FixedRates(
            price=to_float(match.group(4)) / 100.0,
            yearly_fixed_fee=to_float(match.group(3)),
        )
    monthly = _MONTHLY_RE.search(text)
    formula = _FORMULA_RE.search(text)
    if monthly is None or formula is None:
        raise ExtractorError("Engie: variable price block or formula not found")
    _require_units(monthly)
    index = _index_name(formula)
    factor = to_float(formula.group(2)) / 100.0 * vat
    base = to_float(formula.group(1)) / 100.0 * vat
    price = to_float(monthly.group(3)) / 100.0
    _require_scale(text, formula, factor, base, price, card_month)
    return IndexedRates(
        factor=factor,
        base=base,
        index=index,
        price=price,
        yearly_fixed_fee=to_float(monthly.group(4)),
        formula=formula.group(0),
        # ZTP101 is set in the month before delivery and the card prices its
        # month on it, when it says so; ZTPDAM is only known once the month
        # is over.
        settled=index == "ZTP101" and _priced_on_its_month(text, card_month),
    )


def _index_name(formula: re.Match[str]) -> str:
    """The index a formula names, "ZTP DAM" on the cards up to January 2024."""
    return formula.group(3).replace(" ", "")


def _require_units(block: re.Match[str]) -> None:
    """Refuse a price block whose heading states its fee in another unit
    than €/an or its price in another than c€/kWh."""
    fee, price = block.group(1, 2)
    if fee != _FEE_UNIT or price not in _PRICE_UNITS:
        raise ExtractorError(
            f"Engie: the card heads its fee and price {shown_text(fee)!r} and "
            f"{shown_text(price)!r}, expected {_FEE_UNIT!r} and {_PRICE_UNITS[0]!r}"
        )


def _require_scale(
    text: str,
    formula: re.Match[str],
    factor: float,
    base: float,
    price: float,
    card_month: date,
) -> None:
    """Refuse a formula its card states in another unit than c€/kWh, or in
    none on a card for October 2025 on, or one that does not give the printed
    price back at the index value the card names in €/MWh: read on the c€/kWh
    scale against an index in €/MWh, a restated formula or index would come
    out ten times off and still parse."""
    unit = stated_unit(text, _RESULT_UNIT_RE, formula.span(), after=_RESULT_REACH)
    if unit != _RESULT_UNIT and (unit is not None or card_month >= _RESULT_SINCE):
        raise ExtractorError(
            f"Engie: the card states its formula in {unit or 'no unit'}, expected {_RESULT_UNIT}"
        )
    index = _index_name(formula)
    stated = _INDEX_VALUE_RES[index].search(text)
    if stated is None:
        raise ExtractorError(
            f"Engie: the card names no {index} value in €/MWh to check its formula on"
        )
    value = to_float(stated.group(1))
    if not formula_gives(price, factor, value, base, tolerance=_RECOMPUTE_TOLERANCE):
        raise ExtractorError(
            f"Engie: the formula gives {(factor * value + base) * 100:.3f} c€/kWh at "
            f"{index} {value} €/MWh where the card prints {price * 100:.3f}"
        )


# The table columns as each regional card's header lays them out: per tier the
# fixed term then the proportional one, then Flanders's data management and
# Brussels's two metering fees (yearly and monthly reading), then transport.
_COLUMNS: dict[str, tuple[str, ...]] = {
    REGION_FLANDERS: (T1_FIXED, T1_PROP, T2_FIXED, T2_PROP, T3_FIXED, T3_PROP, METERING, TRANSPORT),
    REGION_WALLONIA: (T1_FIXED, T1_PROP, T2_FIXED, T2_PROP, T3_FIXED, T3_PROP, TRANSPORT),
    REGION_BRUSSELS: (
        T1_FIXED,
        T1_PROP,
        T2_FIXED,
        T2_PROP,
        T3_FIXED,
        T3_PROP,
        METERING,
        SKIP,
        TRANSPORT,
    ),
}
_LABELS: dict[str, dict[str, str]] = {
    REGION_FLANDERS: FLUVIUS_LABELS,
    REGION_WALLONIA: {**ORES_LABELS, "TECTEO - RESA": "resa"},
    REGION_BRUSSELS: {"SIBELGA": "sibelga"},
}


def _dsos(text: str, region: str) -> dict[str, DsoOverlay]:
    dsos = read_dsos(
        text,
        _LABELS[region],
        _COLUMNS[region],
        supplier="Engie",
        after="Coûts de réseaux",
    )
    require_region(dsos, region, "Engie")
    return dsos


_EXCISE_LOW_RE = re.compile(r"Consommation entre 0 & 12\.000 kWh\s+(\d+,\d+)")
# The cards of November 2023 to March 2024 print no space before the ">".
_EXCISE_HIGH_RE = re.compile(r"Consommation ?> 12\.000 kWh\s+(\d+,\d+)")


def _excise(text: str) -> tuple[tuple[float | None, float], ...]:
    low = _EXCISE_LOW_RE.search(text)
    high = _EXCISE_HIGH_RE.search(text)
    if low is None or high is None:
        raise ExtractorError("Engie: federal excise rows not found")
    return excise_bands(to_float(low.group(1)) / 100.0, to_float(high.group(1)) / 100.0)


_CONTRIBUTION_RE = re.compile(r"Cotisation sur l['’]énergie\s+(\d+,\d+)")


def _energy_contribution(text: str, card_month: date) -> float:
    """The energy contribution as printed, up to the July 2026 cards."""
    match = _CONTRIBUTION_RE.search(text)
    return printed_contribution(
        None if match is None else match.group(1), card_month, supplier="Engie"
    )


_CONNECTION_FEE_RE = re.compile(r"Redevance raccordement\(\d+\)\s+(\d+,\d+)")


def _connection_fee(text: str) -> float:
    """The Walloon connection fee as printed. The law's fee is billed
    whatever a card prints, so a card without the row reads as zero rather
    than being refused."""
    match = _CONNECTION_FEE_RE.search(text)
    return 0.0 if match is None else to_float(match.group(1)) / 100.0


_OSP_ROW_RE = re.compile(r"^[>\d][^\n]*?m3/heure(?:\(\d+\))?\s+(\d+,\d+)\s*$", re.MULTILINE)


def _osp(text: str) -> dict[str, float]:
    start = text.find("Obligations de Service Public")
    if start < 0:
        raise ExtractorError("Engie: Brussels levy table not found")
    amounts = [to_float(value) for value in _OSP_ROW_RE.findall(text[start:])]
    return osp_table(amounts, supplier="Engie")


# ---- index values ------------------------------------------------------------

_MONTH_LABEL_RE = re.compile(r"^([A-Za-zÀ-ÿ]+)\s+(\d{4})$")
# The page's columns, left to right after the month, and the index each one is.
_INDEX_COLUMNS = ("TTF103", "TTF101", "ZTP101", "ZIGDAM", "ZTPDAM")
# Each table, and each month of the mobile layout, is headed by a sentence
# ending in its unit: "... ZIG DAM et ZTP DAM en €/MWh.". Since 13 November
# 2026 the page carries the table twice, in €/MWh and then in c€/kWh, a
# tenth of every figure, so only the rows under a heading in €/MWh are read.
_TABLE_UNIT_RE = re.compile(r"ZTP DAM en ([^\s.<]+)")
_TABLE_UNIT = "€/MWh"


def _sections_in_mwh(page: str) -> list[str]:
    """The parts of ``page`` that follow a heading in €/MWh, each up to the
    next heading."""
    heads = list(_TABLE_UNIT_RE.finditer(page))
    if not heads:
        return []
    ends = [head.start() for head in heads[1:]] + [len(page)]
    return [
        page[head.end() : end]
        for head, end in zip(heads, ends, strict=True)
        if head.group(1) == _TABLE_UNIT
    ]


def parse_index_page(page: str) -> IndexTable:
    """Engie's gas indexation table, month by month, in EUR/MWh.

    One row per month or quarter, newest first; quarter rows ("2eme trimestre
    de 2016") are older than any product this reads and are skipped, as are
    empty cells and dashes. A page whose tables are all in another unit is
    refused.
    """
    table: IndexTable = {name: {} for name in _INDEX_COLUMNS}
    for section in _sections_in_mwh(page):
        for cells in html_rows(section):
            if len(cells) != len(_INDEX_COLUMNS) + 1:
                continue
            match = _MONTH_LABEL_RE.match(cells[0])
            month = MONTH_NAMES.get(fold_accents(match.group(1))) if match else None
            if match is None or month is None:
                continue
            key = f"{match.group(2)}-{month:02d}"
            for name, value in zip(_INDEX_COLUMNS, cells[1:], strict=True):
                if re.fullmatch(r"\d+(?:,\d+)?", value):
                    table[name][key] = to_float(value)
    if not table["ZTP101"] or not table["ZTPDAM"]:
        raise ExtractorError(f"Engie: indexation table in {_TABLE_UNIT} not found")
    return table


async def fetch_index(session: aiohttp.ClientSession) -> IndexTable:
    """Engie's published gas index values."""
    return parse_index_page(await fetch_text(session, _INDEX_URL, limit=MAX_INDEX_PAGE_BYTES))


EXTRACTOR = SupplierExtractor(
    id="engie",
    label="Engie",
    contracts=tuple(
        Contract(
            id=c.contract_id,
            label=c.label,
            kind=c.kind,
            regions=frozenset(_CODE_TO_REGION[code] for code in c.months_per_region),
        )
        for c in _CONTRACTS
    ),
    fetch=fetch,
    fetch_for_month=fetch_for_month,
    fetch_index=fetch_index,
    sweep_cost_s=0.3,
)
