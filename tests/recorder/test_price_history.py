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

"""The price history of December written again once its index lands in
January, through a real recorder."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_gas_prices import providers
from custom_components.be_gas_prices.const import (
    CONF_ANNUAL_CONSUMPTION_KWH,
    CONF_CARD_ARCHIVE,
    CONF_CONTRACT,
    CONF_CONTRACT_START_DATE,
    CONF_CONVERSION_FACTOR,
    CONF_CONVERSION_MODE,
    CONF_DSO,
    CONF_GAS_METER,
    CONF_REGION,
    CONF_SUPPLIER,
    CONF_YTD_FROM_CONTRACT_START,
    CONVERSION_MANUAL,
    DOMAIN,
    DSO_ORES,
    REGION_WALLONIA,
)
from custom_components.be_gas_prices.providers import engie
from custom_components.be_gas_prices.providers.base import SupplierSnapshot
from tests.harness import MockConfigEntry, async_wait_recording_done
from tests.recorder.test_gas_meter import METER, _card, _zone

pytestmark = pytest.mark.timeout(method="thread")

_PRICE = "sensor.engie_flow_current_price"


def _of(month: str) -> SupplierSnapshot:
    year, number = (int(part) for part in month.split("-"))
    last = date(year + number // 12, number % 12 + 1, 1).toordinal() - 1
    return replace(_card(), publication_label=month, valid_until=date.fromordinal(last))


async def _december(hass: HomeAssistant) -> list[Any]:
    await async_wait_recording_done(hass)
    first = dt_util.as_utc(dt_util.start_of_local_day(date(2026, 12, 1)))
    end = dt_util.as_utc(dt_util.start_of_local_day(date(2027, 1, 1)))
    got = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, first, end, {_PRICE}, "hour", None, {"mean"}
    )
    return list(got.get(_PRICE, []))


@pytest.mark.freeze_time("2026-12-20 10:30:00+01:00")
async def test_december_is_written_again_once_its_index_lands(
    recorder_mock: Any, hass: HomeAssistant, enable_custom_integrations: None, freezer: Any
) -> None:
    """While December runs it is priced on November's ZTPDAM; once January
    has begun the yearly backfill no longer reaches it, and the check writes
    it on December's own value."""
    await _zone(hass)
    index = {"ZTPDAM": {"2026-11": 40.0}}
    current = {"card": _of("2026-12")}
    stub = replace(
        engie.EXTRACTOR,
        fetch=AsyncMock(side_effect=lambda *_a, **_k: current["card"]),
        fetch_index=AsyncMock(side_effect=lambda *_a, **_k: {k: dict(v) for k, v in index.items()}),
        fetch_for_month=AsyncMock(
            side_effect=lambda _s, _c, _r, first: (
                _of(f"{first:%Y-%m}") if first == date(2026, 12, 1) else None
            )
        ),
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Engie Flow",
        data={
            CONF_REGION: REGION_WALLONIA,
            CONF_DSO: DSO_ORES,
            CONF_SUPPLIER: "engie",
            CONF_CONTRACT: "engie_flow",
            CONF_ANNUAL_CONSUMPTION_KWH: 17000.0,
            CONF_CONVERSION_MODE: CONVERSION_MANUAL,
            CONF_CONVERSION_FACTOR: 11.5,
            CONF_CARD_ARCHIVE: False,
            CONF_GAS_METER: METER,
            # The year's history from December alone: a whole year through
            # the recorder is minutes of work.
            CONF_CONTRACT_START_DATE: "2026-12-01",
            CONF_YTD_FROM_CONTRACT_START: True,
        },
    )
    entry.add_to_hass(hass)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        coordinator = entry.runtime_data
        # Setup's follow-up refresh began the watch, and stored it.
        assert coordinator.price_history_since == date(2026, 12, 1)
        stored = await coordinator._store.async_load()
        assert stored is not None and stored["price_history"]["since"] == "2026-12-01"
        running = coordinator.month_price("2026-12")
        assert running is not None
        drawn = await _december(hass)
        assert drawn and {round(row["mean"], 6) for row in drawn} == {round(running[0].all_in, 6)}

        freezer.move_to("2027-01-10 10:30:00+01:00")
        index["ZTPDAM"]["2026-12"] = 90.0
        current["card"] = _of("2027-01")
        # The recorder compiles no hour while the clock jumps: the history
        # may reach the hour that has just ended, as it would have.
        now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        with patch(
            "custom_components.be_gas_prices.backfill._backfill_end", AsyncMock(return_value=now)
        ):
            await coordinator.async_refresh()
            await hass.async_block_till_done(wait_background_tasks=True)
        settled = coordinator.month_price("2026-12", own_card=True)
        assert settled is not None and settled[0].all_in > running[0].all_in
        december = await _december(hass)
        assert len(december) == 31 * 24
        assert {round(row["mean"], 6) for row in december} == {round(settled[0].all_in, 6)}
        assert coordinator.price_history["2026-12"].startswith("settled ")
