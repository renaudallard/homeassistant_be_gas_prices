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

"""A refresh whose caller goes away before it is done: an automation turned
off, reloaded or started over, a browser tab closed during a Repairs retry.
And one its entry goes away under: settings saved, a removal, a stop."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.setup import async_setup_component

from custom_components.be_gas_prices import providers
from custom_components.be_gas_prices.const import DOMAIN
from custom_components.be_gas_prices.coordinator import GasCoordinator
from custom_components.be_gas_prices.providers.base import ExtractorError
from custom_components.be_gas_prices.repairs import RetryFetchFlow
from tests.harness import MockConfigEntry
from tests.test_ha_setup import DATA, _no_card_archive_rows, _setup, fetch

__all__ = ["_no_card_archive_rows", "fetch"]

PRICE = "sensor.engie_flow_current_price"
NOON = pytest.mark.freeze_time("2026-09-15 12:00:00+02:00")


class _SlowSite:
    """A supplier's probe that answers when told to, once told to hang."""

    def __init__(self) -> None:
        self.hang = False
        self.asked = asyncio.Event()
        self.answer = asyncio.Event()
        self.times = 0
        self.at_once = 0
        self.most_at_once = 0

    async def __call__(self, *_args: Any) -> str | None:
        self.times += 1
        self.at_once += 1
        self.most_at_once = max(self.most_at_once, self.at_once)
        self.asked.set()
        try:
            if self.hang:
                await self.answer.wait()
        finally:
            self.at_once -= 1
        return None


@pytest.fixture
def site(fetch: AsyncMock) -> Iterator[_SlowSite]:
    site = _SlowSite()
    stub = replace(providers.EXTRACTORS["engie"], probe=site)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        yield site


async def _due(hass: HomeAssistant, site: _SlowSite, freezer: FrozenDateTimeFactory) -> Any:
    """An entry whose card is due a day on, at a site slow to answer."""
    await async_setup_component(hass, "homeassistant", {})
    entry = await _setup(hass)
    # The hourly tick, long due then, would do the work of the one asked for.
    entry.runtime_data._async_unsub_refresh()
    freezer.tick(timedelta(hours=25))
    site.asked.clear()
    site.times = 0
    site.hang = True
    return entry


async def _cancel(task: asyncio.Task[Any]) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def _all_done(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


def _price(hass: HomeAssistant) -> str:
    state = hass.states.get(PRICE)
    assert state is not None
    return state.state


async def _update_entity(hass: HomeAssistant, _coordinator: GasCoordinator) -> None:
    await hass.services.async_call(
        "homeassistant", "update_entity", {"entity_id": PRICE}, blocking=True
    )


async def _refresh_action(hass: HomeAssistant, _coordinator: GasCoordinator) -> None:
    await hass.services.async_call(DOMAIN, "refresh", {}, blocking=True)


async def _refresh(_hass: HomeAssistant, coordinator: GasCoordinator) -> None:
    await coordinator.async_refresh()


async def _repairs_retry(hass: HomeAssistant, coordinator: GasCoordinator) -> Any:
    flow = RetryFetchFlow(coordinator.entry.entry_id)
    flow.hass = hass
    return await flow.async_step_confirm({})


type _Ask = Callable[[HomeAssistant, GasCoordinator], Awaitable[Any]]


async def _asking(hass: HomeAssistant, ask: _Ask, coordinator: GasCoordinator) -> Any:
    return await ask(hass, coordinator)


@NOON
@pytest.mark.parametrize("ask", [_update_entity, _refresh_action, _refresh, _repairs_retry])
async def test_a_refresh_ends_when_its_caller_is_cancelled(
    hass: HomeAssistant,
    fetch: AsyncMock,
    site: _SlowSite,
    freezer: FrozenDateTimeFactory,
    ask: _Ask,
) -> None:
    """Cancelled with its caller, it left the entry failed: every sensor was
    unavailable from its next state write to the next hourly tick."""
    entry = await _due(hass, site, freezer)
    coordinator = entry.runtime_data
    fetched = fetch.await_count
    caller = hass.async_create_task(_asking(hass, ask, coordinator))
    await site.asked.wait()
    await _cancel(caller)
    coordinator.async_update_listeners()
    assert coordinator.last_update_success is True
    assert _price(hass) != "unavailable"
    site.answer.set()
    await _all_done(hass)
    assert fetch.await_count == fetched + 1
    assert coordinator.snapshot_age() == timedelta(0)
    assert coordinator.last_update_success is True
    assert coordinator.fetch_held_for() == timedelta(minutes=15)


@NOON
@pytest.mark.parametrize("ask", [_refresh_action, _refresh])
async def test_an_automation_starting_over_does_not_fetch_each_time(
    hass: HomeAssistant,
    fetch: AsyncMock,
    site: _SlowSite,
    freezer: FrozenDateTimeFactory,
    ask: _Ask,
) -> None:
    """Each trigger cancels the update of the one before. Every one of them
    asked the supplier, and none was ever done."""
    entry = await _due(hass, site, freezer)
    coordinator = entry.runtime_data
    fetched = fetch.await_count
    for _ in range(10):
        caller = hass.async_create_task(_asking(hass, ask, coordinator))
        for _spin in range(20):
            await asyncio.sleep(0)
        await _cancel(caller)
    assert site.times == 1
    site.answer.set()
    await _all_done(hass)
    assert site.times == 1
    assert fetch.await_count == fetched + 1
    assert coordinator.last_update_success is True


@NOON
async def test_the_next_refresh_waits_for_the_one_left_running(
    hass: HomeAssistant, fetch: AsyncMock, site: _SlowSite, freezer: FrozenDateTimeFactory
) -> None:
    """The caller of the first gone, no lock holds it: the next one waits for
    it all the same, and finds its work done."""
    entry = await _due(hass, site, freezer)
    coordinator = entry.runtime_data
    fetched = fetch.await_count
    first = hass.async_create_task(coordinator.async_refresh())
    await site.asked.wait()
    await _cancel(first)
    second = hass.async_create_task(coordinator.async_refresh())
    forced = hass.async_create_task(coordinator.async_force_refresh(wait=True))
    reprice = hass.async_create_task(coordinator.async_reprice(lambda: True))
    for _ in range(20):
        await asyncio.sleep(0)
    assert not second.done() and not forced.done() and not reprice.done()
    site.answer.set()
    await asyncio.gather(second, forced, reprice)
    assert site.most_at_once == 1
    assert fetch.await_count == fetched + 1
    assert coordinator.last_update_success is True


@NOON
async def test_a_forced_fetch_is_made_though_its_caller_left_while_it_waited(
    hass: HomeAssistant, fetch: AsyncMock, site: _SlowSite, freezer: FrozenDateTimeFactory
) -> None:
    """Asked for while the card is already being fetched and that fetch
    fails, the action makes one of its own. Cancelled before its turn, it
    made none and the button was refused until the next hourly tick."""
    entry = await _due(hass, site, freezer)
    coordinator = entry.runtime_data
    site.hang = False
    card, asked, answer = fetch.return_value, asyncio.Event(), asyncio.Event()

    async def fails_once(*_args: Any) -> Any:
        if not asked.is_set():
            asked.set()
            await answer.wait()
            raise ExtractorError("network error fetching https://x: timeout")
        return card

    fetch.side_effect = fails_once
    first = hass.async_create_task(coordinator.async_force_refresh(wait=True))
    await asked.wait()
    waiting = hass.async_create_task(coordinator.async_force_refresh(wait=True))
    await asyncio.sleep(0)
    await _cancel(waiting)
    answer.set()
    await first
    await _all_done(hass)
    assert coordinator.last_error == ""
    assert coordinator.snapshot_age() == timedelta(0)
    assert coordinator.fetch_held_for() == timedelta(minutes=15)


@NOON
@pytest.mark.parametrize("ask", [_refresh_action, _repairs_retry])
async def test_a_fetch_the_refresh_left_running_took_on_is_waited_for(
    hass: HomeAssistant,
    fetch: AsyncMock,
    site: _SlowSite,
    freezer: FrozenDateTimeFactory,
    ask: _Ask,
) -> None:
    """Asked for while a refresh is at its card, the fetch is that one's, and
    done when it is: not when its caller is cancelled."""
    entry = await _due(hass, site, freezer)
    coordinator = entry.runtime_data
    freezer.tick(timedelta(days=9))
    coordinator._async_unsub_refresh()
    assert coordinator.snapshot_stale()
    card, fetched = fetch.return_value, fetch.await_count
    asked, answer = asyncio.Event(), asyncio.Event()

    async def slow(*_args: Any) -> Any:
        asked.set()
        await answer.wait()
        return card

    fetch.side_effect = slow
    first = hass.async_create_task(_update_entity(hass, coordinator))
    await site.asked.wait()
    second = hass.async_create_task(_asking(hass, ask, coordinator))
    for _ in range(20):
        await asyncio.sleep(0)
    site.answer.set()
    await asked.wait()
    await _cancel(first)
    for _ in range(20):
        await asyncio.sleep(0)
    assert not second.done()
    answer.set()
    result = await second
    assert coordinator.snapshot_age() == timedelta(0)
    assert fetch.await_count == fetched + 1
    if ask is _repairs_retry:
        assert result["type"] == "create_entry"


@NOON
@pytest.mark.parametrize("ask", [_refresh_action, _repairs_retry])
async def test_settings_saved_during_a_fetch_are_waited_for(
    hass: HomeAssistant,
    fetch: AsyncMock,
    site: _SlowSite,
    freezer: FrozenDateTimeFactory,
    ask: _Ask,
) -> None:
    """The reload ends the fetch. Whoever waits for it comes back once the
    entry is set up again, not to sensors unavailable in between."""
    entry = await _due(hass, site, freezer)
    old = entry.runtime_data
    # Old enough for its Repairs card: the retry looks at the new setup's.
    freezer.tick(timedelta(days=9))
    old._async_unsub_refresh()
    assert old.snapshot_stale()
    caller = hass.async_create_task(_asking(hass, ask, old))
    await site.asked.wait()
    site.asked.clear()
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "annual_consumption_kwh": 15_000.0}
    )
    await site.asked.wait()
    for _ in range(20):
        await asyncio.sleep(0)
    assert entry.state is ConfigEntryState.SETUP_IN_PROGRESS
    assert not caller.done()
    site.answer.set()
    result = await caller
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data is not old
    assert _price(hass) != "unavailable"
    if ask is _repairs_retry:
        assert result["type"] == "create_entry"
    await _all_done(hass)
    assert entry.runtime_data.last_update_success is True
    assert site.most_at_once == 1


@NOON
async def test_a_reload_of_the_entry_set_up_again_is_waited_for_too(
    hass: HomeAssistant, fetch: AsyncMock, site: _SlowSite, freezer: FrozenDateTimeFactory
) -> None:
    """Asked for while the setup the saved settings brought still runs, it
    queues behind whoever already waits for that one."""
    entry = await _due(hass, site, freezer)
    caller = hass.async_create_task(_asking(hass, _refresh_action, entry.runtime_data))
    await site.asked.wait()
    site.asked.clear()
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "annual_consumption_kwh": 15_000.0}
    )
    await site.asked.wait()
    for _ in range(20):
        await asyncio.sleep(0)
    reload = hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))
    await asyncio.sleep(0)
    site.asked.clear()
    first, site.answer = site.answer, asyncio.Event()
    first.set()
    await site.asked.wait()
    for _ in range(20):
        await asyncio.sleep(0)
    assert entry.state is ConfigEntryState.SETUP_IN_PROGRESS
    assert not caller.done()
    site.answer.set()
    await asyncio.gather(caller, reload)
    assert entry.state is ConfigEntryState.LOADED


@NOON
@pytest.mark.parametrize("ask", [_refresh_action, _repairs_retry, _refresh])
async def test_an_entry_removed_during_a_refresh_takes_it_along(
    hass: HomeAssistant,
    fetch: AsyncMock,
    site: _SlowSite,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    ask: _Ask,
) -> None:
    """Nothing follows it either: the refresh waiting its turn starts none
    on the entry that is gone."""
    entry = await _due(hass, site, freezer)
    coordinator = entry.runtime_data
    fetched = fetch.await_count
    caller = hass.async_create_task(_asking(hass, ask, coordinator))
    await site.asked.wait()
    waiting = hass.async_create_task(coordinator.async_refresh())
    await hass.config_entries.async_remove(entry.entry_id)
    await asyncio.gather(caller, waiting)
    site.answer.set()
    await _all_done(hass)
    assert site.at_once == 0 and site.times == 1
    assert fetch.await_count == fetched
    assert f"{DOMAIN}.{entry.entry_id}" not in hass_storage


@NOON
@pytest.mark.parametrize("writes", [1, 2])
@pytest.mark.parametrize("leave", ["async_remove", "async_reload"])
async def test_an_unload_waits_for_the_store_being_written(
    hass: HomeAssistant,
    fetch: AsyncMock,
    hass_storage: dict[str, Any],
    leave: str,
    writes: int,
) -> None:
    """A removal deleted the file, and the thread writing it put it back for
    good; a reload read the file as it was before."""
    entry = await _setup(hass)
    key = f"{DOMAIN}.{entry.entry_id}"
    write = Store._async_write_data
    begun, go_on = asyncio.Event(), asyncio.Event()
    written: list[str] = []

    async def _slow(store: Store[Any], data: dict[str, Any]) -> None:
        if store.key == key and not go_on.is_set():
            begun.set()
            await go_on.wait()
            written.append(entry.state.value)
        await write(store, data)

    with patch.object(Store, "_async_write_data", _slow):
        saves = [hass.async_create_task(entry.runtime_data.async_save()) for _ in range(writes)]
        await begun.wait()
        left = hass.async_create_task(getattr(hass.config_entries, leave)(entry.entry_id))
        for _ in range(50):
            await asyncio.sleep(0)
        assert not left.done()
        assert entry.state is ConfigEntryState.UNLOAD_IN_PROGRESS
        go_on.set()
        await asyncio.gather(left, *saves)
        await _all_done(hass)
    assert written == [ConfigEntryState.UNLOAD_IN_PROGRESS.value]
    assert (key in hass_storage) is (leave == "async_reload")


@NOON
async def test_a_stop_ends_a_refresh_its_caller_left_running(
    hass: HomeAssistant, fetch: AsyncMock, site: _SlowSite, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _due(hass, site, freezer)
    fetched = fetch.await_count
    caller = hass.async_create_task(entry.runtime_data.async_refresh())
    await site.asked.wait()
    await _cancel(caller)
    assert site.at_once == 1
    await hass.async_stop(force=True)
    assert site.at_once == 0 and site.times == 1
    assert fetch.await_count == fetched


@NOON
async def test_the_setup_takes_its_own_refresh_along(
    hass: HomeAssistant, fetch: AsyncMock, site: _SlowSite
) -> None:
    """A stop during the setup cancels it. Its refresh alone cancelled would
    read as a fetch that failed, and the setup go on."""
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    entry.add_to_hass(hass)
    site.hang = True
    setup = hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
    await site.asked.wait()
    assert entry.runtime_data._refreshing is None
    setup.cancel()
    await asyncio.gather(setup, return_exceptions=True)
    assert site.at_once == 0
    assert entry.state is not ConfigEntryState.LOADED
