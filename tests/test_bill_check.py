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

"""The bill check: each line of an Eneco bill held against the rate priced
here for its own period.

The bill is Eneco's yearly gas bill of December 2025 to a Walloon household
on ORES, on Flex signed on the October 2022 card: its labels, periods and
unit prices as printed, its quantities made up. Its months are priced on
the card archive's rows of Eneco's Flex cards for Wallonia, the energy on
the October 2022 card's formula at the index Eneco publishes, and the
levies on FPS Finance's tariff and the law as conftest holds them.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from custom_components.be_gas_prices import providers
from custom_components.be_gas_prices.bill import contract_leg, is_provisional, priced_month
from custom_components.be_gas_prices.bill_check import (
    NOT_COMPARED,
    OFF,
    OK,
    BillCheck,
    RatesFor,
    bill_checked,
    check_bill,
    month_rates,
)
from custom_components.be_gas_prices.const import (
    CONF_ANNUAL_CONSUMPTION_KWH,
    CONF_BILL_ENTITY,
    CONF_CARD_ARCHIVE,
    CONF_CONTRACT,
    CONF_CONTRACT_START_DATE,
    CONF_CONVERSION_FACTOR,
    CONF_CONVERSION_MODE,
    CONF_DSO,
    CONF_MANUAL_BASE,
    CONF_MANUAL_FACTOR,
    CONF_MANUAL_FEE,
    CONF_REGION,
    CONF_SUPPLIER,
    CONF_TARIFF_CARD_DATE,
    CONVERSION_MANUAL,
    DOMAIN,
    DSO_ORES,
    REGION_WALLONIA,
)
from custom_components.be_gas_prices.contract_periods import record_switch
from custom_components.be_gas_prices.providers import eneco
from custom_components.be_gas_prices.providers._rates import IndexedRates
from custom_components.be_gas_prices.providers.base import (
    ExtractorError,
    IndexTable,
    SupplierSnapshot,
)
from custom_components.be_gas_prices.snapshot_codec import snapshot_from_json
from tests import FIXTURES, fixture_text
from tests.harness import MockConfigEntry
from tests.test_eneco import _fetched_index

_ROWS = FIXTURES / "card_archive" / "eneco" / "eneco_aardgas_flex" / "wallonia"
_CDN = "https://cdn.eneco.be/downloads/nl/general/tk"
_SIGNED = "BC_032_012210_NL_ENECO_GAS_FLEX.pdf"
_CURRENT = "BC_032_012611_NL_ENECO_GAS_FLEX.pdf"
_BILL_ENTITY = "sensor.gas_last_bill"
# Made up, above the 12 000 kWh the excise's first slice ends at.
_ANNUAL_KWH = 15_000.0

_SECTIONS = {
    "Redevance annuelle": "energy",
    "Consommation": "energy",
    "Distribution variable": "network",
    "Distribution fixe": "network",
    "Coût de transport": "network",
    "Cotisation sur l'énergie": "taxes",
    "Accise spéciale": "taxes",
    "Redevance de raccordement": "taxes",
}


def _line(
    label: str, start: str, end: str, unit: str | None, price: float | None, vat: float = 0.06
) -> dict[str, Any]:
    """A line as the Eneco integration's last bill sensor shows it."""
    quantity = 0.95 if unit == "year" else 1000.0
    return {
        "section": _SECTIONS.get(label, "energy"),
        "label": label,
        "code": None,
        "start": start,
        "end": end,
        "quantity": None if price is None else quantity,
        "unit": unit,
        "unit_price": price,
        "vat": vat,
        "total": 12.34 if price is None else round(quantity * price, 2),
    }


_FROM, _TO = "2025-01-06", "2025-12-16"
_Q1, _Q2, _Q3, _Q4 = (
    (_FROM, "2025-03-31"),
    ("2025-04-01", "2025-06-30"),
    ("2025-07-01", "2025-09-30"),
    ("2025-10-01", _TO),
)
# EUR a year and EUR/kWh before VAT, as printed (c€ on the bill).
BILL = [
    _line("Redevance annuelle", _FROM, _TO, "year", 49.58710),
    _line("Consommation", *_Q1, "kWh", 0.0581542),
    _line("Consommation", *_Q2, "kWh", 0.0459959),
    _line("Consommation", *_Q3, "kWh", 0.0430706),
    _line("Consommation", *_Q4, "kWh", 0.0405168),
    _line("Distribution variable", _FROM, _TO, "kWh", 0.0192676),
    _line("Distribution fixe", _FROM, _TO, "year", 127.75),
    _line("Coût de transport", _FROM, _TO, "kWh", 0.0014061),
    _line("Cotisation sur l'énergie", _FROM, _TO, "kWh", 0.0009978),
    _line("Accise spéciale", *_Q1, "kWh", 0.0085418),
    _line("Accise spéciale", *_Q2, "kWh", 0.0084477),
    _line("Accise spéciale", *_Q3, "kWh", 0.0082548),
    _line("Accise spéciale", *_Q4, "kWh", 0.0085226),
    _line("Redevance de raccordement", _FROM, _TO, "kWh", 0.000075, vat=0.0),
]


def _attributes(lines: list[dict[str, Any]]) -> dict[str, Any]:
    """The last bill sensor's attributes for a bill of ``lines``."""
    return {
        "invoice_type": "YearlyBill",
        "issued": "2025-12-22",
        "period_start": min(line["start"] for line in lines),
        "period_end": max(line["end"] for line in lines),
        "lines": lines,
        "last_error": None,
    }


def _row(month: str) -> SupplierSnapshot:
    return snapshot_from_json(json.loads((_ROWS / f"{month}.json").read_text()))


def _signed() -> SupplierSnapshot:
    return eneco.parse_snapshot(
        "eneco_aardgas_flex", REGION_WALLONIA, fixture_text("eneco", _SIGNED), f"{_CDN}/{_SIGNED}"
    )


def _rates_for(
    table: IndexTable, months: tuple[str, ...] | None = None, annual_kwh: float = _ANNUAL_KWH
) -> RatesFor:
    """Each month priced as the coordinator prices it for the check, on the
    archive's row of the month, of ``months`` alone where given."""
    signed = _signed().energy
    held = sorted(path.stem for path in _ROWS.glob("*.json"))

    def rates_for(month: str) -> Any:
        if month not in (held if months is None else months):
            return f"no card held for {month}"
        card = _row(month)
        priced, price, index = priced_month(
            card, lambda c, vat: contract_leg(c.energy, signed, {}, vat), table, month
        )
        return month_rates(
            priced,
            price,
            index,
            is_provisional(card, priced.energy, index, month),
            month=month,
            dso=DSO_ORES,
            annual_kwh=annual_kwh,
        )

    return rates_for


async def _check(lines: list[dict[str, Any]], **kwargs: Any) -> BillCheck:
    check = check_bill(_attributes(lines), _rates_for(await _fetched_index(), **kwargs))
    assert check is not None
    return check


async def test_a_line_starting_before_a_switch_is_not_compared() -> None:
    """A switch on 10 August 2025: the third quarter's lines began under the
    earlier contract, the fourth's under this one."""
    check = check_bill(
        _attributes(BILL), _rates_for(await _fetched_index()), since=date(2025, 8, 10)
    )
    assert check is not None
    third, fourth = check.lines[3], check.lines[4]
    assert (third.status, third.reason) == (NOT_COMPARED, "billed under an earlier contract")
    assert fourth.status == OK


async def test_the_bill_of_december_2025() -> None:
    """Every line but the transport and the excise is billed as priced here.
    The cards print the transport Fluxys estimated for the year, 0,165 c€
    VAT included; the bill charges 0,14061 before VAT. The excise is the
    blend of its slices at the household's annual volume, which here is not
    the one the bill was drawn on."""
    check = await _check(BILL)
    # (0,1 x TTFDAW-RLP + 1,07) c€ at 47,45, 35,29, 32,37 and 29,82.
    energy = [0.05815, 0.04599, 0.04307, 0.04052]
    # 12 000 kWh at 0,823 c€ and 3 000 at each quarter's upper rate.
    excise = [
        (12_000 * 0.00823 + 3_000 * upper) / _ANNUAL_KWH
        for upper in (0.0089393, 0.0087266, 0.0082752, 0.0088971)
    ]
    assert [(line.status, line.priced) for line in check.lines] == [
        (OK, pytest.approx(52.56 / 1.06, abs=1e-7)),
        *((OK, pytest.approx(value, abs=1e-7)) for value in energy),
        (OK, pytest.approx(0.0204 / 1.06, abs=1e-7)),
        (OK, pytest.approx(135.42 / 1.06, abs=1e-7)),
        (OFF, pytest.approx(0.00165 / 1.06, abs=1e-7)),
        (OK, pytest.approx(0.0009978, abs=1e-7)),
        *((OFF, pytest.approx(value, abs=1e-7)) for value in excise),
        (OK, pytest.approx(0.000075, abs=1e-7)),
    ]
    assert check.off == 5
    assert (check.issued, check.period_start, check.period_end) == ("2025-12-22", _FROM, _TO)
    first = check.lines[0].as_dict()
    assert first == {
        "label": "Redevance annuelle",
        "section": "energy",
        "start": _FROM,
        "end": _TO,
        "unit": "year",
        "billed": 49.5871,
        "priced": pytest.approx(49.5849057),
        "status": OK,
        "reason": None,
    }


@pytest.mark.parametrize(
    ("label", "start", "end", "unit", "billed", "status"),
    [
        # The card prints 135,42 VAT included: 127,75 rounds to it, 127,74
        # does not.
        ("Distribution fixe", _FROM, _TO, "year", 127.75, OK),
        ("Distribution fixe", _FROM, _TO, "year", 127.744, OFF),
        # And 2,04 c€: 1,92676 rounds to it, 1,93 does not.
        ("Distribution variable", _FROM, _TO, "kWh", 0.0192676, OK),
        ("Distribution variable", _FROM, _TO, "kWh", 0.0193, OFF),
        # The index prints two decimals: a hundredth of it at the formula's
        # 0,1 is 0,001 c€/kWh, which the bill's five decimals stay within.
        ("Consommation", *_Q1, "kWh", 0.0581542, OK),
        ("Consommation", *_Q1, "kWh", 0.0581620, OFF),
        ("Cotisation sur l'énergie", _FROM, _TO, "kWh", 0.0010080, OFF),
    ],
)
async def test_a_line_is_off_past_what_the_printing_explains(
    label: str, start: str, end: str, unit: str, billed: float, status: str
) -> None:
    check = await _check([_line(label, start, end, unit, billed)])
    assert check.lines[0].status == status
    assert check.off == (status == OFF)


@pytest.mark.parametrize(
    ("line", "reason"),
    [
        # The network moves on 1 January: 2,21 c€ VAT included in 2026.
        (
            _line("Distribution variable", "2025-12-01", "2026-01-31", "kWh", 0.0192676),
            "the rate priced here changes in 2026-01",
        ),
        # The excise moves every quarter.
        (
            _line("Accise spéciale", _FROM, _TO, "kWh", 0.0085),
            "the rate priced here changes in 2025-04",
        ),
        # Not a label of Eneco's French gas bills: never guessed at.
        (
            _line("Verbruik", *_Q1, "kWh", 0.0581542),
            "no rate priced here under that label",
        ),
        (_line("Frais de rappel", _FROM, _TO, None, None), "no rate priced here under that label"),
        (
            _line("Redevance annuelle", _FROM, _TO, "kWh", 49.5871),
            "billed per kWh, not per year",
        ),
        (_line("Redevance annuelle", _FROM, _TO, "year", None), "a flat amount"),
        (_line("Consommation", "2025-03-31", _FROM, "kWh", 0.0581542), "no period"),
        (
            _line("Consommation", "2024-12-01", "2025-01-31", "kWh", 0.0581542),
            "no card held for 2024-12",
        ),
    ],
)
async def test_a_line_not_compared_says_why(line: dict[str, Any], reason: str) -> None:
    check = await _check([line])
    assert (check.lines[0].status, check.lines[0].priced) == (NOT_COMPARED, None)
    assert check.lines[0].reason == reason
    assert check.off == 0


async def test_a_month_whose_card_is_not_held_is_not_priced_on_another() -> None:
    """With the first quarter's cards alone, its lines are compared and
    every other is not, on the first month of it with no card."""
    check = await _check(BILL, months=("2025-01", "2025-02", "2025-03"))
    compared = {1: OK, 9: OFF}
    for number, line in enumerate(check.lines):
        if number in compared:
            assert line.status == compared[number]
            continue
        first = max(line.start[:7], "2025-04")
        assert (line.status, line.reason) == (NOT_COMPARED, f"no card held for {first}")


async def test_an_energy_price_not_yet_final_is_not_compared() -> None:
    """Without Q4 2025's index the quarter is priced at Q3's, an estimate."""
    table = await _fetched_index()
    table = {
        **table,
        "TTFDAW-RLP": {k: v for k, v in table["TTFDAW-RLP"].items() if k < "2025-10"},
    }
    check = check_bill(_attributes(BILL), _rates_for(table))
    assert check is not None
    assert [line.status for line in check.lines[1:5]] == [OK, OK, OK, NOT_COMPARED]
    assert check.lines[4].reason == "the energy price of 2025-10 is not final"


def test_a_sensor_showing_no_bill_checks_nothing() -> None:
    def no_rates(month: str) -> str:
        raise AssertionError(month)

    assert check_bill({"lines": []}, no_rates) is None
    assert check_bill({}, no_rates) is None
    assert check_bill({"lines": "x"}, no_rates) is None


async def test_unreadable_lines_are_not_compared() -> None:
    lines = [
        {"label": 3},
        "x",
        _line("Consommation", *_Q1, "kWh", float("nan")),
        # An integer no float holds, as JSON can carry.
        {**_line("Consommation", *_Q1, "kWh", 0.0), "unit_price": 10**400},
    ]
    check = check_bill({**_attributes(BILL), "lines": lines}, _rates_for(await _fetched_index()))
    assert check is not None
    assert [line.status for line in check.lines] == [NOT_COMPARED] * 4


def test_only_an_eneco_entry_checks_its_bill() -> None:
    """One picked before a switch to another supplier checks nothing."""
    assert bill_checked({CONF_SUPPLIER: "eneco", CONF_BILL_ENTITY: "sensor.x"}) == "sensor.x"
    assert bill_checked({CONF_SUPPLIER: "engie", CONF_BILL_ENTITY: "sensor.x"}) is None
    assert bill_checked({CONF_SUPPLIER: "eneco", CONF_BILL_ENTITY: ""}) is None
    assert bill_checked({CONF_SUPPLIER: "eneco"}) is None


# ---- in Home Assistant ----------------------------------------------------------

DATA = {
    CONF_REGION: REGION_WALLONIA,
    CONF_DSO: DSO_ORES,
    CONF_SUPPLIER: "eneco",
    CONF_CONTRACT: "eneco_aardgas_flex",
    CONF_ANNUAL_CONSUMPTION_KWH: _ANNUAL_KWH,
    CONF_CONVERSION_MODE: CONVERSION_MANUAL,
    CONF_CONVERSION_FACTOR: 11.3,
    CONF_CARD_ARCHIVE: True,
    CONF_TARIFF_CARD_DATE: "2022-10-01",
    CONF_BILL_ENTITY: _BILL_ENTITY,
}


@contextmanager
def _eneco(table: IndexTable, signed_fails: bool = False) -> Iterator[AsyncMock]:
    """Eneco's November 2026 card in hand, the October 2022 one served by
    Eneco, or its read failing with ``signed_fails``, and each month's row
    by the card archive."""
    current = eneco.parse_snapshot(
        "eneco_aardgas_flex",
        REGION_WALLONIA,
        fixture_text("eneco", _CURRENT),
        f"{_CDN}/{_CURRENT}",
    )
    stub = replace(
        eneco.EXTRACTOR,
        fetch=AsyncMock(return_value=current),
        fetch_index=AsyncMock(return_value=table),
    )

    async def pdf_text(_session: Any, url: str, **_kwargs: Any) -> str:
        if url != f"{_CDN}/{_SIGNED}":
            raise ExtractorError(f"HTTP 404 fetching {url}")
        if signed_fails:
            raise ExtractorError(f"network error fetching {url}: Connection reset by peer")
        return fixture_text("eneco", _SIGNED)

    async def archived(
        _session: Any, supplier: str, contract: str, region: str, month: str
    ) -> SupplierSnapshot | None:
        if (supplier, contract, region) != ("eneco", "eneco_aardgas_flex", REGION_WALLONIA):
            return None
        path = _ROWS / f"{month}.json"
        return _row(month) if path.exists() else None

    rows = AsyncMock(side_effect=archived)
    with (
        patch.dict(providers.EXTRACTORS, {"eneco": stub}),
        patch.object(eneco, "fetch_pdf_text", pdf_text),
        patch("custom_components.be_gas_prices.month_cards.fetch_archived_card", rows),
        patch(
            "custom_components.be_gas_prices.coordinator_card.fetch_archived_row",
            AsyncMock(return_value=None),
        ),
    ):
        yield rows


async def _setup(
    hass: HomeAssistant, data: dict[str, Any], signed_fails: bool = False
) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, title="Eneco Flex", data=data)
    entry.add_to_hass(hass)
    with _eneco(await _fetched_index(), signed_fails):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    return entry


def _register(hass: HomeAssistant) -> None:
    """The bill sensor in the entity registry, as the Eneco integration
    registers it."""
    er.async_get(hass).async_get_or_create(
        "sensor", "eneco_be", "gas_last_bill", suggested_object_id="gas_last_bill"
    )


def _check_entity(hass: HomeAssistant, entry: MockConfigEntry) -> str | None:
    return er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_bill_check")


@pytest.mark.freeze_time("2026-11-24 12:00:00+01:00")
async def test_the_bill_is_checked_on_the_cards_of_its_own_months(hass: HomeAssistant) -> None:
    """The tick fetches the cards of the bill's months, which the year's
    costs and price history have no use for, and the check prices each line
    on them; a bill whose lines all agree clears the Repairs card."""
    hass.states.async_set(_BILL_ENTITY, "2000.00", _attributes(BILL))
    entry = await _setup(hass, DATA)
    coordinator = entry.runtime_data
    entity = _check_entity(hass, entry)
    assert entity is not None
    state = hass.states.get(entity)
    assert state is not None
    assert state.state == "5"
    assert [line["status"] for line in state.attributes["lines"]] == [
        OK,
        OK,
        OK,
        OK,
        OK,
        OK,
        OK,
        OFF,
        OK,
        OFF,
        OFF,
        OFF,
        OFF,
        OK,
    ]
    assert state.attributes["issued"] == "2025-12-22"
    assert (state.attributes["period_start"], state.attributes["period_end"]) == (_FROM, _TO)
    assert state.state_info is not None
    assert "lines" in state.state_info["unrecorded_attributes"]
    # 2025's cards are held for the bill alone.
    assert all(coordinator._month_card(f"2025-{m:02d}") is not None for m in range(1, 13))
    assert not [m for m in coordinator._months_needed(date(2026, 11, 24)) if m.startswith("2025")]

    issues = ir.async_get(hass)
    issue = issues.async_get_issue(DOMAIN, f"bill_lines_off_{entry.entry_id}")
    assert issue is not None
    assert issue.translation_placeholders == {
        "entry": "Eneco Flex",
        "supplier": "Eneco",
        "count": "5",
        "issued": "2025-12-22",
    }

    agreed = [
        line
        for line, shown in zip(BILL, state.attributes["lines"], strict=True)
        if shown["status"] == OK
    ]
    hass.states.async_set(_BILL_ENTITY, "1900.00", _attributes(agreed))
    await hass.async_block_till_done()
    state = hass.states.get(entity)
    assert state is not None
    assert state.state == "0"
    assert issues.async_get_issue(DOMAIN, f"bill_lines_off_{entry.entry_id}") is None


@pytest.mark.freeze_time("2026-11-24 12:00:00+01:00")
async def test_the_signing_card_not_read_leaves_its_lines_out(hass: HomeAssistant) -> None:
    """The October 2022 card failing to read, the energy and the yearly fee
    are not held against each month's own card, whose 65 EUR fee would put
    the bill's 52,56 EUR off: they are not compared, and neither the state
    nor the Repairs card counts them."""
    hass.states.async_set(_BILL_ENTITY, "2000.00", _attributes(BILL))
    entry = await _setup(hass, DATA, signed_fails=True)
    entity = _check_entity(hass, entry)
    assert entity is not None
    state = hass.states.get(entity)
    assert state is not None
    assert state.state == "5"
    lines = state.attributes["lines"]
    reason = "the card of 2022-10 the contract was signed on is not read"
    assert [(line["status"], line["reason"], line["priced"]) for line in lines[:5]] == [
        (NOT_COMPARED, reason, None)
    ] * 5
    assert [line["status"] for line in lines[5:]] == [OK, OK, OFF, OK, OFF, OFF, OFF, OFF, OK]
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"bill_lines_off_{entry.entry_id}")
    assert issue is not None
    assert issue.translation_placeholders is not None
    assert issue.translation_placeholders["count"] == "5"


@pytest.mark.freeze_time("2026-11-24 12:00:00+01:00")
@pytest.mark.parametrize("typed", [False, True])
async def test_a_signing_card_nobody_holds_leaves_its_lines_out(
    hass: HomeAssistant, typed: bool
) -> None:
    """A contract of October 2021, whose card nobody holds: the energy and
    the yearly fee of a right bill were held against each month's own card,
    whose fee is another, and raised the Repairs card. They are compared
    only where the household typed what it signed at."""
    signed = _signed().energy
    assert isinstance(signed, IndexedRates)
    figures = {
        CONF_MANUAL_FACTOR: signed.factor * 100.0 / 1.06,
        CONF_MANUAL_BASE: signed.base * 100.0 / 1.06,
        CONF_MANUAL_FEE: signed.yearly_fixed_fee,
    }
    right = [line for n, line in enumerate(BILL) if n not in (7, 9, 10, 11, 12)]
    hass.states.async_set(_BILL_ENTITY, "2000.00", _attributes(right))
    data = {**DATA, CONF_TARIFF_CARD_DATE: "2021-10-01", **(figures if typed else {})}
    entry = await _setup(hass, data)
    entity = _check_entity(hass, entry)
    assert entity is not None
    state = hass.states.get(entity)
    assert state is not None
    lines = [(line["status"], line["reason"]) for line in state.attributes["lines"]]
    reason = "no card is held for 2021-10, the month the contract was signed in"
    if typed:
        assert lines[0] == (OK, None)
        # A typed formula is priced at each month's index, not the quarter's.
        assert lines[1] == (NOT_COMPARED, "the rate priced here changes in 2025-02")
    else:
        assert lines[:5] == [(NOT_COMPARED, reason)] * 5
    assert lines[5:] == [(OK, None)] * 4
    assert state.state == "0"
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, f"bill_lines_off_{entry.entry_id}") is None


@pytest.mark.freeze_time("2026-11-24 12:00:00+01:00")
async def test_the_comparison_quotes_the_contract_at_its_index(hass: HomeAssistant) -> None:
    """The comparisons quote the contract on the October 2022 card's
    TTFDAW-RLP formula at October's own mean, as the running costs bill the
    quarter not over yet, rather than at the 21,84 c€/kWh that card
    printed."""
    entry = await _setup(hass, DATA)
    own = entry.runtime_data.own_contract()
    signed = _signed().energy
    leg = None if own is None else own.card.energy
    assert isinstance(signed, IndexedRates) and isinstance(leg, IndexedRates)
    assert leg.index == "TTFDAW-RLP"
    assert leg.price == pytest.approx(
        signed.at((await _fetched_index())["TTFDAW-RLP-M"]["2026-10"])
    )
    assert leg.price < signed.price / 2


@pytest.mark.freeze_time("2026-11-24 12:00:00+01:00")
@pytest.mark.parametrize("recorded", [True, False])
async def test_the_months_before_a_switch_are_not_checked(
    hass: HomeAssistant, recorded: bool
) -> None:
    """A switch recorded on 1 July 2025, or a start date of that day alone,
    all a contract of 1 January has: the bill's first half was billed under
    the earlier contract, so its lines, and the year's, are not held against
    this contract's cards, nor are those months' cards fetched."""
    hass.states.async_set(_BILL_ENTITY, "2000.00", _attributes(BILL))
    data = {**DATA, CONF_CONTRACT_START_DATE: "2025-07-01"}
    if recorded:
        data = {**record_switch(dict(DATA), date(2025, 7, 1)), CONF_TARIFF_CARD_DATE: "2022-10-01"}
    entry = await _setup(hass, data)
    coordinator = entry.runtime_data
    entity = _check_entity(hass, entry)
    assert entity is not None
    state = hass.states.get(entity)
    assert state is not None
    earlier = "billed under an earlier contract"
    shown = [(line["status"], line["reason"]) for line in state.attributes["lines"]]
    assert shown == [
        (NOT_COMPARED, earlier),
        (NOT_COMPARED, earlier),
        (NOT_COMPARED, earlier),
        (OK, None),
        (OK, None),
        (NOT_COMPARED, earlier),
        (NOT_COMPARED, earlier),
        (NOT_COMPARED, earlier),
        (NOT_COMPARED, earlier),
        (NOT_COMPARED, earlier),
        (NOT_COMPARED, earlier),
        (OFF, None),
        (OFF, None),
        (NOT_COMPARED, earlier),
    ]
    assert state.state == "2"
    assert coordinator._bill_months() == [f"2025-{m:02d}" for m in range(7, 13)]


@pytest.mark.freeze_time("2026-11-24 12:00:00+01:00")
async def test_a_bill_sensor_that_comes_later_is_checked(hass: HomeAssistant) -> None:
    """The Eneco integration may set up after this one: its bill is checked
    once its sensor shows one, on the cards held."""
    entry = await _setup(hass, DATA)
    entity = _check_entity(hass, entry)
    assert entity is not None
    state = hass.states.get(entity)
    assert state is not None
    assert state.state == "unknown"
    hass.states.async_set(_BILL_ENTITY, "2000.00", _attributes(BILL[1:2]))
    await hass.async_block_till_done()
    state = hass.states.get(entity)
    assert state is not None
    # January to March 2025 are not held yet: the next tick fetches them.
    assert state.attributes["lines"][0]["reason"] == "no card held for 2025-01"
    with _eneco(await _fetched_index()):
        await entry.runtime_data.async_reprice(lambda: True)
        await hass.async_block_till_done()
    state = hass.states.get(entity)
    assert state is not None
    assert state.attributes["lines"][0]["status"] == OK


@pytest.mark.freeze_time("2026-12-02 12:00:00+01:00")
async def test_a_month_whose_card_is_not_out_is_not_checked_on_the_last_one(
    hass: HomeAssistant,
) -> None:
    """A bill to 1 December read on the 2nd, November's card still in hand
    as Eneco put up no other: December's days are not held to it."""
    lines = [
        _line("Distribution variable", "2026-11-01", "2026-11-30", "kWh", 0.0192676),
        _line("Distribution variable", "2026-12-01", "2026-12-01", "kWh", 0.0192676),
    ]
    attributes = {**_attributes(lines), "period_start": "2026-11-01", "period_end": "2026-12-01"}
    hass.states.async_set(_BILL_ENTITY, "200.00", attributes)
    entry = await _setup(hass, DATA)
    entity = _check_entity(hass, entry)
    assert entity is not None
    state = hass.states.get(entity)
    assert state is not None
    line = state.attributes["lines"][1]
    assert (line["status"], line["reason"]) == (NOT_COMPARED, "no card held for 2026-12")


@pytest.mark.freeze_time("2026-11-24 12:00:00+01:00")
async def test_without_a_bill_nothing_is_checked(hass: HomeAssistant) -> None:
    """No sensor and no card, and naming no bill once named removes its
    sensor; the bill's months are not fetched."""
    hass.states.async_set(_BILL_ENTITY, "2000.00", _attributes(BILL))
    entry = await _setup(hass, DATA)
    assert _check_entity(hass, entry) is not None
    data = {key: value for key, value in DATA.items() if key != CONF_BILL_ENTITY}
    with _eneco(await _fetched_index()) as rows:
        hass.config_entries.async_update_entry(entry, data=data)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.bill_check is None
    assert _check_entity(hass, entry) is None
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"bill_lines_off_{entry.entry_id}") is None
    assert not [call for call in rows.call_args_list if call.args[4].startswith("2025")]


@pytest.mark.freeze_time("2026-11-24 12:00:00+01:00")
async def test_naming_a_bill_leaves_the_priced_settings_alone(hass: HomeAssistant) -> None:
    """The bill to check prices nothing: the figures held and the history
    drawn under the settings stay theirs."""
    hass.states.async_set(_BILL_ENTITY, "2000.00", _attributes(BILL))
    entry = await _setup(hass, DATA)
    named = entry.runtime_data._settings_digest()
    data = {key: value for key, value in DATA.items() if key != CONF_BILL_ENTITY}
    with _eneco(await _fetched_index()):
        hass.config_entries.async_update_entry(entry, data=data)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data._settings_digest() == named


@pytest.mark.freeze_time("2026-11-24 12:00:00+01:00")
async def test_the_card_stays_while_the_bill_sensor_shows_no_bill(hass: HomeAssistant) -> None:
    """As on a restart before the Eneco integration has set up: the card,
    which the user may have chosen to ignore, is not deleted and raised
    again moments later."""
    _register(hass)
    hass.states.async_set(_BILL_ENTITY, "2000.00", _attributes(BILL))
    entry = await _setup(hass, DATA)
    key = f"bill_lines_off_{entry.entry_id}"
    ir.async_ignore_issue(hass, DOMAIN, key, True)
    hass.states.async_set(_BILL_ENTITY, "unavailable", {})
    await hass.async_block_till_done()
    with _eneco(await _fetched_index()):
        await entry.runtime_data.async_reprice(lambda: True)
        await hass.async_block_till_done()
    entity = _check_entity(hass, entry)
    assert entity is not None
    state = hass.states.get(entity)
    assert state is not None
    assert state.state == "unknown"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, key)
    assert issue is not None
    assert issue.dismissed_version is not None


@pytest.mark.freeze_time("2026-11-24 12:00:00+01:00")
async def test_the_card_goes_with_a_bill_sensor_removed(hass: HomeAssistant) -> None:
    """A sensor gone from the entity registry shows no bill again."""
    _register(hass)
    hass.states.async_set(_BILL_ENTITY, "2000.00", _attributes(BILL))
    entry = await _setup(hass, DATA)
    key = f"bill_lines_off_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, key) is not None
    er.async_get(hass).async_remove(_BILL_ENTITY)
    hass.states.async_remove(_BILL_ENTITY)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, key) is None


@pytest.mark.freeze_time("2026-11-24 12:00:00+01:00")
async def test_a_renamed_bill_sensor_is_followed(hass: HomeAssistant) -> None:
    """The entry checks the bill under its new id, and the card, which the
    user may have chosen to ignore, is not deleted on the way."""
    _register(hass)
    hass.states.async_set(_BILL_ENTITY, "2000.00", _attributes(BILL))
    entry = await _setup(hass, DATA)
    key = f"bill_lines_off_{entry.entry_id}"
    ir.async_ignore_issue(hass, DOMAIN, key, True)
    renamed = "sensor.gas_last_bill_2"
    with _eneco(await _fetched_index()):
        er.async_get(hass).async_update_entity(_BILL_ENTITY, new_entity_id=renamed)
        hass.states.async_remove(_BILL_ENTITY)
        hass.states.async_set(renamed, "2000.00", _attributes(BILL))
        await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data[CONF_BILL_ENTITY] == renamed
    check = entry.runtime_data.bill_check
    assert check is not None and check.off == 5
    issue = ir.async_get(hass).async_get_issue(DOMAIN, key)
    assert issue is not None
    assert issue.dismissed_version is not None


@pytest.mark.freeze_time("2026-11-24 12:00:00+01:00")
async def test_the_card_goes_with_the_entry(hass: HomeAssistant) -> None:
    hass.states.async_set(_BILL_ENTITY, "2000.00", _attributes(BILL))
    entry = await _setup(hass, DATA)
    key = f"bill_lines_off_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, key) is not None
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, key) is None
