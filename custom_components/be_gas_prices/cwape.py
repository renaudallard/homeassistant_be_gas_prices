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

"""The CWaPE's approved Walloon gas distribution tariffs.

The CWaPE approves each Walloon gas operator's periodic tariffs and
publishes them year by year as a workbook and a PDF, "Tarifs périodiques de
distribution de gaz naturel - Prélèvement". Read for a custom Walloon entry
that takes its network off its operator's grid (:func:`cached_network`).

They are found through the documents service the CWaPE's tariff page is
built from (``/rest/documents``), which lists every document with its type,
its operator, the years it applies to and its file; the gas grids are type
203. The workbook is read, its first sheet being the household's. Each row
carries its market code: ``G140`` for the network use, whose "Fixe" row is
the fixed term a year and whose "gaz acheminé par conduites" row the rate per
kWh, then the public service (``G145``), levy (``G861``, ``G850``, ``G860``)
and regulatory balance (``G410``) rates per kWh, which the cards add into
each tier's rate. RESA's "supplément pour gaz porté" is billed only where
the gas is carried by road, and is left out. Wallonia bills no metering term
on gas, which the cards print as nothing.

A grid states the days it is valid. The one valid on a delivery month is
billed, else the latest that began before it, so from 1 January until the
year's grid is read the year before's stands in. A grid revised for the same
days is listed as a new document beside the first: the one whose document
the service numbered last is billed (on 2 December 2026 RESA's 2027 grid of
30 November 2026, node 7076, beside that of November 2024, node 6154). The
listing is read again every six hours, so a revision published during the
year is billed from then on; a workbook that gave no grid is not read again.
Nothing read is kept over a restart. Never raises: the caller is the
coordinator tick.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any, Final
from urllib.parse import unquote

import aiohttp
from homeassistant.util import dt as dt_util

from . import xlsx
from .const import DSO_ORES, DSO_RESA
from .providers._messages import error_text, shown_url
from .providers._pdf import fetch_bytes, fetch_text
from .providers.base import SheetNetwork, stand_in_text

_LOGGER = logging.getLogger(__name__)

_SITE: Final = "https://www.cwape.be"
_GRID_TYPE: Final = "203"
_LISTING_URL: Final = f"{_SITE}/rest/documents?_format=json&documents_types%5B%5D={_GRID_TYPE}"
# The CWaPE's id for each operator, and the name its files begin with, which
# is checked too: an id that came to mean another operator would otherwise
# bill its rates without a sign.
_OPERATORS: Final[Mapping[str, tuple[str, str]]] = {
    DSO_ORES: ("453", "ORES"),
    DSO_RESA: ("225", "RESA"),
}
_TIMEOUT: Final = 30
_FAILURE_RETRY_S: Final = 6 * 3600
# RESA's workbook unpacks to about 1 MB.
_MAX_UNPACKED_BYTES: Final = 8 * 1024 * 1024
_CODE_RE: Final = re.compile(r"G\d{3}")
_NETWORK_CODE: Final = "G140"
# The public service rate, which every grid prints and without which the
# rows below the network use did not read.
_SERVICE_CODE: Final = "G145"
_PER_YEAR: Final = "(EUR/an)"
_PER_KWH: Final = "(EUR/kWh)"
_PIPED: Final = "conduites"
_NODE_RE: Final = re.compile(r"\bnode-(\d{1,10})\b")
_PERIOD_RE: Final = re.compile(r"(\d{2})\.(\d{2})\.(\d{4})\s*(?:au|à)\s*(\d{2})\.(\d{2})\.(\d{4})")
# Sized on a column read as another, not on what the network ought to cost.
_MAX_FIXED: Final = 1000.0
_MAX_KWH: Final = 0.2


@dataclass(frozen=True, slots=True)
class GridNetwork:
    """One operator's network for a household as one approved grid gives
    it, the days the grid is valid, and the number the service gave its
    document, higher for a later one."""

    valid_from: date
    valid_to: date
    network: SheetNetwork
    revision: int = 0


@dataclass(frozen=True, slots=True)
class _Document:
    operator: str
    year: int
    url: str
    node: int = 0


# Each grid read, by its address, for the life of the process, and each
# workbook that gave none (the listing files RESA's 2028 electricity grid
# among the gas ones); one that could not be fetched, or came as something
# else than a workbook, is asked again after the backoff, and so is the
# listing.
_grids: dict[str, dict[str, GridNetwork]] = {}
_no_grid: set[str] = set()
_failed_at: dict[str, datetime] = {}
_listing: tuple[datetime, list[_Document]] | None = None
_locks: dict[str, asyncio.Lock] = {}


def cached_network(day: date, dso: str, *, stand_in: bool = True) -> SheetNetwork | None:
    """``dso``'s network on the grid valid on ``day``, else on the latest
    that began before it, never one that begins after, or ``None``. Without
    ``stand_in``, on the grid valid on ``day`` or ``None``."""
    held = valid_on(_grids.get(dso, {}).values(), day)
    if held is None or (not stand_in and day > held.valid_to):
        return None
    return held.network


def valid_on(held: Iterable[GridNetwork], day: date) -> GridNetwork | None:
    """The grid of ``held`` valid on ``day``, else the latest that began
    before it, or ``None``; of two that began the same day, the later
    document, and of one document whose file was replaced, the file read
    last."""
    started = [grid for grid in held if grid.valid_from <= day]
    valid = [grid for grid in started if day <= grid.valid_to]
    if not (valid or started):
        return None
    return max(reversed(valid or started), key=lambda grid: (grid.valid_from, grid.revision))


def _covers(dso: str, year: int) -> bool:
    """Whether every month of ``year`` has a grid of ``dso`` valid on its
    first day."""
    periods = [(grid.valid_from, grid.valid_to) for grid in _grids.get(dso, {}).values()]
    return all(
        any(start <= date(year, month, 1) <= end for start, end in periods)
        for month in range(1, 13)
    )


async def ensure_network(session: aiohttp.ClientSession, year: int, dso: str) -> None:
    """Read ``dso``'s grids for ``year`` that the listing names and are not
    held, and the year before's where those do not cover it, never raising.
    Nothing for a key that is not a Walloon gas operator. A workbook listed
    that gives no grid is logged once, and an operator listed for neither
    year once a backoff for each ``year``, with the grid that stands in.
    """
    operator = _OPERATORS.get(dso)
    if operator is None:
        return
    unread: list[int] = []
    async with _locks.setdefault("cwape", asyncio.Lock()):
        documents = await _listed(session)
        for wanted in (year, year - 1):
            if wanted != year and _covers(dso, year):
                break
            for doc in grid_documents(documents, wanted, operator):
                if doc.url in _grids.get(dso, {}) or doc.url in _no_grid:
                    continue
                if _backing_off(doc.url):
                    continue
                try:
                    grid = await read_grid(session, doc)
                    if grid is None:
                        unread.append(wanted)
                except Exception as err:  # the docstring promises no raise
                    # The address is the listing's own text and the error
                    # may quote a cell: neither goes to the log as sent.
                    _LOGGER.warning(
                        "CWaPE %s could not be read: %s", shown_url(doc.url), error_text(err)
                    )
                    # Not fetched, or a page in the workbook's place: asked
                    # again after the backoff.
                    _failed_at[doc.url] = dt_util.utcnow()
                    continue
                if grid is None:
                    _no_grid.add(doc.url)
                else:
                    _grids.setdefault(dso, {})[doc.url] = grid
        # What stands in bills in silence. An empty listing was told already,
        # and a year not listed yet has the year before's.
        unlisted = (
            bool(documents)
            and not _covers(dso, year)
            and not any(grid_documents(documents, near, operator) for near in (year, year - 1))
            and not _backing_off(f"{dso} {year}")
        )
        if unlisted:
            _failed_at[f"{dso} {year}"] = dt_util.utcnow()
    if unlisted:
        held = valid_on(_grids.get(dso, {}).values(), date(year, 1, 1))
        _LOGGER.warning(
            "The CWaPE lists no gas grid for %s of %d or %d, %s",
            dso,
            year,
            year - 1,
            stand_in_text(None if held is None else held.valid_from.year),
        )
    for wanted in unread:
        held = valid_on(_grids.get(dso, {}).values(), date(wanted, 1, 1))
        _LOGGER.warning(
            "The CWaPE lists a %d gas grid for %s that gives no network, %s",
            wanted,
            dso,
            stand_in_text(None if held is None else held.valid_from.year),
        )


def _backing_off(key: str) -> bool:
    failed = _failed_at.get(key)
    if failed is None:
        return False
    if (dt_util.utcnow() - failed).total_seconds() < _FAILURE_RETRY_S:
        return True
    del _failed_at[key]
    return False


def grid_documents(
    documents: Sequence[_Document], year: int, operator: tuple[str, str]
) -> list[_Document]:
    """The operator's grid workbooks listed for ``year``."""
    grd, name = operator
    return [
        doc
        for doc in documents
        if doc.operator == grd
        and doc.year == year
        and doc.url.lower().endswith(".xlsx")
        and _names(doc.url, name)
    ]


def _names(url: str, name: str) -> bool:
    """Whether the file ``url`` points at is named after operator ``name``."""
    file = unquote(url.rsplit("/", 1)[-1])
    return re.match(rf"{re.escape(name)}(?![A-Za-z])", file, re.IGNORECASE) is not None


async def _listed(session: aiohttp.ClientSession) -> list[_Document]:
    """Every gas grid the service lists, kept for the backoff, answered or
    not, so a CWaPE that does not answer costs one timeout per six hours."""
    global _listing
    now = dt_util.utcnow()
    if _listing is not None and (now - _listing[0]).total_seconds() < _FAILURE_RETRY_S:
        return _listing[1]
    try:
        documents = await read_listing(session)
    except Exception as err:  # the docstring promises no raise
        _LOGGER.warning("CWaPE document listing could not be read: %s", error_text(err))
        documents = []
    _listing = (now, documents)
    return documents


async def read_listing(session: aiohttp.ClientSession) -> list[_Document]:
    """Every gas grid the service lists, read now. Raises where it does not
    answer."""
    text = await fetch_text(session, _LISTING_URL, timeout=_TIMEOUT)
    return await asyncio.to_thread(parse_listing, text)


def parse_listing(text: str) -> list[_Document]:
    """The listing's gas grids that apply to one year, each with its
    operator, year, address and the number the service gave its
    document. Raises where there is none: an error answered as JSON would
    read as the CWaPE publishing no grid."""
    payload: Any = json.loads(text)
    documents: list[_Document] = []
    for item in payload if isinstance(payload, list) else ():
        if not isinstance(item, dict):
            continue
        kind, grd, years, path = (
            item.get(key)
            for key in (
                "field_document_type",
                "field_grd",
                "field_date_application",
                "field_file",
            )
        )
        if kind != _GRID_TYPE or not all(isinstance(f, str) for f in (grd, years, path)):
            continue
        span = re.fullmatch(r"(\d{4}) - (\d{4})", str(years).strip())
        if span is None or span[1] != span[2] or not str(path).startswith("/"):
            continue
        rendered = item.get("rendered_entity")
        node = _NODE_RE.search(rendered) if isinstance(rendered, str) else None
        documents.append(
            _Document(
                str(grd), int(span[1]), _SITE + str(path), 0 if node is None else int(node[1])
            )
        )
    if not documents:
        raise ValueError("it lists no gas grid")
    return documents


async def read_grids(
    session: aiohttp.ClientSession,
    documents: Sequence[_Document],
    year: int,
    dso: str,
) -> list[GridNetwork]:
    """``dso``'s grids listed for ``year`` that read, read now. Raises on a
    failed fetch, for the live check and the card archive to tell it from a
    grid that does not read; ``KeyError`` for a key that is not a Walloon gas
    operator."""
    grids: list[GridNetwork] = []
    for doc in grid_documents(documents, year, _OPERATORS[dso]):
        grid = await read_grid(session, doc)
        if grid is not None:
            grids.append(grid)
    return grids


async def read_grid(session: aiohttp.ClientSession, doc: _Document) -> GridNetwork | None:
    """What one grid gives, or ``None`` where it does not read. Raises on a
    failed fetch or a file that is not a workbook."""
    payload = await fetch_bytes(session, doc.url, timeout=_TIMEOUT)
    grid = await asyncio.to_thread(parse_grid, payload)
    return None if grid is None else replace(grid, revision=doc.node)


def parse_grid(payload: bytes) -> GridNetwork | None:
    """A household's network off an operator's grid workbook, or ``None``
    when the period, a term or the public service rate is missing, or a
    figure is out of bounds. Raises one of ``xlsx.UNREADABLE`` on a payload
    that is not a workbook; the caller logs it."""
    rows = xlsx.rows(payload, max_unpacked=_MAX_UNPACKED_BYTES)
    period = next(
        (found for row in rows for text in row.values() if (found := _PERIOD_RE.search(text))),
        None,
    )
    columns = next(
        (
            (t1, t2)
            for row in rows
            for t1 in (xlsx.column(row, "T1"),)
            for t2 in (xlsx.column(row, "T2"),)
            if t1 is not None and t2 is not None
        ),
        None,
    )
    if period is None or columns is None:
        return None
    fixed = rate = None
    charges = [0.0, 0.0]
    serviced = False
    for row in rows:
        texts = list(row.values())
        values = [xlsx.number(row.get(column, "")) for column in columns]
        if _NETWORK_CODE in texts:
            if _PER_YEAR in texts and xlsx.labelled(texts, "Fixe"):
                fixed = values
            elif _PER_KWH in texts and any(_PIPED in text for text in texts):
                rate = values
        elif _PER_KWH in texts and any(_CODE_RE.fullmatch(text) for text in texts):
            if None in values:
                return None
            serviced = serviced or _SERVICE_CODE in texts
            charges = [
                total + float(value or 0.0) for total, value in zip(charges, values, strict=True)
            ]
    if fixed is None or rate is None or None in fixed or None in rate or not serviced:
        return None
    t1_fixed, t2_fixed = (float(value or 0.0) for value in fixed)
    t1_kwh, t2_kwh = (
        float(value or 0.0) + charge for value, charge in zip(rate, charges, strict=True)
    )
    if not (
        0.0 < t1_fixed < _MAX_FIXED
        and 0.0 < t2_fixed < _MAX_FIXED
        and 0.0 < t2_kwh <= t1_kwh < _MAX_KWH
    ):
        return None
    day, month, year, end_day, end_month, end_year = (int(part) for part in period.groups())
    return GridNetwork(
        valid_from=date(year, month, day),
        valid_to=date(end_year, end_month, end_day),
        network=SheetNetwork(
            t1_fixed=round(t1_fixed, 2),
            t1_proportional=t1_kwh,
            t2_fixed=round(t2_fixed, 2),
            t2_proportional=t2_kwh,
            metering_per_year=0.0,
        ),
    )
