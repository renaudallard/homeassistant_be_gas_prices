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

"""The price, platform fee and formula a Bolt gas card prints."""

from __future__ import annotations

import re
from datetime import date

from ..const import VAT_RATE_REDUCED
from ._parse import SIGN_CHARS, formula_gives, parse_sign, stated_unit, to_float
from ._rates import FixedRates, IndexedRates
from .base import ExtractorError

# The index the variable cards name, and the name fetch_index files it under.
INDEX = "TTF"

_PRICE_RE = re.compile(r"Prix mensuel\s+(\d+,\d+)")
FEE_RE = re.compile(r"€\s*(\d+(?:,\d+)?)\s*/\s*mois")


def _price_and_fee(text: str) -> tuple[float, float]:
    """The printed price in EUR/kWh and the platform fee per year."""
    price = _PRICE_RE.search(text)
    fee = FEE_RE.search(text)
    if price is None or fee is None:
        raise ExtractorError("Bolt: price or platform fee not found")
    return to_float(price.group(1)) / 100.0, to_float(fee.group(1)) * 12.0


# The fixed card's price has no formula to be worked out again from, so its
# unit is read from the legend of the chart the price sits in, "Gaz
# provenant du marché de gros (c€/kWh)". A price restated in €/kWh would
# read a hundredth of itself. Every fixed card from April to November 2026
# prints the legend once, starting 36 characters behind the price, or 81
# ahead of it on Bolt Plenty Fixe since August 2026, and only "c€/kWh" is
# taken. The reach leaves room for a few lines more either side.
_PRICE_UNIT_RE = re.compile(r"Gaz\s+provenant\s+du\s+marché\s+de\s+gros\s*\(([^()\n]*)\)")
_PRICE_UNIT = "c€/kWh"
_PRICE_UNIT_REACH = 300


def _price_unit(text: str) -> str | None:
    """The unit the chart's legend states for the "Prix mensuel"."""
    figure = _PRICE_RE.search(text)
    if figure is None:
        return None
    reach = _PRICE_UNIT_REACH
    return stated_unit(text, _PRICE_UNIT_RE, figure.span(1), before=reach, after=reach)


def fixed_rates(text: str) -> FixedRates:
    price, fee = _price_and_fee(text)
    unit = _price_unit(text)
    if unit != _PRICE_UNIT:
        raise ExtractorError(f"Bolt: price unit {unit!r}, expected {_PRICE_UNIT!r}")
    return FixedRates(price=price, yearly_fixed_fee=fee)


# "Simple 65,38 €/MWh TTF *1,049 + 10,10" under "Type de compteur TTF Q3 2026
# Formule tarifaire (€/MWh, HTVA)": the TTF value the printed price is set at,
# then the formula. The "€/MWh" the pattern requires is the TTF value's, the
# unit of the index the factor multiplies, so a card restating that value
# in another unit is refused here already.
_FORMULA_RE = re.compile(
    r"^Simple\s+(\d+,\d+)\s*€/MWh\s+"
    r"(TTF\s*\*\s*(\d+,\d+)\s*([" + SIGN_CHARS + r"])\s*(\d+,\d+))\s*$",
    re.MULTILINE,
)
# The formula's own unit is the heading of its column, which is read
# rather than assumed: a formula restated in c€/kWh, as OCTA+'s were in
# November 2026, would still match, its base read a tenth of what it is.
# The heading starts 123 characters ahead of the factor, 124 on the June
# 2026 cards ("TTF * 1,09"), with a line of the paragraph beside the table
# in between. Every variable card from June to November 2026 prints it
# "(€/MWh, HTVA)", and only that spelling is taken. The reach leaves room
# for two more lines of that paragraph, and no other heading of the card
# reads "Formule tarifaire (".
_FORMULA_UNIT_RE = re.compile(r"Formule\s+tarifaire\s*\(([^()\n]*)\)")
_FORMULA_UNIT = "€/MWh, HTVA"
_FORMULA_UNIT_REACH = 300
# A formula restated under a heading left as it was still reads, so the
# formula also has to give back the "Prix mensuel" at the TTF value printed
# before it. On every variable card from June to November 2026 it does
# within 0,08%, the rounding of a price printed to the hundredth. The share
# a slip moves the price by shrinks as the TTF printed rises: a base alone
# a tenth of itself, as a formula restated in c€/kWh on a TTF in c€/kWh
# would read, is 11,5% off at the 65,38 of November 2026 and under 10% from
# 77 on, so the bound stays close to the rounding.
_FORMULA_TOLERANCE = 0.005
# The cards titled June 2026 are held to a wider one: the second June card
# of Bolt Variable and Bolt Variable Online prints 5,16, version 11's price
# at the same TTF, beside its own "TTF * 1,09 + 10,90", which gives 5,60,
# 8,6% more. Formula and price both read as printed there.
_JUNE_2026 = date(2026, 6, 1)
_JUNE_2026_TOLERANCE = 0.1


def indexed_rates(text: str, card_month: date) -> IndexedRates:
    formula = _FORMULA_RE.search(text)
    if formula is None:
        raise ExtractorError("Bolt: variable card formula not found")
    unit = stated_unit(text, _FORMULA_UNIT_RE, formula.span(3), before=_FORMULA_UNIT_REACH)
    if unit != _FORMULA_UNIT:
        raise ExtractorError(f"Bolt: formula unit {unit!r}, expected {_FORMULA_UNIT!r}")
    price, fee = _price_and_fee(text)
    return _held_to_price(
        price,
        fee,
        formula.group(2),
        factor=to_float(formula.group(3)),
        base=parse_sign(formula.group(4)) * to_float(formula.group(5)),
        value=to_float(formula.group(1)),
        tolerance=_JUNE_2026_TOLERANCE if card_month == _JUNE_2026 else _FORMULA_TOLERANCE,
    )


def _held_to_price(
    price: float,
    fee: float,
    formula: str,
    *,
    factor: float,
    base: float,
    value: float,
    tolerance: float = _FORMULA_TOLERANCE,
) -> IndexedRates:
    """The rates of a formula printed excluding VAT, ``base`` and the TTF
    ``value`` the ``price`` is set at in EUR/MWh, once it gives that price."""
    # The card states no VAT rate; the residential one the law sets is what
    # reproduces its printed price. EUR/MWh to EUR/kWh, grossed.
    vat = 1.0 + VAT_RATE_REDUCED
    rates = IndexedRates(
        factor=factor / 1000.0 * vat,
        base=base / 1000.0 * vat,
        index=INDEX,
        price=price,
        yearly_fixed_fee=fee,
        formula=formula,
        vat_grossed=("factor", "base"),
    )
    if not formula_gives(price, rates.factor, value, rates.base, tolerance=tolerance):
        raise ExtractorError(
            f"Bolt: {rates.formula} gives {rates.at(value) * 100:.2f} c€/kWh at TTF "
            f"{value} €/MWh, not the {price * 100:.2f} printed"
        )
    return rates


# ---- the cards of one region, from January 2027 ----------------------------

# "€ 5,99/ mois 10,04 c€/kWh" under "Frais de plateforme + Prix de
# consommation": each figure with its own unit.
_FEE_AND_PRICE_RE = re.compile(r"€\s*(\d+(?:,\d+)?)\s*/\s*mois\s+(\d+,\d+)\s*c€/kWh")
# "7,861 c€/kWh 1,054 × TTF + 1,190" under "TTF Formule tarifaire (HTVA)",
# where the earlier cards print "TTF *1,049 + 10,10" in €/MWh. The value and
# the base are in c€/kWh, a tenth of their figures in €/MWh. The heading gives
# the VAT basis alone; a base on another scale misses the printed price.
_REGION_FORMULA_RE = re.compile(
    r"^(\d+,\d+)\s*c€/kWh\s+"
    r"((\d+,\d+)\s*×\s*TTF\s*([" + SIGN_CHARS + r"])\s*(\d+,\d+))\s*$",
    re.MULTILINE,
)
_REGION_FORMULA_BASIS = "HTVA"


def region_card_rates(text: str, *, fixed: bool) -> FixedRates | IndexedRates:
    """The energy price of a card printed for one region."""
    printed = _FEE_AND_PRICE_RE.search(text)
    if printed is None:
        raise ExtractorError("Bolt: price or platform fee not found")
    fee = to_float(printed.group(1)) * 12.0
    price = to_float(printed.group(2)) / 100.0
    if fixed:
        return FixedRates(price=price, yearly_fixed_fee=fee)
    formula = _REGION_FORMULA_RE.search(text)
    if formula is None:
        raise ExtractorError("Bolt: variable card formula not found")
    basis = stated_unit(text, _FORMULA_UNIT_RE, formula.span(3), before=_FORMULA_UNIT_REACH)
    if basis != _REGION_FORMULA_BASIS:
        raise ExtractorError(f"Bolt: formula basis {basis!r}, expected {_REGION_FORMULA_BASIS!r}")
    return _held_to_price(
        price,
        fee,
        formula.group(2),
        factor=to_float(formula.group(3)),
        base=parse_sign(formula.group(4)) * to_float(formula.group(5)) * 10.0,
        value=to_float(formula.group(1)) * 10.0,
    )
