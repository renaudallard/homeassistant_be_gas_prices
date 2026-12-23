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

"""EnergyVision gas tariff card extractor, Brusol in Brussels.

EnergyVision sells gas only alongside an electricity contract ("Fossiel gas
mogelijk: in combinatie"), in three products: GSG, "Goedkope stroom - Gas",
indexed monthly, GS1JVG, "Goedkope stroom 1 jaar vast - gas", fixed for a
year, and GGSG, "Goedkope groene stroom - Gas", GSG's card under another
title. Each has a Flemish card in Dutch and a Walloon one in French; GGSG
is supplied to existing customers and absent from the listing's script. The
cards are filed as

    /sites/default/files/inline-files/EV-<MMYY>-<CODE>-<nl|WAL-fr>[_N].pdf

``_N`` is Drupal's suffix for a re-upload. Since 30 October 2026 the
listing, https://www.energyvision.be/nl-be/tariefkaart, links no card: its
script (``/sites/default/files/ftp/tariefkaarten.min.js``) builds these
names for the month and shows the newest upload that answers, else last
month's card, and the current card is found the same way here. From its
version of 2 November 2026 the script asks Drupal's upload folders first,
the delivery month's and then the month before's, and ``inline-files``
last, taking the first that holds an upload; the cards are asked in the
same order from November 2026 (``_UPLOAD_FOLDERS_FROM``).

A card uploaded again within its month can carry another price: the
one-year fixed card of March 2026 went up on the 1st at 4,35 c EUR/kWh and
on the 2nd at 4,77, the one of November 2026 on the 4th at 9,95 and on the
10th, stamped "V10/11/2026", at 9,20. A past month's card is the newest
upload made by its last day, which is what the listing showed while the
month ran, and a contract signed on a given day is priced on the newest one
made by that day (``fetch_on_day``), each upload dated by its Last-Modified
read in Belgium. From its script of 16 November 2026 the listing also shows
a later version of a month's card, ``-2`` before the extension, over the
first: November's at 9,20 went up as ``-2``, and the first at 9,95 once more
under the plain name on the 16th. The highest version with an upload made
by the day is read. Its script of 25 November 2026 finds the versions
through a document index instead, and a version's name can carry the day
it is sold from ("-2_1011_1.pdf", whose base names answer 404). The later
versions of the products the listing shows are read off that index here
too (``_energyvision_index``): today's as the listing shows it, for a day
gone by the uploads made by it, one with a day only from that day, and the
first version by its name. GGSG, which the listing does not show, and
whose cards the index does not account for, is asked by name once the
listing's script is held.
Where no walk of the index has run to its end within a day the later
versions of today's card are asked by name as before, and a day gone by
raises on a failure that may pass, to be asked again.

In Brussels the company sells as Brusol, on brusol.be, and only GSG,
alongside its "Goedkope Stroom" electricity, which is "exclusief
voorbehouden aan eigenaars van Brusol-zonnepanelen". The Brussels card is
linked from the Goedkope Stroom signup page and filed under the month it was
uploaded: ``/sites/default/files/<YYYY-MM>/EV-<MMYY>-GSG-BXL-nl.pdf``.
EnergyVision withdraws from Brussels from 31 December 2026 and drops the
Brusol brand, still supplying its customers there: GSG is sold there until
then, and is to be withdrawn in Brussels alone from that day
(``Contract.withdrawn_regions``).

GSG bills "1,02 x ZTP-RLP-M + 4,5 EUR/MWh", excluding VAT: the card states
only that its prices include 6%, and EnergyVision's parameter document says
the formulas on its cards are "steeds weergegeven exclusief btw". ZTP-RLP-M
is the RLP-weighted ZTP EGSI day-ahead mean of the delivery month. The price
the card prints is not the formula at the last known value but the VNR's
yearly estimate of it: 7,20 in September 2026 is the formula at 62,209, the
estimate the parameter document gives beside August's realised 61,822.

The realised values are published in that parameter document,
``inline-files/EV-<MMYY>-Indexatieparameters-nl.pdf``, linked from
https://www.energyvision.be/nl-be/indexatieparameters: page 5, "Fossiel gas
ZTP-RLP-M (EUR/MWh)", one row per month with the VNR estimate beside it.

Past cards resolve under their plain name and its uploads, EnergyVision's
in inline-files, Brusol's in the upload folder of the delivery month or of
the month before. For a month before October 2026 the listing's script
names the card it shows, and where that is under another name its uploads
are read too (``_LISTED``): GSG's October 2025 and January 2026 cards, and
the Flemish one-year fixed card of March 2026. Where a month was uploaded
twice the two differ. The re-upload of the August 2026 Walloon GSG card
(``_0``), which the listing shows, has the new excise but no connection fee
row, while the plain name has both old federal levies and the fee; Brusol's
August card sits in both folders and the later upload has the new excise.
The later one is read, and the law corrects the federal levies and bills
the fee either way.

Card errors this reads as printed and does not correct:

  - The Walloon cards from September 2026, October included, print the
    connection fee as 0,07500 c EUR/kWh, ten times the regulated 0,0075
    that every other supplier prints and EnergyVision's own Walloon cards
    printed from November 2025 to August 2026: the Walloon order of 19 June
    2003 sets 0,00075 EUR/kWh for low-voltage electricity and 0,000075 for
    gas. The law's rate is billed for the months const.py knows it for
    (_resolve.py).
  - The Walloon GS1JVG cards from August 2026, October included, print a
    single "Accise speciale 4,876 c EUR/kWh" instead of the two gas bands:
    the residential electricity excise since 1 August 2026, not a gas rate.
    The August one also has no connection fee row, which reads as zero, the
    law's fee being billed whatever a card prints. The rate is not read: the
    card gives no gas excise, so its months are billed at the law's rate,
    and not at all while the law has never been read.
  - The Walloon distribution terms are cut to two decimals rather than
    rounded (ORES 4,28 where the CWaPE grid says 4,28944), and TECTEO RESA
    prints 5,25 / 3,14 / 2,86 on the February, May and June 2026 cards
    against 4,63 / 2,52 / 2,24 in the months between: the terms plus the
    supplement CWaPE sets for networks fed by trucked gas.
  - The Flemish GS1JVG card of April 2026 prints the excise the law set
    from August (1,09286 / 1,18296) and no energy contribution.
  - EnergyVision's cards before February 2026 print no transport term at
    all, so they give no DSO row and are read for their energy leg alone,
    which prices a contract signed on one; Brusol's January 2026 card prints
    it and is read whole. The Walloon GSG cards of December 2025 and February
    2026 also exist in Dutch (``WAL-nl``); the French February card is read.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, timedelta
from typing import Final
from urllib.parse import quote, urljoin

import aiohttp
from homeassistant.util import dt as dt_util
from yarl import URL

from ..const import (
    DSO_ORES,
    DSO_RESA,
    DSO_SIBELGA,
    REGION_BRUSSELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
)
from ._energyvision_index import BELGIUM as _BELGIUM
from ._energyvision_index import LISTING_URL as _LISTING_URL
from ._energyvision_index import MAX_VERSION, later_in_force
from ._energyvision_index import SITE as _SITE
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
    osp_table,
    read_dsos,
    require_region,
    signing_dsos,
)
from ._parse import QUOTE_RE, elements, fold_accents, require_contract, to_float
from ._pdf import (
    MONTH_NAMES,
    fetch_pdf_text_layout,
    fetch_text,
    head_freshness_key,
    head_or_raise,
    is_missing_card_error,
    is_not_filed_error,
    on_site,
    printed_vat_rate,
)
from ._rates import Contract, FixedRates, IndexedRates, TariffKind
from ._validity import card_or_none, day_card, end_of_month, made_by
from .base import (
    CardNotListedError,
    DsoOverlay,
    ExtractorError,
    IndexTable,
    SupplierExtractor,
    SupplierSnapshot,
    TaxOverlay,
    no_card_listed,
)

_INDEX_PAGE_URL = f"{_SITE}/nl-be/indexatieparameters"
_BRUSOL_SITE = "https://www.brusol.be"
_BRUSOL_PAGE_URL = (
    f"{_BRUSOL_SITE}/nl/elektriciteit-en-gas/schrijf-je-in-voor-goedkope-stroom-van-brusol"
)
_INDEX = "ZTP-RLP-M"


@dataclass(frozen=True)
class _Card:
    """Where one region's card of a product is published."""

    # The file name token after the product code.
    token: str
    site: str
    # The page that links the current card, or None where the card is found
    # by its name, as EnergyVision's own listing finds it.
    page: str | None = None
    # Brusol files a card under the month it uploaded it; EnergyVision keeps
    # every month in one folder, asked after the upload folders from
    # November 2026.
    upload_folders: bool = False


_FLANDERS_CARD = _Card("nl", _SITE)
_WALLONIA_CARD = _Card("WAL-fr", _SITE)
_BRUSSELS_CARD = _Card("BXL-nl", _BRUSOL_SITE, _BRUSOL_PAGE_URL, upload_folders=True)


@dataclass(frozen=True)
class _ContractDef:
    contract_id: str
    label: str
    kind: TariffKind
    code: str
    cards: Mapping[str, _Card]
    # Regions the product left while still sold in the others, with the
    # first day it was no longer sold there (``Contract.withdrawn_regions``).
    withdrawn_regions: tuple[tuple[str, date], ...] = ()
    # Regions the ranking leaves it out of (``Contract.unranked``).
    unranked: frozenset[str] = frozenset()


_CONTRACTS: tuple[_ContractDef, ...] = (
    _ContractDef(
        "energyvision_gas",
        "EnergyVision Goedkope stroom - Gas",
        "indexed",
        "GSG",
        {
            REGION_FLANDERS: _FLANDERS_CARD,
            REGION_WALLONIA: _WALLONIA_CARD,
            REGION_BRUSSELS: _BRUSSELS_CARD,
        },
    ),
    # Not in Brussels: Brusol's page links no GS1JVG card and the name it
    # would carry answers 404 in both upload folders.
    _ContractDef(
        "energyvision_gas_1_jaar_vast",
        "EnergyVision Goedkope stroom 1 jaar vast - Gas",
        "fixed",
        "GS1JVG",
        {REGION_FLANDERS: _FLANDERS_CARD, REGION_WALLONIA: _WALLONIA_CARD},
    ),
    # The gas twin of the electricity "Goedkope groene stroom", cards from
    # November 2025, supplied to existing customers and absent from the
    # listing's script. GSG's card under another title, with no welcome
    # credit amount.
    _ContractDef(
        "energyvision_gas_goedkope_groene_stroom",
        "EnergyVision Goedkope groene stroom - Gas",
        "indexed",
        "GGSG",
        {REGION_FLANDERS: _FLANDERS_CARD, REGION_WALLONIA: _WALLONIA_CARD},
        unranked=frozenset({REGION_FLANDERS, REGION_WALLONIA}),
    ),
)
_CONTRACTS_BY_ID = {c.contract_id: c for c in _CONTRACTS}


def _contract(contract_id: str, region: str) -> tuple[_ContractDef, _Card]:
    contract = require_contract(_CONTRACTS_BY_ID, contract_id, "EnergyVision")
    card = contract.cards.get(region)
    if card is None:
        raise ExtractorError(f"EnergyVision {contract_id}: not sold in region {region!r}")
    return contract, card


# A page is remote text. Each href is read to its closing quote and the file
# it names looked for inside it: one pattern running from an href through
# "[^"]*?" to a card's name and on to ".pdf" read the rest of the page again
# from every name, 15 s for 128 kB of names behind one href.
_HREF_RE = re.compile('href="')
_FILES_RE = re.compile(r"(?:https?://[^/]+)?/sites/default/files/")


def _linked_file(href: str, name: re.Pattern[str]) -> re.Match[str] | None:
    """Where ``name`` first reads in the file name of ``href``, a PDF under
    Drupal's files folder on whatever host, or None for any other link."""
    file = href.rpartition("/")[2]
    found = name.search(file) if _FILES_RE.match(href) else None
    if found is None or not file.endswith(".pdf") or found.end() > len(file) - len(".pdf"):
        return None
    return found


def _linked_card(html: str, contract: _ContractDef, token: str, page: str) -> tuple[str, date]:
    """The newest card of ``contract`` with ``token`` that ``html``, the
    page at ``page``, links, and the month its file name prices.

    Brusol's page links it by an absolute href, which has ended in a space
    ("EV-1026-GSG-BXL-nl.pdf "). A name whose month is no month is passed
    over, and so is a link off the page's own site.
    """
    name = re.compile(rf"EV-(\d{{2}})(\d{{2}})-{contract.code}-{re.escape(token)}")
    site = str(URL(page).origin())
    found: dict[date, str] = {}
    for _opened, href, _closed in elements(html, _HREF_RE, QUOTE_RE, attributes=False):
        href = href.rstrip()
        card = _linked_file(href, name)
        if card is None:
            continue
        month, year = card.groups()
        url = urljoin(page, href)
        if 1 <= int(month) <= 12 and on_site(url, site):
            found[date(2000 + int(year), int(month), 1)] = url
    if not found:
        others = re.search(r'"[^"\s]{1,300}/EV-\d{4}-', html)
        raise no_card_listed(
            f"EnergyVision: no {contract.code} {token} card linked from {page}", others
        )
    month = max(found)
    return found[month], month


# The last re-upload the listing's script asks for ("maxSuffix": 9).
_MAX_SUFFIX = 9


async def _uploads(
    session: aiohttp.ClientSession, url: str, *, plain_first: bool = False
) -> list[tuple[str, str | None]]:
    """Every upload of the card filed at ``url`` that answers, the first
    one first, each with its Last-Modified.

    Drupal stores a card uploaded again as ``<name>_0.pdf``, then ``_1``
    and so on, and keeps the earlier files. The listing's script takes the
    newest of the plain name, ``_0`` and ``_1`` that answers and, past
    ``_1``, each next one for as long as it answers; the same names are
    asked here in the same order. With ``plain_first`` none is asked once
    the plain name is missing, as the script asks a later version of a
    card. A failure other than a name that is not there raises, so a site
    that is down is not taken for a month without a card.
    """
    stem = url.removesuffix(".pdf")
    names = (url, *(f"{stem}_{n}.pdf" for n in range(_MAX_SUFFIX + 1)))
    found: list[tuple[str, str | None]] = []
    for asked, name in enumerate(names):
        try:
            modified = await head_or_raise(session, name)
        except ExtractorError as err:
            if not is_missing_card_error(str(err)):
                raise
            # From _1 on, the first name missing ends the walk.
            if asked >= 2 or (asked == 0 and plain_first):
                break
            continue
        found.append((name, modified))
    return found


async def _versions(
    session: aiohttp.ClientSession,
    contract: _ContractDef,
    card: _Card,
    month: date,
    last: int = MAX_VERSION,
    start: int = 1,
) -> list[list[list[tuple[str, str | None]]]]:
    """The uploads of each version of the card for ``month`` (a first of the
    month) from ``start``, by place of the first group of :func:`_places`
    that holds one, the lowest first, up to the last that has one or
    ``last``."""
    versions: list[list[list[tuple[str, str | None]]]] = []
    for version in range(start, last + 1):
        held: list[list[tuple[str, str | None]]] = []
        for group in _places(contract, card, month, version):
            places = [await _uploads(session, url, plain_first=version > 1) for url in group]
            if any(places):
                held = places
                break
        if version > 1 and not held:
            break
        versions.append(held)
    return versions


async def _first_uploads(
    session: aiohttp.ClientSession, contract: _ContractDef, card: _Card, month: date, version: int
) -> list[tuple[str, str | None]]:
    """The uploads of version ``version`` of the card for ``month`` in the
    first place of :func:`_places` that holds one, where the listing's
    script stops, or none."""
    for group in _places(contract, card, month, version):
        for url in group:
            found = await _uploads(session, url, plain_first=version > 1)
            if found:
                return found
    return []


async def _current_upload(
    session: aiohttp.ClientSession, contract: _ContractDef, card: _Card
) -> tuple[str, str | None]:
    """The card the listing shows today and its Last-Modified: the newest
    upload of the highest version of this month's card, else of last
    month's, which the listing goes on showing until this month's is up.
    A later version comes off the listing's document index, the highest
    whose file answers; where the index is not read, by its name as the
    first. Either is shown over a first version only, found by its name or
    held by the index, as the listing shows them; one the index alone holds
    is shown as the index gives it.

    The month is Home Assistant's, which the coordinator holds a card's
    validity to; the listing's script takes the one in Brussels. The day a
    version is sold from is Belgium's, as the script and a day gone by
    take it.
    """
    today = dt_util.now().date()
    first = today.replace(day=1)
    in_belgium = dt_util.now(await dt_util.async_get_time_zone(_BELGIUM) or UTC).date()
    for month in (first, (first - timedelta(days=1)).replace(day=1)):
        named = await _first_uploads(session, contract, card, month, 1)
        later = await later_in_force(
            session,
            contract.code,
            card.token,
            month,
            in_belgium,
            uploaded_by=False,
            first_up=bool(named),
        )
        # The highest whose file answers: one gone gives the one below.
        for url in later or ():
            try:
                return url, await head_or_raise(session, url)
            except ExtractorError as err:
                if not is_missing_card_error(str(err)):
                    raise
        if not named:
            continue
        shown = named[-1]
        for version in range(2, MAX_VERSION + 1 if later is None else 2):
            found = await _first_uploads(session, contract, card, month, version)
            if not found:
                break
            shown = found[-1]
        return shown
    # Every name asked for answered that it holds no file.
    raise CardNotListedError(
        f"EnergyVision: no {contract.code} {card.token} card for {first:%Y-%m} or the month before"
    )


async def fetch(session: aiohttp.ClientSession, contract_id: str, region: str) -> SupplierSnapshot:
    """The card the region's listing shows today."""
    contract, card = _contract(contract_id, region)
    if card.page is None:
        url, _ = await _current_upload(session, contract, card)
        return await _read(session, contract_id, region, url)
    html = await fetch_text(session, card.page)
    running = dt_util.now().date().replace(day=1)
    try:
        url, linked = _linked_card(html, contract, card.token, card.page)
    except ExtractorError:
        # On 2 December 2026 Brusol's Dutch page linked December's card in
        # English alone, the Dutch one filed in its 2026-11 folder. A page
        # linking no card of the token sends the fetch to where this month's
        # card or the month before's is filed.
        for month in (running, (running - timedelta(days=1)).replace(day=1)):
            found = await fetch_for_month(session, contract_id, region, month)
            if found is not None:
                return found
        raise
    # The page can lag the upload: on 3 November 2026 Brusol's still linked
    # October's card while November's had sat in its 2026-10 folder since 30
    # October. A card for a month before this one sends the fetch to where
    # this month's card would be filed, and back to the linked card when
    # nothing is there yet or the lookup fails.
    if linked < running:
        try:
            newer = await fetch_for_month(session, contract_id, region, running)
        except ExtractorError:
            newer = None
        if newer is not None:
            return newer
    return await _read(session, contract_id, region, url)


async def _read(
    session: aiohttp.ClientSession, contract_id: str, region: str, url: str
) -> SupplierSnapshot:
    text = await fetch_pdf_text_layout(session, url)
    return parse_snapshot(contract_id, region, text, source_url=url)


async def probe(session: aiohttp.ClientSession, contract_id: str, region: str) -> str | None:
    """The current card's URL and Last-Modified, which a new month and a
    card uploaded again both move. Brusol's page sends neither ETag nor
    Last-Modified, which leaves Brussels on the time-based refresh."""
    contract = _CONTRACTS_BY_ID.get(contract_id)
    card = None if contract is None else contract.cards.get(region)
    if contract is None or card is None:
        return None
    if card.page is not None:
        return await head_freshness_key(session, card.page, prefer=("ETag", "Last-Modified"))
    try:
        url, modified = await _current_upload(session, contract, card)
    except ExtractorError:
        return None
    return f"{url} {modified}"


# EnergyVision's listing has asked the upload folders before inline-files
# since its script of 2 November 2026, when the corrected Flemish 1.800 kWh
# electricity card sat in 2026-11 alone. The folders also hold drafts of
# earlier months, which were sold off inline-files, so those are asked in
# inline-files first, and in the folders only where inline-files has no
# card: GGSG's October 2026 card sits in 2026-09 alone.
_UPLOAD_FOLDERS_FROM = date(2026, 11, 1)
# From its script of 16 November 2026 the listing also asks for later
# versions of a month's card, "-2" up to "-9" before the extension and
# Drupal's suffix, in the upload folders alone, from 2 up to the first that
# is not there, and shows the highest: the one-year fixed cards of November
# 2026 went up again as "-2" on the 10th at 9,20 c EUR/kWh, and on the 16th
# the first version, at 9,95, once more under the plain name, which the
# listing went on showing below the second. Its script of 25 November finds
# them through a document index (``_energyvision_index``), and the names are
# asked only where that index is not read or does not account for the
# product (GGSG).
# The cards of the months before those the listing's script builds names
# for (from October 2026, from August for GS1JVG) are the ones it lists by
# name. Where that name is not the card's own, its uploads are asked as
# well: GSG's October 2025 and January 2026 cards answer under no other,
# and the Flemish one-year fixed card of March 2026 at 4,77 c EUR/kWh, put
# up on the 2nd, only under this one, the plain name holding the one of the
# 1st at 4,35. Its December 2025 entry for GSG names a GS1JVG card, and
# those of the Walloon GSG cards a WAL-nl copy that is gone or does not
# read, so they are left out.
_LISTED: Final[Mapping[tuple[str, str, date], str]] = {
    ("GSG", "nl", date(2025, 10, 1)): "EV-GSG-1025",
    ("GSG", "nl", date(2026, 1, 1)): "EV-0126-GSG-nl PDF",
    ("GS1JVG", "nl", date(2026, 3, 1)): "EV-0326-GS1JVG-nl (1)",
}


def _places(
    contract: _ContractDef, card: _Card, month: date, version: int = 1
) -> tuple[tuple[str, ...], ...]:
    """Where version ``version`` of the card for ``month`` (a first of the
    month) can sit, as groups of places in the order to ask them; the
    first group that holds an upload has the card.

    The delivery month's upload folder, then the month before's, then for
    EnergyVision ``inline-files``, which comes first, and as a group of its
    own with the name the listing gives (``_LISTED``), before
    ``_UPLOAD_FOLDERS_FROM``. A later version is asked in the upload
    folders alone, from ``_UPLOAD_FOLDERS_FROM`` on and never for Brusol.
    """
    files = f"{card.site}/sites/default/files"
    later = f"-{version}" if version > 1 else ""
    name = f"EV-{month:%m%y}-{contract.code}-{card.token}{later}.pdf"
    previous = month - timedelta(days=1)
    folders = tuple(f"{files}/{folder:%Y-%m}/{name}" for folder in (month, previous))
    if version > 1:
        return () if card.upload_folders or month < _UPLOAD_FOLDERS_FROM else (folders,)
    if card.upload_folders:
        return (folders,)
    inline: tuple[str, ...] = (f"{files}/inline-files/{name}",)
    if month < _UPLOAD_FOLDERS_FROM:
        listed = _LISTED.get((contract.code, card.token, month))
        if listed is not None:
            inline += (f"{files}/inline-files/{quote(listed)}.pdf",)
        return (inline, folders)
    return (folders + inline,)


async def _fetch_in_force(
    session: aiohttp.ClientSession, contract_id: str, region: str, day: date
) -> SupplierSnapshot | None:
    """The card of ``day``'s month in force on ``day``, or None.

    A name nothing is filed under (404 or 410) and a card for another month
    move on to the next candidate. Any other failure raises, a card that
    does not read or parse included, rather than an older upload being
    taken and kept for good: the month or the day has no card for now and
    is asked again.

    EnergyVision has uploaded a card again within its month at another
    price, the one-year fixed card of November 2026 on the 10th and of March
    2026 on the 2nd, and the listing shows the newest upload of the highest
    version. So the uploads of every place of the first group holding one
    are read, of the highest version with one made by ``day``, then of the
    versions below: those made by ``day``, the newest first, or of the first
    version the earliest where all came later. Drupal files an upload under
    the month it is made in: a card put up before its month began sits in
    the month before's folder, and one uploaded again within the month under
    the plain name in the delivery month's, so the folder asked first can
    hold nothing made by ``day``. An upload made after the month, as the
    October 2026 cards got on 1 and 2 November, is no card of the month's. A
    Brusol card, which its page links by name, is asked by its plain name.
    """
    contract = _CONTRACTS_BY_ID.get(contract_id)
    card = None if contract is None else contract.cards.get(region)
    if contract is None or card is None:
        return None
    first = day.replace(day=1)
    if card.page is not None:
        names = [url for group in _places(contract, card, first) for url in group]
    else:
        belgium = await dt_util.async_get_time_zone(_BELGIUM) or UTC
        # No card has a later version before the upload folders, and a
        # month before them does not wait on the index.
        later = None
        versions = await _versions(session, contract, card, first, 1)
        if first >= _UPLOAD_FOLDERS_FROM:
            later = await later_in_force(
                session,
                contract.code,
                card.token,
                first,
                day,
                uploaded_by=True,
                first_up=any(versions[0]),
            )
        if later is None:
            # The later versions by name, the first's already asked.
            versions += await _versions(session, contract, card, first, start=2)
        names = list(later or ())
        for number, places in reversed(list(enumerate(versions, start=1))):
            # Each place's newest name first, the order uploads of one
            # moment and uploads without a date are read in.
            uploads = [upload for found in places for upload in reversed(found)]
            names += made_by(uploads, day, belgium, or_earliest=number == 1)
    for name in names:
        try:
            snapshot = await _read(session, contract_id, region, name)
        except ExtractorError as err:
            # Only a name nothing is filed under moves on: a card that does
            # not read may be a passing fault, and the one before it would
            # be kept for the month or the day for good.
            if not is_not_filed_error(str(err)):
                raise
            continue
        if snapshot.valid_until == end_of_month(first.year, first.month):
            return snapshot
    return None


async def fetch_for_month(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    year_month: date,
) -> SupplierSnapshot | None:
    """The card published for ``year_month``, or None: the one in force on
    its last day (:func:`_fetch_in_force`), which is the card :func:`fetch`
    read while the month ran. A card that does not read gives None, which
    the month cache asks again a day later, and a transient failure raises
    so it asks again at the next tick."""
    last = end_of_month(year_month.year, year_month.month)
    return await card_or_none(_fetch_in_force(session, contract_id, region, last))


async def fetch_on_day(
    session: aiohttp.ClientSession, contract_id: str, region: str, day: date
) -> SupplierSnapshot | None:
    """The card in force on ``day``, for a contract signed that day in a
    month whose card was uploaded again (:func:`_fetch_in_force`), or None
    where none is: a failure that may pass raises (``day_card``)."""
    return await day_card(_fetch_in_force(session, contract_id, region, day), day.replace(day=1))


_INDEX_PDF_RE = re.compile(r"EV-\d{4}-Indexatieparameters-nl")


async def fetch_index(session: aiohttp.ClientSession) -> IndexTable:
    """ZTP-RLP-M by month, off the first parameter document the index page
    links on EnergyVision's own site."""
    page = await fetch_text(session, _INDEX_PAGE_URL)
    for _opened, href, _closed in elements(page, _HREF_RE, QUOTE_RE, attributes=False):
        if _linked_file(href, _INDEX_PDF_RE) is None:
            continue
        url = urljoin(_INDEX_PAGE_URL, href)
        if on_site(url, _SITE):
            return parse_index_document(await fetch_pdf_text_layout(session, url))
    raise ExtractorError("EnergyVision: no parameter document linked")


# One month of the gas table: the realised value, then the VNR estimate.
# Months not published yet print nothing and the oldest print "/ /". A row
# with a single figure would not say which column it is in, so it does not
# match.
_INDEX_ROW_RE = re.compile(r"^([A-Za-z]+) (20\d{2}) (\d+[.,]\d+) (\d+[.,]\d+)$", re.MULTILINE)


def parse_index_document(text: str) -> IndexTable:
    """The gas table of the parameter document as pdfplumber lays it out.

    The electricity tables before it have rows of the same shape, so the
    read starts at the gas heading and stops at that page's footer. A value
    may be printed with a dot ("Maart 2026 50.358").
    """
    start = text.find("ZTP-RLP-M (EUR/MWh)")
    if start < 0:
        raise ExtractorError("EnergyVision: gas index table not found")
    end = text.find("EnergyVision NV", start)
    values: dict[str, float] = {}
    for name, year, realised, _estimate in _INDEX_ROW_RE.findall(
        text[start : end if end >= 0 else None]
    ):
        month = MONTH_NAMES.get(name.lower())
        if month is not None:
            values[f"{year}-{month:02d}"] = to_float(realised)
    if not values:
        raise ExtractorError("EnergyVision: gas index table has no values")
    return {_INDEX: values}


def parse_snapshot(
    contract_id: str,
    region: str,
    text: str,
    *,
    source_url: str = _LISTING_URL,
) -> SupplierSnapshot:
    """Parse one card's text as pdfplumber lays it out."""
    contract, _card = _contract(contract_id, region)
    _check_card(text, contract, region)
    card_month = _card_month(text)
    vat_rate = printed_vat_rate(text, *_VAT_RES)
    if vat_rate is None:
        raise ExtractorError("EnergyVision: VAT statement not found")
    return SupplierSnapshot(
        supplier="energyvision",
        contract=contract_id,
        energy=_energy(text, contract, 1.0 + vat_rate),
        dsos=signing_dsos(lambda: _dsos(text, region), card_month, _TRANSPORT_COLUMN),
        taxes=TaxOverlay(
            excise_bands=_excise(text),
            energy_contribution=_energy_contribution(text),
            connection_fee=_connection_fee(text) if region == REGION_WALLONIA else 0.0,
            osp_by_caliber=_osp(text) if region == REGION_BRUSSELS else None,
            card_vat_rate=vat_rate,
        ),
        source_url=source_url,
        publication_label=f"{card_month:%Y-%m}",
        valid_until=end_of_month(card_month.year, card_month.month),
    )


# Each card prints its own name, "EV-1126-GSG-WAL-fr": the product's code (the
# January 2026 fixed card "GS1JVGK") and the region, Flanders' cards naming
# none. A card filed as another, which EnergyVision's history page has done,
# would otherwise be billed, the older ones without a DSO row parsing clean
# as an energy leg.
_PRINTED_NAME_RE = re.compile(r"\bEV-\d{4}-([A-Z0-9]{2,12})(?:-(BXL|WAL))?(?![A-Z0-9])")
_REGION_OF_TOKEN = {None: REGION_FLANDERS, "BXL": REGION_BRUSSELS, "WAL": REGION_WALLONIA}


def _check_card(text: str, contract: _ContractDef, region: str) -> None:
    """Refuse a card printing the name of another product or region."""
    printed = [(m[1], _REGION_OF_TOKEN[m[2]]) for m in _PRINTED_NAME_RE.finditer(text)]
    if printed and not any(
        code.startswith(contract.code) and where == region for code, where in printed
    ):
        raise ExtractorError(
            f"EnergyVision: the card is {printed[0][0]} in {printed[0][1]}, "
            f"not {contract.code} in {region}"
        )


# "Tariefkaart september 2026" or "Carte tarifaire septembre 2026".
_CARD_MONTH_RE = re.compile(r"(?:Tariefkaart|Carte tarifaire)\s+([A-Za-zÀ-ÿ]+)\s+(20\d{2})")


def _card_month(text: str) -> date:
    match = _CARD_MONTH_RE.search(text)
    month = MONTH_NAMES.get(fold_accents(match.group(1))) if match else None
    if match is None or month is None:
        raise ExtractorError("EnergyVision: card month not found")
    return date(int(match.group(2)), month, 1)


# "Alle prijzen en tarieven zijn inclusief 6% BTW", "Tous les prix et tarifs
# incluent la TVA à 6 %".
_VAT_RES = (re.compile(r"inclusief (\d+)\s*% BTW"), re.compile(r"TVA à (\d+)\s*%"))
# "Fossiel gas – variabel 7,20€cent/kWh", "Gaz fossile – fixe 7,96 €cent/kWh";
# Brusol prints a hyphen for the dash. The Walloon fixed card of December 2026
# is laid out "8 ,50", a blank before the comma.
_ENERGY_RE = re.compile(
    r"(?:Fossiel gas|Gaz fossile)\s*[–-]\s*(variabel|variable|vast|fixe)\s+(\d+ ?,\d+)\s*€cent/kWh"
)
_FEE_RE = re.compile(r"(?:Vaste vergoeding|Frais fixes)\s+(\d+(?:,\d+)?)\s*€/(?:jaar|an)")
# From the word the cards print before it, so that a figure laid out in two
# pieces ("1 ,02") or with a point is not read from its middle.
_FORMULA_RE = re.compile(
    r"formule(?: suivante)?\s*:\s*(\d+ ?,\d+)\s*x\s*ZTP-RLP-M\s*\+\s*(\d+(?: ?,\d+)?)\s*EUR/MWh"
)


def _energy(text: str, contract: _ContractDef, vat: float) -> FixedRates | IndexedRates:
    energy = _ENERGY_RE.search(text)
    fee = _FEE_RE.search(text)
    if energy is None or fee is None:
        raise ExtractorError("EnergyVision: energy price or fixed fee not found")
    # The price row names the product's kind, which is what tells the fixed
    # card from the variable one; the history page has filed one as the other.
    fixed = energy.group(1) in ("vast", "fixe")
    if fixed != (contract.kind == "fixed"):
        raise ExtractorError(f"EnergyVision: {energy.group(0)!r} is not a {contract.code} card")
    price = to_float(energy.group(2)) / 100.0
    if fixed:
        return FixedRates(price=price, yearly_fixed_fee=to_float(fee.group(1)))
    formula = _FORMULA_RE.search(text)
    if formula is None:
        raise ExtractorError("EnergyVision: ZTP-RLP-M formula not found")
    # EUR/MWh excluding VAT: per EUR/MWh of index the factor is a thousandth
    # of a EUR/kWh, grossed by the card's rate.
    return IndexedRates(
        factor=to_float(formula.group(1)) * vat / 1000.0,
        base=to_float(formula.group(2)) * vat / 1000.0,
        index=_INDEX,
        price=price,
        yearly_fixed_fee=to_float(fee.group(1)),
        formula=text[formula.start(1) : formula.end()],
    )


_WALLONIA_LABELS = {
    "BRABANT WALLON": DSO_ORES,
    "HAINAUT GAZ": DSO_ORES,
    "ORES LUXEMBOURG": DSO_ORES,
    "MOUSCRON": DSO_ORES,
    "NAMUR": DSO_ORES,
    "TECTEO RESA": DSO_RESA,
}
# Each region's table in its own column order. Flanders: per tier "Vaste
# vergoeding" then "Afname", then databeheer and transport. Wallonia: per
# tier "Consommation" then "Terme fixe", then transport, no metering.
# Brussels: per tier "Afname" then "Vaste vergoeding", then transport and
# the metering fee last.
_TABLES: dict[str, tuple[str, Mapping[str, str], Sequence[str]]] = {
    REGION_FLANDERS: (
        "Vlaams Gewest",
        FLUVIUS_LABELS,
        (T1_FIXED, T1_PROP, T2_FIXED, T2_PROP, T3_FIXED, T3_PROP, METERING, TRANSPORT),
    ),
    REGION_WALLONIA: (
        "la Région Wallonne",
        _WALLONIA_LABELS,
        (T1_PROP, T1_FIXED, T2_PROP, T2_FIXED, T3_PROP, T3_FIXED, TRANSPORT),
    ),
    REGION_BRUSSELS: (
        "Transport- en distributiekosten",
        {"SIBELGA": DSO_SIBELGA},
        (T1_PROP, T1_FIXED, T2_PROP, T2_FIXED, T3_PROP, T3_FIXED, TRANSPORT, METERING),
    ),
}


# The first card printing the transport column. The ones before price each
# DSO without it, and are read for their energy leg alone.
_TRANSPORT_COLUMN = date(2026, 2, 1)


def _dsos(text: str, region: str) -> dict[str, DsoOverlay]:
    after, labels, columns = _TABLES[region]
    dsos = read_dsos(text, labels, columns, supplier="EnergyVision", after=after)
    require_region(dsos, region, "EnergyVision")
    return dsos


# The two bands, worded differently over the months: "Verbruik tussen 0 &
# 12.000 kWh", then "Verbruik boven 12.000 kWh", "Verbruik tussen 12.000 &
# 150.000 kWh", "Consommation au-dessus de 12 000 kWh" and more. The first
# "12.000" of the second line is taken for good, which reads the same: a
# later one only leaves less of the line to find the rate in, and trying
# every pair of the two took time growing with the square of the line. The
# first rate's decimals are read whole too: the rest of its line follows
# them however many are read, and trying each count scanned the line again.
_EXCISE_RE = re.compile(
    r"^(?:Verbruik|Consommation) (?:tussen|entre) 0 & 12[ .]000 kWh (\d+,(?>\d+))[^\n]*\n"
    r"(?:Verbruik|Consommation) (?>[^\n]*?12[ .]000)[^\n]*? kWh (\d+,\d+)",
    re.MULTILINE,
)
_SINGLE_EXCISE_RE = re.compile(r"Accise spéciale (\d+,\d+)\s*€cent/kWh")
# A single rate past this is no gas excise: the highest the law has voted
# for gas is under 1,6 c EUR/kWh with VAT, the electricity one 4,876.
_GAS_EXCISE_MAX = 0.02


def _excise(text: str) -> tuple[tuple[float | None, float], ...]:
    bands = _EXCISE_RE.search(text)
    if bands is not None:
        return excise_bands(to_float(bands.group(1)) / 100.0, to_float(bands.group(2)) / 100.0)
    single = _SINGLE_EXCISE_RE.search(text)
    if single is None:
        raise ExtractorError("EnergyVision: federal excise rows not found")
    rate = to_float(single.group(1)) / 100.0
    if rate > _GAS_EXCISE_MAX:
        # The Walloon fixed card's electricity excise (see the module
        # docstring): no gas excise is printed.
        return ()
    return excise_bands(rate, None)


_CONTRIBUTION_RE = re.compile(r"(?:Energiebijdrage|Contribution énergétique) (\d+,\d+)")


def _energy_contribution(text: str) -> float:
    """0,10577 up to July 2026 on every card but the April GS1JVG one. The
    law zeroed the levy from August and the cards dropped the row, so a
    missing row is zero."""
    match = _CONTRIBUTION_RE.search(text)
    return 0.0 if match is None else to_float(match.group(1)) / 100.0


_CONNECTION_FEE_RE = re.compile(r"Redevance de raccordement (\d+,\d+)")


def _connection_fee(text: str) -> float:
    """The Walloon connection fee as printed, which from September 2026 is
    ten times the regulated one; see the module docstring. The August 2026
    fixed card prints none: the law's fee is billed whatever a card prints,
    so a missing row reads as zero."""
    match = _CONNECTION_FEE_RE.search(text)
    return 0.0 if match is None else to_float(match.group(1)) / 100.0


# "<= 10 m3/h 2 3,56": the smallest caliber carries its footnote digit
# inline, so the amount is the row's last figure. The first "m3/h" is taken
# for good, as the excise's "12.000" is.
_OSP_ROW_RE = re.compile(r"^(?:<=|Tussen|>)(?>[^\n]*?m3/h)[^\n]*?\s(\d+,\d+)\s*$", re.MULTILINE)


def _osp(text: str) -> dict[str, float]:
    start = text.find("openbaredienstverplichtingen")
    if start < 0:
        raise ExtractorError("EnergyVision: Brussels levy table not found")
    amounts = [to_float(value) for value in _OSP_ROW_RE.findall(text[start:])]
    return osp_table(amounts, supplier="EnergyVision")


EXTRACTOR = SupplierExtractor(
    id="energyvision",
    label="EnergyVision",
    contracts=tuple(
        Contract(
            id=c.contract_id,
            label=c.label,
            kind=c.kind,
            regions=frozenset(c.cards),
            withdrawn_regions=c.withdrawn_regions,
            unranked=c.unranked,
        )
        for c in _CONTRACTS
    ),
    fetch=fetch,
    probe=probe,
    fetch_for_month=fetch_for_month,
    fetch_on_day=fetch_on_day,
    fetch_index=fetch_index,
    sweep_cost_s=4.5,
)
