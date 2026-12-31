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

"""scripts/energyvision_listing.py: the card EnergyVision's listing shows,
held against the one the integration reads."""

from __future__ import annotations

import sys
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.be_gas_prices.const import REGION_BRUSSELS, REGION_FLANDERS, REGION_WALLONIA
from custom_components.be_gas_prices.providers import energyvision
from custom_components.be_gas_prices.providers._rates import FixedRates
from custom_components.be_gas_prices.providers.base import ExtractorError, SupplierSnapshot
from tests import fixture_text

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

# scripts/ is not a package, so it is added to sys.path above rather than
# imported by dotted path; mypy cannot follow that.
import energyvision_listing as evl  # type: ignore[import-not-found]

_FILES = "/sites/default/files/"
_GS1JVG = "energyvision_gas_1_jaar_vast"
_DECEMBER = date(2026, 12, 3)


def test_the_listing_shows_the_highest_version_from_its_day() -> None:
    index = {
        ("2026-12", "GSG", "nl", 1): evl.Indexed("v1", None, 1),
        ("2026-12", "GSG", "nl", 2): evl.Indexed("v2", 10, 2),
        ("2026-12", "GSG", "nl", 4): evl.Indexed("v4", None, 4),
        ("2026-11", "GS1JVG", "nl", 2): evl.Indexed("nov2", 10, 3),
    }
    # A version with a day shows from that day in the running month alone,
    # and only consecutive versions count.
    assert evl.shown(index, "GSG", "nl", "2026-12", date(2026, 12, 9)).path == "v1"
    assert evl.shown(index, "GSG", "nl", "2026-12", date(2026, 12, 10)).path == "v2"
    assert evl.shown(index, "GSG", "nl", "2026-12", date(2026, 11, 30)) is None
    # No first version in the index: the second over the one found by name.
    assert evl.shown(index, "GS1JVG", "nl", "2026-11", _DECEMBER).path == "nov2"
    assert evl.shown(index, "GS1JVG", "WAL", "2026-11", _DECEMBER) is None


@dataclass
class _Card:
    extractor: Any
    contract: str
    region: str
    snapshot: SupplierSnapshot


def _november(name: str, price: float) -> _Card:
    text = fixture_text("energyvision", "EV-1126-GS1JVG-nl_1.pdf", "layout")
    snap = energyvision.parse_snapshot(_GS1JVG, REGION_FLANDERS, text)
    snap = replace(
        snap,
        energy=replace(snap.energy, price=price),
        source_url=f"https://www.energyvision.be{_FILES}2026-11/{name}",
    )
    return _Card(energyvision.EXTRACTOR, _GS1JVG, REGION_FLANDERS, snap)


async def _against(card: _Card, files: dict[int, str], theirs: float | None) -> Any:
    read = AsyncMock(return_value=None if theirs is None else _november("x.pdf", theirs).snapshot)
    with (
        patch.object(evl, "index_files", AsyncMock(return_value=files)),
        patch.object(evl.energyvision, "_read", read),
    ):
        return await evl.against_listing(AsyncMock(), [card], _DECEMBER), read


async def test_a_card_the_listing_shows_under_another_name_is_read_and_compared() -> None:
    """The listing shows "-2_1011_1", the integration read "-2_1": the same
    figures pass, other figures fail."""
    files = {8473: f"{_FILES}2026-11/EV-1126-GS1JVG-nl-2_1011_1.pdf"}
    same, read = await _against(_november("EV-1126-GS1JVG-nl-2_1.pdf", 0.092), files, 0.092)
    assert [status for _label, status, _detail in same] == ["ok"]
    assert read.call_args.args[3] == (
        f"https://www.energyvision.be{_FILES}2026-11/EV-1126-GS1JVG-nl-2_1011_1.pdf"
    )
    other, _read = await _against(_november("EV-1126-GS1JVG-nl_2.pdf", 0.0995), files, 0.092)
    [(label, status, detail)] = other
    assert (label, status) == (
        "energyvision/energyvision_gas_1_jaar_vast/flanders: the card the listing shows",
        "fail",
    )
    assert detail == (
        "2026-11: the listing shows EV-1126-GS1JVG-nl-2_1011_1.pdf at 9.20 c€/kWh, "
        "the integration reads EV-1126-GS1JVG-nl_2.pdf at 9.95 c€/kWh"
    )


async def test_a_card_the_listing_finds_by_name_or_shows_as_read_passes() -> None:
    card = _november("EV-1126-GS1JVG-nl-2_1.pdf", 0.092)
    unread, read = await _against(card, {}, None)
    assert [status for _l, status, _d in unread] == ["ok"]
    read.assert_not_called()
    shown = {8480: f"{_FILES}2026-11/EV-1126-GS1JVG-nl-2_1.pdf"}
    same, read = await _against(card, shown, None)
    assert [status for _l, status, _d in same] == ["ok"]
    read.assert_not_called()


async def test_an_error_in_the_index_is_its_row_not_the_end_of_the_run() -> None:
    """The live check has more to report: any error reading the index or the
    card it shows is the row's failure."""
    card = _november("EV-1126-GS1JVG-nl-2_1.pdf", 0.092)
    broken = AsyncMock(side_effect=ValueError("not a number"))
    with patch.object(evl, "index_files", broken):
        [(_label, status, detail)] = await evl.against_listing(AsyncMock(), [card], _DECEMBER)
    assert (status, detail) == ("fail", "ValueError: not a number")
    files = {8473: f"{_FILES}2026-11/EV-1126-GS1JVG-nl-2_1011_1.pdf"}
    with (
        patch.object(evl, "index_files", AsyncMock(return_value=files)),
        patch.object(evl.energyvision, "_read", AsyncMock(side_effect=KeyError("tier"))),
    ):
        [(_label, status, _detail)] = await evl.against_listing(AsyncMock(), [card], _DECEMBER)
    assert status == "fail"


async def test_a_product_the_listing_does_not_show_passes_as_found_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As the integration reads it: by name, the index no account of it."""
    from custom_components.be_gas_prices.providers import _energyvision_index as evi

    script = evi._Script({}, 8490, "", 12, products=frozenset({("GSG", "nl")}))
    monkeypatch.setattr(evi, "_HELD", evi._Held(script=script))
    files = {8473: f"{_FILES}2026-11/EV-1126-GS1JVG-nl-2_1011_1.pdf"}
    [(_label, status, detail)], read = await _against(
        _november("EV-1126-GS1JVG-nl.pdf", 0.0995), files, 0.092
    )
    assert (status, detail) == ("ok", "2026-11: not a product the listing shows, found by name")
    read.assert_not_called()


async def test_the_walloon_card_is_held_to_the_listing_under_its_new_name() -> None:
    """From January 2027 the French GSG card is filed as "GSG-fr", which the
    index holds under another product than "GSG-WAL-fr"."""
    text = fixture_text("energyvision", "EV-0127-GSG-fr.pdf", "layout")
    name = f"{_FILES}2026-12/EV-0127-GSG-fr.pdf"
    snap = energyvision.parse_snapshot(
        "energyvision_gas",
        REGION_WALLONIA,
        text,
        source_url=f"https://www.energyvision.be{name}",
    )
    card = _Card(energyvision.EXTRACTOR, "energyvision_gas", REGION_WALLONIA, snap)
    files = {8628: name, 8700: f"{_FILES}2027-01/EV-0127-GSG-fr-2.pdf"}
    with (
        patch.object(evl, "index_files", AsyncMock(return_value=files)),
        patch.object(
            evl.energyvision,
            "_read",
            AsyncMock(return_value=replace(snap, energy=replace(snap.energy, price=0.08))),
        ),
    ):
        [(_label, status, detail)] = await evl.against_listing(
            AsyncMock(), [card], date(2027, 1, 15)
        )
    assert status == "fail"
    assert "the listing shows EV-0127-GSG-fr-2.pdf at 8.00 c€/kWh" in detail


async def test_an_index_that_does_not_answer_is_transient_and_brussels_is_left_out() -> None:
    card = _november("EV-1126-GS1JVG-nl-2_1.pdf", 0.092)
    down = AsyncMock(side_effect=ExtractorError("network error fetching x: reset"))
    with patch.object(evl, "index_files", down):
        [(_label, status, _detail)] = await evl.against_listing(AsyncMock(), [card], _DECEMBER)
    assert status == "transient"
    brusol = replace(card, region=REGION_BRUSSELS, contract="energyvision_gas")
    with patch.object(evl, "index_files", down):
        assert await evl.against_listing(AsyncMock(), [brusol], _DECEMBER) == []
    assert isinstance(card.snapshot.energy, FixedRates)
