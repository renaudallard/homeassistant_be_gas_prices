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

"""Dots Energy gas card extractor.

Dots Energy sells one residential gas product, Connect - Digital, in
Flanders. Since its site was rebuilt in November 2026 the current card is
served at one address,
https://www.dotsenergy.be/api/tariefkaarten/dots-connect-gas-digital, which
the product page /nl/tariefkaarten/dots-connect-gas-digital embeds. Before,
the product page linked each month's card as an Odoo attachment with an id
of its own. No archive of past cards was found. The "Dots Internal" card is
reserved for Dots's own staff and needs Dots's approval, so it is not a
product a household can choose and is not read.

The formula line reads "Gas 1,05 * M ZTP rek. gem. EGSI EEX + 0,9" (c
EUR/kWh, index included), the monthly arithmetic mean of EEX's ZTP spot
index (EGSI), under a price column headed "M-1 *". It is excluding VAT and
the price beside it including: at the regulators' twelve-month ZTP estimate
the grossed formula gives the prices of September to December 2026 (7,873,
8,651, 10,881 and 9,71) to 0,01 c€/kWh. So that price is a forecast, no
month's. Yet the card defines its index two other ways: the footnote to that
star defines the M-1 price as the mean of the "EEX Gas Futures Month Base
ZTP" settlement prices in the month before delivery, a month-ahead price,
and the next paragraph defines "ZTP rekendig gemiddelde" as the mean of
day-ahead ZTP prices weighted by metered consumption, while the same
footnote says the prices are "exclusief volumeweging". Dots publishes no
index values either. The formula is priced at the index it names, as Mega
publishes it (``mega.lent_index``), and every month priced on it is
provisional: the card calls its prices "indicatieve", and the bill follows
the formula.

Some cells of the September 2026 distribution table are wrong: Limburg's
mid tier prints its small tier's 2,240 c EUR/kWh where Engie and Sparki
print 0,983 (the regulator's 0,98293), and the T3 proportional terms of
Halle-Vilvoorde, Kempen and Midden-Vlaanderen repeat their T2 value
(0,980, 0,882, 0,910 against 0,621, 0,552, 0,577 elsewhere). Each repeats
the tier before it, which is not degressive, so ``dso_overlay`` drops the
tier with those above it.
"""

from __future__ import annotations

import re
from datetime import date

import aiohttp

from ..const import REGION_FLANDERS
from . import mega
from ._messages import shown_text
from ._minimum_fee import minimum_fee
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
    excise_bands,
    printed_contribution,
    read_dsos,
    require_region,
)
from ._parse import require_contract, stated_unit, to_float
from ._pdf import MONTH_NAMES, NL_MONTHS, fetch_pdf_text, printed_vat_rate
from ._rates import Contract, IndexedRates
from ._validity import end_of_month
from .base import (
    ExtractorError,
    IndexTable,
    SupplierExtractor,
    SupplierSnapshot,
    TaxOverlay,
)

_HOST = "https://www.dotsenergy.be"
_CARD_URL = f"{_HOST}/api/tariefkaarten/dots-connect-gas-digital"

_CONTRACT_ID = "dots_connect_digital"
_CONTRACTS = {_CONTRACT_ID: "Dots Connect - Digital"}


async def fetch(session: aiohttp.ClientSession, contract_id: str, region: str) -> SupplierSnapshot:
    """The card served today."""
    _check(contract_id, region)
    return await _read(session, contract_id, region, _CARD_URL)


async def _read(
    session: aiohttp.ClientSession, contract_id: str, region: str, url: str
) -> SupplierSnapshot:
    return parse_snapshot(contract_id, region, await fetch_pdf_text(session, url), url)


def _check(contract_id: str, region: str) -> None:
    require_contract(_CONTRACTS, contract_id, "Dots Energy")
    if region != REGION_FLANDERS:
        raise ExtractorError(f"Dots Energy {contract_id}: not sold in region {region!r}")


_MONTHS = "|".join(NL_MONTHS)
_CARD_MONTH_RE = re.compile(rf"Tariefkaart\s+({_MONTHS})\s+(20\d{{2}})\b", re.IGNORECASE)
_PRODUCT_TEXT = "Dots: Gas Connect - Digital"
_REGION_TEXT = "residentiële klanten in het Vlaamse Gewest"
_VAT_RE = r"inclusief\s+(\d+)\s*%\s*BTW"
# "Gas 1,05 * M ZTP rek. gem. EGSI EEX + 0,9 7,873": the formula up to its
# adder, then the price. Anchored on the adder, so a price wrapped onto the
# next line refuses the card rather than reading the 0,9 as the price. The
# first "ZTP" is taken for good, which reads the same: the "+" can only be
# the line's last, and a later "ZTP" only leaves less room before it. Trying
# every pair of the two made a 64 kB line put on a real card hold the event
# loop for 14 s.
_PRICE_RE = re.compile(
    r"^Gas[ \t]+(\S(?>.*?ZTP).*\+[ \t]*\d+(?:,\d+)?)[ \t]+(\d+,\d+)[ \t]*$", re.MULTILINE
)
# The price's unit is the heading of its block, "Energiekost (in c€/kWh)",
# two lines above the formula's and starting 121 characters ahead of the
# price on the cards of September to November 2026. It is the only
# statement of it: a price restated in €/kWh would read a hundredth of
# itself. Only "c€/kWh" is taken, and the reach leaves room for a few more
# lines in between.
_PRICE_UNIT_RE = re.compile(r"Energiekost\s*\(in\s+([^()\n]*)\)")
_PRICE_UNIT = "c€/kWh"
_PRICE_UNIT_REACH = 300
# The formula's figures. The index is in c€/kWh in it, as the price is.
_FIGURES_RE = re.compile(r"(\d+(?:,\d+)?)\s*\*\s*M ZTP rek\. gem\. EGSI EEX\s*\+\s*(\d+(?:,\d+)?)")
_INDEX = "M ZTP EGSI"
_FEE_RE = re.compile(r"€\s*(\d+(?:,\d+)?)\s*/maand/EAN")
# pypdf breaks some tax figures around their comma ("0, 10577", "1 ,093").
_FIGURE = r"\s+(\d+ ?, ?\d+)"
_CONTRIBUTION_RE = re.compile(r"Energiebijdrage" + _FIGURE)
_EXCISE_LOW_RE = re.compile(r"Verbruik tussen 0 & 12\.000 kWh" + _FIGURE)
_EXCISE_HIGH_RE = re.compile(r"Verbruik > 12\.000 kWh" + _FIGURE)

# Per tier the fixed term then the proportional one, then data management and
# transport.
_COLUMNS = (T1_FIXED, T1_PROP, T2_FIXED, T2_PROP, T3_FIXED, T3_PROP, METERING, TRANSPORT)


def _card_month(text: str) -> date:
    match = _CARD_MONTH_RE.search(text)
    if match is None:
        raise ExtractorError("Dots Energy: card month not found")
    # Unicode case folding also matches "ſ" for "s", which no month name
    # then reads: a card month not found.
    month = MONTH_NAMES.get(match.group(1).lower())
    if month is None:
        raise ExtractorError("Dots Energy: card month not found")
    return date(int(match.group(2)), month, 1)


def _energy(text: str, vat: float) -> IndexedRates:
    """The formula, its price at the forecast and the monthly fee: "Gas 1,05 *
    M ZTP rek. gem. EGSI EEX + 0,9 7,873" and "€5,3/maand/EAN"."""
    price = _PRICE_RE.search(text)
    fee = _FEE_RE.search(text)
    if price is None or fee is None:
        raise ExtractorError("Dots Energy: price or fee not found")
    unit = stated_unit(text, _PRICE_UNIT_RE, price.span(2), before=_PRICE_UNIT_REACH)
    if unit != _PRICE_UNIT:
        raise ExtractorError(f"Dots Energy: price unit {unit!r}, expected {_PRICE_UNIT!r}")
    figures = _FIGURES_RE.fullmatch(price.group(1))
    if figures is None:
        raise ExtractorError(f"Dots Energy: formula {shown_text(price.group(1))!r} not understood")
    return IndexedRates(
        # c EUR/kWh on an index in c EUR/kWh, for one in EUR/MWh here.
        factor=to_float(figures.group(1)) / 1000.0 * vat,
        base=to_float(figures.group(2)) / 100.0 * vat,
        index=_INDEX,
        price=to_float(price.group(2)) / 100.0,
        yearly_fixed_fee=to_float(fee.group(1)) * 12.0,
        formula=price.group(1),
        settled=False,
    )


def _taxes(text: str, vat_rate: float, card_month: date) -> TaxOverlay:
    contribution = _CONTRIBUTION_RE.search(text)
    low = _EXCISE_LOW_RE.search(text)
    high = _EXCISE_HIGH_RE.search(text)
    if low is None or high is None:
        raise ExtractorError("Dots Energy: excise rows not found")
    return TaxOverlay(
        excise_bands=excise_bands(to_float(low.group(1)) / 100.0, to_float(high.group(1)) / 100.0),
        energy_contribution=printed_contribution(
            None if contribution is None else contribution.group(1),
            card_month,
            supplier="Dots Energy",
        ),
        card_vat_rate=vat_rate,
    )


def parse_snapshot(contract_id: str, region: str, text: str, source_url: str) -> SupplierSnapshot:
    """Parse the card's text as pypdf extracts it."""
    _check(contract_id, region)
    if _PRODUCT_TEXT not in text or _REGION_TEXT not in text:
        raise ExtractorError("Dots Energy: card is not the Flemish Connect - Digital card")
    vat_rate = printed_vat_rate(text, _VAT_RE)
    if vat_rate is None:
        raise ExtractorError("Dots Energy: VAT statement not found")
    dsos = read_dsos(text, FLUVIUS_LABELS, _COLUMNS, supplier="Dots Energy")
    require_region(dsos, region, "Dots Energy")
    card_month = _card_month(text)
    return SupplierSnapshot(
        supplier="dots",
        contract=contract_id,
        energy=_energy(text, 1.0 + vat_rate),
        dsos=dsos,
        taxes=_taxes(text, vat_rate, card_month),
        source_url=source_url,
        publication_label=f"{card_month:%Y-%m}",
        valid_until=end_of_month(card_month.year, card_month.month),
        minimum_fee=minimum_fee(text),
    )


async def fetch_index(session: aiohttp.ClientSession) -> IndexTable:
    """Mega's EGSI ZTP means, Dots publishing none."""
    return await mega.lent_index(session, mega.ZTP_EGSI, _INDEX)


EXTRACTOR = SupplierExtractor(
    id="dots",
    label="Dots Energy",
    contracts=(
        Contract(
            id=_CONTRACT_ID,
            label=_CONTRACTS[_CONTRACT_ID],
            kind="indexed",
            regions=frozenset({REGION_FLANDERS}),
        ),
    ),
    fetch=fetch,
    fetch_index=fetch_index,
    sweep_cost_s=0.5,
)
