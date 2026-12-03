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

Since its script of 25 November 2026 (``tariefkaarten-new.min.js``, v2.29)
https://www.energyvision.be/nl-be/tariefkaart finds a month's card through
a document index: the document ids and files of a snapshot built into the
script, and the ids after it, each ``/nl-be/document/<id>`` redirecting to
its file, asked until twelve in a row answer nothing. A card's file is
``EV-<MMYY>-<code>-<nl|fr>[-<N>[_<DD><MM>]][_<k>].pdf``: ``N`` a later
version of the card, from 2, with the day of the month it applies from,
and ``_k`` Drupal's re-upload suffix. Per month, product and version the
index keeps the newest document, one with a day over one without, and the
listing shows the highest version up from the first, one with a day only
from that day in the running month. Where the index holds no first version
it finds that one by name, as the integration does, with the index's later
versions over it.

The integration asks for the versions by name (providers/energyvision.py),
which misses one uploaded only under a name with a day: November 2026's
second Flemish one-year fixed card is ``-2_1011_1.pdf``, and its base names
answer 404. The card the listing shows is read for every EnergyVision card
of the run, and a check fails where its figures differ from those read.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal, Protocol
from urllib.parse import unquote

import aiohttp
from yarl import URL

from custom_components.be_gas_prices.const import REGION_BRUSSELS
from custom_components.be_gas_prices.providers import energyvision
from custom_components.be_gas_prices.providers._pdf import (
    checked_request,
    error_text,
    fetch_text,
    is_transient_fetch_error,
)
from custom_components.be_gas_prices.providers.base import ExtractorError, SupplierSnapshot

SITE = "https://www.energyvision.be"
LISTING_URL = f"{SITE}/nl-be/tariefkaart"
_SCRIPT_RE = re.compile(r'src="([^"]*/tariefkaarten[^"/]*\.js[^"]*)"')
_SNAPSHOT_RE = re.compile(r"docSnapshot:\{max:(\d+),files:\{(.*?)\}\}", re.S)
_SNAPSHOT_FILE_RE = re.compile(r'(\d+):"([^"]+)"')
_SETTING_RE = '{name}:"?([^",}}]+)"?[,}}]'
# The script's own pattern for a card's file.
NAME_RE = re.compile(
    r"/EV-(\d{2})(\d{2})-(.+)-(nl|fr)(?:-(\d+)(?:_(\d{2})(\d{2}))?)?(?:_(\d{1,2}))?\.pdf$"
)
_MAX_VERSION = 9
# The script asks eight ids at a time and stops after twelve misses in a
# row, or three thousand ids past its snapshot.
_BATCH = 8
_MAX_WALK = 3000
_TIMEOUT = 30

Status = Literal["ok", "fail", "transient"]


@dataclass(frozen=True)
class Indexed:
    """The document the index keeps for a month, product and version."""

    path: str
    day: int | None
    doc: int


class ReadCard(Protocol):
    """A card the live check's run read, as it holds one."""

    contract: str
    region: str
    snapshot: SupplierSnapshot

    @property
    def extractor(self) -> Any: ...


def _setting(script: str, name: str, default: str) -> str:
    found = re.search(_SETTING_RE.format(name=name), script)
    return default if found is None else found.group(1)


def build_index(files: Mapping[int, str]) -> dict[tuple[str, str, str, int], Indexed]:
    """The index the script builds of ``files``, a path by document id: per
    month, product code, language and version, the newest document, one
    whose name carries a day over one without. A day of another month than
    the card's is not one of its versions."""
    index: dict[tuple[str, str, str, int], Indexed] = {}
    for doc, path in files.items():
        name = NAME_RE.search(path)
        if name is None:
            continue
        month, year, code, lang, version, day, day_month, _upload = name.groups()
        if day is not None and int(day_month) != int(month):
            continue
        key = (f"20{year}-{month}", code, lang, int(version) if version else 1)
        held = index.get(key)
        dated = day is not None
        if (
            held is None
            or (dated and held.day is None)
            or (dated == (held.day is not None) and doc > held.doc)
        ):
            index[key] = Indexed(path, int(day) if dated else None, doc)
    return index


def shown(
    index: Mapping[tuple[str, str, str, int], Indexed],
    code: str,
    lang: str,
    month: str,
    today: date,
) -> Indexed | None:
    """The document the listing shows for ``month``, or None where it finds
    the card by name, as the integration does: the highest version up from
    the first, else from the second, each a version with a day only from
    that day in the running month."""
    running = f"{today:%Y-%m}"

    def versions(first: int) -> list[Indexed]:
        found: list[Indexed] = []
        for version in range(first, _MAX_VERSION + 1):
            held = index.get((month, code, lang, version))
            if (
                held is None
                or month > running
                or (month == running and held.day is not None and held.day > today.day)
            ):
                break
            found.append(held)
        return found

    found = versions(1) or versions(2)
    return found[-1] if found else None


async def _document(session: aiohttp.ClientSession, url: str) -> str | None:
    """The path ``url`` redirects to, or None where nothing is filed there."""
    try:
        async with checked_request(session, url, timeout=_TIMEOUT, head=True) as resp:
            if resp.status in (404, 410):
                return None
            if resp.status >= 400:
                raise ExtractorError(f"HTTP {resp.status} fetching {url}")
            return unquote(resp.url.path)
    except (aiohttp.ClientError, TimeoutError) as err:
        raise ExtractorError(f"network error fetching {url}: {error_text(err)}") from err


async def read_files(session: aiohttp.ClientSession) -> dict[int, str]:
    """Every card file the listing's index holds, by document id: the
    snapshot in its script, and the documents after it."""
    listing = await fetch_text(session, LISTING_URL, timeout=_TIMEOUT)
    linked = _SCRIPT_RE.search(listing)
    if linked is None:
        raise ExtractorError(f"EnergyVision: no listing script linked from {LISTING_URL}")
    script = await fetch_text(session, str(URL(LISTING_URL).join(URL(linked.group(1)))))
    snapshot = _SNAPSHOT_RE.search(script)
    if snapshot is None:
        raise ExtractorError("EnergyVision: the listing script holds no document snapshot")
    files_path = _setting(script, "filesPath", "/sites/default/files/")
    documents = SITE + _setting(script, "documentPath", "/nl-be/document/")
    gap_setting = _setting(script, "documentGap", "12")
    gap = int(gap_setting) if gap_setting.isdigit() else 12
    files = {
        int(doc): files_path + path for doc, path in _SNAPSHOT_FILE_RE.findall(snapshot.group(2))
    }
    last = int(snapshot.group(1))
    misses = 0
    doc = last + 1
    while misses < gap and doc - last <= _MAX_WALK:
        batch = range(doc, doc + _BATCH)
        doc += _BATCH
        paths = await asyncio.gather(*(_document(session, f"{documents}{n}") for n in batch))
        for n, path in zip(batch, paths, strict=True):
            if path is None:
                misses += 1
                continue
            misses = 0
            if NAME_RE.search(path):
                files[n] = path
    return files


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
        index = build_index(await read_files(session))
    except Exception as err:  # the rest of the live check must not stop on it
        status: Status = "transient" if is_transient_fetch_error(str(err)) else "fail"
        return [(label, status, f"{type(err).__name__}: {err}")]
    checks: list[tuple[str, Status, str]] = []
    for card in read:
        own = energyvision._CONTRACTS_BY_ID[card.contract]
        token = own.cards[card.region].token
        code, lang = (f"{own.code}-{token[:-3]}", token[-2:]) if "-" in token else (own.code, token)
        month = card.snapshot.publication_label
        where = f"energyvision/{card.contract}/{card.region}: the card the listing shows"
        listed = shown(index, code, lang, month, today)
        ours = unquote(URL(card.snapshot.source_url).path)
        if listed is None:
            checks.append((where, "ok", f"{month}: found by name, as read"))
            continue
        if listed.path == ours:
            checks.append((where, "ok", f"{month}: {listed.path.rsplit('/', 1)[1]}"))
            continue
        try:
            theirs = await energyvision._read(
                session, card.contract, card.region, SITE + listed.path
            )
        except Exception as err:  # one card must not stop the others
            failed: Status = "transient" if is_transient_fetch_error(str(err)) else "fail"
            checks.append((where, failed, f"{month}: {listed.path} not read: {err}"))
            continue
        same = (
            theirs.energy == card.snapshot.energy
            and theirs.publication_label == card.snapshot.publication_label
        )
        detail = (
            f"{month}: the listing shows {listed.path.rsplit('/', 1)[1]} at {_figures(theirs)}, "
            f"the integration reads {ours.rsplit('/', 1)[1]} at {_figures(card.snapshot)}"
        )
        checks.append((where, "ok" if same else "fail", detail))
    return checks
