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

"""The card a past month was billed on.

A month is priced on the card published for it: the project's card archive
(be_price_cards, written daily by the archive workflow), then the supplier's
own archive where it keeps one, then nothing, which leaves the caller to
stand in the current card and say so. A closed month's answer never changes,
so it is kept for good, absent answers included for a day; a failure that
may recover is not kept at all.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, Literal, NamedTuple

import aiohttp
from homeassistant.util import dt as dt_util

from .const import CARD_ARCHIVE_URL
from .providers._messages import error_text
from .providers._pdf import (
    checked_request,
    guarded,
    is_transient_fetch_error,
    read_capped,
)
from .providers.base import (
    CardNotReadableError,
    ExtractorError,
    SupplierExtractor,
    SupplierSnapshot,
)
from .snapshot_codec import SnapshotDecodeError, snapshot_from_json, snapshot_to_json

_LOGGER = logging.getLogger(__name__)

# How long a month nobody holds is remembered as absent before it is asked
# again: the archive can capture a month late, and a supplier can reissue.
_ABSENT_TTL = timedelta(days=1)

# A row is a few kB: the largest of the 3,037 the archive held on 5 November
# 2026 was 4 kB. One past this is refused as it streams rather than parsed
# on the event loop.
_ROW_LIMIT = 256 * 1024

CardSource = Literal["supplier", "archive"]


@dataclass(frozen=True)
class MonthCard:
    """A month's card and where it came from, or an absent month. A card
    with no source is one the entry, or an earlier contract of it, was
    priced on (``keep``)."""

    snapshot: SupplierSnapshot | None
    source: CardSource | None
    fetched_at: datetime
    # Stored by another release, which may have read the card worse: read
    # again once, and kept when no card is found any more.
    reread: bool = False


class ArchiveUnavailable(Exception):
    """GitHub did not answer, or not with a row; the month may well be there."""


class NoArchivedRow(ArchiveUnavailable):
    """GitHub answered with something that is no row, as a page in its place
    or one cut short. That says nothing of the other months' rows."""


class ArchivedRow(NamedTuple):
    """The card archive's row for one month."""

    snapshot: SupplierSnapshot
    # Read off page images, with the archive's OCR engine.
    read_by_ocr: bool
    # The day the archive read the card, moved on when it or its reader
    # changed. A replay of the stored text keeps it.
    seen_on: date | None = None


# The addresses that answered with no row and were told, each asked for again
# at every tick: once, until a row is read there.
_NO_ROW_TOLD: set[str] = set()


def _no_row(url: str, reason: str) -> NoArchivedRow:
    """The error for an answer that is no row, as a proxy's page may stand in
    the place of every one for good."""
    log = _LOGGER.debug if url in _NO_ROW_TOLD else _LOGGER.warning
    log("card archive row %s not read: %s", url, reason)
    _NO_ROW_TOLD.add(url)
    return NoArchivedRow(f"no card archive row at {url}: {reason}")


async def fetch_archived_card(
    session: aiohttp.ClientSession,
    supplier: str,
    contract: str,
    region: str,
    month: str,
) -> SupplierSnapshot | None:
    """The card archive's row for one month, or None where it holds none."""
    row = await fetch_archived_row(session, supplier, contract, region, month)
    return None if row is None else row.snapshot


async def fetch_archived_row(
    session: aiohttp.ClientSession,
    supplier: str,
    contract: str,
    region: str,
    month: str,
) -> ArchivedRow | None:
    """The card archive's row for one month, or None where it holds none this
    release reads. Raises ArchiveUnavailable where GitHub does not answer,
    NoArchivedRow where the answer is no row at all."""
    url = f"{CARD_ARCHIVE_URL}/{supplier}/{contract}/{region}/{month}.json"
    try:
        async with checked_request(session, url, timeout=20) as resp:
            if resp.status == 404:
                return None
            if resp.status >= 400:
                raise ArchiveUnavailable(f"HTTP {resp.status} fetching {url}")
            blob = json.loads(await read_capped(resp, url, _ROW_LIMIT))
    except (aiohttp.ClientError, TimeoutError) as err:
        raise ArchiveUnavailable(f"network error fetching {url}: {error_text(err)}") from err
    except (ExtractorError, ValueError, RecursionError) as err:
        # RecursionError: a row nested deeper than the JSON decoder's stack.
        raise _no_row(url, str(err)) from err
    if not isinstance(blob, dict) or "schema" not in blob:
        raise _no_row(url, "it holds no card")
    _NO_ROW_TOLD.discard(url)
    try:
        snapshot = snapshot_from_json(blob)
    except (SnapshotDecodeError, RecursionError) as err:
        # RecursionError: the decoder reads nesting the codec cannot quote.
        _LOGGER.debug("card archive row %s unreadable: %s", url, err)
        return None
    if (snapshot.supplier, snapshot.contract) != (supplier, contract):
        return None
    if snapshot.valid_until is not None and f"{snapshot.valid_until:%Y-%m}" != month:
        # Another month's card, which a later date would keep in place of
        # every card after it.
        _LOGGER.debug("card archive row %s ends on %s", url, snapshot.valid_until)
        return None
    sources = blob.get("_sources")
    read_by_ocr = isinstance(sources, list) and any(
        isinstance(source, dict) and source.get("ocr") for source in sources
    )
    try:
        seen_on = date.fromisoformat(blob["_seen_on"])
    except (KeyError, TypeError, ValueError):
        seen_on = None
    return ArchivedRow(snapshot, read_by_ocr, seen_on)


CurrentSource = Literal["live", "ocr", "archive"]


async def current_card(
    session: aiohttp.ClientSession,
    extractor: SupplierExtractor,
    contract: str,
    region: str,
    month: str,
    *,
    use_archive: bool,
) -> tuple[SupplierSnapshot, CurrentSource]:
    """The card a contract is priced on for ``month``, the running one, and
    where it came from.

    The supplier's own card where it can be read. A card published as page
    images leaves no reader here anything to read, and then the card
    archive's row for the month stands in: the archive reads such a card
    with an OCR engine every day and files the reading as an ordinary row,
    leaving out every line on which the engine refused a mark, so a figure
    in the row was read whole. Raises the fetch's error where there is no
    such row, or the entry keeps the archive out.

    A card put up before its month began (OCTA+'s, on the last day of the
    month before) is not yet in force: the running month's own card, from
    the supplier's archive or, for a supplier that keeps none (Dots), the
    card archive, stands in where it has one. An archive that fails to
    answer raises, so the card is asked for again, rather than the month
    being priced on the next one's.
    """
    try:
        snapshot = await guarded(extractor.label, extractor.fetch(session, contract, region))
    except CardNotReadableError as err:
        if not use_archive:
            raise
        try:
            row = await fetch_archived_row(session, extractor.id, contract, region, month)
        except ArchiveUnavailable as unavailable:
            _LOGGER.debug("card archive unavailable: %s", unavailable)
            row = None
        if row is None:
            raise err from None
        return row.snapshot, "ocr" if row.read_by_ocr else "archive"
    if snapshot.valid_until is None or f"{snapshot.valid_until:%Y-%m}" <= month:
        return snapshot, "live"
    running: SupplierSnapshot | None = None
    source: CurrentSource = "live"
    if extractor.fetch_for_month is not None:
        year, number = (int(part) for part in month.split("-"))
        try:
            running = await guarded(
                extractor.label,
                extractor.fetch_for_month(session, contract, region, date(year, number, 1)),
            )
        except ExtractorError as err:
            if is_transient_fetch_error(str(err)):
                raise
            _LOGGER.debug("%s card for %s not read: %s", extractor.label, month, err)
    elif use_archive:
        try:
            row = await fetch_archived_row(session, extractor.id, contract, region, month)
        except ArchiveUnavailable as err:
            # Whatever the archive answered, no fault of the supplier's card.
            raise ExtractorError(f"storage error fetching the card archive: {err}") from err
        if row is not None:
            running = row.snapshot
            source = "ocr" if row.read_by_ocr else "archive"
    # Only the running month's own card: an archive answering with another
    # month's is no better than the card online.
    if running is not None and card_of_month(running, month):
        return running, source
    return snapshot, "live"


def card_of_month(card: SupplierSnapshot, month: str) -> bool:
    """Whether ``card`` ends with ``month``, "2026-12"."""
    return card.valid_until is not None and f"{card.valid_until:%Y-%m}" == month


def own_card(card: SupplierSnapshot, month: str) -> bool:
    """Whether a card served in ``month`` is the month's own: it ends with
    it, or has no end date, being in force until the next one, and names no
    later month."""
    if card.valid_until is None:
        return card.publication_label <= month
    return card_of_month(card, month)


def newer(card: SupplierSnapshot, held: SupplierSnapshot) -> bool:
    """Whether ``card`` is a later card than ``held``: by its end date, or by
    the month it names where a card has none, being in force until the next
    one (Bolt's variable cards)."""
    if card.valid_until is None or held.valid_until is None:
        return card.publication_label > held.publication_label
    return card.valid_until > held.valid_until


def over(card: SupplierSnapshot, today: date) -> bool:
    """Whether the month ``card`` prices has ended by ``today``."""
    return card.valid_until is not None and today > card.valid_until


def stays_in_hand(held: SupplierSnapshot, card: SupplierSnapshot, today: date) -> bool:
    """Whether the card ``held`` stays where the supplier serves ``card``: it
    still shows a month that is over, or took the later card back, or it
    already serves a later month's and no archive has the running month's,
    which is the one in hand."""
    if over(card, today) and newer(held, card):
        return True
    return card_of_month(held, f"{today:%Y-%m}") and newer(card, held)


class MonthCardCache:
    """Past months' cards for one entry, in memory and in its store."""

    def __init__(self) -> None:
        self._rows: dict[str, MonthCard] = {}

    @staticmethod
    def _key(supplier: str, contract: str, region: str, month: str) -> str:
        return f"{supplier}/{contract}/{region}/{month}"

    def get(self, supplier: str, contract: str, region: str, month: str) -> MonthCard | None:
        return self._rows.get(self._key(supplier, contract, region, month))

    def keep(
        self,
        supplier: str,
        contract: str,
        region: str,
        month: str,
        snapshot: SupplierSnapshot,
        fetched_at: datetime,
    ) -> None:
        """File the card an installation priced ``month`` on while it ran,
        the last such one, where neither archive has answered: a supplier
        without an archive serves it no more. The month is still asked for,
        at once and then daily as an absent one is, and an answer replaces
        this card. A card that is not the month's own is not filed, nor an
        older version of one without an end date than the one filed."""
        key = self._key(supplier, contract, region, month)
        held = self._rows.get(key)
        if not own_card(snapshot, month):
            return
        if held is None or held.snapshot is None:
            self._rows[key] = MonthCard(snapshot, None, fetched_at, reread=True)
        elif held.source is None and not newer(held.snapshot, snapshot):
            # The supplier corrected it while it still served that month's.
            self._rows[key] = replace(held, snapshot=snapshot)

    async def card(
        self,
        session: aiohttp.ClientSession,
        extractor: SupplierExtractor,
        contract: str,
        region: str,
        month: str,
        *,
        use_archive: bool,
    ) -> MonthCard:
        """The card of a closed ``month``, or of a past day, fetched once and
        then kept.

        The card archive is asked first: one small file per month, against
        a PDF download and a parse per month from the supplier, which took
        up to 54 s for one of Bolt's months on a Raspberry Pi 4. It holds
        every card captured live and the supplier archives mirrored, so the
        supplier is asked only for a month it does not hold.

        ``month`` may name a past day, "YYYY-MM-DD", for a supplier that
        reissues a card within its month (``fetch_on_day``): the card in
        force that day, which only the supplier's archive can tell.

        Raises ExtractorError or ArchiveUnavailable on a failure that may
        recover, so the caller prices the month on the current card for now
        and asks again on a later tick.
        """
        key = self._key(extractor.id, contract, region, month)
        now = dt_util.utcnow()
        held = self._rows.get(key)
        if (
            held is not None
            and not held.reread
            and (held.source is not None or now - held.fetched_at < _ABSENT_TTL)
        ):
            return held
        parts = [int(part) for part in month.split("-")]
        on_day = len(parts) == 3
        fetcher = extractor.fetch_on_day if on_day else extractor.fetch_for_month
        snapshot: SupplierSnapshot | None = None
        source: CardSource | None = None
        # An archive that is down says nothing about the month: the other
        # may still hold it, and if it does not, the month is asked again
        # next tick rather than remembered as absent.
        unavailable: ExtractorError | ArchiveUnavailable | None = None
        if use_archive and not on_day:
            try:
                snapshot = await fetch_archived_card(session, extractor.id, contract, region, month)
            except ArchiveUnavailable as err:
                unavailable = err
            if snapshot is not None:
                source = "archive"
        if snapshot is None and fetcher is not None:
            day = date(parts[0], parts[1], parts[2] if on_day else 1)
            try:
                snapshot = await guarded(extractor.label, fetcher(session, contract, region, day))
            except ExtractorError as err:
                unavailable = err
            if snapshot is not None:
                source = "supplier"
        if snapshot is None and unavailable is not None:
            raise unavailable
        row = MonthCard(snapshot=snapshot, source=source, fetched_at=now)
        if snapshot is None and held is not None and held.snapshot is not None:
            # No card of the month to be found, which says nothing of the
            # stored one (a signing card no one serves any more): it stays.
            # A release that refuses a card it once misread drops it by
            # bumping the snapshot schema.
            # One the entry kept is asked for again as an absent month is.
            row = replace(
                held,
                reread=False,
                fetched_at=now if held.source is None else held.fetched_at,
            )
        self._rows[key] = row
        return row

    def to_json(self) -> dict[str, Any]:
        """The held cards for the entry's store; absent months are not kept
        across a restart, since asking again costs a request or two."""
        return {
            key: {
                "snapshot": snapshot_to_json(row.snapshot),
                "source": row.source,
                "fetched_at": row.fetched_at.isoformat(),
                "reread": row.reread,
            }
            for key, row in self._rows.items()
            if row.snapshot is not None
        }

    def load_json(self, blob: Any, *, reread: bool = False) -> None:
        """Restore what :meth:`to_json` wrote, dropping any row it cannot read.
        With ``reread`` (another release wrote it) each card is read again
        the next time it is asked for."""
        if not isinstance(blob, dict):
            return
        for key, value in blob.items():
            try:
                snapshot = snapshot_from_json(value["snapshot"])
                fetched_at = datetime.fromisoformat(value["fetched_at"])
                source = value["source"]
            except (SnapshotDecodeError, KeyError, TypeError, ValueError):
                continue
            if source not in ("supplier", "archive", None):
                continue
            self._rows[str(key)] = MonthCard(
                snapshot=snapshot,
                source=source,
                fetched_at=fetched_at,
                # Still to be read again, from an update before a restart.
                reread=reread or value.get("reread") is True,
            )
