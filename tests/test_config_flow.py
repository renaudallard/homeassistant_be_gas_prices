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

"""The setup wizard and the options flow, step by step."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult, ConfigSubentryDataWithId
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, UnknownFlow
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.be_gas_prices import calorific, flow_steps, postcodes
from custom_components.be_gas_prices.compare import OwnContract, Quote
from custom_components.be_gas_prices.const import (
    CONF_ANNUAL_CONSUMPTION_KWH,
    CONF_BILL_ENTITY,
    CONF_CALIBER,
    CONF_CARD_ARCHIVE,
    CONF_CONTRACT,
    CONF_CONTRACT_END_DATE,
    CONF_CONTRACT_START_DATE,
    CONF_CONVERSION_FACTOR,
    CONF_CONVERSION_MODE,
    CONF_CUSTOM_CONNECTION_FEE,
    CONF_CUSTOM_CONTRIBUTION,
    CONF_CUSTOM_EXCISE_HIGH,
    CONF_CUSTOM_EXCISE_LOW,
    CONF_CUSTOM_FEE,
    CONF_CUSTOM_METERING,
    CONF_CUSTOM_NETWORK_FROM_SHEET,
    CONF_CUSTOM_PRICE,
    CONF_CUSTOM_SUPPLIER,
    CONF_CUSTOM_T1_FIXED,
    CONF_CUSTOM_T1_PROP,
    CONF_CUSTOM_T2_FIXED,
    CONF_CUSTOM_T2_PROP,
    CONF_CUSTOM_TRANSPORT,
    CONF_DAILY_COMPARE,
    CONF_DSO,
    CONF_GAS_METER,
    CONF_MANUAL_BASE,
    CONF_MANUAL_FACTOR,
    CONF_MANUAL_FEE,
    CONF_POSTCODE,
    CONF_PREVIOUS_CONTRACTS,
    CONF_REGION,
    CONF_RENEWED,
    CONF_STATION,
    CONF_SUPPLIER,
    CONF_SWITCH_DATE,
    CONF_TARIFF_CARD_DATE,
    CONF_YTD_FROM_CONTRACT_START,
    CONVERSION_MANUAL,
    CONVERSION_STATION,
    CUSTOM_CONTRACT,
    DOMAIN,
    DSO_ORES,
    DSO_SIBELGA,
    REGION_BRUSSELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
    SUPPLIER_CUSTOM,
    SUPPLIER_SOCIAL,
)
from custom_components.be_gas_prices.contract_periods import record_switch, signing_day
from custom_components.be_gas_prices.daily_ranking import DailyRanking
from custom_components.be_gas_prices.providers import EXTRACTORS, engie
from tests import energyvision_left_brussels, fixture_text
from tests.harness import MockConfigEntry

STATIONS = [
    calorific.Station(ean="541460900000000030", name="RESA LIEGE (GOS)"),
    calorific.Station(ean="541454827900000382", name="IDEG NAMUR (GOS)"),
]


@pytest.fixture(autouse=True)
def _no_setup() -> Iterator[None]:
    """The flow is what is tested; the entry it creates is not set up."""
    with patch("custom_components.be_gas_prices.async_setup_entry", AsyncMock(return_value=True)):
        yield


def _walloon_ores_postcode() -> str:
    """A postcode the generated table maps to ORES alone."""
    for code in sorted(postcodes.POSTCODES):
        match = postcodes.resolve(code)
        if match is not None and match.region == REGION_WALLONIA and match.dsos == (DSO_ORES,):
            return code
    raise AssertionError("no ORES postcode in the table")


async def _household(hass: HomeAssistant, flow_id: str, factor: str | None) -> ConfigFlowResult:
    """The household form, with the bill's factor or left empty for a station."""
    user_input: dict[str, Any] = {
        CONF_ANNUAL_CONSUMPTION_KWH: 12000,
        CONF_CARD_ARCHIVE: False,
        CONF_DAILY_COMPARE: False,
    }
    if factor is not None:
        user_input[CONF_CONVERSION_FACTOR] = factor
    return await hass.config_entries.flow.async_configure(flow_id, user_input)


def _advanced(schema: Any) -> dict[Any, Any]:
    """The fields folded in the contract form's section."""
    return dict(schema.schema["advanced"].schema.schema)


async def test_postcode_resolves_the_region_and_the_dso(hass: HomeAssistant) -> None:
    code = _walloon_ores_postcode()
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["step_id"] == "postcode"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_POSTCODE: code}
    )
    assert result["step_id"] == "supplier"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SUPPLIER: "engie"}
    )
    assert result["step_id"] == "contract"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CONTRACT: "engie_flow"}
    )
    # The postcode named the operator, so it is not asked.
    assert result["step_id"] == "household"
    # The bill's factor carries the DSO's pressure and temperature correction
    # the station value leaves out, so it is asked on the household form;
    # left empty, the stations are listed.
    schema = result["data_schema"]
    assert schema is not None
    assert CONF_CONVERSION_FACTOR in schema.schema
    assert CONF_CONVERSION_MODE not in schema.schema
    # The yearly figure is copied from the bill, so the frontend must not
    # flag one off a round step.
    assert schema.schema[CONF_ANNUAL_CONSUMPTION_KWH].config["step"] == "any"
    with patch(
        "custom_components.be_gas_prices.flow_steps._stations", AsyncMock(return_value=STATIONS)
    ):
        result = await _household(hass, result["flow_id"], None)
        assert result["step_id"] == "station"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_STATION: STATIONS[1].ean}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Engie Flow"
    data = result["data"]
    assert data[CONF_REGION] == REGION_WALLONIA
    assert data[CONF_DSO] == DSO_ORES
    assert data[CONF_POSTCODE] == code
    assert data[CONF_STATION] == STATIONS[1].ean
    assert CONF_CALIBER not in data


async def test_blank_postcode_asks_the_region(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_POSTCODE: ""})
    assert result["step_id"] == "region"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_REGION: REGION_BRUSSELS}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SUPPLIER: "engie"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_CONTRACT: "engie_easy_variable", CONF_CONTRACT_START_DATE: "2026-03-01"},
    )
    # Sibelga is the only operator in Brussels.
    assert result["step_id"] == "household"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_ANNUAL_CONSUMPTION_KWH: 17000,
            CONF_CALIBER: "q16",
            CONF_CONVERSION_FACTOR: "11,4",
            CONF_CARD_ARCHIVE: True,
            CONF_DAILY_COMPARE: False,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_DSO] == DSO_SIBELGA
    assert result["data"][CONF_CALIBER] == "q16"
    assert result["data"][CONF_CONVERSION_FACTOR] == 11.4
    assert result["data"][CONF_CONTRACT_START_DATE] == "2026-03-01"


async def test_the_custom_supplier_is_not_asked_its_signing_rate(hass: HomeAssistant) -> None:
    """Its card is the figures the household types; a start date must not
    ask for a second price that would be laid over them."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_POSTCODE: ""})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_REGION: REGION_WALLONIA}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SUPPLIER: SUPPLIER_CUSTOM}
    )
    assert "signed_rate" not in _advanced(result["data_schema"])
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_CONTRACT: CUSTOM_CONTRACT, CONF_CONTRACT_START_DATE: "2026-03-01"},
    )
    assert result["step_id"] == "dso"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_DSO: DSO_ORES})
    assert result["step_id"] == "custom_energy"


@pytest.mark.parametrize("printed", ["1,08", "1"])
async def test_a_formula_s_printed_multiplier_is_refused_as_the_factor(
    hass: HomeAssistant, printed: str
) -> None:
    """Mega's "ZTP x 1,08 + 1,15 c€/kWh" is a factor of 0,108 and Energy
    Together's "(TTF_RLP x 1) + €7/MWh" one of 0,1: the printed 1,08 or 1
    would price the gas ten times over."""
    result = await _contract_step(hass, _entry(hass))
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_CONTRACT: "engie_flow", "advanced": {"signed_rate": True}}
    )
    assert result["step_id"] == "signed_rate"
    typed = {CONF_MANUAL_FACTOR: printed, CONF_MANUAL_BASE: "1,15"}
    result = await hass.config_entries.options.async_configure(result["flow_id"], typed)
    assert result["step_id"] == "signed_rate"
    assert result["errors"] == {CONF_MANUAL_FACTOR: "invalid_number"}
    schema = result["data_schema"]
    assert schema is not None
    shown = {str(key): (key.description or {}).get("suggested_value") for key in schema.schema}
    assert shown == {**typed, CONF_MANUAL_FEE: None}
    flow: Any = hass.config_entries.options._progress[result["flow_id"]]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_MANUAL_FACTOR: "0,108", CONF_MANUAL_BASE: "1,15"}
    )
    assert result["step_id"] != "signed_rate"
    assert flow._data[CONF_MANUAL_FACTOR] == 0.108
    assert flow._data[CONF_MANUAL_BASE] == 1.15
    assert CONF_MANUAL_FEE not in flow._data


async def test_the_custom_network_form_leaves_the_law_s_levies_out(hass: HomeAssistant) -> None:
    """The energy contribution and the Walloon connection fee are the law's
    for every month billed: not asked, and an older entry's go when it is
    saved."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    for user_input in (
        {CONF_POSTCODE: ""},
        {CONF_REGION: REGION_WALLONIA},
        {CONF_SUPPLIER: SUPPLIER_CUSTOM},
        {CONF_CONTRACT: CUSTOM_CONTRACT},
        {CONF_DSO: DSO_ORES},
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input)
    flow: Any = hass.config_entries.flow._progress[result["flow_id"]]
    flow._data.update({CONF_CUSTOM_CONTRIBUTION: 0.10577, CONF_CUSTOM_CONNECTION_FEE: 0.0075})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CUSTOM_PRICE: "8", CONF_CUSTOM_FEE: "60"}
    )
    assert result["step_id"] == "custom_network"
    schema = result["data_schema"]
    assert schema is not None
    assert CONF_CUSTOM_CONTRIBUTION not in schema.schema
    assert CONF_CUSTOM_CONNECTION_FEE not in schema.schema
    typed = {key: "1" for key in schema.schema if key != CONF_CUSTOM_NETWORK_FROM_SHEET}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], typed)
    assert result["step_id"] == "household"
    assert CONF_CUSTOM_CONTRIBUTION not in flow._data
    assert CONF_CUSTOM_CONNECTION_FEE not in flow._data


async def test_the_custom_network_form_offers_the_sheet_first(hass: HomeAssistant) -> None:
    """The box that takes the network off the DSO's tariff sheet comes first,
    unticked, and is kept as ticked."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    for user_input in (
        {CONF_POSTCODE: ""},
        {CONF_REGION: REGION_WALLONIA},
        {CONF_SUPPLIER: SUPPLIER_CUSTOM},
        {CONF_CONTRACT: CUSTOM_CONTRACT},
        {CONF_DSO: DSO_ORES},
        {CONF_CUSTOM_PRICE: "8", CONF_CUSTOM_FEE: "60"},
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input)
    assert result["step_id"] == "custom_network"
    schema = result["data_schema"]
    assert schema is not None
    keys = [str(key) for key in schema.schema]
    assert keys[0] == CONF_CUSTOM_NETWORK_FROM_SHEET
    assert schema({key: "1" for key in keys[1:]})[CONF_CUSTOM_NETWORK_FROM_SHEET] is False
    flow: Any = hass.config_entries.flow._progress[result["flow_id"]]
    typed = {key: "1" for key in keys[1:]}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**typed, CONF_CUSTOM_NETWORK_FROM_SHEET: True}
    )
    assert result["step_id"] == "household"
    assert flow._data[CONF_CUSTOM_NETWORK_FROM_SHEET] is True
    assert flow._data[CONF_CUSTOM_T1_FIXED] == 1.0


async def test_the_custom_card_takes_a_decimal_comma(hass: HomeAssistant) -> None:
    """The custom card's figures are copied from a Belgian card, decimal
    comma and all; a figure that is not a number brings the form back as
    typed, the sheet box as ticked."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    for user_input in (
        {CONF_POSTCODE: ""},
        {CONF_REGION: REGION_WALLONIA},
        {CONF_SUPPLIER: SUPPLIER_CUSTOM},
        {CONF_CONTRACT: CUSTOM_CONTRACT},
        {CONF_DSO: DSO_ORES},
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input)
    flow: Any = hass.config_entries.flow._progress[result["flow_id"]]
    typed = {CONF_CUSTOM_PRICE: "8,25 c€", CONF_CUSTOM_FEE: "60"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], typed)
    assert result["step_id"] == "custom_energy"
    assert result["errors"] == {CONF_CUSTOM_PRICE: "invalid_number"}
    schema = result["data_schema"]
    assert schema is not None
    assert {str(key): key.description for key in schema.schema} == {
        **{key: {"suggested_value": value} for key, value in typed.items()},
        CONF_CUSTOM_SUPPLIER: None,
    }
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CUSTOM_PRICE: "8,25", CONF_CUSTOM_FEE: "60"}
    )
    assert result["step_id"] == "custom_network"
    assert flow._data[CONF_CUSTOM_PRICE] == 8.25
    assert flow._data[CONF_CUSTOM_FEE] == 60.0
    schema = result["data_schema"]
    assert schema is not None
    keys = [str(key) for key in schema.schema][1:]
    typed = {key: "1,5" for key in keys}
    typed[CONF_CUSTOM_METERING] = "-1"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**typed, CONF_CUSTOM_NETWORK_FROM_SHEET: True}
    )
    assert result["step_id"] == "custom_network"
    assert result["errors"] == {CONF_CUSTOM_METERING: "invalid_number"}
    schema = result["data_schema"]
    assert schema is not None
    box = next(key for key in schema.schema if key == CONF_CUSTOM_NETWORK_FROM_SHEET)
    assert box.default() is True
    metering = next(key for key in schema.schema if key == CONF_CUSTOM_METERING)
    assert metering.description == {"suggested_value": "-1"}
    assert CONF_CUSTOM_T1_FIXED not in flow._data
    typed[CONF_CUSTOM_METERING] = "12,34"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**typed, CONF_CUSTOM_NETWORK_FROM_SHEET: True}
    )
    assert result["step_id"] == "household"
    assert flow._data[CONF_CUSTOM_T1_FIXED] == 1.5
    assert flow._data[CONF_CUSTOM_METERING] == 12.34


@pytest.mark.parametrize(
    ("stored", "shown"), [(0.000075, "0.000075"), (11.6, "11.6"), (60, "60.0"), (None, None)]
)
def test_a_stored_figure_is_shown_as_the_field_reads_it(stored: Any, shown: str | None) -> None:
    """str() writes 0.000075 as 7.5e-05, which the field would refuse."""
    assert flow_steps._decimal_text(stored) == shown
    if shown is not None:
        assert flow_steps._decimal(shown, 0.0, 100.0) == float(stored)


async def test_the_custom_card_can_name_its_supplier(hass: HomeAssistant) -> None:
    """Asked, not required, kept with the entry and emptied like any field."""

    async def energy_step(result: Any, *answers: dict[str, Any]) -> Any:
        for answer in answers:
            result = await hass.config_entries.options.async_configure(result["flow_id"], answer)
        assert result["step_id"] == "custom_energy"
        return result

    def suggested(result: Any) -> Any:
        field = next(key for key in result["data_schema"].schema if key == CONF_CUSTOM_SUPPLIER)
        return (field.description or {}).get("suggested_value")

    async def finish(result: Any, energy: dict[str, Any]) -> None:
        result = await hass.config_entries.options.async_configure(result["flow_id"], energy)
        assert result["step_id"] == "custom_network"
        typed = {
            str(key): "1"
            for key in result["data_schema"].schema
            if key != CONF_CUSTOM_NETWORK_FROM_SHEET
        }
        result = await hass.config_entries.options.async_configure(result["flow_id"], typed)
        result = await _household_options(hass, result["flow_id"])
        assert result["type"] is FlowResultType.CREATE_ENTRY

    entry = _entry(hass)
    figures = {CONF_CUSTOM_PRICE: "8", CONF_CUSTOM_FEE: "60"}
    settings: tuple[dict[str, Any], ...] = (
        {"next_step_id": "settings"},
        {},
        {CONF_REGION: REGION_WALLONIA},
        {CONF_SUPPLIER: SUPPLIER_CUSTOM},
        {CONF_CONTRACT: CUSTOM_CONTRACT},
        {CONF_DSO: DSO_ORES},
    )
    result = await energy_step(
        await hass.config_entries.options.async_init(entry.entry_id), *settings
    )
    schema = result["data_schema"]
    offered = [option["value"] for option in schema.schema[CONF_CUSTOM_SUPPLIER].config["options"]]
    assert "bolt" in offered
    assert not {SUPPLIER_CUSTOM, SUPPLIER_SOCIAL} & set(offered)
    # Kept on a form shown again for a figure that is none.
    result = await energy_step(
        result, {**figures, CONF_CUSTOM_PRICE: "x", CONF_CUSTOM_SUPPLIER: "bolt"}
    )
    assert suggested(result) == "bolt"
    await finish(result, {**figures, CONF_CUSTOM_SUPPLIER: "bolt"})
    assert entry.data[CONF_CUSTOM_SUPPLIER] == "bolt"
    result = await energy_step(
        await hass.config_entries.options.async_init(entry.entry_id), *settings
    )
    assert suggested(result) == "bolt"
    await finish(result, figures)
    assert CONF_CUSTOM_SUPPLIER not in entry.data
    # One the list no longer has is not put back in the form, which would
    # refuse it.
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_CUSTOM_SUPPLIER: "gone"})
    result = await energy_step(
        await hass.config_entries.options.async_init(entry.entry_id), *settings
    )
    assert suggested(result) is None


async def test_a_custom_entry_s_volume_stays_within_the_tiers_it_types(
    hass: HomeAssistant,
) -> None:
    """The custom card types T1 and T2 only, so a volume past 150 000 kWh,
    which falls in T3, could never be priced; a supplier's card prints T3."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    for user_input in (
        {CONF_POSTCODE: ""},
        {CONF_REGION: REGION_WALLONIA},
        {CONF_SUPPLIER: SUPPLIER_CUSTOM},
        {CONF_CONTRACT: CUSTOM_CONTRACT},
        {CONF_DSO: DSO_ORES},
        {CONF_CUSTOM_PRICE: "8", CONF_CUSTOM_FEE: "60"},
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input)
    schema = result["data_schema"]
    assert schema is not None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {key: "1" for key in schema.schema if key != CONF_CUSTOM_NETWORK_FROM_SHEET},
    )
    assert result["step_id"] == "household"
    schema = result["data_schema"]
    assert schema is not None
    assert schema({CONF_ANNUAL_CONSUMPTION_KWH: 150_000.0})
    with pytest.raises(vol.Invalid):
        schema({CONF_ANNUAL_CONSUMPTION_KWH: 150_001.0})
    flow: Any = hass.config_entries.flow._progress[result["flow_id"]]
    flow._data[CONF_SUPPLIER] = "engie"
    result = await flow.async_step_household()
    assert result["data_schema"]({CONF_ANNUAL_CONSUMPTION_KWH: 200_000.0})


async def test_the_contract_form_folds_the_rarely_needed_fields(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_POSTCODE: ""})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_REGION: REGION_WALLONIA}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SUPPLIER: "engie"}
    )
    schema = result["data_schema"]
    assert schema is not None
    assert list(schema.schema) == [CONF_CONTRACT, CONF_CONTRACT_START_DATE, "advanced"]
    assert schema.schema["advanced"].options == {"collapsed": True}
    assert list(_advanced(schema)) == [
        CONF_TARIFF_CARD_DATE,
        CONF_CONTRACT_END_DATE,
        CONF_YTD_FROM_CONTRACT_START,
        "signed_rate",
    ]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_CONTRACT: "engie_easy_fixed",
            CONF_CONTRACT_START_DATE: "2026-03-01",
            "advanced": {CONF_CONTRACT_END_DATE: "2026-02-01"},
        },
    )
    assert result["errors"] == {"base": "end_before_start"}
    # The form comes back with the section's fields as typed.
    schema = result["data_schema"]
    assert schema is not None
    end = next(key for key in _advanced(schema) if key == CONF_CONTRACT_END_DATE)
    assert end.description == {"suggested_value": "2026-02-01"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_CONTRACT: "engie_easy_fixed",
            CONF_CONTRACT_START_DATE: "2026-03-01",
            "advanced": {CONF_TARIFF_CARD_DATE: "2026-02-10"},
        },
    )
    # The contract's figures are only asked for when the household says so.
    assert result["step_id"] == "dso"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_DSO: DSO_ORES})
    result = await _household(hass, result["flow_id"], "11.4")
    data = result["data"]
    assert data[CONF_TARIFF_CARD_DATE] == "2026-02-10"
    # Nor is a box left unticked kept.
    assert CONF_YTD_FROM_CONTRACT_START not in data
    assert "advanced" not in data
    assert "signed_rate" not in data


_SIGNED = {
    CONF_CONTRACT_START_DATE: "2024-05-01",
    CONF_TARIFF_CARD_DATE: "2024-05-01",
    CONF_CONTRACT_END_DATE: "2027-04-30",
    CONF_YTD_FROM_CONTRACT_START: True,
    CONF_MANUAL_FEE: 50.0,
}


async def _settings_to_contract(
    hass: HomeAssistant, entry: MockConfigEntry, region: str, supplier: str
) -> ConfigFlowResult:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_REGION: region}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SUPPLIER: supplier}
    )
    assert result["step_id"] == "contract"
    return result


def _suggested(result: ConfigFlowResult) -> dict[str, Any]:
    """The contract form's suggested start date and folded fields."""
    schema = result["data_schema"]
    assert schema is not None
    fields = [*schema.schema, *_advanced(schema)]
    return {
        str(key): key.description["suggested_value"]
        for key in fields
        if isinstance(key, vol.Marker)
        and isinstance(key.description, dict)
        and key.description.get("suggested_value") is not None
    }


@pytest.mark.freeze_time("2026-09-15 12:00:00+02:00")
@pytest.mark.parametrize(
    ("region", "supplier"), [(REGION_WALLONIA, "luminus"), (REGION_FLANDERS, "engie")]
)
async def test_another_supplier_or_region_is_offered_none_of_the_old_terms(
    hass: HomeAssistant, region: str, supplier: str
) -> None:
    """Left as shown, the old start date and card month would price the new
    contract on the card of the month the old one was signed: Luminus
    BasicFix at 0,0611 (May 2024) instead of 0,0893 EUR/kWh (October 2026)."""
    entry = _entry(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, **_SIGNED})
    result = await _settings_to_contract(hass, entry, region, supplier)
    assert _suggested(result) == {}
    figures = next(key for key in _advanced(result["data_schema"]) if key == "signed_rate")
    assert figures.default() is False


async def test_the_social_tariff_asks_for_no_figures_and_is_not_quoted(
    hass: HomeAssistant,
) -> None:
    """The CREG sets one price for every protected household: there are no
    signing figures to type, and no household can switch to it."""
    entry = _entry(hass)
    result = await _settings_to_contract(hass, entry, REGION_WALLONIA, SUPPLIER_SOCIAL)
    assert "signed_rate" not in _advanced(result["data_schema"])
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "compare"}
    )
    schema = result["data_schema"]
    assert schema is not None
    supplier = next(key for key in schema.schema if key == CONF_SUPPLIER)
    offered = [o["value"] for o in schema.schema[supplier].config["options"]]
    assert SUPPLIER_SOCIAL not in offered and "engie" in offered


@pytest.mark.freeze_time("2026-09-15 12:00:00+02:00")
async def test_the_same_contract_keeps_its_terms(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, **_SIGNED})
    result = await _settings_to_contract(hass, entry, REGION_WALLONIA, "engie")
    assert _suggested(result) == {
        CONF_CONTRACT_START_DATE: "2024-05-01",
        CONF_TARIFF_CARD_DATE: "2024-05-01",
        CONF_CONTRACT_END_DATE: "2027-04-30",
    }


@pytest.mark.freeze_time("2026-09-15 12:00:00+02:00")
@pytest.mark.parametrize(
    ("start", "kept"),
    [
        ("2024-05-01", {}),
        (
            "2026-01-01",
            {CONF_CONTRACT_START_DATE: "2026-01-01", CONF_YTD_FROM_CONTRACT_START: True},
        ),
    ],
)
async def test_another_product_of_the_same_supplier_leaves_the_old_terms_out(
    hass: HomeAssistant, start: str, kept: dict[str, Any]
) -> None:
    """Submitted as the form shows them, Engie Flow's dates would price Easy
    Fixed on the card of May 2024. A date typed anew is the new product's,
    such as 1 January for a product the supplier moved the household to,
    and the box counting the year from the start goes with it."""
    entry = _entry(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, **_SIGNED})
    result = await _settings_to_contract(hass, entry, REGION_WALLONIA, "engie")
    shown = _suggested(result)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_CONTRACT: "engie_easy_fixed",
            CONF_CONTRACT_START_DATE: start,
            "advanced": {
                CONF_TARIFF_CARD_DATE: shown[CONF_TARIFF_CARD_DATE],
                CONF_CONTRACT_END_DATE: shown[CONF_CONTRACT_END_DATE],
                CONF_YTD_FROM_CONTRACT_START: True,
                "signed_rate": True,
            },
        },
    )
    # The figures typed for Engie Flow are not offered for Easy Fixed.
    assert result["step_id"] == "signed_rate"
    schema = result["data_schema"]
    assert schema is not None
    assert all(key.description["suggested_value"] is None for key in schema.schema)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_DSO: DSO_ORES}
    )
    result = await _household_options(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    terms = (*_SIGNED, CONF_CONTRACT_START_DATE)
    assert entry.data[CONF_CONTRACT] == "engie_easy_fixed"
    assert {key: entry.data[key] for key in terms if key in entry.data} == kept


@pytest.mark.freeze_time("2026-09-15 12:00:00+02:00")
@pytest.mark.parametrize(("switched", "kept"), [("2026-06-01", True), ("2025-06-01", False)])
async def test_correcting_a_switch_s_supplier_keeps_its_day(
    hass: HomeAssistant, switched: str, kept: bool
) -> None:
    """The switch step set the start date to the switch day for whichever
    contract follows; one from an earlier year is a settled change, and a
    move away from the contract after it is a new contract."""
    entry = _entry(hass)
    data = record_switch(dict(entry.data), date.fromisoformat(switched))
    hass.config_entries.async_update_entry(entry, data=data)
    result = await _settings_to_contract(hass, entry, REGION_WALLONIA, "luminus")
    assert _suggested(result) == ({CONF_CONTRACT_START_DATE: switched} if kept else {})


@pytest.mark.freeze_time("2027-01-05 12:00:00+01:00")
@pytest.mark.parametrize("held", [None, False, True])
async def test_settings_saved_as_shown_the_year_after_a_change_stay_the_same(
    hass: HomeAssistant, held: bool | None
) -> None:
    """The change took the box counting the year from the contract's start
    out of the form, and January puts it back. Stored unticked it was an
    edit of the settings, and the check that settles December's price began
    again in February. One the entry holds, unticked too, stays as it is."""
    entry = _entry(hass)
    data = record_switch(dict(entry.data), date(2026, 11, 1))
    data |= {CONF_SUPPLIER: "engie", CONF_CONTRACT: "engie_easy_fixed"}
    if held is not None:
        data[CONF_YTD_FROM_CONTRACT_START] = held
    hass.config_entries.async_update_entry(entry, data=data)
    result = await _settings_to_contract(hass, entry, REGION_WALLONIA, "engie")
    assert CONF_YTD_FROM_CONTRACT_START in _advanced(result["data_schema"])
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_CONTRACT: "engie_easy_fixed",
            CONF_CONTRACT_START_DATE: "2026-11-01",
            # The page sends a box it shows, ticked or not.
            "advanced": {CONF_YTD_FROM_CONTRACT_START: bool(held)},
        },
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_DSO: DSO_ORES}
    )
    result = await _household_options(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data.get(CONF_YTD_FROM_CONTRACT_START) is held


@pytest.mark.parametrize("held", [None, False, True])
async def test_custom_settings_saved_as_shown_stay_the_same(
    hass: HomeAssistant, held: bool | None
) -> None:
    """The box taking the network off the operator's sheet came on 6 November
    2026: an entry from before it, saved as shown, stored it unticked, an
    edit that starts the check of the past months' prices again."""
    entry = _entry(hass)
    energy = {CONF_CUSTOM_PRICE: 8.0, CONF_CUSTOM_FEE: 60.0}
    network = {
        CONF_CUSTOM_T1_FIXED: 15.0,
        CONF_CUSTOM_T1_PROP: 2.0,
        CONF_CUSTOM_T2_FIXED: 80.0,
        CONF_CUSTOM_T2_PROP: 1.0,
        CONF_CUSTOM_TRANSPORT: 0.165,
        CONF_CUSTOM_METERING: 0.0,
        CONF_CUSTOM_EXCISE_LOW: 1.09286,
        CONF_CUSTOM_EXCISE_HIGH: 1.09286,
    }
    data = {**entry.data, CONF_SUPPLIER: SUPPLIER_CUSTOM, CONF_CONTRACT: CUSTOM_CONTRACT}
    data |= {**energy, **network, CONF_DAILY_COMPARE: False}
    if held is not None:
        data[CONF_CUSTOM_NETWORK_FROM_SHEET] = held
    hass.config_entries.async_update_entry(entry, data=data)
    result = await _settings_to_contract(hass, entry, REGION_WALLONIA, SUPPLIER_CUSTOM)
    for user_input in (
        {CONF_CONTRACT: CUSTOM_CONTRACT},
        {CONF_DSO: DSO_ORES},
        {key: str(value) for key, value in energy.items()},
        # The page sends the box it shows, ticked or not.
        {
            **{key: str(value) for key, value in network.items()},
            CONF_CUSTOM_NETWORK_FROM_SHEET: bool(held),
        },
    ):
        result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    result = await _household_options(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(entry.data) == data


async def test_settings_unfold_the_figures_the_entry_holds(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_TARIFF_CARD_DATE: "2026-02-10", CONF_MANUAL_FEE: 50.0}
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_REGION: REGION_WALLONIA}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SUPPLIER: "engie"}
    )
    schema = result["data_schema"]
    assert schema is not None
    assert schema.schema["advanced"].options == {"collapsed": False}
    advanced = _advanced(schema)
    card_month = next(key for key in advanced if key == CONF_TARIFF_CARD_DATE)
    assert card_month.description == {"suggested_value": "2026-02-10"}
    figures = next(key for key in advanced if key == "signed_rate")
    assert figures.default() is True
    # Turned off, the typed figures go.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_CONTRACT: "engie_flow",
            "advanced": {CONF_TARIFF_CARD_DATE: "2026-02-10", "signed_rate": False},
        },
    )
    assert result["step_id"] == "dso"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_DSO: DSO_ORES}
    )
    result = await _household_options(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert CONF_MANUAL_FEE not in entry.data
    assert entry.data[CONF_TARIFF_CARD_DATE] == "2026-02-10"


async def test_typed_figures_alone_unfold_the_section(hass: HomeAssistant) -> None:
    """A fee typed as 0 is a figure all the same: the section that holds
    the switch for it is shown open."""
    entry = _entry(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_MANUAL_FEE: 0.0})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    for user_input in (
        {"next_step_id": "settings"},
        {},
        {CONF_REGION: REGION_WALLONIA},
        {CONF_SUPPLIER: "engie"},
    ):
        result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    schema = result["data_schema"]
    assert schema is not None
    assert schema.schema["advanced"].options == {"collapsed": False}


@pytest.mark.parametrize(
    ("held", "folded"),
    [
        ({CONF_TARIFF_CARD_DATE: "2026-02-10"}, False),
        ({CONF_CONTRACT_END_DATE: "2027-03-01"}, False),
        ({CONF_CONTRACT_START_DATE: "2026-03-01", CONF_YTD_FROM_CONTRACT_START: True}, False),
        # The start date is not in the section.
        ({CONF_CONTRACT_START_DATE: "2026-03-01"}, True),
    ],
)
async def test_settings_unfold_the_section_for_what_it_holds(
    hass: HomeAssistant, held: dict[str, Any], folded: bool
) -> None:
    entry = _entry(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, **held})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    for user_input in (
        {"next_step_id": "settings"},
        {},
        {CONF_REGION: REGION_WALLONIA},
        {CONF_SUPPLIER: "engie"},
    ):
        result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    schema = result["data_schema"]
    assert schema is not None
    assert schema.schema["advanced"].options == {"collapsed": folded}
    # Each date the section holds is offered again, so saving keeps it.
    for key in (CONF_TARIFF_CARD_DATE, CONF_CONTRACT_END_DATE):
        if key in held:
            field = next(k for k in _advanced(schema) if k == key)
            assert field.description == {"suggested_value": held[key]}


def _serialized(schema: Any) -> Any:
    """The schema as Home Assistant's flow API hands it to the frontend:
    probatio's field list from 2026.11, voluptuous_serialize's before."""
    try:
        from probatio import to_field_list  # type: ignore[import-not-found,unused-ignore]
    except ImportError:
        import voluptuous_serialize

        return voluptuous_serialize.convert(schema, custom_serializer=cv.custom_serializer)
    return to_field_list(schema, custom_serializer=cv.custom_serializer)


def _initial_form_data(fields: list[dict[str, Any]]) -> dict[str, Any]:
    """What the frontend fills a form with before the user touches it
    (computeInitialHaFormData): a field's suggested value, else its
    default, else a section's own fields."""
    data: dict[str, Any] = {}
    for field in fields:
        suggested = (field.get("description") or {}).get("suggested_value")
        if suggested is not None:
            data[field["name"]] = suggested
        elif "default" in field:
            data[field["name"]] = field["default"]
        elif field.get("type") == "expandable":
            inner = _initial_form_data(field["schema"])
            if field["required"] or inner:
                data[field["name"]] = inner
        else:
            assert not field["required"], field
    return data


async def test_settings_saved_unchanged_keep_the_folded_dates(hass: HomeAssistant) -> None:
    """The contract form as HA sends it to the frontend: a section given a
    default would be filled with it alone, and the dates it holds would go
    on saving."""
    held = {
        CONF_CONTRACT_START_DATE: "2026-03-01",
        CONF_TARIFF_CARD_DATE: "2026-02-10",
        CONF_CONTRACT_END_DATE: "2027-02-28",
    }
    entry = _entry(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, **held})
    result = await _settings_to_contract(hass, entry, REGION_WALLONIA, "engie")
    fields = _serialized(result["data_schema"])
    assert isinstance(fields, list)
    section = next(field for field in fields if field["name"] == "advanced")
    assert "default" not in section
    shown = {
        field["name"]: field["description"]["suggested_value"]
        for field in section["schema"]
        if "description" in field
    }
    assert shown == {CONF_TARIFF_CARD_DATE: "2026-02-10", CONF_CONTRACT_END_DATE: "2027-02-28"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], _initial_form_data(fields)
    )
    assert result["step_id"] == "dso"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_DSO: DSO_ORES}
    )
    result = await _household_options(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert {key: entry.data.get(key) for key in held} == held


async def test_a_box_removes_the_folded_dates(hass: HomeAssistant) -> None:
    """The frontend's date fields cannot be emptied: the box offered with a
    date stored removes the start, tariff card and end dates, and is not
    stored."""
    entry = _entry(hass)
    result = await _settings_to_contract(hass, entry, REGION_WALLONIA, "engie")
    assert "remove_dates" not in _advanced(result["data_schema"])
    hass.config_entries.options.async_abort(result["flow_id"])
    # A start date alone is enough to offer it.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_CONTRACT_START_DATE: "2026-03-01"}
    )
    result = await _settings_to_contract(hass, entry, REGION_WALLONIA, "engie")
    assert "remove_dates" in _advanced(result["data_schema"])
    hass.config_entries.options.async_abort(result["flow_id"])
    held = {
        CONF_CONTRACT_START_DATE: "2026-03-01",
        CONF_TARIFF_CARD_DATE: "2026-02-10",
        CONF_CONTRACT_END_DATE: "2027-02-28",
    }
    hass.config_entries.async_update_entry(entry, data={**entry.data, **held})
    result = await _settings_to_contract(hass, entry, REGION_WALLONIA, "engie")
    assert "remove_dates" in _advanced(result["data_schema"])
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_CONTRACT: "engie_flow",
            CONF_CONTRACT_START_DATE: "2026-03-01",
            "advanced": {
                CONF_TARIFF_CARD_DATE: "2026-02-10",
                CONF_CONTRACT_END_DATE: "2027-02-28",
                "remove_dates": True,
            },
        },
    )
    assert result["step_id"] == "dso"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_DSO: DSO_ORES}
    )
    result = await _household_options(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert CONF_CONTRACT_START_DATE not in entry.data
    assert CONF_TARIFF_CARD_DATE not in entry.data
    assert CONF_CONTRACT_END_DATE not in entry.data
    assert "remove_dates" not in entry.data


async def test_figures_left_from_another_supplier_do_not_unfold_a_custom_entry(
    hass: HomeAssistant,
) -> None:
    """An entry with a typed fee moved to the custom supplier: there is no
    switch for the fee in its section, so the section stays folded and the
    fee goes."""
    entry = _entry(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_MANUAL_FEE: 50.0})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    for user_input in (
        {"next_step_id": "settings"},
        {},
        {CONF_REGION: REGION_WALLONIA},
        {CONF_SUPPLIER: SUPPLIER_CUSTOM},
    ):
        result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    schema = result["data_schema"]
    assert schema is not None
    assert schema.schema["advanced"].options == {"collapsed": True}
    assert "signed_rate" not in _advanced(schema)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_CONTRACT: CUSTOM_CONTRACT}
    )
    assert result["step_id"] == "dso"


async def test_a_postcode_partly_on_an_unpriced_network_is_warned_about(
    hass: HomeAssistant,
) -> None:
    """Baarle-Hertog: only Zondereigen is on Fluvius Kempen, the rest on the
    Dutch network of Enexis."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_POSTCODE: "2387"}
    )
    assert result["step_id"] == "unpriced_network"
    assert result["description_placeholders"] == {
        "postcode": "2387",
        "operators": "Enexis",
        "dsos": "Fluvius Kempen",
    }
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "supplier"


async def test_an_unknown_postcode_is_refused(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_POSTCODE: "0042"}
    )
    assert result["step_id"] == "postcode"
    assert result["errors"] == {CONF_POSTCODE: "unknown_postcode"}


def _postcode_without_gas() -> str:
    for code in sorted(postcodes.POSTCODES):
        match = postcodes.resolve(code)
        if match is not None and not match.dsos:
            return code
    raise AssertionError("every postcode has a gas network")


async def test_a_postcode_without_gas_can_be_cleared_for_the_region(hass: HomeAssistant) -> None:
    """The error says to clear the postcode, and a cleared field is sent as
    nothing at all: it must lead to the region, not back to the error."""
    code = _postcode_without_gas()
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_POSTCODE: code}
    )
    assert result["errors"] == {CONF_POSTCODE: "no_gas_network"}
    schema = result["data_schema"]
    assert schema is not None
    [field] = schema.schema
    assert field.description == {"suggested_value": code}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "region"


async def test_options_clearing_the_postcode_leads_to_the_region(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_POSTCODE: _walloon_ores_postcode()}
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    assert result["step_id"] == "postcode"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["step_id"] == "region"


async def test_atrias_down_falls_back_to_the_factor(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_POSTCODE: ""})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_REGION: REGION_WALLONIA}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SUPPLIER: "engie"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CONTRACT: "engie_flow"}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_DSO: DSO_ORES})
    with patch(
        "custom_components.be_gas_prices.flow_steps._stations",
        AsyncMock(side_effect=calorific.CalorificError("HTTP 503")),
    ):
        result = await _household(hass, result["flow_id"], None)
    assert result["step_id"] == "factor"
    assert result["errors"] == {"base": "stations_unavailable"}


async def test_the_station_list_covers_atrias_two_latest_months(hass: HomeAssistant) -> None:
    """A station listed at 0 in August, out of use that month only, can
    still be picked from July's value."""
    july, august = STATIONS[0], STATIONS[1]
    files: dict[str, Any] = {
        "GCV202607.txt": {july: 11.5, august: 11.4},
        "GCV202608.txt": {august: 11.3},
    }

    async def fetch_month(_session: Any, _context: Any, _key: Any, path: str) -> Any:
        if files[path] is None:
            raise calorific.CalorificError("calorific value file has a bad value 'n/a'")
        return files[path]

    with (
        patch.object(calorific, "build_ssl_context", lambda: None),
        patch.object(calorific, "subscription_key", AsyncMock(return_value="k")),
        patch.object(
            calorific,
            "list_months",
            AsyncMock(
                return_value={
                    "2026-06": "GCV202606.txt",
                    "2026-07": "GCV202607.txt",
                    "2026-08": "GCV202608.txt",
                }
            ),
        ),
        patch.object(calorific, "fetch_month", fetch_month),
    ):
        stations = await flow_steps._stations(hass)
        assert {station.ean for station in stations} == {july.ean, august.ean}
        # Either month unreadable: the other's list all the same.
        files["GCV202607.txt"] = None
        stations = await flow_steps._stations(hass)
        assert {station.ean for station in stations} == {august.ean}
        files["GCV202607.txt"] = {july: 11.5, august: 11.4}
        files["GCV202608.txt"] = None
        stations = await flow_steps._stations(hass)
        assert {station.ean for station in stations} == {july.ean, august.ean}
        # Neither: Atrias cannot be read.
        files["GCV202607.txt"] = None
        with pytest.raises(calorific.CalorificError):
            await flow_steps._stations(hass)


async def test_a_station_out_of_the_list_is_kept_on_offer(hass: HomeAssistant) -> None:
    """An entry's station Atrias listed at 0 lately: its settings save with
    it rather than asking for another one."""
    entry = _entry(hass)
    data = {k: v for k, v in entry.data.items() if k != CONF_CONVERSION_FACTOR}
    hass.config_entries.async_update_entry(
        entry, data={**data, CONF_CONVERSION_MODE: CONVERSION_STATION, CONF_STATION: "5414"}
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    with patch(
        "custom_components.be_gas_prices.flow_steps._stations", AsyncMock(return_value=STATIONS)
    ):
        for user_input in (
            {"next_step_id": "settings"},
            {},
            {CONF_REGION: REGION_WALLONIA},
            {CONF_SUPPLIER: "engie"},
            {CONF_CONTRACT: "engie_flow"},
            {CONF_DSO: DSO_ORES},
        ):
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], user_input
            )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_ANNUAL_CONSUMPTION_KWH: 15000,
                CONF_CARD_ARCHIVE: False,
                CONF_DAILY_COMPARE: False,
            },
        )
        assert result["step_id"] == "station"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_STATION: "5414"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_STATION] == "5414"


async def test_atrias_down_keeps_the_station_an_entry_names(hass: HomeAssistant) -> None:
    """Editing the settings of an entry on a station while Atrias is down:
    the station it has is kept rather than the edit being held up."""
    entry = _entry(hass)
    data = {k: v for k, v in entry.data.items() if k != CONF_CONVERSION_FACTOR}
    hass.config_entries.async_update_entry(
        entry,
        data={**data, CONF_CONVERSION_MODE: CONVERSION_STATION, CONF_STATION: STATIONS[0].ean},
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    with patch(
        "custom_components.be_gas_prices.flow_steps._stations",
        AsyncMock(side_effect=calorific.CalorificError("HTTP 503")),
    ):
        for user_input in (
            {"next_step_id": "settings"},
            {},
            {CONF_REGION: REGION_WALLONIA},
            {CONF_SUPPLIER: "engie"},
            {CONF_CONTRACT: "engie_flow"},
            {CONF_DSO: DSO_ORES},
        ):
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], user_input
            )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_ANNUAL_CONSUMPTION_KWH: 15000,
                CONF_CARD_ARCHIVE: False,
                CONF_DAILY_COMPARE: False,
            },
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_STATION] == STATIONS[0].ean
    assert entry.data[CONF_CONVERSION_MODE] == CONVERSION_STATION
    assert entry.data[CONF_ANNUAL_CONSUMPTION_KWH] == 15000


async def test_an_empty_factor_picks_the_station_instead(hass: HomeAssistant) -> None:
    """A household with no bill at hand leaves the factor empty and picks its
    reception station."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_POSTCODE: ""})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_REGION: REGION_WALLONIA}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SUPPLIER: "engie"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CONTRACT: "engie_flow"}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_DSO: DSO_ORES})
    with patch(
        "custom_components.be_gas_prices.flow_steps._stations", AsyncMock(return_value=STATIONS)
    ):
        result = await _household(hass, result["flow_id"], None)
        assert result["step_id"] == "station"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_STATION: STATIONS[0].ean}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert data[CONF_CONVERSION_MODE] == CONVERSION_STATION
    assert data[CONF_STATION] == STATIONS[0].ean
    assert CONF_CONVERSION_FACTOR not in data


async def test_a_cleared_factor_is_not_offered_again(hass: HomeAssistant) -> None:
    """The settings of an entry on its bill's factor: the user clears it for
    a station while Atrias is down, and the factor form comes back empty."""
    entry = _entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    for user_input in (
        {"next_step_id": "settings"},
        {},
        {CONF_REGION: REGION_WALLONIA},
        {CONF_SUPPLIER: "engie"},
        {CONF_CONTRACT: "engie_flow"},
        {CONF_DSO: DSO_ORES},
    ):
        result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    with patch(
        "custom_components.be_gas_prices.flow_steps._stations",
        AsyncMock(side_effect=calorific.CalorificError("HTTP 503")),
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_ANNUAL_CONSUMPTION_KWH: 17000,
                CONF_CARD_ARCHIVE: False,
                CONF_DAILY_COMPARE: False,
            },
        )
    assert result["step_id"] == "factor"
    assert result["errors"] == {"base": "stations_unavailable"}
    schema = result["data_schema"]
    assert schema is not None
    factor = next(key for key in schema.schema if key == CONF_CONVERSION_FACTOR)
    assert (factor.description or {}).get("suggested_value") is None
    # The factor form reads the comma a bill prints, and refuses a typo.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_CONVERSION_FACTOR: "11.6.1"}
    )
    assert result["step_id"] == "factor"
    assert result["errors"] == {CONF_CONVERSION_FACTOR: "invalid_factor"}
    schema = result["data_schema"]
    assert schema is not None
    factor = next(key for key in schema.schema if key == CONF_CONVERSION_FACTOR)
    assert factor.description == {"suggested_value": "11.6.1"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_CONVERSION_FACTOR: " 11,6 "}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_CONVERSION_FACTOR] == 11.6
    assert entry.data[CONF_CONVERSION_MODE] == CONVERSION_MANUAL


async def _settings_household(hass: HomeAssistant, entry: MockConfigEntry) -> ConfigFlowResult:
    """The settings of ``entry`` walked up to its household form."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    for user_input in (
        {"next_step_id": "settings"},
        {},
        {CONF_REGION: REGION_WALLONIA},
        {CONF_SUPPLIER: "engie"},
        {CONF_CONTRACT: "engie_flow"},
        {CONF_DSO: DSO_ORES},
    ):
        result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    assert result["step_id"] == "household"
    return result


@pytest.mark.parametrize(("typed", "factor"), [("11,6", 11.6), ("11.6", 11.6), ("9", 9.0)])
async def test_the_factor_takes_a_decimal_comma(
    hass: HomeAssistant, typed: str, factor: float
) -> None:
    """Belgian bills print the factor with a decimal comma: the household
    form reads it as well as a point."""
    entry = _entry(hass)
    result = await _settings_household(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_ANNUAL_CONSUMPTION_KWH: 17000,
            CONF_CONVERSION_FACTOR: typed,
            CONF_CARD_ARCHIVE: False,
            CONF_DAILY_COMPARE: False,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_CONVERSION_FACTOR] == factor


@pytest.mark.parametrize(
    "typed", ["11,6 kWh", "116", "8,9", "13,01", "nan", "1e1", "1_1.6", "+11", "11,6,0", "11,"]
)
async def test_a_factor_that_is_not_one_comes_back(hass: HomeAssistant, typed: str) -> None:
    """Text, a dropped comma or a value off the bills' range: the form
    comes back with it as typed, and the entry keeps its factor."""
    entry = _entry(hass)
    result = await _settings_household(hass, entry)
    user_input = {
        CONF_ANNUAL_CONSUMPTION_KWH: 12000,
        CONF_CONVERSION_FACTOR: typed,
        CONF_CARD_ARCHIVE: False,
        CONF_DAILY_COMPARE: False,
    }
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    assert result["step_id"] == "household"
    assert result["errors"] == {CONF_CONVERSION_FACTOR: "invalid_factor"}
    schema = result["data_schema"]
    assert schema is not None
    factor = next(key for key in schema.schema if key == CONF_CONVERSION_FACTOR)
    assert factor.description == {"suggested_value": typed}
    # The rest of the form is kept as entered.
    volume = next(key for key in schema.schema if key == CONF_ANNUAL_CONSUMPTION_KWH)
    assert volume.default() == 12000
    assert entry.data[CONF_CONVERSION_FACTOR] == 11.5
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**user_input, CONF_CONVERSION_FACTOR: "11,6"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_CONVERSION_FACTOR] == 11.6
    assert entry.data[CONF_ANNUAL_CONSUMPTION_KWH] == 12000


@pytest.mark.parametrize(
    ("volume", "error"),
    [
        ("nan", "invalid_number"),
        ("NaN", "invalid_number"),
        (float("nan"), "invalid_number"),
        (11.28, "volume_too_small"),
        (99.9, "volume_too_small"),
        (0, "volume_too_small"),
    ],
)
async def test_a_yearly_volume_that_is_no_number_comes_back(
    hass: HomeAssistant, volume: str | float, error: str
) -> None:
    """The number field holds a value to its bounds, which a NaN passes. The
    frontend sends none, a script calling the flow may: the volume was
    stored as NaN, and four sensors then failed to be added. The field also
    reads a Belgian thousands dot as a decimal point: 11.280 kWh comes as
    11.28, under any household's volume."""
    entry = _entry(hass)
    result = await _settings_household(hass, entry)
    user_input = {
        CONF_ANNUAL_CONSUMPTION_KWH: volume,
        CONF_CONVERSION_FACTOR: "11,6",
        CONF_CARD_ARCHIVE: False,
        CONF_DAILY_COMPARE: False,
    }
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    assert result["step_id"] == "household"
    assert result["errors"] == {CONF_ANNUAL_CONSUMPTION_KWH: error}
    schema = result["data_schema"]
    assert schema is not None
    # The entry's own volume is shown again, the rest as entered.
    shown = next(key for key in schema.schema if key == CONF_ANNUAL_CONSUMPTION_KWH)
    assert shown.default() == 17000.0
    factor = next(key for key in schema.schema if key == CONF_CONVERSION_FACTOR)
    assert factor.description == {"suggested_value": "11.6"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**user_input, CONF_ANNUAL_CONSUMPTION_KWH: 100}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_ANNUAL_CONSUMPTION_KWH] == 100


@pytest.mark.parametrize(
    ("volume", "error"), [("nan", "invalid_number"), (11.28, "volume_too_small")]
)
async def test_a_new_entry_is_not_created_on_a_volume_that_is_no_number(
    hass: HomeAssistant, volume: str | float, error: str
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    for user_input in (
        {CONF_POSTCODE: ""},
        {CONF_REGION: REGION_WALLONIA},
        {CONF_SUPPLIER: "engie"},
        {CONF_CONTRACT: "engie_flow"},
        {CONF_DSO: DSO_ORES},
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input)
    assert result["step_id"] == "household"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_ANNUAL_CONSUMPTION_KWH: volume,
            CONF_CONVERSION_FACTOR: "11,6",
            CONF_CARD_ARCHIVE: False,
            CONF_DAILY_COMPARE: False,
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "household"
    assert result["errors"] == {CONF_ANNUAL_CONSUMPTION_KWH: error}


def _entry(hass: HomeAssistant) -> MockConfigEntry:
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
        },
    )
    entry.add_to_hass(hass)
    return entry


async def test_an_images_only_supplier_needs_the_card_archive(hass: HomeAssistant) -> None:
    """Ecofix's cards are page images: without the archive's reading the
    entry could not be priced, so the option cannot be off."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_POSTCODE: ""})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_REGION: REGION_WALLONIA}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SUPPLIER: "ecofix"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CONTRACT: "ecofix_flexy"}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_DSO: DSO_ORES})
    result = await _household(hass, result["flow_id"], "11.4")
    assert result["step_id"] == "household"
    assert result["errors"] == {CONF_CARD_ARCHIVE: "card_archive_needed"}
    # The form comes back with the factor as typed.
    schema = result["data_schema"]
    assert schema is not None
    factor = next(key for key in schema.schema if key == CONF_CONVERSION_FACTOR)
    assert factor.description == {"suggested_value": "11.4"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_ANNUAL_CONSUMPTION_KWH: 12000,
            CONF_CONVERSION_FACTOR: "11.4",
            CONF_CARD_ARCHIVE: True,
            CONF_DAILY_COMPARE: False,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_the_archive_error_keeps_a_cleared_meter_cleared(hass: HomeAssistant) -> None:
    """In the settings of an Ecofix entry the user clears its meter and
    leaves the archive off: the form comes back without the old meter."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Ecofix Flexy",
        data={
            CONF_REGION: REGION_WALLONIA,
            CONF_DSO: DSO_ORES,
            CONF_SUPPLIER: "ecofix",
            CONF_CONTRACT: "ecofix_flexy",
            CONF_ANNUAL_CONSUMPTION_KWH: 12000.0,
            CONF_CONVERSION_MODE: CONVERSION_MANUAL,
            CONF_CONVERSION_FACTOR: 11.5,
            CONF_CARD_ARCHIVE: True,
            CONF_GAS_METER: "sensor.old_meter",
        },
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    for user_input in (
        {"next_step_id": "settings"},
        {},
        {CONF_REGION: REGION_WALLONIA},
        {CONF_SUPPLIER: "ecofix"},
        {CONF_CONTRACT: "ecofix_flexy"},
        {CONF_DSO: DSO_ORES},
    ):
        result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    result = await _household_options(hass, result["flow_id"])
    assert result["errors"] == {CONF_CARD_ARCHIVE: "card_archive_needed"}
    schema = result["data_schema"]
    assert schema is not None
    meter = next(key for key in schema.schema if key == CONF_GAS_METER)
    assert (meter.description or {}).get("suggested_value") is None


@pytest.mark.freeze_time("2026-09-15 12:00:00+02:00")
@pytest.mark.parametrize(("until", "refused"), [("2026-05-31", True), ("2025-12-31", False)])
async def test_an_earlier_images_only_contract_needs_the_card_archive(
    hass: HomeAssistant, until: str, refused: bool
) -> None:
    """The entry left Ecofix: its days of this year are priced on the
    archive's reading, so the option cannot be off. One that ended last
    year prices nothing this year and does not hold it on."""
    entry = _entry(hass)
    earlier = {
        CONF_SUPPLIER: "ecofix",
        CONF_CONTRACT: "ecofix_flexy",
        CONF_REGION: REGION_WALLONIA,
        CONF_DSO: DSO_ORES,
        "until": until,
    }
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_PREVIOUS_CONTRACTS: [earlier]}
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    for user_input in (
        {"next_step_id": "settings"},
        {},
        {CONF_REGION: REGION_WALLONIA},
        {CONF_SUPPLIER: "engie"},
        {CONF_CONTRACT: "engie_flow"},
        {CONF_DSO: DSO_ORES},
    ):
        result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    result = await _household_options(hass, result["flow_id"])
    if refused:
        assert result["errors"] == {CONF_CARD_ARCHIVE: "card_archive_needed"}
    else:
        assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_options_compare_quotes_both_contracts(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    own = Quote("engie", "engie_flow", "Engie Flow", 1500.0, 0.08, 190.0, True, True)
    other = Quote(
        "engie", "engie_easy_fixed", "Engie Easy Fixe", 1450.0, 0.077, 200.0, False, False
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "compare"}
    )
    # The custom supplier has no card to quote, so it is not offered.
    schema = result["data_schema"]
    assert schema is not None
    offered = [o["value"] for o in schema.schema[CONF_SUPPLIER].config["options"]]
    assert "engie" in offered and SUPPLIER_CUSTOM not in offered
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SUPPLIER: "engie"}
    )
    assert result["step_id"] == "compare_contract"
    with patch(
        "custom_components.be_gas_prices.config_flow.quote_contract",
        AsyncMock(side_effect=[other, own]),
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_CONTRACT: "engie_easy_fixed"}
        )
    assert result["step_id"] == "compare_result"
    placeholders = result["description_placeholders"]
    assert placeholders is not None
    # Numbered cheapest first, as the ranking is.
    assert placeholders["table"].splitlines()[2:] == [
        "| 1 | Engie Easy Fixe | 1,450.00 | -50.00 | 0.0770 |",
        "| 2 | **Engie Flow ~** | 1,500.00 | +0.00 | 0.0800 |",
    ]
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "compare_done"
    assert entry.data[CONF_CONTRACT] == "engie_flow"


async def test_options_compare_offers_no_supplier_with_nothing_sold_in_the_region(
    hass: HomeAssistant,
) -> None:
    """EnergyVision sells only Goedkope stroom - Gas in Brussels, to be
    withdrawn there on 31 December 2026: once it is, a Brussels household is
    not offered EnergyVision to compare with, as it would have no contract
    to pick."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Engie Flow",
        data={
            CONF_REGION: REGION_BRUSSELS,
            CONF_DSO: DSO_SIBELGA,
            CONF_SUPPLIER: "engie",
            CONF_CONTRACT: "engie_flow",
            CONF_ANNUAL_CONSUMPTION_KWH: 17000.0,
            CONF_CONVERSION_MODE: CONVERSION_MANUAL,
            CONF_CONVERSION_FACTOR: 11.5,
            CONF_CARD_ARCHIVE: False,
        },
    )
    entry.add_to_hass(hass)
    energyvision = EXTRACTORS["energyvision"]
    left = energyvision_left_brussels()
    for extractor, offered_here in ((energyvision, True), (left, False)):
        with patch.dict(EXTRACTORS, {extractor.id: extractor}):
            result = await hass.config_entries.options.async_init(entry.entry_id)
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], {"next_step_id": "compare"}
            )
        schema = result["data_schema"]
        assert schema is not None
        offered = [o["value"] for o in schema.schema[CONF_SUPPLIER].config["options"]]
        assert "engie" in offered
        assert ("energyvision" in offered) is offered_here
        hass.config_entries.options.async_abort(result["flow_id"])


async def test_options_compare_the_own_contract_quotes_it_once(hass: HomeAssistant) -> None:
    """Picking the household's own contract shows it once, on the card it holds,
    rather than beside a second quote on the card of the month."""
    entry = _entry(hass)
    own = Quote("engie", "engie_flow", "Engie Flow", 1500.0, 0.08, 190.0, True, True)
    quoted = AsyncMock(return_value=own)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "compare"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SUPPLIER: "engie"}
    )
    with patch("custom_components.be_gas_prices.config_flow.quote_contract", quoted):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_CONTRACT: "engie_flow"}
        )
    assert quoted.await_count == 1
    placeholders = result["description_placeholders"]
    assert placeholders is not None
    rows = [line for line in placeholders["table"].splitlines() if "Engie Flow" in line]
    assert rows == ["| 1 | **Engie Flow ~** | 1,500.00 | +0.00 | 0.0800 |"]


async def test_options_compare_quotes_the_own_contract_on_its_own_waiver(
    hass: HomeAssistant,
) -> None:
    """The household's contract is quoted on the card the entry holds and on
    the days its own contract pays no supplier fee, not as a new customer
    signing on that card."""
    entry = _entry(hass)
    card = engie.parse_snapshot(
        "engie_flow", REGION_WALLONIA, fixture_text("engie", "G_FLOW_R_GREY_C_I_24_W_F_202609.pdf")
    )
    window = (date(2026, 9, 10), date(2027, 9, 10))
    held = OwnContract(engie.EXTRACTOR, "engie_flow", card, fee_waived=window)
    entry.runtime_data = SimpleNamespace(own_contract=lambda: held)
    own = Quote("engie", "engie_flow", "Engie Flow", 1500.0, 0.08, 140.93, True, True)
    quoted = AsyncMock(return_value=own)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "compare"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SUPPLIER: "engie"}
    )
    with patch("custom_components.be_gas_prices.config_flow.quote_contract", quoted):
        await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_CONTRACT: "engie_flow"}
        )
    assert quoted.await_count == 1
    assert quoted.call_args.kwargs["card"] is card
    assert quoted.call_args.kwargs["fee_waived"] == window


async def test_compare_all_ranks_a_custom_household_s_own_card(hass: HomeAssistant) -> None:
    """The typed card is handed to the ranking, so the household's own
    contract is in the table, in bold."""
    data = {
        CONF_REGION: REGION_WALLONIA,
        CONF_DSO: DSO_ORES,
        CONF_SUPPLIER: SUPPLIER_CUSTOM,
        CONF_CONTRACT: CUSTOM_CONTRACT,
        CONF_ANNUAL_CONSUMPTION_KWH: 17000.0,
        CONF_CONVERSION_MODE: CONVERSION_MANUAL,
        CONF_CONVERSION_FACTOR: 11.5,
        CONF_CARD_ARCHIVE: False,
        CONF_CUSTOM_PRICE: 8.0,
        CONF_CUSTOM_FEE: 60.0,
        CONF_CUSTOM_T1_FIXED: 10.0,
        CONF_CUSTOM_T1_PROP: 3.0,
        CONF_CUSTOM_T2_FIXED: 50.0,
        CONF_CUSTOM_T2_PROP: 2.0,
        CONF_CUSTOM_TRANSPORT: 0.2,
    }
    entry = MockConfigEntry(domain=DOMAIN, title="Custom", data=data)
    entry.add_to_hass(hass)
    own = Quote(SUPPLIER_CUSTOM, CUSTOM_CONTRACT, "Custom", 1600.0, 0.09, 100.0, False, False)
    cheaper = Quote("engie", "engie_flow", "Engie Flow", 1500.0, 0.08, 100.0, True, False)
    calls: list[dict[str, Any]] = []

    async def ranked(*_args: Any, **kwargs: Any) -> tuple[list[Quote], int]:
        calls.append(kwargs)
        # Long enough for the flow to show its progress first, as a real
        # ranking does.
        await asyncio.sleep(0.01)
        return [cheaper, own], 0

    with patch("custom_components.be_gas_prices.config_flow.rank", ranked):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare_all"}
        )
        await hass.async_block_till_done()
        result = await hass.config_entries.options.async_configure(result["flow_id"])
    own = calls[0]["own"]
    assert (own.contract, own.card.energy.price) == (CUSTOM_CONTRACT, pytest.approx(0.08))
    assert result["step_id"] == "compare_all_result"
    placeholders = result["description_placeholders"]
    assert placeholders is not None
    assert "| 2 | **Custom** | 1,600.00 | +0.00 |" in placeholders["table"]


async def test_compare_all_shows_today_s_ranking_and_prices_again_on_request(
    hass: HomeAssistant,
) -> None:
    entry = _entry(hass)
    own = Quote("engie", "engie_flow", "Engie Flow", 1600.0, 0.09, 100.0, True, True)
    cheaper = Quote("bolt", "bolt_fix", "Bolt Fixe", 1500.0, 0.08, 100.0, False, False)
    entry.runtime_data = SimpleNamespace(
        daily_ranking=DailyRanking.from_quotes(
            dt_util.now().date(), [own, cheaper], ("engie", "engie_flow")
        )
    )
    calls: list[object] = []

    async def live(*args: Any, **_kwargs: Any) -> tuple[list[Quote], int]:
        calls.append(args)
        # Long enough for the flow to show its progress first.
        await asyncio.sleep(0.01)
        return [cheaper, own], 0

    with patch("custom_components.be_gas_prices.config_flow.rank", live):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare_all"}
        )
        assert result["step_id"] == "compare_all_stored"
        placeholders = result["description_placeholders"]
        assert placeholders is not None
        assert placeholders["day"] == dt_util.now().date().isoformat()
        assert "| 1 | Bolt Fixe | 1,500.00 | -100.00 | 0.0800 |" in placeholders["table"]
        assert "| 2 | **Engie Flow ~** | 1,600.00 | +0.00 | 0.0900 |" in placeholders["table"]
        done = await hass.config_entries.options.async_configure(result["flow_id"], {})
        assert done["reason"] == "compare_done"
        assert not calls

        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare_all"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"price_again": True}
        )
        await hass.async_block_till_done()
        result = await hass.config_entries.options.async_configure(result["flow_id"])
    assert len(calls) == 1
    assert result["step_id"] == "compare_all_result"


@pytest.mark.parametrize("yesterday", [True, False])
async def test_compare_all_ranks_live_without_a_full_ranking_of_today(
    hass: HomeAssistant, yesterday: bool
) -> None:
    """Yesterday's ranking, or one an older release stored without what the
    table shows, is not offered. On the real clock, which the flow's
    progress step needs to run."""
    today = dt_util.now().date()
    day = today - timedelta(days=1) if yesterday else today
    entry = _entry(hass)
    ranking = DailyRanking.from_json(
        {
            "day": day.isoformat(),
            "own": ["engie", "engie_flow"],
            "rows": [["engie", "engie_flow", "Engie Flow", 1600.0]]
            if not yesterday
            else [["engie", "engie_flow", "Engie Flow", 1600.0, 0.09, False, False]],
        }
    )
    assert ranking is not None
    entry.runtime_data = SimpleNamespace(daily_ranking=ranking)

    async def live(*_args: Any, **_kwargs: Any) -> tuple[list[Quote], int]:
        await asyncio.sleep(0.01)
        return [], 0

    with patch("custom_components.be_gas_prices.config_flow.rank", live):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "compare_all"}
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        await hass.async_block_till_done()


_EARLIER = {
    CONF_SUPPLIER: "engie",
    CONF_CONTRACT: "engie_easy_fixed",
    CONF_REGION: REGION_WALLONIA,
    CONF_DSO: DSO_ORES,
}


@pytest.mark.freeze_time("2026-09-15 12:00:00+02:00")
@pytest.mark.parametrize(
    ("extra", "switched", "valid"),
    [
        # Last year, though a change of last year is recorded.
        ({CONF_PREVIOUS_CONTRACTS: [{**_EARLIER, "until": "2025-03-31"}]}, "2025-12-01", False),
        # The day of the last change: the contract it closes supplied none.
        (
            {
                CONF_PREVIOUS_CONTRACTS: [{**_EARLIER, "until": "2026-05-31"}],
                CONF_CONTRACT_START_DATE: "2026-06-01",
            },
            "2026-06-01",
            False,
        ),
        # Before the current contract started.
        ({CONF_CONTRACT_START_DATE: "2026-06-01"}, "2026-03-01", False),
        ({}, "2025-12-31", False),
        ({CONF_CONTRACT_START_DATE: "2026-01-01"}, "2026-01-01", False),
        ({CONF_CONTRACT_START_DATE: "2026-06-01"}, "2026-06-02", True),
        # When most new prices begin: the contract left supplied last year.
        ({}, "2026-01-01", True),
        ({CONF_CONTRACT_START_DATE: "2025-12-31"}, "2026-01-01", True),
        (
            {CONF_PREVIOUS_CONTRACTS: [{**_EARLIER, "until": "2025-12-30"}]},
            "2026-01-01",
            True,
        ),
    ],
)
async def test_a_change_falls_in_this_year_on_a_contract_that_supplied_a_day(
    hass: HomeAssistant, extra: dict[str, Any], switched: str, valid: bool
) -> None:
    entry = _entry(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, **extra})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "switch"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SWITCH_DATE: switched}
    )
    if valid:
        assert result["step_id"] == "supplier"
    else:
        assert result["errors"] == {CONF_SWITCH_DATE: "switch_date_invalid"}


@pytest.mark.freeze_time("2026-09-15 12:00:00+02:00")
async def test_options_switch_keeps_the_earlier_contract(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "switch"}
    )
    # The day it is saved without touching the field is the one it shows.
    assert result["data_schema"] is not None
    assert result["data_schema"]({}) == {CONF_SWITCH_DATE: "2026-09-15", CONF_RENEWED: False}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SWITCH_DATE: "2026-10-01", CONF_RENEWED: True}
    )
    assert result["errors"] == {CONF_SWITCH_DATE: "switch_date_invalid"}
    # What was answered stays in the form when the date is refused.
    assert result["data_schema"] is not None
    assert [field.description for field in result["data_schema"].schema] == [
        {"suggested_value": "2026-10-01"},
        {"suggested_value": True},
    ]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SWITCH_DATE: "2026-06-01"}
    )
    assert result["step_id"] == "supplier"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SUPPLIER: "engie"}
    )
    # The form suggests the switch date as the contract start.
    schema = result["data_schema"]
    assert schema is not None
    start = next(key for key in schema.schema if key == CONF_CONTRACT_START_DATE)
    assert start.description == {"suggested_value": "2026-06-01"}
    # The year starts with the earlier contract: counting from this one's
    # start is not offered, since it could not apply.
    assert CONF_YTD_FROM_CONTRACT_START not in _advanced(schema)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_CONTRACT: "engie_easy_fixed",
            CONF_CONTRACT_START_DATE: "2026-06-01",
            "advanced": {"signed_rate": True},
        },
    )
    assert result["step_id"] == "signed_rate"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_DSO: DSO_ORES}
    )
    # Suggested rather than a default, so clearing it reaches the flow empty.
    schema = result["data_schema"]
    assert schema is not None
    factor = next(key for key in schema.schema if key == CONF_CONVERSION_FACTOR)
    assert factor.description == {"suggested_value": "11.5"}
    result = await _household_options(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    [previous] = entry.data[CONF_PREVIOUS_CONTRACTS]
    assert previous[CONF_CONTRACT] == "engie_flow"
    assert previous["until"] == "2026-05-31"
    assert CONF_RENEWED not in previous
    assert entry.data[CONF_CONTRACT] == "engie_easy_fixed"
    assert entry.data[CONF_CONTRACT_START_DATE] == "2026-06-01"
    assert entry.title == "Engie Easy Fixe"


@pytest.mark.freeze_time("2026-09-15 12:00:00+02:00")
async def test_a_renewal_of_the_same_product_is_recorded_as_a_switch(hass: HomeAssistant) -> None:
    """As the form and the README say: the months before the renewal stay on
    the card the contract had, those after it are on the renewal's."""
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_CONTRACT_START_DATE: "2025-06-01",
            CONF_TARIFF_CARD_DATE: "2025-05-12",
        },
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    flow_id = result["flow_id"]
    for answer in (
        {"next_step_id": "switch"},
        {CONF_SWITCH_DATE: "2026-06-01", CONF_RENEWED: True},
        {CONF_SUPPLIER: "engie"},
        {
            CONF_CONTRACT: "engie_flow",
            CONF_CONTRACT_START_DATE: "2026-06-01",
            "advanced": {CONF_TARIFF_CARD_DATE: "2026-03-10"},
        },
        {CONF_DSO: DSO_ORES},
    ):
        result = await hass.config_entries.options.async_configure(flow_id, answer)
    result = await _household_options(hass, flow_id)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    [before] = entry.data[CONF_PREVIOUS_CONTRACTS]
    assert (before[CONF_CONTRACT], before["until"]) == ("engie_flow", "2026-05-31")
    assert before[CONF_RENEWED] is True
    assert CONF_RENEWED not in entry.data
    assert signing_day(before) == date(2025, 5, 12)
    assert entry.data[CONF_CONTRACT] == "engie_flow"
    assert entry.data[CONF_CONTRACT_START_DATE] == "2026-06-01"
    assert signing_day(entry.data) == date(2026, 3, 10)


@pytest.mark.freeze_time("2026-09-15 12:00:00+02:00")
@pytest.mark.parametrize(
    ("supplier", "until", "start", "asked"),
    [
        ("bolt", "2026-02-28", "2026-03-01", False),
        # A change of last year tells as well.
        ("bolt", "2025-10-31", "2025-11-01", False),
        # The same supplier's can be a renewal, and neither the social tariff
        # nor a typed card says whose it was.
        ("engie", "2026-02-28", "2026-03-01", True),
        ("social", "2026-02-28", "2026-03-01", True),
        ("custom", "2026-02-28", "2026-03-01", True),
        # The start date was moved since, or cleared.
        ("bolt", "2026-02-28", "2026-04-01", True),
        ("bolt", "2026-02-28", None, True),
        ("bolt", None, "2026-03-01", True),
        ("bolt", None, None, True),
    ],
)
async def test_a_contract_come_from_another_supplier_is_not_asked_about(
    hass: HomeAssistant, supplier: str, until: str | None, start: str | None, asked: bool
) -> None:
    entry = _entry(hass)
    data = {k: v for k, v in entry.data.items() if k != CONF_CONTRACT_START_DATE}
    if until is not None:
        data[CONF_PREVIOUS_CONTRACTS] = [{**_EARLIER, CONF_SUPPLIER: supplier, "until": until}]
    if start is not None:
        data[CONF_CONTRACT_START_DATE] = start
    hass.config_entries.async_update_entry(entry, data=data)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    flow_id = result["flow_id"]
    result = await hass.config_entries.options.async_configure(flow_id, {"next_step_id": "switch"})
    assert result["data_schema"] is not None
    assert (CONF_RENEWED in result["data_schema"].schema) is asked
    # Nor once the date was refused.
    result = await hass.config_entries.options.async_configure(
        flow_id, {CONF_SWITCH_DATE: "2026-10-01"}
    )
    assert result["errors"] == {CONF_SWITCH_DATE: "switch_date_invalid"}
    assert result["data_schema"] is not None
    assert (CONF_RENEWED in result["data_schema"].schema) is asked
    for answer in (
        {CONF_SWITCH_DATE: "2026-06-01"},
        {CONF_SUPPLIER: "engie"},
        {CONF_CONTRACT: "engie_easy_fixed", CONF_CONTRACT_START_DATE: "2026-06-01"},
        {CONF_DSO: DSO_ORES},
    ):
        result = await hass.config_entries.options.async_configure(flow_id, answer)
    result = await _household_options(hass, flow_id)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    left = entry.data[CONF_PREVIOUS_CONTRACTS][-1]
    assert left["until"] == "2026-05-31"
    assert CONF_RENEWED not in left


@pytest.mark.freeze_time("2026-09-15 12:00:00+02:00")
async def test_a_switch_recorded_this_year_can_be_removed(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "remove_switch" not in result["menu_options"]
    before = dict(entry.data)
    hass.config_entries.async_update_entry(
        entry,
        title="Engie Easy Fixe",
        data={
            **record_switch(before, date(2026, 6, 1)),
            CONF_CONTRACT: "engie_easy_fixed",
            CONF_CONTRACT_END_DATE: "2027-05-31",
        },
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "remove_switch" in result["menu_options"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "remove_switch"}
    )
    assert result["step_id"] == "remove_switch"
    assert result["description_placeholders"] == {"date": "2026-06-01", "contract": "Engie Flow"}
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(entry.data) == before
    # The title the wizard gave follows the contract back.
    assert entry.title == "Engie Flow"


async def _two_switches_removal(
    hass: HomeAssistant, windows: int
) -> tuple[MockConfigEntry, list[str]]:
    """An entry with two switches recorded this year, and the removal form
    opened in so many windows."""
    entry = _entry(hass)
    data = record_switch(dict(entry.data), date(2026, 3, 1))
    data = record_switch({**data, CONF_CONTRACT: "engie_easy_fixed"}, date(2026, 6, 1))
    hass.config_entries.async_update_entry(entry, data=data)
    flows = []
    for _ in range(windows):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "remove_switch"}
        )
        assert result["description_placeholders"] is not None
        assert result["description_placeholders"]["date"] == "2026-06-01"
        flows.append(result["flow_id"])
    return entry, flows


@pytest.mark.freeze_time("2026-09-15 12:00:00+02:00")
async def test_a_menu_choice_sent_twice_removes_no_switch(hass: HomeAssistant) -> None:
    """The form has no field for Home Assistant to check an answer against,
    so the second choice reached the step as if the form was submitted."""
    entry, (flow_id,) = await _two_switches_removal(hass, 1)
    before = dict(entry.data)
    result = await hass.config_entries.options.async_configure(
        flow_id, {"next_step_id": "remove_switch"}
    )
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "remove_switch")
    assert dict(entry.data) == before
    result = await hass.config_entries.options.async_configure(flow_id, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert len(entry.data[CONF_PREVIOUS_CONTRACTS]) == 1


@pytest.mark.freeze_time("2026-09-15 12:00:00+02:00")
async def test_a_second_window_removes_no_other_switch(hass: HomeAssistant) -> None:
    """Both windows name the June switch. The first removes it, and the
    second ends there: shown March's instead, a submit sent twice would
    remove that one without anybody having read its name."""
    entry, (first, second) = await _two_switches_removal(hass, 2)
    options = hass.config_entries.options
    result = await options.async_configure(first, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    after = dict(entry.data)
    result = await options.async_configure(second, {})
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "entry_changed")
    with pytest.raises(UnknownFlow):
        await options.async_configure(second, {})
    assert dict(entry.data) == after


@pytest.mark.freeze_time("2026-09-15 12:00:00+02:00")
async def test_a_switch_recorded_again_is_not_removed_by_an_older_form(
    hass: HomeAssistant,
) -> None:
    """Removed and recorded again on the same day, with another contract
    from then on: the switch closes the same contract, and the form open
    since before is not about it."""
    entry, (flow_id,) = await _two_switches_removal(hass, 1)
    again = {**entry.data, CONF_CONTRACT: "engie_easy_variable"}
    hass.config_entries.async_update_entry(entry, data=again)
    result = await hass.config_entries.options.async_configure(flow_id, {})
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "entry_changed")
    assert dict(entry.data) == again


@pytest.mark.freeze_time("2026-09-15 12:00:00+02:00")
async def test_a_switch_of_last_year_is_not_offered_for_removal(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry, data=record_switch(dict(entry.data), date(2025, 11, 1))
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "remove_switch" not in result["menu_options"]


def _eneco_meters(hass: HomeAssistant) -> tuple[str, str, str]:
    """The Last yearly bill sensors of an Eneco login's gas and electricity
    meters, and another sensor of the gas meter."""
    eneco = MockConfigEntry(
        domain="eneco_be",
        subentries_data=[
            ConfigSubentryDataWithId(
                data={"ean": ean, "energy_type": energy},
                subentry_id=energy,
                subentry_type="meter",
                title=energy,
                unique_id=None,
            )
            for ean, energy in (
                ("541449000000000001", "Electricity"),
                ("541449000000000002", "Gas"),
            )
        ],
    )
    eneco.add_to_hass(hass)
    registry = er.async_get(hass)

    def sensor(unique_id: str, energy: str) -> str:
        return registry.async_get_or_create(
            "sensor", "eneco_be", unique_id, config_entry=eneco, config_subentry_id=energy
        ).entity_id

    return (
        sensor("541449000000000002_last_bill", "Gas"),
        sensor("541449000000000001_last_bill", "Electricity"),
        sensor("541449000000000002_status", "Gas"),
    )


async def _to_bill(hass: HomeAssistant, entry: MockConfigEntry) -> ConfigFlowResult:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "bill" in result["menu_options"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "bill"}
    )
    assert result["step_id"] == "bill"
    return result


async def test_the_options_name_the_eneco_bill_to_check(hass: HomeAssistant) -> None:
    """Offered on an Eneco entry: a gas meter's Last yearly bill sensor,
    shown again when the options are opened again, and none once cleared.
    Another sensor of the Eneco integration is refused, and so is an
    electricity meter's bill."""
    gas, power, status = _eneco_meters(hass)
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_SUPPLIER: "eneco", CONF_CONTRACT: "eneco_aardgas_flex"},
    )
    before = dict(entry.data)
    result = await _to_bill(hass, entry)
    schema = result["data_schema"]
    assert schema is not None
    key = next(iter(schema.schema))
    assert key == CONF_BILL_ENTITY
    assert key.description == {"suggested_value": None}
    config = schema.schema[key].config
    assert config["integration"] == "eneco_be"
    assert config["domain"] == ["sensor"]
    for picked, error in ((status, "eneco_bill_not_a_bill"), (power, "eneco_bill_other_energy")):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_BILL_ENTITY: picked}
        )
        assert result["errors"] == {CONF_BILL_ENTITY: error}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_BILL_ENTITY: gas}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(entry.data) == {**before, CONF_BILL_ENTITY: gas}

    result = await _to_bill(hass, entry)
    schema = result["data_schema"]
    assert schema is not None
    assert next(iter(schema.schema)).description == {"suggested_value": gas}
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(entry.data) == before


@pytest.mark.freeze_time("2026-09-15 12:00:00+02:00")
async def test_another_supplier_is_offered_no_bill_and_drops_one(hass: HomeAssistant) -> None:
    """An Eneco bill checks nothing on another supplier's contract: none is
    offered, and saving the entry drops one picked before."""
    gas, _power, _status = _eneco_meters(hass)
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={**record_switch(dict(entry.data), date(2026, 6, 1)), CONF_BILL_ENTITY: gas},
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "bill" not in result["menu_options"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "remove_switch"}
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert CONF_BILL_ENTITY not in entry.data


async def _contract_step(hass: HomeAssistant, entry: MockConfigEntry) -> ConfigFlowResult:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    for user_input in (
        {"next_step_id": "settings"},
        {},
        {CONF_REGION: REGION_WALLONIA},
        {CONF_SUPPLIER: "engie"},
    ):
        result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    assert result["step_id"] == "contract"
    return result


@pytest.mark.freeze_time("2026-09-15 12:00:00+02:00")
@pytest.mark.parametrize(
    ("start", "error"),
    [
        ("2026-09-16", "start_date_in_future"),
        ("2026-05-31", "start_date_before_switch"),
        ("2026-03-01", "start_date_before_switch"),
        ("2026-06-01", None),
        ("2026-09-15", None),
    ],
)
async def test_a_contract_start_is_checked_against_today_and_the_last_switch(
    hass: HomeAssistant, start: str, error: str | None
) -> None:
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry, data=record_switch(dict(entry.data), date(2026, 6, 1))
    )
    result = await _contract_step(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_CONTRACT: "engie_flow", CONF_CONTRACT_START_DATE: start}
    )
    if error is None:
        assert result["step_id"] == "dso"
    else:
        assert result["step_id"] == "contract"
        assert result["errors"] == {CONF_CONTRACT_START_DATE: error}


@pytest.mark.freeze_time("2026-09-15 12:00:00+02:00")
@pytest.mark.parametrize(
    ("card", "error"),
    [
        ("2026-10-01", "tariff_card_date_in_future"),
        ("2026-09-16", "tariff_card_date_in_future"),
        ("2026-09-15", None),
        ("2025-11-05", None),
    ],
)
async def test_a_tariff_card_date_to_come_is_refused(
    hass: HomeAssistant, card: str, error: str | None
) -> None:
    """Its card is no one's until its day, which would then reprice every
    month from the start at once."""
    result = await _contract_step(hass, _entry(hass))
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_CONTRACT: "engie_flow",
            CONF_CONTRACT_START_DATE: "2025-12-01",
            "advanced": {CONF_TARIFF_CARD_DATE: card},
        },
    )
    if error is None:
        assert result["step_id"] == "dso"
    else:
        assert result["step_id"] == "contract"
        assert result["errors"] == {"base": error}


async def test_settings_keep_a_title_the_user_typed(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    hass.config_entries.async_update_entry(entry, title="My house")
    result = await hass.config_entries.options.async_init(entry.entry_id)
    for user_input in (
        {"next_step_id": "settings"},
        {},
        {CONF_REGION: REGION_WALLONIA},
        {CONF_SUPPLIER: "engie"},
        {CONF_CONTRACT: "engie_flow"},
        {CONF_DSO: DSO_ORES},
    ):
        result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    result = await _household_options(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.title == "My house"


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("OCTA+ Flux", "OCTA+ Boost Flex"),
        ("My house", "My house"),
        ("OCTA+ at home", "OCTA+ at home"),
    ],
)
async def test_settings_retitle_an_entry_whose_contract_was_withdrawn(
    hass: HomeAssistant, before: str, after: str
) -> None:
    """The entry was titled "OCTA+ Flux" by the wizard; Flux was withdrawn,
    and the contract picked instead gives the title. One the user typed
    stays."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=before,
        data={
            CONF_REGION: REGION_WALLONIA,
            CONF_DSO: DSO_ORES,
            CONF_SUPPLIER: "octaplus",
            CONF_CONTRACT: "octaplus_flux",
            CONF_ANNUAL_CONSUMPTION_KWH: 17000.0,
            CONF_CONVERSION_MODE: CONVERSION_MANUAL,
            CONF_CONVERSION_FACTOR: 11.5,
            CONF_CARD_ARCHIVE: False,
        },
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    for user_input in (
        {"next_step_id": "settings"},
        {},
        {CONF_REGION: REGION_WALLONIA},
        {CONF_SUPPLIER: "octaplus"},
        {CONF_CONTRACT: "octaplus_boostflex"},
        {CONF_DSO: DSO_ORES},
    ):
        result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    result = await _household_options(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.title == after


async def test_settings_keep_a_withdrawn_contract_marked_with_a_dagger(
    hass: HomeAssistant,
) -> None:
    """OCTA+ withdrew Flux in October 2026 while households stay on it: the
    contract step offers it, marked, and keeps it selected, so the entry can
    change its other settings without leaving its contract."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="OCTA+ Flux",
        data={
            CONF_REGION: REGION_WALLONIA,
            CONF_DSO: DSO_ORES,
            CONF_SUPPLIER: "octaplus",
            CONF_CONTRACT: "octaplus_flux",
            CONF_ANNUAL_CONSUMPTION_KWH: 17000.0,
            CONF_CONVERSION_MODE: CONVERSION_MANUAL,
            CONF_CONVERSION_FACTOR: 11.5,
            CONF_CARD_ARCHIVE: False,
        },
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    for user_input in (
        {"next_step_id": "settings"},
        {},
        {CONF_REGION: REGION_WALLONIA},
        {CONF_SUPPLIER: "octaplus"},
    ):
        result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    assert result["step_id"] == "contract"
    schema = result["data_schema"]
    assert schema is not None
    marker = next(k for k in schema.schema if str(k) == CONF_CONTRACT)
    labels = {o["value"]: o["label"] for o in schema.schema[marker].config["options"]}
    assert labels["octaplus_flux"] == "OCTA+ Flux †"
    assert labels["octaplus_boostflex"] == "OCTA+ Boost Flex"
    assert marker.default() == "octaplus_flux"
    for user_input in ({CONF_CONTRACT: "octaplus_flux"}, {CONF_DSO: DSO_ORES}):
        result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    result = await _household_options(hass, result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options.get(CONF_CONTRACT, entry.data[CONF_CONTRACT]) == "octaplus_flux"


async def _household_options(hass: HomeAssistant, flow_id: str) -> ConfigFlowResult:
    return await hass.config_entries.options.async_configure(
        flow_id,
        {
            CONF_ANNUAL_CONSUMPTION_KWH: 17000,
            CONF_CONVERSION_FACTOR: "11.5",
            CONF_CARD_ARCHIVE: False,
            CONF_DAILY_COMPARE: False,
        },
    )
