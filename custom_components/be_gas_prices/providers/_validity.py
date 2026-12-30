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

"""Which month a card is for.

Getting this wrong bills a month at another month's rates, so an archived
card is only taken for a month when it names that month itself.
"""

from __future__ import annotations

import calendar
from collections.abc import Awaitable
from datetime import date, datetime, timedelta, tzinfo
from email.utils import parsedate_to_datetime

from homeassistant.util import dt as dt_util

from ._pdf import (
    EMPTY_ANSWER,
    is_missing_card_error,
    is_not_filed_error,
    is_transient_fetch_error,
)
from .base import ExtractorError, SupplierSnapshot


def end_of_month(year: int, month: int) -> date:
    """The last calendar day of ``year``-``month`` as a :class:`date`."""
    return date(year, month, calendar.monthrange(year, month)[1])


async def belgium_zone(supplier: str) -> tzinfo:
    """Belgium's zone, which ``supplier`` dates its cards and months in."""
    zone = await dt_util.async_get_time_zone("Europe/Brussels")
    if zone is None:
        raise ExtractorError(f"{supplier}: no time zone data for Europe/Brussels")
    return zone


def earliest_priced_month(today: date) -> date:
    """The first month the price history can be backfilled from, January of
    last year, and so the oldest month an index read off cards reaches."""
    return date(today.year - 1, 1, 1)


def future_month(year_month: date) -> bool:
    """Whether ``year_month`` is ahead of today in Home Assistant's zone.

    On a UTC host the OS clock is still on the previous month for the first
    hours of the 1st in Brussels, so an archive keyed by calendar month asks
    Home Assistant, not the OS.
    """
    today = dt_util.now().date()
    return (year_month.year, year_month.month) > (today.year, today.month)


def last_closed_month() -> str:
    """The month before today's in Home Assistant's zone, "2026-11": the
    newest one an index weighted over its month can be known for."""
    last = dt_util.now().date().replace(day=1) - timedelta(days=1)
    return f"{last:%Y-%m}"


async def card_or_none(load: Awaitable[SupplierSnapshot | None]) -> SupplierSnapshot | None:
    """The card ``load`` fetches, or None.

    A transient failure raises so the month cache retries it; any other
    failure is a month with no card.
    """
    try:
        return await load
    except ExtractorError as err:
        if is_transient_fetch_error(str(err)):
            raise
        return None


async def month_card(
    load: Awaitable[SupplierSnapshot | None], year_month: date
) -> SupplierSnapshot | None:
    """The card ``load`` fetches, when it is the card for ``year_month``.

    Failures are as :func:`card_or_none` takes them, and a card naming
    another month is a month with no card.
    """
    snapshot = await card_or_none(load)
    if snapshot is None or snapshot.valid_until != end_of_month(year_month.year, year_month.month):
        return None
    return snapshot


def passing_failure(message: str) -> bool:
    """Whether an ExtractorError message tells of a failure a later read
    may not meet: a transient one, or a web page served in the card's place
    (a site under maintenance), not a 404 or 410 or a card that does not
    parse."""
    return is_transient_fetch_error(message) or (
        is_missing_card_error(message) and not is_not_filed_error(message)
    )


def passed_over(err: ExtractorError) -> ExtractorError | None:
    """Pass over one of several cards that ``err`` kept from being read.

    Raises it where the site cannot be read now, which the other cards would
    meet too: a transient failure, but not an empty answer. A site that is
    up gives one for a single file, for good where the file was uploaded
    empty. Returned then, for the caller to raise where none of the others
    will do, since it may pass; None for a dead link or an unreadable card.
    """
    if str(err).endswith(EMPTY_ANSWER):
        return err
    if is_transient_fetch_error(str(err)):
        raise err
    return None


async def day_card(
    load: Awaitable[SupplierSnapshot | None], year_month: date | None
) -> SupplierSnapshot | None:
    """The card ``load`` fetches for a day a contract was signed, when it
    is the card for ``year_month``; any month for a card that names none
    (Bolt's variable versions).

    A failure that may pass raises (:func:`passing_failure`): a transient
    one, or a web page answered at the card's own PDF address. The month
    cache then keeps no answer for the day, asks again at the next tick,
    and the services name the month as not read meanwhile; taken as no
    card, the day was priced on the month's card with nothing to say so.
    Any other answer is None, the month's card being then the one signed
    on: nothing filed (404 or 410, or a supplier's own "no card"), a card
    that names another month, or one that does not parse, which no read at
    the next tick mends: Bolt's variable card of 22 June 2026 prints no
    Flemish network, and its signing days would have failed every hour for
    good. A page with links at a listing or an API is no card either: it is
    what a changed layout answers too.
    """
    try:
        snapshot = await load
    except ExtractorError as err:
        if passing_failure(str(err)):
            raise
        return None
    if snapshot is None:
        return None
    if year_month is not None and snapshot.valid_until != end_of_month(
        year_month.year, year_month.month
    ):
        return None
    return snapshot


def made_by(
    uploads: list[tuple[str, str | None]],
    day: date,
    belgium: tzinfo,
    *,
    or_earliest: bool = True,
) -> list[str]:
    """The uploads of a card, each with its Last-Modified, made by the end of
    ``day`` in Belgium, the newest first: the cards the supplier showed by
    then. The earliest upload alone where every one came later, a card
    published after its month began, unless ``or_earliest`` is off; all of
    them as they come where one bears no date to tell by, or one no zone can
    hold: the last hour of year 9999 has no day in Belgium."""
    dated: list[tuple[datetime, str]] = []
    for url, modified in uploads:
        try:
            stamp = parsedate_to_datetime(modified or "").astimezone(belgium)
        except (ValueError, OverflowError):
            return [url for url, _ in uploads]
        dated.append((stamp, url))
    made = [upload for upload in dated if upload[0].date() <= day]
    made.sort(key=lambda upload: upload[0], reverse=True)
    if not made and dated and or_earliest:
        made = [min(dated, key=lambda upload: upload[0])]
    return [url for _, url in made]
