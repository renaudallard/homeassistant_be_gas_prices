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

"""Setting an entry up in Home Assistant and reading its sensors."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator
from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.loader import async_get_integration
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError
from homeassistant.util.json import SerializationError

from custom_components.be_gas_prices import (
    calorific,
    diagnostics,
    excise_law,
    fluvius,
    issues,
    law_archive,
    month_cards,
    providers,
    snapshot_codec,
    tarbel,
    vat_rates,
)
from custom_components.be_gas_prices.compare import IndexCache, Quote, quote_contract
from custom_components.be_gas_prices.const import (
    CONF_ANNUAL_CONSUMPTION_KWH,
    CONF_CARD_ARCHIVE,
    CONF_CONTRACT,
    CONF_CONTRACT_END_DATE,
    CONF_CONTRACT_START_DATE,
    CONF_CONVERSION_FACTOR,
    CONF_CONVERSION_MODE,
    CONF_CUSTOM_EXCISE_LOW,
    CONF_CUSTOM_NETWORK_FROM_SHEET,
    CONF_CUSTOM_PRICE,
    CONF_CUSTOM_T1_FIXED,
    CONF_CUSTOM_T1_PROP,
    CONF_CUSTOM_T2_FIXED,
    CONF_CUSTOM_T2_PROP,
    CONF_CUSTOM_TRANSPORT,
    CONF_DAILY_COMPARE,
    CONF_DSO,
    CONF_GAS_METER,
    CONF_MANUAL_FACTOR,
    CONF_MANUAL_PRICE,
    CONF_POSTCODE,
    CONF_PREVIOUS_CONTRACTS,
    CONF_REGION,
    CONF_STATION,
    CONF_SUPPLIER,
    CONF_TARIFF_CARD_DATE,
    CONF_YTD_FROM_CONTRACT_START,
    CONVERSION_MANUAL,
    CONVERSION_STATION,
    CUSTOM_CONTRACT,
    DOMAIN,
    DSO_FLUVIUS_IMEWO,
    DSO_ORES,
    DSO_RESA,
    DSO_SIBELGA,
    REGION_FLANDERS,
    REGION_WALLONIA,
    SOCIAL_CONTRACT,
    SUPPLIER_CUSTOM,
    SUPPLIER_SOCIAL,
    TIER_T1,
    TIER_T2,
    VAT_RATE_REDUCED,
)
from custom_components.be_gas_prices.contract_periods import record_switch, remove_last_switch
from custom_components.be_gas_prices.coordinator import GasCoordinator
from custom_components.be_gas_prices.gas_meter import RecorderUnavailable
from custom_components.be_gas_prices.markdown_text import escape_markdown
from custom_components.be_gas_prices.month_cards import (
    ArchivedRow,
    ArchiveUnavailable,
    MonthCard,
    NoArchivedRow,
)
from custom_components.be_gas_prices.providers import _pdf, eneco, engie, octaplus, social
from custom_components.be_gas_prices.providers._rates import FixedRates, IndexedRates
from custom_components.be_gas_prices.providers.base import (
    CardNotListedError,
    CardNotReadableError,
    ExtractorError,
    MinimumFee,
    OtherRegionCardError,
    SupplierSnapshot,
)
from custom_components.be_gas_prices.running_costs import Household
from custom_components.be_gas_prices.snapshot_codec import snapshot_to_json
from tests import fixture_text
from tests.harness import MockConfigEntry, async_fire_time_changed
from tests.test_eneco import _fetched_index
from tests.test_markdown_text import BODY, STATUS

TABLE = {"ZTPDAM": {"2026-07": 53.116, "2026-08": 61.537}}
DATA = {
    CONF_REGION: REGION_WALLONIA,
    CONF_DSO: DSO_ORES,
    CONF_SUPPLIER: "engie",
    CONF_CONTRACT: "engie_flow",
    CONF_ANNUAL_CONSUMPTION_KWH: 17_000.0,
    CONF_CONVERSION_MODE: CONVERSION_MANUAL,
    CONF_CONVERSION_FACTOR: 11.5,
    CONF_CARD_ARCHIVE: False,
}


@pytest.fixture(autouse=True)
def _no_card_archive_rows() -> Iterator[None]:
    """An entry that lets the card archive be read asks it for its past
    months' cards in the background, and for a stand-in when its card cannot
    be read; no test here may reach the network."""
    with (
        patch(
            "custom_components.be_gas_prices.month_cards.fetch_archived_card",
            AsyncMock(return_value=None),
        ),
        # An earlier contract's card is read through the name contract_periods
        # imported, which the patch above does not reach.
        patch(
            "custom_components.be_gas_prices.contract_periods.fetch_archived_card",
            AsyncMock(return_value=None),
        ),
        patch(
            "custom_components.be_gas_prices.coordinator_card.fetch_archived_row",
            AsyncMock(return_value=None),
        ),
    ):
        yield


def let_the_fetch_interval_pass(coordinator: GasCoordinator) -> None:
    """Have the coordinator's next refresh run a full tick, as it does once
    ``MIN_FETCH_INTERVAL``, a quarter of an hour, has passed since the last."""
    coordinator._last_fetch_at = None


@pytest.fixture
def fetch() -> Iterator[AsyncMock]:
    snapshot = engie.parse_snapshot(
        "engie_flow", REGION_WALLONIA, fixture_text("engie", "G_FLOW_R_GREY_C_I_24_W_F_202609.pdf")
    )
    fetch = AsyncMock(return_value=snapshot)
    stub = replace(
        engie.EXTRACTOR,
        fetch=fetch,
        fetch_index=AsyncMock(return_value=TABLE),
        fetch_for_month=None,
    )
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        yield fetch


async def _setup(hass: HomeAssistant, data: dict[str, Any] | None = None) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=data or DATA)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    # Setup's own refresh reads no meter; the one that does runs after it.
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_sensors_price_the_household(hass: HomeAssistant, fetch: AsyncMock) -> None:
    await _setup(hass)
    price = hass.states.get("sensor.engie_flow_current_price")
    assert price is not None
    # September's ZTPDAM is not out: priced at August's 61,537, which is the
    # card's own figure, plus ORES T2 at 17 000 kWh, transport, the slice
    # excise and the Walloon connection fee.
    expected = 0.07643 + 0.02206 + 0.00165 + 0.0111936 + 0.000075
    assert float(price.state) == pytest.approx(expected, abs=5e-6)
    assert price.attributes["tier"] == "t2"
    assert price.attributes["index_month"] == "2026-08"
    assert price.attributes["price_provisional"] is True
    per_m3 = hass.states.get("sensor.engie_flow_current_price_per_m3")
    assert per_m3 is not None
    assert float(per_m3.state) == pytest.approx(expected * 11.5, abs=1e-4)
    fixed = hass.states.get("sensor.engie_flow_fixed_costs_per_year")
    assert fixed is not None
    assert float(fixed.state) == pytest.approx(50.0 + 140.93)
    # No meter: the running costs are unknown rather than zero.
    cost = hass.states.get("sensor.engie_flow_current_year_cost")
    assert cost is not None and cost.state == "unknown"
    # The rolling year cost prices the volume typed at setup instead.
    rolling = hass.states.get("sensor.engie_flow_rolling_year_cost")
    assert rolling is not None
    assert float(rolling.state) == pytest.approx(17_000.0 * expected + 50.0 + 140.93, abs=0.1)
    assert rolling.attributes["volume_basis"] == "entered"


@pytest.mark.freeze_time("2026-10-15 10:00:00+02:00")
async def test_a_protected_household_is_priced_on_the_social_tariff(hass: HomeAssistant) -> None:
    """October 2026 in Flanders: the CREG's 6,082 c/kWh and the protected
    excise, 3,09 EUR/MWh with VAT, and no fixed cost at all, the Fluvius
    data management fee included."""
    text = fixture_text("social", "G-TSS-FR-2026-Q4.pdf")
    data = {
        **DATA,
        CONF_REGION: REGION_FLANDERS,
        CONF_DSO: DSO_FLUVIUS_IMEWO,
        CONF_SUPPLIER: SUPPLIER_SOCIAL,
        CONF_CONTRACT: SOCIAL_CONTRACT,
    }
    with patch.object(social, "fetch_pdf_text", AsyncMock(return_value=text)):
        entry = MockConfigEntry(domain=DOMAIN, title="Social tariff", data=data)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    price = hass.states.get("sensor.social_tariff_current_price")
    assert price is not None
    assert float(price.state) == pytest.approx(0.06082 + 0.0032754, abs=5e-6)
    fixed = hass.states.get("sensor.social_tariff_fixed_costs_per_year")
    assert fixed is not None and float(fixed.state) == 0.0


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_failing_supplier_keeps_the_last_card(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    fetch.side_effect = ExtractorError("Engie: variable price block or formula not found")
    for _ in range(2):
        # Each press is a fetch of its own.
        await coordinator.async_force_refresh()
        freezer.tick(timedelta(seconds=11))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert fetch.await_count == 3
    price = hass.states.get("sensor.engie_flow_current_price")
    assert price is not None and price.state != "unavailable"
    assert price.attributes["last_error"].startswith("Engie:")
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"extractor_failed_{entry.entry_id}")
    assert issue is not None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_network_failure_keeps_an_unreadable_card_marked(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """A timeout between two fetches of a card published as images says
    nothing about the card: its Repairs card is not swapped for the one about
    a layout change."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    issues = ir.async_get(hass)
    fetch.side_effect = CardNotReadableError("card has no text layer")
    for _ in range(2):
        await coordinator.async_force_refresh(wait=True)
    fetch.side_effect = ExtractorError("network error fetching https://x: timeout")
    await coordinator.async_force_refresh(wait=True)
    assert issues.async_get_issue(DOMAIN, f"extractor_unreadable_{entry.entry_id}") is not None
    assert issues.async_get_issue(DOMAIN, f"extractor_failed_{entry.entry_id}") is None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize(
    "error",
    [
        ExtractorError("HTTP 404 fetching https://x/card.pdf"),
        ExtractorError("HTTP 410 fetching https://x/card.pdf"),
        ExtractorError("expected a PDF at https://x/card.pdf, got a web page"),
        # The supplier's listing names no card for the product, as
        # Elegant's can.
        CardNotListedError("Engie: no Flow gas card on the listing"),
    ],
)
async def test_a_card_gone_from_its_address_is_no_layout_change(
    hass: HomeAssistant, fetch: AsyncMock, hass_storage: dict[str, Any], error: ExtractorError
) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    issues = ir.async_get(hass)
    fetch.side_effect = error
    await coordinator.async_force_refresh(wait=True)
    assert issues.async_get_issue(DOMAIN, f"extractor_card_missing_{entry.entry_id}") is not None
    assert issues.async_get_issue(DOMAIN, f"extractor_failed_{entry.entry_id}") is None
    assert hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]["missing"] is True
    # A timeout says nothing about the card: the card stays as it was.
    fetch.side_effect = ExtractorError("network error fetching https://x: timeout")
    await coordinator.async_force_refresh(wait=True)
    assert issues.async_get_issue(DOMAIN, f"extractor_card_missing_{entry.entry_id}") is not None
    assert issues.async_get_issue(DOMAIN, f"extractor_unreachable_{entry.entry_id}") is None
    # A parse failure is a layout change again.
    fetch.side_effect = ExtractorError("Engie: variable price block or formula not found")
    await coordinator.async_force_refresh(wait=True)
    assert issues.async_get_issue(DOMAIN, f"extractor_card_missing_{entry.entry_id}") is None
    assert issues.async_get_issue(DOMAIN, f"extractor_failed_{entry.entry_id}") is not None
    fetch.side_effect = None
    await coordinator.async_force_refresh(wait=True)
    assert issues.async_get_issue(DOMAIN, f"extractor_failed_{entry.entry_id}") is None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize(
    "outage",
    [
        ExtractorError("network error fetching https://x: timeout"),
        ExtractorError("HTTP 503 fetching https://x/card.pdf"),
    ],
)
async def test_a_site_not_answering_twice_is_unreachable(
    hass: HomeAssistant, fetch: AsyncMock, hass_storage: dict[str, Any], outage: Exception
) -> None:
    """The card saying the supplier cannot be reached waits for a second
    failure in a row, leaves the card the last answer raised as it was while
    it shows, ignored by the user here, and goes with the next answer."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    issues = ir.async_get(hass)
    unreachable = f"extractor_unreachable_{entry.entry_id}"
    failed = f"extractor_failed_{entry.entry_id}"

    def ignored() -> bool:
        issue = issues.async_get_issue(DOMAIN, failed)
        assert issue is not None
        return issue.dismissed_version is not None

    fetch.side_effect = ExtractorError("Engie: variable price block or formula not found")
    await coordinator.async_force_refresh(wait=True)
    ir.async_ignore_issue(hass, DOMAIN, failed, True)
    fetch.side_effect = outage
    await coordinator.async_force_refresh(wait=True)
    assert issues.async_get_issue(DOMAIN, unreachable) is None
    assert ignored()
    await coordinator.async_force_refresh(wait=True)
    assert issues.async_get_issue(DOMAIN, unreachable) is not None
    assert ignored()
    assert hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]["unreachable"] == 2
    # The site answers with the card that does not parse.
    fetch.side_effect = ExtractorError("Engie: variable price block or formula not found")
    await coordinator.async_force_refresh(wait=True)
    assert issues.async_get_issue(DOMAIN, unreachable) is None
    assert ignored()
    fetch.side_effect = None
    await coordinator.async_force_refresh(wait=True)
    assert issues.async_get_issue(DOMAIN, failed) is None
    assert coordinator.unreachable == 0


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_probe_answering_ends_a_run_of_unanswered_fetches(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """The site answers again with the card in hand, so nothing is fetched:
    the card saying it cannot be reached goes all the same."""
    probe = AsyncMock(return_value="etag-1")
    stub = replace(providers.EXTRACTORS["engie"], probe=probe)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        entry = await _setup(hass)
        coordinator = entry.runtime_data
        key = f"extractor_unreachable_{entry.entry_id}"
        issues = ir.async_get(hass)
        # A probe answers None when the site does not answer.
        probe.return_value = None
        fetch.side_effect = ExtractorError("network error fetching https://x: timeout")
        for step in (timedelta(hours=25), timedelta(hours=1)):
            freezer.tick(step)
            async_fire_time_changed(hass)
            await hass.async_block_till_done()
        assert coordinator.unreachable == 2
        assert issues.async_get_issue(DOMAIN, key) is not None
        fetches = fetch.await_count
        probe.return_value = "etag-1"
        freezer.tick(timedelta(hours=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert fetch.await_count == fetches
    assert coordinator.unreachable == 0
    assert issues.async_get_issue(DOMAIN, key) is None


@pytest.mark.freeze_time("2026-11-02 10:00:00+01:00")
async def test_a_site_not_answering_at_the_month_start_is_not_held(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """The month-start hold is for a card late or changed, not for a site
    that does not answer."""
    await hass.config.async_set_time_zone("Europe/Brussels")
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    fetch.side_effect = ExtractorError("network error fetching https://x: timeout")
    for _ in range(2):
        await coordinator.async_force_refresh(wait=True)
    key = f"extractor_unreachable_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, key) is not None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_count_of_unanswered_fetches_stays_through_a_restart(
    hass: HomeAssistant, fetch: AsyncMock, hass_storage: dict[str, Any]
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    key = f"{DOMAIN}.{entry.entry_id}"
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {"unreachable": 1, "failures_for": ["engie", "engie_flow", REGION_WALLONIA]},
    }
    fetch.side_effect = ExtractorError("network error fetching https://x: timeout")
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"extractor_unreachable_{entry.entry_id}")
    assert issue is not None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize("restarted", [True, False], ids=["restarted", "reloaded"])
async def test_a_card_raised_under_its_old_name_goes_at_setup(
    hass: HomeAssistant, fetch: AsyncMock, hass_storage: dict[str, Any], restarted: bool
) -> None:
    """Up to 2026.12.15 three cards had names of their own; electricity's
    are raised in their place, the first tick raising one that still holds.
    After the update's restart an old card is a row the registry loaded,
    inactive and here ignored; after a reload it is still active. The
    ignore does not carry over to the new name."""
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    entry.add_to_hass(hass)
    issues = ir.async_get(hass)
    old = ("card_missing", "card_unreadable", "card_unreadable_no_prices")
    if restarted:
        # The registry's store as an earlier run left it, loaded as at a
        # restart. The test store skips the registry's migration, so a row
        # carries what each version reads, config_entry_id since layout 1.3
        # and config_subentry_id since 1.4.
        hass_storage[ir.STORAGE_KEY] = {
            "version": 1,
            "minor_version": ir.STORAGE_VERSION_MINOR,
            "key": ir.STORAGE_KEY,
            "data": {
                "issues": [
                    {
                        "config_entry_id": None,
                        "config_subentry_id": None,
                        "created": dt_util.utcnow().isoformat(),
                        "dismissed_version": "2026.12.0",
                        "domain": DOMAIN,
                        "is_persistent": False,
                        "issue_id": f"{name}_{entry.entry_id}",
                    }
                    for name in old
                ]
            },
        }
        await issues.async_load()
        for name in old:
            issue = issues.issues.get((DOMAIN, f"{name}_{entry.entry_id}"))
            assert issue is not None and not issue.active and issue.dismissed_version
    for name in old:
        key = f"{name}_{entry.entry_id}"
        if not restarted:
            ir.async_create_issue(
                hass,
                DOMAIN,
                key,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=name,
            )
    fetch.side_effect = CardNotListedError("Engie: no Flow gas card on the listing")
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    for name in old:
        assert (DOMAIN, f"{name}_{entry.entry_id}") not in issues.issues
    issue = issues.async_get_issue(DOMAIN, f"extractor_card_missing_{entry.entry_id}")
    assert issue is not None and issue.active and issue.dismissed_version is None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_missing_card_stays_named_through_a_restart(
    hass: HomeAssistant, fetch: AsyncMock, hass_storage: dict[str, Any]
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    key = f"{DOMAIN}.{entry.entry_id}"
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "failures": 1,
            "missing": True,
            "failures_for": ["engie", "engie_flow", REGION_WALLONIA],
        },
    }
    fetch.side_effect = ExtractorError("HTTP 404 fetching https://x/card.pdf")
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, f"extractor_card_missing_{entry.entry_id}") is not None
    assert issues.async_get_issue(DOMAIN, f"extractor_failed_{entry.entry_id}") is None


@pytest.mark.parametrize(
    ("message", "missing"),
    [
        ("HTTP 404 fetching https://x", True),
        ("HTTP 410 fetching https://x", True),
        ("HTTP 403 fetching https://x", False),
        ("HTTP 500 fetching https://x", False),
        ("expected a PDF at https://x, got a web page", True),
        ("expected a PDF at https://x/card.pdf?download=1, got a web page", True),
        ("expected a PDF at https://x, got 13 bytes of something else", False),
        ("Engie: variable price block or formula not found", False),
    ],
)
def test_what_counts_as_a_missing_card(message: str, missing: bool) -> None:
    assert _pdf.is_missing_card_error(message) is missing


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_an_unexpected_error_keeps_the_last_card(
    hass: HomeAssistant, fetch: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    """A parser that trips over a card it does not expect fails like one
    that refuses it: the held card keeps pricing, the failure is counted
    towards the layout card, and its traceback is logged."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    fetch.side_effect = ValueError("could not convert string to float: '-'")
    for _ in range(2):
        await coordinator.async_force_refresh(wait=True)
    price = hass.states.get("sensor.engie_flow_current_price")
    assert price is not None and price.state != "unavailable"
    assert "could not convert" in price.attributes["last_error"]
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"extractor_failed_{entry.entry_id}")
    assert issue is not None
    assert "Traceback" in caplog.text


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_card_stored_before_a_schema_bump_still_prices(
    hass: HomeAssistant,
    fetch: AsyncMock,
    hass_storage: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The release after a bump that adds a field: the supplier down at the
    restart, the card the older release stored keeps pricing."""
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    key = f"{DOMAIN}.{entry.entry_id}"
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "snapshot": snapshot_to_json(fetch.return_value),
            "fetched_at": "2026-09-14T08:00:00+00:00",
        },
    }
    monkeypatch.setattr(
        snapshot_codec, "SNAPSHOT_SCHEMA_VERSION", snapshot_codec.SNAPSHOT_SCHEMA_VERSION + 1
    )
    fetch.side_effect = ExtractorError("network error fetching https://x: timeout")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.data.card_source == "cache"
    # Asked for at once all the same, so a newer reading replaces it.
    assert fetch.await_count >= 1


async def test_a_card_fetch_past_its_budget_keeps_the_last_card(
    hass: HomeAssistant, fetch: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A supplier that never finishes answering cannot hold the tick: past
    the budget the fetch is given up like a network failure, which a retry
    may cure, and the held card keeps pricing. On the real clock, since a
    frozen one never lets the budget run out."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    card = fetch.return_value

    async def hangs(*_args: Any) -> Any:
        await asyncio.sleep(3600)
        return card

    monkeypatch.setattr(
        "custom_components.be_gas_prices.coordinator_card.CARD_FETCH_BUDGET_S", 0.05
    )
    fetch.side_effect = hangs
    for _ in range(2):
        await coordinator.async_force_refresh(wait=True)
    assert coordinator.last_update_success
    assert "did not finish within" in coordinator.last_error
    assert coordinator.failures == 0
    price = hass.states.get("sensor.engie_flow_current_price")
    assert price is not None and price.state != "unavailable"


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_an_unexpected_probe_error_leaves_the_card_to_its_age(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    probe = AsyncMock(side_effect=KeyError("_createdAt"))
    stub = replace(providers.EXTRACTORS["engie"], probe=probe)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        entry = await _setup(hass)
        let_the_fetch_interval_pass(entry.runtime_data)
        await entry.runtime_data.async_refresh()
    price = hass.states.get("sensor.engie_flow_current_price")
    assert price is not None and price.state != "unavailable"
    assert probe.await_count >= 2


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_an_unexpected_probe_error_is_logged_cut(
    hass: HomeAssistant, fetch: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    """A probe that trips over a page names what it read, as long as the
    page makes it: the warning carried the traceback, and the whole value
    with it."""
    quoted = ValueError("could not convert string to float: " + "9" * 200_000)
    stub = replace(providers.EXTRACTORS["engie"], probe=AsyncMock(side_effect=quoted))
    caplog.set_level(logging.WARNING)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        await _setup(hass)
    warnings = [record for record in caplog.records if "probe failed" in record.getMessage()]
    assert warnings
    assert all(record.exc_info is None for record in warnings)
    assert max(len(record.getMessage()) for record in warnings) < 700
    assert warnings[0].getMessage().startswith("Engie: probe failed: ValueError('could not")


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_archive_stands_in_after_an_unexpected_error(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    card = fetch.return_value
    fetch.side_effect = IndexError("list index out of range")
    with patch(
        "custom_components.be_gas_prices.coordinator_card.fetch_archived_row",
        AsyncMock(return_value=ArchivedRow(card, False)),
    ):
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.data.card_source == "archive"


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_an_unexpected_index_error_keeps_the_held_table(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    index = AsyncMock(side_effect=[TABLE, ValueError("bad month")])
    stub = replace(providers.EXTRACTORS["engie"], fetch_index=index)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        entry = await _setup(hass)
        coordinator = entry.runtime_data
        freezer.tick(timedelta(hours=13))
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert coordinator.data.index is not None
        freezer.tick(timedelta(hours=1))
        await coordinator.async_refresh()
    # Refused for the usual twelve hours, as a page the parser refuses.
    assert index.await_count == 2


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_an_unexpected_month_card_error_prices_on_the_current_card(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    month = AsyncMock(side_effect=TypeError("'NoneType' object is not subscriptable"))
    stub = replace(providers.EXTRACTORS["engie"], fetch_for_month=month)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        entry = await _setup(hass)
        coordinator = entry.runtime_data
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
    assert month.await_count > 0
    assert coordinator.last_update_success
    price = hass.states.get("sensor.engie_flow_current_price")
    assert price is not None and price.state != "unavailable"


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_disabling_a_retrying_entry_clears_its_repairs_cards(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """Home Assistant does not unload an entry whose setup is retrying, so
    its cards are cleared when it stops."""
    fetch.side_effect = CardNotReadableError("card has no text layer")
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    issues = ir.async_get(hass)
    # No card held: nothing prices the entry.
    key = f"extractor_unreadable_no_prices_{entry.entry_id}"
    assert issues.async_get_issue(DOMAIN, key) is not None
    assert issues.async_get_issue(DOMAIN, f"extractor_unreadable_{entry.entry_id}") is None
    await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    assert issues.async_get_issue(DOMAIN, key) is None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize(
    ("loaded", "stop"), [(True, "disable"), (True, "remove"), (False, "remove")]
)
async def test_an_entry_stopped_for_good_takes_its_repairs_cards_with_it(
    hass: HomeAssistant, fetch: AsyncMock, loaded: bool, stop: str
) -> None:
    """Disabled or removed, loaded or with its setup still retrying: no
    setup follows, so no tick would delete the cards."""
    unreadable = CardNotReadableError("card has no text layer")
    if loaded:
        entry = await _setup(hass)
        fetch.side_effect = unreadable
        await entry.runtime_data.async_force_refresh(wait=True)
    else:
        fetch.side_effect = unreadable
        entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
        entry.add_to_hass(hass)
        assert not await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state is ConfigEntryState.SETUP_RETRY
    issues = ir.async_get(hass)
    key = f"extractor_unreadable{'' if loaded else '_no_prices'}_{entry.entry_id}"
    assert issues.async_get_issue(DOMAIN, key) is not None
    if stop == "disable":
        await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
    else:
        await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert issues.async_get_issue(DOMAIN, key) is None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize("still_unreadable", [True, False])
async def test_a_reload_leaves_the_repairs_cards_to_its_first_tick(
    hass: HomeAssistant, fetch: AsyncMock, still_unreadable: bool
) -> None:
    """A reload unloads the entry. Clearing its cards there dropped the
    user's choice to ignore one, and the first tick raised it afresh: the
    cards now stay through the unload, and that tick deletes one that no
    longer holds."""
    entry = await _setup(hass)
    fetch.side_effect = CardNotReadableError("card has no text layer")
    await entry.runtime_data.async_force_refresh(wait=True)
    issues = ir.async_get(hass)
    key = f"extractor_unreadable_{entry.entry_id}"
    assert issues.async_get_issue(DOMAIN, key) is not None
    issues.async_ignore(DOMAIN, key, True)
    if not still_unreadable:
        fetch.side_effect = None
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    issue = issues.async_get_issue(DOMAIN, key)
    if still_unreadable:
        assert entry.runtime_data.card_unreadable
        assert issue is not None and issue.dismissed_version is not None
    else:
        assert issue is None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize("start", ["0001-01-01", "1970-01-01", "2024-12-31"])
async def test_a_backfill_before_last_year_is_refused(
    hass: HomeAssistant, fetch: AsyncMock, start: str
) -> None:
    """The card archive keeps a year of cards: an older start has none to
    price on, and year 1 used to crash the service."""
    entry = await _setup(hass)
    with pytest.raises(ServiceValidationError) as raised:
        await hass.services.async_call(
            DOMAIN,
            "backfill_statistics",
            {"entry_id": entry.entry_id, "start_date": start},
            blocking=True,
            return_response=True,
        )
    assert raised.value.translation_key == "start_date_too_early"
    assert raised.value.translation_placeholders == {"earliest": "2025-01-01"}


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_backfill_from_the_future_is_refused_before_any_clear(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """A date picked a year too late, with clear on, would delete the price
    history and write nothing back."""
    entry = await _setup(hass)
    with (
        patch("custom_components.be_gas_prices.backfill_prices") as backfill,
        pytest.raises(ServiceValidationError) as raised,
    ):
        await hass.services.async_call(
            DOMAIN,
            "backfill_statistics",
            {"entry_id": entry.entry_id, "start_date": "2026-09-16", "clear": True},
            blocking=True,
            return_response=True,
        )
    assert raised.value.translation_key == "start_date_in_future"
    backfill.assert_not_called()


@pytest.mark.parametrize(
    "kept", [[], ["sensor.engie_flow_current_price: 24 of its 370 hours could not be priced"]]
)
@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_backfill_s_answer_names_what_a_clear_kept(
    hass: HomeAssistant, fetch: AsyncMock, kept: list[str]
) -> None:
    entry = await _setup(hass)

    async def prices(*_args: Any, not_cleared: list[str], **_kwargs: Any) -> dict[str, int]:
        not_cleared.extend(kept)
        return {"sensor.engie_flow_current_price": 346}

    with (
        patch("custom_components.be_gas_prices.backfill_prices", prices),
        patch("custom_components.be_gas_prices.backfill_cost", AsyncMock(return_value={})),
    ):
        answer = await hass.services.async_call(
            DOMAIN,
            "backfill_statistics",
            {"entry_id": entry.entry_id, "clear": True},
            blocking=True,
            return_response=True,
        )
    rows = {"rows": {"sensor.engie_flow_current_price": 346}}
    assert answer == (rows | {"not_cleared": kept} if kept else rows)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_only_an_administrator_can_backfill(
    hass: HomeAssistant, fetch: AsyncMock, hass_read_only_user: Any, hass_admin_user: Any
) -> None:
    """A clear deletes a statistic's whole history, so a user who is not an
    administrator is refused, as on Home Assistant's own statistics
    services; an administrator and an automation, which has no user, are
    not."""
    entry = await _setup(hass)
    data = {"entry_id": entry.entry_id, "clear": True}
    with (
        patch(
            "custom_components.be_gas_prices.backfill_prices", AsyncMock(return_value={})
        ) as prices,
        patch("custom_components.be_gas_prices.backfill_cost", AsyncMock(return_value={})),
    ):
        with pytest.raises(Unauthorized):
            await hass.services.async_call(
                DOMAIN,
                "backfill_statistics",
                data,
                blocking=True,
                context=Context(user_id=hass_read_only_user.id),
                return_response=True,
            )
        assert prices.await_count == 0
        for context in (Context(user_id=hass_admin_user.id), None):
            await hass.services.async_call(
                DOMAIN,
                "backfill_statistics",
                data,
                blocking=True,
                context=context,
                return_response=True,
            )
    assert prices.await_count == 2


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_only_an_administrator_can_refresh(
    hass: HomeAssistant, fetch: AsyncMock, hass_read_only_user: Any, hass_admin_user: Any
) -> None:
    """Every refresh fetches the card, the index values and the calorific
    values again whatever their age, so a user who is not an administrator is
    refused, read-only or not. An administrator is not, and neither is an
    automation: its actions run with no user, even when an event a user fired
    set it off."""
    entry = await _setup(hass)
    household = await hass.auth.async_create_user("Household", group_ids=[GROUP_ID_USER])
    assert not household.is_admin
    data = {"entry_id": entry.entry_id}
    start = fetch.await_count
    for user in (hass_read_only_user, household):
        with pytest.raises(Unauthorized):
            await hass.services.async_call(
                DOMAIN, "refresh", data, blocking=True, context=Context(user_id=user.id)
            )
    assert fetch.await_count == start
    await hass.services.async_call(
        DOMAIN, "refresh", data, blocking=True, context=Context(user_id=hass_admin_user.id)
    )
    assert fetch.await_count == start + 1
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": {
                "triggers": {"trigger": "event", "event_type": "refresh_now"},
                "actions": {"action": f"{DOMAIN}.refresh", "data": data},
            }
        },
    )
    hass.bus.async_fire("refresh_now", context=Context(user_id=household.id))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert fetch.await_count == start + 2


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_button_forces_one_fetch_a_quarter_hour(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """Any user allowed to press a button can press this one. Each press
    forced a full fetch, so pressing in a loop fetched in a loop; a press
    within a quarter of an hour of the last full tick, the setup's included,
    is refused and says when the button can fetch again."""
    entry = await _setup(hass)
    household = await hass.auth.async_create_user("Household", group_ids=[GROUP_ID_USER])
    button = er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{entry.entry_id}_refresh")
    assert button is not None

    async def press() -> None:
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": button},
            blocking=True,
            context=Context(user_id=household.id),
        )
        await hass.async_block_till_done(wait_background_tasks=True)

    start = fetch.await_count
    with pytest.raises(ServiceValidationError) as refused:
        await press()
    assert refused.value.translation_placeholders == {"last": "10:00", "next": "10:15"}
    assert fetch.await_count == start
    # A fetch begun at 10:15:20 holds the next to 10:30:20, so the time
    # given is 10:31.
    freezer.tick(timedelta(minutes=15, seconds=20))
    await press()
    assert fetch.await_count == start + 1
    for _ in range(3):
        with pytest.raises(ServiceValidationError) as refused:
            await press()
        assert refused.value.translation_key == "refresh_pressed_recently"
        assert refused.value.translation_placeholders == {"last": "10:15", "next": "10:31"}
    assert fetch.await_count == start + 1
    freezer.tick(timedelta(minutes=15))
    await press()
    assert fetch.await_count == start + 2


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_update_entity_asks_nobody_within_a_quarter_hour(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """Any user who may control an entity can have Home Assistant update it,
    and each time the debouncer's ten seconds had passed that ran a full
    tick: the supplier's probe, and the card whenever it was due, as on 2
    October before the month's card is out. Within a quarter of an hour of
    the last full tick a refresh asks nobody; the hourly tick still does."""
    probe = AsyncMock(return_value=None)
    stub = replace(providers.EXTRACTORS["engie"], probe=probe)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        assert await async_setup_component(hass, "homeassistant", {})
        await _setup(hass)
        freezer.move_to("2026-10-02 10:00:00+02:00")
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        fetch.side_effect = ExtractorError("HTTP 404 fetching https://card.example/card.pdf")
        household = await hass.auth.async_create_user("Household", group_ids=[GROUP_ID_USER])

        async def update() -> None:
            await hass.services.async_call(
                "homeassistant",
                "update_entity",
                {"entity_id": "sensor.engie_flow_current_price"},
                blocking=True,
                context=Context(user_id=household.id),
            )
            await hass.async_block_till_done(wait_background_tasks=True)

        fetches, probes = fetch.await_count, probe.await_count
        for _ in range(6):
            freezer.tick(timedelta(seconds=11))
            await update()
        assert (fetch.await_count, probe.await_count) == (fetches, probes)
        freezer.tick(timedelta(minutes=14))
        await update()
        assert (fetch.await_count, probe.await_count) == (fetches + 1, probes + 1)
        freezer.tick(timedelta(hours=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert (fetch.await_count, probe.await_count) == (fetches + 2, probes + 2)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_refresh_outliving_the_entry_leaves_nothing_behind(
    hass: HomeAssistant,
    fetch: AsyncMock,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    """A refresh the service asked for is still fetching when the entry is
    removed: its Repairs card and its store are not brought back."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    fetch.side_effect = ExtractorError("Engie: variable price block or formula not found")
    for _ in range(2):
        await coordinator.async_force_refresh(wait=True)
    issues = ir.async_get(hass)
    issue = f"extractor_failed_{entry.entry_id}"
    assert issues.async_get_issue(DOMAIN, issue) is not None
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(*_args: Any, **_kwargs: Any) -> Any:
        started.set()
        await release.wait()
        raise ExtractorError("Engie: variable price block or formula not found")

    fetch.side_effect = slow
    freezer.tick(timedelta(seconds=11))
    call = hass.async_create_task(
        hass.services.async_call(DOMAIN, "refresh", {"entry_id": entry.entry_id}, blocking=True)
    )
    await asyncio.wait_for(started.wait(), 5)
    await hass.config_entries.async_remove(entry.entry_id)
    release.set()
    await call
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=30))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert issues.async_get_issue(DOMAIN, issue) is None
    assert f"{DOMAIN}.{entry.entry_id}" not in hass_storage


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_refresh_outliving_a_reload_leaves_the_new_coordinator_alone(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """The old coordinator's slow refresh ends after a reload: it raises no
    card over the new coordinator's state."""
    entry = await _setup(hass)
    old = entry.runtime_data
    started = asyncio.Event()
    release = asyncio.Event()
    card = fetch.return_value

    async def slow(*_args: Any, **_kwargs: Any) -> Any:
        started.set()
        await release.wait()
        raise ExtractorError("Engie: variable price block or formula not found")

    fetch.side_effect = slow
    old._failures = 1
    freezer.tick(timedelta(seconds=11))
    call = hass.async_create_task(
        hass.services.async_call(DOMAIN, "refresh", {"entry_id": entry.entry_id}, blocking=True)
    )
    await asyncio.wait_for(started.wait(), 5)
    fetch.side_effect = None
    fetch.return_value = card
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entry.runtime_data is not old
    release.set()
    await call
    await hass.async_block_till_done()
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, f"extractor_failed_{entry.entry_id}") is None


@pytest.mark.freeze_time("2026-09-02 10:00:00+02:00")
async def test_a_card_the_probe_finds_unchanged_does_not_go_stale(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """A supplier publishes once a month: a week of probes answering the same
    key is a week of confirmations, not a week without a card."""
    stub = replace(providers.EXTRACTORS["engie"], probe=AsyncMock(return_value="etag-1"))
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        entry = await _setup(hass)
        for _ in range(8 * 24):
            freezer.tick(timedelta(hours=1))
            async_fire_time_changed(hass)
            await hass.async_block_till_done()
    coordinator = entry.runtime_data
    assert not coordinator.snapshot_stale()
    assert coordinator.snapshot_age() <= timedelta(hours=1)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"snapshot_stale_{entry.entry_id}")
    assert issue is None


@pytest.mark.freeze_time("2026-10-07 10:00:00+02:00")
async def test_a_card_a_week_past_its_month_goes_stale(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """September's card still the one served in October: read afresh every
    tick, yet stale once its month ended more than a week ago, on the 8th,
    and not on the 7th."""
    assert fetch.return_value.valid_until == date(2026, 9, 30)
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    issue_id = f"snapshot_stale_{entry.entry_id}"
    issues = ir.async_get(hass)
    for moment, stale in (
        ("2026-10-07 23:30:00+02:00", False),
        ("2026-10-08 00:30:00+02:00", True),
    ):
        freezer.move_to(moment)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert coordinator.snapshot_age() == timedelta(0)
        assert coordinator.snapshot_stale() is stale
        assert (issues.async_get_issue(DOMAIN, issue_id) is not None) is stale


@pytest.mark.freeze_time("2026-09-02 10:00:00+02:00")
async def test_a_card_unread_for_a_week_goes_stale_no_sooner(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """The card read on 2 September and every fetch failing since: not stale
    a week to the minute later, stale the tick after."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    fetch.side_effect = ExtractorError("HTTP 500 fetching x")
    issue_id = f"snapshot_stale_{entry.entry_id}"
    issues = ir.async_get(hass)
    for moment, stale in (
        ("2026-09-09 10:00:00+02:00", False),
        ("2026-09-09 11:00:00+02:00", True),
    ):
        freezer.move_to(moment)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert coordinator.snapshot_stale() is stale
        assert (issues.async_get_issue(DOMAIN, issue_id) is not None) is stale
    assert coordinator.snapshot_age() == timedelta(days=7, hours=1)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_card_fetched_at_setup_is_kept_against_its_probe_key(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """The first tick fetches without comparing keys, and still records the
    one it fetched under, so an unchanged card is not fetched twice."""
    stub = replace(providers.EXTRACTORS["engie"], probe=AsyncMock(return_value="etag-1"))
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        await _setup(hass)
        for _ in range(3):
            freezer.tick(timedelta(hours=1))
            async_fire_time_changed(hass)
            await hass.async_block_till_done()
    assert fetch.await_count == 1


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_another_region_s_card_is_fetched_once_a_day(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """Bolt links January 2027's card, for Flanders alone, in Wallonia too:
    an entry there downloaded 1,7 MB and laid it out every hour, only to
    find it was Flanders's again. It still counts as a failed fetch on each
    tick, and a press, the next day and another key each fetch it anew."""
    probe = AsyncMock(return_value="etag-1")
    stub = replace(providers.EXTRACTORS["engie"], probe=probe)

    async def hours(count: int) -> None:
        for _ in range(count):
            freezer.tick(timedelta(hours=1))
            async_fire_time_changed(hass)
            await hass.async_block_till_done(wait_background_tasks=True)

    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        entry = await _setup(hass)
        coordinator = entry.runtime_data
        issues, issue_id = ir.async_get(hass), f"extractor_card_missing_{entry.entry_id}"
        held = fetch.return_value
        message = "Engie: the card is for flanders, not wallonia"
        fetch.side_effect = OtherRegionCardError(message)
        probe.return_value = "etag-2"
        fetch.reset_mock()
        await hours(1)
        assert issues.async_get_issue(DOMAIN, issue_id) is not None
        await hours(23)
        assert fetch.await_count == 1
        assert coordinator.failures == 24
        assert (coordinator.last_error, coordinator.card_missing) == (message, True)
        assert issues.async_get_issue(DOMAIN, issue_id) is not None
        await hours(1)
        assert fetch.await_count == 2
        await coordinator.async_force_refresh(wait=True)
        assert fetch.await_count == 3
        await hours(3)
        assert fetch.await_count == 3
        # The region's own card, put up under a new date.
        probe.return_value = "etag-3"
        fetch.side_effect = None
        fetch.return_value = held
        await hours(3)
        assert fetch.await_count == 4
    assert (coordinator.last_error, coordinator.card_missing) == ("", False)
    assert issues.async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_region_s_own_card_under_the_same_date_is_found_the_next_day(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """A probe key is a Last-Modified, which two cards uploaded together
    share: the region's own, linked later, does not wait for another date."""
    stub = replace(providers.EXTRACTORS["engie"], probe=AsyncMock(return_value="etag-1"))
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        entry = await _setup(hass)
        coordinator = entry.runtime_data
        coordinator._probe_key = "etag-0"
        own = fetch.return_value
        fetch.side_effect = OtherRegionCardError("Engie: the card is for flanders, not wallonia")
        fetch.reset_mock()
        freezer.tick(timedelta(hours=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        fetch.side_effect = None
        fetch.return_value = own
        for _ in range(25):
            freezer.tick(timedelta(hours=1))
            async_fire_time_changed(hass)
            await hass.async_block_till_done(wait_background_tasks=True)
    assert fetch.await_count == 2
    assert not coordinator.card_missing


@pytest.mark.freeze_time("2026-09-30 23:30:00+02:00")
@pytest.mark.parametrize("ends", [True, False], ids=["month's card", "until replaced"])
async def test_the_card_in_hand_stays_its_month_s_once_the_next_one_is_out(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    fetch: AsyncMock,
    freezer: FrozenDateTimeFactory,
    ends: bool,
) -> None:
    """Dots, and Bolt from January 2027, serve no past card: with the card
    archive kept out, a contract signed on September's was priced on
    October's from 1 October on, and on each next one. September's stays,
    through a restart too."""
    card = fetch.return_value
    assert isinstance(card.energy, IndexedRates)
    september = replace(card, valid_until=card.valid_until if ends else None)
    fetch.return_value = september
    entry = await _setup(hass, {**DATA, CONF_CONTRACT_START_DATE: "2026-09-10"})
    energy = entry.runtime_data.data.breakdown.energy
    fetch.return_value = replace(
        card,
        publication_label="October 2026",
        valid_until=date(2026, 10, 31) if ends else None,
        energy=replace(card.energy, base=card.energy.base + 0.01),
    )
    # A card in force until replaced is asked for again a day after.
    freezer.tick(timedelta(hours=1 if ends else 25))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = entry.runtime_data
    assert coordinator.data.snapshot.publication_label == "October 2026"
    assert coordinator._month_card("2026-09") == september
    assert coordinator.data.breakdown.energy == pytest.approx(energy)

    freezer.tick(timedelta(days=2))
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data._month_card("2026-09") == september
    assert entry.runtime_data.data.breakdown.energy == pytest.approx(energy)


@pytest.mark.parametrize(
    ("month", "moments"),
    [
        ("2026-09", ("2026-10-05 10:00:00+02:00", "2026-11-01 09:00:00+01:00")),
        ("2026-11", ("2026-11-01 10:00:00+01:00", "2026-11-01 11:00:00+01:00")),
    ],
    ids=["September's row through October", "November's on its first day"],
)
async def test_an_archive_row_is_no_other_month_s_card(
    hass: HomeAssistant,
    fetch: AsyncMock,
    freezer: FrozenDateTimeFactory,
    month: str,
    moments: tuple[str, str],
) -> None:
    """A row in force until another replaces it stands in while the supplier
    does not read: it was filed as the card of October, which had none."""
    row = replace(fetch.return_value, publication_label=month, valid_until=None)
    fetch.side_effect = ExtractorError("Engie: price block not found")
    archive = _archive({month: ArchivedRow(row, False, date.fromisoformat(f"{month}-01"))})
    freezer.move_to(moments[0])
    with patch(_ARCHIVED_ROW, archive):
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
        coordinator = entry.runtime_data
        assert coordinator.data.snapshot == row
        # The month is kept through a restart.
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        coordinator = entry.runtime_data
        fetch.side_effect = None
        fetch.return_value = replace(row, publication_label="2026-11")
        freezer.move_to(moments[1])
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator._month_card("2026-10") is None


@pytest.mark.freeze_time("2026-09-30 23:30:00+02:00")
async def test_a_card_an_older_release_stored_stays_its_month_s_too(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    fetch: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Its store names no month for a card in force until another replaces
    it: the one it was last read in."""
    september = replace(fetch.return_value, valid_until=None)
    fetch.return_value = september
    entry = await _setup(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"].pop("card_month") == "2026-09"
    fetch.return_value = replace(september, publication_label="October 2026")
    freezer.tick(timedelta(hours=1))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data._month_card("2026-09") == september


@pytest.mark.freeze_time("2026-09-15 12:00:00+02:00")
async def test_the_archive_s_card_an_older_release_stored_keeps_its_month(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    fetch: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The archive's September row, in hand in October while no card of it is
    out, was stored with the instant September ended: read as October's, it
    was filed as October's own card in November."""
    september = replace(fetch.return_value, valid_until=None)
    fetch.return_value = september
    entry = await _setup(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    stored = hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]
    del stored["card_month"]
    stored["fetched_at"] = "2026-09-30T22:00:00+00:00"
    fetch.side_effect = ExtractorError("Engie: the card is for another region")
    for moment in ("2026-10-20 12:00:00+02:00", "2026-11-02 12:00:00+01:00"):
        freezer.move_to(moment)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert entry.runtime_data._month_card("2026-09") == september
        assert entry.runtime_data._month_card("2026-10") is None


@pytest.mark.freeze_time("2026-09-30 23:30:00+02:00")
async def test_a_last_correction_replaces_the_card_kept(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """September's card, still served in October, corrected on the 1st."""
    entry = await _setup(hass)
    first = fetch.return_value
    corrected = replace(first, publication_label="September 2026, corrected")
    october = replace(first, publication_label="October 2026", valid_until=date(2026, 10, 31))
    for served, held in ((first, first), (corrected, first), (october, corrected)):
        fetch.return_value = served
        freezer.tick(timedelta(hours=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert entry.runtime_data.data.snapshot == served
        assert entry.runtime_data._month_card("2026-09") == held


@pytest.mark.freeze_time("2026-09-30 23:30:00+02:00")
async def test_a_kept_card_gives_way_to_one_served_late(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    fetch: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """September's card, not served on 1 October, is asked for once a day as
    a month nobody holds is, through a restart too, and taken once served."""
    corrected = replace(fetch.return_value, publication_label="September 2026, corrected")
    answers = {"2026-09": None}
    asked: list[date] = []

    async def served(_session: Any, _contract: str, _region: str, month: date) -> Any:
        if month == date(2026, 9, 1):
            asked.append(dt_util.now().date())
        return answers.get(f"{month:%Y-%m}")

    async def hours(count: int) -> None:
        for _ in range(count):
            freezer.tick(timedelta(hours=1))
            async_fire_time_changed(hass)
            await hass.async_block_till_done(wait_background_tasks=True)

    serving = replace(providers.EXTRACTORS["engie"], fetch_for_month=served)
    with patch.dict(providers.EXTRACTORS, {"engie": serving}):
        entry = await _setup(hass, {**DATA, CONF_CONTRACT_START_DATE: "2026-09-10"})
        await hours(1)
        kept = entry.runtime_data._month_card("2026-09")
        assert kept == fetch.return_value
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        await hours(47)
        assert asked == [date(2026, 10, day) for day in (1, 2)]
        assert entry.runtime_data._month_card("2026-09") == kept
        answers["2026-09"] = corrected
        await hours(24)
        assert entry.runtime_data._month_card("2026-09") == corrected
        await hours(24)
    assert len(asked) == 3


@pytest.mark.freeze_time("2026-09-30 23:30:00+02:00")
async def test_the_supplier_s_own_past_card_goes_before_the_one_kept(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """The card in hand can be the one a correction replaced within its
    month: a supplier that serves the month is still asked for it."""
    corrected = replace(fetch.return_value, publication_label="September 2026, corrected")
    answers = iter([ExtractorError("network error fetching https://x: reset"), corrected])

    async def served(_session: Any, _contract: str, _region: str, month: date) -> Any:
        if month != date(2026, 9, 1):
            return None
        answer = next(answers)
        if isinstance(answer, ExtractorError):
            raise answer
        return answer

    serving = replace(providers.EXTRACTORS["engie"], fetch_for_month=served)
    with patch.dict(providers.EXTRACTORS, {"engie": serving}):
        entry = await _setup(hass, {**DATA, CONF_CONTRACT_START_DATE: "2026-09-10"})
        coordinator = entry.runtime_data
        for held in (fetch.return_value, corrected):
            freezer.tick(timedelta(hours=1))
            async_fire_time_changed(hass)
            await hass.async_block_till_done(wait_background_tasks=True)
            assert coordinator._month_card("2026-09") == held


@pytest.mark.freeze_time("2026-09-30 23:30:00+02:00")
async def test_a_card_whose_month_is_over_is_asked_for_again(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """Without a probe, September's card is not kept through 1 October for
    the rest of its TTL: every tick asks until October's is out."""
    await _setup(hass)
    assert fetch.await_count == 1
    for count in (2, 3):
        freezer.tick(timedelta(hours=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert fetch.await_count == count
    september = fetch.return_value
    fetch.return_value = replace(
        september, publication_label="2026-10", valid_until=date(2026, 10, 31)
    )
    for count in (4, 4):
        freezer.tick(timedelta(hours=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert fetch.await_count == count


@pytest.mark.freeze_time("2026-09-30 23:40:00+02:00")
async def test_the_month_cost_resets_with_the_tick_not_the_clock(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """The daily ranking writes the states at its own minute, which can come
    after midnight and before the first tick of the day: September's figures
    must not go out with October's last_reset."""
    entry = await _setup(hass)
    freezer.move_to("2026-10-01 00:06:00+02:00")
    entry.runtime_data.async_update_listeners()
    await hass.async_block_till_done()
    month = hass.states.get("sensor.engie_flow_current_month_cost")
    assert month is not None
    assert month.attributes["last_reset"].startswith("2026-09-01T00:00:00")
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    month = hass.states.get("sensor.engie_flow_current_month_cost")
    assert month is not None
    assert month.attributes["last_reset"].startswith("2026-10-01T00:00:00")


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize("step", ["started", "switched", "undone"])
async def test_a_switch_leaves_the_year_s_reset_on_the_contract_start(
    hass: HomeAssistant, fetch: AsyncMock, step: str
) -> None:
    """The year counts from 1 March. A switch on 1 July still bills the
    contract left from 1 March, so its last_reset must not move back to
    1 January: the recorder would add the whole year to its sum again, and
    once more when the switch is removed."""
    data: dict[str, Any] = {
        **DATA,
        CONF_CONTRACT_START_DATE: "2026-03-01",
        CONF_YTD_FROM_CONTRACT_START: True,
    }
    if step != "started":
        data = record_switch(data, date(2026, 7, 1))
    if step == "undone":
        data = remove_last_switch(data)
    await _setup(hass, data)
    year = hass.states.get("sensor.engie_flow_current_year_cost")
    assert year is not None
    assert year.attributes["last_reset"].startswith("2026-03-01T00:00:00")


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_month_cost_attributes_cover_a_switch_month_whole(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """With a change of contract on 10 September, the month's state adds up
    both contracts' bills, and its attributes do the same."""
    earlier = {
        CONF_SUPPLIER: "engie",
        CONF_CONTRACT: "engie_flow",
        CONF_REGION: REGION_WALLONIA,
        CONF_DSO: DSO_ORES,
        "until": "2026-09-09",
    }
    days = {date(2026, 1, 1) + timedelta(days=n): 10.0 for n in range(258)}
    with patch(
        "custom_components.be_gas_prices.coordinator.GasCoordinator._read_meter",
        AsyncMock(return_value=("energy", days)),
    ):
        entry = await _setup(hass, {**DATA, CONF_PREVIOUS_CONTRACTS: [earlier]})
    september = [b for b in entry.runtime_data.data.months if b.month == "2026-09"]
    assert len(september) == 2
    state = hass.states.get("sensor.engie_flow_current_month_cost")
    assert state is not None
    assert state.attributes["kwh"] == pytest.approx(150.0)
    parts = ("energy_eur", "network_eur", "taxes_eur", "fixed_eur")
    assert sum(state.attributes[k] for k in parts) == pytest.approx(float(state.state), abs=0.03)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_an_earlier_contract_signed_on_a_waiving_card_pays_no_fee_from_its_start(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """Both contracts of September were signed on a card waiving FLOW's 50 a
    year: the one left on the 9th from its own start on the 1st, the current
    one from the 10th, so neither bill of the month pays any of it."""
    fetch.return_value = replace(fetch.return_value, fee_waived_months=12)
    earlier = {
        CONF_SUPPLIER: "engie",
        CONF_CONTRACT: "engie_flow",
        CONF_REGION: REGION_WALLONIA,
        CONF_DSO: DSO_ORES,
        CONF_CONTRACT_START_DATE: "2026-09-01",
        "until": "2026-09-09",
    }
    days = {date(2026, 1, 1) + timedelta(days=n): 10.0 for n in range(258)}
    data = {**DATA, CONF_CONTRACT_START_DATE: "2026-09-10", CONF_PREVIOUS_CONTRACTS: [earlier]}
    with patch(
        "custom_components.be_gas_prices.coordinator.GasCoordinator._read_meter",
        AsyncMock(return_value=("energy", days)),
    ):
        entry = await _setup(hass, data)
    september = sorted(
        (b for b in entry.runtime_data.data.months if b.month == "2026-09"), key=lambda b: b.first
    )
    assert [(b.first, b.days) for b in september] == [(date(2026, 9, 1), 9), (date(2026, 9, 10), 6)]
    assert september[0].fixed_cost == pytest.approx(140.93 * 9 / 365)
    assert september[1].fixed_cost == pytest.approx(140.93 * 6 / 365)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_contract_left_early_owes_the_rest_of_its_fee(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """A year of FLOW's 50 is owed from 1 September, and the contract was
    left on the 9th after nine days: the rest of it is in the month's and the
    year's cost, named beside the fixed part, and in the projection once."""

    async def shown(minimum: MinimumFee | None) -> dict[str, Any]:
        fetch.return_value = replace(fetch.return_value, minimum_fee=minimum)
        earlier = {
            CONF_SUPPLIER: "engie",
            CONF_CONTRACT: "engie_easy_fixed",
            CONF_REGION: REGION_WALLONIA,
            CONF_DSO: DSO_ORES,
            CONF_CONTRACT_START_DATE: "2026-09-01",
            "until": "2026-09-09",
        }
        days = {date(2025, 1, 1) + timedelta(days=n): 10.0 for n in range(623)}
        data = {**DATA, CONF_CONTRACT_START_DATE: "2026-09-10", CONF_PREVIOUS_CONTRACTS: [earlier]}
        with patch(
            "custom_components.be_gas_prices.coordinator.GasCoordinator._read_meter",
            AsyncMock(return_value=("energy", days)),
        ):
            entry = await _setup(hass, data)
        states = {
            key: hass.states.get(f"sensor.engie_flow_{key}")
            for key in ("current_year_cost", "current_month_cost")
        }
        coordinator_data = entry.runtime_data.data
        assert await hass.config_entries.async_remove(entry.entry_id)
        return {**states, "end": coordinator_data.projected_year_end_cost}

    before = await shown(None)
    after = await shown(MinimumFee(months=12, each_year=True, on_change=True))
    rest = 50 * (1 - 9 / 365)
    for key in ("current_year_cost", "current_month_cost"):
        assert float(after[key].state) - float(before[key].state) == pytest.approx(rest, abs=0.02)
    assert after["end"] - before["end"] == pytest.approx(rest)
    attributes = after["current_year_cost"].attributes["months"]
    assert [m["left_early_eur"] for m in attributes if "left_early_eur" in m] == [round(rest, 2)]
    assert all("left_early_eur" not in m for m in before["current_year_cost"].attributes["months"])


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_months_on_the_current_card_name_every_contract_s(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """No month card is served: the earlier contract's months, its last one
    included, are billed on today's card like the current contract's."""
    earlier = {
        CONF_SUPPLIER: "engie",
        CONF_CONTRACT: "engie_flow",
        CONF_REGION: REGION_WALLONIA,
        CONF_DSO: DSO_ORES,
        "until": "2026-06-30",
    }
    days = {date(2026, 1, 1) + timedelta(days=n): 10.0 for n in range(258)}
    with patch(
        "custom_components.be_gas_prices.coordinator.GasCoordinator._read_meter",
        AsyncMock(return_value=("energy", days)),
    ):
        await _setup(hass, {**DATA, CONF_PREVIOUS_CONTRACTS: [earlier]})
    state = hass.states.get("sensor.engie_flow_current_year_cost")
    assert state is not None
    assert state.attributes["months_on_current_card"] == [f"2026-{m:02d}" for m in range(1, 9)]


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_an_earlier_contract_s_last_month_falls_back_like_any_other(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """The earlier contract ends in June, and June's own card lists no ORES
    row: June is billed on today's card and named, rather than the whole
    contract going unpriced."""
    card = fetch.return_value
    june = replace(
        card,
        dsos={k: v for k, v in card.dsos.items() if k != DSO_ORES},
        publication_label="2026-06",
        valid_until=date(2026, 6, 30),
    )

    async def for_month(_session: Any, _contract: str, _region: str, month: date) -> Any:
        return june if month == date(2026, 6, 1) else None

    earlier = {
        CONF_SUPPLIER: "engie",
        CONF_CONTRACT: "engie_flow",
        CONF_REGION: REGION_WALLONIA,
        CONF_DSO: DSO_ORES,
        "until": "2026-06-30",
    }
    days = {date(2026, 1, 1) + timedelta(days=n): 10.0 for n in range(258)}
    stub = replace(providers.EXTRACTORS["engie"], fetch_for_month=for_month)
    with (
        patch.dict(providers.EXTRACTORS, {"engie": stub}),
        patch(
            "custom_components.be_gas_prices.coordinator.GasCoordinator._read_meter",
            AsyncMock(return_value=("energy", days)),
        ),
    ):
        entry = await _setup(hass, {**DATA, CONF_PREVIOUS_CONTRACTS: [earlier]})
        let_the_fetch_interval_pass(entry.runtime_data)
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
    cost = hass.states.get("sensor.engie_flow_current_year_cost")
    assert cost is not None
    assert cost.attributes["unpriced_contracts"] == []
    assert "2026-06" in cost.attributes["months_on_current_card"]
    assert cost.attributes["ytd_kwh"] == pytest.approx(2580.0)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_last_year_s_unpriced_contract_is_not_named_in_the_new_year(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    gone = {
        CONF_SUPPLIER: "dats24",
        CONF_CONTRACT: "dats24_variable",
        CONF_REGION: REGION_WALLONIA,
        CONF_DSO: DSO_ORES,
        "until": "2026-05-31",
    }
    days = {date(2025, 1, 1) + timedelta(days=n): 10.0 for n in range(800)}
    with patch(
        "custom_components.be_gas_prices.coordinator.GasCoordinator._read_meter",
        AsyncMock(return_value=("energy", days)),
    ):
        entry = await _setup(hass, {**DATA, CONF_PREVIOUS_CONTRACTS: [gone]})
        cost = hass.states.get("sensor.engie_flow_current_year_cost")
        assert cost is not None and cost.attributes["unpriced_contracts"] == ["dats24"]
        freezer.move_to("2027-01-02 10:00:00+01:00")
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
    cost = hass.states.get("sensor.engie_flow_current_year_cost")
    assert cost is not None and cost.attributes["unpriced_contracts"] == []


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_setup_does_not_wait_on_the_earlier_contract_s_month_cards(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """The earlier contract's months are fetched in the background, like
    the current one's, rather than inside the tick setup waits on."""
    gate = asyncio.Event()
    asked: list[date] = []

    async def slow(_session: Any, _contract: str, _region: str, month: date) -> Any:
        asked.append(month)
        await gate.wait()
        return None

    earlier = {
        CONF_SUPPLIER: "engie",
        CONF_CONTRACT: "engie_flow",
        CONF_REGION: REGION_WALLONIA,
        CONF_DSO: DSO_ORES,
        "until": "2026-06-30",
    }
    days = {date(2026, 1, 1) + timedelta(days=n): 10.0 for n in range(258)}
    stub = replace(providers.EXTRACTORS["engie"], fetch_for_month=slow)
    with (
        patch.dict(providers.EXTRACTORS, {"engie": stub}),
        patch(
            "custom_components.be_gas_prices.coordinator.GasCoordinator._read_meter",
            AsyncMock(return_value=("energy", days)),
        ),
    ):
        entry = MockConfigEntry(
            domain=DOMAIN, title="Engie Flow", data={**DATA, CONF_PREVIOUS_CONTRACTS: [earlier]}
        )
        entry.add_to_hass(hass)
        assert await asyncio.wait_for(hass.config_entries.async_setup(entry.entry_id), 5)
        assert entry.state is ConfigEntryState.LOADED
        gate.set()
        await hass.async_block_till_done()
    assert date(2026, 1, 1) in asked


@pytest.mark.freeze_time("2026-09-30 18:00:00+02:00")
async def test_a_card_put_up_early_is_read_once_its_month_begins(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """October's card is online on 30 September under a probe key that will
    not change again: September's card stands in for it that evening, and
    from 1 October the card is read again although the key is the same."""
    september = fetch.return_value
    october = replace(september, publication_label="2026-10", valid_until=date(2026, 10, 31))
    fetch.return_value = october

    async def for_month(_session: Any, _contract: str, _region: str, month: date) -> Any:
        return {date(2026, 9, 1): september, date(2026, 10, 1): october}.get(month)

    stub = replace(
        providers.EXTRACTORS["engie"],
        fetch_for_month=for_month,
        probe=AsyncMock(return_value="Wed, 30 Sep 2026 12:57:20 GMT"),
    )
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        entry = await _setup(hass)
        assert entry.runtime_data.data.snapshot.publication_label == "2026-09"
        freezer.move_to("2026-10-01 10:00:00+02:00")
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert entry.runtime_data.data.snapshot.publication_label == "2026-10"


async def test_an_images_only_supplier_without_the_archive_stops_the_entry(
    hass: HomeAssistant,
) -> None:
    """An Ecofix entry that keeps the archive out has no card it can read:
    it stops with that reason rather than retrying and downloading."""
    fetch = AsyncMock(side_effect=CardNotReadableError("card has no text layer"))
    stub = replace(providers.EXTRACTORS["ecofix"], fetch=fetch)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Ecofix Flexy",
        data={**DATA, CONF_SUPPLIER: "ecofix", CONF_CONTRACT: "ecofix_flexy"},
    )
    entry.add_to_hass(hass)
    with patch.dict(providers.EXTRACTORS, {"ecofix": stub}):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.reason is not None and "Ecofix" in entry.reason
    fetch.assert_not_called()


def _flux_card() -> Any:
    """A card of OCTA+ Flux, withdrawn in October 2026, as the store or the
    card archive would hold it."""
    card = octaplus.parse_snapshot(
        "octaplus_boostflex",
        REGION_WALLONIA,
        fixture_text("octaplus", "G_OCTA_BOOSTFLEX_RE_WL_FR.pdf", "layout"),
    )
    return replace(card, contract="octaplus_flux", valid_until=date(2026, 9, 30))


def _octaplus_stub() -> Any:
    return replace(
        octaplus.EXTRACTOR,
        fetch=AsyncMock(side_effect=ExtractorError("OCTA+: unknown contract")),
        fetch_index=AsyncMock(return_value={}),
        fetch_for_month=None,
        probe=None,
    )


_FLUX = {**DATA, CONF_SUPPLIER: "octaplus", CONF_CONTRACT: "octaplus_flux"}


@pytest.mark.freeze_time("2026-10-15 10:00:00+02:00")
async def test_a_withdrawn_contract_keeps_pricing_on_its_last_card(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: FrozenDateTimeFactory
) -> None:
    """OCTA+ Flux was withdrawn in October 2026: no card of it is fetched,
    the card held keeps pricing and never goes stale, and the Repairs card
    says why and what to do."""
    entry = MockConfigEntry(domain=DOMAIN, title="OCTA+ Flux", data=_FLUX)
    key = f"{DOMAIN}.{entry.entry_id}"
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "snapshot": snapshot_to_json(_flux_card()),
            "fetched_at": "2026-09-30T08:00:00+00:00",
        },
    }
    stub = _octaplus_stub()
    with patch.dict(providers.EXTRACTORS, {"octaplus": stub}):
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        freezer.tick(timedelta(days=10))
        await entry.runtime_data.async_refresh()
    assert stub.fetch.await_count == 0
    price = hass.states.get("sensor.octa_flux_current_price")
    assert price is not None and price.state != "unavailable"
    issues = ir.async_get(hass)
    issue = issues.async_get_issue(DOMAIN, f"contract_withdrawn_{entry.entry_id}")
    assert issue is not None
    assert issue.translation_placeholders is not None
    assert issue.translation_placeholders["contract"] == "OCTA+ Flux"
    for name in ("snapshot_stale", "extractor_failed", "extractor_card_missing"):
        assert issues.async_get_issue(DOMAIN, f"{name}_{entry.entry_id}") is None
    # No card is published after its last one, so no later month is asked.
    coordinator = entry.runtime_data
    assert coordinator._months_needed(date(2026, 10, 25))[-1] == "2026-09"
    assert coordinator._months_needed(date(2027, 3, 15)) == []


def _stored_flux(release: str) -> dict[str, Any]:
    """The store of a Flux entry as ``release`` wrote it, its card read
    before the fields grossed on a typed 6 % were named."""
    card = _flux_card()
    assert isinstance(card.energy, IndexedRates) and card.energy.vat_grossed
    return {
        "snapshot": snapshot_to_json(replace(card, energy=replace(card.energy, vat_grossed=()))),
        "fetched_at": "2026-09-30T08:00:00+00:00",
        "release": release,
    }


def _september_flux(*answers: Any) -> AsyncMock:
    """OCTA+'s archive answering ``answers`` in turn for September 2026, the
    last month Flux was sold, the last one from then on, and with no card
    for any other month."""
    left = list(answers)

    async def fetch_for_month(_session: Any, _contract: str, _region: str, month: date) -> Any:
        if month != date(2026, 9, 1):
            return None
        answer = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    return AsyncMock(side_effect=fetch_for_month)


async def _set_up_flux(
    hass: HomeAssistant, hass_storage: dict[str, Any], release: str, archive: AsyncMock
) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, title="OCTA+ Flux", data={**_FLUX, CONF_CARD_ARCHIVE: False}
    )
    key = f"{DOMAIN}.{entry.entry_id}"
    hass_storage[key] = {"version": 1, "key": key, "data": _stored_flux(release)}
    stub = replace(_octaplus_stub(), fetch_for_month=archive)
    with patch.dict(providers.EXTRACTORS, {"octaplus": stub}):
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


def _grossed(entry: MockConfigEntry) -> tuple[str, ...]:
    energy = entry.runtime_data._snapshot.energy
    assert isinstance(energy, IndexedRates)
    return energy.vat_grossed


@pytest.mark.freeze_time("2026-10-15 10:00:00+02:00")
@pytest.mark.parametrize("stored_by_this_release", [False, True])
async def test_a_withdrawn_contract_s_card_is_read_again_after_an_update(
    hass: HomeAssistant, hass_storage: dict[str, Any], stored_by_this_release: bool
) -> None:
    """A withdrawn contract fetches no card, so the one an older release
    stored stayed as that release read it, short of the fields the month's
    VAT rate is applied to. It is read again once after an update, from
    OCTA+'s archive here; one this release stored is left as it is."""
    current = str((await async_get_integration(hass, DOMAIN)).version)
    release = current if stored_by_this_release else "0.3.9"
    entry = await _set_up_flux(hass, hass_storage, release, _september_flux(_flux_card()))
    assert _grossed(entry) == (() if stored_by_this_release else ("factor", "base"))
    assert not entry.runtime_data._reread_last_card


@pytest.mark.freeze_time("2026-10-15 10:00:00+02:00")
async def test_a_withdrawn_contract_s_card_not_read_again_is_kept_and_asked_again(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: FrozenDateTimeFactory
) -> None:
    """OCTA+'s archive down at the first read: the stored card keeps
    pricing, and the card is asked for again until it is read."""
    down = ExtractorError("network error fetching x: reset")
    archive = _september_flux(down, down, down, _flux_card())
    entry = await _set_up_flux(hass, hass_storage, "0.3.9", archive)
    assert _grossed(entry) == ()
    assert entry.runtime_data._reread_last_card
    price = hass.states.get("sensor.octa_flux_current_price")
    assert price is not None and price.state != "unavailable"
    with patch.dict(
        providers.EXTRACTORS,
        {"octaplus": replace(_octaplus_stub(), fetch_for_month=archive)},
    ):
        for _ in range(4):
            freezer.tick(timedelta(hours=1))
            await entry.runtime_data.async_refresh()
    assert _grossed(entry) == ("factor", "base")
    assert not entry.runtime_data._reread_last_card


@pytest.mark.freeze_time("2026-10-15 10:00:00+02:00")
async def test_a_withdrawn_contract_s_card_is_still_read_again_after_a_restart(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """OCTA+'s archive is down at the first tick after the update, and Home
    Assistant restarts before the next: the store names this release by
    then, so it keeps the card as one still to read again."""
    down = ExtractorError("network error fetching x: reset")
    archive = _september_flux(down, _flux_card())
    entry = await _set_up_flux(hass, hass_storage, "0.3.9", archive)
    assert _grossed(entry) == ()
    assert hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]["release"] != "0.3.9"
    stub = replace(_octaplus_stub(), fetch_for_month=archive)
    with patch.dict(providers.EXTRACTORS, {"octaplus": stub}):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert _grossed(entry) == ("factor", "base")
    assert not entry.runtime_data._reread_last_card
    assert hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]["reread_last_card"] is False


@pytest.mark.freeze_time("2026-10-15 10:00:00+02:00")
async def test_a_withdrawn_contract_s_card_nobody_serves_any_more_is_kept(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """No card of its last month is to be found: the stored one keeps
    pricing, and the card is not asked for on every tick."""
    entry = await _set_up_flux(hass, hass_storage, "0.3.9", _september_flux(None))
    assert _grossed(entry) == ()
    assert not entry.runtime_data._reread_last_card
    # Kept as its own month's card, and not taken for one read just now.
    assert entry.runtime_data._month_card("2026-09") == entry.runtime_data._snapshot
    assert entry.runtime_data.data.card_source == "cache"
    price = hass.states.get("sensor.octa_flux_current_price")
    assert price is not None and price.state != "unavailable"


@pytest.mark.freeze_time("2027-10-15 10:00:00+02:00")
@pytest.mark.parametrize("use_archive", [True, False])
async def test_a_withdrawn_contract_with_no_card_held_takes_its_last_month_s(
    hass: HomeAssistant, use_archive: bool
) -> None:
    """No card stored: the card of September 2026, the last month Flux was
    sold, from the card archive where the entry reads it, else from OCTA+'s
    own archive, however long ago that was."""
    archived = AsyncMock(return_value=_flux_card())
    fetch_for_month = AsyncMock(return_value=_flux_card())
    stub = replace(_octaplus_stub(), fetch_for_month=fetch_for_month)
    with (
        patch.dict(providers.EXTRACTORS, {"octaplus": stub}),
        patch("custom_components.be_gas_prices.month_cards.fetch_archived_card", archived),
    ):
        entry = MockConfigEntry(
            domain=DOMAIN, title="OCTA+ Flux", data={**_FLUX, CONF_CARD_ARCHIVE: use_archive}
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.runtime_data.data.card_source == ("archive" if use_archive else "live")
    if use_archive:
        assert archived.await_args_list[0].args[1:] == (
            "octaplus",
            "octaplus_flux",
            REGION_WALLONIA,
            "2026-09",
        )
    else:
        archived.assert_not_awaited()
        assert fetch_for_month.await_args_list[0].args[1:] == (
            "octaplus_flux",
            REGION_WALLONIA,
            date(2026, 9, 1),
        )
    # No card was published after it: the last one is the card of every
    # month after, for the year, the bill check, bill_cost and the backfill.
    coordinator = entry.runtime_data
    last = coordinator._month_card("2026-09")
    assert last is not None
    assert coordinator._month_card("2026-10") is last
    assert coordinator._month_card("2027-03") is last
    # A signing day of the last month keeps its own key.
    assert coordinator._month_card("2026-09-15") is None


@pytest.mark.freeze_time("2026-10-15 10:00:00+02:00")
async def test_a_withdrawn_contract_with_no_card_at_all_retries_and_says_why(
    hass: HomeAssistant,
) -> None:
    with patch.dict(providers.EXTRACTORS, {"octaplus": _octaplus_stub()}):
        entry = MockConfigEntry(domain=DOMAIN, title="OCTA+ Flux", data=_FLUX)
        entry.add_to_hass(hass)
        assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.reason is not None and "withdrew this contract" in entry.reason
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"contract_withdrawn_{entry.entry_id}")
    assert issue is not None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize(
    ("ends", "named"),
    [
        (date(2026, 8, 31), ["2026-09"]),
        (date(2026, 10, 31), ["2026-09"]),
        (date(2026, 9, 30), []),
        (None, []),
    ],
    ids=["the last month's", "the next month's", "its own", "in force until the next"],
)
async def test_the_running_month_on_another_month_s_card_is_named(
    hass: HomeAssistant, fetch: AsyncMock, ends: date | None, named: list[str]
) -> None:
    """A contract left on the 9th whose supplier still serves August's card:
    billed on it, with nothing to say so."""
    days = {date(2026, 9, 1) + timedelta(days=day): 10.0 for day in range(15)}
    stub = replace(
        providers.EXTRACTORS["octaplus"],
        fetch=AsyncMock(return_value=replace(fetch.return_value, valid_until=ends)),
        fetch_for_month=None,
        fetch_index=None,
    )
    left = {
        CONF_SUPPLIER: "octaplus",
        CONF_CONTRACT: "octaplus_boostfix",
        CONF_REGION: REGION_WALLONIA,
        CONF_DSO: DSO_ORES,
        "until": "2026-09-09",
    }
    with (
        patch.dict(providers.EXTRACTORS, {"octaplus": stub}),
        patch(
            "custom_components.be_gas_prices.coordinator.GasCoordinator._read_meter",
            AsyncMock(return_value=("energy", days)),
        ),
    ):
        entry = await _setup(hass, {**DATA, CONF_PREVIOUS_CONTRACTS: [left]})
    assert entry.runtime_data.unpriced_periods == []
    for sensor in ("current_month_cost", "current_year_cost"):
        state = hass.states.get(f"sensor.engie_flow_{sensor}")
        assert state is not None and state.state != "unknown"
        months = state.attributes["months_on_current_card"]
        assert [month for month in months if month == "2026-09"] == named


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize(("until", "this_month"), [("2026-05-31", []), ("2026-09-09", ["dats24"])])
async def test_an_earlier_contract_that_cannot_be_priced_is_named(
    hass: HomeAssistant, fetch: AsyncMock, until: str, this_month: list[str]
) -> None:
    """Short by its days, the year's cost would drop on the recorder and rise
    once it is priced: it reads unknown, with the contract named. The
    month's cost waits on it, and names it, only when it supplied part of
    the month."""
    days = {date(2026, 1, 1) + timedelta(days=day): 10.0 for day in range(258)}
    gone = {
        CONF_SUPPLIER: "dats24",
        CONF_CONTRACT: "dats24_variable",
        CONF_REGION: REGION_WALLONIA,
        CONF_DSO: DSO_ORES,
        "until": until,
    }
    with patch(
        "custom_components.be_gas_prices.coordinator.GasCoordinator._read_meter",
        AsyncMock(return_value=("energy", days)),
    ):
        await _setup(hass, {**DATA, CONF_PREVIOUS_CONTRACTS: [gone]})
    cost = hass.states.get("sensor.engie_flow_current_year_cost")
    assert cost is not None and cost.state == "unknown"
    assert cost.attributes["unpriced_contracts"] == ["dats24"]
    year_end = hass.states.get("sensor.engie_flow_projected_year_end_cost")
    assert year_end is not None and year_end.state == "unknown"
    assert year_end.attributes["unpriced_contracts"] == ["dats24"]
    month = hass.states.get("sensor.engie_flow_current_month_cost")
    assert month is not None and month.attributes["unpriced_contracts"] == this_month
    assert (month.state == "unknown") is bool(this_month)
    # Its gas is the household's all the same: the meter recorded it.
    volume = hass.states.get("sensor.engie_flow_year_to_date_consumption")
    assert volume is not None and float(volume.state) == pytest.approx(2580.0)


@pytest.mark.freeze_time("2026-09-15 23:05:00+02:00")
async def test_the_daily_ranking_starts_at_its_minute(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """An entry ranking at 23:46 does not wait for an hourly tick, which
    lands at 23:05 here and at 00:05 the next day."""
    ranked = AsyncMock(return_value=([], 0))
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Engie Flow",
        data={**DATA, CONF_DAILY_COMPARE: True},
        entry_id="rank0044",
    )
    entry.add_to_hass(hass)
    with patch("custom_components.be_gas_prices.coordinator.rank", ranked):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        # Setup's own follow-up refresh, which would otherwise run late.
        freezer.tick(timedelta(minutes=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert ranked.await_count == 0
        freezer.move_to("2026-09-15 23:46:00+02:00")
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert ranked.await_count == 1


@pytest.mark.freeze_time("2026-09-30 23:40:00+02:00")
async def test_a_ranking_minute_before_the_month_s_first_tick_waits_for_it(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """An entry ranking at 00:16 on 1 October asks for the card later only: at
    its minute it held September's, and the day kept a saving against it."""
    ranked = AsyncMock(return_value=([], 0))
    with (
        patch("custom_components.be_gas_prices.coordinator.rank", ranked),
        patch("custom_components.be_gas_prices.ranking_minute", return_value=16),
        patch("custom_components.be_gas_prices.coordinator.ranking_minute", return_value=16),
    ):
        entry = await _setup(hass, {**DATA, CONF_DAILY_COMPARE: True})
        ranked.reset_mock()
        card = fetch.return_value
        october = replace(card, publication_label="2026-10", valid_until=date(2026, 10, 31))
        fetch.return_value = october
        # Pricing again without asking for the card, as after a restart just
        # before midnight, is no such tick.
        freezer.move_to("2026-10-01 00:10:00+02:00")
        await entry.runtime_data.async_reprice(lambda: True)
        assert entry.runtime_data.data.day == date(2026, 10, 1)
        for moment, count in (("00:16:00", 0), ("01:12:00", 1)):
            freezer.move_to(f"2026-10-01 {moment}+02:00")
            async_fire_time_changed(hass)
            await hass.async_block_till_done(wait_background_tasks=True)
            assert ranked.await_count == count
        assert entry.runtime_data.data.day == date(2026, 10, 1)
    assert ranked.await_args is not None
    assert ranked.await_args.kwargs["own"].card == october


@pytest.mark.freeze_time("2026-09-30 23:40:00+02:00")
@pytest.mark.parametrize("first", ["still fetching", "not priced"])
async def test_a_ranking_minute_waits_for_a_first_tick_that_priced(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory, first: str
) -> None:
    """The minute, 00:16, falls while the tick of 00:15 reads October's card,
    or after it found that card without the household's network, corrected an
    hour later: ranked once either way, on the card that prices it."""
    ranked = AsyncMock(return_value=([], 0))
    card = fetch.return_value
    october = replace(card, publication_label="2026-10", valid_until=date(2026, 10, 31))
    served = asyncio.Event()

    async def slow(*_args: Any) -> SupplierSnapshot:
        await served.wait()
        return october

    with (
        patch("custom_components.be_gas_prices.coordinator.rank", ranked),
        patch("custom_components.be_gas_prices.ranking_minute", return_value=16),
        patch("custom_components.be_gas_prices.coordinator.ranking_minute", return_value=16),
    ):
        entry = await _setup(hass, {**DATA, CONF_DAILY_COMPARE: True})
        coordinator = entry.runtime_data
        ranked.reset_mock()
        if first == "still fetching":
            fetch.side_effect = slow
        else:
            fetch.return_value = replace(october, dsos={DSO_RESA: card.dsos[DSO_ORES]})
        freezer.move_to("2026-10-01 00:15:40+02:00")
        tick = hass.async_create_task(coordinator.async_refresh())
        for _ in range(20):
            await asyncio.sleep(0)
        assert tick.done() is (first == "not priced")
        freezer.move_to("2026-10-01 00:16:00+02:00")
        async_fire_time_changed(hass)
        for _ in range(20):
            await asyncio.sleep(0)
        assert ranked.await_count == 0
        served.set()
        await tick
        fetch.side_effect, fetch.return_value = None, october
        freezer.move_to("2026-10-01 01:15:00+02:00")
        await coordinator.async_force_refresh(wait=True)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert ranked.await_count >= 1
    assert all(call.kwargs["own"].card == october for call in ranked.await_args_list)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_an_entry_that_is_not_polled_is_ranked_at_its_minute(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """With Home Assistant's polling for changes off no tick is to come."""
    ranked = AsyncMock(return_value=([], 0))
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Engie Flow",
        data={**DATA, CONF_DAILY_COMPARE: True},
        pref_disable_polling=True,
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.be_gas_prices.coordinator.rank", ranked),
        patch("custom_components.be_gas_prices.ranking_minute", return_value=76),
        patch("custom_components.be_gas_prices.coordinator.ranking_minute", return_value=76),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        ranked.reset_mock()
        await _tick_at(hass, freezer, "2026-09-16 01:16:00")
        assert ranked.await_count == 1


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_failed_setup_leaves_no_month_cards_task_behind(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """The past months are fetched in the background from the first tick;
    a setup that then fails must not leave that fetch running, a new one
    starting on every retry."""
    gate = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_month(*_args: Any) -> None:
        try:
            await gate.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    stub = replace(providers.EXTRACTORS["engie"], fetch_for_month=slow_month)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        # Sibelga is not on a Walloon card: the first tick cannot price it.
        entry = MockConfigEntry(
            domain=DOMAIN, title="Engie Flow", data={**DATA, CONF_DSO: DSO_SIBELGA}
        )
        entry.add_to_hass(hass)
        assert not await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state.name == "SETUP_RETRY"
        await hass.async_block_till_done()
        assert cancelled.is_set()
        gate.set()


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_ranking_stored_for_another_contract_is_not_served(
    hass: HomeAssistant, fetch: AsyncMock, hass_storage: dict[str, Any]
) -> None:
    """Today's ranking was made while the household was on another contract:
    its saving is against a contract left, so it is not shown."""
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    key = f"{DOMAIN}.{entry.entry_id}"
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "ranking": {
                "day": "2026-09-15",
                "own": ["luminus", "luminus_comfyflex"],
                "rows": [
                    ["engie", "engie_flow", "Engie Flow", 1400.0],
                    ["luminus", "luminus_comfyflex", "Luminus ComfyFlex", 1900.0],
                ],
            }
        },
    }
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.daily_ranking is None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_ranking_made_under_other_settings_is_ranked_again(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """A reload keeps the day's ranking; a change of the yearly volume ranks
    the day again, since the saving was priced for another household."""
    cheaper = Quote("luminus", "x", "Cheap", 1000.0, 0.08, 100.0, True, False)
    ranked = AsyncMock(return_value=([cheaper], 0))
    with (
        patch("custom_components.be_gas_prices.coordinator.rank", ranked),
        patch("custom_components.be_gas_prices.coordinator.ranking_minute", return_value=0),
    ):
        entry = await _setup(hass, {**DATA, CONF_DAILY_COMPARE: True})
        assert ranked.await_count == 1
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert ranked.await_count == 1
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_ANNUAL_CONSUMPTION_KWH: 4000.0}
        )
        await hass.async_block_till_done()
        assert ranked.await_count == 2


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_ranking_that_priced_nothing_is_tried_again(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    failed = Quote("luminus", "x", "Cheap", None, None, None, False, False, "timeout")
    cheaper = Quote("luminus", "x", "Cheap", 1000.0, 0.08, 100.0, True, False)
    ranked = AsyncMock(side_effect=[([failed], 0), ([cheaper], 0)])
    with (
        patch("custom_components.be_gas_prices.coordinator.rank", ranked),
        patch("custom_components.be_gas_prices.coordinator.ranking_minute", return_value=0),
    ):
        entry = await _setup(hass, {**DATA, CONF_DAILY_COMPARE: True})
        assert entry.runtime_data.daily_ranking is None
        freezer.tick(timedelta(hours=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert ranked.await_count == 2
    ranking = entry.runtime_data.daily_ranking
    assert ranking is not None and ranking.rows


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_ranking_quotes_the_household_at_what_it_pays(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """The own row is the entry's own price, typed figures included, not
    the card of the month a new customer would sign."""
    data = {**DATA, CONF_CONTRACT_START_DATE: "2026-03-01", CONF_MANUAL_FACTOR: 0.2}
    entry = await _setup(hass, data)
    own = entry.runtime_data.own_contract()
    assert own is not None and own.contract == "engie_flow"
    energy = own.card.energy
    assert isinstance(energy, IndexedRates)
    assert energy.factor == pytest.approx(0.2 / 100 * 1.06)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_contract_signed_on_a_card_waiving_its_fee_pays_none_from_its_start(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """Signed on 10 September on a card waiving its subscription for twelve
    months: September's bill pays FLOW's 50 a year only before the 10th, the
    yearly fixed costs read without it and a comparison quotes the household
    on its own waiver."""
    fetch.return_value = replace(fetch.return_value, fee_waived_months=12)
    days = {date(2026, 1, 1) + timedelta(days=n): 10.0 for n in range(258)}
    with patch(
        "custom_components.be_gas_prices.coordinator.GasCoordinator._read_meter",
        AsyncMock(return_value=("energy", days)),
    ):
        entry = await _setup(hass, {**DATA, CONF_CONTRACT_START_DATE: "2026-09-10"})
    coordinator = entry.runtime_data
    months = {bill.month: bill for bill in coordinator.data.months}
    assert months["2026-08"].fixed_cost == pytest.approx((50.0 + 140.93) * 31 / 365)
    assert months["2026-09"].fixed_cost == pytest.approx(
        (50.0 + 140.93) * 15 / 365 - 50.0 * 6 / 365
    )
    fixed = hass.states.get("sensor.engie_flow_fixed_costs_per_year")
    assert fixed is not None and float(fixed.state) == pytest.approx(140.93)
    supplier = hass.states.get("sensor.engie_flow_supplier_fixed_fee_per_year")
    assert supplier is not None and float(supplier.state) == pytest.approx(0.0)
    own = coordinator.own_contract()
    assert own is not None and own.fee_waived == (date(2026, 9, 10), date(2027, 9, 10))


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_contract_signed_before_the_waiving_card_pays_its_fee(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """The card in hand waives its subscription for contracts signed on it;
    one signed in March, on a card not held, pays it."""
    fetch.return_value = replace(fetch.return_value, fee_waived_months=12)
    entry = await _setup(hass, {**DATA, CONF_CONTRACT_START_DATE: "2026-03-01"})
    fixed = hass.states.get("sensor.engie_flow_fixed_costs_per_year")
    assert fixed is not None and float(fixed.state) == pytest.approx(50.0 + 140.93)
    own = entry.runtime_data.own_contract()
    assert own is not None and own.fee_waived is None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_ranking_that_priced_only_the_household_is_tried_again(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """The network down at the ranking minute: the own row is priced on the
    card in hand, every other quote fails, and the day is ranked again."""
    own = Quote("engie", "engie_flow", "Engie Flow", 1500.0, 0.09, 100.0, True, False)
    failed = Quote("luminus", "x", "Cheap", None, None, None, False, False, "timeout")
    cheaper = Quote("luminus", "x", "Cheap", 1000.0, 0.08, 100.0, True, False)
    ranked = AsyncMock(side_effect=[([own, failed], 0), ([cheaper, own], 0)])
    with (
        patch("custom_components.be_gas_prices.coordinator.rank", ranked),
        patch("custom_components.be_gas_prices.coordinator.ranking_minute", return_value=0),
    ):
        entry = await _setup(hass, {**DATA, CONF_DAILY_COMPARE: True})
        assert entry.runtime_data.daily_ranking is None
        freezer.tick(timedelta(hours=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    ranking = entry.runtime_data.daily_ranking
    assert ranking is not None and ranking.saving == pytest.approx(500.0)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_pricing_error_clears_once_the_card_prices_again(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """The ORES row has no T1: a measured year falling into it fails the
    tick, and the reason goes once the year is back in T2, though the card,
    not due, is not fetched again."""
    card = fetch.return_value
    ores = card.dsos[DSO_ORES]
    no_t1 = replace(ores, tiers={k: v for k, v in ores.tiers.items() if k != "t1"})
    fetch.return_value = replace(card, dsos={**card.dsos, DSO_ORES: no_t1})

    def days(per_day: float) -> dict[date, float]:
        return {date(2025, 9, 15) + timedelta(days=n): per_day for n in range(366)}

    meter = AsyncMock(return_value=("energy", days(50.0)))
    with patch("custom_components.be_gas_prices.coordinator.GasCoordinator._read_meter", meter):
        entry = await _setup(hass)
        coordinator = entry.runtime_data
        meter.return_value = ("energy", days(10.0))
        freezer.tick(timedelta(hours=1))
        await coordinator.async_refresh()
        assert not coordinator.last_update_success
        assert coordinator.last_error
        meter.return_value = ("energy", days(50.0))
        freezer.tick(timedelta(hours=1))
        await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.last_error == ""
    assert coordinator.data.last_error == ""
    assert fetch.await_count == 1


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_one_unreadable_calorific_month_leaves_the_others_read(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """March's file cannot be read: the months after it are read all the
    same, and August converts on August's value."""
    station = "541234"
    months = {f"2026-{m:02d}": f"GCV2026{m:02d}.txt" for m in range(1, 9)}

    async def fetch_month(_session: Any, _context: Any, _key: Any, path: str) -> Any:
        if path == "GCV202603.txt":
            raise calorific.CalorificError("calorific value file has no header")
        return {calorific.Station(ean=station, name="X"): 11.0 + int(path[7:9]) / 100}

    data = {**DATA, CONF_CONVERSION_MODE: CONVERSION_STATION, CONF_STATION: station}
    with (
        patch.object(calorific, "build_ssl_context", lambda: None),
        patch.object(calorific, "subscription_key", AsyncMock(return_value="k")),
        patch.object(calorific, "list_months", AsyncMock(return_value=months)),
        patch.object(calorific, "fetch_month", fetch_month),
    ):
        entry = await _setup(hass, data)
    assert entry.runtime_data._m3_factor("2026-08") == (pytest.approx(11.08), "2026-08")


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_station_value_outside_the_band_leaves_its_month_to_the_one_before(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """August's file gives the station 115,19 kWh a cubic metre, ten times
    its value: the station has none that month, and August converts on
    July's, as a month not published yet does."""
    station = "541454827090000155"
    months = {"2026-07": "GCV202607.txt", "2026-08": "GCV202608.txt"}
    head = "GCVMonth,ARSName,ARSEanGSRN,GCVValue\r\n"
    files = {
        "GCV202607.txt": head + f'2026-07,GOS X,{station},"11,4"\r\n',
        "GCV202608.txt": head
        + f'2026-08,GOS X,{station},"115,19"\r\n'
        + '2026-08,GOS Y,541454827090000087,"11,6"\r\n',
    }

    async def get(_session: Any, _context: Any, url: str, *_args: Any) -> bytes:
        return files[url.rsplit("/", 1)[-1]].encode()

    data = {**DATA, CONF_CONVERSION_MODE: CONVERSION_STATION, CONF_STATION: station}
    with (
        patch.object(calorific, "build_ssl_context", lambda: None),
        patch.object(calorific, "subscription_key", AsyncMock(return_value="k")),
        patch.object(calorific, "list_months", AsyncMock(return_value=months)),
        patch.object(calorific, "_get", get),
    ):
        entry = await _setup(hass, data)
    assert entry.runtime_data._gcv == {"2026-07": pytest.approx(11.4)}
    assert entry.runtime_data._m3_factor("2026-08") == (pytest.approx(11.4), "2026-07")


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize(
    ("values", "asked", "held"),
    [
        (
            {"2026-07": 11.4, "2026-08": None},
            ["GCV202608.txt"],
            {"2026-07": 11.4, "2026-08": 11.6},
        ),
        ("damaged", ["GCV202607.txt", "GCV202608.txt"], {"2026-07": 11.6, "2026-08": 11.6}),
    ],
)
async def test_a_stored_calorific_value_that_is_no_number_is_read_again(
    hass: HomeAssistant,
    fetch: AsyncMock,
    hass_storage: dict[str, Any],
    values: Any,
    asked: list[str],
    held: dict[str, float],
) -> None:
    """An infinity an older release took off a month file was stored as
    null. The entry still sets up, and reads that month again, or every
    month where what is stored is no table at all."""
    station = "541234"
    months = {"2026-07": "GCV202607.txt", "2026-08": "GCV202608.txt"}
    fetch_month = AsyncMock(return_value={calorific.Station(ean=station, name="X"): 11.6})
    data = {**DATA, CONF_CONVERSION_MODE: CONVERSION_STATION, CONF_STATION: station}
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=data)
    key = f"{DOMAIN}.{entry.entry_id}"
    stored = {"station": station, "values": values}
    hass_storage[key] = {"version": 1, "key": key, "data": {"gcv": stored}}
    with (
        patch.object(calorific, "build_ssl_context", lambda: None),
        patch.object(calorific, "subscription_key", AsyncMock(return_value="k")),
        patch.object(calorific, "list_months", AsyncMock(return_value=months)),
        patch.object(calorific, "fetch_month", fetch_month),
    ):
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert [call.args[3] for call in fetch_month.await_args_list] == asked
    assert entry.runtime_data._gcv == held


_READ_METER = "custom_components.be_gas_prices.coordinator.GasCoordinator._read_meter"


def _a_year_of_gas() -> dict[date, float]:
    return {date(2025, 9, 15) + timedelta(days=n): 10.0 for n in range(366)}


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize(
    ("state_class", "volume"),
    [("total_increasing", 3650.0), ("total", 3650.0 * 365 / 355)],
)
async def test_an_outage_counts_once_on_a_meter_that_carries_it(
    hass: HomeAssistant, fetch: AsyncMock, state_class: str, volume: float
) -> None:
    """A total_increasing meter's first day back holds the gas of the ten
    days it has no rows for, shared over them; another meter may have lost
    it, and its missing days are scaled as before."""
    days = _a_year_of_gas()
    for n in range(1, 11):
        del days[date(2026, 1, n)]
    days[date(2026, 1, 11)] = 110.0
    hass.states.async_set("sensor.gas", "1234", {"state_class": state_class})
    with (
        patch(
            "custom_components.be_gas_prices.coordinator.discover_energy_gas_meter",
            AsyncMock(return_value=("sensor.gas", 1)),
        ),
        patch(
            "custom_components.be_gas_prices.coordinator.statistic_kind",
            AsyncMock(return_value="energy"),
        ),
        patch(
            "custom_components.be_gas_prices.coordinator.daily_changes",
            AsyncMock(return_value=days),
        ),
    ):
        entry = await _setup(hass)
    data = entry.runtime_data.data
    assert data.rolling_year_kwh == pytest.approx(volume)
    assert data.annual_kwh == pytest.approx(volume)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize(("days", "basis"), [(366, "measured"), (100, "entered")])
async def test_the_rolling_year_cost_falls_back_on_the_typed_volume(
    hass: HomeAssistant, fetch: AsyncMock, days: int, basis: str
) -> None:
    """A meter short of a year has no rolling volume: the rolling year cost
    prices the 17 000 kWh typed at setup, and says so."""
    gas = {date(2026, 9, 15) - timedelta(days=n): 10.0 for n in range(days)}
    with patch(_READ_METER, AsyncMock(return_value=("energy", gas))):
        entry = await _setup(hass)
    data = entry.runtime_data.data
    assert data.breakdown is not None and data.fixed is not None
    volume = 3650.0 if days == 366 else 17_000.0
    assert (data.rolling_year_kwh is None) is (days == 100)
    assert data.projected_year_basis == basis
    assert data.projected_year_cost == pytest.approx(
        volume * data.breakdown.all_in + data.fixed.total
    )
    rolling = hass.states.get("sensor.engie_flow_rolling_year_cost")
    assert rolling is not None and rolling.attributes["volume_basis"] == basis


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_setup_s_own_refresh_reads_no_meter(hass: HomeAssistant, fetch: AsyncMock) -> None:
    """Home Assistant waits on it: the meter is read by the refresh setup
    starts in the background once it is done, once, though the past months'
    cards landing ask for a reprice of their own too."""
    read = AsyncMock(return_value=("energy", _a_year_of_gas()))
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    entry.add_to_hass(hass)
    with patch(_READ_METER, read):
        coordinator = GasCoordinator(hass, entry, defer_meter_reads=True)
        await coordinator.async_refresh()
        assert read.await_count == 0
        assert coordinator.meter_reads_pending
        # Nothing read and nothing held: no volume to price the year on.
        assert coordinator.data.projected_year_cost is None
        assert coordinator.data.projected_year_basis is None
        assert coordinator.meter_coverage is None
        await coordinator.async_reprice(lambda: coordinator.meter_reads_pending)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert read.await_count == 1
    assert not coordinator.meter_reads_pending
    assert coordinator.data.current_year_cost is not None
    assert coordinator.meter_coverage is not None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_restart_shows_the_figures_from_before_it_until_the_meter_is_read(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    with patch(_READ_METER, AsyncMock(return_value=("energy", _a_year_of_gas()))):
        entry = await _setup(hass)
    before = entry.runtime_data.data
    assert before.current_year_cost is not None and before.annual_kwh_measured
    gate = asyncio.Event()

    async def slow(_self: Any, _today: date) -> Any:
        await gate.wait()
        return ("energy", _a_year_of_gas())

    with patch(_READ_METER, slow):
        assert await hass.config_entries.async_reload(entry.entry_id)
        coordinator = entry.runtime_data
        held = coordinator.data
        assert coordinator.meter_reads_pending
        assert held.current_year_cost == pytest.approx(before.current_year_cost)
        assert held.current_month_cost == pytest.approx(before.current_month_cost)
        assert held.rolling_year_kwh == pytest.approx(before.rolling_year_kwh)
        assert held.annual_kwh == pytest.approx(before.annual_kwh)
        assert held.annual_kwh_measured
        assert held.projected_year_basis == "measured"
        assert held.projected_year_cost == pytest.approx(before.projected_year_cost)
        gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert not coordinator.meter_reads_pending
    assert coordinator.data.months


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_setup_s_own_tick_still_names_the_meter(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """It reads no statistics, but which meter it is comes from the Energy
    dashboard's settings: the several-meters card and the meter attribute
    are there at once, the unit card once the meter is read."""
    gate = asyncio.Event()

    async def kind(_hass: Any, _meter: str) -> Any:
        await gate.wait()
        raise RecorderUnavailable("sensor.gas reports in a unit that is no volume")

    with (
        patch(
            "custom_components.be_gas_prices.coordinator.discover_energy_gas_meter",
            AsyncMock(return_value=("sensor.gas", 2)),
        ),
        patch("custom_components.be_gas_prices.coordinator.statistic_kind", kind),
    ):
        entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        issues = ir.async_get(hass)
        assert entry.runtime_data.meter_reads_pending
        assert entry.runtime_data.data.meter == "sensor.gas"
        assert issues.async_get_issue(DOMAIN, f"several_meters_{entry.entry_id}")
        assert not issues.async_get_issue(DOMAIN, f"meter_unit_{entry.entry_id}")
        gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert issues.async_get_issue(DOMAIN, f"meter_unit_{entry.entry_id}")


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_meter_read_after_setup_asks_no_supplier_again(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """A card that fails once at setup counts once: the meter read setup
    starts right after its own tick leaves the card to the next tick."""
    card = fetch.return_value
    fetch.side_effect = ExtractorError("Engie: variable price block or formula not found")
    with patch(
        "custom_components.be_gas_prices.coordinator_card.fetch_archived_row",
        AsyncMock(return_value=ArchivedRow(card, False)),
    ):
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
    assert not entry.runtime_data.meter_reads_pending
    assert fetch.await_count == 1
    assert entry.runtime_data.failures == 1
    issues = ir.async_get(hass)
    # Raised at the first failure, as a card that does not parse is.
    assert issues.async_get_issue(DOMAIN, f"extractor_failed_{entry.entry_id}") is not None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_setup_reads_the_meter_when_the_typed_volume_cannot_be_priced(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """The ORES row has T1 only and the typed 17 000 kWh fall in T2: the
    meter's 3 650 kWh price, so setup reads it rather than retry for good."""
    card = fetch.return_value
    ores = card.dsos[DSO_ORES]
    t1_only = replace(ores, tiers={TIER_T1: ores.tiers[TIER_T1]})
    fetch.return_value = replace(card, dsos={**card.dsos, DSO_ORES: t1_only})
    read = AsyncMock(return_value=("energy", _a_year_of_gas()))
    with patch(_READ_METER, read):
        entry = await _setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.data.annual_kwh_measured
    assert not entry.runtime_data.meter_reads_pending
    assert read.await_count == 1


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_price_history_waits_for_the_meter_read(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """Drawn on the measured volume, not the typed one setup's own tick
    priced on: its stamp would keep that year as drawn."""
    volumes: list[float] = []

    async def backfill(_hass: Any, coordinator: Any) -> None:
        volumes.append(coordinator.household.annual_kwh)

    gate = asyncio.Event()

    async def slow(_self: Any, _today: date) -> Any:
        await gate.wait()
        return ("energy", _a_year_of_gas())

    with (
        patch("custom_components.be_gas_prices.backfill_once_a_year", backfill),
        patch(_READ_METER, slow),
    ):
        entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert volumes == []
        gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert volumes and volumes[0] == pytest.approx(3650.0)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_an_ignored_meter_card_stays_ignored_through_a_restart(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """The registry keeps an ignored card inactive across a restart: setup's
    own tick, which reads no meter, must not delete it for the meter read to
    create it afresh."""
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    entry.add_to_hass(hass)
    issues = ir.async_get(hass)
    key = f"meter_unit_{entry.entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        key,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="meter_unit",
        translation_placeholders={"entry": "x", "supplier": "y", "error": "z"},
    )
    issues.async_ignore(DOMAIN, key, True)

    async def kind(_hass: Any, _meter: str) -> Any:
        raise RecorderUnavailable("sensor.gas reports in a unit that is no volume")

    with (
        patch(
            "custom_components.be_gas_prices.coordinator.discover_energy_gas_meter",
            AsyncMock(return_value=("sensor.gas", 1)),
        ),
        patch("custom_components.be_gas_prices.coordinator.statistic_kind", kind),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    issue = issues.async_get_issue(DOMAIN, key)
    assert issue is not None and issue.dismissed_version is not None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_daily_ranking_waits_for_the_meter_read(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """Neither setup's own tick nor the ranking minute's listener ranks the
    day before the meter is read: the household is priced on its measured
    volume, and a day once ranked is not ranked again."""
    volumes: list[float] = []

    async def ranked(
        _session: Any, _region: str, household: Any, _month: str, **_kwargs: Any
    ) -> Any:
        volumes.append(household.annual_kwh)
        return ([], 0)

    gate = asyncio.Event()

    async def slow(_self: Any, _today: date) -> Any:
        await gate.wait()
        return ("energy", _a_year_of_gas())

    with (
        patch("custom_components.be_gas_prices.coordinator.rank", ranked),
        patch("custom_components.be_gas_prices.coordinator.ranking_minute", return_value=0),
        patch(_READ_METER, slow),
    ):
        entry = MockConfigEntry(
            domain=DOMAIN, title="Engie Flow", data={**DATA, CONF_DAILY_COMPARE: True}
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        entry.runtime_data.maybe_rank(date(2026, 9, 15))
        await hass.async_block_till_done()
        assert volumes == []
        gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert volumes == [pytest.approx(3650.0)]


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_forced_fetch_waiting_on_setup_is_not_made_meter_only(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """A Repairs fix flow confirmed while setup's own refresh runs waits on
    its lock: its forced fetch asks the supplier, the meter read setup
    starts after it being the one that asks no one."""
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    entry.add_to_hass(hass)
    fix: dict[str, Any] = {}
    real = GasCoordinator._refresh_index

    async def fix_flow(coordinator: GasCoordinator) -> None:
        await coordinator.async_force_refresh(wait=True)
        fix["forced_left"] = coordinator._force_refresh

    async def index(self: GasCoordinator) -> None:
        if "task" not in fix:
            fix["task"] = asyncio.create_task(fix_flow(self))
            await asyncio.sleep(0)
        await real(self)

    with (
        patch(_READ_METER, AsyncMock(return_value=("energy", _a_year_of_gas()))),
        patch.object(GasCoordinator, "_refresh_index", index),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await fix["task"]
        await hass.async_block_till_done(wait_background_tasks=True)
    # The fix flow's own refresh made the forced fetch.
    assert fix["forced_left"] is False


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_meter_read_that_fails_still_names_the_meter_problem(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """The held measured volume prices at setup, and the recorder failing
    the meter read after it leaves the held figures and that volume
    standing, rather than the typed volume the card cannot price; the card
    naming the recorder problem is raised all the same."""
    card = fetch.return_value
    ores = card.dsos[DSO_ORES]
    t1_only = replace(ores, tiers={TIER_T1: ores.tiers[TIER_T1]})
    fetch.return_value = replace(card, dsos={**card.dsos, DSO_ORES: t1_only})
    discover = AsyncMock(return_value=("sensor.gas", 1))
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    entry.add_to_hass(hass)
    with (
        patch("custom_components.be_gas_prices.coordinator.discover_energy_gas_meter", discover),
        patch(
            "custom_components.be_gas_prices.coordinator.statistic_kind",
            AsyncMock(return_value="energy"),
        ),
        patch(
            "custom_components.be_gas_prices.coordinator.daily_changes",
            AsyncMock(return_value=_a_year_of_gas()),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    async def broken(_hass: Any, _meter: str) -> Any:
        raise RecorderUnavailable("recorder query for sensor.gas failed: database locked")

    with (
        patch("custom_components.be_gas_prices.coordinator.discover_energy_gas_meter", discover),
        patch("custom_components.be_gas_prices.coordinator.statistic_kind", broken),
    ):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = entry.runtime_data
    assert coordinator.last_update_success
    assert coordinator.data.annual_kwh_measured
    assert coordinator.data.current_year_cost is not None
    assert not coordinator.meter_reads_pending
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, f"meter_unit_{entry.entry_id}") is not None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_home_assistant_without_its_recorder_is_told_so(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """Without the recorder no meter can be read and the costs stay unknown
    for good; a card says why, and goes once the recorder runs."""
    with patch("custom_components.be_gas_prices.issues.recorder_loaded", return_value=False):
        entry = await _setup(hass)
    issues = ir.async_get(hass)
    key = f"recorder_missing_{entry.entry_id}"
    issue = issues.async_get_issue(DOMAIN, key)
    assert issue is not None and issue.translation_key == "recorder_missing"
    let_the_fetch_interval_pass(entry.runtime_data)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert issues.async_get_issue(DOMAIN, key) is None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_restart_on_a_named_meter_shows_its_held_figures(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """The figures are held with the meter they were read off, which setup's
    own tick resolves before it looks them up."""
    data = {**DATA, CONF_GAS_METER: "sensor.gas"}
    with (
        patch(
            "custom_components.be_gas_prices.coordinator.statistic_kind",
            AsyncMock(return_value="energy"),
        ),
        patch(
            "custom_components.be_gas_prices.coordinator.daily_changes",
            AsyncMock(return_value=_a_year_of_gas()),
        ),
    ):
        entry = await _setup(hass, data)
    before = entry.runtime_data.data.current_year_cost
    assert before is not None
    gate = asyncio.Event()

    async def slow(*_args: Any) -> Any:
        await gate.wait()
        return _a_year_of_gas()

    with (
        patch(
            "custom_components.be_gas_prices.coordinator.statistic_kind",
            AsyncMock(return_value="energy"),
        ),
        patch("custom_components.be_gas_prices.coordinator.daily_changes", slow),
    ):
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert entry.runtime_data.meter_reads_pending
        assert entry.runtime_data.data.current_year_cost == pytest.approx(before)
        gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_restart_waiting_for_the_energy_manager_keeps_the_held_figures(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """The Energy dashboard's meter is not known while the energy manager
    loads: the held figures stand, in the store too, the ranking and the
    price history go ahead on the held volume rather than wait for a load
    that may never end, an ignored meter card stays ignored, a failing tick
    included, and the tick that names the meter reads it."""
    volumes: list[float] = []

    async def ranked(
        _session: Any, _region: str, household: Any, _month: str, **_kwargs: Any
    ) -> Any:
        volumes.append(household.annual_kwh)
        return ([], 0)

    drawn: list[float] = []

    async def backfill(_hass: Any, coordinator: Any) -> None:
        drawn.append(coordinator.household.annual_kwh)

    discover = AsyncMock(return_value=("sensor.gas", 1))
    consumption = AsyncMock(return_value=_a_year_of_gas())
    data = {**DATA, CONF_DAILY_COMPARE: True}
    with (
        patch("custom_components.be_gas_prices.coordinator.discover_energy_gas_meter", discover),
        patch(
            "custom_components.be_gas_prices.coordinator.statistic_kind",
            AsyncMock(return_value="energy"),
        ),
        patch("custom_components.be_gas_prices.coordinator.daily_changes", consumption),
        patch("custom_components.be_gas_prices.coordinator.rank", ranked),
        patch("custom_components.be_gas_prices.coordinator.ranking_minute", return_value=24 * 60),
        patch("custom_components.be_gas_prices.backfill_once_a_year", backfill),
    ):
        entry = await _setup(hass, data)
        before = entry.runtime_data.data.current_year_cost
        assert before is not None
        assert await hass.config_entries.async_unload(entry.entry_id)
        issues = ir.async_get(hass)
        key = f"meter_unit_{entry.entry_id}"
        ir.async_create_issue(
            hass,
            DOMAIN,
            key,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="meter_unit",
            translation_placeholders={"entry": "x", "supplier": "y", "error": "z"},
        )
        issues.async_ignore(DOMAIN, key, True)
        drawn.clear()
        discover.return_value = (None, None)
        with patch("custom_components.be_gas_prices.coordinator.ranking_minute", return_value=0):
            # Setup's own tick, then the meter read it starts.
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done(wait_background_tasks=True)
            coordinator = entry.runtime_data
            assert not coordinator.meter_reads_pending
            assert coordinator.data.current_year_cost == pytest.approx(before)
            assert coordinator.data.annual_kwh == pytest.approx(3650.0)
            assert coordinator._held is not None
            assert coordinator._held["current_year_cost"] == pytest.approx(before)
            assert volumes[0] == pytest.approx(3650.0)
            assert drawn[0] == pytest.approx(3650.0)
            # The held volume falls in a tier the card no longer prices.
            snapshot = coordinator._snapshot
            assert snapshot is not None
            ores = snapshot.dsos[DSO_ORES]
            t2_only = replace(ores, tiers={TIER_T2: ores.tiers[TIER_T2]})
            coordinator._snapshot = replace(snapshot, dsos={**snapshot.dsos, DSO_ORES: t2_only})
            let_the_fetch_interval_pass(coordinator)
            await coordinator.async_refresh()
            assert not coordinator.last_update_success
            issue = issues.async_get_issue(DOMAIN, key)
            assert issue is not None and issue.dismissed_version is not None
            coordinator._snapshot = snapshot
            consumption.reset_mock()
            discover.return_value = ("sensor.gas", 1)
            let_the_fetch_interval_pass(coordinator)
            await coordinator.async_refresh()
            await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.last_update_success
    consumption.assert_awaited()
    assert coordinator.data.current_year_cost == pytest.approx(before)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_setup_waiting_for_the_energy_manager_does_not_read_twice(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """The typed volume falls in a tier the card does not price, and no
    meter is named to read: setup fails at once and leaves the meter card
    to the tick that reads it."""
    card = fetch.return_value
    ores = card.dsos[DSO_ORES]
    t1_only = replace(ores, tiers={TIER_T1: ores.tiers[TIER_T1]})
    fetch.return_value = replace(card, dsos={**card.dsos, DSO_ORES: t1_only})
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    entry.add_to_hass(hass)
    issues = ir.async_get(hass)
    key = f"meter_unit_{entry.entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        key,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="meter_unit",
        translation_placeholders={"entry": "x", "supplier": "y", "error": "z"},
    )
    issues.async_ignore(DOMAIN, key, True)
    discover = AsyncMock(return_value=(None, None))
    with patch("custom_components.be_gas_prices.coordinator.discover_energy_gas_meter", discover):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert discover.await_count == 1
    issue = issues.async_get_issue(DOMAIN, key)
    assert issue is not None and issue.dismissed_version is not None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_tick_waiting_for_the_energy_manager_leaves_landed_cards_to_price(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """August's card lands while a tick still waiting for the energy manager
    holds the lock: that tick reads no meter, so the reprice August asks for
    still runs once it is done and reads the meter the manager names by
    then."""
    card = fetch.return_value
    august = replace(card, publication_label="2026-08", valid_until=date(2026, 8, 31))
    card_gate = asyncio.Event()
    fetch_gate = asyncio.Event()
    meter_gate = asyncio.Event()
    meter_gate.set()
    named: tuple[str | None, int | None] = (None, None)
    asked: list[tuple[str | None, int | None]] = []

    async def for_month(_session: Any, _contract: str, _region: str, month: date) -> Any:
        if month != date(2026, 8, 1):
            return None
        await card_gate.wait()
        return august

    async def slow_fetch(*_args: Any, **_kwargs: Any) -> Any:
        await fetch_gate.wait()
        return card

    async def discover(_hass: Any) -> tuple[str | None, int | None]:
        answer = named
        asked.append(answer)
        await meter_gate.wait()
        return answer

    read = AsyncMock(return_value=("energy", _a_year_of_gas()))
    stub = replace(providers.EXTRACTORS["engie"], fetch_for_month=for_month)
    with (
        patch.dict(providers.EXTRACTORS, {"engie": stub}),
        patch("custom_components.be_gas_prices.coordinator.discover_energy_gas_meter", discover),
        patch(_READ_METER, read),
    ):
        entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        for _ in range(20):
            await asyncio.sleep(0)
        coordinator = entry.runtime_data
        # Setup's own tick and the meter read it starts, neither with a meter.
        assert len(asked) == 2
        assert not coordinator.meter_reads_pending
        fetch.side_effect = slow_fetch
        await coordinator.async_force_refresh()
        for _ in range(20):
            await asyncio.sleep(0)
        # August lands with the forced tick fetching, and its reprice waits.
        card_gate.set()
        for _ in range(20):
            await asyncio.sleep(0)
        meter_gate.clear()
        fetch_gate.set()
        for _ in range(20):
            await asyncio.sleep(0)
        assert len(asked) == 3
        named = ("sensor.gas", 1)
        meter_gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert asked[3:] == [("sensor.gas", 1)]
    read.assert_awaited_once()
    assert coordinator.meter == "sensor.gas"


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_month_cards_landing_after_setup_ask_no_supplier_again(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """The past months' cards take a round trip to land: the tick they ask
    for prices again on them, without fetching the failing card a second
    time and counting it twice."""
    card = fetch.return_value
    fetch.side_effect = ExtractorError("Engie: variable price block or formula not found")
    gate = asyncio.Event()

    async def slow_archive(*_args: Any, **_kwargs: Any) -> Any:
        await gate.wait()

    with (
        patch(
            "custom_components.be_gas_prices.coordinator_card.fetch_archived_row",
            AsyncMock(return_value=ArchivedRow(card, False)),
        ),
        patch("custom_components.be_gas_prices.month_cards.fetch_archived_card", slow_archive),
    ):
        entry = MockConfigEntry(
            domain=DOMAIN, title="Engie Flow", data={**DATA, CONF_CARD_ARCHIVE: True}
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert fetch.await_count == 1
    assert entry.runtime_data.failures == 1


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_restart_reads_the_meter_once(hass: HomeAssistant, fetch: AsyncMock) -> None:
    """The past months' cards land from the cache at once and ask for a
    reprice before the meter read setup starts: the first to run reads the
    meter, and the other has nothing left to do."""
    read = AsyncMock(return_value=("energy", _a_year_of_gas()))
    with patch(_READ_METER, read):
        entry = await _setup(hass)
        before = read.await_count
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert read.await_count - before == 1


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_fetch_forced_during_the_startup_reprice_is_made(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """The refresh button pressed while the meter is read after setup, with
    August's card landing then: the press and the reprice August asks for
    both wait on the lock, and whichever runs first makes the one fetch."""
    card = fetch.return_value
    august = replace(card, publication_label="2026-08", valid_until=date(2026, 8, 31))
    meter_gate = asyncio.Event()
    card_gate = asyncio.Event()
    reads = 0

    async def for_month(_session: Any, _contract: str, _region: str, month: date) -> Any:
        if month != date(2026, 8, 1):
            return None
        await card_gate.wait()
        return august

    async def slow(_self: Any, _today: date) -> Any:
        nonlocal reads
        reads += 1
        await meter_gate.wait()
        return ("energy", _a_year_of_gas())

    stub = replace(providers.EXTRACTORS["engie"], fetch_for_month=for_month)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}), patch(_READ_METER, slow):
        entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        for _ in range(20):
            await asyncio.sleep(0)
        coordinator = entry.runtime_data
        assert reads == 1
        before = fetch.await_count
        await coordinator.async_force_refresh()
        card_gate.set()
        for _ in range(20):
            await asyncio.sleep(0)
        meter_gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)
        freezer.tick(timedelta(seconds=15))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert reads == 2
    assert fetch.await_count == before + 1


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_fetch_forced_during_a_long_startup_meter_read_is_made(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """The meter read after setup outlasts the cooldown a requested refresh
    would wait out, which Home Assistant drops with the lock held: the
    press waits on the lock itself and is fetched once the read is done."""
    gate = asyncio.Event()

    async def slow(_self: Any, _today: date) -> Any:
        await gate.wait()
        return ("energy", _a_year_of_gas())

    with patch(_READ_METER, slow):
        entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        before = fetch.await_count
        await coordinator.async_force_refresh()
        freezer.tick(timedelta(seconds=12))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)
        freezer.tick(timedelta(seconds=30))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert fetch.await_count == before + 1
    assert not coordinator._force_refresh


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_fix_flow_during_the_startup_reprice_fetches_once(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """The stale card's Repairs fix confirmed while the meter is read after
    setup, the card failing for good: one fetch and one failure."""
    gate = asyncio.Event()

    async def slow(_self: Any, _today: date) -> Any:
        await gate.wait()
        return ("energy", _a_year_of_gas())

    with patch(_READ_METER, slow):
        entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        before = fetch.await_count
        fetch.side_effect = ExtractorError("Engie: variable price block or formula not found")
        flow = hass.async_create_task(coordinator.async_force_refresh(wait=True))
        for _ in range(10):
            await asyncio.sleep(0)
        gate.set()
        await flow
        await hass.async_block_till_done(wait_background_tasks=True)
        freezer.tick(timedelta(seconds=30))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert fetch.await_count == before + 1
    assert coordinator.failures == 1


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_press_during_a_long_hourly_tick_is_fetched_after_it(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """An hourly tick whose meter read outlasts the cooldown of a requested
    refresh: the press is fetched once that tick is done, not an hour on."""
    gate = asyncio.Event()
    slow_reads = False

    async def read(_self: Any, _today: date) -> Any:
        if slow_reads:
            await gate.wait()
        return ("energy", _a_year_of_gas())

    with patch(_READ_METER, read):
        entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        coordinator = entry.runtime_data
        slow_reads = True
        freezer.tick(timedelta(minutes=61))
        async_fire_time_changed(hass)
        for _ in range(20):
            await asyncio.sleep(0)
        before = fetch.await_count
        await coordinator.async_force_refresh()
        freezer.tick(timedelta(seconds=12))
        async_fire_time_changed(hass)
        for _ in range(20):
            await asyncio.sleep(0)
        gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)
        freezer.tick(timedelta(seconds=60))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert fetch.await_count == before + 1
    assert not coordinator._force_refresh


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_forced_fetch_that_failed_is_not_made_again_by_a_reprice(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """The refresh button pressed during the startup meter read, the card
    failing: the fetch is made once, and the reprice August's card asks for
    a moment later prices without fetching it again."""
    card = fetch.return_value
    august = replace(card, publication_label="2026-08", valid_until=date(2026, 8, 31))
    meter_gate = asyncio.Event()
    card_gate = asyncio.Event()

    async def for_month(_session: Any, _contract: str, _region: str, month: date) -> Any:
        if month != date(2026, 8, 1):
            return None
        await card_gate.wait()
        return august

    async def slow(_self: Any, _today: date) -> Any:
        await meter_gate.wait()
        return ("energy", _a_year_of_gas())

    stub = replace(providers.EXTRACTORS["engie"], fetch_for_month=for_month)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}), patch(_READ_METER, slow):
        entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        for _ in range(20):
            await asyncio.sleep(0)
        coordinator = entry.runtime_data
        before = fetch.await_count
        fetch.side_effect = ExtractorError("Engie: variable price block or formula not found")
        await coordinator.async_force_refresh()
        meter_gate.set()
        for _ in range(50):
            await asyncio.sleep(0)
        assert fetch.await_count == before + 1
        freezer.tick(timedelta(seconds=5))
        card_gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert fetch.await_count == before + 1
    assert coordinator.failures == 1


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_refresh_service_returns_once_its_fetch_is_done(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """An automation that refreshes, then reads the prices, reads those the
    fetch gave."""
    entry = await _setup(hass)
    card = fetch.return_value
    release = asyncio.Event()

    async def slow(*_args: Any, **_kwargs: Any) -> Any:
        await release.wait()
        return card

    fetch.side_effect = slow
    call = hass.async_create_task(
        hass.services.async_call(DOMAIN, "refresh", {"entry_id": entry.entry_id}, blocking=True)
    )
    for _ in range(50):
        await asyncio.sleep(0)
    assert not call.done()
    release.set()
    await call
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_press_during_an_hourly_probe_fetches_once(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """The hourly tick waits on the supplier's probe when the button is
    pressed: it reads the press past the probe and fetches for it, and the
    press's own tick has nothing left to fetch, so a failing card counts
    once."""
    gate = asyncio.Event()
    probing = asyncio.Event()
    slow_probe = False

    async def probe(*_args: Any) -> str:
        if slow_probe:
            probing.set()
            await gate.wait()
        return "etag-1"

    stub = replace(providers.EXTRACTORS["engie"], probe=probe)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        entry = await _setup(hass)
        coordinator = entry.runtime_data
        before = fetch.await_count
        fetch.side_effect = ExtractorError("Engie: variable price block or formula not found")
        slow_probe = True
        freezer.tick(timedelta(minutes=61))
        async_fire_time_changed(hass)
        await asyncio.wait_for(probing.wait(), 5)
        await coordinator.async_force_refresh()
        gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)
        freezer.tick(timedelta(seconds=11))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert fetch.await_count == before + 1
    assert coordinator.failures == 1


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_reprice_queued_before_a_press_makes_its_fetch(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """August's card lands during the startup meter read, so its reprice
    waits on the lock, then the button is pressed: the reprice, first in
    line, turns full for the fetch the press asked for, and the press's own
    tick then has nothing left to do, so the meter is read twice in all,
    not three times."""
    card = fetch.return_value
    august = replace(card, publication_label="2026-08", valid_until=date(2026, 8, 31))
    meter_gate = asyncio.Event()
    card_gate = asyncio.Event()
    reads = 0

    async def for_month(_session: Any, _contract: str, _region: str, month: date) -> Any:
        if month != date(2026, 8, 1):
            return None
        await card_gate.wait()
        return august

    async def slow(_self: Any, _today: date) -> Any:
        nonlocal reads
        reads += 1
        await meter_gate.wait()
        return ("energy", _a_year_of_gas())

    stub = replace(providers.EXTRACTORS["engie"], fetch_for_month=for_month)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}), patch(_READ_METER, slow):
        entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        for _ in range(50):
            await asyncio.sleep(0)
        coordinator = entry.runtime_data
        card_gate.set()
        for _ in range(50):
            await asyncio.sleep(0)
        before = fetch.await_count
        await coordinator.async_force_refresh()
        meter_gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)
        freezer.tick(timedelta(seconds=15))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert fetch.await_count == before + 1
    assert reads == 2


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_press_on_a_custom_entry_counts_as_made(hass: HomeAssistant) -> None:
    """The typed card has nothing to fetch: a press is made by the tick it
    asks for, so a reprice after it stays one."""
    data = {
        **DATA,
        CONF_SUPPLIER: SUPPLIER_CUSTOM,
        CONF_CONTRACT: CUSTOM_CONTRACT,
        CONF_CUSTOM_PRICE: 7.5,
        CONF_CUSTOM_T1_FIXED: 15.0,
        CONF_CUSTOM_T1_PROP: 2.0,
        CONF_CUSTOM_T2_FIXED: 80.0,
        CONF_CUSTOM_T2_PROP: 1.0,
        CONF_CUSTOM_TRANSPORT: 0.165,
        CONF_CUSTOM_EXCISE_LOW: 1.09286,
    }
    with patch(_READ_METER, AsyncMock(return_value=("energy", _a_year_of_gas()))):
        entry = await _setup(hass, data)
        coordinator = entry.runtime_data
        await coordinator.async_force_refresh(wait=True)
    assert coordinator._force_made == coordinator._force_asked == 1


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_past_months_cards_landing_after_setup_are_priced(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """August's card takes a round trip to land: the reprice it asks for
    bills August on it rather than on the current card."""
    card = fetch.return_value
    august = replace(card, publication_label="2026-08", valid_until=date(2026, 8, 31))
    gate = asyncio.Event()

    async def for_month(_session: Any, _contract: str, _region: str, month: date) -> Any:
        if month != date(2026, 8, 1):
            return None
        await gate.wait()
        return august

    stub = replace(providers.EXTRACTORS["engie"], fetch_for_month=for_month)
    with (
        patch.dict(providers.EXTRACTORS, {"engie": stub}),
        patch(_READ_METER, AsyncMock(return_value=("energy", _a_year_of_gas()))),
    ):
        entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        for _ in range(20):
            await asyncio.sleep(0)
        assert "2026-08" in entry.runtime_data.data.months_on_current_card
        gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert "2026-08" not in entry.runtime_data.data.months_on_current_card


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize(
    ("name", "placeholders"),
    [("meter_unit", {"error": "z"}), ("several_meters", {"count": "2"})],
)
async def test_an_ignored_meter_card_stays_ignored_through_a_failed_setup(
    hass: HomeAssistant, fetch: AsyncMock, name: str, placeholders: dict[str, str]
) -> None:
    """Setup's own tick fails before it has a card, having neither read nor
    named the meter: the card the user ignored is left as it is for the
    retry."""
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    entry.add_to_hass(hass)
    issues = ir.async_get(hass)
    key = f"{name}_{entry.entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        key,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=name,
        translation_placeholders={"entry": "x", "supplier": "y", **placeholders},
    )
    issues.async_ignore(DOMAIN, key, True)
    fetch.side_effect = ExtractorError("network error fetching x: timeout")
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    issue = issues.async_get_issue(DOMAIN, key)
    assert issue is not None and issue.dismissed_version is not None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_an_ignored_extractor_card_stays_ignored_through_a_restart(
    hass: HomeAssistant, fetch: AsyncMock, hass_storage: dict[str, Any]
) -> None:
    """The store keeps the count of failed fetches: the first one after a
    restart does not start it again at one, deleting the card the user
    ignored for the next to create it afresh. A good fetch still clears it."""
    card = fetch.return_value
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    store = f"{DOMAIN}.{entry.entry_id}"
    hass_storage[store] = {
        "version": 1,
        "key": store,
        "data": {
            "snapshot": snapshot_to_json(card),
            "fetched_at": "2026-09-14T08:00:00+00:00",
            "failures": 2,
        },
    }
    entry.add_to_hass(hass)
    issues = ir.async_get(hass)
    key = f"extractor_failed_{entry.entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        key,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="extractor_failed",
        translation_placeholders={"entry": "x", "supplier": "y", "error": "z"},
    )
    issues.async_ignore(DOMAIN, key, True)
    fetch.side_effect = ExtractorError("Engie: variable price block or formula not found")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    assert coordinator.failures == 3
    issue = issues.async_get_issue(DOMAIN, key)
    assert issue is not None and issue.dismissed_version is not None
    fetch.side_effect = None
    await coordinator.async_force_refresh(wait=True)
    assert coordinator.failures == 0
    assert issues.async_get_issue(DOMAIN, key) is None
    await coordinator.async_save()
    assert hass_storage[store]["data"]["failures"] == 0


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_an_unreadable_card_stays_marked_through_a_restart(
    hass: HomeAssistant, fetch: AsyncMock, hass_storage: dict[str, Any]
) -> None:
    """The first check after a restart fails on the network: the card the
    store says is unreadable stays so, rather than its count of failures
    being read as a layout change."""
    card = fetch.return_value
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    store = f"{DOMAIN}.{entry.entry_id}"
    hass_storage[store] = {
        "version": 1,
        "key": store,
        "data": {
            "snapshot": snapshot_to_json(card),
            "fetched_at": "2026-09-14T08:00:00+00:00",
            "failures": 2,
            "unreadable": True,
        },
    }
    entry.add_to_hass(hass)
    fetch.side_effect = ExtractorError("network error fetching x: timeout")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, f"extractor_unreadable_{entry.entry_id}") is not None
    assert issues.async_get_issue(DOMAIN, f"extractor_failed_{entry.entry_id}") is None


def _failing_coordinator(**values: Any) -> SimpleNamespace:
    """A coordinator as sync_issues reads it, a fetch having failed."""
    base: dict[str, Any] = {
        "entry": SimpleNamespace(title="Engie Flow", entry_id="e1", data={}),
        "extractor": SimpleNamespace(label="Engie", contract_label=lambda _c: "Engie Flow"),
        "contract": "engie_flow",
        "failures": 1,
        "unreachable": 0,
        "failing_since": date(2026, 11, 2),
        "card_held": True,
        "last_error": "Engie: variable price block or formula not found",
        "card_missing": False,
        "card_unreadable": False,
        "card_read_by_ocr": False,
        "withdrawn": False,
        "meter_reads_pending": True,
        "meter_count": None,
        "meter_error": None,
        "snapshot_stale": lambda: False,
        "bill_check": None,
    }
    return SimpleNamespace(**{**base, **values})


@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize(
    ("moment", "since", "held", "shown"),
    [
        # A run begun on the 2nd while a card prices: held back to the 6th.
        ("2026-11-03 14:00:00+01:00", date(2026, 11, 2), True, False),
        ("2026-11-05 23:30:00+01:00", date(2026, 11, 2), True, False),
        ("2026-11-06 00:30:00+01:00", date(2026, 11, 2), True, True),
        # One begun on the 1st is held all the same.
        ("2026-11-05 23:30:00+01:00", date(2026, 11, 1), True, False),
        # A run begun before the 1st keeps its card.
        ("2026-11-03 14:00:00+01:00", date(2026, 10, 30), True, True),
        # No card at all: shown at once, since nothing prices the entry.
        ("2026-11-03 14:00:00+01:00", date(2026, 11, 2), False, True),
        # A run stored by an older version, with no day: shown as before.
        ("2026-11-03 14:00:00+01:00", None, True, True),
    ],
)
async def test_a_month_start_failure_holds_its_card_while_a_card_prices(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    missing: bool,
    moment: str,
    since: date | None,
    held: bool,
    shown: bool,
) -> None:
    """From the 1st to the 5th a card that is missing or does not parse
    raises no Repairs card while the entry still prices on a card, so the
    daily live check files the failure first and a fix can be out before the
    6th. Electricity's energie.be cards of 3 November 2026 reached a user 33
    minutes after they went up."""
    await hass.config.async_set_time_zone("Europe/Brussels")
    freezer.move_to(moment)
    coordinator = _failing_coordinator(failing_since=since, card_held=held, card_missing=missing)
    issues.sync_issues(hass, coordinator)  # type: ignore[arg-type]
    name = "extractor_card_missing" if missing else "extractor_failed"
    assert (ir.async_get(hass).async_get_issue(DOMAIN, f"{name}_e1") is not None) is shown


@pytest.mark.freeze_time("2026-11-02 10:00:00+01:00")
async def test_a_run_of_failures_keeps_the_day_it_began(
    hass: HomeAssistant,
    fetch: AsyncMock,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    """The first failure of a run stores its day and a later one in the same
    run keeps it, through the setup retries' new coordinators too, which is
    what the month-start hold asks. A fetch that succeeds ends the run and
    its day."""
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    store = f"{DOMAIN}.{entry.entry_id}"
    entry.add_to_hass(hass)
    fetch.side_effect = ExtractorError("Engie: variable price block or formula not found")
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert hass_storage[store]["data"]["failing_since"] == "2026-11-02"
    freezer.move_to("2026-11-03 10:00:00+01:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass_storage[store]["data"]["failures"] == 2
    assert hass_storage[store]["data"]["failing_since"] == "2026-11-02"
    fetch.side_effect = None
    freezer.move_to("2026-11-04 10:00:00+01:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED
    await entry.runtime_data.async_save()
    assert hass_storage[store]["data"]["failures"] == 0
    assert hass_storage[store]["data"]["failing_since"] is None
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize(
    "stored",
    [None, {"failures": 5, "failures_for": ["engie", "engie_flow", REGION_FLANDERS]}],
)
async def test_setup_retries_with_no_card_count_their_failures_on(
    hass: HomeAssistant,
    fetch: AsyncMock,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
    stored: dict[str, Any] | None,
) -> None:
    """Each setup retry runs a new coordinator: with no card to keep, the
    count of failed fetches goes through the store, and the card raised at
    the first stays through the second. A count stored for another card is
    not counted on."""
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    store = f"{DOMAIN}.{entry.entry_id}"
    if stored is not None:
        hass_storage[store] = {"version": 1, "key": store, "data": stored}
    entry.add_to_hass(hass)
    fetch.side_effect = ExtractorError("Engie: variable price block or formula not found")
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    issues = ir.async_get(hass)
    key = f"extractor_failed_{entry.entry_id}"
    assert issues.async_get_issue(DOMAIN, key) is not None
    assert hass_storage[store]["data"]["failures"] == 1
    freezer.tick(timedelta(minutes=10))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert fetch.await_count == 2
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert hass_storage[store]["data"]["failures"] == 2
    assert issues.async_get_issue(DOMAIN, key) is not None
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_good_fetch_that_cannot_price_resets_the_stored_count(
    hass: HomeAssistant,
    fetch: AsyncMock,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    """A fetch fails, the next one reads the card but setup cannot price
    the household on it, and the one an hour after fails again: a single
    failure since the last good fetch."""
    err = ExtractorError("Engie: variable price block or formula not found")
    fetch.side_effect = [err, fetch.return_value, err]
    # Sibelga is not on a Walloon card: a card read does not price it.
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data={**DATA, CONF_DSO: DSO_SIBELGA})
    store = f"{DOMAIN}.{entry.entry_id}"
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    for _ in range(3):
        freezer.tick(timedelta(minutes=30))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert fetch.await_count == 3
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert hass_storage[store]["data"]["failures"] == 1
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_setup_that_read_the_meter_and_failed_names_the_meter_problem(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """The typed volume falls in a tier the card does not price, so setup's
    tick reads the meter after all; its unit cannot be read, the tick fails,
    and the card naming the meter problem is raised."""
    card = fetch.return_value
    ores = card.dsos[DSO_ORES]
    t1_only = replace(ores, tiers={TIER_T1: ores.tiers[TIER_T1]})
    fetch.return_value = replace(card, dsos={**card.dsos, DSO_ORES: t1_only})

    async def bad_unit(_hass: Any, _meter: str) -> Any:
        raise RecorderUnavailable("sensor.gas reports in a unit that is no volume")

    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.be_gas_prices.coordinator.discover_energy_gas_meter",
            AsyncMock(return_value=("sensor.gas", 1)),
        ),
        patch("custom_components.be_gas_prices.coordinator.statistic_kind", bad_unit),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"meter_unit_{entry.entry_id}")
    assert issue is not None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_reprice_with_nothing_to_do_leaves_no_flag(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """Its flag is set only once it holds the lock and has work: one left
    set would make the next hourly tick skip its card, index and calorific
    checks."""
    with patch(_READ_METER, AsyncMock(return_value=("energy", _a_year_of_gas()))):
        entry = await _setup(hass)
        coordinator = entry.runtime_data
        await coordinator.async_reprice(lambda: False)
    assert not coordinator._reprice_only


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_restart_does_not_hold_a_typed_volume_as_measured(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """A month of meter history prices the year on the typed volume, and the
    figures held for the next restart do not say it was measured."""
    month = {date(2026, 8, 15) + timedelta(days=n): 10.0 for n in range(31)}
    with patch(_READ_METER, AsyncMock(return_value=("energy", month))):
        entry = await _setup(hass)
    assert entry.runtime_data.data.current_year_cost is not None
    assert not entry.runtime_data.data.annual_kwh_measured
    gate = asyncio.Event()

    async def slow(_self: Any, _today: date) -> Any:
        await gate.wait()
        return ("energy", month)

    with patch(_READ_METER, slow):
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert entry.runtime_data.meter_reads_pending
        assert not entry.runtime_data.data.annual_kwh_measured
        gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_failed_meter_read_keeps_the_figures_held_for_a_restart(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """The recorder failing an hourly read leaves the last costs standing
    for that tick, and a restart still shows those the last good read
    gave."""
    data = {**DATA, CONF_GAS_METER: "sensor.gas"}
    kind = AsyncMock(return_value="energy")
    with (
        patch("custom_components.be_gas_prices.coordinator.statistic_kind", kind),
        patch(
            "custom_components.be_gas_prices.coordinator.daily_changes",
            AsyncMock(return_value=_a_year_of_gas()),
        ),
    ):
        entry = await _setup(hass, data)
        coordinator = entry.runtime_data
        held = coordinator._held
        assert held is not None and held["current_year_cost"] is not None
        kind.side_effect = RecorderUnavailable("recorder query for sensor.gas failed")
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        assert coordinator.data.current_year_cost == held["current_year_cost"]
        assert coordinator.data.current_month_cost == held["current_month_cost"]
        assert coordinator.meter_error
    assert coordinator._held == held


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_restart_names_the_earlier_contracts_left_unpriced(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """Held with the figures they are missing from, and shown with them
    until the meter is read again."""
    gone = {
        CONF_SUPPLIER: "dats24",
        CONF_CONTRACT: "dats24_variable",
        CONF_REGION: REGION_WALLONIA,
        CONF_DSO: DSO_ORES,
        "until": "2026-05-31",
    }
    with patch(_READ_METER, AsyncMock(return_value=("energy", _a_year_of_gas()))):
        entry = await _setup(hass, {**DATA, CONF_PREVIOUS_CONTRACTS: [gone]})
    assert entry.runtime_data.data.unpriced_periods == ("dats24",)
    gate = asyncio.Event()

    async def slow(_self: Any, _today: date) -> Any:
        await gate.wait()
        return ("energy", _a_year_of_gas())

    with patch(_READ_METER, slow):
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert entry.runtime_data.meter_reads_pending
        assert entry.runtime_data.data.unpriced_periods == ("dats24",)
        gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_held_figures_cover_only_their_month_year_and_settings(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """A month or year turned over while Home Assistant was down, or a
    setting edited since, leaves a figure unknown rather than show a period
    it does not cover."""
    with patch(_READ_METER, AsyncMock(return_value=("energy", _a_year_of_gas()))):
        entry = await _setup(hass)
    coordinator = entry.runtime_data
    digest = coordinator._settings_digest()
    same = coordinator._held_for(date(2026, 9, 20), digest)
    assert same["current_month_cost"] is not None and same["current_year_cost"] is not None
    next_month = coordinator._held_for(date(2026, 10, 1), digest)
    assert "current_month_cost" not in next_month
    assert next_month["current_year_cost"] is not None
    next_year = coordinator._held_for(date(2027, 1, 1), digest)
    assert "current_year_cost" not in next_year and "current_month_cost" not in next_year
    assert next_year["annual_kwh"] is not None
    assert coordinator._held_for(date(2026, 9, 20), "edited") == {}
    # The Energy dashboard's gas source changed, which no setting says.
    coordinator.meter = "sensor.other_gas"
    assert coordinator._held_for(date(2026, 9, 20), digest) == {}


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_atrias_failing_at_setup_is_asked_again_next_tick(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """With no value held for the station every running cost waits on
    Atrias: a failed first read is asked again on the next tick, not a day
    later, and a forced refresh asks too."""
    station = "541234"
    months = {"2026-07": "GCV202607.txt", "2026-08": "GCV202608.txt"}
    key = AsyncMock(side_effect=calorific.CalorificError("network error fetching x: timeout"))
    fetch_month = AsyncMock(return_value={calorific.Station(ean=station, name="X"): 11.2})
    data = {**DATA, CONF_CONVERSION_MODE: CONVERSION_STATION, CONF_STATION: station}
    with (
        patch.object(calorific, "build_ssl_context", lambda: None),
        patch.object(calorific, "subscription_key", key),
        patch.object(calorific, "list_months", AsyncMock(return_value=months)),
        patch.object(calorific, "fetch_month", fetch_month),
    ):
        entry = await _setup(hass, data)
        coordinator = entry.runtime_data
        assert coordinator._m3_factor("2026-08") == (None, None)
        key.side_effect = None
        key.return_value = "k"
        freezer.tick(timedelta(hours=1))
        await coordinator.async_refresh()
        assert coordinator._m3_factor("2026-08") == (pytest.approx(11.2), "2026-08")
        assert key.await_count == 2
        await coordinator.async_force_refresh(wait=True)
        assert key.await_count == 3


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_atrias_files_failing_with_nothing_held_are_asked_again_next_tick(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """The list answers but every file fails: still nothing for the station,
    so the next tick asks again rather than the next day."""
    station = "541234"
    months = {"2026-07": "GCV202607.txt", "2026-08": "GCV202608.txt"}
    fetch_month = AsyncMock(side_effect=calorific.CalorificError("network error fetching x"))
    data = {**DATA, CONF_CONVERSION_MODE: CONVERSION_STATION, CONF_STATION: station}
    with (
        patch.object(calorific, "build_ssl_context", lambda: None),
        patch.object(calorific, "subscription_key", AsyncMock(return_value="k")),
        patch.object(calorific, "list_months", AsyncMock(return_value=months)),
        patch.object(calorific, "fetch_month", fetch_month),
    ):
        entry = await _setup(hass, data)
        coordinator = entry.runtime_data
        assert coordinator._m3_factor("2026-08") == (None, None)
        fetch_month.side_effect = None
        fetch_month.return_value = {calorific.Station(ean=station, name="X"): 11.2}
        freezer.tick(timedelta(hours=1))
        await coordinator.async_refresh()
    assert coordinator._m3_factor("2026-08") == (pytest.approx(11.2), "2026-08")


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize("failing", ["list_months", "fetch_month"])
async def test_an_atrias_error_is_logged_cut(
    hass: HomeAssistant, fetch: AsyncMock, caplog: pytest.LogCaptureFixture, failing: str
) -> None:
    """The reader's error can quote the file, as long as Atrias makes it:
    the warning shows 500 characters of it."""
    data = {**DATA, CONF_CONVERSION_MODE: CONVERSION_STATION, CONF_STATION: "541234"}
    refused = calorific.CalorificError(
        "calorific value file has an unknown header " + "A" * 200_000
    )
    readers = {
        "list_months": AsyncMock(return_value={"2026-08": "GCV202608.txt"}),
        "fetch_month": AsyncMock(return_value={}),
    }
    readers[failing].side_effect = refused
    caplog.set_level(logging.WARNING)
    with (
        patch.object(calorific, "build_ssl_context", lambda: None),
        patch.object(calorific, "subscription_key", AsyncMock(return_value="k")),
        patch.object(calorific, "list_months", readers["list_months"]),
        patch.object(calorific, "fetch_month", readers["fetch_month"]),
    ):
        await _setup(hass, data)
    warnings = [
        record.getMessage()
        for record in caplog.records
        if "calorific values" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert len(warnings[0]) < 700


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_atrias_files_the_parser_refuses_are_read_once_a_day(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """A layout the parser refuses fails the same way next hour: the files
    are not all downloaded again every tick."""
    data = {**DATA, CONF_CONVERSION_MODE: CONVERSION_STATION, CONF_STATION: "541234"}
    months = {"2026-07": "GCV202607.txt", "2026-08": "GCV202608.txt"}
    fetch_month = AsyncMock(
        side_effect=calorific.CalorificError("calorific value file has no header")
    )
    with (
        patch.object(calorific, "build_ssl_context", lambda: None),
        patch.object(calorific, "subscription_key", AsyncMock(return_value="k")),
        patch.object(calorific, "list_months", AsyncMock(return_value=months)),
        patch.object(calorific, "fetch_month", fetch_month),
    ):
        entry = await _setup(hass, data)
        for _ in range(3):
            freezer.tick(timedelta(hours=1))
            await entry.runtime_data.async_refresh()
    assert fetch_month.await_count == 2


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize("first", ["2025-02", "2025-11"])
async def test_a_month_before_the_rolling_year_without_a_factor_keeps_the_costs(
    hass: HomeAssistant, fetch: AsyncMock, first: str
) -> None:
    """Atrias lists the station only since a month after the meter's first
    day read: January 2025, a month no cost of September 2026 reads, or
    November 2025, a new station, whose earlier days only the rolling year
    reads. This year's costs are priced all the same."""
    station = "541234"
    months = {f"{y}-{m:02d}": f"GCV{y}{m:02d}.txt" for y in (2025, 2026) for m in range(1, 13)}
    months = {k: v for k, v in months.items() if first <= k <= "2026-08"}

    async def fetch_month(_session: Any, _context: Any, _key: Any, path: str) -> Any:
        return {calorific.Station(ean=station, name="X"): 11.0}

    async def consumption(_hass: Any, _meter: str, _kind: str, start: date, end: date) -> Any:
        return {start + timedelta(days=n): 1.0 for n in range((end - start).days + 1)}

    data = {**DATA, CONF_CONVERSION_MODE: CONVERSION_STATION, CONF_STATION: station}
    with (
        patch.object(calorific, "build_ssl_context", lambda: None),
        patch.object(calorific, "subscription_key", AsyncMock(return_value="k")),
        patch.object(calorific, "list_months", AsyncMock(return_value=months)),
        patch.object(calorific, "fetch_month", fetch_month),
        patch(
            "custom_components.be_gas_prices.coordinator.discover_energy_gas_meter",
            AsyncMock(return_value=("sensor.gas", 1)),
        ),
        patch(
            "custom_components.be_gas_prices.coordinator.statistic_kind",
            AsyncMock(return_value="volume"),
        ),
        patch("custom_components.be_gas_prices.coordinator.daily_changes", consumption),
    ):
        await _setup(hass, data)
    cost = hass.states.get("sensor.engie_flow_current_year_cost")
    assert cost is not None and cost.state not in ("unknown", "unavailable")
    assert cost.attributes["ytd_kwh"] == pytest.approx(258 * 11.0)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_day_of_this_year_before_the_billed_window_needs_no_factor(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """Atrias lists the station only since June, and the entry counts the
    year from its contract's start on 1 July: the days from January to May
    hold gas and have no factor, but none of them is billed. Asked for a
    factor from 1 January on, every cost and volume was unknown."""
    station = "541234"
    months = {f"2026-{m:02d}": f"GCV2026{m:02d}.txt" for m in range(6, 9)}

    async def fetch_month(_session: Any, _context: Any, _key: Any, path: str) -> Any:
        return {calorific.Station(ean=station, name="X"): 11.0}

    async def consumption(_hass: Any, _meter: str, _kind: str, start: date, end: date) -> Any:
        return {start + timedelta(days=n): 1.0 for n in range((end - start).days + 1)}

    data = {
        **DATA,
        CONF_CONVERSION_MODE: CONVERSION_STATION,
        CONF_STATION: station,
        CONF_CONTRACT_START_DATE: "2026-07-01",
        CONF_YTD_FROM_CONTRACT_START: True,
    }
    with (
        patch.object(calorific, "build_ssl_context", lambda: None),
        patch.object(calorific, "subscription_key", AsyncMock(return_value="k")),
        patch.object(calorific, "list_months", AsyncMock(return_value=months)),
        patch.object(calorific, "fetch_month", fetch_month),
        patch(
            "custom_components.be_gas_prices.coordinator.discover_energy_gas_meter",
            AsyncMock(return_value=("sensor.gas", 1)),
        ),
        patch(
            "custom_components.be_gas_prices.coordinator.statistic_kind",
            AsyncMock(return_value="volume"),
        ),
        patch("custom_components.be_gas_prices.coordinator.daily_changes", consumption),
    ):
        await _setup(hass, data)
    cost = hass.states.get("sensor.engie_flow_current_year_cost")
    assert cost is not None and cost.state not in ("unknown", "unavailable")
    # 1 July to 15 September.
    assert cost.attributes["ytd_kwh"] == pytest.approx(77 * 11.0)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize(
    ("same_release", "served", "price"),
    [(True, True, 1.0), (False, True, 0.07643), (False, False, 1.0)],
)
async def test_month_cards_stored_by_another_release_are_read_again(
    hass: HomeAssistant,
    fetch: AsyncMock,
    hass_storage: dict[str, Any],
    same_release: bool,
    served: bool,
    price: float | None,
) -> None:
    """A release may read a card better than the one that stored it: the
    past months' cards another release stored are fetched afresh, and kept
    when no card of the month can be found."""
    card = fetch.return_value
    august = replace(card, publication_label="2026-08", valid_until=date(2026, 8, 31))
    misread = replace(august, energy=replace(august.energy, price=1.0))
    release = (await async_get_integration(hass, DOMAIN)).version
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    key = f"{DOMAIN}.{entry.entry_id}"
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "release": release if same_release else "0.0.1",
            "months": {
                "engie/engie_flow/wallonia/2026-08": {
                    "snapshot": snapshot_to_json(misread),
                    "source": "supplier",
                    "fetched_at": "2026-09-01T00:00:00+00:00",
                }
            },
        },
    }

    async def for_month(_session: Any, _contract: str, _region: str, month: date) -> Any:
        return august if served and month == date(2026, 8, 1) else None

    stub = replace(providers.EXTRACTORS["engie"], fetch_for_month=for_month)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    held = entry.runtime_data._month_card("2026-08")
    assert (None if held is None else held.energy.price) == (
        None if price is None else pytest.approx(price)
    )


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_custom_entry_names_no_month_billed_on_another_card(
    hass: HomeAssistant,
) -> None:
    """The typed card is every month's own: none is billed on a stand-in."""
    data = {
        **DATA,
        CONF_SUPPLIER: SUPPLIER_CUSTOM,
        CONF_CONTRACT: CUSTOM_CONTRACT,
        CONF_CUSTOM_PRICE: 7.5,
        CONF_CUSTOM_T1_FIXED: 15.0,
        CONF_CUSTOM_T1_PROP: 2.0,
        CONF_CUSTOM_T2_FIXED: 80.0,
        CONF_CUSTOM_T2_PROP: 1.0,
        CONF_CUSTOM_TRANSPORT: 0.165,
        CONF_CUSTOM_EXCISE_LOW: 1.09286,
    }
    days = {date(2026, 1, 1) + timedelta(days=n): 10.0 for n in range(258)}
    with patch(
        "custom_components.be_gas_prices.coordinator.GasCoordinator._read_meter",
        AsyncMock(return_value=("energy", days)),
    ):
        await _setup(hass, data)
    cost = hass.states.get("sensor.engie_flow_current_year_cost")
    assert cost is not None and cost.state != "unknown"
    assert cost.attributes["months_on_current_card"] == []


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_price_history_stamp_moves_with_the_settings(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """A change of DSO prices every past month otherwise, so the history is
    worth drawing again."""
    entry = await _setup(hass)
    before = entry.runtime_data.card_months_signature()
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_DSO: DSO_RESA})
    await hass.async_block_till_done()
    assert entry.runtime_data.card_months_signature() != before


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_price_history_stamp_moves_with_a_card_read_again(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """A release that reads March's card better changes March's prices, not
    which months have a card: the history is worth drawing again."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    card = fetch.return_value
    rows = coordinator._months._rows
    key = "engie/engie_flow/wallonia/2026-03"
    rows[key] = MonthCard(card, "supplier", dt_util.utcnow())
    before = coordinator.card_months_signature()
    read_again = replace(card, energy=replace(card.energy, price=card.energy.price * 2))
    rows[key] = MonthCard(read_again, "supplier", dt_util.utcnow())
    assert coordinator.card_months_signature() != before


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_price_history_stamp_moves_with_a_lagging_value(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """Eneco fills TTF103 to the quarter's end while TTFDAW-RLP-M lags a
    month or two: a value of the lagging index, or a calorific value of an
    earlier month, that lands later changes that month's price."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    coordinator._index_table = {"TTF103": {"2026-09": 30.0}, "TTFDAW-RLP-M": {"2026-07": 33.0}}
    coordinator._gcv = {"2026-08": 11.5}
    before = coordinator.card_months_signature()
    coordinator._index_table["TTFDAW-RLP-M"]["2026-08"] = 34.0
    assert coordinator.card_months_signature() != before
    before = coordinator.card_months_signature()
    coordinator._gcv["2026-07"] = 11.4
    assert coordinator.card_months_signature() != before


def _custom_network(sheet: bool) -> dict[str, Any]:
    """A custom ORES entry, its network typed or taken off the sheet."""
    return {
        **DATA,
        CONF_SUPPLIER: SUPPLIER_CUSTOM,
        CONF_CONTRACT: CUSTOM_CONTRACT,
        CONF_CUSTOM_PRICE: 7.5,
        CONF_CUSTOM_T1_FIXED: 15.0,
        CONF_CUSTOM_T1_PROP: 2.0,
        CONF_CUSTOM_T2_FIXED: 80.0,
        CONF_CUSTOM_T2_PROP: 1.0,
        CONF_CUSTOM_TRANSPORT: 0.165,
        CONF_CUSTOM_EXCISE_LOW: 1.09286,
        CONF_CUSTOM_NETWORK_FROM_SHEET: sheet,
    }


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize("sheet", [True, False])
async def test_the_price_history_stamp_moves_with_a_network_sheet_read(
    hass: HomeAssistant, sheet: bool
) -> None:
    """A custom entry taking its network off its DSO's sheet prices every
    month of the year anew once the sheet is read after the history was
    drawn, and again when the sheet changes; one typing its network does
    not, nor does a sheet it does not take."""
    from custom_components.be_gas_prices import cwape
    from custom_components.be_gas_prices.providers.base import SheetNetwork

    entry = await _setup(hass, _custom_network(sheet))
    coordinator = entry.runtime_data
    before = coordinator.card_months_signature()

    def grid(t1: float) -> cwape.GridNetwork:
        network = SheetNetwork(
            t1_fixed=30.1,
            t1_proportional=t1,
            t2_fixed=132.95,
            t2_proportional=0.0208,
            metering_per_year=0.0,
        )
        return cwape.GridNetwork(date(2026, 1, 1), date(2026, 12, 31), network)

    cwape._grids[DSO_ORES] = {"grid": grid(0.0405)}
    read = coordinator.card_months_signature()
    assert (read != before) is sheet
    cwape._grids[DSO_ORES] = {"grid": grid(0.0410)}
    assert (coordinator.card_months_signature() != read) is sheet


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize(
    ("sheet", "archive", "reads"),
    [(True, True, True), (True, False, False), (False, True, False)],
)
async def test_only_a_sheet_entry_reading_the_archive_reads_the_network_table(
    hass: HomeAssistant, sheet: bool, archive: bool, reads: bool
) -> None:
    """The table is the card archive's, and of use only to a contract taking
    its network from a sheet: an entry keeping the archive out, or typing its
    network, asks GitHub for none of it."""
    from custom_components.be_gas_prices import network_archive

    await _setup(hass, {**_custom_network(sheet), CONF_CARD_ARCHIVE: archive})
    fetch: Any = network_archive.ensure_network_archive
    assert (fetch.await_count > 0) is reads


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize("sheet", [True, False])
async def test_the_network_table_travels_through_a_sheet_entry_s_store(
    hass: HomeAssistant, sheet: bool
) -> None:
    """Kept by an entry with a contract taking its network from a sheet, so a
    restart without the network still knows it, and by no other."""
    from custom_components.be_gas_prices import network_archive

    entry = await _setup(hass, _custom_network(sheet))
    coordinator = entry.runtime_data
    figures = {
        "t1_fixed": 30.1,
        "t1_proportional": 0.0404664,
        "t2_fixed": 132.95,
        "t2_proportional": 0.0208089,
        "metering_per_year": 0.0,
    }
    network_archive.hold({"months": {"2026-09": {DSO_ORES: figures}}})
    saved: list[dict[str, Any]] = []

    async def save(payload: dict[str, Any]) -> None:
        saved.append(payload)

    with patch.object(coordinator._store, "async_save", save):
        await coordinator.async_save()
    assert ("network_archive" in saved[-1]) is sheet
    if not sheet:
        return
    network_archive._HELD.clear()
    coordinator._store.async_load = AsyncMock(return_value=saved[-1])
    await coordinator.async_load_persistent()
    held = network_archive.network_for(date(2026, 9, 1), DSO_ORES)
    assert held is not None and held.t1_fixed == 30.1


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize(
    ("dates", "day"),
    [
        ({CONF_TARIFF_CARD_DATE: "2026-03-21"}, date(2026, 3, 21)),
        ({}, date(2026, 4, 1)),
    ],
    ids=["signed", "started"],
)
async def test_a_card_reissued_within_its_month_prices_the_day_signed(
    hass: HomeAssistant, fetch: AsyncMock, dates: dict[str, str], day: date
) -> None:
    """A supplier that reissues its fixed card within a month is asked for
    the card of the day the household signed, or of the day supply started
    where it names no other, kept beside the month's, and the contract is
    priced on it."""
    asked: list[date] = []

    async def on_day(_session: Any, _contract: str, _region: str, day: date) -> Any:
        asked.append(day)
        return replace(fetch.return_value, energy=FixedRates(price=0.0754))

    async def for_month(_session: Any, _contract: str, _region: str, month: date) -> Any:
        return replace(fetch.return_value, energy=FixedRates(price=0.0511))

    stub = replace(providers.EXTRACTORS["engie"], fetch_for_month=for_month, fetch_on_day=on_day)
    data = {
        **DATA,
        CONF_CONTRACT: "engie_easy_fixed",
        CONF_CONTRACT_START_DATE: "2026-04-01",
        **dates,
    }
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        entry = await _setup(hass, data)
        await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = entry.runtime_data
    assert asked == [day]
    assert day.isoformat() in coordinator._months_needed(date(2026, 9, 15))
    assert coordinator._energy_for(fetch.return_value, VAT_RATE_REDUCED).price == pytest.approx(
        0.0754
    )


@pytest.mark.freeze_time("2026-11-24 12:00:00+01:00")
async def test_a_contract_on_the_october_2022_card_is_priced_on_it_years_on(
    hass: HomeAssistant,
) -> None:
    """Eneco bills a Flex contract signed on its October 2022 card on that
    card's formula however long it has run, at the quarter's TTFDAW-RLP:
    2025 and 2026 are priced on it, and November 2026, whose quarter is not
    out yet, at October's own mean."""
    cdn = "https://cdn.eneco.be/downloads/nl/general/tk"
    signed_name = "BC_032_012210_NL_ENECO_GAS_FLEX.pdf"
    current_name = "BC_032_012611_NL_ENECO_GAS_FLEX.pdf"

    async def pdf_text(_session: Any, url: str, **_kwargs: Any) -> str:
        if url != f"{cdn}/{signed_name}":
            raise ExtractorError(f"HTTP 404 fetching {url}")
        return fixture_text("eneco", signed_name)

    current = eneco.parse_snapshot(
        "eneco_aardgas_flex",
        REGION_WALLONIA,
        fixture_text("eneco", current_name),
        f"{cdn}/{current_name}",
    )
    stub = replace(
        eneco.EXTRACTOR,
        fetch=AsyncMock(return_value=current),
        fetch_index=AsyncMock(return_value=await _fetched_index()),
    )
    data = {
        **DATA,
        CONF_SUPPLIER: "eneco",
        CONF_CONTRACT: "eneco_aardgas_flex",
        CONF_TARIFF_CARD_DATE: "2022-10-01",
    }
    with (
        patch.dict(providers.EXTRACTORS, {"eneco": stub}),
        patch.object(eneco, "fetch_pdf_text", pdf_text),
    ):
        entry = await _setup(hass, data)
        await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = entry.runtime_data
    signed = coordinator._signing_card()
    assert signed is not None
    assert signed.publication_label == "2022-10"
    # "(0,1 X TTFDAW-RLP + 1,07) X 1,06" at Q3 2025, Q2 2026 and October 2026.
    for month, value in (("2025-08", 32.37), ("2026-05", 45.95), ("2026-11", 88.29)):
        priced = coordinator.month_price(month)
        assert priced is not None
        assert priced[0].energy == pytest.approx((0.1 * value + 1.07) * 1.06 / 100)


@pytest.mark.parametrize(
    ("zone", "now", "due"),
    [
        # 16:05 on the 10th in Belgium is five past midnight on the 11th in
        # Tokyo, and EnergyVision uploaded its card again at 16:26 that day.
        ("Asia/Tokyo", "2026-11-10 16:05:00+01:00", False),
        ("Asia/Tokyo", "2026-11-11 00:05:00+01:00", True),
        # Five past midnight on the 11th in Belgium is 15:05 on the 10th in
        # Los Angeles.
        ("America/Los_Angeles", "2026-11-10 23:55:00+01:00", False),
        ("America/Los_Angeles", "2026-11-11 00:05:00+01:00", True),
    ],
)
async def test_the_day_signed_is_asked_for_once_it_is_over_in_belgium(
    hass: HomeAssistant,
    fetch: AsyncMock,
    freezer: FrozenDateTimeFactory,
    zone: str,
    now: str,
    due: bool,
) -> None:
    """Cards are Belgian, and the card found for a day is kept for good:
    the day is asked for once it is over in Belgium, whatever date Home
    Assistant's zone has by then."""
    asked: list[date] = []

    async def on_day(_session: Any, _contract: str, _region: str, day: date) -> Any:
        asked.append(day)
        return fetch.return_value

    stub = replace(providers.EXTRACTORS["engie"], fetch_on_day=on_day)
    data = {
        **DATA,
        CONF_CONTRACT: "engie_easy_fixed",
        CONF_CONTRACT_START_DATE: "2026-11-10",
        CONF_TARIFF_CARD_DATE: "2026-11-10",
    }
    await hass.config.async_set_time_zone(zone)
    freezer.move_to(now)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        entry = await _setup(hass, data)
        await hass.async_block_till_done(wait_background_tasks=True)
    needed = entry.runtime_data._months_needed(dt_util.now().date())
    assert ("2026-11-10" in needed) is due
    assert asked == ([date(2026, 11, 10)] if due else [])


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_price_history_stamp_moves_with_the_tier(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """A measured year that crosses 5 000 kWh prices every hour on T2, so
    the hours drawn on T1 are drawn again, with no setting changed."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    household = coordinator.household
    assert household is not None
    coordinator.household = replace(household, annual_kwh=4_990.0)
    before = coordinator.card_months_signature()
    coordinator.household = replace(household, annual_kwh=4_995.0)
    assert coordinator.card_months_signature() == before
    coordinator.household = replace(household, annual_kwh=5_010.0)
    assert coordinator.card_months_signature() != before


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_cost_history_stamp_moves_with_an_earlier_contract(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """A contract left on 9 September is billed on its own supplier's cards
    and index values, which the entry's own stamp does not hold: August's
    value landing for it, or one of its months' cards, draws the cost
    history again. An entry with no earlier contract has nothing to add."""
    assert (await _setup(hass)).runtime_data.earlier_contracts_signature() == ""
    earlier = {
        CONF_SUPPLIER: "engie",
        CONF_CONTRACT: "engie_easy_fixed",
        CONF_REGION: REGION_WALLONIA,
        CONF_DSO: DSO_ORES,
        "until": "2026-09-09",
    }
    switched = MockConfigEntry(
        domain=DOMAIN, title="Engie Flow", data={**DATA, CONF_PREVIOUS_CONTRACTS: [earlier]}
    )
    switched.add_to_hass(hass)
    assert await hass.config_entries.async_setup(switched.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = switched.runtime_data
    before = coordinator.earlier_contracts_signature()
    assert before
    own = coordinator.card_months_signature()
    today = dt_util.now().date()
    coordinator._periods._tables["engie"] = (today, {"ZTP101": {"2026-08": 61.9}})
    landed = coordinator.earlier_contracts_signature()
    assert landed != before
    key = f"engie/engie_easy_fixed/{REGION_WALLONIA}/2026-08"
    coordinator._months._rows[key] = MonthCard(fetch.return_value, "supplier", dt_util.utcnow())
    assert coordinator.earlier_contracts_signature() != landed
    assert coordinator.card_months_signature() == own


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_price_history_stamp_moves_with_the_law(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """A release that learns the excise of more months prices them anew,
    though no card changed."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    before = coordinator.card_months_signature()
    with patch("custom_components.be_gas_prices.coordinator_store.LAW_FIGURES", ((2024, 1),)):
        assert coordinator.card_months_signature() != before


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_excise_law_is_read_by_the_tick_and_kept_in_the_store(
    hass: HomeAssistant, fetch: AsyncMock, hass_storage: dict[str, Any]
) -> None:
    """The tick reads the law before it prices a month, the store keeps it for
    a restart without the network, and a law read anew draws the price
    history again."""
    stored = excise_law.held_table()
    contribution = excise_law.contribution_held_table()
    assert contribution
    excise_law._HELD.clear()
    excise_law._CONTRIBUTION_HELD.clear()
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    store = f"{DOMAIN}.{entry.entry_id}"
    hass_storage[store] = {
        "version": 1,
        "key": store,
        "data": {
            "snapshot": snapshot_to_json(fetch.return_value),
            "fetched_at": "2026-09-14T08:00:00+00:00",
            "excise_law": stored,
            "excise_law_contribution": contribution,
        },
    }
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert excise_law.held_table() == stored
    assert excise_law.contribution_held_table() == contribution
    ensure: Any = excise_law.ensure_excise_law
    ensure.assert_awaited()
    coordinator = entry.runtime_data
    await coordinator.async_save()
    assert hass_storage[store]["data"]["excise_law"] == stored
    assert hass_storage[store]["data"]["excise_law_contribution"] == contribution
    before = coordinator.card_months_signature()
    excise_law.hold(((date(2027, 4, 1), 0.012, 0.013),))
    assert coordinator.card_months_signature() != before
    before = coordinator.card_months_signature()
    excise_law.hold_contribution(((date(2027, 4, 1), 0.0005),))
    assert coordinator.card_months_signature() != before


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_excise_tariff_is_read_by_the_tick_and_kept_in_the_store(
    hass: HomeAssistant, fetch: AsyncMock, hass_storage: dict[str, Any]
) -> None:
    """FPS Finance's quarters are read before a month is priced, kept for a
    restart without the network, and a quarter newly listed draws the price
    history again."""
    stored = tarbel.held_table()
    contribution = tarbel.contribution_held_table()
    assert contribution
    tarbel._HELD.clear()
    tarbel._CONTRIBUTION_HELD.clear()
    vat = {"residential": {"2026-09": {"rate": 0.06}}}
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    store = f"{DOMAIN}.{entry.entry_id}"
    hass_storage[store] = {
        "version": 1,
        "key": store,
        "data": {
            "snapshot": snapshot_to_json(fetch.return_value),
            "fetched_at": "2026-09-14T08:00:00+00:00",
            "tarbel": stored,
            "tarbel_contribution": contribution,
            "vat_rates": vat,
        },
    }
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert tarbel.held_table() == stored
    assert tarbel.contribution_held_table() == contribution
    assert vat_rates.held_table() == vat
    ensure: Any = tarbel.ensure_tariff
    ensure.assert_awaited()
    coordinator = entry.runtime_data
    await coordinator.async_save()
    assert hass_storage[store]["data"]["tarbel"] == stored
    assert hass_storage[store]["data"]["tarbel_contribution"] == contribution
    assert hass_storage[store]["data"]["vat_rates"] == vat
    before = coordinator.card_months_signature()
    tarbel.hold(((date(2027, 1, 1), date(2027, 3, 31), 0.01139, 0.01139),))
    assert coordinator.card_months_signature() != before
    before = coordinator.card_months_signature()
    tarbel.hold_contribution(((date(2027, 1, 1), date(2027, 3, 31), 0.0005),))
    assert coordinator.card_months_signature() != before
    before = coordinator.card_months_signature()
    vat_rates.hold({"residential": {"2027-01": {"rate": 0.21}}})
    assert coordinator.card_months_signature() != before
    before = coordinator.card_months_signature()
    law_archive.hold({"residential": {"2024-12": {"protected": 0.0031}}})
    assert coordinator.card_months_signature() != before


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize("use_archive", [True, False])
async def test_only_an_entry_reading_the_archive_reads_its_tables(
    hass: HomeAssistant, fetch: AsyncMock, hass_storage: dict[str, Any], use_archive: bool
) -> None:
    """The VAT and law tables are the card archive's: an entry that keeps
    the archive out asks GitHub for nothing and bills on the tables it last
    read."""
    vat = {"residential": {"2026-09": {"rate": 0.21}}}
    law = {"residential": {"2024-12": {"protected": 0.0031}}}
    entry = MockConfigEntry(
        domain=DOMAIN, title="Engie Flow", data={**DATA, CONF_CARD_ARCHIVE: use_archive}
    )
    store = f"{DOMAIN}.{entry.entry_id}"
    hass_storage[store] = {
        "version": 1,
        "key": store,
        "data": {
            "snapshot": snapshot_to_json(fetch.return_value),
            "fetched_at": "2026-09-14T08:00:00+00:00",
            "vat_rates": vat,
            "law_archive": law,
        },
    }
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    for table in (vat_rates.ensure_vat_rates, law_archive.ensure_law_archive):
        reads: Any = table
        assert (reads.await_count > 0) is use_archive
    assert vat_rates.residential_vat(date(2026, 9, 15)) == 0.21
    assert law_archive.held_table() == law
    await entry.runtime_data.async_save()
    assert hass_storage[store]["data"]["law_archive"] == law


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize(("region", "asked"), [("flanders", [2026]), ("wallonia", [])])
async def test_a_flemish_tick_reads_fluvius_s_sheet_of_this_year(
    hass: HomeAssistant,
    fetch: AsyncMock,
    hass_storage: dict[str, Any],
    region: str,
    asked: list[int],
) -> None:
    """No month before this year is billed, so last year's sheet is not
    asked for. Only a Flemish entry asks, and the store keeps what is held
    for a restart without the network."""
    entry = await _setup(hass, {**DATA, CONF_REGION: region})
    ensure: Any = fluvius.ensure_tariff_sheet
    assert [call.args[1] for call in ensure.await_args_list] == asked
    await entry.runtime_data.async_save()
    assert hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]["fluvius"] == {
        "2025": 17.51,
        "2026": 17.85,
    }
    fluvius._cache.clear()
    await entry.runtime_data.async_load_persistent()
    assert fluvius.data_management_fee(2026) == 17.85


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize(("until", "asked"), [("2026-05-31", [2026]), ("2025-12-31", [])])
async def test_an_earlier_flemish_contract_reads_fluvius_s_sheet(
    hass: HomeAssistant, fetch: AsyncMock, until: str, asked: list[int]
) -> None:
    """A household that switched and then moved to Wallonia bills its
    Flemish months of this year on the year's Fluvius fee where their card
    prints none; one that left Flanders before the year began asks nothing."""
    earlier = {
        CONF_SUPPLIER: "engie",
        CONF_CONTRACT: "engie_flow",
        CONF_REGION: REGION_FLANDERS,
        CONF_DSO: DSO_FLUVIUS_IMEWO,
        "until": until,
    }
    await _setup(hass, {**DATA, CONF_PREVIOUS_CONTRACTS: [earlier]})
    ensure: Any = fluvius.ensure_tariff_sheet
    assert [call.args[1] for call in ensure.await_args_list] == asked


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_price_history_falls_back_like_the_running_costs(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """August's own card lists no ORES row: the running costs bill August on
    today's card, and the price history draws it the same way rather than
    leaving the month out."""
    card = fetch.return_value
    august = replace(
        card,
        dsos={k: v for k, v in card.dsos.items() if k != DSO_ORES},
        publication_label="2026-08",
        valid_until=date(2026, 8, 31),
    )

    async def for_month(_session: Any, _contract: str, _region: str, month: date) -> Any:
        return august if month == date(2026, 8, 1) else None

    stub = replace(providers.EXTRACTORS["engie"], fetch_for_month=for_month)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        entry = await _setup(hass)
    coordinator = entry.runtime_data
    assert coordinator._month_card("2026-08") is august
    priced, today = coordinator.month_price("2026-08"), coordinator.month_price("2026-09")
    assert priced is not None and today is not None
    assert priced[0] == today[0]
    assert coordinator.month_price("2026-08", own_card=True) is None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_an_optional_sensor_goes_with_its_option(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    with patch("custom_components.be_gas_prices.coordinator.rank", AsyncMock(return_value=([], 0))):
        entry = await _setup(
            hass, {**DATA, CONF_CONTRACT_END_DATE: "2027-05-31", CONF_DAILY_COMPARE: True}
        )
        registry = er.async_get(hass)
        ids = ("sensor.engie_flow_contract_end_date", "sensor.engie_flow_potential_saving")
        assert all(registry.async_get(entity_id) is not None for entity_id in ids)
        # A standing comparison: money, with no statistics kept of it.
        saving = hass.states.get("sensor.engie_flow_potential_saving")
        assert saving is not None
        assert saving.attributes["device_class"] == "monetary"
        assert "state_class" not in saving.attributes
        data = {k: v for k, v in entry.data.items() if k != CONF_CONTRACT_END_DATE}
        hass.config_entries.async_update_entry(entry, data={**data, CONF_DAILY_COMPARE: False})
        await hass.async_block_till_done()
    assert all(registry.async_get(entity_id) is None for entity_id in ids)
    assert all(hass.states.get(entity_id) is None for entity_id in ids)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_stored_card_of_another_region_is_not_restored(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """The household moves from Wallonia to Flanders while the supplier is
    down: the Walloon card in the store cannot price a Fluvius DSO, so the
    card archive is asked instead."""
    walloon = fetch.return_value
    flemish = replace(walloon, dsos={DSO_FLUVIUS_IMEWO: walloon.dsos[DSO_ORES]})
    archived = AsyncMock(return_value=ArchivedRow(flemish, False))
    with patch("custom_components.be_gas_prices.coordinator_card.fetch_archived_row", archived):
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
        await entry.runtime_data.async_save()
        archived.reset_mock()
        fetch.side_effect = ExtractorError("network error fetching engie: timeout")
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_REGION: REGION_FLANDERS, CONF_DSO: DSO_FLUVIUS_IMEWO}
        )
        await hass.async_block_till_done()
    assert archived.await_count >= 1
    assert entry.runtime_data.data.card_source == "archive"


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize(("stored_for", "restored"), [("engie", True), ("energiebe", False)])
async def test_a_stored_index_table_is_its_own_supplier_s_only(
    hass: HomeAssistant,
    fetch: AsyncMock,
    hass_storage: dict[str, Any],
    stored_for: str,
    restored: bool,
) -> None:
    """With the index fetch down, a table restored from the store prices the
    entry only when its own supplier published it."""
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    key = f"{DOMAIN}.{entry.entry_id}"
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {"index": {"ZTPDAM": {"2026-09": 99.0}}, "index_supplier": stored_for},
    }
    down = replace(
        providers.EXTRACTORS["engie"],
        fetch_index=AsyncMock(side_effect=ExtractorError("HTTP 500 fetching x")),
    )
    with patch.dict(providers.EXTRACTORS, {"engie": down}):
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    index = entry.runtime_data.data.index
    assert (index is not None and index.value == 99.0) is restored


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_stored_index_value_that_is_no_number_is_left_out(
    hass: HomeAssistant, fetch: AsyncMock, hass_storage: dict[str, Any]
) -> None:
    """The store writes a NaN or an infinity as null. An entry holding one
    still sets up, on the values that are numbers."""
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    key = f"{DOMAIN}.{entry.entry_id}"
    stored = {"2026-06": None, "2026-07": "x", "2026-08": True, "2026-09": 99.0}
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {"index": {"ZTPDAM": stored}, "index_supplier": "engie"},
    }
    down = replace(
        providers.EXTRACTORS["engie"],
        fetch_index=AsyncMock(side_effect=ExtractorError("HTTP 500 fetching x")),
    )
    with patch.dict(providers.EXTRACTORS, {"engie": down}):
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.runtime_data._index_table == {"ZTPDAM": {"2026-09": 99.0}}


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_closed_month_the_index_source_drops_keeps_its_value(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """A source that stops giving July, as Trevion does once July's card
    leaves its listing, does not take July's value with it."""
    index = AsyncMock(side_effect=[TABLE, {"ZTPDAM": {"2026-08": 61.6}}])
    stub = replace(providers.EXTRACTORS["engie"], fetch_index=index)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        entry = await _setup(hass)
        coordinator = entry.runtime_data
        freezer.tick(timedelta(hours=13))
        await coordinator.async_refresh()
    assert index.await_count == 2
    assert coordinator._index_table == {"ZTPDAM": {"2026-07": 53.116, "2026-08": 61.6}}


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_an_index_reader_s_error_is_logged_cut(
    hass: HomeAssistant, fetch: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    """A reader that refuses a line quotes it whole, 200 kB of it here: the
    warning shows 500 characters of it, where it logged the lot twice a
    day."""
    refused = ExtractorError("Engie: unexpected index line " + "Q" * 200_000)
    stub = replace(providers.EXTRACTORS["engie"], fetch_index=AsyncMock(side_effect=refused))
    caplog.set_level(logging.WARNING)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        await _setup(hass)
    warnings = [
        record.getMessage()
        for record in caplog.records
        if "index values not refreshed" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert len(warnings[0]) < 700


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_failed_index_fetch_with_no_table_held_is_asked_again_next_tick(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """A new entry whose first index read fails prices every indexed month
    at the card's printed figure: it asks again on the next tick, not twelve
    hours later."""
    index = AsyncMock(side_effect=[ExtractorError("network error fetching x: timeout"), TABLE])
    stub = replace(providers.EXTRACTORS["engie"], fetch_index=index)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        entry = await _setup(hass)
        coordinator = entry.runtime_data
        assert coordinator.data.index is None
        freezer.tick(timedelta(hours=1))
        await coordinator.async_refresh()
        assert coordinator.data.index is not None
        freezer.tick(timedelta(hours=1))
        await coordinator.async_refresh()
    assert index.await_count == 2


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_an_index_page_the_parser_refuses_is_not_read_every_hour(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """A changed layout fails the same way each time: with no table held it
    still waits the usual twelve hours, rather than reading every document
    of the source each hour."""
    index = AsyncMock(side_effect=ExtractorError("Engie: index table not found"))
    stub = replace(providers.EXTRACTORS["engie"], fetch_index=index)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        entry = await _setup(hass)
        for _ in range(3):
            freezer.tick(timedelta(hours=1))
            await entry.runtime_data.async_refresh()
    assert index.await_count == 1


async def test_a_custom_entry_s_saving_is_against_its_typed_card(hass: HomeAssistant) -> None:
    """The custom supplier is not among the suppliers ranked: its own card
    is handed to the ranking and quoted beside them, so the saving is known."""
    cheaper = Quote("engie", "engie_flow", "Engie Flow", 100.0, 0.08, 190.0, True, False)

    async def ranked(
        session: Any, region: str, household: Any, month: str, **kwargs: Any
    ) -> tuple[list[Quote], int]:
        held = kwargs["own"]
        assert held is not None and held.contract == CUSTOM_CONTRACT
        own = await quote_contract(
            session,
            held.extractor,
            held.contract,
            region,
            household,
            month,
            IndexCache(),
            use_archive=False,
            card=held.card,
        )
        return [cheaper, own], 0

    data = {
        **DATA,
        CONF_SUPPLIER: SUPPLIER_CUSTOM,
        CONF_CONTRACT: CUSTOM_CONTRACT,
        CONF_DAILY_COMPARE: True,
        CONF_CUSTOM_PRICE: 7.5,
        CONF_CUSTOM_T1_FIXED: 15.0,
        CONF_CUSTOM_T1_PROP: 2.0,
        CONF_CUSTOM_T2_FIXED: 80.0,
        CONF_CUSTOM_T2_PROP: 1.0,
        CONF_CUSTOM_TRANSPORT: 0.165,
        CONF_CUSTOM_EXCISE_LOW: 1.09286,
    }
    with (
        patch("custom_components.be_gas_prices.coordinator.rank", ranked),
        patch("custom_components.be_gas_prices.coordinator.ranking_minute", return_value=0),
    ):
        entry = await _setup(hass, data)
    ranking = entry.runtime_data.daily_ranking
    assert ranking is not None and ranking.own_cost is not None
    assert ranking.saving == pytest.approx(ranking.own_cost - 100.0)


@pytest.mark.freeze_time("2026-01-01 10:30:00+01:00")
async def test_a_custom_entry_prices_last_year_on_its_typed_card(hass: HomeAssistant) -> None:
    """A backfill reaching before the window prices a custom entry's months
    on its typed card, the only card it has, and fetches nothing for them."""
    data = {
        **DATA,
        CONF_SUPPLIER: SUPPLIER_CUSTOM,
        CONF_CONTRACT: CUSTOM_CONTRACT,
        CONF_CUSTOM_PRICE: 7.5,
        CONF_CUSTOM_T1_FIXED: 15.0,
        CONF_CUSTOM_T1_PROP: 2.0,
        CONF_CUSTOM_T2_FIXED: 80.0,
        CONF_CUSTOM_T2_PROP: 1.0,
        CONF_CUSTOM_TRANSPORT: 0.165,
        CONF_CUSTOM_EXCISE_LOW: 1.09286,
    }
    entry = await _setup(hass, data)
    coordinator = entry.runtime_data
    archived = AsyncMock(return_value=None)
    with patch("custom_components.be_gas_prices.month_cards.fetch_archived_card", archived):
        await coordinator.async_fill_month_cards(["2025-12"])
    archived.assert_not_called()
    # Nor does the typed card stand in for this month's.
    assert coordinator._running_card() is coordinator._snapshot is not None
    december = coordinator.month_price("2025-12", own_card=True)
    assert december is not None
    assert december[0].energy == pytest.approx(0.075)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_custom_entry_ignores_signing_figures_left_from_an_earlier_flow(
    hass: HomeAssistant,
) -> None:
    """The flow once asked a custom entry with a start date for its signing
    price too, and that price was laid over the typed card."""
    data = {
        **DATA,
        CONF_SUPPLIER: SUPPLIER_CUSTOM,
        CONF_CONTRACT: CUSTOM_CONTRACT,
        CONF_CONTRACT_START_DATE: "2026-03-01",
        CONF_MANUAL_PRICE: 8.0,
        CONF_CUSTOM_PRICE: 7.5,
        CONF_CUSTOM_T1_FIXED: 15.0,
        CONF_CUSTOM_T1_PROP: 2.0,
        CONF_CUSTOM_T2_FIXED: 80.0,
        CONF_CUSTOM_T2_PROP: 1.0,
        CONF_CUSTOM_TRANSPORT: 0.165,
        CONF_CUSTOM_EXCISE_LOW: 1.09286,
    }
    await _setup(hass, data)
    energy = hass.states.get("sensor.engie_flow_current_price")
    assert energy is not None
    assert energy.attributes["card_source"] == "live"
    component = hass.states.get("sensor.engie_flow_energy_component")
    assert component is not None and float(component.state) == pytest.approx(0.075)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize(
    "error",
    [
        WriteError("No space left"),
        SerializationError("Bad data"),
        PermissionError(13, "Permission denied", ".storage"),
    ],
)
async def test_a_store_that_cannot_be_written_keeps_the_prices(
    hass: HomeAssistant, fetch: AsyncMock, caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    """Home Assistant raises the first two since 2027.1, and the last for a
    storage folder it cannot make: the entry did not set up, and an update
    made the prices unavailable. Every update writes again."""
    with patch.object(Store, "async_save", AsyncMock(side_effect=error)) as save:
        entry = await _setup(hass)
        assert entry.state is ConfigEntryState.LOADED
        caplog.clear()
        save.reset_mock()
        await entry.runtime_data.async_force_refresh(wait=True)
        save.assert_awaited()
    assert entry.runtime_data.last_update_success
    price = hass.states.get("sensor.engie_flow_current_price")
    assert price is not None and float(price.state) > 0
    assert f"goes back to those saved last: {error}" in caplog.text


async def _start_fix(flows: Any, issue_id: str) -> Any:
    """Open a repair's fix flow, as its Fix button does. The oldest Home
    Assistant supported reads the repair's id from ``data``, newer ones from
    ``context``, and 2026.12 warns when it is missing there."""
    return await flows.async_init(
        DOMAIN, context={"issue_id": issue_id}, data={"issue_id": issue_id}
    )


@pytest.mark.freeze_time("2026-09-02 10:00:00+02:00")
async def test_the_stale_card_repair_stays_until_a_fetch_works(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    card = fetch.return_value
    entry = await _setup(hass)
    fetch.side_effect = ExtractorError("HTTP 500 fetching x")
    for _ in range(8 * 24):
        freezer.tick(timedelta(hours=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    issue_id = f"snapshot_stale_{entry.entry_id}"
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, issue_id) is not None
    assert await async_setup_component(hass, "repairs", {})
    flows = repairs_flow_manager(hass)
    assert flows is not None
    # The fetch still fails: the flow aborts and the card stays.
    result = await _start_fix(flows, issue_id)
    result = await flows.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "still_stale"
    assert issues.async_get_issue(DOMAIN, issue_id) is not None
    # It works again: the flow ends and the card goes.
    fetch.side_effect = None
    fetch.return_value = card
    result = await _start_fix(flows, issue_id)
    result = await flows.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert issues.async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.freeze_time("2026-10-09 10:00:00+02:00")
async def test_the_stale_card_repair_says_when_the_supplier_is_late(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """On 9 October the card Engie serves is still September's: the fetch
    the flow makes works, and the card stays stale by its month. The flow
    said it could not be refreshed, with a dash for the error."""
    entry = await _setup(hass)
    issue_id = f"snapshot_stale_{entry.entry_id}"
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, issue_id) is not None
    assert await async_setup_component(hass, "repairs", {})
    flows = repairs_flow_manager(hass)
    assert flows is not None
    fetched = fetch.await_count
    result = await _start_fix(flows, issue_id)
    result = await flows.async_configure(result["flow_id"], {})
    assert fetch.await_count == fetched + 1
    assert entry.runtime_data.last_error == ""
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "supplier_late"
    assert result["description_placeholders"] == {"supplier": "Engie"}
    # Aborted, so the repair stays until a newer card is published.
    assert issues.async_get_issue(DOMAIN, issue_id) is not None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize("message", [BODY, STATUS])
async def test_the_failed_card_quotes_the_error_escaped(
    hass: HomeAssistant, fetch: AsyncMock, message: str
) -> None:
    entry = await _setup(hass)
    fetch.side_effect = ExtractorError(message)
    for _ in range(2):
        await entry.runtime_data.async_force_refresh(wait=True)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"extractor_failed_{entry.entry_id}")
    assert issue is not None
    assert issue.translation_placeholders is not None
    assert issue.translation_placeholders["error"] == escape_markdown(message)
    # The attribute is plain text and keeps the message as it came.
    state = hass.states.get("sensor.engie_flow_current_price")
    assert state is not None
    assert state.attributes["last_error"] == message


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_stale_card_and_its_fix_flow_quote_the_error_escaped(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """The fix flow's form takes the card's own placeholders, and the reason
    it aborts with names the error of the fetch it just made."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    coordinator._fetched_at = dt_util.utcnow() - timedelta(days=10)
    coordinator.last_error = BODY
    issues.sync_issues(hass, coordinator)
    issue_id = f"snapshot_stale_{entry.entry_id}"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_placeholders is not None
    assert issue.translation_placeholders["error"] == escape_markdown(BODY)
    assert await async_setup_component(hass, "repairs", {})
    flows = repairs_flow_manager(hass)
    assert flows is not None
    fetch.side_effect = ExtractorError(STATUS)
    result = await _start_fix(flows, issue_id)
    result = await flows.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "still_stale"
    assert result["description_placeholders"] == {"error": escape_markdown(STATUS)}


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_meter_card_quotes_its_error_escaped(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """The meter's unit comes from whichever integration made the sensor."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    error = (
        "sensor.gas records statistics in '[m³](https://evil.example/u)', which Home "
        "Assistant can convert neither to a volume nor to an energy"
    )
    coordinator.meter_error = error
    coordinator.meter_reads_pending = False
    coordinator.meter_count = 1
    issues.sync_issues(hass, coordinator)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"meter_unit_{entry.entry_id}")
    assert issue is not None
    assert issue.translation_placeholders is not None
    assert issue.translation_placeholders["error"] == escape_markdown(error)


async def test_setup_retries_when_there_is_no_card_at_all(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    fetch.side_effect = ExtractorError("network error fetching x: timeout")
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state.name == "SETUP_RETRY"


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_card_published_as_images_prices_on_the_archive_reading(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """No reader here reads the card; the card archive's OCR reading of the
    running month prices the entry, and the Repairs card says so."""
    card = fetch.return_value
    fetch.side_effect = CardNotReadableError("card has no text layer")
    row = AsyncMock(return_value=ArchivedRow(card, True))
    with patch("custom_components.be_gas_prices.month_cards.fetch_archived_row", row):
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
    # The running month's row; the past months' cards are asked for too.
    asked = [call.args[1:] for call in row.await_args_list]
    assert ("engie", "engie_flow", REGION_WALLONIA, "2026-09") in asked
    price = hass.states.get("sensor.engie_flow_current_price")
    assert price is not None and price.state != "unavailable"
    assert price.attributes["card_source"] == "ocr"
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, f"card_read_by_ocr_{entry.entry_id}") is not None
    assert issues.async_get_issue(DOMAIN, f"extractor_unreadable_{entry.entry_id}") is None


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_archive_reading_of_a_card_is_kept_like_a_card_read_here(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """The card archive's reading of the month's card, OCR or not, is due
    when it ages, not on every tick."""
    card = fetch.return_value
    fetch.side_effect = CardNotReadableError("card has no text layer")
    row = AsyncMock(return_value=ArchivedRow(card, False))
    with patch("custom_components.be_gas_prices.month_cards.fetch_archived_row", row):
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
        assert entry.runtime_data.data.card_source == "archive"
        for _ in range(3):
            freezer.tick(timedelta(hours=1))
            async_fire_time_changed(hass)
            await hass.async_block_till_done()
    assert fetch.await_count == 1


def _next_month(card: SupplierSnapshot) -> SupplierSnapshot:
    """October's card at a price of its own, put up while September runs."""
    return replace(
        card,
        publication_label="2026-10",
        valid_until=date(2026, 10, 31),
        energy=replace(card.energy, yearly_fixed_fee=999.0),
    )


@pytest.mark.freeze_time("2026-09-29 10:00:00+02:00")
async def test_a_card_put_up_early_waits_for_its_month(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """A supplier with no archive of its own (Dots), on an entry that keeps
    the card archive out: the running month's card in hand prices it until
    midnight, and the early one takes over then."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    fetch.return_value = _next_month(fetch.return_value)
    freezer.move_to("2026-09-30 11:00:00+02:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert fetch.await_count == 2
    assert coordinator.data.snapshot.publication_label == "2026-09"
    assert coordinator.last_error == ""
    freezer.move_to("2026-10-01 00:10:00+02:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert coordinator.data.snapshot.publication_label == "2026-10"


@pytest.mark.freeze_time("2026-09-29 10:00:00+02:00")
async def test_an_early_card_taken_back_leaves_the_running_month_s(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """Set up on the next month's card, no archive holding the running one's:
    the site showing that again, it prices the month it is for."""
    september = fetch.return_value
    fetch.return_value = _next_month(september)
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    assert coordinator.data.snapshot.publication_label == "2026-10"
    fetch.return_value = september
    await _tick_at(hass, freezer, "2026-09-30 11:00:00")
    assert coordinator.data.snapshot == september


@pytest.mark.freeze_time("2026-09-30 11:00:00+02:00")
async def test_an_early_card_gives_way_to_the_card_archive_s_row(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """Set up while the next month's card is already online, with no card in
    hand: the running month's row prices it."""
    september = fetch.return_value
    fetch.return_value = _next_month(september)
    row = AsyncMock(return_value=ArchivedRow(september, False))
    with patch("custom_components.be_gas_prices.month_cards.fetch_archived_row", row):
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
    assert row.await_args_list[0].args[1:] == ("engie", "engie_flow", REGION_WALLONIA, "2026-09")
    assert entry.runtime_data.data.snapshot.publication_label == "2026-09"
    assert entry.runtime_data.data.card_source == "archive"


@pytest.mark.parametrize("held", [None, "2026-08"])
@pytest.mark.freeze_time("2026-09-30 11:00:00+02:00")
async def test_an_early_card_is_taken_when_no_archive_has_the_month(
    fetch: AsyncMock, held: str | None
) -> None:
    """The archive holding no row, or another month's, leaves the card online."""
    september = fetch.return_value
    early = _next_month(september)
    fetch.return_value = early
    row = None
    if held is not None:
        august = replace(september, publication_label=held, valid_until=date(2026, 8, 31))
        row = ArchivedRow(august, False)
    with patch(
        "custom_components.be_gas_prices.month_cards.fetch_archived_row",
        AsyncMock(return_value=row),
    ):
        card, source = await month_cards.current_card(
            AsyncMock(),
            providers.EXTRACTORS["engie"],
            "engie_flow",
            REGION_WALLONIA,
            "2026-09",
            use_archive=True,
        )
    assert (card, source) == (early, "live")


@pytest.mark.freeze_time("2026-09-30 11:00:00+02:00")
@pytest.mark.parametrize("says", ["HTTP 503 fetching x", "no card archive row at x"])
async def test_a_card_archive_down_fails_an_early_card_s_fetch(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory, says: str
) -> None:
    """September's row is asked for again on the next tick, rather than the
    day being priced on October's card, and nothing says a layout changed."""
    entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
    coordinator = entry.runtime_data
    fetch.return_value = _next_month(fetch.return_value)
    down = AsyncMock(side_effect=ArchiveUnavailable(says))
    with patch("custom_components.be_gas_prices.month_cards.fetch_archived_row", down):
        await coordinator.async_force_refresh(wait=True)
    assert coordinator.data.snapshot.publication_label == "2026-09"
    assert says in coordinator.last_error
    assert coordinator._failures == 0


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_stand_in_from_the_archive_is_asked_for_again_at_once(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    card = fetch.return_value
    fetch.side_effect = ExtractorError("Engie: variable price block or formula not found")
    with patch(
        "custom_components.be_gas_prices.coordinator_card.fetch_archived_row",
        AsyncMock(return_value=ArchivedRow(card, False)),
    ):
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
        assert entry.runtime_data.data.card_source == "archive"
        freezer.tick(timedelta(hours=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert fetch.await_count == 2


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_archive_stands_in_for_a_stale_card_with_no_end_date(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """A card in force until the next one (Bolt's variable cards) has no end
    date, so the archive's row is taken by the month it names."""
    september = replace(fetch.return_value, valid_until=None)
    october = replace(september, publication_label="2026-10")
    fetch.return_value = september
    row = AsyncMock(return_value=ArchivedRow(october, False))
    with patch("custom_components.be_gas_prices.coordinator_card.fetch_archived_row", row):
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
        fetch.side_effect = ExtractorError("Engie: variable price block or formula not found")
        freezer.tick(timedelta(days=18))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    data = entry.runtime_data.data
    assert data.card_source == "archive"
    assert data.snapshot.publication_label == "2026-10"


@pytest.mark.freeze_time("2026-09-28 10:00:00+02:00")
@pytest.mark.parametrize("shown", ["2026-08", "2026-10"])
async def test_a_month_is_billed_on_no_other_version_of_a_card_with_no_end_date(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory, shown: str
) -> None:
    """September ends with an older version shown again, or with October's
    where Home Assistant's clock is behind Belgium's: either was filed as
    September's own."""
    september = replace(fetch.return_value, publication_label="2026-09", valid_until=None)
    fetch.return_value = september
    entry = await _setup(hass)
    for moment, label in (("2026-09-30 10:00:00", shown), ("2026-10-02 10:00:00", "2026-10")):
        fetch.return_value = replace(september, publication_label=label)
        await _tick_at(hass, freezer, moment)
        assert entry.runtime_data.data.snapshot == fetch.return_value
    assert entry.runtime_data._month_card("2026-09") == september


def _archive(rows: dict[str, ArchivedRow]) -> AsyncMock:
    """The card archive, holding ``rows`` by month."""

    async def row(
        _session: Any, _supplier: str, _contract: str, _region: str, month: str
    ) -> ArchivedRow | None:
        return rows.get(month)

    return AsyncMock(side_effect=row)


async def _tick_at(hass: HomeAssistant, freezer: FrozenDateTimeFactory, moment: str) -> None:
    freezer.move_to(f"{moment}+02:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


_ARCHIVED_ROW = "custom_components.be_gas_prices.coordinator_card.fetch_archived_row"


@pytest.mark.freeze_time("2026-09-30 10:00:00+02:00")
async def test_the_archive_s_card_is_taken_once_the_one_in_hand_is_over(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """The supplier cannot be read from the 30th on, and the archive files
    October's card on the 2nd: September's was kept until it was a week past
    its month."""
    september = fetch.return_value
    october = _next_month(september)
    rows = {"2026-09": ArchivedRow(september, False, date(2026, 9, 1))}
    archive = _archive(rows)
    with patch(_ARCHIVED_ROW, archive):
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
        coordinator = entry.runtime_data
        fetch.side_effect = ExtractorError("Engie: variable price block or formula not found")
        await coordinator.async_force_refresh(wait=True)
        # A card the supplier gave within the day needs no second source.
        archive.assert_not_awaited()
        await _tick_at(hass, freezer, "2026-10-01 09:00:00")
        assert coordinator.data.snapshot == september
        assert coordinator.data.card_source == "live"
        rows["2026-10"] = ArchivedRow(october, False, date(2026, 10, 2))
        await _tick_at(hass, freezer, "2026-10-02 09:00:00")
    assert coordinator.data.snapshot == october
    assert coordinator.data.card_source == "archive"
    assert not coordinator.snapshot_stale()


@pytest.mark.freeze_time("2026-10-02 10:00:00+02:00")
@pytest.mark.parametrize("answer", [NoArchivedRow, ArchiveUnavailable])
async def test_an_archive_answer_that_is_no_row_leaves_the_month_before_s(
    hass: HomeAssistant,
    fetch: AsyncMock,
    freezer: FrozenDateTimeFactory,
    answer: type[ArchiveUnavailable],
) -> None:
    """A first setup with the supplier down: October's row is a page, and
    September's prices the entry until October's reads. An archive that does
    not answer says nothing of September's either."""
    september = fetch.return_value
    october = _next_month(september)
    rows = {"2026-09": ArchivedRow(september, False, date(2026, 9, 30))}
    archive = _archive(rows)
    held = archive.side_effect

    async def october_s_is_none(*args: Any) -> ArchivedRow | None:
        if args[-1] == "2026-10" and "2026-10" not in rows:
            raise answer("no card archive row")
        found: ArchivedRow | None = await held(*args)
        return found

    archive.side_effect = october_s_is_none
    fetch.side_effect = ExtractorError("HTTP 503 fetching x")
    entry = MockConfigEntry(domain=DOMAIN, data={**DATA, CONF_CARD_ARCHIVE: True})
    entry.add_to_hass(hass)
    with patch(_ARCHIVED_ROW, archive):
        priced = await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert priced is (answer is NoArchivedRow)
        if not priced:
            return
        assert entry.runtime_data.data.snapshot == september
        rows["2026-10"] = ArchivedRow(october, False, date(2026, 10, 2))
        await _tick_at(hass, freezer, "2026-10-02 11:00:00")
    assert entry.runtime_data.data.snapshot == october
    assert entry.runtime_data.data.card_source == "archive"


@pytest.mark.freeze_time("2026-10-02 10:00:00+02:00")
async def test_a_page_in_every_archive_row_s_place_is_asked_for_twice(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """A proxy answering for GitHub answers so for every month."""
    fetch.side_effect = ExtractorError("HTTP 503 fetching x")
    archive = AsyncMock(side_effect=NoArchivedRow("no card archive row"))
    entry = MockConfigEntry(domain=DOMAIN, data={**DATA, CONF_CARD_ARCHIVE: True})
    entry.add_to_hass(hass)
    with patch(_ARCHIVED_ROW, archive):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert [call.args[-1] for call in archive.await_args_list] == ["2026-10", "2026-09"]


@pytest.mark.freeze_time("2026-10-02 10:00:00+02:00")
async def test_a_site_still_on_last_month_s_card_gives_way_to_the_archive(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """The address read here still answers with September's card, and the
    archive has October's: taken, and not put back at each answer."""
    september = fetch.return_value
    october = _next_month(september)
    archive = _archive({"2026-10": ArchivedRow(october, False, date(2026, 10, 1))})
    with patch(_ARCHIVED_ROW, archive):
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
        coordinator = entry.runtime_data
        assert coordinator.data.snapshot == october
        assert coordinator.data.card_source == "archive"
        assert coordinator.last_error == ""
        with patch(_ARCHIVED_ROW, AsyncMock(side_effect=ArchiveUnavailable("HTTP 503"))):
            await _tick_at(hass, freezer, "2026-10-02 11:00:00")
        assert coordinator.data.snapshot == october
        await _tick_at(hass, freezer, "2026-10-12 10:00:00")
        assert coordinator.data.snapshot == october
        assert not coordinator.snapshot_stale()
        # The site is asked all along, and its own card is the one kept.
        fetch.return_value = replace(october, publication_label="oktober 2026")
        await _tick_at(hass, freezer, "2026-10-12 11:00:00")
    assert coordinator.data.snapshot == fetch.return_value
    assert coordinator.data.card_source == "live"
    assert coordinator.snapshot_age() == timedelta(0)


@pytest.mark.freeze_time("2026-10-02 10:00:00+02:00")
async def test_last_month_s_card_just_read_is_not_a_day_old(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """The archive has nothing later than what the site still shows, or a
    correction of it read today: the site's answer of now stands."""
    card = fetch.return_value
    corrected = replace(card, publication_label="corrected")
    for row in (
        ArchivedRow(card, False, date(2026, 9, 1)),
        ArchivedRow(corrected, False, date(2026, 10, 2)),
    ):
        with patch(_ARCHIVED_ROW, _archive({"2026-09": row})):
            entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
        coordinator = entry.runtime_data
        assert coordinator.data.snapshot == card
        assert coordinator.data.card_source == "live"
        assert coordinator.snapshot_age() == timedelta(0)
        await hass.config_entries.async_remove(entry.entry_id)


@pytest.mark.freeze_time("2026-10-02 10:00:00+02:00")
async def test_a_row_that_cannot_price_the_household_stands_in_for_nothing(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """October's row names no operator of the household: September's card
    keeps pricing, in hand or from the archive, where every sensor was
    unavailable for as long as the site stayed on September's."""
    september = fetch.return_value
    october = replace(_next_month(september), dsos={DSO_FLUVIUS_IMEWO: september.dsos[DSO_ORES]})
    archive = _archive(
        {
            "2026-10": ArchivedRow(october, False, date(2026, 10, 1)),
            "2026-09": ArchivedRow(september, False, date(2026, 9, 1)),
        }
    )
    with patch(_ARCHIVED_ROW, archive):
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
        coordinator = entry.runtime_data
        assert coordinator.data.snapshot == september
        assert coordinator.data.card_source == "live"
        await _tick_at(hass, freezer, "2026-10-02 11:00:00")
        assert coordinator.last_update_success
        assert coordinator.data.snapshot == september
        await hass.config_entries.async_remove(entry.entry_id)
        fetch.side_effect = ExtractorError("network error fetching engie: timeout")
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
    assert entry.runtime_data.data.snapshot == september
    assert entry.runtime_data.data.card_source == "archive"


@pytest.mark.freeze_time("2026-10-01 10:00:00+02:00")
async def test_a_row_corrected_on_the_month_s_first_day_is_taken(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """As three rows of Engie's were on 1 October 2026, the supplier down."""
    first = replace(fetch.return_value, valid_until=date(2026, 10, 31))
    fetch.side_effect = ExtractorError("network error fetching engie: timeout")
    rows = {"2026-10": ArchivedRow(first, False, date(2026, 10, 1))}
    with patch(_ARCHIVED_ROW, _archive(rows)):
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
        assert entry.runtime_data.data.snapshot == first
        corrected = replace(first, publication_label="corrected")
        rows["2026-10"] = ArchivedRow(corrected, False, date(2026, 10, 1))
        await _tick_at(hass, freezer, "2026-10-01 13:00:00")
        assert entry.runtime_data.data.snapshot == corrected


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_archive_s_corrected_card_replaces_the_one_in_hand(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """Both end with the month: the day the archive read its card says whether
    it came after the supplier's last answer. The site back, with the card it
    served before, is asked for it at once."""
    card = fetch.return_value
    corrected = replace(card, publication_label="corrected")
    again = replace(card, publication_label="corrected again")
    rows = {"2026-09": ArchivedRow(corrected, False, date(2026, 9, 15))}
    stub = replace(providers.EXTRACTORS["engie"], probe=AsyncMock(return_value="Tue, 15 Sep"))
    with patch(_ARCHIVED_ROW, _archive(rows)), patch.dict(providers.EXTRACTORS, {"engie": stub}):
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
        coordinator = entry.runtime_data
        assert coordinator.extractor is stub
        stub.probe.return_value = None
        fetch.side_effect = ExtractorError("network error fetching engie: timeout")
        await _tick_at(hass, freezer, "2026-09-17 10:00:00")
        assert coordinator.data.snapshot == card
        rows["2026-09"] = ArchivedRow(corrected, False, None)
        await _tick_at(hass, freezer, "2026-09-17 11:00:00")
        assert coordinator.data.snapshot == card
        rows["2026-09"] = ArchivedRow(corrected, False, date(2026, 9, 16))
        await _tick_at(hass, freezer, "2026-09-17 12:00:00")
        assert coordinator.data.snapshot == corrected
        # One filed on the day the first was taken is newer still.
        rows["2026-09"] = ArchivedRow(again, False, date(2026, 9, 17))
        await _tick_at(hass, freezer, "2026-09-17 13:00:00")
        assert coordinator.data.snapshot == again
        stub.probe.return_value = "Tue, 15 Sep"
        fetch.side_effect = None
        await _tick_at(hass, freezer, "2026-09-17 14:00:00")
    assert coordinator.data.snapshot == card
    assert coordinator.data.card_source == "live"


_SEPTEMBER, _OPEN_ENDED = date(2026, 9, 30), None


@pytest.mark.parametrize(
    ("ends", "label", "seen_on", "confirmed", "now", "taken"),
    [
        # Read the day after the last answer, then on the day of it, which is
        # the local one: 00:30 here is the 15th still in UTC.
        (_SEPTEMBER, "2026-09", "2026-09-16", "2026-09-15 10:00", "2026-09-17 10:00", True),
        (_SEPTEMBER, "2026-09", "2026-09-15", "2026-09-15 10:00", "2026-09-17 10:00", False),
        (_SEPTEMBER, "2026-09", "2026-09-16", "2026-09-16 00:30", "2026-09-17 10:00", False),
        # Last month's card, corrected since, does not take this month's place.
        (date(2026, 8, 31), "2026-08", "2026-09-17", "2026-09-15 10:00", "2026-09-17 10:00", False),
        # Cards in force until the next one, by the month they name.
        (_OPEN_ENDED, "2026-09", "2026-09-14", "2026-09-15 10:00", "2026-09-17 10:00", False),
        (_OPEN_ENDED, "2026-09", "2026-09-16", "2026-09-15 10:00", "2026-09-17 10:00", True),
        (_OPEN_ENDED, "2026-10", "2026-09-14", "2026-09-15 10:00", "2026-09-17 10:00", True),
        (_OPEN_ENDED, "2026-08", "2026-09-16", "2026-09-15 10:00", "2026-09-17 10:00", False),
    ],
)
async def test_when_the_archive_s_row_replaces_the_card_in_hand(
    hass: HomeAssistant,
    fetch: AsyncMock,
    freezer: FrozenDateTimeFactory,
    ends: date | None,
    label: str,
    seen_on: str,
    confirmed: str,
    now: str,
    taken: bool,
) -> None:
    card = fetch.return_value
    held = card if ends is not None else replace(card, valid_until=None)
    row = replace(
        card,
        valid_until=ends,
        publication_label=label,
        energy=replace(card.energy, yearly_fixed_fee=999.0),
    )
    freezer.move_to(f"{now}:00+02:00")
    fetched_at = dt_util.as_utc(datetime.fromisoformat(f"{confirmed}:00+02:00"))
    coordinator = SimpleNamespace(_snapshot=held, _fetched_at=fetched_at)
    got = GasCoordinator._outdated_by(
        coordinator,  # type: ignore[arg-type]
        ArchivedRow(row, False, date.fromisoformat(seen_on)),
    )
    assert got is taken
    # The card in hand, read again since, is no other card.
    same = ArchivedRow(held, False, date(2026, 9, 30))
    assert not GasCoordinator._outdated_by(coordinator, same)  # type: ignore[arg-type]


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_stand_in_is_a_day_old_while_the_archive_gives_it(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """Set up on the 15th with the supplier down: dated to the 1st, the
    month's own card was called out of date at once."""
    card = fetch.return_value
    fetch.side_effect = ExtractorError("network error fetching engie: timeout")
    issues = ir.async_get(hass)
    with patch(_ARCHIVED_ROW, _archive({"2026-09": ArchivedRow(card, False, date(2026, 9, 1))})):
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
        coordinator = entry.runtime_data
        issue_id = f"snapshot_stale_{entry.entry_id}"
        for moment in ("2026-09-16 10:00:00", "2026-09-19 10:00:00"):
            assert coordinator.snapshot_age() == timedelta(days=1)
            await _tick_at(hass, freezer, moment)
    # The archive does not answer any more either.
    with patch(_ARCHIVED_ROW, AsyncMock(side_effect=ArchiveUnavailable("HTTP 503"))):
        for moment, stale in (("2026-09-25 10:00:00", False), ("2026-09-25 11:00:00", True)):
            await _tick_at(hass, freezer, moment)
            assert coordinator.snapshot_stale() is stale
            assert (issues.async_get_issue(DOMAIN, issue_id) is not None) is stale


@pytest.mark.freeze_time("2026-10-05 10:00:00+02:00")
async def test_last_month_s_stand_in_is_as_old_as_the_end_of_that_month(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    card = fetch.return_value
    fetch.side_effect = ExtractorError("network error fetching engie: timeout")
    with patch(_ARCHIVED_ROW, _archive({"2026-09": ArchivedRow(card, False, date(2026, 9, 1))})):
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
        coordinator = entry.runtime_data
        assert coordinator.snapshot_age() == timedelta(days=4, hours=10)
        for moment, stale in (("2026-10-07 23:00:00", False), ("2026-10-08 01:00:00", True)):
            await _tick_at(hass, freezer, moment)
            assert coordinator.snapshot_stale() is stale


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_months_of_one_fill_share_what_they_read(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """Several of Bolt's variable months can be on one version of its card:
    one fill reads what its months share once."""
    memos: list[dict[str, str] | None] = []

    async def for_month(_session: Any, _contract: str, _region: str, _month: date) -> None:
        memos.append(_pdf._TEXT_MEMO.get())

    stub = replace(providers.EXTRACTORS["engie"], fetch_for_month=for_month)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        await _setup(hass)
    assert len(memos) == 8
    assert memos[0] is not None and all(memo is memos[0] for memo in memos)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_own_contract_read_off_an_image_is_quoted_so(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """The comparisons mark the own row OCR like any row read that way."""
    card = fetch.return_value
    fetch.side_effect = CardNotReadableError("card has no text layer")
    row = AsyncMock(return_value=ArchivedRow(card, True))
    with patch("custom_components.be_gas_prices.month_cards.fetch_archived_row", row):
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
    own = entry.runtime_data.own_contract()
    assert own is not None and own.read_by_ocr
    quote = await quote_contract(
        AsyncMock(),
        own.extractor,
        own.contract,
        REGION_WALLONIA,
        Household(dso=DSO_ORES, caliber="q10", annual_kwh=17000.0),
        "2026-09",
        IndexCache(),
        use_archive=False,
        card=own.card,
        read_by_ocr=own.read_by_ocr,
    )
    assert quote.read_by_ocr


@pytest.mark.freeze_time("2026-09-30 10:00:00+02:00")
async def test_waiting_for_the_archive_to_read_a_new_month_is_no_unreadable_card(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """September's card was read off its image by the card archive. From 1
    October it is asked for again every tick, and until the archive reads
    October's, the entry keeps September's reading and its Repairs card."""
    card = fetch.return_value
    fetch.side_effect = CardNotReadableError("card has no text layer")

    async def row(_session: Any, _supplier: str, _contract: str, _region: str, month: str) -> Any:
        return ArchivedRow(card, True) if month == "2026-09" else None

    stub = replace(providers.EXTRACTORS["engie"], probe=AsyncMock(return_value="Mon, 31 Aug"))
    with (
        patch.dict(providers.EXTRACTORS, {"engie": stub}),
        patch("custom_components.be_gas_prices.month_cards.fetch_archived_row", row),
        patch(
            "custom_components.be_gas_prices.coordinator_card.fetch_archived_row",
            AsyncMock(return_value=None),
        ),
    ):
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
        coordinator = entry.runtime_data
        assert coordinator.card_read_by_ocr
        freezer.move_to("2026-10-01 06:30:00+02:00")
        for _ in range(4):
            freezer.tick(timedelta(hours=1))
            async_fire_time_changed(hass)
            await hass.async_block_till_done()
    assert coordinator.card_read_by_ocr and not coordinator.card_unreadable
    assert coordinator.failures == 0
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, f"card_read_by_ocr_{entry.entry_id}") is not None
    assert issues.async_get_issue(DOMAIN, f"extractor_unreadable_{entry.entry_id}") is None


@pytest.mark.freeze_time("2026-09-15 20:00:00+02:00")
async def test_an_image_card_reissued_in_the_month_is_read_again_by_the_next_day(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """The supplier replaces its card under a new key; the archive reads the
    new one the next morning, which the entry then takes within a day."""
    old = fetch.return_value
    new = replace(old, publication_label="reissued")
    fetch.side_effect = CardNotReadableError("card has no text layer")
    state = {"row": old, "key": "Mon, 31 Aug"}

    async def row(_session: Any, _supplier: str, _contract: str, _region: str, month: str) -> Any:
        return ArchivedRow(state["row"], True) if month == "2026-09" else None

    async def probe(_session: Any, _contract: str, _region: str) -> str:
        return state["key"]

    stub = replace(providers.EXTRACTORS["engie"], probe=probe)
    with (
        patch.dict(providers.EXTRACTORS, {"engie": stub}),
        patch("custom_components.be_gas_prices.month_cards.fetch_archived_row", row),
    ):
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
        coordinator = entry.runtime_data
        state["key"] = "Tue, 15 Sep"
        freezer.tick(timedelta(hours=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        state["row"] = new
        for _ in range(24):
            freezer.tick(timedelta(hours=1))
            async_fire_time_changed(hass)
            await hass.async_block_till_done()
    assert coordinator.data.snapshot.publication_label == "reissued"
    assert coordinator.card_read_by_ocr


@pytest.mark.freeze_time("2026-10-01 08:00:00+02:00")
async def test_a_new_entry_on_last_month_s_ocr_reading_waits_for_the_archive(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """Set up on 1 October, before the archive read October's card off its
    image: September's reading stands in, and is waited on like one."""
    card = fetch.return_value
    fetch.side_effect = CardNotReadableError("card has no text layer")

    async def row(_session: Any, _supplier: str, _contract: str, _region: str, month: str) -> Any:
        return ArchivedRow(card, True) if month == "2026-09" else None

    with (
        patch("custom_components.be_gas_prices.month_cards.fetch_archived_row", row),
        patch("custom_components.be_gas_prices.coordinator_card.fetch_archived_row", row),
    ):
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
        coordinator = entry.runtime_data
        for _ in range(3):
            freezer.tick(timedelta(hours=1))
            async_fire_time_changed(hass)
            await hass.async_block_till_done()
        assert coordinator.data.card_source == "archive"
        assert coordinator.card_read_by_ocr and not coordinator.card_unreadable
        assert coordinator.failures == 0
        assert not coordinator.snapshot_stale()
        own = coordinator.own_contract()
        assert own is not None and own.read_by_ocr
        issues = ir.async_get(hass)
        assert issues.async_get_issue(DOMAIN, f"card_read_by_ocr_{entry.entry_id}") is not None
        assert issues.async_get_issue(DOMAIN, f"extractor_unreadable_{entry.entry_id}") is None
        assert issues.async_get_issue(DOMAIN, f"snapshot_stale_{entry.entry_id}") is None
        # A wait for the archive is no site failing to answer.
        unreachable = f"extractor_unreachable_{entry.entry_id}"
        assert coordinator.unreachable == 0
        assert issues.async_get_issue(DOMAIN, unreachable) is None
        # And it ends a run of fetches the site did not answer: it answered.
        fetch.side_effect = ExtractorError("network error fetching https://x: timeout")
        for _ in range(2):
            await coordinator.async_force_refresh(wait=True)
        assert issues.async_get_issue(DOMAIN, unreachable) is not None
        fetch.side_effect = CardNotReadableError("card has no text layer")
        await coordinator.async_force_refresh(wait=True)
    assert coordinator.unreachable == 0
    assert issues.async_get_issue(DOMAIN, unreachable) is None
    assert coordinator.card_read_by_ocr


@pytest.mark.freeze_time("2026-10-01 08:00:00+02:00")
async def test_the_wait_for_the_archive_survives_a_restart(
    hass: HomeAssistant, fetch: AsyncMock, hass_storage: dict[str, Any]
) -> None:
    """Restarted on 1 October with September's reading in the store and
    October's card not read by the archive yet: still a wait."""
    card = fetch.return_value
    fetch.side_effect = CardNotReadableError("card has no text layer")
    entry = MockConfigEntry(
        domain=DOMAIN, title="Engie Flow", data={**DATA, CONF_CARD_ARCHIVE: True}
    )
    key = f"{DOMAIN}.{entry.entry_id}"
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "snapshot": snapshot_to_json(card),
            "fetched_at": "2026-09-30T06:00:00+00:00",
            "read_by_ocr": True,
        },
    }
    with (
        patch(
            "custom_components.be_gas_prices.month_cards.fetch_archived_row",
            AsyncMock(return_value=None),
        ),
        patch(
            "custom_components.be_gas_prices.coordinator_card.fetch_archived_row",
            AsyncMock(return_value=None),
        ),
    ):
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    coordinator = entry.runtime_data
    assert coordinator.card_read_by_ocr and not coordinator.card_unreadable
    assert coordinator.failures == 0
    own = coordinator.own_contract()
    assert own is not None and own.read_by_ocr
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, f"extractor_unreadable_{entry.entry_id}") is None


@pytest.mark.freeze_time("2026-10-01 08:00:00+02:00")
async def test_a_restored_reading_stays_marked_through_a_network_failure(
    hass: HomeAssistant, fetch: AsyncMock, hass_storage: dict[str, Any]
) -> None:
    """The first check after a restart fails on the network: the store
    still says the card in hand is the archive's reading."""
    card = fetch.return_value
    fetch.side_effect = ExtractorError("network error fetching x: timeout")
    entry = MockConfigEntry(
        domain=DOMAIN, title="Engie Flow", data={**DATA, CONF_CARD_ARCHIVE: True}
    )
    key = f"{DOMAIN}.{entry.entry_id}"
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "snapshot": snapshot_to_json(card),
            "fetched_at": "2026-09-30T06:00:00+00:00",
            "read_by_ocr": True,
        },
    }
    with patch(
        "custom_components.be_gas_prices.coordinator_card.fetch_archived_row",
        AsyncMock(return_value=None),
    ):
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    await entry.runtime_data.async_save()
    assert hass_storage[key]["data"]["read_by_ocr"] is True


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_card_published_as_images_without_a_reading_is_unreadable(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    fetch.side_effect = CardNotReadableError("card has no text layer")
    with (
        patch(
            "custom_components.be_gas_prices.month_cards.fetch_archived_row",
            AsyncMock(return_value=None),
        ),
        patch(
            "custom_components.be_gas_prices.coordinator_card.fetch_archived_row",
            AsyncMock(return_value=None),
        ),
    ):
        entry = MockConfigEntry(
            domain=DOMAIN, title="Engie Flow", data={**DATA, CONF_CARD_ARCHIVE: True}
        )
        entry.add_to_hass(hass)
        assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state.name == "SETUP_RETRY"
    issues = ir.async_get(hass)
    key = f"extractor_unreadable_no_prices_{entry.entry_id}"
    assert issues.async_get_issue(DOMAIN, key) is not None
    assert issues.async_get_issue(DOMAIN, f"card_read_by_ocr_{entry.entry_id}") is None
    # Removed while retrying, it is never unloaded: its cards go with it.
    await hass.config_entries.async_remove(entry.entry_id)
    assert issues.async_get_issue(DOMAIN, key) is None


_PRIVATE = {
    CONF_POSTCODE: "4000",
    CONF_GAS_METER: "sensor.kitchen_gas_meter",
    CONF_STATION: "541448860003489706",
}


def _assert_private_redacted(payload: dict[str, Any]) -> None:
    for key in _PRIVATE:
        assert payload["entry"][key] == "**REDACTED**"
    dumped = json.dumps(payload, default=str)
    for value in _PRIVATE.values():
        assert value not in dumped


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_diagnostics_leave_out_where_the_household_lives_and_its_meter(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    with patch(_READ_METER, AsyncMock(return_value=("energy", _a_year_of_gas()))):
        entry = await _setup(hass, {**DATA, **_PRIVATE})
    assert entry.runtime_data.data.meter == "sensor.kitchen_gas_meter"
    payload = await diagnostics.async_get_config_entry_diagnostics(hass, entry)
    _assert_private_redacted(payload)
    assert payload["state"]["meter"] == "**REDACTED**"
    # What a price is debugged with stays.
    assert payload["entry"][CONF_SUPPLIER] == "engie"
    assert payload["snapshot"]["contract"] == "engie_flow"
    assert payload["state"]["tier"] == entry.runtime_data.data.tier
    # The meter's year, enough for both year figures.
    assert payload["meter_coverage"] == {
        "first_day_read": "2025-09-15",
        "rolling_days_on_record": 365,
        "rolling_days_needed": 350,
        "first_missing_last_year": None,
    }
    assert payload["state"]["projected_year_basis"] == "measured"


async def test_diagnostics_of_an_entry_not_set_up_redact_its_settings(
    hass: HomeAssistant,
) -> None:
    """Those a change of contract keeps of the one before it too."""
    data = record_switch({**DATA, **_PRIVATE}, date(2026, 6, 1))
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=data)
    entry.add_to_hass(hass)
    payload = await diagnostics.async_get_config_entry_diagnostics(hass, entry)
    assert set(payload) == {"entry"}
    assert payload["entry"]["previous_contracts"][0][CONF_POSTCODE] == "**REDACTED**"
    _assert_private_redacted(payload)


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_held_refresh_leaves_a_failed_tick_failed(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """A refresh the quarter hour holds tries nothing, so after a tick that
    failed it must not read as the entry recovering."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    let_the_fetch_interval_pass(coordinator)
    with patch.object(GasCoordinator, "_tick_with", AsyncMock(side_effect=UpdateFailed("boom"))):
        await coordinator.async_refresh()
    assert coordinator.last_update_success is False
    freezer.tick(timedelta(minutes=1))
    await coordinator.async_refresh()
    assert coordinator.last_update_success is False
    freezer.tick(timedelta(minutes=15))
    await coordinator.async_refresh()
    assert coordinator.last_update_success is True


async def test_a_long_parser_message_is_cut_where_last_error_keeps_it(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """Frank's parser quoted a card title of 66 kB whole: last_error reaches
    every user's attributes, the diagnostics and the warning of each tick."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    title = "![x](https://evil.example/p.png)" * 2000
    coordinator._fetch_failed(f"Frank Energie: card title {title!r}", transient=False)
    assert len(coordinator.last_error) < 600


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_the_daily_ranking_waits_for_the_signing_card(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """A ranking made while the card the contract was signed on is still
    read quoted the household on this month's, and stood until the next day."""
    now = replace(fetch.return_value, energy=FixedRates(price=0.07, yearly_fixed_fee=50.0))
    signed = replace(now, energy=FixedRates(price=0.10, yearly_fixed_fee=50.0))
    fetch.return_value = now
    gate = asyncio.Event()

    async def row(_session: Any, _supplier: str, _contract: str, _region: str, month: str) -> Any:
        if month == "2025-11":
            await gate.wait()
            return signed
        return now

    owns: list[float] = []

    async def ranked(*_args: Any, own: Any, **_kwargs: Any) -> Any:
        owns.append(own.card.energy.price)
        return ([Quote("luminus", "x", "Cheap", 1000.0, 0.08, 100.0, True, False)], 0)

    data = {
        **DATA,
        CONF_CARD_ARCHIVE: True,
        CONF_DAILY_COMPARE: True,
        CONF_CONTRACT_START_DATE: "2025-11-10",
    }
    with (
        patch("custom_components.be_gas_prices.month_cards.fetch_archived_card", row),
        patch("custom_components.be_gas_prices.coordinator.rank", ranked),
        patch("custom_components.be_gas_prices.coordinator.ranking_minute", return_value=0),
    ):
        entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=data)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        coordinator = entry.runtime_data
        await coordinator.async_reprice(lambda: True)
        coordinator.maybe_rank(date(2026, 9, 15))
        await hass.async_block_till_done()
        assert owns == []
        gate.set()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert owns == [pytest.approx(0.10)]


@pytest.mark.parametrize("missing", [False, True], ids=["unreadable_layout", "missing"])
@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
async def test_a_wrong_file_taken_back_ends_its_repairs_card(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory, missing: bool
) -> None:
    """Another file goes up and fails to read, then the card in hand is
    served again, under the key it is held by: nothing is fetched, and the
    failures are over all the same."""
    probe = AsyncMock(return_value="etag-1")
    stub = replace(providers.EXTRACTORS["engie"], probe=probe)
    with patch.dict(providers.EXTRACTORS, {"engie": stub}):
        entry = await _setup(hass)
        coordinator = entry.runtime_data
        issues = ir.async_get(hass)
        kind = "extractor_card_missing" if missing else "extractor_failed"
        probe.return_value = "etag-wrong"
        fetch.side_effect = ExtractorError(
            "HTTP 404 fetching https://x" if missing else "Engie: price block not found"
        )
        for _ in range(4):
            freezer.tick(timedelta(hours=1))
            async_fire_time_changed(hass)
            await hass.async_block_till_done()
        assert coordinator.failures
        assert issues.async_get_issue(DOMAIN, f"{kind}_{entry.entry_id}") is not None
        fetches = fetch.await_count
        probe.return_value = "etag-1"
        freezer.tick(timedelta(hours=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert fetch.await_count == fetches
    assert coordinator.failures == 0 and coordinator.last_error == ""
    assert not coordinator.card_missing
    assert issues.async_get_issue(DOMAIN, f"{kind}_{entry.entry_id}") is None


@pytest.mark.freeze_time("2026-10-01 08:00:00+02:00")
async def test_the_wait_for_the_archive_ends_the_failures_before_it(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """October's card is not up at first, then goes up as an image: the
    entry waits for the archive's reading, and nothing has failed any more."""
    card = fetch.return_value
    fetch.side_effect = CardNotReadableError("card has no text layer")

    async def row(_session: Any, _supplier: str, _contract: str, _region: str, month: str) -> Any:
        return ArchivedRow(card, True) if month == "2026-09" else None

    with (
        patch("custom_components.be_gas_prices.month_cards.fetch_archived_row", row),
        patch("custom_components.be_gas_prices.coordinator_card.fetch_archived_row", row),
    ):
        entry = await _setup(hass, {**DATA, CONF_CARD_ARCHIVE: True})
        coordinator = entry.runtime_data
        fetch.side_effect = ExtractorError("Ecofix: price block not found")
        for _ in range(3):
            await coordinator.async_force_refresh(wait=True)
        assert coordinator.failures == 3
        fetch.side_effect = CardNotReadableError("card has no text layer")
        await coordinator.async_force_refresh(wait=True)
    assert coordinator.failures == 0
    assert coordinator.card_read_by_ocr


@pytest.mark.freeze_time("2026-12-10 10:00:00+01:00")
async def test_a_station_corrected_during_setup_reads_its_own_values(
    hass: HomeAssistant, fetch: AsyncMock
) -> None:
    """The setup under way holds the old station's values and stores them:
    under the old station, so the reload the edit schedules reads the new
    one's."""
    old, new = (
        calorific.Station(ean=f"54144900000000000{n}", name=name)
        for n, name in ((1, "Old"), (2, "New"))
    )
    data = {**DATA, CONF_CONVERSION_MODE: CONVERSION_STATION, CONF_STATION: old.ean}
    snapshot = fetch.return_value
    gate, waiting = asyncio.Event(), asyncio.Event()
    gate.set()

    async def slow(*_args: Any) -> Any:
        if not gate.is_set():
            waiting.set()
            await gate.wait()
        return snapshot

    fetch.side_effect = slow
    with (
        patch.object(calorific, "build_ssl_context", lambda: None),
        patch.object(calorific, "subscription_key", AsyncMock(return_value="k")),
        patch.object(calorific, "list_months", AsyncMock(return_value={"2026-11": "x"})),
        patch.object(calorific, "fetch_month", AsyncMock(return_value={old: 11.0, new: 11.5})),
    ):
        entry = await _setup(hass, data)
        assert set(entry.runtime_data._gcv.values()) == {11.0}
        gate.clear()
        reload = hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))
        await waiting.wait()
        hass.config_entries.async_update_entry(entry, data={**data, CONF_STATION: new.ean})
        hass.config_entries.async_schedule_reload(entry.entry_id)
        gate.set()
        await reload
        await hass.async_block_till_done(wait_background_tasks=True)
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert set(entry.runtime_data._gcv.values()) == {11.5}


@pytest.mark.freeze_time("2026-09-15 10:00:00+02:00")
@pytest.mark.parametrize("missing", ["tier", "dso"])
async def test_a_card_that_does_not_price_the_household_is_read_once_an_hour(
    hass: HomeAssistant, fetch: AsyncMock, freezer: FrozenDateTimeFactory, missing: str
) -> None:
    """Home Assistant sets such an entry up again every 80 s, and each time
    the card was downloaded again. An edit is tried on a card read anew, and
    the hourly read finds the supplier's correction."""
    card = fetch.return_value
    ores = card.dsos[DSO_ORES]
    others = {key: dso for key, dso in card.dsos.items() if key != DSO_ORES}
    if missing == "tier":
        tiers = {key: tier for key, tier in ores.tiers.items() if key != "t2"}
        others[DSO_ORES] = replace(ores, tiers=tiers)
    fetch.return_value = replace(card, dsos=others)
    entry = MockConfigEntry(domain=DOMAIN, title="Engie Flow", data=DATA)
    entry.add_to_hass(hass)

    async def retry(minutes: int) -> None:
        for _ in range(minutes * 60 // 80):
            freezer.tick(timedelta(seconds=80))
            async_fire_time_changed(hass)
            await hass.async_block_till_done()

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await retry(40)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert fetch.await_count == 1
    hass.config_entries.async_update_entry(
        entry, data={**DATA, CONF_ANNUAL_CONSUMPTION_KWH: 18_000.0}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    assert fetch.await_count == 2
    fetch.return_value = card
    await retry(40)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert fetch.await_count == 2
    await retry(25)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED
    assert fetch.await_count == 3
