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

"""Test configuration: import path, custom integrations and the time zone."""

from __future__ import annotations

import sys
import threading
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.card_texts import RENDER_THREAD


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Enable custom_components/ loading for every test that uses hass."""
    return


@pytest.fixture(autouse=True)
def _force_brussels_timezone(request: pytest.FixtureRequest) -> Iterator[None]:
    """Pin every test to Europe/Brussels.

    The hass fixture defaults to US/Pacific, which would hide every month
    boundary and archive offset bug a Belgian integration can have. Kept
    synchronous: the hass branch runs on the loop hass owns before it starts,
    and a pure helper test never starts one.
    """
    if "hass" in request.fixturenames:
        hass: HomeAssistant = request.getfixturevalue("hass")
        hass.loop.run_until_complete(hass.config.async_set_time_zone("Europe/Brussels"))
        yield
        return
    original = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(ZoneInfo("Europe/Brussels"))
    try:
        yield
    finally:
        dt_util.set_default_time_zone(original)


@pytest.fixture(autouse=True)
def _recorder_as_loaded() -> Iterator[None]:
    """Count Home Assistant's recorder as running, as it is in production.

    The tests read the meter through stubs on a Home Assistant that never
    loads the recorder, which would raise the recorder_missing card on
    every entry. A test of that case patches it back to False.
    """
    with patch("custom_components.be_gas_prices.issues.recorder_loaded", return_value=True):
        yield


@pytest.fixture(autouse=True)
def _render_threads_wound_down() -> Iterator[None]:
    """A card render settles its awaited result from a daemon thread, which
    may still be winding down when the test ends: waited for here, before
    Home Assistant's check for threads a test left behind."""
    yield
    for thread in threading.enumerate():
        if thread.name == RENDER_THREAD:
            thread.join(timeout=10)


_JUSTEL_PAGE = (
    Path(__file__).resolve().parent / "fixtures" / "justel" / "loi_programme_2004_fr.html"
)


@pytest.fixture(scope="session")
def excise_law_steps() -> tuple[tuple[date, float, float], ...]:
    """Article 419 as Justel served it on 2026-10-19, parsed once."""
    from custom_components.be_gas_prices import excise_law

    return excise_law.parse(_JUSTEL_PAGE.read_bytes().decode("iso-8859-1"))


@pytest.fixture(scope="session")
def protected_law_steps() -> tuple[tuple[date, float], ...]:
    """The protected customer's rate of that same article, parsed once."""
    from custom_components.be_gas_prices import excise_law

    return excise_law.parse_protected(_JUSTEL_PAGE.read_bytes().decode("iso-8859-1"))


@pytest.fixture(scope="session")
def contribution_law_steps() -> tuple[tuple[date, float], ...]:
    """The energy contribution of that same article, parsed once."""
    from custom_components.be_gas_prices import excise_law

    return excise_law.parse_contribution(_JUSTEL_PAGE.read_bytes().decode("iso-8859-1"))


@pytest.fixture(autouse=True)
def _excise_law_as_published(
    excise_law_steps: tuple[tuple[date, float, float], ...],
    protected_law_steps: tuple[tuple[date, float], ...],
    contribution_law_steps: tuple[tuple[date, float], ...],
) -> Iterator[None]:
    """The tick reads the excise law from Justel. Tests see the article as it
    was published instead of the network, and whatever a test holds is put
    back before the next one."""
    from custom_components.be_gas_prices import excise_law

    excise_law._HELD[:] = excise_law_steps
    excise_law._PROTECTED_HELD[:] = protected_law_steps
    excise_law._CONTRIBUTION_HELD[:] = contribution_law_steps
    with patch.object(excise_law, "ensure_excise_law", AsyncMock()):
        yield
    excise_law._HELD.clear()
    excise_law._PROTECTED_HELD.clear()
    excise_law._CONTRIBUTION_HELD.clear()


_TARBEL_WORKBOOK = Path(__file__).resolve().parent / "fixtures" / "tarbel" / "accijnzen.xlsx"


@pytest.fixture(scope="session")
def excise_tariff_periods() -> tuple[tuple[date, date | None, float, float], ...]:
    """FPS Finance's excise tariff as served on 2026-10-19, its version of
    1 August 2026, parsed once."""
    from custom_components.be_gas_prices import tarbel

    return tarbel.parse(_TARBEL_WORKBOOK.read_bytes())


@pytest.fixture(scope="session")
def protected_tariff_periods() -> tuple[tuple[date, date | None, float], ...]:
    """The protected customer's periods of that same workbook, parsed once."""
    from custom_components.be_gas_prices import tarbel

    return tarbel.parse_protected(_TARBEL_WORKBOOK.read_bytes())


@pytest.fixture(scope="session")
def contribution_tariff_periods() -> tuple[tuple[date | None, date | None, float], ...]:
    """The energy contribution's periods of that same workbook, parsed once."""
    from custom_components.be_gas_prices import tarbel

    return tarbel.parse_contribution(_TARBEL_WORKBOOK.read_bytes())


@pytest.fixture(autouse=True)
def _excise_tariff_as_published(
    excise_tariff_periods: tuple[tuple[date, date | None, float, float], ...],
    protected_tariff_periods: tuple[tuple[date, date | None, float], ...],
    contribution_tariff_periods: tuple[tuple[date | None, date | None, float], ...],
) -> Iterator[None]:
    """The tick reads FPS Finance's excise tariff. Tests see it as it was
    published instead of the network, and whatever a test holds is put back
    before the next one."""
    from custom_components.be_gas_prices import tarbel

    tarbel._HELD.clear()
    tarbel._PROTECTED_HELD.clear()
    tarbel._CONTRIBUTION_HELD.clear()
    tarbel.hold(excise_tariff_periods)
    tarbel.hold_protected(protected_tariff_periods)
    tarbel.hold_contribution(contribution_tariff_periods)
    with patch.object(tarbel, "ensure_tariff", AsyncMock()):
        yield
    tarbel._HELD.clear()
    tarbel._PROTECTED_HELD.clear()
    tarbel._CONTRIBUTION_HELD.clear()


@pytest.fixture(autouse=True)
def _vat_table_unread() -> Iterator[None]:
    """The tick reads the card archive's VAT table. Tests start with none
    held, the residential rate of const.py, and never reach the network."""
    from custom_components.be_gas_prices import vat_rates

    vat_rates._RESIDENTIAL.clear()
    vat_rates._TABLE.fetched_at = None
    vat_rates._TABLE.failed_at = None
    with patch.object(vat_rates, "ensure_vat_rates", AsyncMock()):
        yield
    vat_rates._RESIDENTIAL.clear()


@pytest.fixture(autouse=True)
def _energyvision_index_unread() -> Iterator[None]:
    """EnergyVision's document index is read over the network and held for
    the process. Tests that are not about it get one that cannot be read, so
    every version of a card is asked by name; a test about it patches the
    same name itself and its patch wins."""
    from custom_components.be_gas_prices.providers import _energyvision_index
    from custom_components.be_gas_prices.providers.base import ExtractorError

    _energyvision_index.forget()
    unread = AsyncMock(side_effect=ExtractorError("EnergyVision: document index not read"))
    with patch.object(_energyvision_index, "index_files", unread):
        yield
    _energyvision_index.forget()


@pytest.fixture(autouse=True)
def _law_table_unread() -> Iterator[None]:
    """The tick reads the card archive's law table. Tests start with none
    held, so every month is billed on the readings and const.py, and never
    reach the network."""
    from custom_components.be_gas_prices import law_archive

    law_archive._HELD.clear()
    law_archive._TABLE.fetched_at = None
    law_archive._TABLE.failed_at = None
    with patch.object(law_archive, "ensure_law_archive", AsyncMock()):
        yield
    law_archive._HELD.clear()


@pytest.fixture(autouse=True)
def _network_table_unread() -> Iterator[None]:
    """The tick reads the card archive's network table for a contract taking
    its network from a sheet. Tests start with none held and never reach the
    network."""
    from custom_components.be_gas_prices import network_archive

    network_archive._HELD.clear()
    network_archive._TABLE.fetched_at = None
    network_archive._TABLE.failed_at = None
    with patch.object(network_archive, "ensure_network_archive", AsyncMock()):
        yield
    network_archive._HELD.clear()


# The data management fee each year's Fluvius gas tariff sheet prints, EUR/year
# excluding VAT.
FLUVIUS_FEES = {2025: 17.51, 2026: 17.85}


@pytest.fixture(autouse=True)
def _network_sheets_unread() -> Iterator[None]:
    """A custom entry taking its network off its DSO's tariff sheet reads it
    in the tick. Tests read none unless they hold one, and whatever a test
    holds is gone before the next one."""
    from custom_components.be_gas_prices import (
        brugel,
        contract_periods,
        cwape,
        fluvius,
        network_sheet,
    )

    def forget() -> None:
        fluvius._area.clear()
        fluvius._area_failed_at.clear()
        brugel._held.clear()
        brugel._failed_at.clear()
        cwape._grids.clear()
        cwape._no_grid.clear()
        cwape._failed_at.clear()
        cwape._listing = None

    forget()
    with (
        patch.object(network_sheet, "ensure_network_sheet", AsyncMock()),
        patch.object(contract_periods, "ensure_network_sheet", AsyncMock()),
    ):
        yield
    forget()


@pytest.fixture(autouse=True)
def _fluvius_sheets_as_published() -> Iterator[None]:
    """A Flemish entry's tick reads Fluvius's tariff sheets. Tests see the
    fees as published instead of the network."""
    from custom_components.be_gas_prices import fluvius

    fluvius._cache.clear()
    fluvius._cache.update(FLUVIUS_FEES)
    fluvius._failed_at.clear()
    with patch.object(fluvius, "ensure_tariff_sheet", AsyncMock()):
        yield
    fluvius._cache.clear()
    fluvius._failed_at.clear()
