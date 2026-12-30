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

"""EnergyVision's document index: the later versions of a month's card.

Since its script of 25 November 2026 (``tariefkaarten-new.min.js``, v2.29)
https://www.energyvision.be/nl-be/tariefkaart finds a month's card through
a document index: the document ids and files of a snapshot built into the
script, and the ids after it, each ``/nl-be/document/<id>`` redirecting to
its file, asked eight at a time until twelve in a row answer nothing. A
card's file is ``EV-<MMYY>-<code>-<nl|fr>[-<N>[_<DD><MM>]][_<k>].pdf``:
``N`` a later version of the card, from 2, with the day of the month it is
sold from, and ``_k`` Drupal's re-upload suffix. Per month, product and
version the index keeps the newest document, one with a day over one
without, and the listing shows the highest version up from the first, one
with a day only from that day in the running month.

A later version can sit under a name with a day alone: November 2026's
second Flemish one-year fixed card is ``-2_1011_1.pdf``, and its base names
answer 404. The first version is found by its name
(``energyvision._first_uploads``); this module gives the later ones.

The index is held for the process and walked again at most once an hour,
from the last document it holds on, as the listing's own script keeps it in
the browser: two batches, sixteen HEAD requests, when nothing is new. The
script, whose snapshot moves when EnergyVision rebuilds it, is read again
once a day, and the documents after its snapshot walked again from it, so
one walked before follows a change of its file. The snapshot's own are
taken as the script gives them, as the listing takes them. A document that
fails is counted as missing, as the script counts it, and asked once more
at the walk's end; one failing again is passed over and asked again at
each walk after. A batch failing whole, or answered with pages in place of
files, fails the walk where the snapshot's last document does too, the site
not answering. The snapshot holds the
cards of the products the script lists alone, so the index accounts for
those alone, and the others are asked by name. The live check reads the
same index (scripts/energyvision_listing.py).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import NamedTuple
from urllib.parse import unquote

import aiohttp
from homeassistant.util import dt as dt_util
from yarl import URL

from ._messages import error_text, shown_url
from ._parse import NUMBER_START, QUOTE_RE, elements
from ._pdf import (
    checked_request,
    fetch_text,
    head_or_raise,
    is_missing_card_error,
    is_transient_fetch_error,
    memoise_text_fetches,
    on_site,
)
from ._validity import made_by
from .base import ExtractorError

_LOGGER = logging.getLogger(__name__)

SITE = "https://www.energyvision.be"
LISTING_URL = f"{SITE}/nl-be/tariefkaart"

# The page and the script are remote text: each pattern reads a stretch
# bounded or cut first, so none takes a time quadratic in either.
_SRC_RE = re.compile('src="')
_SCRIPT_RE = re.compile(r"/tariefkaarten[^/]*\.js")
_SNAPSHOT_RE = re.compile(r"docSnapshot:\{max:(\d{1,9}),files:\{")
_SNAPSHOT_FILE_RE = re.compile(NUMBER_START + r'(\d{1,9}):"([^"]+)"')
_SETTING_RE = '{name}:"?([^",}}]{{1,200}})"?[,}}]'
# The script's own pattern for a card's file.
NAME_RE = re.compile(
    r"/EV-(\d{2})(\d{2})-(.+)-(nl|fr)(?:-(\d+)(?:_(\d{2})(\d{2}))?)?(?:_(\d{1,2}))?\.pdf$"
)
# Where the files of the index sit: a path anywhere else is not a card.
_FILES = "/sites/default/files/"
# A path is remote text: a longer one is no card's, and the pattern reads
# the file name alone, its ".+" backtracking over a path that repeats "/EV-".
_MAX_PATH = 512
# The products the script lists, each with its code and language.
_PRODUCT_RE = re.compile(r'\{code:"([^"]+)",lang:"(nl|fr)"')
MAX_VERSION = 9
# The script asks eight ids at a time and stops after twelve misses in a
# row, or three thousand ids past where it started.
_BATCH = 8
_MAX_WALK = 3000
_TIMEOUT = 30
# How long the walk and the script are held, on the event loop's clock.
_WALK_TTL_S = 3600.0
_SCRIPT_TTL_S = 86400.0
# An index no walk has run to its end for this long is not served.
_STALE_S = 86400.0
# The zone a card's upload day is read in, whatever Home Assistant's is.
BELGIUM = "Europe/Brussels"


class Key(NamedTuple):
    """A card of the index: its month, product code, language and version."""

    month: str
    code: str
    lang: str
    version: int


@dataclass(frozen=True)
class Indexed:
    """A document of the index for a month, product and version."""

    path: str
    day: int | None
    doc: int


@dataclass(frozen=True)
class _Script:
    """What the listing's script gives: its snapshot and where to walk."""

    snapshot: Mapping[int, str]
    snapshot_max: int
    documents: str
    gap: int
    # The products whose cards the snapshot holds: the listing's own.
    products: frozenset[tuple[str, str]] = frozenset()


@dataclass
class _Held:
    """The index as last read: the script's snapshot and the documents
    walked after it, and when each was read. ``walked_at`` is set once a
    walk has run to its end, and the index is served only from then."""

    script: _Script | None = None
    walked: dict[int, str] = field(default_factory=dict)
    walked_to: int = 0
    # Documents that failed twice in the last walk, asked again at the next.
    skipped: frozenset[int] = frozenset()
    script_at: float | None = None
    walked_at: float | None = None
    # When that walk began, on the wall clock, for a day gone by.
    walked_on: datetime | None = None
    failed_at: float | None = None
    failure: str = ""
    lock: asyncio.Lock | None = None
    loop: asyncio.AbstractEventLoop | None = None

    def files(self) -> dict[int, str]:
        return {**({} if self.script is None else self.script.snapshot), **self.walked}


_HELD = _Held()
# The files a replay of a stored card gives the index in place of the site.
_GIVEN: ContextVar[dict[int, str] | None] = ContextVar("_GIVEN", default=None)


def forget() -> None:
    """Drop the index held, for a test."""
    global _HELD
    _HELD = _Held()


@contextmanager
def files_given(urls: Iterable[str]) -> Iterator[None]:
    """Inside this block the index holds the card files at ``urls`` on
    EnergyVision's site and nothing else, and asks the site for nothing:
    the card archive's replay of a stored row, whose texts are all it has,
    prices the row on the cards it was read from."""
    files = {
        n: path
        for n, url in enumerate(urls)
        if on_site(url, SITE) and (path := _card_path(URL(url).path)) is not None
    }
    token = _GIVEN.set(files)
    try:
        yield
    finally:
        _GIVEN.reset(token)


def _setting(script: str, name: str, default: str) -> str:
    found = re.search(_SETTING_RE.format(name=name), script)
    return default if found is None else found.group(1)


def _name(path: str) -> re.Match[str] | None:
    """The card name ``path`` ends in, read off its file name alone."""
    if len(path) > _MAX_PATH:
        return None
    return NAME_RE.search("/" + path.rpartition("/")[2])


def _card_path(path: str) -> str | None:
    """``path`` where it is a card's file, else None."""
    path = unquote(path)
    return path if path.startswith(_FILES) and _name(path) else None


async def _read_script(session: aiohttp.ClientSession) -> _Script:
    """The listing's script: its snapshot and settings."""
    # Read past any text memo the caller keeps: the index is held for the
    # process, and is no source of the card a caller is reading.
    with memoise_text_fetches({}):
        listing = await fetch_text(session, LISTING_URL, timeout=_TIMEOUT)
        linked = next(
            (
                src
                for _opened, src, _closed in elements(listing, _SRC_RE, QUOTE_RE, attributes=False)
                if _SCRIPT_RE.search(src[:_MAX_PATH])
            ),
            None,
        )
        if linked is None:
            raise ExtractorError(f"EnergyVision: no listing script linked from {LISTING_URL}")
        try:
            script_url = str(URL(LISTING_URL).join(URL(linked)))
        except ValueError as err:
            raise ExtractorError(
                f"EnergyVision: the listing script link does not read: {err}"
            ) from err
        if not on_site(script_url, SITE):
            raise ExtractorError("EnergyVision: the listing script is not on its site")
        script = await fetch_text(session, script_url, timeout=_TIMEOUT)
    snapshot = _SNAPSHOT_RE.search(script)
    end = -1 if snapshot is None else script.find("}}", snapshot.end())
    if snapshot is None or end < 0:
        raise ExtractorError("EnergyVision: the listing script holds no document snapshot")
    at = script.find("products:[")
    products = frozenset(_PRODUCT_RE.findall(script, at)) if at >= 0 else frozenset()
    if not products:
        raise ExtractorError("EnergyVision: the listing script lists no products")
    files_path = _setting(script, "filesPath", _FILES)
    if on_site(files_path, SITE):
        files_path = files_path.removeprefix(SITE)
    documents = _setting(script, "documentPath", "/nl-be/document/")
    gap = _setting(script, "documentGap", "12")
    listed = _SNAPSHOT_FILE_RE.findall(script, snapshot.end(), end)
    files = {
        int(doc): path for doc, rel in listed if (path := _card_path(files_path + rel)) is not None
    }
    if listed and not files:
        # Cards the snapshot holds and none read: a closed month would miss
        # its later versions held there alone.
        raise ExtractorError(f"EnergyVision: no card read off the snapshot under {files_path}")
    return _Script(
        snapshot=files,
        snapshot_max=int(snapshot.group(1)),
        documents=(
            SITE + documents
            if documents.startswith("/") and not documents.startswith("//")
            else f"{SITE}/nl-be/document/"
        ),
        gap=int(gap) if gap.isdigit() and 0 < int(gap) <= 100 else 12,
        products=products,
    )


async def _document(session: aiohttp.ClientSession, url: str) -> str | None:
    """The path of the file ``url`` redirects to, "" for a page or a document
    off EnergyVision's site, or None where nothing is filed there. Only a 404 or a 410 is
    nothing filed: any other failure raises, so a site that refuses or
    rate-limits the walk does not end it as if no document came after."""
    try:
        async with checked_request(session, url, timeout=_TIMEOUT, head=True) as resp:
            if resp.status in (404, 410):
                return None
            if resp.status >= 400:
                raise ExtractorError(f"HTTP {resp.status} fetching {shown_url(url)}")
            path = resp.url.path
            return path if on_site(str(resp.url), SITE) and path.startswith(_FILES) else ""
    except (aiohttp.ClientError, TimeoutError) as err:
        raise ExtractorError(f"network error fetching {shown_url(url)}: {error_text(err)}") from err


class _Walked(NamedTuple):
    """What a walk found: the cards' files by document, the last document
    found, and the documents passed over, failing twice."""

    walked: dict[int, str]
    last: int
    skipped: frozenset[int]


async def _ask(
    session: aiohttp.ClientSession, script: _Script, docs: Iterable[int]
) -> list[str | ExtractorError | None]:
    """Each document's answer (:func:`_document`), a failure as its error."""
    found = await asyncio.gather(
        *(_document(session, f"{script.documents}{n}") for n in docs), return_exceptions=True
    )
    answers: list[str | ExtractorError | None] = []
    for answer in found:
        if isinstance(answer, ExtractorError) or not isinstance(answer, BaseException):
            answers.append(answer)
        else:
            raise answer
    return answers


async def _walk(
    session: aiohttp.ClientSession, script: _Script, start: int, before: _Walked
) -> _Walked:
    """``before`` with the documents after ``start``, asked as the listing's
    script asks them, and those passed over before asked again.

    A batch failing whole fails the walk where the snapshot's last document
    fails too, the site not answering, and nothing is kept of it. Otherwise
    a document that fails is counted as nothing filed, as the script counts
    it, and asked once more at the walk's end; one failing again is passed
    over, and asked again at the next walk."""
    walked = dict(before.walked)
    failed: set[int] = set()

    async def ask_again(docs: list[int]) -> None:
        for at in range(0, len(docs), _BATCH):
            again = docs[at : at + _BATCH]
            for n, answer in zip(again, await _ask(session, script, again), strict=True):
                if isinstance(answer, ExtractorError):
                    failed.add(n)
                elif answer is not None and (card := _card_path(answer)) is not None:
                    walked[n] = card

    await ask_again(sorted(before.skipped))
    last = start
    doc = start + 1
    misses = 0
    # Three thousand past the snapshot, all walks together, as the script
    # bounds its own from the snapshot it holds.
    while misses < script.gap and doc - script.snapshot_max <= _MAX_WALK:
        batch = range(doc, doc + _BATCH)
        doc += _BATCH
        answers = await _ask(session, script, batch)
        errors = [answer for answer in answers if isinstance(answer, ExtractorError)]
        if "" in answers:
            # A site down may answer every address with one page.
            errors.append(
                ExtractorError(
                    f"network error fetching {shown_url(script.documents)}: a page, not a file"
                )
            )
        if not any(
            answer is None or (isinstance(answer, str) and answer) for answer in answers
        ) and (not await _answers(session, script)):
            # One that may pass, where there is one, says the site is down.
            raise next((e for e in errors if is_transient_fetch_error(str(e))), errors[0])
        for n, answer in zip(batch, answers, strict=True):
            if isinstance(answer, ExtractorError):
                failed.add(n)
                misses += 1
                continue
            if answer is None:
                misses += 1
                continue
            misses = 0
            last = n
            card = _card_path(answer)
            if card is not None:
                walked[n] = card
    retry = sorted(failed)
    failed.clear()
    await ask_again(retry)
    return _Walked(walked, last, frozenset(failed))


async def _answers(session: aiohttp.ClientSession, script: _Script) -> bool:
    """Whether the site answers for documents, asked of the snapshot's last:
    a batch failing whole while it does is a run of documents that fail, as
    unpublished drafts might, which the script passes over one by one."""
    try:
        return await _document(session, f"{script.documents}{script.snapshot_max}") != ""
    except ExtractorError:
        return False


def _served(held: _Held, now: float, after: datetime | None) -> dict[int, str]:
    """The files ``held`` gives, or ExtractorError where it is not to be
    served: no walk run to its end, or none for a day, raises the failure
    as it was, which says whether it may pass. For a day gone by, ending at
    ``after``, a walk that began after it must have run to its end."""
    if held.walked_at is None or now - held.walked_at >= _STALE_S:
        raise ExtractorError(held.failure or "EnergyVision: document index not read")
    if (
        after is not None
        and held.script is not None
        and (held.walked_on is None or held.walked_on < after)
    ):
        raise ExtractorError(
            f"network error fetching {held.script.documents}: "
            f"the document index not walked since {after:%Y-%m-%d %H:%M} UTC"
        )
    return held.files()


async def index_files(
    session: aiohttp.ClientSession, *, after: datetime | None = None
) -> dict[int, str]:
    """Every card file the listing's index holds, by document id, read
    again where it is due (:func:`_served` says when it raises instead).

    A read that fails leaves what was held, which is served for a day from
    the last walk run to its end, a read again asked an hour after the
    failure. Where the script cannot be read again its snapshot stands and
    the documents after it are walked on from the last found, so a listing
    page that fails does not leave the index as it was a day before, and
    so does a walk from a new script's snapshot that fails. ``after`` is
    the end of a day gone by, which is kept for good: the documents are
    walked again where the last walk to its end began before it."""
    if (given := _GIVEN.get()) is not None:
        return dict(given)
    held = _HELD
    loop = asyncio.get_running_loop()
    if held.lock is None or held.loop is not loop:
        held.lock, held.loop = asyncio.Lock(), loop
    async with held.lock:
        now = loop.time()
        # After a read that failed, the next waits as long as a walk does.
        if held.failed_at is not None and now - held.failed_at < _WALK_TTL_S:
            return _served(held, now, after)
        behind = (
            after is not None
            and after <= dt_util.utcnow()
            and (held.walked_on is None or held.walked_on < after)
        )
        try:
            # A version put up while the walk runs is no part of it.
            began = dt_util.utcnow()
            script, fresh, unread = held.script, None, None
            if script is None or held.script_at is None or now - held.script_at >= _SCRIPT_TTL_S:
                try:
                    fresh = await _read_script(session)
                except ExtractorError as err:
                    if script is None:
                        raise
                    unread = err
            walked = None
            if fresh is not None:
                # A new script: the documents after its snapshot from the start.
                start, before = fresh.snapshot_max, _Walked({}, 0, frozenset())
                try:
                    walked = await _walk(session, fresh, start, before)
                except ExtractorError as err:
                    if script is None:
                        raise
                    unread = err
                else:
                    held.script, held.script_at = fresh, now
            if (
                walked is None
                and script is not None
                and (held.walked_at is None or now - held.walked_at >= _WALK_TTL_S or behind)
            ):
                start = max(script.snapshot_max, held.walked_to)
                before = _Walked(held.walked, held.walked_to, held.skipped)
                walked = await _walk(session, script, start, before)
            if walked is not None:
                held.walked, held.walked_to, held.skipped = walked
                held.walked_at, held.walked_on = now, began
            if unread is not None:
                raise unread
        except ExtractorError as err:
            held.failed_at, held.failure = now, str(err)
            _LOGGER.debug("EnergyVision: document index not read: %s", err)
        else:
            held.failed_at = None
        return _served(held, now, after)


def _documents(files: Mapping[int, str]) -> dict[Key, list[Indexed]]:
    """Every document of ``files``, a path by document id, by month,
    product code, language and version. A day of another month than the
    card's is not one of its versions."""
    found: dict[Key, list[Indexed]] = {}
    for doc, path in files.items():
        name = _name(path)
        if name is None:
            continue
        month, year, code, lang, version, day, day_month, _upload = name.groups()
        if day is not None and int(day_month) != int(month):
            continue
        key = Key(f"20{year}-{month}", code, lang, int(version) if version else 1)
        found.setdefault(key, []).append(Indexed(path, int(day) if day else None, doc))
    return found


def _first_choice(indexed: Indexed) -> tuple[bool, int]:
    """The script's order: one with a day over one without, then newest."""
    return indexed.day is not None, indexed.doc


def build_index(files: Mapping[int, str]) -> dict[Key, Indexed]:
    """The index the script builds of ``files``, a path by document id: per
    month, product code, language and version, the newest document, one
    whose name carries a day over one without."""
    return {key: max(docs, key=_first_choice) for key, docs in _documents(files).items()}


def listed(
    index: Mapping[Key, Indexed], code: str, lang: str, month: date, today: date, first: int
) -> list[Indexed]:
    """The versions of ``month``'s card (a first of the month) the listing
    shows on ``today``, counted up from version ``first`` to the first that
    is missing or not in force, the lowest first: one with a day is in
    force from that day in its month, one without as soon as it is up. A
    month after today's has none."""
    found: list[Indexed] = []
    if month > today.replace(day=1):
        return found
    running = month == today.replace(day=1)
    for version in range(first, MAX_VERSION + 1):
        held = index.get(Key(f"{month:%Y-%m}", code, lang, version))
        if held is None or (running and held.day is not None and held.day > today.day):
            break
        found.append(held)
    return found


def covers(code: str, lang: str) -> bool:
    """Whether the index accounts for the cards of ``code`` in ``lang``: a
    product the listing's script lists, its snapshot holding the cards of
    those alone (on 19 December 2026 none of GGSG's, which the listing does
    not show), or any where the files came another way, a replay's row or
    no script held."""
    script = _HELD.script
    if _GIVEN.get() is not None or script is None:
        return True
    return (code, lang) in script.products


def indexed_as(code: str, token: str) -> tuple[str, str]:
    """The product code and language the index files a card of ``code``
    with file token ``token`` under: "GS1JVG-WAL" and "fr" for "WAL-fr"."""
    region, _, lang = token.rpartition("-")
    return (f"{code}-{region}" if region else code), lang


def indexed_url(indexed: Indexed) -> str:
    """The address of ``indexed``'s file."""
    return str(URL(SITE).with_path(indexed.path))


async def _made_by(session: aiohttp.ClientSession, docs: list[Indexed], day: date) -> str | None:
    """The address of the document of one version of ``day``'s month the
    listing showed on ``day``, or None where it showed none: of the uploads
    made by the end of ``day`` in Belgium, the script's first choice, and
    none where that one carries a day still to come, which the listing
    stops at. An upload after the month is no card of the month's. A HEAD
    that fails other than on a name not there raises, so a site that is
    down is not taken for a version not up."""
    belgium = await dt_util.async_get_time_zone(BELGIUM) or UTC
    for doc in sorted(docs, key=_first_choice, reverse=True):
        url = indexed_url(doc)
        try:
            modified = await head_or_raise(session, url)
        except ExtractorError as err:
            if not is_missing_card_error(str(err)):
                raise
            continue
        if not made_by([(url, modified)], day, belgium, or_earliest=False):
            continue
        if doc.day is not None and doc.day > day.day:
            return None
        return url
    return None


async def later_in_force(
    session: aiohttp.ClientSession,
    code: str,
    token: str,
    month: date,
    day: date,
    *,
    uploaded_by: bool,
    first_up: bool = True,
) -> list[str] | None:
    """The addresses of the versions of ``month``'s card (a first of the
    month) the listing shows over its first version on ``day``, the highest
    first, or None where the index is not read.

    Versions count up from the second to the first that is missing or not
    in force, as the listing counts them (:func:`listed`). With
    ``uploaded_by``, for a day gone by in ``day``'s month, a version is in
    force through its uploads made by the end of ``day`` in Belgium, the
    way a re-upload of a card is dated, each with a day only from that day
    (:func:`_made_by`), off an index walked after that end. Without, the
    versions the listing shows today. Either way, as its ``findMonth``
    counts them: where the first version is not ``first_up``, found by its
    name, the index's from the first where it holds one, and none where it
    does not. A replay of a stored row, which holds the row's own cards
    alone, takes the first as up where the row holds none.

    An index that cannot be read gives None, and the versions are asked by
    name as before the listing kept one; for a day gone by a failure that
    may pass raises instead, so the card kept for the day or the month is
    not one a dated name hid."""
    code, lang = indexed_as(code, token)
    if not covers(code, lang):
        # Not a product the listing shows: its snapshot holds none of its
        # cards, so the index is no account of them, and the versions are
        # asked by name. The index is read again where due, so a script
        # that comes to list it is seen, and its failure waited on by
        # nothing.
        with contextlib.suppress(ExtractorError):
            await index_files(session)
        if not covers(code, lang):
            return None
    after = None
    if uploaded_by:
        belgium = await dt_util.async_get_time_zone(BELGIUM) or UTC
        end = datetime.combine(day + timedelta(days=1), time(), belgium).astimezone(UTC)
        after = end if end <= dt_util.utcnow() else None
    try:
        files = await index_files(session, after=after)
    except ExtractorError as err:
        if uploaded_by and is_transient_fetch_error(str(err)):
            raise
        _LOGGER.debug("EnergyVision: document index not read: %s", err)
        return None
    if not covers(code, lang):
        # The script read for the first time or again, and the product not
        # one it lists.
        return None
    documents = _documents(files)
    first = 2
    if not first_up:
        if Key(f"{month:%Y-%m}", code, lang, 1) in documents:
            first = 1
        elif _GIVEN.get() is None:
            return []
    if not uploaded_by:
        index = build_index(files)
        return [
            indexed_url(held) for held in reversed(listed(index, code, lang, month, day, first))
        ]
    found: list[str] = []
    for version in range(first, MAX_VERSION + 1):
        docs = documents.get(Key(f"{month:%Y-%m}", code, lang, version))
        url = None if docs is None else await _made_by(session, docs, day)
        if url is None:
            break
        found.insert(0, url)
    return found
