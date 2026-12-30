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

"""The contracts a household held earlier in the year.

When a household changes supplier, the options flow records the settings it
had and the last day they applied, so the year's running cost bills each day
on the contract that supplied it. Each earlier contract is priced on its own
supplier's cards, month by month, the way the current one is.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp
from homeassistant.util import dt as dt_util

from .bill import LegFor, add_months, contract_leg, fee_waiver, merged_index, month_key
from .const import (
    CONF_CALIBER,
    CONF_CONTRACT,
    CONF_CONTRACT_END_DATE,
    CONF_CONTRACT_START_DATE,
    CONF_CUSTOM_PRICE,
    CONF_CUSTOM_SUPPLIER,
    CONF_DSO,
    CONF_POSTCODE,
    CONF_PREVIOUS_CONTRACTS,
    CONF_REGION,
    CONF_RENEWED,
    CONF_SUPPLIER,
    CONF_TARIFF_CARD_DATE,
    CONF_YTD_FROM_CONTRACT_START,
    CUSTOM_KEYS,
    DEFAULT_CALIBER,
    MANUAL_RATE_KEYS,
    SUPPLIER_CUSTOM,
    SUPPLIER_SOCIAL,
)
from .month_cards import (
    CARD_MONTHS_BACK,
    ArchiveUnavailable,
    MonthCardCache,
    current_card,
    fetch_archived_card,
)
from .network_sheet import ensure_network_sheet
from .pricing import PricingError
from .providers._messages import shown_text
from .providers._pdf import guarded, is_transient_fetch_error, memoise_text_fetches
from .providers._rates import EnergyRates
from .providers.base import (
    CardNotFiledError,
    CardNotListedError,
    CardNotReadableError,
    ExtractorError,
    IndexTable,
    OtherRegionCardError,
    SupplierExtractor,
    SupplierSnapshot,
)
from .providers.custom import build_snapshot as build_custom_snapshot
from .running_costs import Household, RunningCosts, days_in_year, running_costs
from .running_costs import months_between as _months_between
from .snapshot_codec import snapshot_to_json

_LOGGER = logging.getLogger(__name__)

# What an earlier contract keeps of the entry: enough to price it the way
# the current one is, on its signing card and the figures typed from it, or
# on the card typed for the custom supplier, and where, which a move changes;
# nothing about the meter, which stays the household's.
PERIOD_KEYS = (
    CONF_SUPPLIER,
    CONF_CONTRACT,
    CONF_REGION,
    CONF_POSTCODE,
    CONF_DSO,
    CONF_CALIBER,
    CONF_CONTRACT_START_DATE,
    CONF_TARIFF_CARD_DATE,
    CONF_YTD_FROM_CONTRACT_START,
    *MANUAL_RATE_KEYS,
    *CUSTOM_KEYS,
)

# What a contract was signed on or typed from, which the next one does not
# share: its card month, end date and typed figures, and whose typed card it
# was.
SIGNED_TERMS = (
    CONF_TARIFF_CARD_DATE,
    CONF_CONTRACT_END_DATE,
    *MANUAL_RATE_KEYS,
    CONF_CUSTOM_SUPPLIER,
)

# A household's contract signed from this day on is billed its supplier's fee
# by the day until it ends, whatever its card says: the law of 12 July 2026.
_FEE_BY_THE_DAY_FROM = date(2027, 1, 1)


def parse_date(value: Any) -> date | None:
    """An ISO date from the entry, or None for a missing or malformed one."""
    if not value:
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def signing_day(data: Mapping[str, Any]) -> date | None:
    """The day whose card a contract was signed on, if its settings say: the
    tariff card date, else the day the contract started."""
    return parse_date(data.get(CONF_TARIFF_CARD_DATE)) or parse_date(
        data.get(CONF_CONTRACT_START_DATE)
    )


def signing_keys(data: Mapping[str, Any], extractor: SupplierExtractor) -> list[str]:
    """Where the card a contract was signed on is kept in the month card
    cache, the most precise first: :func:`signing_day`, for a supplier that
    reissues its card within a month, then the month. A contract supplied
    from after the supplier sold its last one was signed on the last card."""
    day = signing_day(data)
    if day is None:
        return []
    month = month_key(day)
    last = last_month_sold(
        extractor, str(data.get(CONF_CONTRACT, "")), str(data.get(CONF_REGION, ""))
    )
    if last is not None and month > last:
        return [last]
    return [month] if extractor.fetch_on_day is None else [day.isoformat(), month]


def signing_keys_due(
    data: Mapping[str, Any], extractor: SupplierExtractor, due: date, asked: list[str]
) -> list[str]:
    """The keys of the card the contract was signed on (:func:`signing_keys`)
    due on ``due`` (:func:`card_key_due`) and not among ``asked``: a read of
    one that failed is asked again with the months."""
    return [
        key for key in signing_keys(data, extractor) if card_key_due(key, due) and key not in asked
    ]


def last_month_sold(extractor: SupplierExtractor, contract: str, region: str) -> str | None:
    """The month of a contract's last card in ``region``, withdrawn there,
    that of the last day the supplier sold it, or None for a contract still
    sold there."""
    withdrawn = next(
        (c.withdrawn_in(region) for c in extractor.contracts if c.id == contract), None
    )
    return None if withdrawn is None else month_key(withdrawn - timedelta(days=1))


def published_months(
    months: list[str], extractor: SupplierExtractor, contract: str, region: str
) -> list[str]:
    """``months`` without those after the last card of a contract withdrawn
    in ``region``, for which no card was published: its last one bills them."""
    last = last_month_sold(extractor, contract, region)
    return months if last is None else [month for month in months if month <= last]


# Cards are Belgian, whatever zone Home Assistant keeps: a supplier dates its
# card in Belgium, and EnergyVision's uploads are read there.
_BELGIUM = ZoneInfo("Europe/Brussels")


def belgian_today() -> date:
    """Today's date in Belgium, which a card's day and month end by. East
    of it Home Assistant's day turns first: in Tokyo the 10th is over at
    16:00 in Belgium, where a card can still be uploaded that day."""
    return dt_util.now(_BELGIUM).date()


def card_key_due(key: str, today: date) -> bool:
    """Whether the month card cache can hold a card under ``key`` by
    ``today``, Belgium's date (:func:`belgian_today`): a month before this
    one, or a day before today. A card found is kept for good, and a
    supplier's archive may not list today's reissue yet."""
    return key < today.isoformat() if len(key) > len("YYYY-MM") else key < month_key(today)


def previous_contracts(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The recorded earlier contracts, oldest first, each with a valid
    ``until`` date; anything malformed is left out rather than guessed."""
    out: list[dict[str, Any]] = []
    for period in data.get(CONF_PREVIOUS_CONTRACTS) or []:
        if not isinstance(period, dict):
            continue
        try:
            date.fromisoformat(str(period["until"]))
        except (KeyError, ValueError):
            continue
        if period.get(CONF_SUPPLIER) and period.get(CONF_CONTRACT) and period.get(CONF_DSO):
            out.append(period)
    return sorted(out, key=lambda period: str(period["until"]))


def record_switch(data: dict[str, Any], switched: date, *, renewed: bool = False) -> dict[str, Any]:
    """The entry's data with its current contract moved into the earlier
    contracts, ending the day before ``switched``, and the new contract
    starting on it. ``renewed`` says the contract it closes was a renewal
    (:func:`owed_fee_share`). The caller then asks for the new contract's
    settings."""
    period = {key: data[key] for key in PERIOD_KEYS if key in data}
    period["until"] = (switched - timedelta(days=1)).isoformat()
    if renewed:
        period[CONF_RENEWED] = True
    new = dict(data)
    new[CONF_PREVIOUS_CONTRACTS] = [*previous_contracts(data), period]
    new[CONF_CONTRACT_START_DATE] = switched.isoformat()
    # The old contract's card month, end date and typed figures are not the
    # new one's: left in, the next steps would offer them for it.
    for key in SIGNED_TERMS:
        new.pop(key, None)
    # The year now starts with the earlier contract, so counting it from the
    # new contract's start would drop the days the earlier one supplied.
    new.pop(CONF_YTD_FROM_CONTRACT_START, None)
    return new


def switch_day(data: Mapping[str, Any]) -> date | None:
    """The day the current contract took over from the last one recorded
    at a switch, whatever its year, None when none is recorded."""
    periods = previous_contracts(data)
    if not periods:
        return None
    return date.fromisoformat(str(periods[-1]["until"])) + timedelta(days=1)


def real_supplier(data: Mapping[str, Any]) -> str | None:
    """Who supplies the contract in ``data``: on a typed card the supplier
    the household named, ``SUPPLIER_CUSTOM`` where it named none."""
    supplier: str | None = data.get(CONF_SUPPLIER)
    if supplier == SUPPLIER_CUSTOM:
        return data.get(CONF_CUSTOM_SUPPLIER) or supplier
    return supplier


def came_from_another_supplier(data: Mapping[str, Any]) -> bool:
    """Whether the current contract began on a recorded change from another
    supplier, so that it cannot be a renewal. The social tariff does not name
    its own and a typed card may not, and with the same supplier before only
    the household knows how its contract was signed."""
    began = parse_date(data.get(CONF_CONTRACT_START_DATE))
    return (
        began is not None
        and began == switch_day(data)
        and real_supplier(previous_contracts(data)[-1])
        not in (real_supplier(data), SUPPLIER_SOCIAL, SUPPLIER_CUSTOM)
    )


def contract_day(data: Mapping[str, Any]) -> date | None:
    """The first day the current contract supplied: its start date, or the
    last change recorded where the entry names no later one. None where the
    entry names neither."""
    days = (switch_day(data), parse_date(data.get(CONF_CONTRACT_START_DATE)))
    return max((day for day in days if day is not None), default=None)


def drop_contract_terms(data: dict[str, Any], today: date) -> None:
    """Leave out of ``data`` what its contract was signed on or typed
    from, for another supplier's or region's contract, which shares none of
    it. A start date on the day of a switch recorded this year stays: the
    switch step set it to the first day of whichever contract follows, and
    that is what correcting the switch's supplier keeps."""
    switched = switch_day(data)
    start = parse_date(data.get(CONF_CONTRACT_START_DATE))
    if switched is None or start != switched or switched.year != today.year:
        data.pop(CONF_CONTRACT_START_DATE, None)
    for key in (*SIGNED_TERMS, CONF_YTD_FROM_CONTRACT_START):
        data.pop(key, None)


def removable_switch(data: Mapping[str, Any], today: date) -> dict[str, Any] | None:
    """The earlier contract the last recorded switch closed, when that
    switch falls in ``today``'s year.

    Only a day of this year can be recorded, so only such a switch can be a
    mistake worth undoing. One of an earlier year is a change long settled.
    """
    switched = switch_day(data)
    if switched is None or switched.year < today.year:
        return None
    return previous_contracts(data)[-1]


def remove_last_switch(data: Mapping[str, Any]) -> dict[str, Any]:
    """The entry's data with its last switch undone.

    A switch recorded on the wrong day has no other way out: a new one must
    be later than the last. The contract it closed is the current one again,
    with what :func:`record_switch` kept of it, and the new contract's
    settings go, its end date included, since a switch keeps none for the
    contract it closes. The household's own settings and the switches
    recorded before stay.
    """
    periods = previous_contracts(data)
    if not periods:
        return dict(data)
    last = periods[-1]
    new = {
        key: value
        for key, value in data.items()
        if key not in (*PERIOD_KEYS, CONF_CONTRACT_END_DATE, CONF_PREVIOUS_CONTRACTS)
    }
    new.update({key: last[key] for key in PERIOD_KEYS if key in last})
    if CONF_POSTCODE in data and CONF_POSTCODE not in last and data.get(CONF_DSO) == last[CONF_DSO]:
        # A change recorded by a release that did not keep it.
        new[CONF_POSTCODE] = data[CONF_POSTCODE]
    if len(periods) > 1:
        new[CONF_PREVIOUS_CONTRACTS] = periods[:-1]
    return new


def periods_this_year(data: dict[str, Any], today: date) -> list[tuple[dict[str, Any], date, date]]:
    """Each earlier contract that supplied part of this year, with the first
    and last day of it that falls in the year. One the entry billed from its
    contract start is billed from that day, as it was before the switch."""
    year_start = date(today.year, 1, 1)
    out: list[tuple[dict[str, Any], date, date]] = []
    start = year_start
    for period in previous_contracts(data):
        until = date.fromisoformat(str(period["until"]))
        first = start
        began = parse_date(period.get(CONF_CONTRACT_START_DATE))
        if period.get(CONF_YTD_FROM_CONTRACT_START) and began is not None:
            first = max(start, began)
        if until >= year_start and until >= first:
            out.append((period, first, min(until, today)))
        start = max(start, until + timedelta(days=1))
    return out


def _months_on(since: date, months: int) -> date:
    """The day a term of ``months`` from ``since`` is over: where that month
    is too short for the day, the 1st of the next."""
    day = add_months(since, months)
    return day if day.day == since.day else day + timedelta(days=1)


def _held_since(
    period: Mapping[str, Any], before: list[dict[str, Any]], *, same_product: bool
) -> date | None:
    """The first day of ``period``'s contract, or of the first of the ones
    in ``before`` it follows without a break with the same supplier, and for
    ``same_product`` on the same product. None without a start date, and for
    a renewal: the household was a customer before it, since when is not
    known."""
    for earlier in reversed(before):
        ended = date.fromisoformat(str(earlier["until"]))
        if (
            parse_date(period.get(CONF_CONTRACT_START_DATE)) != ended + timedelta(days=1)
            or real_supplier(period) != real_supplier(earlier)
            or (same_product and period.get(CONF_CONTRACT) != earlier.get(CONF_CONTRACT))
        ):
            break
        period = earlier
    if period.get(CONF_RENEWED):
        return None
    return parse_date(period.get(CONF_CONTRACT_START_DATE))


def owed_fee_share(
    data: Mapping[str, Any],
    period: dict[str, Any],
    signed: SupplierSnapshot | None,
    waived: tuple[date, date] | None,
) -> float:
    """The share of a year's supplier fee that ``period``, one of the earlier
    contracts in ``data``, owed when it was left, beside the days it ran, by
    the card it was ``signed`` on (``MinimumFee``). 0.0 past that term, and
    without the card or a start date to count from.

    Moving to another product of the supplier owes it only where the card
    says so, and the social tariff, which the household's own supplier
    applies, never does. Neither does renewing a product billed per year
    begun: recorded a day late, it would owe a year. A card that charges for
    a new contract with the supplier counts each from its own start. The
    days in ``waived`` (``bill.fee_waiver``) are owed no more than they are
    billed."""
    owed = None if signed is None else signed.minimum_fee
    began = parse_date(period.get(CONF_CONTRACT_START_DATE))
    day = signing_day(period)
    if owed is None or began is None or day is None or day >= _FEE_BY_THE_DAY_FROM:
        return 0.0
    held = previous_contracts(data)
    at = held.index(period)
    after = held[at + 1] if at + 1 < len(held) else data
    if after.get(CONF_SUPPLIER) == SUPPLIER_SOCIAL:
        return 0.0
    if real_supplier(after) == real_supplier(period) and (
        not owed.on_change or (owed.each_year and after.get(CONF_CONTRACT) == period[CONF_CONTRACT])
    ):
        return 0.0
    left = date.fromisoformat(str(period["until"])) + timedelta(days=1)
    since: date | None = began
    if not owed.on_change:
        since = _held_since(period, held[:at], same_product=not owed.new_customer)
    elif period.get(CONF_RENEWED) and not owed.each_year:
        since = None
    if since is None or since >= left:
        return 0.0
    if owed.each_year:
        years = left.year - since.year
        since = max(
            start
            for start in (_months_on(since, 12 * n) for n in (years - 1, years))
            if start < left
        )
    settled = left if waived is None else max(left, waived[1])
    if settled >= _months_on(since, owed.months):
        return 0.0
    ran = (since + timedelta(days=n) for n in range((settled - since).days))
    return max(owed.months / 12 - sum(1 / days_in_year(d.year) for d in ran), 0.0)


def current_period_start(data: dict[str, Any], default: date, today: date) -> date:
    """The first day the current contract supplied this year: the day after
    the last earlier contract ended, or ``default``."""
    periods = periods_this_year(data, today)
    if not periods:
        return default
    return max(default, periods[-1][2] + timedelta(days=1))


@dataclass(frozen=True)
class Unpriced:
    """An earlier contract of the year no card could price, by the label
    the sensors name it with, and the last day of it this year."""

    label: str
    until: date


def _card_keys(
    period: Mapping[str, Any], start: date, end: date, extractor: SupplierExtractor
) -> list[str]:
    """Where the month card cache keeps the cards an earlier contract that
    supplied from ``start`` to ``end`` is billed on: its months', and its
    signing month's and signing day's."""
    wanted = _months_between(start, end)
    last = last_month_sold(extractor, str(period[CONF_CONTRACT]), str(period[CONF_REGION]))
    if last is not None:
        # No card was published after it: its last one prices the months it
        # was no longer sold, and stands in for a month whose own card
        # cannot price the household.
        wanted = [month for month in wanted if month < last] + [last]
    return wanted + [key for key in signing_keys(period, extractor) if key not in wanted]


def _months_back(before: str) -> list[str]:
    """The months before ``before`` a card is looked for in, latest first."""
    first = date.fromisoformat(f"{before}-01")
    return [month_key(add_months(first, -back)) for back in range(1, CARD_MONTHS_BACK)]


class PeriodBilling:
    """Prices the earlier contracts of the year on their own suppliers' cards.

    Their current cards and index tables are read once a day and kept here;
    a card not read, unless it read as another region's, and an index table a
    failure a retry may cure (network, storage, HTTP 5xx, 403, 408, 429) kept
    from a supplier with none held, are asked again on the next tick. Their
    past months come from the entry's month card cache, which is keyed by
    supplier and contract already.
    """

    def __init__(self, months: MonthCardCache) -> None:
        self._months = months
        self._cards: dict[tuple[str, str, str], tuple[date, SupplierSnapshot]] = {}
        # The card archive's row standing in for one never read, and the day
        # it was asked for.
        self._stand_ins: dict[tuple[str, str, str], tuple[date, SupplierSnapshot]] = {}
        # The day the card linked for a contract last read as another region's.
        self._other_region: dict[tuple[str, str, str], date] = {}
        # The contracts whose supplier lists no card, or one of page images,
        # the card archive, where it is read, holding none for the month
        # either.
        self._absent: set[tuple[str, str, str]] = set()
        self._tables: dict[str, tuple[date, IndexTable | None]] = {}

    def _current(self, supplier: str, contract: str, region: str) -> SupplierSnapshot | None:
        """An earlier contract's card of today, as last read, else the one
        standing in for it, or None."""
        key = (supplier, contract, region)
        held = self._cards.get(key) or self._stand_ins.get(key)
        return None if held is None else held[1]

    async def _current_card(
        self,
        session: aiohttp.ClientSession,
        extractor: SupplierExtractor,
        contract: str,
        region: str,
        today: date,
        use_archive: bool,
    ) -> SupplierSnapshot | None:
        key = (extractor.id, contract, region)
        held = self._cards.get(key)
        if held is not None and held[0] == today:
            return held[1]
        absent = self._other_region.get(key) == today
        if not absent:
            try:
                card, _source = await current_card(
                    session, extractor, contract, region, f"{today:%Y-%m}", use_archive=use_archive
                )
            except ExtractorError as err:
                _LOGGER.debug("%s card for an earlier contract not read: %s", extractor.label, err)
                if isinstance(err, OtherRegionCardError):
                    self._other_region[key] = today
                # Only a listing of the supplier's other cards tells that
                # there is none: not a page empty, under maintenance or gone.
                absent = isinstance(err, CardNotListedError) and not isinstance(
                    err, CardNotFiledError
                )
                if isinstance(err, CardNotReadableError):
                    # current_card asked the archive itself for a card it
                    # cannot read.
                    if not isinstance(err.__cause__, ArchiveUnavailable):
                        self._absent.add(key)
                    return self._current(*key)
            else:
                self._cards[key] = (today, card)
                return card
        # Nothing held, as after a restart: the card archive's row for the
        # month stands in, as it does for the entry's own card, read once a
        # day too. The supplier is asked again next tick, or tomorrow for a
        # card that read as another region's.
        stand_in = self._stand_ins.get(key)
        if held is None and use_archive and (stand_in is None or stand_in[0] != today):
            try:
                row = await fetch_archived_card(
                    session, extractor.id, contract, region, f"{today:%Y-%m}"
                )
            except ArchiveUnavailable as err:
                _LOGGER.debug("Card archive row for an earlier contract not read: %s", err)
                absent = False
            else:
                if row is not None:
                    self._stand_ins[key] = (today, row)
        if absent:
            self._absent.add(key)
        return self._current(*key)

    async def _last_card(
        self,
        session: aiohttp.ClientSession,
        extractor: SupplierExtractor,
        contract: str,
        region: str,
        before: str,
        use_archive: bool,
    ) -> SupplierSnapshot | None:
        """The latest card an earlier contract had before the month
        ``before``, for one whose card nobody has: the card in hand of an
        entry still on it. Bolt's variable versions may come out for one
        region only, which leaves the others without one of that month.
        Asked for back a month at a time. None while a card that is later
        may still turn up, its supplier or the archive not having answered:
        billed on an older one meanwhile, the year's cost would move and
        come back an hour later."""
        key = (extractor.id, contract, region)
        if key not in self._absent:
            return None
        if card_key_due(before, belgian_today()) and self._months.get(*key, before) is None:
            return None
        # Read once for all the months, as in fill.
        failed = False
        with memoise_text_fetches({}):
            for month in _months_back(before):
                known = self._months.get(*key, month) is not None
                # Down for one month, it is likely down for them all: those
                # known are taken as they are.
                if not (known and failed):
                    try:
                        await self._months.card(
                            session, extractor, contract, region, month, use_archive=use_archive
                        )
                    except (ExtractorError, ArchiveUnavailable) as err:
                        _LOGGER.debug("%s card for %s not read: %s", extractor.label, month, err)
                        if not known:
                            return None
                        failed = True
                if (card := self._held(*key, month)) is not None:
                    return card
        return None

    def _held(
        self, supplier: str, contract: str, region: str, month: str
    ) -> SupplierSnapshot | None:
        """The card held of ``month``, unless it prints no network, as Bolt's
        of 2025, and prices nothing here."""
        row = self._months.get(supplier, contract, region, month)
        return None if row is None or not (row.snapshot and row.snapshot.dsos) else row.snapshot

    def _last_held(
        self, supplier: str, contract: str, region: str, before: str
    ) -> SupplierSnapshot | None:
        """The card :meth:`_last_card` gives, off what is held, for a
        contract whose card nobody has."""
        if (supplier, contract, region) not in self._absent:
            return None
        cards = (self._held(supplier, contract, region, month) for month in _months_back(before))
        return next((card for card in cards if card is not None), None)

    async def _table(
        self, session: aiohttp.ClientSession, extractor: SupplierExtractor, today: date
    ) -> IndexTable | None:
        held = self._tables.get(extractor.id)
        if held is not None and held[0] == today:
            return held[1]
        table = None
        if extractor.fetch_index is not None:
            try:
                fetched = await guarded(extractor.label, extractor.fetch_index(session))
            except ExtractorError as err:
                _LOGGER.debug("%s index values not read: %s", extractor.label, err)
                if (held is None or held[1] is None) and is_transient_fetch_error(str(err)):
                    # Nothing held, and the source may answer the next time:
                    # asked again next tick, like a card not read.
                    return None
                # A held table keeps pricing, and a page the parser refuses
                # will be refused next hour too: asked again tomorrow.
                table = None if held is None else held[1]
            else:
                table = merged_index(None if held is None else held[1], fetched, month_key(today))
        self._tables[extractor.id] = (today, table)
        return table

    async def fill(
        self,
        session: aiohttp.ClientSession,
        data: dict[str, Any],
        today: date,
        *,
        use_archive: bool,
    ) -> None:
        """Fetch the closed months' cards each earlier contract is billed on,
        its signing month's and signing day's included, into the month
        cache."""
        from .providers import get as get_extractor

        due = belgian_today()
        # Read once for all the months, as the coordinator's own fill does.
        with memoise_text_fetches({}):
            for period, start, end in periods_this_year(data, today):
                try:
                    extractor = get_extractor(str(period[CONF_SUPPLIER]))
                except ExtractorError:
                    continue
                if extractor.id == SUPPLIER_CUSTOM:
                    # The typed card prices every month the contract supplied.
                    continue
                contract = str(period[CONF_CONTRACT])
                region = str(period[CONF_REGION])
                for month in _card_keys(period, start, end, extractor):
                    if card_key_due(month, due):
                        try:
                            await self._months.card(
                                session, extractor, contract, region, month, use_archive=use_archive
                            )
                        except (ExtractorError, ArchiveUnavailable) as err:
                            _LOGGER.debug(
                                "%s card for %s not read: %s", extractor.label, month, err
                            )
            # The sheet of the year a card bills its network off, once the
            # card is held.
            for card, dso in self.sheet_cards(data, today):
                await ensure_network_sheet(session, card, dso, today.year)

    def sheet_cards(self, data: dict[str, Any], today: date) -> list[tuple[SupplierSnapshot, str]]:
        """The earlier contracts of the year whose card may take its network
        off its DSO's sheet, as a card and DSO, for
        ``network_sheet.reads_network_sheet`` to decide: a custom one's typed
        card, a withdrawn one's last, which bills the months after it was
        sold, and the latest held of another's."""
        from .providers import get as get_extractor

        out: list[tuple[SupplierSnapshot, str]] = []
        for period, start, end in periods_this_year(data, today):
            try:
                extractor = get_extractor(str(period[CONF_SUPPLIER]))
            except ExtractorError:
                continue
            dso = str(period[CONF_DSO])
            if extractor.id == SUPPLIER_CUSTOM:
                out.append((build_custom_snapshot(period), dso))
                continue
            contract, region = str(period[CONF_CONTRACT]), str(period[CONF_REGION])
            last = last_month_sold(extractor, contract, region)
            # The month it was left in is held there only once it is over.
            months = [last] if last else reversed(_months_between(start, end))
            rows = [self._months.get(extractor.id, contract, region, month) for month in months]
            held = [row.snapshot for row in rows if row is not None and row.snapshot is not None]
            card = held[0] if held else self._current(extractor.id, contract, region)
            if card is None:
                card = self._last_held(extractor.id, contract, region, month_key(end))
            if card is not None:
                out.append((card, dso))
        return out

    def priced_from(self, data: dict[str, Any], today: date) -> list[Any]:
        """What the earlier contracts of the year are priced from, as held
        now: for each one a card prices, the cards of its months and of its
        signing, the card standing in for one, and its
        supplier's index values. Empty without such a contract. A typed
        card is the entry's settings."""
        from .providers import get as get_extractor

        held: list[Any] = []
        for period, start, end in periods_this_year(data, today):
            try:
                extractor = get_extractor(str(period[CONF_SUPPLIER]))
            except ExtractorError:
                continue
            if extractor.id == SUPPLIER_CUSTOM:
                continue
            contract = str(period[CONF_CONTRACT])
            region = str(period[CONF_REGION])
            rows = {
                key: self._months.get(extractor.id, contract, region, key)
                for key in _card_keys(period, start, end, extractor)
            }
            current = self._current(extractor.id, contract, region)
            if current is None:
                current = self._last_held(extractor.id, contract, region, month_key(end))
            table = self._tables.get(extractor.id)
            held.append(
                [
                    extractor.id,
                    contract,
                    region,
                    {
                        key: snapshot_to_json(row.snapshot)
                        for key, row in rows.items()
                        if row is not None and row.snapshot is not None
                    },
                    None if current is None else snapshot_to_json(current),
                    None if table is None else table[1],
                ]
            )
        return held

    async def bill(
        self,
        session: aiohttp.ClientSession,
        data: dict[str, Any],
        today: date,
        kwh_days: Mapping[date, float],
        annual_kwh: float,
        *,
        use_archive: bool,
        fill: bool = True,
    ) -> tuple[list[RunningCosts], list[Unpriced]]:
        """What each earlier contract of the year cost, and the ones that
        could not be priced (their supplier is gone or its card unreadable).
        ``fill`` fetches their months' cards first. A month without a card of
        its own is priced on the contract's last month's card, or on today's
        while that one is not held or cannot price the household, and on the
        latest card before it where there is none of today either; a contract
        the supplier withdrew, on the last card it sold it on."""
        from .providers import get as get_extractor

        if fill:
            await self.fill(session, data, today, use_archive=use_archive)
        costs: list[RunningCosts] = []
        missing: list[Unpriced] = []
        # One index read per supplier and tick, however many earlier
        # contracts it supplied.
        tables: dict[str, IndexTable | None] = {}
        current = month_key(today)
        for period, start, end in periods_this_year(data, today):
            try:
                extractor = get_extractor(str(period[CONF_SUPPLIER]))
            except ExtractorError:
                missing.append(Unpriced(str(period[CONF_SUPPLIER]), end))
                continue
            contract = str(period[CONF_CONTRACT])
            region = str(period[CONF_REGION])
            custom = extractor.id == SUPPLIER_CUSTOM
            if custom and CONF_CUSTOM_PRICE not in period:
                # Recorded before a switch kept the typed card.
                missing.append(Unpriced(extractor.label, end))
                continue
            keys = [] if custom else signing_keys(period, extractor)
            signing = keys[-1] if keys else None

            # The typed card prices every month a custom contract supplied,
            # as each month's own card.
            typed = build_custom_snapshot(period) if custom else None

            last = last_month_sold(extractor, contract, region)

            def month_card(
                month: str,
                _e: str = extractor.id,
                _c: str = contract,
                _r: str = region,
                _typed: SupplierSnapshot | None = typed,
                _last: str | None = last,
            ) -> SupplierSnapshot | None:
                if _typed is not None:
                    return _typed
                if _last is not None and month[:7] > _last:
                    # No card was published after a withdrawn contract's
                    # last one, which is the card of every month after it.
                    month = _last
                row = self._months.get(_e, _c, _r, month)
                return None if row is None else row.snapshot

            end_card = typed
            if end_card is None and month_key(end) < current:
                end_card = month_card(month_key(end))
            # A closed last month without its own card is billed on today's,
            # and named with the other months billed that way.
            end_on_current = end_card is None and month_key(end) < current
            if end_card is None and last is not None:
                # A contract no longer sold has no card of today's: its last
                # one is the card of the months after it, as it is for an
                # entry on it, and stands in for an earlier month whose own
                # card is not held, which is named so.
                end_card = month_card(last)
                end_on_current = end_on_current and month_key(end) < last
            elif end_card is None:
                end_card = await self._current_card(
                    session, extractor, contract, region, today, use_archive
                )
                if end_card is None:
                    # Named whatever the month: nothing else says that the
                    # running one has no card.
                    end_card = await self._last_card(
                        session, extractor, contract, region, month_key(end), use_archive
                    )
                    end_on_current = True
                if end_card is not None:
                    # Read after the fill asked for the sheets of the cards
                    # held: billed as printed until the next tick otherwise.
                    await ensure_network_sheet(session, end_card, str(period[CONF_DSO]), today.year)
            if end_card is None:
                missing.append(Unpriced(extractor.label, end))
                continue
            if extractor.id not in tables:
                tables[extractor.id] = await self._table(session, extractor, today)
            table = tables[extractor.id]
            # The signing day's card, where the supplier reissues within a
            # month and it is held, else the signing month's.
            signed = month_card(keys[0]) if len(keys) > 1 else None
            if signed is None and signing is not None:
                if signing < current:
                    signed = month_card(signing)
                elif month_key(end) == current:
                    # The running month's card, read above for the last month.
                    signed = end_card
                else:
                    signed = await self._current_card(
                        session, extractor, contract, region, today, use_archive
                    )

            def energy_for(
                card: SupplierSnapshot,
                vat_rate: float,
                _signed: EnergyRates | None = None if signed is None else signed.energy,
                _data: dict[str, Any] = period,
            ) -> EnergyRates:
                return contract_leg(card.energy, _signed, _data, vat_rate)

            household = Household(
                dso=str(period[CONF_DSO]),
                caliber=str(period.get(CONF_CALIBER, DEFAULT_CALIBER)),
                annual_kwh=annual_kwh,
            )
            waived = fee_waiver(signed, parse_date(period.get(CONF_CONTRACT_START_DATE)))
            owed = owed_fee_share(data, period, signed, waived)

            def cost_on(
                card: SupplierSnapshot,
                _start: date = start,
                _end: date = end,
                _household: Household = household,
                _month_card: Callable[[str], SupplierSnapshot | None] = month_card,
                _energy_for: LegFor = energy_for,
                _table: IndexTable | None = table,
                _waived: tuple[date, date] | None = waived,
                _owed: float = owed,
            ) -> RunningCosts:
                return running_costs(
                    kwh_days=kwh_days,
                    today=_end,
                    window_start=_start,
                    household=_household,
                    current_card=card,
                    month_card=_month_card,
                    energy_for=_energy_for,
                    table=_table,
                    fee_waived=_waived,
                    owed_share=_owed,
                )

            cost: RunningCosts | None = None
            try:
                cost = cost_on(end_card)
            except PricingError as err:
                # The last month's own card cannot price the household (an
                # archived card missing its DSO row or tier): today's card,
                # or the last one a withdrawn contract was sold on, stands
                # in for it and for every month it stood in for.
                fallback = None
                if not custom and not end_on_current:
                    if last is not None:
                        # From its last month on, the last card is the one
                        # that failed.
                        fallback = None if month_key(end) >= last else month_card(last)
                    elif month_key(end) < current:
                        fallback = await self._current_card(
                            session, extractor, contract, region, today, use_archive
                        ) or await self._last_card(
                            session, extractor, contract, region, month_key(end), use_archive
                        )
                if fallback is not None:
                    with contextlib.suppress(PricingError):
                        cost = cost_on(fallback)
                if cost is None:
                    # The message lists the DSOs a card names, an archive
                    # row's as it gives them.
                    _LOGGER.warning(
                        "%s: earlier contract not priced: %s",
                        extractor.label,
                        shown_text(str(err)),
                    )
                    missing.append(Unpriced(extractor.label, end))
                    continue
                end_on_current = True
            if end_on_current:
                cost = replace(
                    cost,
                    months_on_current_card=(*cost.months_on_current_card, month_key(end)),
                )
            costs.append(cost)
        return costs, missing
