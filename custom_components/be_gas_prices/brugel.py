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

"""Brugel's published Brussels gas distribution tariffs.

Sibelga's regulated gas network charges are set by Brugel and published once
a year as one small PDF, "Grille tarifaire - Gaz / Distribution Gaz Année
<year>", stating "prix hors TVA", at

    https://brugel.brussels/publication/document/notype/<year-1>/fr/Tarif-distribution-Gaz-<year>.pdf

the name in lower case from 2027 on, "Tarif-distribution-gaz-2027.pdf". The
name in capitals is asked first, then the other where nothing is filed under
it.

2025, the first year of the 2025-2029 period, has no sheet of its own: it is
the first page of the period's grid, "Grille-tarifaire-2025-2029-Gaz.pdf",
whose later pages are the following years' figures as first planned, which
each year's own sheet replaces. Only the section headed "Année <year>" of
the text is read, up to its "Remarques générales".

Read for a custom Brussels entry that takes its network off the sheet
(:func:`cached_network`). Every row ends in one figure per tier, T1 to T5:
the fixed term of the network use ("X = EUR / an"), its rate per kWh ("Y =
EUR / kWh"), and below them the public service, regulatory balance, pension
and levy rates per kWh, which the cards add into each tier's rate. A
household reading its meter once a year pays the "Comptage YMR" term. The
yearly figures are marked indicative, the daily ones beside them being what
is billed, and are those every card prints.

The fixed term's row and each row per kWh are read off the cells after
their unit, by their place: a refund is printed with its minus sign and
subtracted, and a dash standing alone, as Brugel's electricity sheet prints
a tier a row does not charge, is a cell that charges nothing. A row printing
some tiers' cells and not all refuses the sheet, since its figures would be
billed to other tiers than their own. The "Comptage YMR" term is one figure
whatever the tier, printed under each tier that has a yearly reading, T1 to
T4 in 2026, and the first is read.

Nothing is kept over a restart. A year whose sheet is not served yet stands
on the latest earlier one held, and the tick reads the year before's while
it is not. Never raises: the caller is the coordinator tick.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from typing import Final

import aiohttp
from homeassistant.util import dt as dt_util

from .providers._messages import error_text
from .providers._parse import SIGN_CHARS, parse_sign, to_float
from .providers._pdf import fetch_pdf_bytes, is_not_filed_error, render_in_thread
from .providers._pdf_render import extract_pdf_text
from .providers.base import ExtractorError, SheetNetwork, stand_in_text

_LOGGER = logging.getLogger(__name__)

_URL: Final = (
    "https://brugel.brussels/publication/document/notype/{published}"
    "/fr/Tarif-distribution-{name}-{year}.pdf"
)
# 2026's sheet is filed under the first, 2027's under the second.
_NAMES: Final = ("Gaz", "gaz")
# 2024's sheet is published as page images and is not read: holding 2023's
# instead would have it stand in for 2024.
_IMAGES_YEAR: Final = 2024
# The years read off the period's grid, none having a sheet of its own.
_GRID_URLS: Final = {
    2025: "https://brugel.brussels/publication/document/notype/2024/fr/Grille-tarifaire-2025-2029-Gaz.pdf",
}
_YEAR_RE: Final = re.compile(r"\bAnnée\s+(\d{4})\b")
_REMARKS_RE: Final = re.compile(r"^\s*Remarques générales\b")
_TIMEOUT: Final = 30
_FAILURE_RETRY_S: Final = 6 * 3600
_PER_KWH: Final = "EUR / kWh"
# A figure starts where a number does, never after a digit or a dot inside
# one. Tried from every digit of a long run of thousands groups that no comma
# ends, the pattern took time growing with the square of the line: 80 kB
# took 86 s. Every figure the sheets print stands apart.
_NUMBER: Final = r"\d{1,3}(?:\.\d{3})*,\d+"
_FIGURE_RE: Final = re.compile(rf"(?<![\d.]){_NUMBER}")
# A tier's cell on the fixed term's row or a row per kWh: a figure with the
# sign printed against it, or a sign standing alone, the dash of a tier the
# row does not charge.
_CELL_RE: Final = re.compile(rf"(?<![\d.])([{SIGN_CHARS}]?)({_NUMBER})|(?<!\S)[{SIGN_CHARS}](?!\S)")
# T1 to T5, the cells the sheet's header, its fixed term's row and each of
# its rows per kWh print.
_TIERS: Final = 5
_FIXED_RE: Final = re.compile(r"X\s*=\s*EUR\s*/\s*an")
_RATE_RE: Final = re.compile(r"Y\s*=\s*EUR\s*/\s*kWh")
_METERING_RE: Final = re.compile(r"^\s*Comptage YMR\b.*EUR\s*/\s*an", re.IGNORECASE)
# Sized on a column read as another, not on what the network ought to cost.
_MAX_FIXED: Final = 1000.0
_MAX_KWH: Final = 0.2
_MAX_METERING: Final = 100.0

# year -> the network its sheet gives.
_held: dict[int, SheetNetwork] = {}
_failed_at: dict[int, datetime] = {}
_locks: dict[int, asyncio.Lock] = {}


def cached_network(year: int, *, stand_in: bool = True) -> SheetNetwork | None:
    """The year's network, else the latest earlier year's held, never a
    later one, or ``None`` before any sheet is read. Without ``stand_in``,
    the year's own sheet or ``None``."""
    if not stand_in:
        return _held.get(year)
    held = [held_year for held_year in _held if held_year <= year]
    return _held[max(held)] if held else None


async def ensure_network(session: aiohttp.ClientSession, year: int) -> None:
    """Read ``year``'s sheet unless it is held or failed lately, and the year
    before's while it is not served. A sheet served that gives no network is
    logged once a backoff, with the earlier year's that stands in, and so is
    one not served where the year before's is not held. Never raises."""
    unread: list[int] = []
    unfiled = False
    for wanted in (year, year - 1):
        if wanted in _held:
            break
        async with _locks.setdefault(wanted, asyncio.Lock()):
            if wanted in _held:
                break
            failed = _failed_at.get(wanted)
            if (
                failed is not None
                and (dt_util.utcnow() - failed).total_seconds() < _FAILURE_RETRY_S
            ):
                continue
            try:
                terms = await read_network(session, wanted)
                if terms is None:
                    unread.append(wanted)
            except (ExtractorError, aiohttp.ClientError, TimeoutError) as err:
                # A warning, since what stands in for it bills in silence,
                # unless none is filed for the year, as in its first days,
                # or it is the one known not to read.
                none_filed = is_not_filed_error(str(err))
                if wanted == year:
                    unfiled = none_filed
                expected = none_filed or wanted == _IMAGES_YEAR
                log = _LOGGER.debug if expected else _LOGGER.warning
                log("Brugel %d gas tariff sheet not read: %s", wanted, error_text(err))
                terms = None
            if terms is None:
                _failed_at[wanted] = dt_util.utcnow()
                continue
            _held[wanted] = terms
            break
    for wanted in unread:
        _LOGGER.warning(
            "Brugel serves a %d gas tariff sheet that gives no network, %s",
            wanted,
            stand_in_text(max((held for held in _held if held < wanted), default=None)),
        )
    if unfiled and not {year, year - 1} & _held.keys():
        # A year whose sheet is not out yet has the year before's.
        _LOGGER.warning(
            "Brugel serves no %d gas tariff sheet, %s",
            year,
            stand_in_text(max((held for held in _held if held < year), default=None)),
        )


async def read_network(session: aiohttp.ClientSession, year: int) -> SheetNetwork | None:
    """The year's network as its sheet gives it, or ``None`` where it does
    not read. Raises where the sheet is not served or is not a PDF."""
    text = await render_in_thread(extract_pdf_text, await _fetch_sheet(session, year))
    section = year_section(text, year)
    if section is None:
        return None
    # Off the event loop too: the text is the sheet's to make as long as it
    # likes.
    return await asyncio.to_thread(parse_network, section)


async def _fetch_sheet(session: aiohttp.ClientSession, year: int) -> bytes:
    """The year's sheet, under the first of its names something is filed
    under. Raises where none is, or on any other failure, which may pass and
    is not taken for the name being wrong."""
    if year in _GRID_URLS:
        return await fetch_pdf_bytes(session, _GRID_URLS[year], timeout=_TIMEOUT)
    *first, last = (_URL.format(published=year - 1, name=name, year=year) for name in _NAMES)
    for url in first:
        try:
            return await fetch_pdf_bytes(session, url, timeout=_TIMEOUT)
        except ExtractorError as err:
            if not is_not_filed_error(str(err)):
                raise
    return await fetch_pdf_bytes(session, last, timeout=_TIMEOUT)


def year_section(text: str, year: int) -> str | None:
    """The lines of ``text`` from the one headed "Année <year>" up to the
    next "Remarques générales" or year heading, or ``None`` where no line
    heads ``year``. A grid prints every year of its period one after the
    other, and its first page an empty copy of the table after the remarks."""
    lines = text.splitlines()
    start = next(
        (
            n
            for n, line in enumerate(lines)
            if (named := _YEAR_RE.search(line)) is not None and int(named.group(1)) == year
        ),
        None,
    )
    if start is None:
        return None
    end = next(
        (
            n
            for n in range(start + 1, len(lines))
            if _REMARKS_RE.search(lines[n]) or _YEAR_RE.search(lines[n])
        ),
        len(lines),
    )
    return "\n".join(lines[start:end])


def _cells(tail: str) -> list[float] | None:
    """What a row charges each tier, off what follows its unit: none for a
    row that prints nothing there, and ``None`` for one that prints some
    tiers' cells and not all, whose figures read by their place would be
    another tier's."""
    cells = [
        0.0 if cell[2] is None else parse_sign(cell[1]) * to_float(cell[2])
        for cell in _CELL_RE.finditer(tail)
    ]
    return cells if len(cells) in (0, _TIERS) else None


def parse_network(text: str) -> SheetNetwork | None:
    """The network a sheet's text gives a household on T1 or T2, or ``None``
    when a term is missing, no rate per kWh is printed below them, the fixed
    term's row or a row per kWh does not print every tier's cell or a figure
    is out of bounds."""
    fixed = rate = metering = None
    charges = [0.0, 0.0]
    seen_charge = False
    for line in text.splitlines():
        if (unit := _FIXED_RE.search(line)) is not None:
            fixed = _cells(line[unit.end() :])
            if not fixed:
                return None
        elif (unit := _RATE_RE.search(line)) is not None:
            rate = _cells(line[unit.end() :])
            if not rate:
                return None
        elif _METERING_RE.search(line):
            # One term whatever the tier: the first figure printed is it.
            metering = [
                float(f.replace(".", "").replace(",", ".")) for f in _FIGURE_RE.findall(line)
            ][:1]
        elif _PER_KWH in line and rate is not None:
            # A row that prints no figure, the regulatory balances in 2026,
            # charges nothing.
            cells = _cells(line.rpartition(_PER_KWH)[2])
            if cells is None:
                return None
            seen_charge = seen_charge or bool(cells)
            for tier, value in enumerate(cells[:2]):
                charges[tier] += value
    if fixed is None or rate is None or metering is None or len(metering) < 1 or not seen_charge:
        return None
    t1_kwh, t2_kwh = (value + charge for value, charge in zip(rate[:2], charges, strict=True))
    if not (
        0.0 < fixed[0] < _MAX_FIXED
        and 0.0 < fixed[1] < _MAX_FIXED
        and 0.0 < t2_kwh <= t1_kwh < _MAX_KWH
        and 0.0 < metering[0] < _MAX_METERING
    ):
        return None
    return SheetNetwork(
        t1_fixed=fixed[0],
        t1_proportional=t1_kwh,
        t2_fixed=fixed[1],
        t2_proportional=t2_kwh,
        metering_per_year=metering[0],
    )
