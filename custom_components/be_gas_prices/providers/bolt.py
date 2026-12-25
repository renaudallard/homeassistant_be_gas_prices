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

"""Bolt gas tariff card extractor.

Bolt prints one gas card per product for all three regions, all linked on
https://www.boltenergie.be/fr/listes-des-prix, where :func:`fetch` looks.

Since 18 December 2026 the listing links each card on Bolt's CDN, once per
region and dated by its name, which holds the current cards alone:

    https://cdn.prod.backend.boltenergie.be/pdf/bolt/pricelists/<YYYY>/<slug>_res_ng_fr_<vlg|bru|wal>_<YYYYMMDD>.pdf

files.boltenergie.be, linked before, still serves the cards of December
2026 and before under the names below, and answers for those months; a
later month is the card archive's, or the current card's while in force.

The fixed products, Bolt Fixe and Plenty Fixe, rolled monthly there:

    https://files.boltenergie.be/pricelists/fix/<fix|plenty_fix>_res_ng_fr_<YYYYMM>.pdf

The card says its price may change within the month ("Le prix proposé peut
évoluer dans le courant du mois"), and the September 2026 card was last
modified on the 14th, so the probe reads the card's own Last-Modified rather
than the listing's ETag. March 2026 was reissued under a name of its own,
"<YYYYMM>_2", from the 14th: linked from the listing, such a card is the
current one, and it is its month's once the month is over. The two fixed
cards print the same price and tables; Plenty Fixe charges a lower platform
fee and asks for a share in the Plenty cooperative.

The variable products (Bolt Variable, Bolt Variable Online, Plenty Variable,
Plenty Variable Online) carry a version number instead:

    https://files.boltenergie.be/pricelists/var/<bolt|online|plenty|plenty_online>_res_ng_fr_<n>.pdf

Bolt publishes a new version on no fixed schedule and keeps serving the old
ones. A version is in force until the next, so a variable card has no end
date, and the card of a past month is the newest version whose title names
that month or an earlier one. A contract keeps the formula of the card it
was signed on: the general terms put the price in its particular conditions
and let Bolt change it only with two months' notice.

The four print the same formula, "TTF *1,049 + 10,10" in EUR/MWh excluding
VAT in October 2026, and differ by their platform fee. The card bills each
day at that day's TTF day-ahead value and spreads a consumption the grid
operator reports without daily values over the days by the Synergrid RLP, so
such a month is billed at the RLP-weighted mean of the month. The listing
publishes that mean as the "priceHistory" "gas" series in EUR/kWh, one value
per month, under no name; it matches OCTA+'s "TTF RLP Mois" (EGSI day-ahead
weighted by the RLP) to 0,03 EUR/MWh from September 2025 to September 2026.
The series also holds forward values for the running month and the ones
after, which :func:`fetch_index` leaves out. A household whose daily values
reach Bolt is billed on its own profile, which the mean only approximates.

The fee is billed per month and kept here per year. Every figure is VAT
inclusive ("TTC") except the formula, and no rate is stated; the residential
rate the law sets reproduces the variable card's printed price.

pdfplumber sets each table value on its own line after its label, so
:func:`_join_value_lines` puts every row back on one line before the shared
readers run. What the cards print against the grid and the law (old
Fluvius rows, ORES and RESA terms, one excise rate, the Brussels levy
table) is read as printed, and listed in docs/providers/bolt.md with the
cards of older layouts and which of them are read (``_parse_older``).
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo

import aiohttp
from homeassistant.util import dt as dt_util

from ..const import (
    DSO_RESA,
    DSO_SIBELGA,
    REGION_BRUSSELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
    REGIONS,
    VAT_RATE_REDUCED,
)
from ._minimum_fee import minimum_fee
from ._network import (
    FLUVIUS_LABELS,
    METERING,
    ORES_LABELS,
    T1_FIXED,
    T1_PROP,
    T2_FIXED,
    T2_PROP,
    TRANSPORT,
    excise_bands,
    osp_table,
    read_dsos,
    require_region,
)
from ._parse import (
    SIGN_CHARS,
    cell_value,
    finite_number,
    fold_accents,
    formula_gives,
    month_date,
    parse_sign,
    require_contract,
    search_once_per_line,
    stated_unit,
    to_float,
)
from ._pdf import (
    MONTH_NAMES,
    fetch_pdf_text,
    fetch_pdf_text_layout,
    fetch_text,
    head_freshness_key,
    head_or_raise,
    is_not_filed_error,
)
from ._rates import Contract, FixedRates, IndexedRates, TariffKind
from ._validity import belgium_zone, card_or_none, day_card, end_of_month, made_by, month_card
from .base import (
    CardNotListedError,
    DsoOverlay,
    ExtractorError,
    IndexTable,
    SupplierExtractor,
    SupplierSnapshot,
    TaxOverlay,
    no_card_listed,
    stand_in_name,
)

_FILES_URL = "https://files.boltenergie.be/pricelists"
_CDN_URL = "https://cdn.prod.backend.boltenergie.be/pdf/bolt/pricelists"
_LISTING_URL = "https://www.boltenergie.be/fr/listes-des-prix"
# The listing's links to files.boltenergie.be up to 17 December 2026, read
# in replays of archive rows of then. A fixed card reissued within its month
# has a number after it: "fix_res_ng_fr_202603_2.pdf" from 14 March 2026.
_FILES_RE = re.compile(r"pricelists/(fix|var)/([a-z_]+)_res_ng_fr_(\d+)(?:_(\d+))?\.pdf")
# The listing's links to the CDN, from 18 December 2026.
_CDN_RE = re.compile(
    r"cdn\.prod\.backend\.boltenergie\.be/pdf/bolt/pricelists/(\d{4})/"
    r"([a-z_]+)_res_ng_fr_(vlg|bru|wal)_(\d{8})\.pdf"
)
_CDN_REGIONS = {REGION_FLANDERS: "vlg", REGION_BRUSSELS: "bru", REGION_WALLONIA: "wal"}
# The last month files.boltenergie.be holds and its newest variable version.
_FILES_LAST_MONTH = date(2026, 12, 1)
_FILES_LAST_VERSION = 14

# The index the variable cards name, and the name fetch_index files it under.
_INDEX = "TTF"

# A card is about 1.7 MB and Bolt's CDN is slow now and then.
_PDF_TIMEOUT = 60

# Versions a walk asks at most, from the newest down (_titled_versions). Bolt
# numbered its French variable cards 10 (January 2025) to 14 (October 2026),
# and the walk stops at 10, the older template. 36 is three years at one a
# month, while a listing linking version 200000 costs 36 requests.
_MAX_VERSIONS = 36


@dataclass(frozen=True)
class _ContractDef:
    contract_id: str
    label: str
    folder: str  # "fix", by month, or "var", by version
    slug: str  # file name prefix
    heading: str  # the product as the card's title prints it

    @property
    def kind(self) -> TariffKind:
        return "fixed" if self.folder == "fix" else "indexed"

    @property
    def unranked(self) -> frozenset[str]:
        # Outside Flanders the listing shows these two Plenty products alone.
        everywhere = self.slug in ("plenty_fix", "plenty")
        return frozenset() if everywhere else frozenset({REGION_WALLONIA, REGION_BRUSSELS})


_CONTRACTS: tuple[_ContractDef, ...] = (
    _ContractDef("bolt_fix", "Bolt Fixe", "fix", "fix", "Bolt Fixe"),
    _ContractDef("bolt_plenty_fix", "Bolt Plenty Fixe", "fix", "plenty_fix", "Plenty Fixe"),
    _ContractDef("bolt_variable", "Bolt Variable", "var", "bolt", "Bolt Variable"),
    _ContractDef(
        "bolt_variable_online", "Bolt Variable Online", "var", "online", "Bolt Variable Online"
    ),
    _ContractDef(
        "bolt_plenty_variable", "Bolt Plenty Variable", "var", "plenty", "Plenty Variable"
    ),
    _ContractDef(
        "bolt_plenty_variable_online",
        "Bolt Plenty Variable Online",
        "var",
        "plenty_online",
        "Plenty Variable Online",
    ),
)
_CONTRACTS_BY_ID = {c.contract_id: c for c in _CONTRACTS}


def _card_url(contract: _ContractDef, suffix: str) -> str:
    """A card's address on files.boltenergie.be."""
    return f"{_FILES_URL}/{contract.folder}/{contract.slug}_res_ng_fr_{suffix}.pdf"


def _files_links(listing: str, contract: _ContractDef) -> list[tuple[int, int, str]]:
    """The months or versions ``listing`` links for ``contract`` on
    files.boltenergie.be: number, reissue (0 for none, as a version) and suffix."""
    return [
        (int(number), int(reissue or 0), f"{number}_{reissue}" if reissue else number)
        for folder, slug, number, reissue in _FILES_RE.findall(listing)
        if (folder, slug) == (contract.folder, contract.slug) and (folder == "fix" or not reissue)
    ]


def _cdn_card(
    listing: str, contract: _ContractDef, region: str, by: date | None = None
) -> tuple[str, date] | None:
    """The card ``listing`` links on the CDN for ``contract`` and the day its
    name dates it by, ``by`` or before: the newest of ``region``'s own links,
    else of another's, Bolt's own being under Flanders alone. Eight digits
    sort as their days, so only the one taken is read as a day."""
    own = _CDN_REGIONS.get(region)
    latest = "99999999" if by is None else f"{by:%Y%m%d}"
    links = sorted(
        {
            (code == own, stamp, folder, code)
            for folder, slug, code, stamp in _CDN_RE.findall(listing)
            if slug == contract.slug and stamp <= latest
        },
        reverse=True,
    )
    for _, stamp, folder, code in links:
        try:
            day = date(int(stamp[:4]), int(stamp[4:6]), int(stamp[6:]))
        except ValueError:
            continue
        return f"{_CDN_URL}/{folder}/{contract.slug}_res_ng_fr_{code}_{stamp}.pdf", day
    return None


async def _current_url(session: aiohttp.ClientSession, contract: _ContractDef, region: str) -> str:
    """The card the listing links for ``contract``: on the CDN the newest
    dated by today in Belgium, else the latest on files.boltenergie.be, for a
    fixed card the newest month and of that month the highest reissue
    ("202603_2"). One linked ahead of its day is no card in force yet."""
    listing = await fetch_text(session, _LISTING_URL)
    today = dt_util.now(await belgium_zone("Bolt")).date()
    if (cdn := _cdn_card(listing, contract, region, today)) is not None:
        return cdn[0]
    if linked := _files_links(listing, contract):
        return _card_url(contract, max(linked)[2])
    if (ahead := _cdn_card(listing, contract, region)) is not None:
        raise CardNotListedError(f"Bolt: the {contract.slug} gas card is linked from {ahead[1]}")
    others = _CDN_RE.search(listing) or _FILES_RE.search(listing)
    raise no_card_listed(f"Bolt: the listing links no {contract.slug} gas card", others)


def _check_region(region: str) -> None:
    if region not in REGIONS:
        raise ExtractorError(f"Bolt: unknown region {region!r}")


async def probe(session: aiohttp.ClientSession, contract_id: str, region: str) -> str | None:
    """The current card's Last-Modified, which moves when Bolt reissues the
    card as well as when it links another one."""
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None:
        return None
    try:
        url = await _current_url(session, contract, region)
    except ExtractorError:
        return None
    return await head_freshness_key(session, url)


async def fetch(session: aiohttp.ClientSession, contract_id: str, region: str) -> SupplierSnapshot:
    """The current card for ``contract_id``, read for ``region``."""
    contract = require_contract(_CONTRACTS_BY_ID, contract_id, "Bolt")
    _check_region(region)
    return await _read(session, contract_id, region, await _current_url(session, contract, region))


async def _read(
    session: aiohttp.ClientSession, contract_id: str, region: str, url: str
) -> SupplierSnapshot:
    text = await fetch_pdf_text_layout(session, url, timeout=_PDF_TIMEOUT)
    return parse_snapshot(contract_id, region, text, source_url=url)


async def fetch_for_month(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    year_month: date,
) -> SupplierSnapshot | None:
    """The card in force at the end of a past month, or None.

    A fixed card is addressed by its month, which answers 404 when Bolt has
    no card for it; a card naming another month is refused. Where Bolt
    reissued it within the month it is the card of the month's last day
    (:func:`_read_on`), which is the one :func:`fetch` read as the month
    ended. A variable card is the newest version whose title names the
    month or an earlier one. After :data:`_FILES_LAST_MONTH` a linked card
    is the month's only while in force (:func:`_read_on`, :func:`_url_in_force`),
    others are the card archive's. A transient failure raises so the month
    cache retries it; any other, a variable card of the older template
    included, is a month with no card.
    """
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None or region not in REGIONS:
        return None
    if contract.folder == "fix":
        last = end_of_month(year_month.year, year_month.month)
        return await month_card(_read_on(session, contract, region, last), year_month)
    return await card_or_none(_read_in_force(session, contract, region, year_month))


async def fetch_on_day(
    session: aiohttp.ClientSession,
    contract_id: str,
    region: str,
    day: date,
) -> SupplierSnapshot | None:
    """The card in force on ``day``, or None.

    Bolt split March 2026 in two fixed cards: 1 to 13 March under the month's
    name and 14 to 31 March under it with "_2". A day a fixed card's printed
    span leaves out, or before the day the CDN dates it by, is read on; any
    other is the month's (:func:`fetch_for_month`). A variable card is the
    version uploaded by ``day`` (:func:`_read_on_day`), and None where only
    versions of the older template, whose titles are not read, are left. A
    failure that may pass raises (``day_card``).
    """
    contract = _CONTRACTS_BY_ID.get(contract_id)
    if contract is None or region not in REGIONS:
        return None
    month = day.replace(day=1)
    if contract.folder == "fix":
        return await day_card(_read_on(session, contract, region, day), month)
    # A title not read, the older template's, is no failure that may pass.
    return await day_card(_read_on_day(session, contract, region, day), None)


async def _read_on(
    session: aiohttp.ClientSession, contract: _ContractDef, region: str, day: date
) -> SupplierSnapshot | None:
    """The fixed card of ``day``'s month in force on ``day``: from
    :data:`_FILES_LAST_MONTH` the newest the CDN dates in the month by ``day``
    that names it, up to it files.boltenergie.be's, else its reissue."""
    month = day.replace(day=1)
    urls: list[str] = []
    if month >= _FILES_LAST_MONTH:
        cdn = _cdn_card(await fetch_text(session, _LISTING_URL), contract, region, day)
        if cdn is not None and cdn[1].replace(day=1) == month:
            urls.append(cdn[0])
    if month <= _FILES_LAST_MONTH:
        urls += [_card_url(contract, f"{day:%Y%m}"), _card_url(contract, f"{day:%Y%m}_2")]
    for url in urls:
        text = await fetch_pdf_text_layout(session, url, timeout=_PDF_TIMEOUT)
        span = _older_span(_join_value_lines(text))
        if span is None or span[0] <= day <= span[1]:
            card = parse_snapshot(contract.contract_id, region, text, source_url=url)
            if card.publication_label == f"{month:%Y-%m}":
                return card
    return None


async def _read_in_force(
    session: aiohttp.ClientSession, contract: _ContractDef, region: str, year_month: date
) -> SupplierSnapshot | None:
    url = await _url_in_force(session, contract, region, year_month)
    return None if url is None else await _read(session, contract.contract_id, region, url)


class _UnreadTitle(ExtractorError):
    """A variable version whose title the module does not read."""


async def _titled_versions(
    session: aiohttp.ClientSession, contract: _ContractDef
) -> AsyncIterator[tuple[str, date]]:
    """Each variable version's address and the month its title names, the
    newest first.

    Walks down files.boltenergie.be from the version the listing links
    there, else from :data:`_FILES_LAST_VERSION`, :data:`_MAX_VERSIONS` of
    them at most, reading each title with pypdf, several times faster than
    the layout reader. A number Bolt skipped (Plenty has no 12) answers 404
    and is passed over. Any other failure to fetch raises, a web page served
    in a card's place included, since a walk past it would keep an older
    version for good. A title the module does not read raises
    :class:`_UnreadTitle`, which stops the walk, since the older versions are
    of the older template too.
    """
    linked = _files_links(await fetch_text(session, _LISTING_URL), contract)
    newest = max(linked)[0] if linked else _FILES_LAST_VERSION
    for version in range(newest, max(newest - _MAX_VERSIONS, 0), -1):
        url = _card_url(contract, str(version))
        try:
            text = await fetch_pdf_text(session, url, timeout=_PDF_TIMEOUT)
        except ExtractorError as err:
            if not is_not_filed_error(str(err)):
                raise
            continue
        try:
            titled = _card_month(text, contract)
        except ExtractorError as err:
            raise _UnreadTitle(str(err)) from err
        yield url, titled


async def _url_in_force(
    session: aiohttp.ClientSession, contract: _ContractDef, region: str, year_month: date
) -> str | None:
    """The variable card in force at the end of ``year_month``: the newest
    version whose title names that month or an earlier one, from
    :data:`_FILES_LAST_MONTH` :func:`_cdn_in_force` on its last day first."""
    if year_month >= _FILES_LAST_MONTH:
        last = end_of_month(year_month.year, year_month.month)
        url = await _cdn_in_force(session, contract, region, year_month, last)
        if url is not None or year_month > _FILES_LAST_MONTH:
            return url
    async for url, titled in _titled_versions(session, contract):
        if titled <= year_month:
            return url
    return None


async def _cdn_in_force(
    session: aiohttp.ClientSession, contract: _ContractDef, region: str, month: date, by: date
) -> str | None:
    """The variable card in force on ``by``, a day of ``month``, past
    :data:`_FILES_LAST_MONTH`: the newest linked dated by then, titled
    ``month`` or, once that is over in Belgium, an earlier month. Until then
    its own can still come (January and October 2026's came on the 2nd).
    Bolt retitles it monthly (version 14 "Octobre 2026", then "Novembre"),
    so a month that is over is the card archive's."""
    if (link := _cdn_card(await fetch_text(session, _LISTING_URL), contract, region, by)) is None:
        return None
    titled = _card_month(await fetch_pdf_text(session, link[0], timeout=_PDF_TIMEOUT), contract)
    running = dt_util.now(await belgium_zone("Bolt")).date().replace(day=1)
    return link[0] if titled == month or titled < month < running else None


async def _read_on_day(
    session: aiohttp.ClientSession, contract: _ContractDef, region: str, day: date
) -> SupplierSnapshot | None:
    """The variable card in force on ``day``.

    Bolt issued two versions titled June 2026, version 11 on the 4th and
    version 12 on the 22nd. Where several versions name ``day``'s month,
    the newest uploaded by ``day`` in Belgium is the one in force, the
    earliest where all came later; otherwise it is the month's card
    (:func:`_url_in_force`). From :data:`_FILES_LAST_MONTH` it is
    :func:`_cdn_in_force` on ``day`` first.
    """
    month = day.replace(day=1)
    if month >= _FILES_LAST_MONTH:
        url = await _cdn_in_force(session, contract, region, month, day)
        if url is not None or month > _FILES_LAST_MONTH:
            return None if url is None else await _read(session, contract.contract_id, region, url)
    named: list[str] = []
    earlier: str | None = None
    try:
        async for url, titled in _titled_versions(session, contract):
            if titled == month:
                named.append(url)
            elif titled < month:
                earlier = url
                break
    except _UnreadTitle:
        # A title not read ends the walk: below the month's versions it is
        # one of the older template (Bolt still serves version 10).
        if not named:
            raise
    if len(named) > 1:
        belgium = await belgium_zone("Bolt")
        uploads = [(url, await head_or_raise(session, url)) for url in named]
        chosen: str | None = made_by(uploads, day, belgium)[0]
    else:
        chosen = named[0] if named else earlier
    return None if chosen is None else await _read(session, contract.contract_id, region, chosen)


# A line holding nothing but figures and dashes: the values pdfplumber sets
# on their own lines after the label they belong to.
_VALUES_ONLY_RE = re.compile(r"^\s*(?:\d+(?:[.,]\d+)*|-)(?:\s+(?:\d+(?:[.,]\d+)*|-))*\s*$")
# The older template's formula heading, which the fixed cards of January to
# July 2025 set at the end of the energy contribution's line of values.
_OLDER_FORMULA_HEADING = "(€/MWh - HTVA)"


def _join_value_lines(text: str) -> str:
    """``text`` with every line of bare values appended to the line above.

    The card's glyph stream breaks the line after each value, so a row comes
    out as its label and then one value per line, blank lines between rows.
    Rejoined, "Fluvius Imewo\\n 2,628\\n 18,61\\n ..." reads "Fluvius Imewo
    2,628 18,61 ...", which is the shape the shared readers expect. A line
    of values ending on ``_OLDER_FORMULA_HEADING`` is joined without it.
    """
    lines: list[str] = []
    for line in text.replace("\u2028", "\n").splitlines():
        if not line.strip():
            continue
        values = line.rstrip().removesuffix(_OLDER_FORMULA_HEADING)
        if lines and _VALUES_ONLY_RE.match(values):
            lines[-1] = f"{lines[-1]} {values.strip()}"
        else:
            lines.append(line)
    return "\n".join(lines)


def parse_snapshot(
    contract_id: str, region: str, text: str, *, source_url: str = _LISTING_URL
) -> SupplierSnapshot:
    """Parse the card's text as pdfplumber lays it out, for one region."""
    contract = require_contract(_CONTRACTS_BY_ID, contract_id, "Bolt")
    _check_region(region)
    text = _join_value_lines(text)
    if _OLDER_TITLE_RE.search(text) is not None and _HEADING_START_RE.search(text) is None:
        return _parse_older(contract, region, text, source_url)
    card_month = _card_month(text, contract)
    fixed = contract.kind == "fixed"
    return SupplierSnapshot(
        supplier="bolt",
        contract=contract_id,
        energy=_fixed(text) if fixed else _indexed(text, card_month),
        dsos=_dsos(text, region),
        taxes=_taxes(text, region),
        source_url=source_url,
        publication_label=f"{card_month:%Y-%m}",
        # A variable card is in force until Bolt publishes the next.
        valid_until=end_of_month(card_month.year, card_month.month) if fixed else None,
        minimum_fee=minimum_fee(text),
    )


# "Carte Tarifaire / Bolt Fixe / Septembre 2026 /Résidentiel /Gaz". The August
# 2026 card spells its month "Aôut", which folds to "aout" all the same. The
# product's name ends on a character that is no space, and the heading is
# tried after the first "Carte Tarifaire" of a line only
# (search_once_per_line): a name ending inside a run of spaces, or a later
# "Carte Tarifaire" on the line, only leaves less of it to read the month
# in, and trying each took time growing with the square of the line. The
# name begins after all the spaces that follow "Carte Tarifaire": one that
# began with a space was no product's, and refused all the same.
_HEADING_START_RE = re.compile(r"Carte Tarifaire\s+")
_HEADING_RE = re.compile(r"(.*?\S)\s+(\S+)\s+(\d{4})\s*/Résidentiel\s*/Gaz")


def _card_month(text: str, contract: _ContractDef) -> date:
    """The month of the card's title, once the title names this product."""
    match = search_once_per_line(text, _HEADING_START_RE, _HEADING_RE)
    if match is None:
        raise ExtractorError("Bolt: card title not found")
    if match.group(1) != contract.heading:
        raise ExtractorError(f"Bolt {contract.contract_id}: the card is for {match.group(1)}")
    month = MONTH_NAMES.get(fold_accents(match.group(2)))
    if month is None:
        raise ExtractorError(f"Bolt: card month {match.group(2)!r} not understood")
    return month_date(match.group(3), month, "Bolt")


_PRICE_RE = re.compile(r"Prix mensuel\s+(\d+,\d+)")
_FEE_RE = re.compile(r"€\s*(\d+(?:,\d+)?)\s*/\s*mois")


def _price_and_fee(text: str) -> tuple[float, float]:
    """The printed price in EUR/kWh and the platform fee per year."""
    price = _PRICE_RE.search(text)
    fee = _FEE_RE.search(text)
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


def _fixed(text: str) -> FixedRates:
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


def _indexed(text: str, card_month: date) -> IndexedRates:
    formula = _FORMULA_RE.search(text)
    if formula is None:
        raise ExtractorError("Bolt: variable card formula not found")
    unit = stated_unit(text, _FORMULA_UNIT_RE, formula.span(3), before=_FORMULA_UNIT_REACH)
    if unit != _FORMULA_UNIT:
        raise ExtractorError(f"Bolt: formula unit {unit!r}, expected {_FORMULA_UNIT!r}")
    price, fee = _price_and_fee(text)
    # The card states no VAT rate; the residential one the law sets is what
    # reproduces its printed price. EUR/MWh to EUR/kWh, grossed.
    vat = 1.0 + VAT_RATE_REDUCED
    base = parse_sign(formula.group(4)) * to_float(formula.group(5))
    rates = IndexedRates(
        factor=to_float(formula.group(3)) / 1000.0 * vat,
        base=base / 1000.0 * vat,
        index=_INDEX,
        price=price,
        yearly_fixed_fee=fee,
        formula=formula.group(2),
        vat_grossed=("factor", "base"),
    )
    value = to_float(formula.group(1))
    tolerance = _JUNE_2026_TOLERANCE if card_month == _JUNE_2026 else _FORMULA_TOLERANCE
    if not formula_gives(price, rates.factor, value, rates.base, tolerance=tolerance):
        raise ExtractorError(
            f"Bolt: {rates.formula} gives {rates.at(value) * 100:.2f} c€/kWh at TTF "
            f"{value} €/MWh, not the {price * 100:.2f} printed"
        )
    return rates


# Per tier the proportional term then the fixed one, then transport and the
# metering fee ("-" in Wallonia).
_COLUMNS = (T1_PROP, T1_FIXED, T2_PROP, T2_FIXED, TRANSPORT, METERING)
_LABELS: dict[str, dict[str, str]] = {
    REGION_FLANDERS: FLUVIUS_LABELS,
    REGION_WALLONIA: {**ORES_LABELS, "TECTEO RESA": DSO_RESA},
    REGION_BRUSSELS: {"SIBELGA": DSO_SIBELGA},
}


def _read_dsos(text: str, region: str) -> dict[str, DsoOverlay]:
    return read_dsos(
        text,
        _LABELS[region],
        _COLUMNS,
        supplier="Bolt",
        after="Distribution et transport",
        before="Taxes et redevances",
    )


def _dsos(text: str, region: str) -> dict[str, DsoOverlay]:
    dsos = _read_dsos(text, region)
    require_region(dsos, region, "Bolt")
    return dsos


# A levy row: its label, a footnote digit on some, then one value per region
# (Flandres, Wallonie, Bruxelles), each a figure with decimals or a dash. A
# row that lost a value does not match, rather than shifting the footnote
# digit into the first column.
_TAX_VALUE = r"[ \t]+(\d+,\d+|-)"


def _tax_columns(text: str) -> tuple[str, ...]:
    """The regions of the levy table's columns. Bolt's second June 2026
    variable card (version 12) prints no Flanders rows, and its levy table
    lost the Flanders column with them: Wallonia, then Brussels."""
    if _read_dsos(text, REGION_FLANDERS):
        return (REGION_FLANDERS, REGION_WALLONIA, REGION_BRUSSELS)
    return (REGION_WALLONIA, REGION_BRUSSELS)


def _tax_cell(text: str, label: str, columns: tuple[str, ...], region: str) -> float | None:
    """The region's value on the levy row ``label``, None for a dash."""
    values = _TAX_VALUE * len(columns)
    match = re.search(rf"^{label}(?:[ \t]+\d)?{values}[ \t]*$", text, re.MULTILINE)
    if match is None:
        raise ExtractorError(f"Bolt: levy row {label!r} not found")
    return cell_value(match.group(1 + columns.index(region)))


def _taxes(text: str, region: str) -> TaxOverlay:
    columns = _tax_columns(text)
    excise = _tax_cell(text, r"Accise fédérale \(c€/kWh\)", columns, region)
    if excise is None:
        raise ExtractorError("Bolt: no excise for the region")
    # A dash is the card saying no contribution, which the law made so from
    # August 2026; the row itself is still required.
    contribution = _tax_cell(text, r"Contribution sur l.énergie \(c€/kWh\)", columns, region)
    connection_fee = 0.0
    if region == REGION_WALLONIA:
        fee = _tax_cell(text, r"Redevance de raccordement \(c€/kWh\)", columns, region)
        if fee is None:
            raise ExtractorError("Bolt: Walloon connection fee not found")
        connection_fee = fee / 100.0
    return TaxOverlay(
        excise_bands=excise_bands(excise / 100.0, None),
        energy_contribution=(contribution or 0.0) / 100.0,
        connection_fee=connection_fee,
        osp_by_caliber=_osp(text) if region == REGION_BRUSSELS else None,
    )


# "6 of 10 m3/h 4 3,56", "25m3/h 75,18": the caliber, a footnote digit on the
# two smallest-caliber rows, stars on the older template's ("6 of 10 m3/h*
# 3,56"), the amount.
_OSP_ROW_RE = re.compile(
    r"^(?:6 of 10|\d+) ?m3/h(?:[ \t]+\d|\*{1,2})?[ \t]+(\d+,\d+)[ \t]*$", re.MULTILINE
)


def _osp(text: str) -> dict[str, float]:
    start = text.find("Obligations de service publique")
    if start < 0:
        raise ExtractorError("Bolt: Brussels levy table not found")
    end = text.find("Informations sur les éléments", start)
    block = text[start:] if end < 0 else text[start:end]
    amounts = [to_float(value) for value in _OSP_ROW_RE.findall(block)]
    return osp_table(amounts, supplier="Bolt", rows=8)


# ---- the older template ----------------------------------------------------

# The two-page card of the fixed products from January 2025 to March 2026:
# "Bolt Fixe - gaz" over "Janvier 2026 - résidentiel", March's "01/03/2026-
# 13/03/2026 - résidentiel" and "14/03/2026 - 31/03/2026" (``fetch_on_day``),
# the price as "Coût de l'énergie Simple c€4,15/kWh" ("c€5,32kWh" in June and
# July 2025), the levies before the network table, which is headed "Gaz-
# distribution et transport (TTC)", and a star on the excise and connection
# rows, before the unit up to December 2025 and after it from January 2026.
# Each table is of the card's own year: 2025's up to December 2025, from
# January 2026 the one April's card prints.
_OLDER_TITLE_RE = re.compile(r"^(\S+(?: \S+){0,4}) - gaz[ \t]*$", re.MULTILINE)
_OLDER_MONTH_RE = re.compile(
    r"^(?:(\S+) (\d{4})|(\d{2})/(\d{2})/(\d{4})[ \t]*-[ \t]*(\d{2})/(\d{2})/(\d{4}))"
    r" - résidentiel[ \t]*$",
    re.MULTILINE,
)
_OLDER_PRICE_RE = re.compile(r"Coût de l.énergie Simple c€(\d+,\d+)/?kWh")
_OLDER_STAR = r"(?:[ \t]*\*{1,2})?"
# The connection row ends on "Simple Fixe" from January 2026, the start of the
# formula table beside it.
_OLDER_TAX_END = r"(?:[ \t]+Simple Fixe)?[ \t]*$"


def _older_tax_cell(text: str, label: str, region: str) -> float | None:
    """The region's value on the older levy row ``label``, None for a dash."""
    columns = (REGION_FLANDERS, REGION_WALLONIA, REGION_BRUSSELS)
    values = _TAX_VALUE * len(columns)
    pattern = rf"^{label}{_OLDER_STAR}[ \t]*\(c€/kWh\){_OLDER_STAR}{values}{_OLDER_TAX_END}"
    match = re.search(pattern, text, re.MULTILINE)
    if match is None:
        raise ExtractorError(f"Bolt: levy row {label!r} not found")
    return cell_value(match.group(1 + columns.index(region)))


def _older_span(text: str) -> tuple[date, date] | None:
    """The days an older card is for, where it names them ("01/03/2026-
    13/03/2026"), or None for a card of a whole month."""
    match = _OLDER_MONTH_RE.search(text)
    if match is None or match.group(3) is None:
        return None
    first, last = match.group(3, 4, 5), match.group(6, 7, 8)
    try:
        return (
            date(int(first[2]), int(first[1]), int(first[0])),
            date(int(last[2]), int(last[1]), int(last[0])),
        )
    except ValueError:
        return None


def _parse_older(
    contract: _ContractDef, region: str, text: str, source_url: str
) -> SupplierSnapshot:
    title = _OLDER_TITLE_RE.search(text)
    if title is None or title.group(1) != contract.heading:
        found = title.group(1) if title is not None else "another product"
        raise ExtractorError(f"Bolt {contract.contract_id}: the card is for {found}")
    if contract.kind != "fixed":
        # Version 10 of the variable cards, titled January 2025, prints that
        # year's network table, which the months it stayed in force into 2026
        # would be billed on.
        raise ExtractorError("Bolt: the older variable card is not read")
    month = _OLDER_MONTH_RE.search(text)
    if month is None:
        raise ExtractorError("Bolt: card month not found")
    if month.group(1) is not None:
        number = MONTH_NAMES.get(fold_accents(month.group(1)))
        if number is None:
            raise ExtractorError(f"Bolt: card month {month.group(1)!r} not understood")
        card_month = month_date(month.group(2), number, "Bolt")
    else:
        card_month = month_date(month.group(5), int(month.group(4)), "Bolt")
    price = _OLDER_PRICE_RE.search(text)
    fee = _FEE_RE.search(text)
    if price is None or fee is None:
        raise ExtractorError("Bolt: price or platform fee not found")
    dsos = read_dsos(
        text,
        _LABELS[region],
        _COLUMNS,
        supplier="Bolt",
        after="distribution et transport",
        before="Obligations de service publique",
    )
    require_region(dsos, region, "Bolt")
    excise = _older_tax_cell(text, r"Accise fédérale", region)
    if excise is None:
        raise ExtractorError("Bolt: no excise for the region")
    contribution = _older_tax_cell(text, r"Contribution sur l.énergie", region)
    connection_fee = 0.0
    if region == REGION_WALLONIA:
        fee_cell = _older_tax_cell(text, r"Redevance de raccordement", region)
        if fee_cell is None:
            raise ExtractorError("Bolt: Walloon connection fee not found")
        connection_fee = fee_cell / 100.0
    return SupplierSnapshot(
        supplier="bolt",
        contract=contract.contract_id,
        energy=FixedRates(
            price=to_float(price.group(1)) / 100.0, yearly_fixed_fee=to_float(fee.group(1)) * 12.0
        ),
        dsos=dsos,
        taxes=TaxOverlay(
            excise_bands=excise_bands(excise / 100.0, None),
            energy_contribution=(contribution or 0.0) / 100.0,
            connection_fee=connection_fee,
            osp_by_caliber=_osp(text) if region == REGION_BRUSSELS else None,
        ),
        source_url=source_url,
        publication_label=f"{card_month:%Y-%m}",
        valid_until=end_of_month(card_month.year, card_month.month),
        minimum_fee=minimum_fee(text),
    )


# ---- index values ------------------------------------------------------------

_HISTORY_KEY = '"priceHistory":'
# The last day of a month, in Belgium, on which the series' value for the
# month before can still move: October 2026 read 87,87 EUR/MWh on
# 1 November and 88,06 from the 2nd on.
_UNSETTLED_UNTIL_DAY = 2


def parse_index(listing: str, today: date, belgium: tzinfo) -> IndexTable:
    """The listing's monthly gas series in EUR/MWh, the months before
    ``today``'s only, ``today`` being Belgium's.

    The series sits in the page's data as {"date": ..., "price": ...} rows,
    each dated the first of its month at midnight in Belgium ("2026-08-31T
    22:00:00+00:00" is September) and priced in EUR/kWh. The dates are read
    in ``belgium`` rather than Home Assistant's zone, which west of Belgium
    would file every value a month early. The running month and the ones
    after hold forward values, not what was billed.

    On the first days of a month the value of the month just closed is not
    final yet (``_UNSETTLED_UNTIL_DAY``). It is filed beside the series
    (``stand_in_name``) until then, which bills it and keeps the month
    provisional.
    """
    start = listing.find(_HISTORY_KEY)
    if start < 0:
        raise ExtractorError("Bolt: the listing has no price history")
    try:
        history, _ = json.JSONDecoder().raw_decode(listing, start + len(_HISTORY_KEY))
    except ValueError as err:
        raise ExtractorError(f"Bolt: price history unreadable: {err}") from err
    rows = history.get("gas") if isinstance(history, dict) else None
    if not isinstance(rows, list):
        raise ExtractorError("Bolt: the price history has no gas series")
    current = f"{today:%Y-%m}"
    values: dict[str, float] = {}
    for row in rows:
        stamp = row.get("date") if isinstance(row, dict) else None
        price = finite_number(row.get("price")) if isinstance(row, dict) else None
        # In EUR/MWh, which a figure near the largest float no longer is.
        value = None if price is None else finite_number(price * 1000.0)
        if not isinstance(stamp, str) or value is None:
            raise ExtractorError(f"Bolt: unexpected gas price history row {row!r}")
        try:
            moment: datetime | None = datetime.fromisoformat(stamp)
        except ValueError:
            moment = None
        if moment is None or moment.tzinfo is None:
            raise ExtractorError(f"Bolt: unexpected gas price history date {stamp!r}")
        month = f"{moment.astimezone(belgium):%Y-%m}"
        if month < current:
            values[month] = value
    if not values:
        raise ExtractorError("Bolt: the gas price history holds no past month")
    table = {_INDEX: values}
    closed = f"{today.replace(day=1) - timedelta(days=1):%Y-%m}"
    if today.day <= _UNSETTLED_UNTIL_DAY and closed in values:
        table[stand_in_name(_INDEX)] = {closed: values.pop(closed)}
    return table


async def fetch_index(session: aiohttp.ClientSession) -> IndexTable:
    """The monthly means Bolt publishes for the months that are over in
    Belgium. East of it, Home Assistant's month turns first, while the
    series still holds the running month's forward value."""
    belgium = await belgium_zone("Bolt")
    listing = await fetch_text(session, _LISTING_URL)
    return parse_index(listing, dt_util.now(belgium).date(), belgium)


EXTRACTOR = SupplierExtractor(
    id="bolt",
    label="Bolt",
    contracts=tuple(
        Contract(id=c.contract_id, label=c.label, kind=c.kind, unranked=c.unranked)
        for c in _CONTRACTS
    ),
    fetch=fetch,
    probe=probe,
    fetch_for_month=fetch_for_month,
    fetch_on_day=fetch_on_day,
    fetch_index=fetch_index,
    sweep_cost_s=45.0,
)
