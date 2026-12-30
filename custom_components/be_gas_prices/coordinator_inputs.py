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

"""What the coordinator prices the card with: the supplier's index values,
the calorific values a cubic metre is converted with, the past months'
cards and the energy leg the contract is billed on.
"""

from __future__ import annotations

import logging
import ssl
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from . import calorific
from .bill import (
    bill_month,
    contract_leg,
    fee_waiver,
    is_provisional,
    merged_index,
    month_key,
    priced_month,
)
from .bill_check import (
    ENERGY,
    SUPPLIER_FEE,
    BillCheck,
    MonthRates,
    bill_checked,
    bill_period,
    check_bill,
    month_rates,
)
from .bill_cost import signing_month_not_read, terms_not_held
from .const import (
    CONF_CARD_ARCHIVE,
    CONF_CONTRACT_START_DATE,
    CONF_CONVERSION_FACTOR,
    CONF_CONVERSION_MODE,
    CONF_STATION,
    CONVERSION_MANUAL,
    DEFAULT_CARD_ARCHIVE,
    DEFAULT_CONVERSION_MODE,
    SUPPLIER_CUSTOM,
)
from .contract_periods import (
    belgian_today,
    card_key_due,
    contract_day,
    last_month_sold,
    parse_date,
    published_months,
    signing_keys,
    signing_keys_due,
)
from .coordinator_data import Conversion
from .gas_meter import MeterKind
from .month_cards import ArchiveUnavailable, MonthCardCache
from .pricing import PriceBreakdown, PricingError
from .providers._messages import shown_text
from .providers._pdf import guarded, is_transient_fetch_error, memoise_text_fetches
from .providers._rates import EnergyRates
from .providers.base import ExtractorError, IndexTable, SupplierExtractor, SupplierSnapshot
from .running_costs import Household, months_between

_LOGGER = logging.getLogger(__name__)

# The index values and the calorific values move monthly: twice and once a day
# catch a publication soon enough.
INDEX_TTL = timedelta(hours=12)
CALORIFIC_TTL = timedelta(hours=24)

# The most months of a bill to check whose cards are fetched, the last ones:
# as many as the card archive keeps.
BILL_MONTHS = 36


class _InputsMixin:
    """Mixed into GasCoordinator."""

    # State GasCoordinator.__init__ creates, as bare annotations: a value
    # here would change what hasattr() and the instance dict see.
    _gcv: dict[str, float]
    _gcv_context: ssl.SSLContext | None
    _gcv_fetched_at: datetime | None
    _index_fetched_at: datetime | None
    _index_table: IndexTable | None
    _months: MonthCardCache
    _session: aiohttp.ClientSession
    _snapshot: SupplierSnapshot | None
    extractor: SupplierExtractor
    hass: HomeAssistant
    household: Household | None

    if TYPE_CHECKING:
        # Defined by GasCoordinator, its other mixins or DataUpdateCoordinator.
        @property
        def _data(self) -> dict[str, Any]: ...
        @property
        def contract(self) -> str: ...
        def period_start(self, today: date) -> date: ...
        @property
        def region(self) -> str: ...
        def _running_card(self) -> SupplierSnapshot | None: ...

    # ---- index values and calorific values ---------------------------------

    async def _refresh_index(self) -> None:
        fetch = self.extractor.fetch_index
        if fetch is None:
            return
        now = dt_util.utcnow()
        if self._index_fetched_at is not None and now - self._index_fetched_at < INDEX_TTL:
            return
        try:
            fetched = await guarded(self.extractor.label, fetch(self._session))
        except ExtractorError as err:
            # A reader's message can quote the row or the page it refused.
            _LOGGER.warning(
                "%s: index values not refreshed: %s", self.extractor.label, shown_text(str(err))
            )
            if self._index_table is None and is_transient_fetch_error(str(err)):
                # Nothing held: every indexed month waits on it at the card's
                # printed price, so a source that may answer the next time is
                # asked again next tick.
                return
            # A held table keeps pricing, and a source that refuses the
            # read will refuse it next hour too: not worth an hourly retry.
        else:
            self._index_table = merged_index(
                self._index_table, fetched, month_key(dt_util.now().date())
            )
        self._index_fetched_at = now

    async def _refresh_calorific(self) -> None:
        station = self._data.get(CONF_STATION)
        if self._conversion_mode() == CONVERSION_MANUAL or not station:
            return
        now = dt_util.utcnow()
        if self._gcv_fetched_at is not None and now - self._gcv_fetched_at < CALORIFIC_TTL:
            return
        try:
            if self._gcv_context is None:
                self._gcv_context = await self.hass.async_add_executor_job(
                    calorific.build_ssl_context
                )
            key = await calorific.subscription_key(self._session)
            months = await calorific.list_months(self._session, self._gcv_context, key)
            wanted = [m for m in sorted(months) if m >= f"{dt_util.now().year - 1}-01"]
        except calorific.CalorificError as err:
            # Asked again next tick: with no value held for the station,
            # every running cost waits on it.
            _LOGGER.warning("calorific values not refreshed: %s", shown_text(str(err)))
            return
        failed = False
        for month in wanted:
            if month in self._gcv:
                continue
            # Each month on its own: one file that cannot be read must not
            # keep every later month from being read.
            try:
                values = await calorific.fetch_month(
                    self._session, self._gcv_context, key, months[month]
                )
            except calorific.CalorificError as err:
                _LOGGER.warning("calorific values of %s not read: %s", month, shown_text(str(err)))
                failed = failed or is_transient_fetch_error(str(err))
                continue
            for held_station, value in values.items():
                if held_station.ean == station:
                    self._gcv[month] = value
        if failed and not self._gcv:
            # Still nothing for the station, and a file a retry may cure:
            # asked again next tick. One the parser refuses waits a day.
            return
        self._gcv_fetched_at = now

    def _conversion_mode(self) -> str:
        return str(self._data.get(CONF_CONVERSION_MODE, DEFAULT_CONVERSION_MODE))

    def _factor_for(self, kind: MeterKind | None) -> Any:
        """The kWh one meter unit is worth in a month, as a function."""

        def factor(month: str) -> float | None:
            if kind == "energy":
                return 1.0
            return self._m3_factor(month)[0]

        return factor

    def _m3_factor(self, month: str) -> tuple[float | None, str | None]:
        """The kWh one cubic metre is worth in ``month``, and the month the
        value belongs to (the latest published before it while ``month``
        itself is not)."""
        if self._conversion_mode() == CONVERSION_MANUAL:
            value = self._data.get(CONF_CONVERSION_FACTOR)
            return (float(value), None) if value else (None, None)
        if month in self._gcv:
            return self._gcv[month], month
        earlier = [key for key in self._gcv if key < month]
        if not earlier:
            return None, None
        latest = max(earlier)
        return self._gcv[latest], latest

    def _conversion(self, month: str) -> Conversion:
        factor, published = self._m3_factor(month)
        if factor is None:
            return Conversion(factor=None, source="none")
        source = "manual" if self._conversion_mode() == CONVERSION_MANUAL else "station"
        return Conversion(factor=factor, source=source, month=published)

    # ---- month cards --------------------------------------------------------

    def _months_needed(self, today: date) -> list[str]:
        if self.extractor.id == SUPPLIER_CUSTOM:
            # Every month bills on the typed card.
            return []
        start = self.period_start(today)
        current = month_key(today)
        months: list[str] = []
        year, month = start.year, start.month
        while f"{year}-{month:02d}" < current:
            months.append(f"{year}-{month:02d}")
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        months = published_months(months, self.extractor, self.contract, self.region)
        due = belgian_today()
        return months + signing_keys_due(self._data, self.extractor, due, months)

    async def async_fill_month_cards(self, months: list[str]) -> None:
        if self.extractor.id == SUPPLIER_CUSTOM:
            # Nothing to fetch: the typed card is every month's.
            return
        use_archive = bool(self._data.get(CONF_CARD_ARCHIVE, DEFAULT_CARD_ARCHIVE))
        # One fill reads a page or card once for all its months: several of
        # Bolt's variable months can be on one version of its card.
        with memoise_text_fetches({}):
            for month in months:
                # The cache answers a held month at once, and asks again for
                # one it holds as absent once that answer has aged.
                try:
                    await self._months.card(
                        self._session,
                        self.extractor,
                        self.contract,
                        self.region,
                        month,
                        use_archive=use_archive,
                    )
                except (ExtractorError, ArchiveUnavailable) as err:
                    _LOGGER.debug("%s card for %s not read: %s", self.extractor.label, month, err)

    def _month_card(self, month: str) -> SupplierSnapshot | None:
        if self.extractor.id == SUPPLIER_CUSTOM:
            # The typed card is every month's own.
            return self._snapshot
        last = last_month_sold(self.extractor, self.contract, self.region)
        if last is not None and month[:7] > last:
            # No card was published after a withdrawn contract's last one,
            # which bills the months after it, as for an earlier contract.
            # A signing day's key ("2026-09-15") is held by its month.
            month = last
        row = self._months.get(self.extractor.id, self.contract, self.region, month)
        return None if row is None else row.snapshot

    def _signing_card(self) -> SupplierSnapshot | None:
        """The card the contract was signed on, when the entry names a
        signing month the archive can serve: the signing day's where the
        supplier reissues within a month and serves it."""
        keys = signing_keys(self._data, self.extractor)
        signed = self._month_card(keys[0]) if len(keys) > 1 else None
        if signed is None and keys:
            today_month = month_key(dt_util.now().date())
            signing = keys[-1]
            signed = self._snapshot if signing == today_month else self._month_card(signing)
        return signed

    def _energy_for(self, card: SupplierSnapshot, vat_rate: float) -> EnergyRates:
        """The energy leg a card bills this household on at ``vat_rate``, the
        residential rate of the month billed: the signing card's where it is
        held and the contract holds its figures, with the figures the
        household typed from its contract laid over it."""
        signed = self._signing_card()
        return contract_leg(
            card.energy, None if signed is None else signed.energy, self._data, vat_rate
        )

    def _fee_waived(self) -> tuple[date, date] | None:
        """The days the contract pays no supplier fee: the first months the
        card it was signed on waives it for, from its start."""
        return fee_waiver(
            self._signing_card(), parse_date(self._data.get(CONF_CONTRACT_START_DATE))
        )

    def month_price(
        self, month: str, *, own_card: bool = False
    ) -> tuple[PriceBreakdown, float | None] | None:
        """The all-in price of ``month`` and the kWh a cubic metre was worth
        in it, priced the way the running costs price it: the month's own
        card where one is held and prices the household, the current card
        otherwise, or with ``own_card`` not at all. None before the first
        tick has priced the household."""
        snapshot = self._snapshot
        household = self.household
        if snapshot is None or household is None:
            return None
        cards = [snapshot]
        # The custom supplier's typed card prices every month.
        if month != month_key(dt_util.now().date()) and self.extractor.id != SUPPLIER_CUSTOM:
            held = self._month_card(month)
            cards = ([] if held is None else [held]) + ([] if own_card else [snapshot])
        for card in cards:
            try:
                bill = bill_month(
                    month=month,
                    card=card,
                    energy_for=self._energy_for,
                    table=self._index_table,
                    dso=household.dso,
                    annual_kwh=household.annual_kwh,
                    caliber=household.caliber,
                    kwh=0.0,
                    days=0,
                    days_in_year=365,
                )
            except PricingError:
                # A month's own card missing the household's DSO or tier is
                # no better than none, as in the running costs.
                continue
            return bill.breakdown, self._m3_factor(month)[0]
        return None

    # ---- the bill check -------------------------------------------------------

    def _bill_attributes(self) -> Mapping[str, Any] | None:
        """What the sensor of the bill to check shows, or None."""
        entity = bill_checked(self._data)
        state = self.hass.states.get(entity) if entity else None
        return None if state is None else state.attributes

    def _bill_months(self) -> list[str]:
        """The closed months the bill to check covers, whose cards are
        fetched with the year's."""
        attributes = self._bill_attributes()
        period = None if attributes is None else bill_period(attributes)
        if period is None:
            return []
        due = belgian_today()
        # The months before the contract began were billed on an earlier
        # one, which the check does not price.
        began = contract_day(self._data)
        first = "" if began is None else month_key(began)
        months = [m for m in months_between(*period) if card_key_due(m, due) and m >= first]
        return published_months(months, self.extractor, self.contract, self.region)[-BILL_MONTHS:]

    def _bill_rates(self, month: str, unknown: Mapping[str, str]) -> MonthRates | str:
        """What ``month`` is billed on here, for the bill check: its own
        card, the running month's being the one in hand where it is that
        month's (``_running_card``), with the energy leg the contract is
        billed on and the household the last tick priced. A month whose card
        is not held is not priced, rather than on another month's card; nor
        are the lines ``unknown`` names, with why, rather than off the
        month's own card (:meth:`_unknown_terms`)."""
        snapshot = self._snapshot
        household = self.household
        if snapshot is None or household is None:
            return "nothing priced yet"
        running = month == month_key(dt_util.now().date())
        card = self._running_card() if running else self._month_card(month)
        if card is None:
            return f"no card held for {month}"
        priced, price, index = priced_month(card, self._energy_for, self._index_table, month)
        rates = month_rates(
            priced,
            price,
            index,
            is_provisional(card, priced.energy, index, month),
            month=month,
            dso=household.dso,
            annual_kwh=household.annual_kwh,
        )
        rates.update(unknown)
        return rates

    def _unknown_terms(self) -> dict[str, str]:
        """The lines billed off the card the contract was signed on that no
        month can be held to, with why: its read failed just now, or nobody
        holds it and the household did not type its figures."""
        due = belgian_today()
        unread = signing_month_not_read(self, due)
        if unread is not None:
            reason = f"the card of {unread} the contract was signed on is not read"
            return dict.fromkeys((ENERGY, SUPPLIER_FEE), reason)
        lines = terms_not_held(self, due)
        if not lines:
            return {}
        signed = signing_keys(self._data, self.extractor)[-1]
        reason = f"no card is held for {signed}, the month the contract was signed in"
        return dict.fromkeys(lines, reason)

    def check_bill(self) -> BillCheck | None:
        """The bill to check held against the rates priced here, or None
        without one."""
        attributes = self._bill_attributes()
        if attributes is None:
            return None
        unknown = self._unknown_terms()
        return check_bill(
            attributes,
            lambda month: self._bill_rates(month, unknown),
            contract_day(self._data),
        )
