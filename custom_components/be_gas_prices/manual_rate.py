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

"""The figures a household typed from its own contract.

A signing card is read from the supplier's or the project's archive, and when
neither reaches the month, or the offer had figures of its own, the household
can type them. They are laid over the energy leg the card gives, each on its
own: a fixed contract's price, an indexed contract's factor and base, and the
yearly fee. The price, factor and base are typed excluding VAT the way
formulas are printed, and put on the card's VAT-inclusive basis here, at the
residential rate of the month billed (vat_rates.py); the fee is typed VAT
included, as the form asks.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace
from typing import Any, Final

from .const import (
    CONF_MANUAL_BASE,
    CONF_MANUAL_FACTOR,
    CONF_MANUAL_FEE,
    CONF_MANUAL_PRICE,
    MANUAL_FACTOR_MAX,
)
from .providers._rates import EnergyRates, FixedRates, IndexedRates

_LOGGER = logging.getLogger(__name__)

# What a kWh of a contract is priced on, by its kind. A variable one has no
# figure of its own: its price is the supplier's for each month.
KWH_FIGURES: Final[dict[str, tuple[str, ...]]] = {
    "fixed": (CONF_MANUAL_PRICE,),
    "indexed": (CONF_MANUAL_FACTOR, CONF_MANUAL_BASE),
}

# The factors past MANUAL_FACTOR_MAX said to be ignored, so that every month
# billed on one does not say it again.
_IGNORED: set[float] = set()


def typed_figure(data: Mapping[str, Any], key: str) -> float | None:
    """The figure typed under ``key``, or None where the card's stands."""
    value = data.get(key)
    figure = None if value is None or value == "" else float(value)
    if key != CONF_MANUAL_FACTOR or figure is None or figure <= MANUAL_FACTOR_MAX:
        return figure
    # Typed before the form capped it.
    if figure not in _IGNORED:
        _IGNORED.add(figure)
        _LOGGER.warning(
            "Typed index factor %s is past %s c EUR/kWh per EUR/MWh, the "
            "multiplier a formula prints: the card's factor is billed. Type the "
            "factor again in the contract's settings",
            figure,
            MANUAL_FACTOR_MAX,
        )
    return None


def manual_leg(leg: EnergyRates, data: dict[str, Any], vat_rate: float) -> EnergyRates:
    """``leg`` with the typed figures of ``data`` in place of the card's,
    grossed by ``vat_rate``, the residential rate of the month billed."""
    vat = 1.0 + vat_rate
    price = typed_figure(data, CONF_MANUAL_PRICE)
    fee = typed_figure(data, CONF_MANUAL_FEE)
    if isinstance(leg, FixedRates) and price is not None:
        leg = replace(leg, price=price / 100.0 * vat)
    elif isinstance(leg, IndexedRates):
        # Each figure on its own: a contract may differ from its card by its
        # base alone, and every field of the form is optional.
        factor = typed_figure(data, CONF_MANUAL_FACTOR)
        base = typed_figure(data, CONF_MANUAL_BASE)
        if factor is not None:
            leg = replace(leg, factor=factor / 100.0 * vat)
        if base is not None:
            leg = replace(leg, base=base / 100.0 * vat)
    if fee is not None:
        leg = replace(leg, yearly_fixed_fee=fee)
    return leg
