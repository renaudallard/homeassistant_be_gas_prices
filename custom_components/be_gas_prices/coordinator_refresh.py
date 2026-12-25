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

"""How the coordinator's ticks are run: one at a time, each to its end
whatever becomes of the caller that asked for it, and the ones that price
again on what is in hand or fetch whatever its age.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import DOMAIN
from .coordinator_data import CoordinatorData


async def async_settled(entry: ConfigEntry) -> None:
    """Wait out a setup, unload or removal of the entry under way.

    Home Assistant holds the entry's lock through each, and one can bring the
    next, queued behind this wait. So again, until a wait leaves the entry as
    it was."""
    while True:
        before = entry.state, getattr(entry, "runtime_data", None)
        async with entry.setup_lock:
            pass
        if (entry.state, getattr(entry, "runtime_data", None)) == before:
            return


class _RefreshBase(DataUpdateCoordinator[CoordinatorData]):
    """What GasCoordinator is built on."""

    # State GasCoordinator.__init__ creates, as bare annotations: a value
    # here would change what hasattr() and the instance dict see.
    _force_asked: int
    _force_made: int
    _force_refresh: bool
    _gcv_fetched_at: datetime | None
    _index_fetched_at: datetime | None
    _refreshing: asyncio.Task[None] | None
    _reprice_only: bool
    entry: ConfigEntry

    async def _async_refresh(self, *args: Any, **kwargs: Any) -> None:
        """A refresh, to its end even when whoever asked for it is cancelled.

        An automation turned off, reloaded or started over cancels the update
        it waits for. Home Assistant marks the entry failed for that, so its
        sensors were unavailable until the next hourly tick, and arms that
        tick anew: an automation starting over often enough held every one of
        them. So a refresh is a task of the entry's own, which only an unload
        or a stop cancels. Here and not in async_refresh, which the hourly
        tick, a reprice and a forced fetch do not go through."""
        if self.data is None:
            # The first is the setup's own, to be cancelled with it.
            await super()._async_refresh(*args, **kwargs)
            return
        await self._last_one_ended()
        self._refreshing = self.entry.async_create_background_task(
            self.hass, super()._async_refresh(*args, **kwargs), f"{DOMAIN} refresh"
        )
        await _waited_for(self._refreshing)

    async def _last_one_ended(self) -> None:
        """Wait for the refresh a cancelled caller left running, which no
        lock holds any more."""
        if self._refreshing is not None:
            await _ended(self._refreshing)

    async def async_reprice(self, needed: Callable[[], bool]) -> None:
        """A tick that prices again on the card, index and calorific values in
        hand, the meter read, while ``needed`` says one still is: the one
        setup starts once Home Assistant no longer waits on it, which reads
        the meter its own tick left out, and the one the past months' cards
        ask for once fetched. Whichever gets the lock first does the other's
        work too, so a restart whose past months' cards are all in the store
        reads the meter once; cards fetched again land later and their own
        reprice reads it again to price them. Neither asks the supplier or
        Atrias again seconds after a tick did, which would count a card that
        fails twice for one failure, unless a fetch was forced meanwhile. The
        lock async_refresh takes is taken first, so no other refresh waiting
        on it, a Repairs fix flow's forced fetch say, can take the flag meant
        for this one."""
        async with self._debounced_refresh.async_lock():
            await self._last_one_ended()
            if not needed():
                return
            self._reprice_only = True
            try:
                await self._async_refresh(log_failures=True)
            finally:
                self._reprice_only = False

    async def async_force_refresh(self, *, wait: bool = False) -> None:
        """Fetch the card, the index values and the calorific values again,
        whatever their age: by the tick running if it is a full one yet to
        check its card, else by the next one, made full for it; with
        ``wait`` before returning, not for a task of the entry's own. The
        fetch is made even when a caller that waits is cancelled. Settings
        saved meanwhile end it and set the entry up again, which is waited
        for in its place."""
        self._force_refresh = True
        self._force_asked += 1
        self._index_fetched_at = None
        self._gcv_fetched_at = None
        forced = self.entry.async_create_background_task(
            self.hass, self._make_forced_fetch(), f"{DOMAIN} forced fetch"
        )
        if wait:
            await _waited_for(forced)
            await async_settled(self.entry)

    async def _make_forced_fetch(self) -> None:
        """A tick that makes the fetch forced, once the refresh lock is free,
        unless a full tick has checked its card since it was asked and made
        it. Not a requested refresh: Home Assistant drops one whose cooldown
        ends while a long tick holds the lock. And a fetch forced while
        another waits on the lock, a reprice or the fix flow's, is made
        once, so a card that fails is not counted twice for it."""
        asked = self._force_asked
        async with self._debounced_refresh.async_lock():
            # The one left running may have taken the fetch on, still to end.
            await self._last_one_ended()
            if self._force_made >= asked:
                return
            await self._async_refresh(log_failures=True)


async def _ended(task: asyncio.Task[None]) -> None:
    """Wait for a task to end, whichever way, at once if it has."""
    if not task.done():
        await asyncio.wait({task})


async def _waited_for(task: asyncio.Task[None]) -> None:
    """Wait for a task of the entry's. A caller cancelled meanwhile leaves it
    running, and one cancelled with its entry does not cancel the caller."""
    await _ended(task)
    if not task.cancelled():
        task.result()
