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

"""The network a card takes off its DSO's published tariff sheet.

A custom entry types its DSO's figures, or ticks the box that takes them off
the regulator's sheet of each delivery year instead: Fluvius's sheet for its
area in Flanders (fluvius.py), Brugel's in Brussels (brugel.py) or its
operator's grid as the CWaPE publishes it in Wallonia (cwape.py). The last
card of a contract its supplier withdrew does the same from the year after
its own, whose network terms it no longer prints, and so does a card that
may reprint the year before's table (Belvus's of January to April). For a
month whose own year's sheet is not held, what the card archive kept of that
month's sheet stands in (network_archive.py), then the latest earlier sheet
held, and the card's own figures while none of them is. A card of the
month's own year never takes an earlier year's sheet.
"""

from __future__ import annotations

import re
from datetime import date

import aiohttp

from . import brugel, cwape, fluvius, network_archive
from .const import BRUSSELS_DSO_KEYS, FLUVIUS_KEYS, REGION_DSO_KEYS, WALLONIA_DSO_KEYS
from .providers import get as get_extractor
from .providers._rates import Contract
from .providers.base import ExtractorError, SheetNetwork, SupplierSnapshot

_MONTH_RE = re.compile(r"(\d{4})-\d{2}")


def card_year(card: SupplierSnapshot) -> int | None:
    """The year ``card`` prints its figures for: that of the last day it
    prices, else of the month it names, None for one naming neither."""
    if card.valid_until is not None:
        return card.valid_until.year
    named = _MONTH_RE.match(card.publication_label)
    return None if named is None else int(named.group(1))


def _product(card: SupplierSnapshot) -> Contract | None:
    """The contract ``card`` prices, None for one no supplier lists."""
    try:
        contracts = get_extractor(card.supplier).contracts
    except ExtractorError:
        return None
    return next((c for c in contracts if c.id == card.contract), None)


def _withdrawn(card: SupplierSnapshot) -> bool:
    """Whether the supplier of ``card`` withdrew its contract in the region
    of the DSOs the card prints, a card being one region's."""
    product = _product(card)
    regions = [region for region, dsos in REGION_DSO_KEYS.items() if dsos & card.dsos.keys()]
    return product is not None and (
        product.withdrawn is not None
        or any(product.withdrawn_in(region) is not None for region in regions)
    )


def takes_network_sheet(card: SupplierSnapshot, year: int) -> bool:
    """Whether ``card`` bills the network of a month of ``year`` off its
    DSO's sheet: a custom card ticked for it or a card that may reprint the
    year before's table, in every year, or the last card of a contract its
    supplier withdrew, in a year after the card's own, since the distribution
    and metering terms it prints are that year's."""
    if card.network_from_sheet:
        return True
    printed = card_year(card)
    return printed is not None and year > printed and _withdrawn(card)


def reads_network_sheet(card: SupplierSnapshot, year: int) -> bool:
    """Whether an entry on ``card``'s contract needs its DSO's sheet of
    ``year``: ``card`` takes its network off it (:func:`takes_network_sheet`),
    or the card of another month of the contract may."""
    product = _product(card)
    return takes_network_sheet(card, year) or (
        product is not None and product.earlier_network_cards
    )


async def ensure_network_sheet(
    session: aiohttp.ClientSession, card: SupplierSnapshot, dso: str, year: int
) -> None:
    """Read ``dso``'s sheet of ``year`` where ``card``'s contract needs it
    (:func:`reads_network_sheet`), before the card is resolved, which reads
    it synchronously. Never raises, as each reader promises."""
    if not reads_network_sheet(card, year):
        return
    if dso in FLUVIUS_KEYS:
        await fluvius.ensure_area_network(session, year, dso)
    elif dso in BRUSSELS_DSO_KEYS:
        await brugel.ensure_network(session, year)
    elif dso in WALLONIA_DSO_KEYS:
        await cwape.ensure_network(session, year, dso)


def _sheet(delivery: date, dso: str, *, stand_in: bool) -> SheetNetwork | None:
    """``dso``'s network off the sheet held for the year of ``delivery``,
    or with ``stand_in`` off the latest earlier one held."""
    if dso in FLUVIUS_KEYS:
        return fluvius.cached_area_network(delivery.year, dso, stand_in=stand_in)
    if dso in BRUSSELS_DSO_KEYS:
        return brugel.cached_network(delivery.year, stand_in=stand_in)
    if dso in WALLONIA_DSO_KEYS:
        return cwape.cached_network(delivery, dso, stand_in=stand_in)
    return None


def held_network(delivery: date, dso: str, *, stand_in: bool = True) -> SheetNetwork | None:
    """``dso``'s network for the month of ``delivery``: off its own year's
    sheet where that is held, else what the card archive kept of that
    month's sheet (network_archive.py), else, with ``stand_in``, off the
    latest earlier sheet held until the year's is read, or ``None`` while
    none of them is. An earlier year's sheet comes last: the year's own read
    may have failed here while the archive's run read it."""
    return next(
        (
            held
            for held in (
                _sheet(delivery, dso, stand_in=False),
                network_archive.network_for(delivery, dso),
                _sheet(delivery, dso, stand_in=True) if stand_in else None,
            )
            if held is not None
        ),
        None,
    )
