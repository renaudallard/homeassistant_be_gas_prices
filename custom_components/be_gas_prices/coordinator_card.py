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

"""The coordinator's card: when it is due, fetching it, and what stands in
for it, a withdrawn contract's last card or the card archive's.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import aiohttp
from homeassistant.util import dt as dt_util

from .bill import add_months, month_key
from .const import CONF_CARD_ARCHIVE, CONF_DSO, DEFAULT_CARD_ARCHIVE, SUPPLIER_CUSTOM
from .contract_periods import last_month_sold
from .month_cards import (
    ArchivedRow,
    ArchiveUnavailable,
    MonthCardCache,
    NoArchivedRow,
    card_of_month,
    current_card,
    fetch_archived_row,
)
from .providers._messages import shown_text
from .providers._pdf import is_missing_card_error, is_transient_fetch_error
from .providers.base import (
    CardNotListedError,
    CardNotReadableError,
    ExtractorError,
    OtherRegionCardError,
    SupplierExtractor,
    SupplierSnapshot,
)
from .providers.custom import build_snapshot as build_custom_snapshot

_LOGGER = logging.getLogger(__name__)

# A card is fetched again after this long when the supplier offers no probe.
SNAPSHOT_TTL = timedelta(hours=24)

# A card this old, or this long past the last day it prices, is stale: the
# supplier has not been readable for a week, or has not published a new month.
SNAPSHOT_STALE_AGE = timedelta(days=7)
SNAPSHOT_STALE_AFTER_VALIDITY = timedelta(days=7)
# What the card fetch of one tick may take. The slowest path measured on a
# Raspberry Pi 4 under load is Bolt's: its current card in 38 s, and a
# month's card in as long again. Over twice that, so a slow day still
# finishes, while a supplier that never finishes answering cannot hold the
# tick for good.
CARD_FETCH_BUDGET_S = 180
# The card archive is asked back this many months for a card to stand in.
_ARCHIVE_MONTHS_BACK = 12


def _newer(card: SupplierSnapshot, held: SupplierSnapshot) -> bool:
    """Whether ``card`` is a later card than ``held``: by its end date, or by
    the month it names where a card has none, being in force until the next
    one (Bolt's variable cards)."""
    if card.valid_until is None or held.valid_until is None:
        return card.publication_label > held.publication_label
    return card.valid_until > held.valid_until


def _over(card: SupplierSnapshot) -> bool:
    """Whether the month ``card`` prices has ended."""
    return card.valid_until is not None and dt_util.now().date() > card.valid_until


class _CardMixin:
    """Mixed into GasCoordinator."""

    # State GasCoordinator.__init__ creates, as bare annotations: a value
    # here would change what hasattr() and the instance dict see.
    _card_source: str
    _failing_since: date | None
    _failures: int
    _unreachable: int
    _card_month: str | None
    _fetched_at: datetime | None
    _force_asked: int
    _force_made: int
    _force_refresh: bool
    _just_read: bool
    _other_region: tuple[str, datetime, str] | None
    _reread_last_card: bool
    _months: MonthCardCache
    _probe_key: str | None
    _session: aiohttp.ClientSession
    _snapshot: SupplierSnapshot | None
    _stand_in: bool
    card_missing: bool
    card_read_by_ocr: bool
    card_unreadable: bool
    extractor: SupplierExtractor
    last_error: str

    if TYPE_CHECKING:
        # Defined by GasCoordinator, its other mixins or DataUpdateCoordinator.
        @property
        def _data(self) -> dict[str, Any]: ...
        @property
        def contract(self) -> str: ...
        @property
        def region(self) -> str: ...
        @property
        def withdrawn(self) -> bool: ...

    # ---- the card ---------------------------------------------------------

    def snapshot_age(self) -> timedelta | None:
        if self._fetched_at is None:
            return None
        return dt_util.utcnow() - self._fetched_at

    def snapshot_stale(self) -> bool:
        age = self.snapshot_age()
        if self._snapshot is None or age is None or self.withdrawn:
            # A withdrawn contract's last card will not change again.
            return False
        if age > SNAPSHOT_STALE_AGE:
            return True
        valid_until = self._snapshot.valid_until
        return (
            valid_until is not None
            and dt_util.now().date() > valid_until + SNAPSHOT_STALE_AFTER_VALIDITY
        )

    def _month_in_hand(self) -> str | None:
        """The month the card in hand prices, "2026-12": the one it ends
        with, or for a card in force until another replaces it the last one
        it was seen in force in."""
        ends = None if self._snapshot is None else self._snapshot.valid_until
        return self._card_month if ends is None else month_key(ends)

    def _running_card(self) -> SupplierSnapshot | None:
        """The card in hand where it is the running month's own: None where
        it is the month before's, the next not being out, or already the
        month after's. A withdrawn contract's last card is the one of every
        month after it, and the household's typed card that of every month."""
        if self.withdrawn or self.extractor.id == SUPPLIER_CUSTOM:
            return self._snapshot
        running = self._month_in_hand() == month_key(dt_util.now().date())
        return self._snapshot if running else None

    async def _card_is_due(self) -> tuple[bool, str | None]:
        """Whether the card must be fetched, and the probe key seen.

        A card from the Store or a stand-in from the card archive is due at
        once; the archive's reading of an unreadable card is the card of the
        month, and is asked for again when the supplier's card changes and
        once a day besides, since the archive reads a card reissued in the
        month a day after the key moved. The probe is asked either way, so
        a card fetched for another reason is kept against the key it was
        fetched under rather than fetched again on the next tick.
        """
        key = None
        if self.extractor.probe is not None:
            try:
                key = await self.extractor.probe(self._session, self.contract, self.region)
            except Exception as err:
                # A probe answers None on any failure it expects: one it
                # does not is no signal either, and the card's age decides.
                # Its message is cut, since it can quote the page, and its
                # traceback goes to the debug log, as in guarded().
                label = self.extractor.label
                _LOGGER.warning("%s: probe failed: %s", label, shown_text(repr(err)))
                _LOGGER.debug("%s: probe traceback", label, exc_info=True)
        # Read past the probe, which can take seconds: every fetch forced by
        # now is made by this tick, a press during the probe included, and
        # the press's own tick has nothing left to fetch.
        self._force_made = self._force_asked
        if self._snapshot is None or self._force_refresh or self._stand_in:
            return True, key
        # A card whose month is over is asked for again on every tick until
        # its successor is out, probe or not: the successor may have gone up
        # before its month began, under the key the card in hand is kept
        # against, and no later change of key would ever come for it.
        if _over(self._snapshot):
            return True, key
        if key is not None and (key != self._probe_key or not self.card_read_by_ocr):
            return key != self._probe_key, key
        age = self.snapshot_age()
        return age is None or age >= SNAPSHOT_TTL, key

    async def _current_card(self, key: str | None, month: str) -> tuple[SupplierSnapshot, str]:
        """``month``'s card (:func:`current_card`), fetched under the probe's
        ``key``.

        Where the one linked read as another region's, it still is while the
        key stands, and fetching it on every tick would download it again:
        the same answer is given for a day, but on a press. The next day it
        is fetched anew, since a key is a date the region's own card can
        carry too.
        """
        other = self._other_region
        if other is not None and not self._force_refresh:
            under, at, message = other
            if key == under and dt_util.utcnow() - at < SNAPSHOT_TTL:
                raise OtherRegionCardError(message)
        self._other_region = None
        try:
            return await current_card(
                self._session,
                self.extractor,
                self.contract,
                self.region,
                month,
                use_archive=bool(self._data.get(CONF_CARD_ARCHIVE, DEFAULT_CARD_ARCHIVE)),
            )
        except OtherRegionCardError as err:
            if key is not None:
                self._other_region = (key, dt_util.utcnow(), str(err))
            self._force_refresh = False
            raise

    def _keep_last_month(self) -> None:
        """File the card in hand under its month once that is over, before
        the next one replaces it."""
        card, at, month = self._snapshot, self._fetched_at, self._month_in_hand()
        if card is None or at is None or month is None:
            return
        if month < month_key(dt_util.now().date()):
            self._months.keep(self.extractor.id, self.contract, self.region, month, card, at)

    async def _refresh_snapshot(self) -> None:
        if self.extractor.id == SUPPLIER_CUSTOM:
            # The household's typed card: nothing to fetch, never stale.
            self._snapshot = build_custom_snapshot(self._data)
            self._fetched_at = dt_util.utcnow()
            self._card_source = "live"
            self._stand_in = False
            self.last_error = ""
            self._force_made = self._force_asked
            return
        self._keep_last_month()
        if self.withdrawn:
            # Nothing to fetch: the last card held, from the store, else the
            # card of the last month it was sold, keeps pricing the contract.
            self._force_made = self._force_asked
            self._failures = self._unreachable = 0
            self.card_unreadable = self.card_missing = False
            if self._snapshot is None or self._reread_last_card:
                # None held, or the one another release stored, which may
                # have read it short of what this one reads off the card.
                self._reread_last_card = not await self._adopt_last_card()
            self.last_error = (
                ""
                if self._snapshot is not None
                else f"{self.extractor.label} withdrew this contract and no card of it is held"
            )
            return
        if self._just_read and not self._force_refresh:
            self._just_read = False
            return
        due, key = await self._card_is_due()
        if not due:
            if key is not None:
                # The site answers, with the card in hand.
                self._unreachable = 0
                if not self.card_read_by_ocr:
                    # The supplier still serves the card in hand: as good as
                    # a fetch, and what keeps a month's card from ageing into
                    # staleness between two publications, and what ends the
                    # failures of a file put up and taken back meanwhile.
                    self._fetched_at = dt_util.utcnow()
                    self._card_month = month_key(dt_util.now().date())
                    self._failures = 0
                    self.card_unreadable = self.card_missing = False
                    self.last_error = ""
            return
        month = month_key(dt_util.now().date())
        try:
            async with asyncio.timeout(CARD_FETCH_BUDGET_S):
                snapshot, source = await self._current_card(key, month)
        except CardNotReadableError as err:
            self.card_missing = False
            if self.card_read_by_ocr and self._snapshot is not None:
                # The card archive's reading of last month's card is in hand,
                # read here, restored from the store or taken as a stand-in,
                # and the archive has not read the new month's yet: it reads
                # once a day, so this is a wait, not an unreadable card.
                self.card_unreadable = False
                self.card_read_by_ocr = True
                # A card served, so any failure to find one before it is over.
                self._failures = 0
                self._fetch_failed(str(err), transient=True, reached=True)
            else:
                self.card_unreadable = True
                self.card_read_by_ocr = False
                self._fetch_failed(str(err), transient=False)
        except ExtractorError as err:
            transient = is_transient_fetch_error(str(err))
            # A network failure says nothing about the card: one known to be
            # unreadable or missing stays so, rather than its count of
            # failures being read as a layout change. A listing naming no
            # card is a card missing too.
            if not transient:
                self.card_unreadable = False
                self.card_missing = is_missing_card_error(str(err)) or isinstance(
                    err, CardNotListedError
                )
            self._fetch_failed(str(err), transient=transient)
        except TimeoutError:
            # Like a network failure: it says nothing about the card, and
            # the next tick may well finish.
            self._fetch_failed(
                f"{self.extractor.label}: the card fetch did not finish within "
                f"{CARD_FETCH_BUDGET_S} s",
                transient=True,
            )
        else:
            held = self._snapshot
            if held is None or not _over(snapshot) or not _newer(held, snapshot):
                if held is None or not card_of_month(held, month) or not _newer(snapshot, held):
                    self._snapshot = snapshot
                    self._card_source = source
                    self.card_read_by_ocr = source == "ocr"
                # Else the supplier already serves a later month's card and
                # no archive has the running month's: the one in hand is it.
                self._fetched_at = dt_util.utcnow()
                self._card_month = month
                self._probe_key = key
                self._stand_in = False
            # Else the site still shows a month that is over: the later card
            # in hand stays, unconfirmed and asked for again.
            self._force_refresh = False
            self._failures = self._unreachable = 0
            self.card_unreadable = False
            self.card_missing = False
            self.last_error = ""
        age = self.snapshot_age()
        if self._snapshot is None or _over(self._snapshot) or age is None or age >= SNAPSHOT_TTL:
            await self._adopt_archived_card()

    def _fetch_failed(self, message: str, *, transient: bool, reached: bool = False) -> None:
        """Count a failed fetch: towards the card the supplier answered with,
        or, ``transient`` and not ``reached``, towards a site not answering.
        Waiting on the card archive's OCR reading is neither, and a site
        that answered ends a run of ones that did not."""
        # A parser's message can quote the card or page, as long as they make
        # it; last_error reaches every user's attributes and diagnostics.
        message = shown_text(message)
        self.last_error = message
        if not transient:
            if not self._failures:
                self._failing_since = dt_util.now().date()
            self._failures += 1
        self._unreachable = self._unreachable + 1 if transient and not reached else 0
        _LOGGER.warning("%s: tariff card not refreshed: %s", self.extractor.label, message)

    async def _adopt_last_card(self) -> bool:
        """Stand a withdrawn contract's last card in: the card of the last
        month it was sold, from the card archive where the entry reads it,
        else from the supplier's own archive. A card held stays where
        neither has one. False on a failure that may recover, for the
        caller to ask again."""
        month = last_month_sold(self.extractor, self.contract, self.region)
        if month is None:
            return True
        try:
            row = await self._months.card(
                self._session,
                self.extractor,
                self.contract,
                self.region,
                month,
                use_archive=bool(self._data.get(CONF_CARD_ARCHIVE, DEFAULT_CARD_ARCHIVE)),
            )
        except (ExtractorError, ArchiveUnavailable) as err:
            _LOGGER.debug("%s card for %s not read: %s", self.extractor.label, month, err)
            return False
        if row.snapshot is None or (row.source is None and self._snapshot is not None):
            # Held by nobody, or only as the card in hand was kept.
            return True
        year, number = (int(part) for part in month.split("-"))
        self._snapshot = row.snapshot
        self._card_source = "archive" if row.source == "archive" else "live"
        self._stand_in = True
        self.card_read_by_ocr = False
        self._fetched_at = dt_util.as_utc(dt_util.start_of_local_day(date(year, number, 1)))
        self._card_month = month
        return True

    async def _adopt_archived_card(self) -> None:
        """Stand the card archive's latest row in for a card we cannot read,
        or one whose month is over.

        This month's row first, then back a month at a time, stopping at the
        first one that holds a card and as soon as GitHub fails to answer,
        since a month it could not read may still hold one. An answer that is
        no row is passed over: the card before it prices the entry until the
        month's own is read, being asked for again at each tick. A row that
        does not name the household's operator prices nothing here, and holds
        none. Taken only if it is newer than what is held
        (:meth:`_outdated_by`).
        """
        if not self._data.get(CONF_CARD_ARCHIVE, DEFAULT_CARD_ARCHIVE):
            return
        today = dt_util.now().date()
        year, month = today.year, today.month
        for _ in range(_ARCHIVE_MONTHS_BACK):
            key = f"{year}-{month:02d}"
            try:
                row = await fetch_archived_row(
                    self._session, self.extractor.id, self.contract, self.region, key
                )
            except NoArchivedRow:
                row = None
            except ArchiveUnavailable as err:
                _LOGGER.debug("card archive unavailable: %s", err)
                return
            if row is not None and str(self._data.get(CONF_DSO)) in row.snapshot.dsos:
                # The archive reads every card once a day: its row is a day
                # old, an earlier month's as old as the end of that month.
                ended = dt_util.start_of_local_day(add_months(date(year, month, 1), 1))
                read_at = min(dt_util.utcnow() - SNAPSHOT_TTL, dt_util.as_utc(ended))
                if self._outdated_by(row):
                    self._snapshot = row.snapshot
                    self._card_source = "archive"
                    self._stand_in = True
                    self._fetched_at = read_at
                    self._card_month = key
                    self.card_read_by_ocr = row.read_by_ocr
                    if row.read_by_ocr and self.card_unreadable:
                        # What a card published as images is priced on: one
                        # found unreadable is no failure while the archive
                        # has not read the newest.
                        self._failures = 0
                        self.card_unreadable = False
                elif row.snapshot == self._snapshot and self._fetched_at is not None:
                    # Still the card in hand.
                    self._fetched_at = max(self._fetched_at, read_at)
                    self._card_month = max(self._card_month or key, key)
                return
            year, month = (year - 1, 12) if month == 1 else (year, month - 1)

    def _outdated_by(self, row: ArchivedRow) -> bool:
        """Whether the archive's ``row`` replaces the card in hand: a later
        month's card, or the same month's saying something else, corrected
        or reissued, read on a day after the one in hand was last
        confirmed. One read on that very day may be the older of the two:
        the supplier's last answer stands."""
        held = self._snapshot
        if held is None or _newer(row.snapshot, held):
            return True
        return (
            not _newer(held, row.snapshot)
            and row.snapshot != held
            and self._fetched_at is not None
            and row.seen_on is not None
            and row.seen_on > dt_util.as_local(self._fetched_at).date()
        )
