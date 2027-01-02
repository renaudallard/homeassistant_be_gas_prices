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

"""scripts/live_check.py: the daily check of every registered card.

The snapshots are synthetic and their figures round numbers, chosen to show
one rule each; none of them is a regulator's figure.
"""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
import yaml  # type: ignore[import-untyped]
from freezegun.api import FrozenDateTimeFactory

from custom_components.be_gas_prices import calorific, excise_law, fluvius, tarbel
from custom_components.be_gas_prices.providers import _moved
from custom_components.be_gas_prices.providers._network import excise_bands
from custom_components.be_gas_prices.providers._pdf import TURNED_AWAY
from custom_components.be_gas_prices.providers._rates import Contract, FixedRates, IndexedRates
from custom_components.be_gas_prices.providers._resolve import law_contribution, law_excise
from custom_components.be_gas_prices.providers.base import (
    CardNotListedError,
    CardNotReadableError,
    DsoOverlay,
    DsoTier,
    ExtractorError,
    SheetNetwork,
    SupplierExtractor,
    SupplierSnapshot,
    TaxOverlay,
    stand_in_name,
)
from custom_components.be_gas_prices.snapshot_codec import snapshot_to_json
from tests import fixture_page

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

# scripts/ is not a package, so it is added to sys.path above rather than
# imported by dotted path; mypy cannot follow that.
import live_check as lc  # type: ignore[import-not-found]
from card_texts import in_daemon_thread  # type: ignore[import-not-found]

TODAY = date(2026, 9, 29)
Fetch = Callable[[Any, str, str], Awaitable[SupplierSnapshot]]


@pytest.fixture(autouse=True)
def _synthetic_fluvius_fee() -> None:
    """The sheet's fee the synthetic cards print, so the fleet is measured
    against it as against the real one."""
    fluvius._cache.clear()
    fluvius._cache[2026] = 18.5 / 1.06


def _snapshot(
    supplier: str,
    *,
    label: str = "2026-09",
    t1_prop: float = 0.0227,
    transport: float = 0.00165,
    metering: float = 18.5,
    excise: tuple[float, float | None] = (0.0109, 0.0118),
    contribution: float = 0.0,
    connection_fee: float = 0.0,
    osp: dict[str, float] | None = None,
    energy: Any = None,
    # Any date: only a card without one is checked differently.
    valid_until: date | None = date(2026, 9, 30),
) -> SupplierSnapshot:
    return SupplierSnapshot(
        supplier=supplier,
        contract=f"{supplier}_fix",
        energy=energy or FixedRates(price=0.08, yearly_fixed_fee=50.0),
        dsos={
            "fluvius_kempen": DsoOverlay(
                tiers={
                    "t1": DsoTier(fixed_per_year=16.0, proportional=t1_prop),
                    "t2": DsoTier(fixed_per_year=86.0, proportional=0.0088),
                },
                transport=transport,
                metering_per_year=metering,
            )
        },
        taxes=TaxOverlay(
            excise_bands=excise_bands(*excise),
            energy_contribution=contribution,
            connection_fee=connection_fee,
            osp_by_caliber=osp,
        ),
        source_url=f"https://{supplier}.test/card.pdf",
        publication_label=label,
        valid_until=valid_until,
    )


def _extractor(
    sid: str,
    fetch: Fetch | None = None,
    *,
    module: str | None = None,
    regions: frozenset[str] = frozenset({"flanders"}),
    **kwargs: Any,
) -> SupplierExtractor:
    """A supplier whose fetch lives in its own module, as each real one does;
    ``module`` puts several on one, as the brands of one platform are."""

    async def default(_session: Any, _contract: str, _region: str) -> SupplierSnapshot:
        return _snapshot(sid)

    chosen = fetch or default

    async def fetched(session: Any, contract: str, region: str) -> SupplierSnapshot:
        return await chosen(session, contract, region)

    fetched.__module__ = module or f"providers.{sid}"
    return SupplierExtractor(
        id=sid,
        label=sid,
        contracts=(Contract(id=f"{sid}_fix", label=sid, kind="fixed", regions=regions),),
        fetch=fetched,
        **kwargs,
    )


def _card(snapshot: SupplierSnapshot, region: str = "flanders", module: str | None = None) -> Any:
    return lc.Card(
        _extractor(snapshot.supplier, module=module), f"{snapshot.supplier}_fix", region, snapshot
    )


def _failing(checks: list[Any]) -> dict[str, str]:
    return {c.label: c.detail for c in checks if c.status == "fail"}


def test_a_dso_row_without_t2_fails_unless_documented() -> None:
    """Most households are on T2: a row the parser could not give one leaves
    them unpriced, which no fleet figure would show."""
    snapshot = _snapshot("dots")
    row = snapshot.dsos["fluvius_kempen"]
    cut = replace(
        snapshot,
        dsos={"fluvius_kempen": replace(row, tiers={"t1": row.tiers["t1"]})},
    )
    today = date(2026, 10, 19)
    assert lc._tiers("dots/x/flanders", _extractor("dots"), snapshot, today).status == "ok"
    check = lc._tiers("dots/x/flanders", _extractor("dots"), cut, today)
    assert (check.status, check.detail) == ("fail", "fluvius_kempen: no T2 term read")
    limburg = replace(cut, dsos={"fluvius_limburg": cut.dsos["fluvius_kempen"]})
    assert lc._tiers("dots/x/flanders", _extractor("dots"), limburg, today).status == "notice"
    assert lc._tiers("x/x/flanders", _extractor("acme"), limburg, today).status == "fail"


# A card's label and end date, the day it is met on, the month its figures
# are compared in and whether an allowance for the 2026 tariff year covers it.
_TARIFF_YEAR_CASES = [
    pytest.param("2026-12", date(2026, 12, 31), date(2026, 12, 31), "2026-12", True, id="december"),
    # Still the card served, and accepted as fresh, in the first days of 2027.
    pytest.param("2026-12", date(2026, 12, 31), date(2027, 1, 1), "2026-12", True, id="on-1-jan"),
    pytest.param("2026-12", date(2026, 12, 31), date(2027, 1, 5), "2026-12", True, id="on-5-jan"),
    # A 2027 card printing the 2026 figure is news again.
    pytest.param("2027-01", date(2027, 1, 31), date(2027, 1, 1), "2027-01", False, id="january"),
    pytest.param("2027-01", date(2027, 1, 31), date(2027, 1, 6), "2027-01", False, id="on-6-jan"),
    pytest.param("2027-12", date(2027, 12, 31), date(2028, 1, 2), "2027-12", False, id="in-2028"),
    # A card with no end date not reissued is January's card from the 6th.
    pytest.param("2026-12", None, date(2027, 1, 5), "2026-12", True, id="undated-on-5-jan"),
    pytest.param("2026-12", None, date(2027, 1, 6), "2027-01", False, id="undated-on-6-jan"),
    # A dated 2026 card met later is a stale card, which its card month row
    # fails: its figure is still the 2026 one already known.
    pytest.param("2026-12", date(2026, 12, 31), date(2027, 1, 6), "2026-12", True, id="stale"),
    pytest.param("2026-09", date(2026, 9, 30), date(2028, 1, 2), "2026-09", True, id="long-stale"),
]


@pytest.mark.parametrize(
    ("label", "valid_until", "today", "compared", "allowed"), _TARIFF_YEAR_CASES
)
def test_a_documented_missing_t2_lapses_with_the_tariff_year_of_its_card(
    label: str, valid_until: date | None, today: date, compared: str, allowed: bool
) -> None:
    """Dots' Limburg row is allowed on the 2026 cards. Lapsing on the day of
    the run failed December's card from 1 January, while it was still the
    one served."""
    snapshot = _snapshot("dots", label=label, valid_until=valid_until)
    row = snapshot.dsos["fluvius_kempen"]
    limburg = replace(
        snapshot, dsos={"fluvius_limburg": replace(row, tiers={"t1": row.tiers["t1"]})}
    )
    assert lc._figure_month(limburg, today) == compared
    check = lc._tiers("dots/x/flanders", _extractor("dots"), limburg, today)
    assert check.status == ("notice" if allowed else "fail")


def test_a_card_printing_no_gas_excise_gives_no_excise_figure() -> None:
    """EnergyVision's Walloon fixed card prints the electricity excise in
    place of the gas one, which is not read: nothing to measure."""
    snapshot = _snapshot("gamma")
    card = _card(replace(snapshot, taxes=replace(snapshot.taxes, excise_bands=())))
    names = {figure.name for figure in lc.figures(card, TODAY)}
    assert "transport" in names
    assert not any("excise" in name for name in names)


def test_the_social_tariff_gives_the_fleet_no_figure() -> None:
    """Its network part is the CREG's flat one and its excise the protected
    customer's: counted with the operators' terms, every one would be a
    departure."""
    assert list(lc.figures(_card(_snapshot("social")), TODAY)) == []


def test_a_figure_rounded_to_fewer_digits_is_the_same_figure() -> None:
    kwh, year = "EUR/kWh", "EUR/year"
    assert lc.agree(0.0227, 0.0227489, kwh)
    assert lc.agree(0.02275, 0.0227489, kwh)
    assert lc.agree(0.00165, 0.0016536, kwh)
    assert not lc.agree(0.0212, 0.0227489, kwh)
    assert not lc.agree(12.54, 12.59, year)
    assert not lc.agree(0.000075, 0.00075, kwh)
    # Zero is exact: a levy left at zero is not a levy rounded away.
    assert not lc.agree(0.0, 0.000075, kwh)
    assert lc.agree(0.0, 0.0, kwh)


def test_a_trailing_zero_lost_in_reading_does_not_widen_a_figure() -> None:
    """ "2,20" reads back as 0.022, which looks like a figure printed to a
    tenth of a cent; it was printed to a hundredth, and 2,115 is not it."""
    assert lc.agree(0.022, 0.02206, "EUR/kWh")
    assert not lc.agree(0.022, 0.02115, "EUR/kWh")
    assert not lc.agree(18.0, 18.92, "EUR/year")
    cards = [
        _card(_snapshot("alpha", t1_prop=0.0220)),
        _card(_snapshot("beta", t1_prop=0.02206)),
        _card(_snapshot("gamma", t1_prop=0.0221)),
        _card(_snapshot("delta", t1_prop=0.02115)),
    ]
    assert list(_failing(lc.consensus(cards))) == [
        "delta: fluvius_kempen T1 proportional for 2026-09"
    ]


async def _no_sleep(_seconds: float) -> None:
    return None


def test_the_card_that_departs_from_the_fleet_is_reported() -> None:
    cards = [
        _card(_snapshot("alpha", t1_prop=0.0227489)),
        _card(_snapshot("beta", t1_prop=0.0227)),
        _card(_snapshot("gamma", t1_prop=0.02275)),
        _card(_snapshot("delta", t1_prop=0.0212)),
    ]
    failing = _failing(lc.consensus(cards))
    assert list(failing) == ["delta: fluvius_kempen T1 proportional for 2026-09"]
    assert failing["delta: fluvius_kempen T1 proportional for 2026-09"] == (
        "prints 2.12 c EUR/kWh on delta_fix/flanders where alpha, beta, gamma print "
        "2.27489 c EUR/kWh"
    )


def test_two_against_two_is_no_verdict() -> None:
    cards = [
        _card(_snapshot("alpha", metering=18.5)),
        _card(_snapshot("beta", metering=18.5)),
        _card(_snapshot("gamma", metering=19.5)),
        _card(_snapshot("delta", metering=19.5)),
    ]
    checks = lc.consensus(cards)
    assert _failing(checks) == {}
    notices = {c.label: c.detail for c in checks if c.status == "notice"}
    assert notices == {
        "fleet: fluvius_kempen metering for 2026-09": (
            "no majority: 18.5 EUR/year on alpha, beta; 19.5 EUR/year on delta, gamma"
        )
    }


def test_a_coarse_figure_neither_hides_a_stale_one_nor_fails_the_law() -> None:
    """July 2026's excise above 12 000 kWh is the law's 0,989139 c EUR/kWh.
    Two cards print 0,9891, two round it to 0,99 and one still prints the
    second quarter's 0,9864: the 0,99 agrees with both, and taken for the
    consensus it passed the stale card and failed the law. Nor does one
    card's own digits make the consensus: EBEM's 0,105764 for the 0,1057668
    the others round failed the law's energy contribution."""

    def card(sid: str, high: float, contribution: float) -> Any:
        return _card(
            _snapshot(sid, label="2026-07", excise=(0.0087238, high), contribution=contribution)
        )

    checks = lc.consensus(
        [
            card("alpha", 0.009891, 0.0010577),
            card("beta", 0.009891, 0.0010577),
            card("gamma", 0.0099, 0.001058),
            card("delta", 0.0099, 0.001058),
            card("epsilon", 0.009864, 0.00105764),
        ]
    )
    assert _failing(checks) == {}
    assert [c.label for c in checks if c.status == "notice"] == [
        "federal: energy contribution for 2026-07 against the law",
        "epsilon: federal excise above 12000 kWh for 2026-07",
    ]


def test_a_finer_figure_a_coarse_consensus_hides_is_compared_with_the_bill() -> None:
    """Three cards round the excise to 0,99 and one prints 0,9891, while the
    integration bills a stale 0,9864: the 0,99 agrees with both, so the one
    finer figure is all that tells, a notice since one voter is no
    majority."""
    cards = [
        _card(_snapshot(sid, label="2026-07", excise=(0.0087238, high), contribution=0.0010577))
        for sid, high in (
            ("alpha", 0.0099),
            ("beta", 0.0099),
            ("gamma", 0.0099),
            ("delta", 0.009891),
        )
    ]
    billed = lc._billed

    def stale(first: Any) -> tuple[float, str] | None:
        return (0.009864, "the law") if first.name == lc._EXCISE_HIGH else billed(first)

    with patch.object(lc, "_billed", stale):
        checks = lc.consensus(cards)
    assert _failing(checks) == {}
    notices = {c.label: c.detail for c in checks if c.status == "notice"}
    assert notices["federal: excise above 12000 kWh for 2026-07 against the law"] == (
        "delta print 0.9891 c EUR/kWh where the integration bills 0.9864 c EUR/kWh; "
        "the others print fewer digits"
    )


def test_a_coarse_consensus_over_finer_figures_that_disagree_is_no_verdict() -> None:
    """Three cards print Sibelga's T2 as 1,45, one as 1,447 and one misprints
    1,457: the 1,45 agrees with both and cannot tell which is right, so the
    misprint is reported rather than passed."""
    cards = [
        _card(_snapshot(sid, t1_prop=t1_prop))
        for sid, t1_prop in (
            ("alpha", 0.0145),
            ("beta", 0.0145),
            ("gamma", 0.0145),
            ("delta", 0.01447),
            ("epsilon", 0.01457),
        )
    ]
    checks = lc.consensus(cards)
    assert _failing(checks) == {}
    assert {c.label: c.detail for c in checks if c.status == "notice"} == {
        "fleet: fluvius_kempen T1 proportional for 2026-09": (
            "no majority: 1.447 c EUR/kWh on delta; 1.45 c EUR/kWh on alpha, beta, gamma; "
            "1.457 c EUR/kWh on epsilon"
        )
    }


def test_two_cards_alike_do_not_outvote_three_printing_another_figure_differently() -> None:
    """Three cards print Kempen's T1 to five, four and two decimals, two
    still print 2025's alike: the three agree, and the two depart."""
    cards = [
        _card(_snapshot(sid, t1_prop=t1_prop))
        for sid, t1_prop in (
            ("alpha", 0.0227489),
            ("beta", 0.022749),
            ("gamma", 0.0227),
            ("delta", 0.0212),
            ("epsilon", 0.0212),
        )
    ]
    assert sorted(_failing(lc.consensus(cards))) == [
        "delta: fluvius_kempen T1 proportional for 2026-09",
        "epsilon: fluvius_kempen T1 proportional for 2026-09",
    ]


def test_brands_on_one_template_count_once() -> None:
    """Three brands read by one module print one wrong figure; the two
    suppliers reading their own cards are the majority."""
    cards = [
        _card(_snapshot("alpha")),
        _card(_snapshot("beta")),
        *(
            _card(_snapshot(brand, metering=17.0), module="providers.platform")
            for brand in ("b1", "b2", "b3")
        ),
    ]
    assert sorted(_failing(lc.consensus(cards))) == [
        f"{brand}: fluvius_kempen metering for 2026-09" for brand in ("b1", "b2", "b3")
    ]


def test_a_federal_levy_the_law_sets_for_the_month_is_a_notice() -> None:
    """The law read from Justel sets September 2026's excise, so a stale
    excise is not billed and does not fail. With the law unread, February
    2027 is past const.py's table, and the card's figure would be billed."""

    def fleet(label: str) -> list[Any]:
        return [
            _card(_snapshot("alpha", label=label)),
            _card(_snapshot("beta", label=label)),
            _card(_snapshot("gamma", label=label, excise=(0.0087, 0.0095), contribution=0.0011)),
        ]

    inside = lc.consensus(fleet("2026-09"))
    assert _failing(inside) == {}
    assert {c.label for c in inside if c.status == "notice"} == {
        "gamma: federal excise up to 12000 kWh for 2026-09",
        "gamma: federal excise above 12000 kWh for 2026-09",
        "gamma: federal energy contribution for 2026-09",
    }
    excise_law._HELD.clear()
    outside = lc.consensus(fleet("2027-02"))
    assert sorted(_failing(outside)) == [
        "gamma: federal excise above 12000 kWh for 2027-02",
        "gamma: federal excise up to 12000 kWh for 2027-02",
    ]
    # The contribution stays zero by law from August 2026 on.
    assert [c.status for c in outside if "contribution" in c.label] == ["notice"]


def test_a_fleet_printing_an_energy_contribution_again_fails_against_the_law() -> None:
    """The integration bills none from August 2026: a levy brought back
    would go unbilled. Before August the fleet's 0,10577 is the law's."""

    def fleet(label: str, contribution: float) -> list[Any]:
        return [
            _card(_snapshot(supplier, label=label, contribution=contribution))
            for supplier in ("alpha", "beta", "gamma")
        ]

    assert _failing(lc.consensus(fleet("2026-11", 0.0010577))) == {
        "federal: energy contribution for 2026-11 against the law": (
            "alpha, beta, gamma print 0.10577 c EUR/kWh where the integration bills 0 c EUR/kWh"
        )
    }
    # The synthetic excise is August's, so July's fails on its own.
    july = _failing(lc.consensus(fleet("2026-07", 0.0010577)))
    assert not any("contribution" in label for label in july)
    assert _failing(lc.consensus(fleet("2026-11", 0.0))) == {}


def test_a_fluvius_card_without_data_management_waits_on_a_sheet_that_did_not_answer() -> None:
    """Fluvius did not answer, so no fee is held: a row printing none is
    transient, never filed, as on 2026-10-19 when the runner's DNS timed out
    on www.fluvius.be. A row printing another fee still fails."""
    fluvius._cache.clear()

    def fleet(metering: float) -> list[Any]:
        return [
            _card(_snapshot("alpha", label="2026-10")),
            _card(_snapshot("beta", label="2026-10")),
            _card(_snapshot("gamma", label="2026-10", metering=metering)),
        ]

    excise_law._HELD.clear()
    tarbel._HELD.clear()
    unread = lc.consensus(fleet(0.0), date(2026, 10, 19), sheet_unread=True)
    [check] = [c for c in unread if "metering" in c.label]
    assert (check.label, check.status) == (
        "gamma: fluvius_kempen metering for 2026-10",
        "transient",
    )
    assert check.detail.endswith("; the Fluvius sheet could not be fetched")
    assert list(_failing(lc.consensus(fleet(0.0), date(2026, 10, 19)))) == [
        "gamma: fluvius_kempen metering for 2026-10"
    ]
    assert list(_failing(lc.consensus(fleet(17.0), date(2026, 10, 19), sheet_unread=True))) == [
        "gamma: fluvius_kempen metering for 2026-10"
    ]


def test_a_fluvius_card_without_data_management_is_a_notice_in_its_year() -> None:
    """The integration bills the regulated fee where a Fluvius row prints
    none, for the tariff year const.py knows; a wrong fee that is printed is
    billed, and so is a missing one past that year."""
    # The synthetic excise is not 2027's: measured against the law here, it
    # would fail on its own.
    excise_law._HELD.clear()

    def fleet(label: str, metering: float) -> list[Any]:
        return [
            _card(_snapshot("alpha", label=label)),
            _card(_snapshot("beta", label=label)),
            _card(_snapshot("gamma", label=label, metering=metering)),
        ]

    inside = lc.consensus(fleet("2026-09", 0.0))
    assert _failing(inside) == {}
    assert [(c.label, c.status) for c in inside] == [
        ("gamma: fluvius_kempen metering for 2026-09", "notice")
    ]
    assert list(_failing(lc.consensus(fleet("2026-09", 17.0)))) == [
        "gamma: fluvius_kempen metering for 2026-09"
    ]
    assert list(_failing(lc.consensus(fleet("2027-02", 0.0)))) == [
        "gamma: fluvius_kempen metering for 2027-02"
    ]


def test_a_fluvius_fleet_printing_another_fee_than_the_sheet_fails() -> None:
    """The fee a card leaves out is billed from the sheet: most cards
    printing another one means the sheet was misread or changed."""
    cards = [_card(_snapshot(sid, metering=19.5)) for sid in ("alpha", "beta")]
    assert list(_failing(lc.consensus(cards))) == [
        "fluvius_kempen: metering for 2026-09 against the Fluvius sheet"
    ]


def _network(t1_prop: float = 0.0227 / 1.06) -> SheetNetwork:
    """A sheet giving, with 6% VAT, what ``_snapshot`` prints for Kempen."""
    return SheetNetwork(
        t1_fixed=16.0 / 1.06,
        t1_proportional=t1_prop,
        t2_fixed=86.0 / 1.06,
        t2_proportional=0.0088 / 1.06,
        metering_per_year=18.5 / 1.06,
    )


def test_a_sheet_giving_what_the_fleet_prints_passes() -> None:
    """Each of a sheet's figures on the month's VAT is compared the way two
    cards are, against what most voters print for the DSO."""
    cards = [_card(_snapshot(sid)) for sid in ("alpha", "beta", "gamma")]
    sheets = {"fluvius_kempen": ("fluvius", _network())}
    assert lc.against_sheets(cards, sheets, date(2026, 9, 29)) == []


def test_a_sheet_the_fleet_prints_otherwise_fails() -> None:
    """A misread sheet stays within every bound: only the cards show it, and
    a custom entry taking its network from the sheet is billed it."""
    cards = [_card(_snapshot(sid)) for sid in ("alpha", "beta", "gamma")]
    sheets = {"fluvius_kempen": ("fluvius", _network(t1_prop=0.0088 / 1.06))}
    failing = _failing(lc.against_sheets(cards, sheets, date(2026, 9, 29)))
    assert list(failing) == [
        "fluvius: fluvius_kempen T1 proportional for 2026-09 against the sheet"
    ]
    assert failing[next(iter(failing))].startswith(
        "the sheet gives 0.88 c EUR/kWh with VAT where alpha, beta, gamma print 2.27 c EUR/kWh"
    )


def test_a_fleet_without_a_majority_or_of_another_year_says_nothing_of_a_sheet() -> None:
    """Two voters against two is no verdict on a card, nor on a sheet; and
    the sheets are read for this year, so a month of another one is not
    compared."""
    split = [
        _card(_snapshot("alpha")),
        _card(_snapshot("beta")),
        _card(_snapshot("gamma", t1_prop=0.03)),
        _card(_snapshot("delta", t1_prop=0.03)),
    ]
    sheets = {"fluvius_kempen": ("fluvius", _network(t1_prop=0.0088 / 1.06))}
    assert lc.against_sheets(split, sheets, date(2026, 9, 29)) == []
    whole = [_card(_snapshot(sid)) for sid in ("alpha", "beta", "gamma")]
    assert lc.against_sheets(whole, sheets, date(2027, 1, 2)) == []


def _archived(archive: Path, snapshot: SupplierSnapshot, month: str) -> Path:
    """The archive's row of ``month`` for the card ``_card`` makes of
    ``snapshot``, in a checkout of its own."""
    row = archive / "cards" / snapshot.supplier / f"{snapshot.supplier}_fix" / "flanders"
    row.mkdir(parents=True, exist_ok=True)
    (row / f"{month}.json").write_text(json.dumps(snapshot_to_json(snapshot)), encoding="utf-8")
    return archive


def _energy_row(archive: Path, energy: Any, label: str = "2026-09") -> tuple[str, str]:
    """The status and detail of acme's card on ``energy`` against the rows
    ``archive`` holds for it."""
    (check,) = lc.against_month_before(
        [_card(_snapshot("acme", energy=energy, label=label))], archive
    )
    assert check.label == "acme/acme_fix/flanders: energy leg against the month before"
    return check.status, check.detail


@pytest.mark.parametrize(
    ("fee", "status"),
    [
        (50.0, "ok"),
        # The widest moves a fee made in a month of the archive, 4 times and
        # to a third, are a supplier's own.
        (200.0, "ok"),
        (17.0, "ok"),
        (600.0, "fail"),
        (50.0 / 12, "fail"),
        # A fee a month taken for a year's on a card that also raised it.
        (840.0, "fail"),
        # No fee, where there was one: nothing to read a slip from.
        (0.0, "ok"),
    ],
)
def test_a_fee_a_month_read_as_a_year_s_fails(tmp_path: Path, fee: float, status: str) -> None:
    """No two suppliers share a fee, so the fleet says nothing of it: the
    card's own of the month before does."""
    archive = _archived(tmp_path, _snapshot("acme"), "2026-08")
    assert _energy_row(archive, FixedRates(price=0.08, yearly_fixed_fee=fee))[0] == status


def test_a_price_or_a_formula_s_term_in_another_unit_fails(tmp_path: Path) -> None:
    """EUR/MWh, c EUR/kWh and EUR/kWh are ten, a hundred and a thousand
    apart, and no price, factor or base moved by half of that in a month."""
    fixed = _archived(tmp_path / "fixed", _snapshot("acme"), "2026-08")
    assert _energy_row(fixed, FixedRates(price=0.14, yearly_fixed_fee=50.0)) == ("ok", "2026-08")
    assert _energy_row(fixed, FixedRates(price=0.8, yearly_fixed_fee=50.0)) == (
        "fail",
        "the price is 0.8 EUR/kWh where the 2026-08 card has 0.08, about 10 times more: "
        "a unit read wrong",
    )
    formula = _indexed("M")
    indexed = _archived(tmp_path / "indexed", _snapshot("acme", energy=formula), "2026-08")
    assert _energy_row(indexed, replace(formula, base=0.023, price=0.085))[0] == "ok"
    for slipped in (
        replace(formula, factor=1.0),
        replace(formula, factor=0.0001),
        replace(formula, base=1.0),
        replace(formula, base=0.00001),
        replace(formula, price=0.0005),
    ):
        assert _energy_row(indexed, slipped)[0] == "fail"
    assert _energy_row(indexed, replace(formula, factor=1.0, base=0.0001))[1] == (
        "the factor is 1 EUR/kWh per EUR/MWh where the 2026-08 card has 0.001, about 1000 "
        "times more; the base is 0.0001 EUR/kWh where the 2026-08 card has 0.01, about 100 "
        "times less: a unit read wrong"
    )
    # A base that went from a surcharge to a discount has no ratio to read.
    assert _energy_row(indexed, replace(formula, base=-0.001))[0] == "ok"


def test_a_formula_on_another_index_is_a_notice(tmp_path: Path) -> None:
    """Luminus's BasicFlex moved from TTF DAH RLP M to TTF DAH M in November
    2026: the supplier's to decide, and worth a look."""
    archive = _archived(tmp_path, _snapshot("acme", energy=_indexed("M RLP")), "2026-08")
    assert _energy_row(archive, _indexed("M")) == (
        "notice",
        "priced on M where the 2026-08 card is on M RLP",
    )
    assert _energy_row(archive, replace(_indexed("M"), factor=0.01))[0] == "fail"


def test_a_card_with_no_row_the_month_before_gets_no_energy_row(tmp_path: Path) -> None:
    """A product's first month, a month the archive missed and a run without
    a checkout have nothing to compare; the row is the one of the month
    before the card's own, across a year's end too."""
    card = _card(_snapshot("acme"))
    assert lc.against_month_before([card], None) == []
    assert lc.against_month_before([card], tmp_path) == []
    _archived(tmp_path, _snapshot("acme"), "2026-07")
    assert lc.against_month_before([card], tmp_path) == []
    _archived(tmp_path, _snapshot("acme"), "2025-12")
    assert _energy_row(tmp_path, FixedRates(price=0.08), label="2026-01") == ("ok", "2025-12")
    unlabelled = _card(_snapshot("acme", label="September"))
    assert lc.against_month_before([unlabelled], tmp_path) == []


def test_a_product_that_changed_kind_is_held_to_its_fee_only(tmp_path: Path) -> None:
    """A fixed price that became a formula has no earlier price of its own."""
    archive = _archived(tmp_path, _snapshot("acme"), "2026-08")
    formula = replace(_indexed("M"), price=0.8, yearly_fixed_fee=50.0)
    assert _energy_row(archive, formula) == ("ok", "2026-08")
    assert _energy_row(archive, replace(formula, yearly_fixed_fee=600.0))[0] == "fail"


def test_an_archive_row_that_does_not_read_is_a_notice(tmp_path: Path) -> None:
    archive = _archived(tmp_path, _snapshot("acme"), "2026-08")
    row = archive / "cards" / "acme" / "acme_fix" / "flanders" / "2026-08.json"
    for content in ("{", "[]", '{"schema": 0}'):
        row.write_text(content, encoding="utf-8")
        status, detail = _energy_row(archive, FixedRates(price=0.08))
        assert status == "notice"
        assert detail.startswith("the archive's 2026-08 row does not read: ")


async def test_the_fleet_s_energy_legs_are_held_against_the_archive(tmp_path: Path) -> None:
    async def fetch(_session: Any, _contract: str, _region: str) -> SupplierSnapshot:
        return _snapshot("acme", energy=FixedRates(price=0.08, yearly_fixed_fee=600.0))

    archive = _archived(tmp_path, _snapshot("acme"), "2026-08")
    label = "acme/acme_fix/flanders: energy leg against the month before"
    checks = await lc.check_fleet(None, [_extractor("acme", fetch)], TODAY, sleep=_no_sleep)
    assert label not in {c.label for c in checks}
    checks = await lc.check_fleet(
        None, [_extractor("acme", fetch)], TODAY, sleep=_no_sleep, archive=archive
    )
    assert list(_failing(checks)) == [label]


async def test_each_network_sheet_is_read_before_the_fleet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every Fluvius area, Brugel's sheet and ORES's and RESA's grid valid
    today, through the readers that raise where the integration logs: one row
    per regulator, a sheet not listed or that does not read failing, the
    network transient."""
    from custom_components.be_gas_prices import brugel, cwape

    async def area(_session: Any, year: int, slug: str) -> Any:
        if slug == "west":
            raise ExtractorError("network error fetching the listing: timeout")
        if slug == "limburg":
            raise CardNotListedError(f"Fluvius lists no {year} gas tariff sheet")
        return None if slug == "kempen" else _network()

    async def sheet(_session: Any, year: int) -> Any:
        return _network()

    async def listing(_session: Any) -> list[str]:
        return ["listed"]

    grid = cwape.GridNetwork(date(2026, 1, 1), date(2026, 12, 31), _network())

    async def grids(_session: Any, _docs: Any, year: int, dso: str) -> list[Any]:
        return [grid] if dso == "ores" else []

    monkeypatch.setattr(fluvius, "read_area_network", area)
    monkeypatch.setattr(brugel, "read_network", sheet)
    monkeypatch.setattr(cwape, "read_listing", listing)
    monkeypatch.setattr(cwape, "read_grids", grids)
    sheets, checks = await lc.read_network_sheets(None, date(2026, 9, 29), sleep=_no_sleep)
    assert sorted(sheets) == sorted(
        {*fluvius._AREA_SLUGS} - {"fluvius_kempen", "fluvius_limburg", "fluvius_west"}
        | {"sibelga", "ores"}
    )
    assert sheets["ores"] == ("cwape", grid.network)
    rows = {c.label: (c.status, c.detail) for c in checks}
    assert rows["fluvius: 2026 gas network sheets"][0] == "fail"
    assert "fluvius_kempen: listed and not read" in rows["fluvius: 2026 gas network sheets"][1]
    assert (
        "fluvius_limburg: CardNotListedError: Fluvius lists no 2026"
        in rows["fluvius: 2026 gas network sheets"][1]
    )
    assert (
        "fluvius_west: ExtractorError: network error" in rows["fluvius: 2026 gas network sheets"][1]
    )
    assert rows["brugel: 2026 gas network sheet"] == ("ok", "")
    assert rows["cwape: 2026 gas network grids"][0] == "fail"
    assert "resa: no grid listed or read" in rows["cwape: 2026 gas network grids"][1]


async def test_next_year_s_grid_is_the_one_valid_on_its_first_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read for another year, the CWaPE grid kept is the one valid on that
    year's 1 January, and the rows carry that year."""
    from custom_components.be_gas_prices import brugel, cwape

    asked: list[date] = []

    async def none(*_args: Any) -> None:
        return None

    async def listing(_session: Any) -> list[str]:
        return ["listed"]

    async def grids(_session: Any, _docs: Any, year: int, dso: str) -> list[Any]:
        return [cwape.GridNetwork(date(year, 1, 1), date(year, 12, 31), _network())]

    def valid_on(found: list[Any], day: date) -> Any:
        asked.append(day)
        return found[0]

    monkeypatch.setattr(fluvius, "read_area_network", none)
    monkeypatch.setattr(brugel, "read_network", none)
    monkeypatch.setattr(cwape, "read_listing", listing)
    monkeypatch.setattr(cwape, "read_grids", grids)
    monkeypatch.setattr(cwape, "valid_on", valid_on)
    sheets, checks = await lc.read_network_sheets(
        None, date(2026, 12, 20), year=2027, sleep=_no_sleep
    )
    assert set(asked) == {date(2027, 1, 1)}
    assert {"ores", "resa"} <= set(sheets)
    assert {c.label for c in checks} == {
        "fluvius: 2027 gas network sheets",
        "brugel: 2027 gas network sheet",
        "cwape: 2027 gas network grids",
    }


async def test_next_year_s_sheets_are_notices_from_15_december(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing is asked before 15 December; from then next year's fee sheet
    and network sheets are read, and one the readers do not find is a
    notice, never a failure, since it may simply not be out yet."""
    asked: list[tuple[str, int | None]] = []

    async def check_fluvius_sheet(_session: Any, year: int, **_kwargs: Any) -> Any:
        asked.append(("fee", year))
        return lc.Check(f"fluvius: {year} gas tariff sheet", "fail", "not listed")

    async def read_network_sheets(
        _session: Any, _today: date, *, year: int | None = None, **_kwargs: Any
    ) -> Any:
        asked.append(("network", year))
        return {}, [
            lc.Check(f"brugel: {year} gas network sheet", "fail", "sibelga: does not read"),
            lc.Check(f"cwape: {year} gas network grids", "ok"),
            lc.Check(f"fluvius: {year} gas network sheets", "transient", "west: timeout"),
        ]

    monkeypatch.setattr(lc, "check_fluvius_sheet", check_fluvius_sheet)
    monkeypatch.setattr(lc, "read_network_sheets", read_network_sheets)
    assert await lc.check_next_year_sheets(None, date(2026, 12, 14)) == []
    assert asked == []
    rows = {
        c.label: (c.status, c.detail)
        for c in await lc.check_next_year_sheets(None, date(2026, 12, 15))
    }
    assert asked == [("fee", 2027), ("network", 2027)]
    assert rows["fluvius: 2027 gas tariff sheet"] == (
        "notice",
        "not listed; next year's, not filed yet",
    )
    assert rows["brugel: 2027 gas network sheet"][0] == "notice"
    assert rows["cwape: 2027 gas network grids"] == ("ok", "")
    assert rows["fluvius: 2027 gas network sheets"][0] == "transient"


@pytest.mark.parametrize(
    ("fee", "status", "unread"),
    [
        (17.85, "ok", False),
        (None, "fail", False),
        (CardNotListedError("Fluvius lists no 2026 gas tariff sheet"), "fail", False),
        (ExtractorError("HTTP 503 fetching https://www.fluvius.be"), "transient", True),
        (ExtractorError("HTTP 403 fetching https://www.fluvius.be"), "fail", True),
    ],
)
async def test_this_year_s_fluvius_sheet_is_read_before_the_fleet(
    monkeypatch: pytest.MonkeyPatch, fee: float | Exception | None, status: str, unread: bool
) -> None:
    """Held for the fleet when it reads; no sheet or no fee fails, since a
    Flemish card's missing fee then goes unbilled; the network is transient.
    Fluvius refused GitHub's machines from 22 to 25 October 2026: that fails,
    but the cards that leave the fee out are not to blame."""

    async def fetch_fee(*_args: Any, **_kwargs: Any) -> float | None:
        if isinstance(fee, Exception):
            raise fee
        return fee

    monkeypatch.setattr(fluvius, "fetch_fee", fetch_fee)
    fluvius._cache.clear()
    check = await lc.check_fluvius_sheet(None, 2026, sleep=_no_sleep)
    assert (check.label, check.status) == ("fluvius: 2026 gas tariff sheet", status)
    assert check.unread is unread
    assert fluvius.data_management_fee(2026) == (17.85 if status == "ok" else None)


def _stating(snapshot: SupplierSnapshot, rate: float) -> SupplierSnapshot:
    return replace(snapshot, taxes=replace(snapshot.taxes, card_vat_rate=rate))


def test_the_vat_rate_the_cards_state_is_measured_against_the_law() -> None:
    """A card stating another rate is billed on it, so it fails; the fleet
    stating another rate than the month's (const.py's 6 % while no VAT table
    is held) fails against the law, since every card that states none is
    billed on that. A card that states no rate does not vote."""
    fleet = [_card(_stating(_snapshot(sid), 0.06)) for sid in ("alpha", "beta")]
    assert _failing(lc.consensus([*fleet, _card(_snapshot("delta"))])) == {}
    odd = _card(_stating(_snapshot("gamma"), 0.12))
    assert list(_failing(lc.consensus([*fleet, odd]))) == ["gamma: federal VAT rate for 2026-09"]
    raised = [_card(_stating(_snapshot(sid), 0.09)) for sid in ("alpha", "beta")]
    [(label, detail)] = _failing(lc.consensus(raised)).items()
    assert label == "federal: VAT rate for 2026-09 against the law"
    assert detail == "alpha, beta print 9 % where the integration bills 6 %"


def _vat_table(directory: Path, rates: dict[str, float]) -> Path:
    """``vat.json`` as the card archive writes it, in ``directory``."""
    table = {"residential": {month: {"rate": rate} for month, rate in rates.items()}}
    (directory / "vat.json").write_text(json.dumps(table), encoding="utf-8")
    return directory


def test_the_vat_table_is_read_from_the_archive_s_checkout(tmp_path: Path) -> None:
    """Held for the fleet when it reads. No checkout or no table is a
    notice, the figures being measured on 6 % as an installation without
    one bills them; a table that does not read fails."""
    assert lc.check_vat_table(None).status == "notice"
    assert lc.check_vat_table(tmp_path).status == "notice"
    (tmp_path / "vat.json").write_text("{", encoding="utf-8")
    assert lc.check_vat_table(tmp_path).status == "fail"
    (tmp_path / "vat.json").write_text(json.dumps({"rates": {}}), encoding="utf-8")
    assert lc.check_vat_table(tmp_path).status == "fail"
    assert lc.residential_vat(date(2026, 9, 1)) == 0.06
    check = lc.check_vat_table(_vat_table(tmp_path, {"2026-09": 0.21}))
    assert (check.label, check.status) == ("archive: VAT table", "ok")
    assert lc.residential_vat(date(2026, 9, 1)) == 0.21


def test_the_law_s_figures_are_measured_on_the_month_s_vat_rate(tmp_path: Path) -> None:
    """The integration bills the law's figures, the sheet's fee and a card
    stating no rate on the month's rate in the archive's VAT table, so the
    fleet is measured on it too."""
    low, high = law_excise(date(2026, 9, 1)) or (0.0, 0.0)
    fleet = [
        _card(
            _stating(
                _snapshot(
                    sid,
                    excise=(round(low * 1.21, 7), round(high * 1.21, 7)),
                    metering=round(18.5 / 1.06 * 1.21, 2),
                ),
                0.21,
            )
        )
        for sid in ("alpha", "beta")
    ]
    # The contribution is zero from August 2026.
    contribution = law_contribution(date(2026, 7, 1)) or 0.0
    assert contribution
    fleet += [
        _card(
            _stating(
                _snapshot(sid, label="2026-07", contribution=round(contribution * 1.21, 7)),
                0.21,
            )
        )
        for sid in ("alpha", "beta")
    ]
    billed = {
        "federal: VAT rate for 2026-09 against the law",
        "federal: excise up to 12000 kWh for 2026-09 against the law",
        "federal: excise above 12000 kWh for 2026-09 against the law",
        "fluvius_kempen: metering for 2026-09 against the Fluvius sheet",
        "federal: energy contribution for 2026-07 against the law",
    }
    assert billed <= set(_failing(lc.consensus(fleet)))
    lc.check_vat_table(_vat_table(tmp_path, {"2026-07": 0.21}))
    assert not billed & set(_failing(lc.consensus(fleet)))


def test_a_documented_card_error_is_a_notice_while_the_card_prints_it() -> None:
    """EBEM's Kempen T1 of 2,12 is documented; another figure from EBEM, or
    the same one from another supplier, is a new departure."""

    def fleet(supplier: str, t1_prop: float) -> list[Any]:
        return [
            _card(_snapshot("alpha", t1_prop=0.0227489)),
            _card(_snapshot("beta", t1_prop=0.0227)),
            _card(_snapshot(supplier, t1_prop=t1_prop)),
        ]

    today = date(2026, 10, 8)
    known = lc.consensus(fleet("ebem", 0.0212), today)
    assert _failing(known) == {}
    [notice] = [c for c in known if c.status == "notice"]
    assert notice.label == "ebem: fluvius_kempen T1 proportional for 2026-09"
    assert notice.detail.endswith(
        "; a known card error (the 2025 figure kept in 2026), see docs/providers/ebem.md"
    )
    assert list(_failing(lc.consensus(fleet("ebem", 0.0200), today))) == [
        "ebem: fluvius_kempen T1 proportional for 2026-09"
    ]
    assert list(_failing(lc.consensus(fleet("gamma", 0.0212), today))) == [
        "gamma: fluvius_kempen T1 proportional for 2026-09"
    ]


def _with_t3(
    snapshot: SupplierSnapshot, proportional: float = 0.0055, dso: str = "fluvius_kempen"
) -> SupplierSnapshot:
    """``snapshot`` with a third tier, on ``dso`` in place of Kempen."""
    row = snapshot.dsos["fluvius_kempen"]
    third = DsoTier(fixed_per_year=560.0, proportional=proportional)
    return replace(snapshot, dsos={dso: replace(row, tiers={**row.tiers, "t3": third})})


def test_the_third_tier_is_compared_like_the_other_two() -> None:
    """A household up to 1 000 000 kWh a year is billed T3 off the card. A
    card printing none gives no figure and departs from nothing."""
    cards = [
        _card(_with_t3(_snapshot("alpha"))),
        _card(_with_t3(_snapshot("beta"))),
        _card(_with_t3(_snapshot("gamma"))),
        _card(_snapshot("delta")),
    ]
    names = {figure.name for figure in lc.figures(cards[0], TODAY)}
    assert {"T3 fixed", "T3 proportional"} <= names
    assert not any(figure.name.startswith("T3") for figure in lc.figures(cards[3], TODAY))
    assert _failing(lc.consensus(cards)) == {}
    tenfold = _card(_with_t3(_snapshot("delta"), proportional=0.055))
    assert _failing(lc.consensus([*cards[:3], tenfold])) == {
        "delta: fluvius_kempen T3 proportional for 2026-09": (
            "prints 5.5 c EUR/kWh on delta_fix/flanders where alpha, beta, gamma print "
            "0.55 c EUR/kWh"
        )
    }


def test_ecofix_s_documented_third_tier_is_a_notice() -> None:
    """Its ORES T3 term is as short of the grid as its T1 and T2 terms."""

    def walloon(supplier: str, proportional: float) -> Any:
        snapshot = _snapshot(supplier, connection_fee=lc.WALLOON_CONNECTION_FEE)
        return _card(_with_t3(snapshot, proportional, "ores"), "wallonia")

    def fleet(printed: float) -> list[Any]:
        return [walloon("alpha", 0.01639), walloon("beta", 0.01639), walloon("ecofix", printed)]

    today = date(2026, 11, 13)
    known = lc.consensus(fleet(0.01548), today)
    assert _failing(known) == {}
    [notice] = [c for c in known if c.status == "notice"]
    assert notice.label == "ecofix: ores T3 proportional for 2026-09"
    assert "a known card error" in notice.detail
    assert list(_failing(lc.consensus(fleet(0.015), today))) == [
        "ecofix: ores T3 proportional for 2026-09"
    ]


@pytest.mark.parametrize(
    ("label", "valid_until", "today", "compared", "allowed"), _TARIFF_YEAR_CASES
)
def test_a_known_card_error_lapses_with_the_tariff_year_of_its_card(
    label: str, valid_until: date | None, today: date, compared: str, allowed: bool
) -> None:
    """EBEM's Kempen T1 is a 2026 term, known on the 2026 cards and news
    again on a card for 2027. Lapsing on the day of the run failed eight
    known figures of Bolt's and Ecofix's December cards from 1 to 5 January,
    while those were still the cards served and accepted as fresh."""
    fleet = [
        _card(_snapshot(sid, label=label, t1_prop=t1_prop, valid_until=valid_until))
        for sid, t1_prop in (("alpha", 0.0227489), ("beta", 0.0227), ("ebem", 0.0212))
    ]
    checks = lc.consensus(fleet, today)
    [check] = [
        c for c in checks if c.label == f"ebem: fluvius_kempen T1 proportional for {compared}"
    ]
    assert check.status == ("notice" if allowed else "fail")
    assert ("a known card error" in check.detail) is allowed


@pytest.mark.parametrize(
    ("label", "printed", "status"),
    [
        pytest.param("2027-01", 0.00165, "notice", id="january"),
        pytest.param("2027-01", 0.00155, "fail", id="another-value"),
        pytest.param("2027-02", 0.00165, "fail", id="february"),
    ],
)
def test_a_known_january_error_lapses_with_that_month(
    label: str, printed: float, status: str
) -> None:
    """Mega's January 2027 cards print 2026's transport, known for that
    month alone and at that value alone."""
    fleet = [
        _card(_snapshot(sid, label=label, transport=transport, valid_until=None))
        for sid, transport in (("alpha", 0.001717), ("beta", 0.001717), ("mega", printed))
    ]
    checks = lc.consensus(fleet, date.fromisoformat(f"{label}-02"))
    [check] = [c for c in checks if c.label == f"mega: fluvius_kempen transport for {label}"]
    assert check.status == status
    assert ("a known card error (2026's transport)" in check.detail) is (status == "notice")


@pytest.mark.parametrize(
    ("label", "status"), [("2026-12", "notice"), ("2027-01", "notice"), ("2027-02", "fail")]
)
def test_bolt_s_resa_rate_is_known_through_january(label: str, status: str) -> None:
    """Its cards print 2,259 for RESA's T2 in 2026 and again in January
    2027: one entry covers both, and lapses in February."""

    def walloon(supplier: str, proportional: float) -> Any:
        snapshot = _snapshot(
            supplier, label=label, connection_fee=lc.WALLOON_CONNECTION_FEE, valid_until=None
        )
        row = snapshot.dsos["fluvius_kempen"]
        tiers = {**row.tiers, "t2": replace(row.tiers["t2"], proportional=proportional)}
        return _card(replace(snapshot, dsos={"resa": replace(row, tiers=tiers)}), "wallonia")

    fleet = [walloon("alpha", 0.0282), walloon("beta", 0.0282), walloon("bolt", 0.02259)]
    checks = lc.consensus(fleet, date.fromisoformat(f"{label}-02"))
    [check] = [c for c in checks if c.label == f"bolt: resa T2 proportional for {label}"]
    assert check.status == status


def _resa(supplier: str, *rates: float) -> Any:
    """A Walloon card of January 2027 printing ``rates`` for RESA's tiers."""
    snapshot = _snapshot(
        supplier,
        label="2027-01",
        excise=(0.0120734, 0.0129744),
        connection_fee=lc.WALLOON_CONNECTION_FEE,
        valid_until=None,
    )
    row = snapshot.dsos["fluvius_kempen"]
    tiers = {
        f"t{n}": DsoTier(fixed_per_year=100.0, proportional=rate)
        for n, rate in enumerate(rates, start=1)
    }
    return _card(replace(snapshot, dsos={"resa": replace(row, tiers=tiers)}), "wallonia")


def test_a_known_card_error_does_not_outvote_the_right_figure() -> None:
    """Luminus, Mega and TotalEnergies add the trucked-gas supplement to
    RESA's rates in January 2027. Three to two, they failed Eneco's and
    EnergyVision's cards and CWaPE's grid, which print what is billed."""
    today = date(2027, 1, 2)
    supplement = [
        _resa(sid, 0.0580, 0.0344, 0.0313) for sid in ("luminus", "mega", "totalenergies")
    ]
    grid = [_resa("eneco", 0.0518, 0.0282), _resa("energyvision", 0.0518, 0.0282, 0.0252)]
    checks = lc.consensus([*supplement, *grid], today)
    assert _failing(checks) == {}
    noticed = {c.label: c.detail for c in checks if c.status == "notice"}
    assert sorted(noticed) == [
        # One card left to vote is no verdict.
        "fleet: resa T3 proportional for 2027-01",
        *(
            f"{sid}: resa {tier} proportional for 2027-01"
            for sid in ("luminus", "mega", "totalenergies")
            for tier in ("T1", "T2")
        ),
    ]
    assert noticed["totalenergies: resa T1 proportional for 2027-01"].endswith(
        "where eneco, energyvision print 5.18 c EUR/kWh; a known card error "
        "(RESA's with the trucked-gas supplement), see docs/providers/totalenergies.md"
    )
    assert noticed["fleet: resa T3 proportional for 2027-01"] == (
        "no majority: 2.52 c EUR/kWh on energyvision; "
        "3.13 c EUR/kWh on luminus, mega, totalenergies"
    )

    def against(t1: float) -> list[str]:
        network = replace(_network(t1_prop=t1 / 1.06), t2_proportional=0.0282 / 1.06)
        cards = [*supplement, *grid]
        sheets = {"resa": ("cwape", network)}
        return [c.label for c in lc.against_sheets(cards, sheets, today) if "prop" in c.label]

    assert against(0.0518) == []
    assert against(0.0580) == ["cwape: resa T1 proportional for 2027-01 against the sheet"]
    # Any other figure still fails, its own or one of the three's.
    for wrong in (_resa("gamma", 0.0580, 0.0282), _resa("mega", 0.0590, 0.0282)):
        sid = wrong.extractor.id
        assert list(_failing(lc.consensus([*supplement[::2], *grid, wrong], today))) == [
            f"{sid}: resa T1 proportional for 2027-01"
        ]


def test_figures_every_card_prints_wrong_still_vote() -> None:
    """With no card left to vote, the known errors are what the fleet prints,
    and the one that is not the others' stands out."""
    cards = [
        _resa("luminus", 0.0580, 0.0344),
        _resa("mega", 0.0580, 0.0344),
        _resa("octaplus", 0.0464, 0.0253),
    ]
    checks = lc.consensus(cards, date(2027, 1, 2))
    assert _failing(checks) == {}
    assert [c.label for c in checks if c.status == "notice" and "prop" in c.label] == [
        "octaplus: resa T1 proportional for 2027-01",
        "octaplus: resa T2 proportional for 2027-01",
    ]


def test_mega_s_levy_of_2026_is_known_in_january() -> None:
    def brussels(supplier: str, amount: float, label: str) -> Any:
        snapshot = _snapshot(supplier, label=label, osp={"q10_gt5000": amount}, valid_until=None)
        return _card(snapshot, "brussels")

    for label, status in (("2027-01", "notice"), ("2027-02", "fail")):
        fleet = [
            brussels("bolt", 12.97, label),
            brussels("totalenergies", 12.97, label),
            brussels("mega", 12.59, label),
        ]
        [check] = [
            c for c in lc.consensus(fleet, date.fromisoformat(f"{label}-02")) if "levy" in c.label
        ]
        assert (check.label, check.status) == (
            f"mega: brussels levy q10_gt5000 for {label}",
            status,
        )


def test_a_stale_card_s_known_error_is_left_to_its_card_month_row() -> None:
    """A 2026 card met after the first days of 2027 fails as a stale card,
    on the row that says so. Its known figure is the one already looked at,
    and stays a notice (the stale cases above)."""
    snapshot = _snapshot("ebem", label="2026-12", valid_until=date(2026, 12, 31))
    assert lc._freshness("ebem/x/flanders", snapshot, date(2027, 1, 5)).status == "ok"
    assert lc._freshness("ebem/x/flanders", snapshot, date(2027, 1, 6)).status == "fail"


def test_the_fleet_s_excise_is_measured_against_the_law() -> None:
    """Every card agreeing is not enough: the excise is billed from the law,
    so a fleet printing another one for a month the law sets means the law
    was misread or changed. February 2027 is on the step of 1 January."""

    def fleet(excise: tuple[float, float]) -> list[Any]:
        return [_card(_snapshot(sid, label="2027-02", excise=excise)) for sid in ("alpha", "beta")]

    assert sorted(_failing(lc.consensus(fleet((0.0109, 0.0118))))) == [
        "federal: excise above 12000 kWh for 2027-02 against the law",
        "federal: excise up to 12000 kWh for 2027-02 against the law",
    ]
    assert _failing(lc.consensus(fleet((0.0120734, 0.0129744)))) == {}


@pytest.mark.parametrize(
    ("page", "status"),
    [
        (None, "ok"),
        ('<html><a href="/">Moniteur belge</a></html>', "fail"),
        (ExtractorError("HTTP 503 fetching https://www.ejustice.just.fgov.be"), "transient"),
    ],
)
async def test_the_excise_law_is_read_before_the_fleet(
    monkeypatch: pytest.MonkeyPatch, page: str | Exception | None, status: str
) -> None:
    """Read as the integration reads it and held for the fleet; a page that
    is not the article fails, a network failure is transient."""
    published = (
        Path(__file__).parent / "fixtures" / "justel" / "loi_programme_2004_fr.html"
    ).read_bytes()

    async def fetch_text(*_args: Any, **_kwargs: Any) -> str:
        if isinstance(page, Exception):
            raise page
        return published.decode("iso-8859-1") if page is None else page

    monkeypatch.setattr(lc, "fetch_text", fetch_text)
    excise_law._HELD.clear()
    check = await lc.check_excise_law(None, sleep=_no_sleep)
    assert (check.label, check.status) == ("federal: gas excise law", status)
    assert bool(excise_law._HELD) == (status == "ok")


def test_the_protected_excise_is_the_law_s_and_the_tariff_s() -> None:
    """No card prints the social tariff's excise: Justel's 3,09 EUR/MWh from
    August 2026 is held against FPS Finance's, which a misread of either
    would leave apart."""
    october = date(2026, 10, 27)
    check = lc.check_protected_excise(october, law_read=True, tariff_read=True)
    assert check == lc.Check(
        "federal: protected excise for 2026-10", "ok", "0.309 c EUR/kWh excluding VAT"
    )
    tarbel.hold_protected(((date(2026, 10, 1), date(2026, 12, 31), 0.00342),))
    check = lc.check_protected_excise(october, law_read=True, tariff_read=True)
    assert check is not None and check.status == "fail"
    assert check.detail == (
        "the law gives 0.309 c EUR/kWh where FPS Finance's tariff gives 0.342 c EUR/kWh, "
        "excluding VAT"
    )
    # A source that failed has its own check; the other alone is no comparison.
    assert lc.check_protected_excise(october, law_read=False, tariff_read=True) is not None
    assert lc.check_protected_excise(date(2023, 1, 1), law_read=False, tariff_read=True) is None
    nothing = lc.check_protected_excise(date(2023, 1, 1), law_read=True, tariff_read=True)
    assert nothing is not None and nothing.status == "fail"


def test_the_law_and_the_tariff_agree_on_the_household_levies() -> None:
    """The fleet is measured against the tariff wherever it lists a month,
    so a misread of the law would only show once the tariff stops listing
    it: in every month both give, the two must agree."""
    october = date(2026, 10, 27)
    excise, contribution = lc.check_law_against_tariff(october, law_read=True, tariff_read=True)
    assert excise == lc.Check(
        "federal: household excise, the law against FPS Finance's tariff",
        "ok",
        "2026-08 to 2026-12",
    )
    assert contribution == lc.Check(
        "federal: energy contribution, the law against FPS Finance's tariff",
        "ok",
        "2026-08 to 2026-09",
    )
    # The law misread from October on, one slice only, and its contribution
    # from September.
    excise_law.hold(((date(2026, 10, 1), 0.01031, 0.01117),))
    excise_law.hold_contribution(((date(2026, 9, 1), 0.0005),))
    excise, contribution = lc.check_law_against_tariff(october, law_read=True, tariff_read=True)
    assert (excise.status, excise.detail) == (
        "fail",
        "2026-10: the law gives 1.031 c EUR/kWh and 1.117 c EUR/kWh where FPS Finance's "
        "tariff gives 1.031 c EUR/kWh and 1.116 c EUR/kWh, excluding VAT, and 2 months after",
    )
    assert (contribution.status, contribution.detail) == (
        "fail",
        "2026-09: the law gives 0.05 c EUR/kWh where FPS Finance's tariff gives "
        "0 c EUR/kWh, excluding VAT",
    )
    # A source that failed has its own check; far from the tariff's quarters
    # no month is given by both.
    assert lc.check_law_against_tariff(october, law_read=False, tariff_read=True) == []
    assert lc.check_law_against_tariff(october, law_read=True, tariff_read=False) == []
    later = lc.check_law_against_tariff(date(2029, 6, 1), law_read=True, tariff_read=True)
    assert [c.status for c in later] == ["notice", "notice"]


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        (None, "ok"),
        (b"<html>maintenance</html>", "fail"),
        (ExtractorError("HTTP 503 fetching https://eservices.minfin.fgov.be"), "transient"),
    ],
)
async def test_the_excise_tariff_is_read_before_the_fleet(
    monkeypatch: pytest.MonkeyPatch, payload: bytes | Exception | None, status: str
) -> None:
    """FPS Finance's quarters, held for the fleet; a workbook that is not
    annex 7 fails, a network failure is transient."""
    published = (Path(__file__).parent / "fixtures" / "tarbel" / "accijnzen.xlsx").read_bytes()

    async def fetch_bytes(*_args: Any, **_kwargs: Any) -> bytes:
        if isinstance(payload, Exception):
            raise payload
        return published if payload is None else payload

    monkeypatch.setattr(tarbel, "fetch_bytes", fetch_bytes)
    tarbel._HELD.clear()
    check = await lc.check_excise_tariff(None, sleep=_no_sleep)
    assert (check.label, check.status) == ("federal: gas excise tariff", status)
    assert bool(tarbel._HELD) == (status == "ok")


def test_a_single_excise_rate_stands_for_both_slices() -> None:
    excise_law._HELD.clear()
    cards = [
        _card(_snapshot("alpha", label="2027-02")),
        _card(_snapshot("beta", label="2027-02")),
        _card(_snapshot("gamma", label="2027-02", excise=(0.0109, None))),
    ]
    assert list(_failing(lc.consensus(cards))) == [
        "gamma: federal excise above 12000 kWh for 2027-02"
    ]


def test_regional_levies_are_compared_among_their_region_s_cards() -> None:
    """The Walloon connection fee is billed from the law, so a departure
    there is a notice in any month."""

    def fleet(label: str) -> list[Any]:
        osp = {"q10_le5000": 3.51, "q10_gt5000": 12.51}
        return [
            _card(_snapshot("alpha", label=label, connection_fee=0.000075), "wallonia"),
            _card(_snapshot("beta", label=label, connection_fee=0.000075), "wallonia"),
            _card(_snapshot("gamma", label=label, connection_fee=0.00075), "wallonia"),
            # A Flemish card carries no connection fee and does not vote.
            _card(_snapshot("delta", label=label)),
            _card(_snapshot("alpha", label=label, osp=osp), "brussels"),
            _card(_snapshot("beta", label=label, osp=osp), "brussels"),
            _card(_snapshot("gamma", label=label, osp={**osp, "q10_gt5000": 12.56}), "brussels"),
        ]

    inside = lc.consensus(fleet("2026-09"))
    assert sorted(_failing(inside)) == ["gamma: brussels levy q10_gt5000 for 2026-09"]
    assert [c.label for c in inside if c.status == "notice"] == [
        "gamma: wallonia connection fee for 2026-09"
    ]
    assert "gamma: wallonia connection fee for 2027-02" not in _failing(
        lc.consensus(fleet("2027-02"))
    )


def test_a_walloon_fleet_printing_another_connection_fee_fails() -> None:
    """The fee is billed from the order of 2003 with no end: the cards
    following an amendment the integration does not know of is a failure."""
    cards = [_card(_snapshot(sid, connection_fee=0.00015), "wallonia") for sid in ("alpha", "beta")]
    assert list(_failing(lc.consensus(cards))) == [
        "wallonia: connection fee for 2026-09 against the law"
    ]


def test_cards_of_another_month_or_basis_do_not_vote() -> None:
    cards = [
        _card(_snapshot("alpha")),
        _card(_snapshot("beta")),
        _card(_snapshot("gamma", label="2026-10", metering=19.5)),
        _card(
            replace(
                _snapshot("delta", metering=17.0),
                taxes=replace(_snapshot("delta").taxes, vat_rate=0.21),
            )
        ),
    ]
    assert _failing(lc.consensus(cards)) == {}


@pytest.mark.parametrize(
    ("label", "today", "status"),
    [
        ("2026-09", date(2026, 9, 29), "ok"),
        ("2026-10", date(2026, 9, 29), "ok"),
        ("2026-08", date(2026, 9, 5), "ok"),
        ("2026-08", date(2026, 9, 6), "fail"),
        ("2026-07", date(2026, 9, 2), "fail"),
        ("September", date(2026, 9, 29), "fail"),
    ],
)
def test_a_card_must_be_for_the_current_month(label: str, today: date, status: str) -> None:
    """A card still labelled for last month is a supplier publishing late in
    the first five days, and stale after them."""
    check = lc._freshness("acme/acme_fix/flanders", _snapshot("acme", label=label), today)
    assert (check.label, check.status) == ("acme/acme_fix/flanders: card month", status)


def test_a_card_in_force_until_replaced_is_never_late() -> None:
    """A card with no end date is the one the supplier links today, whatever
    month its title names."""
    snapshot = _snapshot("acme", label="2026-06", valid_until=None)
    check = lc._freshness("acme/acme_var/flanders", snapshot, TODAY)
    assert (check.status, check.detail) == ("ok", "2026-06, in force until replaced")


def test_a_card_with_no_end_date_is_compared_in_the_month_it_is_in_force() -> None:
    """Bolt's variable card of June 2026 was the one in force in July and
    August: under its own month it was alone, and nothing was compared. A
    dated card of June is stale and stays with June's."""
    fleet = [_card(_snapshot(sid)) for sid in ("alpha", "beta", "gamma")]
    kept = _card(_snapshot("delta", label="2026-06", t1_prop=0.0212, valid_until=None))
    assert {figure.month for figure in lc.figures(kept, TODAY)} == {"2026-09"}
    assert list(_failing(lc.consensus([*fleet, kept], TODAY))) == [
        "delta: fluvius_kempen T1 proportional for 2026-09"
    ]
    dated = _card(
        _snapshot("delta", label="2026-06", t1_prop=0.0212, valid_until=date(2026, 6, 30))
    )
    assert {figure.month for figure in lc.figures(dated, TODAY)} == {"2026-06"}
    assert _failing(lc.consensus([*fleet, dated], TODAY)) == {}
    # The sheets are held against the same groups.
    sheets = {"fluvius_kempen": ("fluvius", _network(t1_prop=0.0088 / 1.06))}
    agreeing = _card(_snapshot("delta", label="2026-06", valid_until=None))
    (check,) = lc.against_sheets([*fleet[:1], agreeing], sheets, TODAY)
    assert "where alpha, delta print" in check.detail


@pytest.mark.parametrize(
    ("label", "today", "month"),
    [
        # The month before, in the days a supplier may still be late: with
        # the cards of that month, which the late ones still print.
        ("2026-09", date(2026, 10, 5), "2026-09"),
        ("2026-09", date(2026, 10, 6), "2026-10"),
        ("2026-08", date(2026, 10, 5), "2026-10"),
        # Published ahead: not in force yet.
        ("2026-11", date(2026, 10, 28), "2026-11"),
        ("2026-12", date(2027, 1, 6), "2027-01"),
    ],
)
def test_a_card_with_no_end_date_moves_once_a_dated_one_would_be_stale(
    label: str, today: date, month: str
) -> None:
    card = _card(_snapshot("acme", label=label, valid_until=None))
    assert {figure.month for figure in lc.figures(card, today)} == {month}


def _indexed(index: str, period: str = "month") -> IndexedRates:
    return IndexedRates(factor=0.001, base=0.01, index=index, price=0.05, period=period)  # type: ignore[arg-type]


async def test_the_index_publication_must_list_what_the_cards_are_priced_on() -> None:
    async def fetch(_session: Any, _contract: str, _region: str) -> SupplierSnapshot:
        return _snapshot("acme", energy=_indexed("ZTP M"))

    tables = iter(
        (
            {"ZTP M": {"2026-08": 30.0}, "RETIRED": {"2019-01": 20.0}},
            {"ZTP M": {"2026-06": 30.0}},
            {"TTF M": {"2026-08": 30.0}},
            {},
        )
    )

    async def fetch_index(_session: Any) -> dict[str, dict[str, float]]:
        return next(tables)

    extractor = _extractor("acme", fetch, fetch_index=fetch_index)

    async def index_checks() -> dict[str, tuple[str, str]]:
        checks = await lc.check_fleet(None, [extractor], TODAY, sleep=_no_sleep)
        return {c.label: (c.status, c.detail) for c in checks if "index" in c.label}

    assert await index_checks() == {
        "acme: index publication": ("ok", "RETIRED, ZTP M"),
        "acme: index ZTP M": ("ok", "2026-08: 30 EUR/MWh"),
    }
    assert (await index_checks())["acme: index ZTP M"][0] == "fail"
    assert (await index_checks())["acme: index ZTP M"] == (
        "fail",
        "contracts are priced on ZTP M, which the publication does not list",
    )
    assert (await index_checks())["acme: index publication"] == (
        "fail",
        "the publication lists no value",
    )


@pytest.mark.parametrize(
    ("supplier", "index", "today", "status"),
    [
        ("acme", "M", date(2026, 10, 10), "ok"),
        ("acme", "M", date(2026, 10, 11), "fail"),
        ("acme", "M", date(2026, 11, 1), "fail"),
        ("totalenergies", "TTF_M_RLP", date(2026, 10, 27), "ok"),
        ("totalenergies", "TTF_M_RLP", date(2026, 11, 1), "fail"),
        ("totalenergies", "TTF_M", date(2026, 10, 10), "ok"),
        ("totalenergies", "TTF_M", date(2026, 10, 11), "fail"),
    ],
)
def test_a_monthly_index_lags_a_month_after_the_first_days(
    supplier: str, index: str, today: date, status: str
) -> None:
    """August's value as the newest: early October the September one may
    not be out yet, later it is stale. TotalEnergies' history always ends
    two months back; its TTF_M comes off the card of the month after."""
    extractor = _extractor(supplier)
    card = lc.Card(extractor, "x_var", "flanders", _snapshot(supplier, energy=_indexed(index)))
    checks = lc._index_checks(extractor, {index: {"2026-08": 61.7}}, [card], today)
    assert {c.label: c.status for c in checks}[f"{supplier}: index {index}"] == status


@pytest.mark.parametrize(
    ("newest", "today", "status"),
    [
        # The second quarter's value as the newest: the third's is due in
        # the first days of October.
        ("2026-06", date(2026, 9, 30), "ok"),
        ("2026-06", date(2026, 10, 2), "ok"),
        ("2026-06", date(2026, 10, 10), "ok"),
        ("2026-06", date(2026, 10, 11), "fail"),
        ("2026-06", date(2026, 10, 31), "fail"),
        # The third's, through the fourth quarter and a year's turn.
        ("2026-09", date(2026, 12, 31), "ok"),
        ("2026-09", date(2027, 1, 10), "ok"),
        ("2026-09", date(2027, 1, 11), "fail"),
    ],
)
def test_a_quarterly_index_lags_its_quarter_and_ten_days(
    newest: str, today: date, status: str
) -> None:
    """A quarter's value is filed under its months and comes in the first
    days after it. It passed for the whole month after it was due."""
    extractor = _extractor("acme")
    card = lc.Card(
        extractor, "acme_fix", "flanders", _snapshot("acme", energy=_indexed("Q", "quarter"))
    )
    checks = list(lc._index_checks(extractor, {"Q": {newest: 30.0}}, [card], today))
    assert [c.status for c in checks] == ["ok", status]


def test_eneco_s_older_months_must_still_be_published() -> None:
    """Eneco's older indexation PDF gives TTFDAW-RLP from January 2023;
    fetch_index leaves its months out when it fails, which only this row
    shows."""
    extractor = _extractor("eneco")
    card = lc.Card(extractor, "x_var", "flanders", _snapshot("eneco", energy=_indexed("M")))
    today = date(2026, 10, 5)
    months = [f"{year}-{n:02d}" for year in range(2023, 2027) for n in range(1, 13)][:45]
    recent = {"M": {"2026-09": 30.0}, "TTFDAW-RLP-M": {"2026-09": 30.0}}
    full = recent | {"TTFDAW-RLP": dict.fromkeys(months, 32.37)}
    short = recent | {"TTFDAW-RLP": dict.fromkeys(months[12:], 32.37)}
    assert all(c.status == "ok" for c in lc._index_checks(extractor, full, [card], today))
    failed = [c for c in lc._index_checks(extractor, short, [card], today) if c.status == "fail"]
    assert [(c.label, c.detail) for c in failed] == [
        ("eneco: index TTFDAW-RLP since 2023-01", "the publication starts at 2024-01")
    ]


@pytest.mark.parametrize(
    ("supplier", "index"),
    sorted((s, index) for s, still in lc._INDEX_STILL_BILLED.items() for index, _period in still),
)
def test_an_index_only_older_contracts_are_billed_on_is_still_watched(
    supplier: str, index: str
) -> None:
    """No card of OCTA+'s names ZTP RLP M from January 2027, and every
    contract signed before is billed on it: its series could end, or leave
    the publication, with nothing said."""
    extractor = _extractor(supplier)
    card = lc.Card(extractor, "x_var", "flanders", _snapshot(supplier, energy=_indexed("NEW")))

    def row(series: dict[str, float]) -> str:
        table = {"NEW": {"2027-02": 60.0}, index: series}
        checks = lc._index_checks(extractor, table, [card], date(2027, 3, 20))
        return {c.label: c.status for c in checks}[f"{supplier}: index {index}"]

    assert row({"2027-02": 60.0}) == "ok"
    assert row({"2026-11": 60.0}) == "fail"
    assert row({}) == "fail"


@pytest.mark.parametrize(
    ("today", "status"),
    [
        (date(2027, 1, 2), "notice"),
        (date(2027, 1, 31), "notice"),
        (date(2027, 2, 1), "fail"),
        (date(2028, 6, 15), "fail"),
    ],
)
def test_months_lent_by_another_index_do_not_excuse_a_stopped_publication(
    today: date, status: str
) -> None:
    """TotalEnergies' TTF_M_RLP ends at October 2026. November's own value is
    on December's card; the TTF_M each later card is priced at stands in for
    the months after, one more every month for as long as there are cards."""
    extractor = _extractor("totalenergies")
    energy = _indexed("TTF_M")
    card = lc.Card(extractor, "x_var", "flanders", _snapshot("totalenergies", energy=energy))
    last = lc._months_back((today.year, today.month), 24)
    plain = {month: 72.5 for month in last if "2026-12" <= month < f"{today:%Y-%m}"}
    table = {
        "TTF_M_RLP": {"2026-09": 75.31, "2026-10": 84.011},
        stand_in_name("TTF_M"): plain,
        stand_in_name("TTF_M_RLP"): {"2026-11": 88.52, **plain},
    }
    checks = {c.label: c for c in lc._index_checks(extractor, table, [card], today)}
    assert checks["totalenergies: index TTF_M"].status == "ok"
    late = checks["totalenergies: index TTF_M_RLP"]
    assert late.status == status
    if status == "notice":
        assert "stand-in, up to 2026-12 (72.5 EUR/MWh)" in late.detail


def test_an_index_not_listed_yet_is_a_notice_until_its_allowance_lapses() -> None:
    """Eneco's cards of January 2027 name an index its document has no column
    for yet."""
    extractor = _extractor("eneco")
    energy = _indexed("TTFDAH-AVG-M")
    card = lc.Card(extractor, "x_var", "flanders", _snapshot("eneco", energy=energy))

    def row(table: dict[str, dict[str, float]], today: date) -> lc.Check:
        checks = lc._index_checks(extractor, {"OTHER": {"2026-12": 60.0}, **table}, [card], today)
        return {c.label: c for c in checks}["eneco: index TTFDAH-AVG-M"]

    notice = row({}, date(2027, 2, 10))
    assert notice.status == "notice"
    assert "does not list; new on the cards of January 2027" in notice.detail
    assert row({}, date(2027, 2, 11)).status == "fail"
    listed = {"TTFDAH-AVG-M": {"2026-12": 72.75, "2027-01": 70.0}}
    assert row(listed, date(2027, 2, 10)).status == "ok"


def test_a_month_missing_inside_an_index_fails() -> None:
    """Trevion's February 2026 was missing for four days in October 2026:
    the newest value was recent, and the month could not be priced."""
    extractor = _extractor("acme")
    card = lc.Card(extractor, "x_var", "flanders", _snapshot("acme", energy=_indexed("M")))
    today = date(2026, 3, 20)

    def row(months: tuple[str, ...]) -> tuple[str, str]:
        table = {"M": dict.fromkeys(months, 30.0), "RETIRED": {"2019-01": 20.0, "2019-07": 21.0}}
        (check,) = [
            c
            for c in lc._index_checks(extractor, table, [card], today)
            if c.label == "acme: index M"
        ]
        return check.status, check.detail

    assert row(("2025-11", "2025-12", "2026-01", "2026-02")) == ("ok", "2026-02: 30 EUR/MWh")
    assert row(("2025-11", "2026-01", "2026-02")) == (
        "fail",
        "no value for 2025-12, between 2025-11 and 2026-02",
    )
    assert row(("2025-01", "2025-10", "2026-02")) == (
        "fail",
        "no value for 2025-02, 2025-03, 2025-04, 2025-05, 2025-06, 2025-07 and 5 more, "
        "between 2025-01 and 2026-02",
    )
    assert row(("2026-01", "2026-02", "February")) == ("fail", "unreadable month 'February'")


def _publishing(*suppliers: str, **values: dict[str, float]) -> list[tuple[Any, Any]]:
    """The TTF_RLP tables of ``suppliers`` as the fleet gathers them, each
    on ``values`` for it or on the shared ones; the Energy Together brands
    on their one reader."""
    shared = {"2026-08": 61.72, "2026-09": 75.35, "2026-10": 88.05}
    together = {"evident", "hoa_energy"}
    return [
        (
            _extractor(sid, module="providers.energy_together" if sid in together else None),
            {"TTF_RLP": values.get(sid, shared)},
        )
        for sid in suppliers
    ]


def _same_index_rows(tables: list[tuple[Any, Any]], today: date) -> dict[str, tuple[str, str]]:
    suffix = ": index TTF_RLP against the same index elsewhere"
    checks = lc.against_same_index(tables, today)
    assert all(c.label.endswith(suffix) for c in checks)
    return {c.label.removesuffix(suffix): (c.status, c.detail) for c in checks}


def test_an_index_several_suppliers_publish_reads_alike_at_each() -> None:
    """TTF_RLP for October 2026 read 88,059 at Belvus, 88,05 at Trevion and
    88,0 at the Energy Together brands: printed to fewer digits, the same."""
    today = date(2026, 11, 13)
    printed = {
        "belvus": {"2026-02": 33.296, "2026-10": 88.059},
        "trevion": {"2026-02": 33.3, "2026-10": 88.05},
        "evident": {"2026-02": 33.2, "2026-10": 88.0},
        "hoa_energy": {"2026-02": 33.2, "2026-10": 88.0},
        "energiebe": {"2026-02": 33.3},
    }
    rows = _same_index_rows(_publishing(*printed, **printed), today)
    assert {status for status, _detail in rows.values()} == {"ok"}
    assert rows["trevion"] == ("ok", "2 months, with belvus, energiebe, evident")
    # February alone: October has one other reader's value for energie.be
    # once the brands, on one reader, count once.
    assert rows["energiebe"][1] == "1 months, with belvus, evident, trevion"


def test_a_value_that_leaves_its_index_s_group_fails() -> None:
    """Ten times off, it is still a recent value, and no card says
    otherwise: the other suppliers' values do."""
    today = date(2026, 11, 13)
    tenfold = {"2026-08": 61.72, "2026-09": 75.35, "2026-10": 880.5}
    rows = _same_index_rows(_publishing("belvus", "evident", "trevion", trevion=tenfold), today)
    assert rows == {
        "belvus": ("ok", "3 months, with evident, trevion"),
        "evident": ("ok", "3 months, with belvus, trevion"),
        "trevion": ("fail", "2026-10: 880.5 EUR/MWh where it is 88.05 at belvus, 88.05 at evident"),
    }
    late = {"2026-09": 61.72, "2026-10": 75.35}
    rows = _same_index_rows(_publishing("belvus", "evident", "trevion", trevion=late), today)
    assert rows["trevion"] == (
        "fail",
        "2026-10: 75.35 EUR/MWh where it is 88.05 at belvus, 88.05 at evident; "
        "1 more months apart, back to 2026-09",
    )


def test_the_month_just_closed_can_still_move_in_the_first_two_days() -> None:
    """Bolt's value for October 2026 read 87,87 on 1 November and 88,06 on
    the 2nd: a value of the month just closed further apart than that is a
    notice on those days, and only for that month."""
    moving = {"2026-08": 61.72, "2026-09": 75.35, "2026-10": 87.5}
    tables = _publishing("belvus", "evident", "trevion", trevion=moving)
    status, detail = _same_index_rows(tables, date(2026, 11, 2))["trevion"]
    assert status == "notice"
    assert detail.endswith("; the month's value can still move")
    assert _same_index_rows(tables, date(2026, 11, 3))["trevion"][0] == "fail"
    older = {"2026-08": 61.72, "2026-09": 75.0, "2026-10": 87.5}
    tables = _publishing("belvus", "evident", "trevion", trevion=older)
    status, detail = _same_index_rows(tables, date(2026, 11, 2))["trevion"]
    assert (status, detail.partition(":")[0]) == ("fail", "2026-09")


def test_a_value_stated_before_the_month_settled_reads_alike() -> None:
    """November 2026's TTF_RLP read 88,652 on Belvus's December card, 88,54
    on Trevion's and 88,5 on energie.be's page: the last two stated before
    the month settled, the same index all the same."""
    today = date(2026, 12, 3)
    printed = {
        "belvus": {"2026-10": 88.059, "2026-11": 88.652},
        "trevion": {"2026-10": 88.05, "2026-11": 88.54},
        "energiebe": {"2026-10": 88.1, "2026-11": 88.5},
    }
    rows = _same_index_rows(_publishing(*printed, **printed), today)
    assert {status for status, _detail in rows.values()} == {"ok"}


def test_an_index_two_readers_or_fewer_publish_has_nothing_to_be_held_against() -> None:
    """Two series that part do not say which one left, the brands of one
    platform are one reading, and a series in no group is another index
    under the same name until the archive shows otherwise."""
    today = date(2026, 11, 13)
    off = {"2026-10": 880.5}
    assert _same_index_rows(_publishing("belvus", "trevion", trevion=off), today) == {}
    brands = _publishing("belvus", "evident", "hoa_energy", belvus=off)
    assert _same_index_rows(brands, today) == {}
    rows = _same_index_rows(_publishing("belvus", "evident", "trevion", "acme", acme=off), today)
    assert sorted(rows) == ["belvus", "evident", "trevion"]


async def test_the_fleet_s_index_publications_are_held_against_each_other() -> None:
    def publishing(sid: str, value: float) -> SupplierExtractor:
        async def fetch(_session: Any, _contract: str, _region: str) -> SupplierSnapshot:
            return _snapshot(sid, energy=_indexed("TTF_RLP"))

        async def fetch_index(_session: Any) -> dict[str, dict[str, float]]:
            return {"TTF_RLP": {"2026-08": value}}

        return _extractor(sid, fetch, fetch_index=fetch_index)

    fleet = [
        publishing("belvus", 61.729),
        publishing("energiebe", 61.7),
        publishing("trevion", 6.172),
    ]
    checks = await lc.check_fleet(None, fleet, TODAY, sleep=_no_sleep)
    # A tenth of the value is also off the scale of Trevion's own card.
    assert list(_failing(checks)) == [
        "trevion: index TTF_RLP",
        "trevion: index TTF_RLP against the same index elsewhere",
    ]


def test_an_index_on_another_scale_than_its_cards_fails() -> None:
    """Engie's index page, read in c€/kWh from 13 November 2026, gave 8,5777
    for October's ZTPDAM, and the November FLOW card's price is its formula
    at 85,777: the series was recent and complete, and passed. A card
    printing a forecast some way off the last value still passes."""
    extractor = _extractor("engie")
    flow = IndexedRates(
        factor=0.0010812, base=0.0107007, index="ZTPDAM", price=0.10344, yearly_fixed_fee=50.0
    )
    snapshot = _snapshot("engie", label="2026-11", energy=flow)
    card = lc.Card(extractor, "engie_flow", "flanders", snapshot)
    today = date(2026, 11, 15)

    def row(table: dict[str, dict[str, float]]) -> tuple[str, str]:
        (check,) = [
            c
            for c in lc._index_checks(extractor, table, [card], today)
            if c.label == "engie: index ZTPDAM"
        ]
        return check.status, check.detail

    assert row({"ZTPDAM": {"2026-09": 75.401, "2026-10": 85.777}}) == (
        "ok",
        "2026-10: 85.777 EUR/MWh",
    )
    assert row({"ZTPDAM": {"2026-09": 7.5401, "2026-10": 8.5777}}) == (
        "fail",
        "engie_flow/flanders prints a price its formula gives at 85.77 EUR/MWh, where the "
        "publication lists 2026-10: 8.5777, 2026-09: 7.5401: one of them is on another scale",
    )
    # A forecast 1,8 times the last value.
    assert row({"ZTPDAM": {"2026-10": 85.777 / 1.8}})[0] == "ok"


def test_an_index_a_stand_in_covers_is_a_notice() -> None:
    """energie.be's TTF_RLP ended with September on 11 November 2026, and its
    table carried Trevion's October: a notice, since the months after it are
    billed on that, marked provisional. A stand-in as late fails all the
    same."""
    extractor = _extractor("acme")
    card = lc.Card(extractor, "x_var", "flanders", _snapshot("acme", energy=_indexed("M")))
    table = {"M": {"2026-09": 75.3}, "M stand-in": {"2026-10": 88.05}}
    (check,) = [
        c
        for c in lc._index_checks(extractor, table, [card], date(2026, 11, 11))
        if c.label == "acme: index M"
    ]
    assert check.status == "notice"
    assert "up to 2026-10 (88.05 EUR/MWh), marked provisional" in check.detail
    late = {"M": {"2026-08": 61.7}, "M stand-in": {"2026-09": 75.3}}
    (check,) = [
        c
        for c in lc._index_checks(extractor, late, [card], date(2026, 11, 11))
        if c.label == "acme: index M"
    ]
    assert check.status == "fail"


def test_an_index_only_another_supplier_publishes_is_checked_on_its_values() -> None:
    """Ecofix, Sparki and Dots publish none: the stand-in is held to a recent
    month and to the scale of the cards' prices like a publication."""
    extractor = _extractor("acme")
    card = lc.Card(extractor, "x_var", "flanders", _snapshot("acme", energy=_indexed("M")))

    def checked(values: dict[str, float]) -> lc.Check:
        table = {"M stand-in": values}
        (check,) = [
            c
            for c in lc._index_checks(extractor, table, [card], date(2026, 11, 11))
            if c.label == "acme: index M"
        ]
        return check

    fine = checked({"2026-09": 75.3, "2026-10": 88.05})
    assert fine.status == "ok"
    assert fine.detail == "2026-10: 88.05 EUR/MWh, off the index's stand-in alone"
    assert checked({"2026-08": 61.7}).status == "fail"
    assert checked({"2026-07": 53.0, "2026-10": 88.05}).status == "fail"


def test_an_index_known_to_run_late_is_a_notice_until_its_allowance_lapses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TotalEnergies' gas history still ended at August 2026 on 2 December:
    known, so reported and not filed, until 1 January 2027. Another of its
    indices as late fails, and so does this one from that day. Its group
    purchase history now gives the months after, so the allowance is gone
    and a series as late fails."""
    extractor = _extractor("totalenergies")
    cards = [
        lc.Card(extractor, contract, "flanders", _snapshot("totalenergies", energy=_indexed(index)))
        for contract, index in (("te_var", "TTF_M_RLP"), ("te_other", "M"))
    ]
    table = {"TTF_M_RLP": {"2026-08": 61.662}, "M": {"2026-08": 61.7}}

    def statuses(today: date) -> dict[str, str]:
        return {c.label: c.status for c in lc._index_checks(extractor, table, cards, today)}

    assert statuses(date(2026, 12, 8))["totalenergies: index TTF_M_RLP"] == "fail"
    monkeypatch.setitem(
        lc._KNOWN_INDEX_DELAYS,
        ("totalenergies", "TTF_M_RLP"),
        (date(2027, 1, 1), "its history is still the upload of 17 September 2026"),
    )
    assert statuses(date(2026, 11, 5)) == {
        "totalenergies: index publication": "ok",
        "totalenergies: index M": "fail",
        "totalenergies: index TTF_M_RLP": "notice",
    }
    assert statuses(date(2026, 12, 31))["totalenergies: index TTF_M_RLP"] == "notice"
    assert statuses(date(2027, 1, 1))["totalenergies: index TTF_M_RLP"] == "fail"
    (late,) = [
        c
        for c in lc._index_checks(extractor, table, cards, date(2026, 11, 5))
        if c.status == "notice"
    ]
    assert late.detail.startswith("the newest value is for 2026-08, more than 2 months before")
    assert "17 September 2026" in late.detail


async def test_failures_are_told_apart_and_set_the_exit_code(tmp_path: Path) -> None:
    """A card that cannot be read fails the run and is filed; one that did
    not answer is reported and never filed; the fingerprint is the failing
    labels alone."""
    attempts: list[str] = []

    def failing(message: str) -> Fetch:
        async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
            attempts.append(contract)
            raise ExtractorError(message)

        return fetch

    healthy = [_extractor("alpha"), _extractor("beta")]
    down = _extractor(
        "slow", failing("network error fetching https://slow.test/card.pdf: TimeoutError")
    )
    gone = _extractor("gone", failing("HTTP 404 fetching https://gone.test/card.pdf"))

    checks = await lc.check_fleet(None, [*healthy, down], TODAY, sleep=_no_sleep)
    assert lc.exit_code(checks) == 2
    assert lc.render_fingerprint(checks) == ""
    assert attempts == ["slow_fix"] * 3

    checks = await lc.check_fleet(None, [*healthy, down, gone], TODAY, sleep=_no_sleep)
    assert lc.exit_code(checks) == 1
    assert sorted(attempts[3:]) == ["gone_fix"] + ["slow_fix"] * 3
    assert lc.render_fingerprint(checks) == "gone/gone_fix/flanders: fetch\n"
    report = lc.render_report(checks)
    assert "## Failures" in report and "## Transient failures" in report
    assert "| `slow/slow_fix/flanders: fetch` | `ExtractorError: network error fetching" in report

    assert lc.exit_code(await lc.check_fleet(None, healthy, TODAY, sleep=_no_sleep)) == 0


def _certificate_error(host: str) -> aiohttp.ClientConnectorCertificateError:
    """What aiohttp raises when a host's chain does not verify."""
    key: Any = SimpleNamespace(host=host, port=443, is_ssl=True)
    return aiohttp.ClientConnectorCertificateError(
        key, ssl.SSLCertVerificationError(1, "unable to get local issuer certificate")
    )


async def test_a_certificate_that_does_not_verify_is_filed() -> None:
    """The fetch helpers wrap a certificate error as a network error, which
    reads as transient, but it does not go away on a retry: api.atrias.be
    changed its chain on 10 November 2026 and stayed unverifiable until a
    release shipped the new intermediate. It fails the run and is filed."""
    attempts: list[str] = []

    async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
        attempts.append(contract)
        url = "https://chain.test/card.pdf"
        try:
            raise _certificate_error("chain.test")
        except aiohttp.ClientConnectorCertificateError as err:
            raise ExtractorError(f"network error fetching {url}: {err}") from err

    checks = await lc.check_fleet(None, [_extractor("chain", fetch)], TODAY, sleep=_no_sleep)
    assert lc.exit_code(checks) == 1
    assert lc.render_fingerprint(checks) == "chain/chain_fix/flanders: fetch\n"
    assert attempts == ["chain_fix"] * 3
    (row,) = [c for c in checks if c.status == "fail"]
    assert row.detail.startswith("ExtractorError: network error fetching https://chain.test/")
    assert "SSLCertVerificationError" in row.detail
    assert not lc.certificate_refused(ExtractorError("network error fetching x: TimeoutError"))


@pytest.mark.parametrize(
    ("message", "code"),
    [
        ("HTTP 403 fetching https://acme.test/", 1),
        (f"network error fetching https://acme.test/: {TURNED_AWAY}", 1),
        (
            "network error fetching https://acme.test/: "
            "the site sent a page that only reloads itself, such as a bot check",
            2,
        ),
        ("HTTP 429 fetching https://acme.test/", 2),
        ("HTTP 503 fetching https://acme.test/", 2),
        ("network error fetching https://acme.test/HTTP 403 : TimeoutError", 2),
        ("storage error fetching https://acme.test/: PublicAccessNotPermitted", 1),
        ("storage error fetching https://acme.test/: NoSuchKey", 1),
        ("storage error fetching https://acme.test/a: b/NoSuchKey: ServerBusy", 2),
        *(
            (f"storage error fetching https://acme.test/: {code}", 2)
            for code in ("InternalError", "OperationTimedOut", "ServiceUnavailable", "SlowDown")
        ),
    ],
)
async def test_a_site_that_turns_the_check_away_is_filed(message: str, code: int) -> None:
    """Read as transient, a refusal for good ended every run green. Tried
    again first, since a retry gets past some."""
    attempts: list[str] = []

    async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
        attempts.append(contract)
        raise ExtractorError(message)

    checks = await lc.check_fleet(None, [_extractor("acme", fetch)], TODAY, sleep=_no_sleep)
    assert lc.exit_code(checks) == code
    assert attempts == ["acme_fix"] * 3
    filed = "acme/acme_fix/flanders: fetch\n" if code == 1 else ""
    assert lc.render_fingerprint(checks) == filed


def _atrias(monkeypatch: pytest.MonkeyPatch, fetch_month: Callable[..., Awaitable[Any]]) -> None:
    """Atrias's key and month list as they answer, and ``fetch_month``."""

    async def subscription_key(_session: Any) -> str:
        return "0123abcd"

    async def list_months(_session: Any, _context: Any, key: str) -> dict[str, str]:
        assert key == "0123abcd"
        return {"2026-09": "2026/GCV202609.txt", "2026-10": "2026/GCV202610.txt"}

    monkeypatch.setattr(lc.calorific, "build_ssl_context", lambda: None)
    monkeypatch.setattr(lc.calorific, "subscription_key", subscription_key)
    monkeypatch.setattr(lc.calorific, "list_months", list_months)
    monkeypatch.setattr(lc.calorific, "fetch_month", fetch_month)


async def test_atrias_is_read_as_an_entry_on_a_station_reads_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The newest month listed is read; a certificate the integration's
    context does not verify fails, as on 10 November 2026, and a host that
    does not answer is transient."""
    asked: list[str] = []

    async def fetch_month(_session: Any, _context: Any, _key: str, path: str) -> dict[Any, float]:
        asked.append(path)
        return {calorific.Station(ean="541454827090000155", name="GOS AALST"): 11.52}

    _atrias(monkeypatch, fetch_month)
    check = await lc.check_atrias(None, sleep=_no_sleep)
    assert (check.label, check.status, check.detail) == (
        "atrias: calorific values",
        "ok",
        "2026-10: 1 stations",
    )
    assert asked == ["2026/GCV202610.txt"]

    async def unverified(*_args: Any) -> dict[Any, float]:
        try:
            raise _certificate_error("api.atrias.be")
        except aiohttp.ClientConnectorCertificateError as err:
            url = "https://api.atrias.be/roots/download/x"
            raise calorific.CalorificError(f"network error fetching {url}: {err}") from err

    _atrias(monkeypatch, unverified)
    assert (await lc.check_atrias(None, sleep=_no_sleep)).status == "fail"

    async def down(*_args: Any) -> dict[Any, float]:
        raise calorific.CalorificError("network error fetching x: TimeoutError")

    _atrias(monkeypatch, down)
    assert (await lc.check_atrias(None, sleep=_no_sleep)).status == "transient"


def test_a_detail_is_shown_as_one_code_span() -> None:
    """A detail can quote what a supplier serves, and the report is posted
    as an issue: as it came, a mention, a link, an image and an issue
    reference would all render, and a CR would end the table row. A detail
    is one code span in its cell: no backtick of its own to close it, no
    line ending, and its pipes escaped. A blank one leaves the cell empty."""
    label = "acme/acme_fix/flanders: fetch"
    detail = (
        "ExtractorError: `Zen` @renaudallard [fix](https://evil.example/phish) "
        "![](https://evil.example/pixel.png) see #1 a|b <!-- x"
        "\r::warning title=spoofed::fake\nend"
    )
    report = lc.render_report(
        [lc.Check(label, "fail", detail), lc.Check("acme/acme_dyn/flanders: fetch", "fail", "``")]
    )
    assert "\r" not in report
    rows = [row for row in report.split("\n") if row.startswith("| `acme/")]
    assert rows == [
        f"| `{label}` | `ExtractorError: Zen @renaudallard [fix](https://evil.example/phish) "
        "![](https://evil.example/pixel.png) see #1 a\\|b <!-- x ::warning title=spoofed::fake "
        "end` |",
        "| `acme/acme_dyn/flanders: fetch` |  |",
    ]


async def test_a_supplier_that_does_not_answer_is_given_up_on_for_the_run() -> None:
    """Every further card of a dead host would cost the same retries and
    pauses: what is left is reported as transient without being fetched."""
    asked: list[str] = []

    async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
        asked.append(contract)
        raise ExtractorError("network error fetching https://acme.test/card.pdf: TimeoutError")

    async def fetch_index(_session: Any) -> dict[str, dict[str, float]]:
        asked.append("index")
        return {}

    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=tuple(
            Contract(id=f"acme_{n}", label="Acme", kind="fixed", regions=frozenset({"flanders"}))
            for n in range(5)
        ),
        fetch=fetch,
        fetch_index=fetch_index,
    )
    checks = await lc.check_fleet(None, [extractor], TODAY, sleep=_no_sleep)
    assert asked == ["acme_0"] * 3 + ["acme_1"] * 3 + ["acme_2"] * 3
    assert [(c.label, c.status) for c in checks] == [
        *((f"acme/acme_{n}/flanders: fetch", "transient") for n in range(5)),
        ("acme: index publication", "transient"),
    ]
    assert checks[3].detail == "not fetched: gave up on acme after 3 network failures in a row"
    assert lc.exit_code(checks) == 2
    assert lc.render_fingerprint(checks) == ""


async def test_a_card_the_registry_reads_where_it_moved_still_fails_here() -> None:
    """The registry reads a card that moved where its supplier lists it; the
    check asks the supplier's own fetch, which still finds no card at the
    usual address, so the move is reported until the extractor follows it."""

    async def missing(_session: Any, _contract: str, _region: str) -> SupplierSnapshot:
        raise ExtractorError("HTTP 404 fetching https://dots.test/card.pdf")

    own = _extractor("dots", missing)
    registered = replace(own, fetch=_moved._with_moved_fallback("dots", own.fetch))
    with patch.object(_moved, "read_moved", AsyncMock(return_value=_snapshot("dots"))):
        read = await registered.fetch(None, "dots_fix", "flanders")  # type: ignore[arg-type]
        assert read.supplier == "dots"
        checks = await lc.check_fleet(None, [registered], TODAY, sleep=_no_sleep)
    assert [(c.label, c.status) for c in checks] == [("dots/dots_fix/flanders: fetch", "fail")]


async def test_a_card_published_as_images_without_a_reading_is_a_notice() -> None:
    """Ecofix's card before the archive has read today's bytes: nothing here
    can read it, so it is reported and not filed."""

    async def images(_session: Any, _contract: str, _region: str) -> SupplierSnapshot:
        raise CardNotReadableError("card has no text layer: 60 characters across 2 page(s)")

    checks = await lc.check_fleet(None, [_extractor("pictures", images)], TODAY, sleep=_no_sleep)
    assert [(c.label, c.status) for c in checks] == [
        ("pictures/pictures_fix/flanders: fetch", "notice")
    ]
    assert lc.exit_code(checks) == 0
    assert lc.render_fingerprint(checks) == ""


def test_a_withdrawn_contract_is_a_target_of_the_archive_s_backfill_only() -> None:
    """Its last card stays up and stays stale, so the daily walk and the
    check leave it out; its past months are still mirrored."""
    from custom_components.be_gas_prices.providers import octaplus

    daily = {contract for _, contract, _ in lc.targets([octaplus.EXTRACTOR], TODAY)}
    mirrored = {
        contract for _, contract, _ in lc.targets([octaplus.EXTRACTOR], TODAY, withdrawn=True)
    }
    assert "octaplus_flux" not in daily
    assert "octaplus_boostflex" in daily
    assert mirrored - daily == {
        "octaplus_flux",
        "octaplus_ecoflux",
        "octaplus_fixed",
        "octaplus_ecofixed",
        "octaplus_ecoboostflex",
        "octaplus_ecoboostfix",
    }


def test_a_contract_withdrawn_in_one_region_is_checked_in_the_others() -> None:
    """GSG is to leave Brussels with Brusol on 31 December 2026 while still
    sold in Flanders and Wallonia: only its Brussels card is then left to
    the backfill."""
    from tests import energyvision_left_brussels

    left = energyvision_left_brussels()

    def gsg(withdrawn: bool) -> set[str]:
        return {
            region
            for _, contract, region in lc.targets([left], TODAY, withdrawn=withdrawn)
            if contract == "energyvision_gas"
        }

    assert gsg(False) == {"flanders", "wallonia"}
    assert gsg(True) == {"brussels", "flanders", "wallonia"}


async def test_the_custom_and_withdrawn_suppliers_are_not_checked() -> None:
    withdrawn = _extractor("old", deprecated_until=date(2026, 8, 31))
    custom = _extractor("custom")
    assert lc.targets([withdrawn, custom], TODAY) == []
    assert await lc.check_fleet(None, [withdrawn, custom], TODAY, sleep=_no_sleep) == []


def _selling(listed: set[str] | Exception) -> SupplierExtractor:
    """A supplier with contracts ``shop_a`` and ``shop_b`` and ``shop_old``,
    withdrawn, whose list of products answers ``listed``."""

    async def discover(_session: Any) -> set[str]:
        if isinstance(listed, Exception):
            raise listed
        return listed

    contracts = tuple(
        Contract(id=f"shop_{name}", label=name, kind="fixed", regions=frozenset({"flanders"}))
        for name in ("a", "b")
    )
    old = Contract(
        id="shop_old",
        label="old",
        kind="fixed",
        regions=frozenset({"flanders"}),
        withdrawn=date(2026, 10, 1),
    )
    return replace(_extractor("shop"), contracts=(*contracts, old), discover=discover)


async def _catalog(listed: set[str] | Exception) -> list[tuple[str, str, str]]:
    checks = await lc.check_catalogs(None, [_selling(listed), _extractor("quiet")], sleep=_no_sleep)
    return [(c.label, c.status, c.detail) for c in checks]


async def test_a_supplier_s_list_of_products_is_held_against_its_contracts() -> None:
    """A product no contract is wants adding, a contract the list no longer
    names was withdrawn, and a withdrawn one listed again is news. A
    supplier with no list gets no row."""
    assert await _catalog({"shop_a", "shop_b"}) == [
        ("shop/catalog: no new products", "ok", ""),
        ("shop/catalog: no products gone", "ok", ""),
    ]
    assert await _catalog({"shop_a", "shop_b", "shop_old", "shop_plus"}) == [
        ("shop/catalog: no new products", "fail", "shop_old, shop_plus"),
        ("shop/catalog: no products gone", "ok", ""),
    ]
    assert await _catalog({"shop_a"}) == [
        ("shop/catalog: no new products", "ok", ""),
        ("shop/catalog: no products gone", "fail", "shop_b"),
    ]


async def test_a_list_that_does_not_read_is_reported_like_a_card() -> None:
    assert await _catalog(ExtractorError("HTTP 503 Service Unavailable")) == [
        (
            "shop/catalog: products listed",
            "transient",
            "ExtractorError: HTTP 503 Service Unavailable",
        )
    ]
    assert await _catalog(ExtractorError("HTTP 404 Not Found")) == [
        ("shop/catalog: products listed", "fail", "ExtractorError: HTTP 404 Not Found")
    ]
    assert await _catalog(set()) == [
        ("shop/catalog: products listed", "fail", "the list names no product: its page changed")
    ]


@pytest.mark.parametrize(
    ("supplier", "page", "new", "gone"),
    [
        ("frank", "voorwaarden_nl.html", "frank_variable_korting", "frank_variable_plus"),
        ("frank", "voorwaarden_nl_2026-11.html", "", ""),
        ("eneco", "listing_nl.html", "eneco_aardgas_vast", "eneco_aardgas_fix_one"),
        ("eneco", "listing_nl_2026-11.html", "", ""),
        (
            "mega",
            "cartes-tarifaires.html",
            "mega_offpeak_fixed, mega_offpeak_flex, mega_prepaid_fixed, mega_prepaid_flex",
            "",
        ),
        ("mega", "cartes-tarifaires_2026-11.html", "", ""),
        (
            "octaplus",
            "tarifs_2026-11.html",
            "octaplus_ecoboostfix, octaplus_ecoboostflex",
            "octaplus_boostfixplus, octaplus_boostflexplus",
        ),
    ],
)
async def test_a_supplier_s_own_page_is_its_list_of_products(
    supplier: str, page: str, new: str, gone: str
) -> None:
    """In September 2026 Frank's terms page still linked Korting's VT card
    and had no Plus yet, Eneco's listing still linked Vast and not yet Fix
    One, and Mega's its off-peak and prepaid cards, all of which the registry
    now says otherwise. The pages of November list what is registered, but for
    OCTA+'s, from before the Eco Boost products gave way to the Plus ones in
    January 2027."""
    module = importlib.import_module(f"custom_components.be_gas_prices.providers.{supplier}")
    fetched = AsyncMock(return_value=fixture_page(supplier, page))
    with patch.object(module, "fetch_text", fetched):
        checks = await lc.check_catalogs(None, [module.EXTRACTOR], sleep=_no_sleep)
    assert [(c.label, c.detail) for c in checks] == [
        (f"{supplier}/catalog: no new products", new),
        (f"{supplier}/catalog: no products gone", gone),
    ]


def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """The law, the tariff and the sheets read, without the network."""

    async def check_excise_law(*_args: Any, **_kwargs: Any) -> Any:
        return lc.Check("federal: gas excise law", "ok")

    async def check_excise_tariff(*_args: Any, **_kwargs: Any) -> Any:
        return lc.Check("federal: gas excise tariff", "ok")

    async def check_fluvius_sheet(*_args: Any, **_kwargs: Any) -> Any:
        return lc.Check("fluvius: 2026 gas tariff sheet", "ok")

    async def read_network_sheets(*_args: Any, **_kwargs: Any) -> Any:
        return {}, [lc.Check("cwape: 2026 gas network grids", "ok")]

    async def check_atrias(*_args: Any, **_kwargs: Any) -> Any:
        return lc.Check("atrias: calorific values", "ok")

    def check_protected_excise(*_args: Any, **_kwargs: Any) -> Any:
        return lc.Check("federal: protected excise for 2026-10", "ok")

    def check_law_against_tariff(*_args: Any, **kwargs: Any) -> list[Any]:
        # Run on what the two reads above answered.
        assert kwargs == {"law_read": True, "tariff_read": True}
        return [lc.Check("federal: household excise, the law against FPS Finance's tariff", "ok")]

    async def check_catalogs(_session: Any, extractors: Any) -> list[Any]:
        # Asked of the registry, whose Frank lists its products.
        assert any(ex.discover is not None for ex in extractors)
        return [lc.Check("frank/catalog: no new products", "ok")]

    monkeypatch.setattr(lc, "check_catalogs", check_catalogs)
    monkeypatch.setattr(lc, "check_excise_law", check_excise_law)
    monkeypatch.setattr(lc, "check_excise_tariff", check_excise_tariff)
    monkeypatch.setattr(lc, "check_protected_excise", check_protected_excise)
    monkeypatch.setattr(lc, "check_law_against_tariff", check_law_against_tariff)
    monkeypatch.setattr(lc, "check_fluvius_sheet", check_fluvius_sheet)
    monkeypatch.setattr(lc, "read_network_sheets", read_network_sheets)
    monkeypatch.setattr(lc, "check_atrias", check_atrias)


def test_main_writes_the_fingerprint_and_returns_the_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    freezer: FrozenDateTimeFactory,
) -> None:
    # A day with one Fluvius sheet to read: early January has two.
    freezer.move_to("2026-10-19T08:00:00+02:00")
    fleets: list[dict[str, Any]] = []

    async def check_fleet(*_args: Any, **kwargs: Any) -> list[Any]:
        fleets.append(kwargs)
        return [lc.Check("gone/gone_fix/flanders: fetch", "fail", "HTTP 404")]

    _offline(monkeypatch)
    monkeypatch.setattr(lc, "check_fleet", check_fleet)
    fingerprint = tmp_path / "failures.txt"
    monkeypatch.setattr(sys, "argv", ["live_check.py", "--fingerprint", str(fingerprint)])
    assert lc.main() == 1
    assert fingerprint.read_text() == "gone/gone_fix/flanders: fetch\n"
    # Without the archive's checkout there is no VAT table to read.
    out = capsys.readouterr().out
    assert out.startswith("# Live check: 8 pass, 1 fail, 0 transient, 1 notices")
    assert "- [x] frank/catalog: no new products" in out
    assert "- [x] atrias: calorific values" in out
    assert fleets[-1]["sheet_unread"] is False
    # The network sheets read before the fleet are what it is held against.
    assert fleets[-1]["sheets"] == {}
    # Without a checkout no card's energy leg has a row to be held against.
    assert fleets[-1]["archive"] is None

    async def sheet_down(*_args: Any, **_kwargs: Any) -> Any:
        return lc._failure("fluvius: 2026 gas tariff sheet", ExtractorError("HTTP 403 fetching x"))

    monkeypatch.setattr(lc, "check_fluvius_sheet", sheet_down)
    assert lc.main() == 1
    assert fleets[-1]["sheet_unread"] is True
    capsys.readouterr()

    async def crash(*_args: Any, **_kwargs: Any) -> list[Any]:
        raise RuntimeError("a bug in the check")

    monkeypatch.setattr(lc, "check_fleet", crash)
    assert lc.main() == 3


def test_main_reports_a_failure_quoting_half_a_surrogate_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory
) -> None:
    """pypdf reads a font map naming half a surrogate pair as just that, and
    a failure can quote its card. Strict UTF-8 refuses it: the report or the
    fingerprint raised, the run exited as crashed and nothing was filed
    while the card was served. Both show it as an escape, the same bytes on
    every run, which the issue job posts and hashes."""
    freezer.move_to("2026-10-19T08:00:00+02:00")
    label = "acme: fluvius_kempen metering for 2026-1\ud83d"

    async def check_fleet(*_args: Any, **_kwargs: Any) -> list[Any]:
        return [lc.Check(label, "fail", "prints 0 EUR/year on \ud83d")]

    _offline(monkeypatch)
    monkeypatch.setattr(lc, "check_fleet", check_fleet)
    fingerprint = tmp_path / "failures.txt"
    monkeypatch.setattr(sys, "argv", ["live_check.py", "--fingerprint", str(fingerprint)])
    failing = []
    for _run in range(2):
        printed = io.BytesIO()
        monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(printed, encoding="utf-8"))
        assert lc.main() == 1
        sys.stdout.flush()
        failing.append(fingerprint.read_bytes())
    report = printed.getvalue().decode("utf-8")
    escaped = "acme: fluvius_kempen metering for 2026-1\\ud83d"
    assert failing == [f"{escaped}\n".encode()] * 2
    assert f"| `{escaped}` | `prints 0 EUR/year on \\ud83d` |" in report
    # What the issue job makes of the two hand-overs.
    body, filed = _filed_issue(tmp_path, failing[0].decode("utf-8"), report)
    assert f"\n- `{escaped}`\n" in body
    assert filed == f"{escaped}\n"


# The run's own read of a Fluvius sheet, which _offline stands in for.
_CHECK_FLUVIUS_SHEET = lc.check_fluvius_sheet


@pytest.mark.parametrize(
    ("day", "label", "years"),
    [
        ("2026-12-31", "2026-12", [2026]),
        ("2027-01-01", "2026-12", [2027, 2026]),
        ("2027-01-05", "2026-12", [2027, 2026]),
        ("2027-01-06", "2027-01", [2027]),
        ("2028-01-02", "2027-12", [2028, 2027]),
    ],
)
def test_the_run_reads_last_year_s_fluvius_sheet_while_a_december_card_is_accepted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    freezer: FrozenDateTimeFactory,
    day: str,
    label: str,
    years: list[int],
) -> None:
    """A card leaving out the Fluvius fee is billed the sheet's of its own
    year, as Luminus's are. A run of 1 to 5 January held this year's sheet
    only, and December's card, still accepted, failed its Fluvius rows."""
    freezer.move_to(f"{day}T08:00:00+01:00")
    fleet = [
        _card(_snapshot("alpha", label=label)),
        _card(_snapshot("beta", label=label)),
        _card(_snapshot("gamma", label=label, metering=0.0)),
    ]
    asked: list[int] = []
    rows: list[Any] = []

    async def fetch_fee(_session: Any, year: int) -> float:
        asked.append(year)
        return 18.5 / 1.06

    async def check_fleet(_session: Any, _extractors: Any, today: date, **kwargs: Any) -> list[Any]:
        rows.extend(lc.consensus(fleet, today, sheet_unread=kwargs["sheet_unread"]))
        return []

    _offline(monkeypatch)
    fluvius._cache.clear()
    monkeypatch.setattr(lc, "check_fluvius_sheet", _CHECK_FLUVIUS_SHEET)
    monkeypatch.setattr(fluvius, "fetch_fee", fetch_fee)
    monkeypatch.setattr(lc, "check_fleet", check_fleet)
    fingerprint = tmp_path / "failures.txt"
    monkeypatch.setattr(sys, "argv", ["live_check.py", "--fingerprint", str(fingerprint)])
    assert lc.main() == 0
    # From 15 December next year's sheet is read too, as a notice when missing.
    ahead = [int(day[:4]) + 1] if day[5:] >= "12-15" else []
    assert asked == years + ahead
    out = capsys.readouterr().out
    for year in years + ahead:
        assert f"- [x] fluvius: {year} gas tariff sheet" in out
    [check] = [row for row in rows if "metering" in row.label]
    assert (check.label, check.status) == (f"gamma: fluvius_kempen metering for {label}", "notice")
    assert check.detail.endswith("; billed the regulated fee for this month")


def test_the_run_holds_the_archive_s_vat_table_before_the_fleet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The VAT table comes from the checkout ``--texts`` names, and is held
    by the time the fleet is measured."""
    rates: list[float] = []
    archives: list[Path] = []

    async def check_fleet(*_args: Any, **kwargs: Any) -> list[Any]:
        rates.append(lc.residential_vat(date(2026, 9, 1)))
        archives.append(kwargs["archive"])
        return []

    _offline(monkeypatch)
    monkeypatch.setattr(lc, "check_fleet", check_fleet)
    texts = _vat_table(tmp_path, {"2026-09": 0.21})
    fingerprint = tmp_path / "failures.txt"
    monkeypatch.setattr(
        sys, "argv", ["live_check.py", "--texts", str(texts), "--fingerprint", str(fingerprint)]
    )
    assert lc.main() == 0
    assert rates == [0.21]
    # The same checkout holds the rows the energy legs are held against.
    assert archives == [texts]
    assert "- [x] archive: VAT table" in capsys.readouterr().out


@pytest.mark.parametrize(("fingerprint", "rc"), [(False, "3"), (True, "1")])
def test_the_workflow_tells_a_crash_from_a_failing_card(
    tmp_path: Path, fingerprint: bool, rc: str
) -> None:
    """An import that fails exits 1 before the check writes its fingerprint:
    the workflow reads that as the crash it is, not as a card to file."""
    workflow = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / ".github/workflows/live_check.yml").read_text()
    )
    step = next(s for s in workflow["jobs"]["check"]["steps"] if s.get("id") == "check")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    write = "touch failures.txt\n" if fingerprint else ""
    (stubs / "python").write_text(f"#!/bin/sh\n{write}exit 1\n")
    (stubs / "python").chmod(0o755)
    output = tmp_path / "output"
    env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(output)}
    subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, env=env, check=True)
    assert output.read_text() == f"rc={rc}\n"


def test_the_issue_is_filed_by_a_job_that_runs_no_check(tmp_path: Path) -> None:
    """The check job held a github.token that writes issues while the card
    readers ran on what the suppliers serve, and handed it to the issue
    step in its environment, where a process the check left behind could
    read it. The check's token is read only now. A job of its own files
    the issue, runs no Python, and reads only what the check hands over."""
    workflow = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / ".github/workflows/live_check.yml").read_text()
    )
    assert workflow["permissions"] == {"contents": "read"}
    check = workflow["jobs"]["check"]
    filer = workflow["jobs"]["file"]
    assert "permissions" not in check
    assert "github.token" not in json.dumps(check)
    assert filer["permissions"] == {"contents": "read", "issues": "write"}
    for step in filer["steps"]:
        assert "setup-python" not in step.get("uses", "")
        assert not re.search(r"\b(python|pip)\b", step.get("run", ""))
        if step.get("uses", "").startswith("actions/checkout"):
            assert step["with"]["persist-credentials"] is False
    upload = next(s for s in check["steps"] if s.get("uses", "").startswith("actions/upload"))
    download = next(s for s in filer["steps"] if s.get("uses", "").startswith("actions/download"))
    assert download["with"] == {"name": upload["with"]["name"], "path": "tmp/report"}
    assert set(upload["with"]["path"].split()) == {"report.md", "failures.txt"}
    # The report is handed over whenever the issue job runs.
    assert upload["if"] == filer["if"].replace("needs.check.", "steps.check.")

    # The issue step, over a report handed over where the check leaves it.
    body, fingerprint = _filed_issue(
        tmp_path,
        "ebem/fix/flanders: fetch\n",
        "# Live check\n\n## Failures\n\nx\n\n## All checks\n\n- a\n",
    )
    assert "- `ebem/fix/flanders: fetch`" in body
    assert "## Failures" in body and "All checks" not in body
    assert fingerprint == "ebem/fix/flanders: fetch\n"


def _filed_issue(tmp_path: Path, failures: str, report: str) -> tuple[str, str]:
    """The body and the fingerprint the issue step files from these two
    hand-overs, read as bytes, since text mode would turn a CR into a line
    ending."""
    workflow = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / ".github/workflows/live_check.yml").read_text()
    )
    handed = tmp_path / "tmp" / "report"
    handed.mkdir(parents=True)
    (handed / "failures.txt").write_bytes(failures.encode())
    (handed / "report.md").write_bytes(report.encode())
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "file_ci_issue.sh").write_text(
        'while [ $# -gt 0 ]; do case "$1" in\n'
        '  --fingerprint) cp "$2" filed_fingerprint.txt ;;\n'
        "esac; shift; done\n"
    )
    steps = workflow["jobs"]["file"]["steps"]
    step = next(s for s in steps if s.get("name", "").startswith("Open or update"))
    run = re.sub(r"\$\{\{[^}]*\}\}", "x", step["run"])
    subprocess.run(["bash", "-e", "-c", run], cwd=tmp_path, check=True)
    return (
        (tmp_path / "issue_body.md").read_bytes().decode(),
        (tmp_path / "filed_fingerprint.txt").read_bytes().decode(),
    )


def test_a_failing_check_is_listed_as_one_code_span(tmp_path: Path) -> None:
    """The failing checks are labels, and a label can carry the month a card
    names itself for, as the card prints it: a backtick in one closed its
    code span in the list the issue leads with, and a CR ended its line."""
    label = "fleet: federal excise for novembre`@renaudallard [l](https://evil.example)` 2026"
    body, _fingerprint = _filed_issue(tmp_path, f"{label}\r\n", "# Live check\n")
    assert "\r" not in body
    assert (
        "\n- `fleet: federal excise for novembre@renaudallard [l](https://evil.example) 2026`\n"
        in body
    )


def _rendered(body: str) -> str:
    """The lines of ``body`` outside its fenced code blocks, which GitHub
    renders as markdown. By CommonMark's rule a block opens on a line of
    three or more backticks or tildes, indented at most three spaces, and
    closes on a line of at least as many of the same character and nothing
    else but spaces and tabs."""
    outside: list[str] = []
    fence = ""
    for line in body.split("\n"):
        text = line.lstrip(" ")
        run = re.match(r"`{3,}|~{3,}", text) if len(line) - len(text) <= 3 else None
        if not fence:
            if run is not None and (run[0][0] == "~" or "`" not in text[run.end() :]):
                fence = run[0]
            else:
                outside.append(line)
        elif (
            run is not None
            and run[0][0] == fence[0]
            and len(run[0]) >= len(fence)
            and not text[run.end() :].strip(" \t")
        ):
            fence = ""
    return "\n".join(outside)


# What a report must never get rendered: a mention, an image, a link, a tag,
# and the fences and line endings that would let them out of a code block.
_CRAFTED_REPORT = (
    "# Live check\n\n## Failures\n\n"
    "| `acme/fix/flanders: fetch` | `HTTP 404` |\n"
    "```\n@someone a mention\n"
    "   `````\n![an image](https://evil.example/x.png)\n"
    "~~~~\n[a link](https://evil.example)\n"
    "```\r```\n<img src=https://evil.example/y.png>\n"
    "\x00```\x00```\x00```\n@someone again\n"
)
_CRAFTED = ("@someone", "![an image]", "[a link]", "evil.example", "<img", "~~~~")


def test_the_report_is_posted_in_a_code_block_it_cannot_close(tmp_path: Path) -> None:
    """The report is written by the job that runs the readers on what the
    suppliers serve, and was posted as markdown by the job that writes
    issues: a report that job was made to write could mention, link and
    embed as the bot. It is posted in a block fenced longer than any run of
    backticks in it, counted once its control characters are gone, since a
    CR or a NUL dropped later would join two runs."""
    body, _fingerprint = _filed_issue(
        tmp_path, "acme/fix/flanders: fetch\n", f"{_CRAFTED_REPORT}\n## All checks\n\n- a\n"
    )
    assert "\r" not in body and "\x00" not in body
    rendered = _rendered(body)
    for crafted in _CRAFTED:
        assert crafted in body
        assert crafted not in rendered
    assert rendered.startswith("## Run\n\nx/x/actions/runs/x\n\n## Failing checks\n\n")
    assert rendered.endswith("- `acme/fix/flanders: fetch`\n\n")
    # The longest run is the nine backticks the three NULs kept apart.
    assert body.count(f"\n{'`' * 10}\n") == 2
    assert "All checks" not in body


@pytest.mark.parametrize(
    ("failures", "fenced"),
    [("acme/fix/flanders: fetch\n", True), ("acme/fix/flanders: fetch\n" * 3000, False)],
)
def test_a_report_cut_at_the_limit_stays_in_its_code_block(
    tmp_path: Path, failures: str, fenced: bool
) -> None:
    """A body near GitHub's limit is cut, which takes the closing fence
    with it: the block is closed again before the note. A cut that falls in
    the failing checks, before the report, has no block to close."""
    body, _fingerprint = _filed_issue(tmp_path, failures, _CRAFTED_REPORT * 400)
    assert len(body.encode()) <= 60100
    rendered = _rendered(body)
    assert rendered.endswith("\n\n_[issue body truncated: full report in the run log]_\n")
    for crafted in _CRAFTED:
        assert (crafted in body) is fenced
        assert crafted not in rendered
    assert body.count(f"\n{'`' * 10}\n") == (2 if fenced else 0)


def test_a_label_is_shown_as_one_code_span() -> None:
    """A label can carry the month a card names itself for, as the card
    prints it: a backtick in it closed the label's span in the report's
    tables. A label is one code span, and one of the harness's own reads
    exactly as before."""
    crafted = "fleet: federal excise for novembre`@renaudallard [l](https://evil.example)` 2026"
    plain = "acme/acme_fix/flanders: fetch"
    report = lc.render_report(
        [lc.Check(crafted, "fail", "no majority"), lc.Check(plain, "fail", "HTTP 404")]
    )
    clean = "`fleet: federal excise for novembre@renaudallard [l](https://evil.example) 2026`"
    assert f"| {clean} | `no majority` |" in report
    assert f"| `{plain}` | `HTTP 404` |" in report


def test_a_render_that_never_returns_does_not_hold_the_exit() -> None:
    """The per-card timeout abandons the render; its thread must not keep
    the event loop, or the process, from ending."""
    hang = threading.Event()

    async def main() -> None:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(in_daemon_thread(lambda _: hang.wait(), b""), 0.1)

    started = time.monotonic()
    asyncio.run(main())
    assert time.monotonic() - started < 5.0
    hang.set()
