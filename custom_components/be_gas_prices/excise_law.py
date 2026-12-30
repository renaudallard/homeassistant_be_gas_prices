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

"""The federal special excise on residential gas, read from the law.

Article 419, g), of the programme law of 27 December 2004 sets the excise a
household pays per MWh of gas, and Justel serves its consolidated text. Under
"consommation non professionnelle", "b) autres" prints one paragraph per
slice of the annual volume, up to 12 MWh and above it, each a rate followed
by the steps the law has already voted ("A partir du 1er janvier 2027: ..."),
so a step is billed in its own month without anyone editing a constant.
"a) client protégé résidentiel" prints the one rate a protected household
pays on every kWh, with its own steps. Beside each excise rate a slice prints
its energy contribution ("cotisation sur l'énergie"), zero in the wording of
1 August 2026 and in every step voted after it, which is read with the same
steps; the two slices have to agree on it, since a bill levies one.

The day the rate in force took effect is read off the amendment that wrote
it: Justel brackets every passage an amendment wrote and titles the bracket
with that amendment's entry into force, so the date is the one of the
innermost bracket around the rate. Article 420 §3/1 moves both slices every
quarter by a notice Justel does not consolidate: FPS Finance's excise tariff
lists those (tarbel.py) and is billed first, so what is read here bills a
quarter the tariff does not list yet, a year's voted step until its first
notice. The protected rate is not among the slices that article moves, so
the law's wording bills it from the day it dates, and FPS Finance's tariff
the months before.

What is read is held for the process, the law read again daily, and kept in
every entry's store so a restart without the network still knows it. A later
amendment that rewrites the article drops the steps before it from the text,
so the steps held from an earlier read are kept up to the first day the new
text dates.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from datetime import date, datetime
from html import unescape
from itertools import pairwise
from typing import Any, Final

import aiohttp
from homeassistant.util import dt as dt_util

from .const import EXCISE_BAND_KWH, EXCISE_LAW_URL, GAS_EXCISE_KNOWN_UNTIL
from .providers._messages import shown_text
from .providers._parse import strip_tags, sub_closed
from .providers._pdf import MONTH_NAMES, fetch_text
from .providers.base import ExtractorError

_LOGGER = logging.getLogger(__name__)

_REFRESH_S: Final = 24 * 3600
_FAILURE_RETRY_S: Final = 6 * 3600
# A rate past this is a misread, a unit slipped by ten, not a rate: the
# highest step the law has voted is under 0,015 EUR/kWh.
_MAX_EUR_PER_KWH: Final = 0.05

# (first day, EUR/kWh excluding VAT up to the band, above it), ascending.
type Step = tuple[date, float, float]

# The page is remote text, and re holds the GIL while it matches: nothing
# here may scan to the end of the page from every place a pattern could
# start, as a lazy pattern spanning the article did from every copy of its
# anchor that no end followed (16,7 s over 112 kB). The article runs from its
# anchor to the first of the next articles' anchors, found with str.find.
_ARTICLE: Final = "NAME='Art.419'"
_NEXT_ARTICLES: Final = ("NAME='Art.419bis'", "NAME='Art.420'")
# An amendment's bracket, opening and closing, each followed by a title up
# to "</sup>". The opening's names the amendment:
# <L 2026-05-30/01, art. 38, 071; En vigueur : 01-08-2026>. Each pattern
# takes in the whole title, substituted up to the last "</sup>" only
# (sub_closed), and the entry into force is looked for in the title after:
# asking for it inside the pattern tried every opening within a title that
# gives none, in time growing with the cube of the page.
_TITLE_END: Final = "</sup>"
_BRACKET_OPEN_RE = re.compile(r"\[<sup>((?:(?!</sup>).)*)</sup>", re.S)
_BRACKET_CLOSE_RE = re.compile(r"\]<sup>(?:(?!</sup>).)*</sup>", re.S)
_IN_FORCE_RE = re.compile(r"En vigueur\s*:\s*(\d{2})-(\d{2})-(\d{4})")
_OPEN = "\x01"
_CLOSE = "\x02"

_GAS = "gaz naturel relevant des codes NC 2711 11 00 et 2711 21 00"
# The paragraph after the gas one.
_COAL = "houille, coke et lignite"
_HOUSEHOLD_RE = re.compile(r"consommation non[- ]professionnelle\s*:")
# Its rate follows the first colon after it, found with str.find: a pattern
# running on to that colon ran to the end of the text from every copy of the
# label that no colon followed.
_PROTECTED_RE = re.compile(r"a[.)]\s*client protégé résidentiel")
_OTHERS_RE = re.compile(r"b[.)]\s*autres\s*:")
_LOW_RE = re.compile(r"pour la tranche de 0 à ([\d.]+) MWh\s*:")
_HIGH_RE = re.compile(r"pour la tranche à partir de ([\d.]+) MWh\s*:")
_STEP_RE = re.compile(r"A partir du (1er|\d{1,2}) (" + "|".join(MONTH_NAMES) + r") (\d{4})\s*:")
_EXCISE_RE = re.compile(r"droit d['’]accise\s*:\s*([\d.,]+)\s*euros?\s+par\s+MWh")
_SPECIAL_RE = re.compile(r"droit d['’]accise spécial\s*:\s*([\d.,]+)\s*euros?\s+par\s+MWh")
_CONTRIBUTION_RE = re.compile(r"cotisation sur l['’]énergie\s*:\s*([\d.,]+)\s*euros?\s+par\s+MWh")

_HELD: list[Step] = []
# (first day, EUR/kWh excluding VAT), ascending: the protected rate, and the
# household energy contribution.
_PROTECTED_HELD: list[tuple[date, float]] = []
_CONTRIBUTION_HELD: list[tuple[date, float]] = []
_fetched_at: datetime | None = None
_failed_at: datetime | None = None


class ExciseLawError(ExtractorError):
    """The page could not be read as article 419."""


def _number(raw: str) -> float:
    return float(raw.replace(".", "").replace(",", "."))


def _rate(chunk: str) -> float:
    """The ordinary plus the special excise one paragraph sets, EUR/kWh."""
    ordinary = _EXCISE_RE.findall(chunk)
    special = _SPECIAL_RE.findall(chunk)
    if len(ordinary) != 1 or len(special) != 1:
        raise ExciseLawError("no single excise rate")
    rate = (_number(ordinary[0]) + _number(special[0])) / 1000.0
    if not 0.0 <= rate < _MAX_EUR_PER_KWH:
        raise ExciseLawError(f"implausible excise {rate} EUR/kWh")
    return rate


def _contribution_rate(chunk: str) -> float:
    """The energy contribution one paragraph sets, EUR/kWh."""
    found = _CONTRIBUTION_RE.findall(chunk)
    if len(found) != 1:
        raise ExciseLawError("no single energy contribution")
    rate = _number(found[0]) / 1000.0
    if not 0.0 <= rate < _MAX_EUR_PER_KWH:
        raise ExciseLawError(f"implausible energy contribution {rate} EUR/kWh")
    return rate


def _amendment(text: str, at: int) -> date:
    """The entry into force of the innermost amendment around ``at``."""
    stack: list[str] = []
    for pos in range(at):
        if text[pos] == _OPEN:
            stack.append(text[pos + 1 : pos + 11])
        elif text[pos] == _CLOSE and stack:
            stack.pop()
    if not stack:
        raise ExciseLawError("no entry into force around the rate")
    day, month, year = stack[-1].split("-")
    return date(int(year), int(month), int(day))


def _steps(
    text: str, start: int, end: int, rate: Callable[[str], float] = _rate
) -> list[tuple[date, float]]:
    """The rate set between ``start`` and ``end`` and the steps after it, the
    excise unless ``rate`` reads another figure off each paragraph."""
    chunk = text[start:end]
    heads = list(_STEP_RE.finditer(chunk))
    bounds = [0, *(m.start() for m in heads), len(chunk)]
    # Dated where the rate itself is printed: an amendment that rewrites only
    # the rate opens its bracket after the label.
    special = _SPECIAL_RE.search(chunk, 0, bounds[1])
    if special is None:
        raise ExciseLawError("no special excise")
    out = [(_amendment(text, start + special.start()), rate(chunk[: bounds[1]]))]
    for i, head in enumerate(heads):
        day, month, year = head.groups()
        when = date(int(year), MONTH_NAMES[month], 1 if day == "1er" else int(day))
        out.append((when, rate(chunk[head.end() : bounds[i + 2]])))
    if not all(a[0] < b[0] for a, b in pairwise(out)):
        raise ExciseLawError("steps out of order")
    return out


def parse(page: str) -> tuple[Step, ...]:
    """The household excise article 419 sets for the two slices, with their
    steps.

    Raises :class:`ExciseLawError` on anything that is not the article as
    expected, rather than reading half of it: that includes a band other
    than the one the pricing slices the year at, and a date the calendar
    does not have or a number that does not convert, which would otherwise
    escape the backoff in :func:`ensure_excise_law` as ValueError.
    """
    try:
        return _parse(page)
    except (ValueError, OverflowError) as err:
        raise ExciseLawError(f"unreadable article: {err}") from err


def parse_protected(page: str) -> tuple[tuple[date, float], ...]:
    """The protected residential customer's excise article 419 sets, with
    its steps, as (first day, EUR/kWh excluding VAT). Raises like
    :func:`parse`."""
    try:
        text, household, others, _rates, _end = _household(page)
        label = _PROTECTED_RE.search(text, household, others)
        colon = -1 if label is None else text.find(":", label.end(), others)
        if colon < 0:
            raise ExciseLawError("no protected customer rate")
        return tuple(_steps(text, colon + 1, others))
    except (ValueError, OverflowError) as err:
        raise ExciseLawError(f"unreadable article: {err}") from err


def _article(page: str) -> str | None:
    """What article 419 prints up to the next article, or None."""
    start = page.find(_ARTICLE)
    if start < 0:
        return None
    start += len(_ARTICLE)
    ends = [end for end in (page.find(name, start) for name in _NEXT_ARTICLES) if end >= 0]
    return page[start : min(ends)] if ends else None


def _in_force(bracket: re.Match[str]) -> str:
    """An amendment's opening bracket as marked: _OPEN and the entry into
    force its title gives, or the bracket as it is when it gives none."""
    found = _IN_FORCE_RE.search(bracket[1])
    return bracket[0] if found is None else f"{_OPEN}{found[1]}-{found[2]}-{found[3]} "


def _household(page: str) -> tuple[str, int, int, int, int]:
    """The article as plain text with its amendments marked, where its
    household rates begin, where "b) autres" begins and where its rates do,
    and where the gas paragraph ends."""
    article = _article(page)
    if article is None:
        raise ExciseLawError("article 419 not found")
    marked = sub_closed(_BRACKET_CLOSE_RE, _CLOSE, article, _TITLE_END)
    marked = sub_closed(_BRACKET_OPEN_RE, _in_force, marked, _TITLE_END)
    text = " ".join(unescape(strip_tags(marked)).split())
    start = text.find(_GAS)
    end = text.find(_COAL, start)
    if start < 0 or end < 0:
        raise ExciseLawError("no natural gas paragraph")
    household = _HOUSEHOLD_RE.search(text, start, end)
    if household is None:
        raise ExciseLawError("no non-professional consumption")
    others = _OTHERS_RE.search(text, household.end(), end)
    if others is None:
        raise ExciseLawError("no household rate")
    return text, household.end(), others.start(), others.end(), end


def parse_contribution(page: str) -> tuple[tuple[date, float], ...]:
    """The household energy contribution article 419 sets beside the
    excise, with its steps, as (first day, EUR/kWh excluding VAT). Raises
    like :func:`parse`, and when the two slices levy different ones."""
    try:
        text, low, high, end = _slices(page)
        lows = _steps(text, low.end(), high.start(), _contribution_rate)
        highs = _steps(text, high.end(), end, _contribution_rate)
    except (ValueError, OverflowError) as err:
        raise ExciseLawError(f"unreadable article: {err}") from err
    if lows != highs:
        raise ExciseLawError("the two slices levy different energy contributions")
    return tuple(lows)


def _slices(page: str) -> tuple[str, re.Match[str], re.Match[str], int]:
    """The article as :func:`_household` gives it, the labels of the two
    household slices, and where the gas paragraph ends."""
    text, _household_at, _others_at, others, end = _household(page)
    low = _LOW_RE.search(text, others, end)
    high = _HIGH_RE.search(text, others, end)
    if low is None or high is None or high.start() < low.end():
        raise ExciseLawError("no two slices")
    band = EXCISE_BAND_KWH / 1000.0
    if _number(low[1]) != band or _number(high[1]) != band:
        raise ExciseLawError(f"slices at {low[1]} and {high[1]} MWh, not {band:g}")
    return text, low, high, end


def _parse(page: str) -> tuple[Step, ...]:
    text, low, high, end = _slices(page)
    lows = _steps(text, low.end(), high.start())
    highs = _steps(text, high.end(), end)
    if [when for when, _rate in lows] != [when for when, _rate in highs]:
        raise ExciseLawError("the two slices step on different days")
    return tuple((when, a, b) for (when, a), (_when, b) in zip(lows, highs, strict=True))


def excise_for(month: date) -> tuple[float, float] | None:
    """The two slices' excise in force on ``month``'s first day, EUR/kWh
    excluding VAT, or ``None`` before the first step held."""
    first = month.replace(day=1)
    rates = None
    for when, low, high in _HELD:
        if when > first:
            break
        rates = (low, high)
    return rates


def contribution_for(month: date) -> float | None:
    """The household energy contribution in force on ``month``'s first day,
    EUR/kWh excluding VAT, or ``None`` before the first step held: the
    months before the wording in force, which FPS Finance's tariff gives
    (tarbel.py)."""
    first = month.replace(day=1)
    rate = None
    for when, value in _CONTRIBUTION_HELD:
        if when > first:
            break
        rate = value
    return rate


def protected_excise_for(month: date) -> float | None:
    """The protected residential customer's excise in force on ``month``'s
    first day, EUR/kWh excluding VAT, or ``None`` before the first step
    held: the months before the wording in force, which FPS Finance's tariff
    gives (tarbel.py)."""
    first = month.replace(day=1)
    rate = None
    for when, value in _PROTECTED_HELD:
        if when > first:
            break
        rate = value
    return rate


def hold(steps: tuple[Step, ...]) -> None:
    """Hold ``steps`` from the first day they date on, keeping the steps
    held from before that day."""
    if not steps:
        return
    _HELD[:] = [step for step in _HELD if step[0] < steps[0][0]] + list(steps)


def hold_protected(steps: tuple[tuple[date, float], ...]) -> None:
    """:func:`hold` for the protected rate."""
    if not steps:
        return
    _PROTECTED_HELD[:] = [step for step in _PROTECTED_HELD if step[0] < steps[0][0]] + list(steps)


def hold_contribution(steps: tuple[tuple[date, float], ...]) -> None:
    """:func:`hold` for the energy contribution."""
    if not steps:
        return
    _CONTRIBUTION_HELD[:] = [step for step in _CONTRIBUTION_HELD if step[0] < steps[0][0]] + list(
        steps
    )


def _stored(rows: Any) -> tuple[Step, ...]:
    out: list[Step] = []
    if not isinstance(rows, list):
        return ()
    for row in rows:
        try:
            step = (date.fromisoformat(row[0]), float(row[1]), float(row[2]))
        except (TypeError, ValueError, IndexError, KeyError):
            return ()
        if not all(0.0 <= rate < _MAX_EUR_PER_KWH for rate in step[1:]):
            return ()
        out.append(step)
    return tuple(out) if all(a[0] < b[0] for a, b in pairwise(out)) else ()


def _stored_protected(rows: Any) -> tuple[tuple[date, float], ...]:
    out: list[tuple[date, float]] = []
    if not isinstance(rows, list):
        return ()
    for row in rows:
        try:
            step = (date.fromisoformat(row[0]), float(row[1]))
        except (TypeError, ValueError, IndexError, KeyError):
            return ()
        if not 0.0 <= step[1] < _MAX_EUR_PER_KWH:
            return ()
        out.append(step)
    return tuple(out) if all(a[0] < b[0] for a, b in pairwise(out)) else ()


def restore(rows: Any) -> None:
    """Hold the steps an entry's store kept, when nothing is held yet.

    Several entries restore their own copy at start-up and one of them may
    already have read the law, so a stored copy never replaces it.
    """
    steps = _stored(rows)
    if steps and not _HELD:
        _HELD[:] = steps


def restore_protected(rows: Any) -> None:
    """:func:`restore` for the protected rate."""
    steps = _stored_protected(rows)
    if steps and not _PROTECTED_HELD:
        _PROTECTED_HELD[:] = steps


def restore_contribution(rows: Any) -> None:
    """:func:`restore` for the energy contribution, stored as the protected
    rate is."""
    steps = _stored_protected(rows)
    if steps and not _CONTRIBUTION_HELD:
        _CONTRIBUTION_HELD[:] = steps


def held_table() -> list[list[Any]]:
    """What is held, in the shape :func:`restore` reads, for an entry's store."""
    return [[when.isoformat(), low, high] for when, low, high in _HELD]


def protected_held_table() -> list[list[Any]]:
    """What is held of the protected rate, in the shape
    :func:`restore_protected` reads."""
    return [[when.isoformat(), rate] for when, rate in _PROTECTED_HELD]


def contribution_held_table() -> list[list[Any]]:
    """What is held of the energy contribution, in the shape
    :func:`restore_contribution` reads."""
    return [[when.isoformat(), rate] for when, rate in _CONTRIBUTION_HELD]


async def ensure_excise_law(session: aiohttp.ClientSession) -> None:
    """Read the law once a day.

    A failure keeps what is held and is retried after ``_FAILURE_RETRY_S``;
    nothing here raises, since the caller is the coordinator tick.
    """
    global _fetched_at, _failed_at
    now = dt_util.utcnow()
    if _fetched_at is not None and (now - _fetched_at).total_seconds() < _REFRESH_S:
        return
    if _failed_at is not None and (now - _failed_at).total_seconds() < _FAILURE_RETRY_S:
        return
    try:
        page = await fetch_text(session, EXCISE_LAW_URL, timeout=15)
        # Read off the event loop: the readers take time linear in the page,
        # which is still seconds on a Raspberry Pi for a page of a few MiB.
        steps = await asyncio.to_thread(parse, page)
    except ExciseLawError as err:
        # The page came back and is not the article: a layout change, or
        # another page of the site served instead of the law.
        _LOGGER.warning("The gas excise law could not be read: %s", shown_text(str(err)))
        _failed_at = now
        return
    except ExtractorError as err:
        # With nothing held, a month neither FPS Finance's tariff nor the
        # table in const.py gives is billed the excise its card prints, which
        # a stale card gets wrong, so say so once per retry. A held copy goes
        # on billing the law.
        log = _LOGGER.debug if _HELD else _LOGGER.warning
        log(
            "The gas excise law could not be fetched from Justel, so a month from "
            "%d-%02d on that FPS Finance's tariff does not list is billed its card's "
            "own excise: %s",
            *GAS_EXCISE_KNOWN_UNTIL,
            err,
        )
        _failed_at = now
        return
    hold(steps)
    try:
        hold_protected(await asyncio.to_thread(parse_protected, page))
    except ExciseLawError as err:
        # Only the social tariff bills it, and FPS Finance's tariff still
        # gives the months it lists: the household rates stay read.
        _LOGGER.warning(
            "The protected customer's gas excise could not be read: %s", shown_text(str(err))
        )
    try:
        hold_contribution(await asyncio.to_thread(parse_contribution, page))
    except ExciseLawError as err:
        # FPS Finance's tariff gives the months it lists, and const.py the
        # rest: the excise stays read.
        _LOGGER.warning(
            "The gas energy contribution could not be read from the law: %s", shown_text(str(err))
        )
    _fetched_at = now
    _failed_at = None
