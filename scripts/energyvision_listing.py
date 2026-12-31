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

"""The card EnergyVision's own listing shows, held against the one the
integration reads, for the live check.

Since its script of 25 November 2026 the listing at
https://www.energyvision.be/nl-be/tariefkaart finds a month's card through
a document index (providers/_energyvision_index.py), and shows the highest
version up from the first, one with a day only from that day in the
running month. Where the index holds no first version it finds that one by
name, as the integration does, with the index's later versions over it.

The integration reads the later versions off the same index for the
products the listing shows, today's as the listing shows them and a day
gone by's through the uploads made by it; a product it does not show
(GGSG) is read by name, and so is passed here as found by name.
Where no walk of the index has run to its end for a day it asks for today's
by name, and for a day gone by a failure that may pass raises, the day
asked again. The card the listing shows is read for every EnergyVision card
of the run, and a check fails where its figures differ from those read.

The later versions the check compares come off the index the integration
read them from, so they test the card read and the figures, not the
reading of the index; the first version is still held against the one
found by name.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date
from typing import Any, Literal, Protocol
from urllib.parse import unquote

import aiohttp
from yarl import URL

from custom_components.be_gas_prices.const import REGION_BRUSSELS
from custom_components.be_gas_prices.providers import energyvision
from custom_components.be_gas_prices.providers._energyvision_index import (
    SITE,
    Indexed,
    Key,
    build_index,
    covers,
    index_files,
    indexed_as,
    listed,
)
from custom_components.be_gas_prices.providers._pdf import is_transient_fetch_error
from custom_components.be_gas_prices.providers.base import SupplierSnapshot

Status = Literal["ok", "fail", "transient"]


class ReadCard(Protocol):
    """A card the live check's run read, as it holds one."""

    contract: str
    region: str
    snapshot: SupplierSnapshot

    @property
    def extractor(self) -> Any: ...


def shown(
    index: Mapping[Key, Indexed],
    code: str,
    lang: str,
    month: str,
    today: date,
) -> Indexed | None:
    """The document the listing shows for ``month`` ("2026-11"), or None
    where it finds the card by name, as the integration finds the first
    version: the highest version up from the first, else from the second
    (``listed``)."""
    first = date.fromisoformat(f"{month}-01")
    found = listed(index, code, lang, first, today, 1) or listed(index, code, lang, first, today, 2)
    return found[-1] if found else None


def _figures(snapshot: SupplierSnapshot) -> str:
    price = getattr(snapshot.energy, "price", None)
    return "no price" if price is None else f"{price * 100:.2f} c€/kWh"


async def against_listing(
    session: aiohttp.ClientSession, cards: Iterable[ReadCard], today: date
) -> list[tuple[str, Status, str]]:
    """Each EnergyVision card of the run against the one the listing shows
    for its month, as (label, status, detail): ok where the listing finds
    it by name or shows the same file or figures, fail where the figures
    differ, transient where the index or the card could not be read."""
    read = [
        card
        for card in cards
        if card.extractor.id == energyvision.EXTRACTOR.id and card.region != REGION_BRUSSELS
    ]
    if not read:
        return []
    label = "energyvision: the card the listing shows"
    try:
        index = build_index(await index_files(session))
    except Exception as err:  # the rest of the live check must not stop on it
        status: Status = "transient" if is_transient_fetch_error(str(err)) else "fail"
        return [(label, status, f"{type(err).__name__}: {err}")]
    checks: list[tuple[str, Status, str]] = []
    for card in read:
        own = energyvision._CONTRACTS_BY_ID[card.contract]
        month = card.snapshot.publication_label
        names = energyvision.cards_for(own.cards[card.region], date.fromisoformat(f"{month}-01"))
        held = [key for key in (indexed_as(own.code, n.token) for n in names) if covers(*key)]
        where = f"energyvision/{card.contract}/{card.region}: the card the listing shows"
        if not held:
            checks.append((where, "ok", f"{month}: not a product the listing shows, found by name"))
            continue
        shows = next((s for key in held if (s := shown(index, *key, month, today))), None)
        ours = unquote(URL(card.snapshot.source_url).path)
        if shows is None:
            checks.append((where, "ok", f"{month}: found by name, as read"))
            continue
        if shows.path == ours:
            checks.append((where, "ok", f"{month}: {shows.path.rsplit('/', 1)[1]}"))
            continue
        try:
            theirs = await energyvision._read(
                session, card.contract, card.region, SITE + shows.path
            )
        except Exception as err:  # one card must not stop the others
            failed: Status = "transient" if is_transient_fetch_error(str(err)) else "fail"
            checks.append((where, failed, f"{month}: {shows.path} not read: {err}"))
            continue
        same = (
            theirs.energy == card.snapshot.energy
            and theirs.publication_label == card.snapshot.publication_label
        )
        detail = (
            f"{month}: the listing shows {shows.path.rsplit('/', 1)[1]} at {_figures(theirs)}, "
            f"the integration reads {ours.rsplit('/', 1)[1]} at {_figures(card.snapshot)}"
        )
        checks.append((where, "ok" if same else "fail", detail))
    return checks
