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

"""fluvius.py: the data management fee off Fluvius's yearly gas tariff sheet."""

from __future__ import annotations

import io
import logging
import threading
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.be_gas_prices import fluvius
from custom_components.be_gas_prices.fluvius import ensure_tariff_sheet
from custom_components.be_gas_prices.providers.base import (
    CardNotListedError,
    ExtractorError,
    SheetNetwork,
)
from tests.test_xlsx import _rewritten

_FIXTURES = Path(__file__).parent / "fixtures" / "fluvius"
# Fluvius Antwerpen's sheets as served: 2026's, 2027's, and 2024's, whose
# title is set in capitals.
_SHEET_2026 = (_FIXTURES / "gas_antwerpen_2026.xlsx").read_bytes()
_SHEET_2027 = (_FIXTURES / "gas_antwerpen_2027.xlsx").read_bytes()
_SHEET_2024 = (_FIXTURES / "gas_antwerpen_2024.xlsx").read_bytes()

_PUBLICATION = (
    "/nl/publicatie/fluvius-antwerpen-distributienettarief-afname-aardgas-01012026-31122026"
)
_WORKBOOK = (
    "/sites/fluvius/files/2025-11/"
    "distributienettarieven-gas-afname-fluvius-antwerpen-01012026-31122026.xlsx"
)


def _flagged(workbook: bytes, offset: int, value: int) -> bytes:
    """``workbook`` with one byte of the worksheet's central directory entry
    set: offset 8 the encryption flag, 6 the zip version to extract."""
    name = b"xl/worksheets/sheet1.xml"
    start = workbook.find(b"PK\x01\x02")
    while workbook[start + 46 : start + 46 + len(name)] != name:
        start = workbook.find(b"PK\x01\x02", start + 4)
    data = bytearray(workbook)
    data[start + offset] |= value
    return bytes(data)


def _damaged(workbook: bytes) -> bytes:
    """``workbook`` with bytes flipped inside the worksheet's compressed
    data: the zip directory still reads, the inflate does not."""
    with zipfile.ZipFile(io.BytesIO(workbook)) as z:
        info = z.getinfo("xl/worksheets/sheet1.xml")
    start = info.header_offset + 30 + len(info.filename.encode()) + len(info.extra) + 50
    data = bytearray(workbook)
    for i in range(start, start + 30):
        data[i] ^= 0xFF
    return bytes(data)


# The 2026 workbook with a sheet the XML parser raises a bare LookupError on.
_UNKNOWN_ENCODING = _rewritten(_SHEET_2026, b'<?xml version="1.0" encoding="x-none"?><worksheet/>')


@pytest.fixture(autouse=True)
def _nothing_held() -> None:
    """conftest holds the published fees; these tests read them."""
    fluvius._cache.clear()
    fluvius._failed_at.clear()


def test_the_fee_is_read_off_the_years_sheet() -> None:
    """17,850000000000001 in the workbook, the tariff in cents."""
    assert fluvius.parse_sheet(_SHEET_2026, 2026) == 17.85
    assert fluvius.parse_sheet(_SHEET_2024, 2024) == 13.16
    # Another year's sheet is not this year's.
    assert fluvius.parse_sheet(_SHEET_2026, 2027) is None


def test_a_fee_outside_the_bounds_is_refused(tmp_path: Path) -> None:
    """A unit slip is not a fee: the same sheet printing a hundred times the
    figure yields nothing rather than a fee a hundred times too high."""
    out = tmp_path / "slipped.xlsx"
    with (
        zipfile.ZipFile(_FIXTURES / "gas_antwerpen_2026.xlsx") as src,
        zipfile.ZipFile(out, "w") as dst,
    ):
        for info in src.infolist():
            data = src.read(info)
            if info.filename == "xl/worksheets/sheet1.xml":
                assert data.count(b"<v>17.850000000000001</v>") == 1
                data = data.replace(b"<v>17.850000000000001</v>", b"<v>1785</v>")
            dst.writestr(info, data)
    assert fluvius.parse_sheet(out.read_bytes(), 2026) is None


class _Body:
    def __init__(self, body: bytes) -> None:
        self._body = body

    async def iter_chunked(self, _size: int) -> Any:
        yield self._body


class _Response:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self.status = status
        self.content_length = None
        self.headers = {"Content-Type": "text/html; charset=utf-8"}
        self.history = ()
        self.url = None
        self.content = _Body(body)

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise ExtractorError(f"HTTP {self.status}")

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *_a: object) -> bool:
        return False


class _Session:
    """Fluvius's listing, publication page and workbook, by address."""

    def __init__(self, workbook: bytes = _SHEET_2026) -> None:
        self.pages = {
            fluvius.LISTING_URL: f'<a href="{_PUBLICATION}">Antwerpen</a>'.encode(),
            fluvius._SITE + _PUBLICATION: f'<a href="{_WORKBOOK}">XLSX</a>'.encode(),
            fluvius._SITE + _WORKBOOK: workbook,
        }
        self.asked: list[str] = []

    def get(self, url: str, *_a: object, **_k: object) -> _Response:
        self.asked.append(url)
        body = self.pages.get(url)
        return _Response(b"", 404) if body is None else _Response(body)


async def test_the_sheet_is_found_from_the_listing_and_kept() -> None:
    session: Any = _Session()
    await ensure_tariff_sheet(session, 2026)
    assert session.asked == [
        fluvius.LISTING_URL,
        fluvius._SITE + _PUBLICATION,
        fluvius._SITE + _WORKBOOK,
    ]
    assert fluvius.data_management_fee(2026) == 17.85
    session.asked.clear()
    await ensure_tariff_sheet(session, 2026)
    assert session.asked == [], "a held year was fetched again"


async def test_the_sheets_are_read_off_the_event_loop() -> None:
    """A workbook is remote content: what it unpacks to and how long that
    takes is up to it, as for every other workbook read."""
    threads: list[threading.Thread] = []
    fee, area = fluvius.parse_sheet, fluvius.parse_area_network

    def recorded(parse: Any) -> Any:
        def call(payload: bytes, year: int) -> Any:
            threads.append(threading.current_thread())
            return parse(payload, year)

        return call

    session: Any = _Session()
    with (
        patch.object(fluvius, "parse_sheet", recorded(fee)),
        patch.object(fluvius, "parse_area_network", recorded(area)),
    ):
        await ensure_tariff_sheet(session, 2026)
        await fluvius.ensure_area_network(session, 2026, "fluvius_antwerpen")
    assert len(threads) == 2
    assert threading.main_thread() not in threads
    assert fluvius.data_management_fee(2026) == 17.85
    assert fluvius.cached_area_network(2026, "fluvius_antwerpen") is not None


async def test_a_sheet_that_does_not_read_is_logged_cut(caplog: pytest.LogCaptureFixture) -> None:
    """The error can quote a cell of the workbook, as long as the workbook
    makes it: each warning shows 500 characters of it."""
    quoted = ValueError("could not convert string to float: " + "9" * 200_000)
    caplog.set_level(logging.WARNING)
    with (
        patch.object(fluvius, "fetch_fee", AsyncMock(side_effect=quoted)),
        patch.object(fluvius, "read_area_network", AsyncMock(side_effect=quoted)),
    ):
        await ensure_tariff_sheet(AsyncMock(), 2026)
        await fluvius.ensure_area_network(AsyncMock(), 2026, "fluvius_antwerpen")
    warnings = [record.getMessage() for record in caplog.records]
    assert [message[:31] for message in warnings[:2]] == [
        "Fluvius 2026 gas tariff sheet c",
        "Fluvius 2026 gas sheet for fluv",
    ]
    assert max(len(message) for message in warnings) < 700


async def test_the_2027_pages_are_found_under_their_new_name() -> None:
    """The listing of 8 December 2026 names 2026's pages as before and
    2027's after their workbook: both are read, fee and area."""
    publication = (
        "/nl/publicatie/distributienettarieven-gas-afname-fluvius-antwerpen-01012027-31122027"
    )
    workbook = (
        "/sites/fluvius/files/2026-12/"
        "distributienettarieven-gas-afname-fluvius-antwerpen-01012027-31122027_0.xlsx"
    )
    session: Any = _Session()
    session.pages[fluvius.LISTING_URL] = (
        f'<a href="{publication}">Antwerpen 2027</a><a href="{_PUBLICATION}">Antwerpen</a>'
    ).encode()
    session.pages[fluvius._SITE + publication] = f'<a href="{workbook}">XLSX</a>'.encode()
    session.pages[fluvius._SITE + workbook] = _SHEET_2027
    await ensure_tariff_sheet(session, 2027)
    await ensure_tariff_sheet(session, 2026)
    assert fluvius.data_management_fee(2027) == 18.48
    assert fluvius.data_management_fee(2026) == 17.85
    await fluvius.ensure_area_network(session, 2027, "fluvius_antwerpen")
    held = fluvius.cached_area_network(2027, "fluvius_antwerpen", stand_in=False)
    assert held == fluvius.parse_area_network(_SHEET_2027, 2027)
    assert held is not None
    assert (held.t1_fixed, held.t2_fixed, held.metering_per_year) == (14.34, 76.12, 18.48)


async def test_a_year_not_listed_yet_yields_nothing_until_the_backoff(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Not a fault: nothing is logged above debug."""
    caplog.set_level(logging.INFO)
    session: Any = _Session()
    await ensure_tariff_sheet(session, 2027)
    await fluvius.ensure_area_network(session, 2027, "fluvius_antwerpen")
    assert fluvius.data_management_fee(2027) is None
    assert fluvius.cached_area_network(2027, "fluvius_antwerpen", stand_in=False) is None
    session.asked.clear()
    await ensure_tariff_sheet(session, 2027)
    await fluvius.ensure_area_network(session, 2027, "fluvius_antwerpen")
    assert session.asked == [], "the backoff did not hold"
    assert caplog.records == []
    with pytest.raises(CardNotListedError):
        await fluvius.fetch_fee(session, 2027)
    with pytest.raises(CardNotListedError):
        await fluvius.read_area_network(session, 2027, "antwerpen")


@pytest.mark.parametrize("listing", ["", '<a href="/nl/publicatie/tarieven-2026">2026</a>'])
async def test_a_listing_naming_no_sheet_at_all_is_a_failure(
    caplog: pytest.LogCaptureFixture, listing: str
) -> None:
    """Emptied, or its pages renamed: read as a year not published yet, it
    left the fee out and the network to what was typed, in silence."""
    caplog.set_level(logging.INFO)
    session: Any = _Session()
    session.pages[fluvius.LISTING_URL] = listing.encode()
    for _ in range(2):
        await ensure_tariff_sheet(session, 2026)
        await fluvius.ensure_area_network(session, 2026, "fluvius_antwerpen")
    said = "not fetched: the listing names no gas tariff sheet at all"
    assert [record.getMessage() for record in caplog.records] == [
        f"Fluvius 2026 gas tariff sheet {said}",
        f"Fluvius 2026 gas sheet for fluvius_antwerpen {said}",
        f"Fluvius 2025 gas sheet for fluvius_antwerpen {said}",
    ]


@pytest.mark.parametrize("held", [None, 2024])
async def test_an_area_listed_for_neither_year_is_logged_once_a_backoff(
    caplog: pytest.LogCaptureFixture, held: int | None
) -> None:
    """The listing names other areas alone: no year waiting for its sheet,
    and an older one read for a past bill stands in."""
    caplog.set_level(logging.INFO)
    if held is not None:
        fluvius._area[(held, "fluvius_west")] = SheetNetwork(
            t1_fixed=20.0,
            t1_proportional=0.03,
            t2_fixed=100.0,
            t2_proportional=0.01,
            metering_per_year=19.0,
        )
    stands_in = "no earlier one stands in" if held is None else f"{held}'s stands in"
    session: Any = _Session()
    for _ in range(2):
        await fluvius.ensure_area_network(session, 2026, "fluvius_west")
    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        ("WARNING", f"Fluvius lists no 2026 gas sheet for fluvius_west, {stands_in}")
    ]


async def test_a_sheet_not_fetched_is_logged_once_a_backoff(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fluvius down, the fee is left out and the year before's network bills:
    both were said to nobody."""
    caplog.set_level(logging.INFO)
    down = AsyncMock(side_effect=ExtractorError(f"HTTP 503 fetching {fluvius.LISTING_URL}"))
    with patch.object(fluvius, "fetch_text", down):
        for _ in range(2):
            await ensure_tariff_sheet(AsyncMock(), 2026)
            await fluvius.ensure_area_network(AsyncMock(), 2026, "fluvius_antwerpen")
    said = f"not fetched: HTTP 503 fetching {fluvius.LISTING_URL}"
    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        ("WARNING", f"Fluvius 2026 gas tariff sheet {said}"),
        ("WARNING", f"Fluvius 2026 gas sheet for fluvius_antwerpen {said}"),
        ("WARNING", f"Fluvius 2025 gas sheet for fluvius_antwerpen {said}"),
    ]


def _listing_2027(workbook: bytes) -> Any:
    """2026's sheet as served, and ``workbook`` listed as 2027's."""
    publication = (
        "/nl/publicatie/distributienettarieven-gas-afname-fluvius-antwerpen-01012027-31122027"
    )
    address = "/sites/fluvius/files/2026-12/antwerpen-01012027-31122027_0.xlsx"
    session: Any = _Session()
    session.pages[fluvius.LISTING_URL] = (
        f'<a href="{publication}">2027</a><a href="{_PUBLICATION}">2026</a>'
    ).encode()
    session.pages[fluvius._SITE + publication] = f'<a href="{address}">XLSX</a>'.encode()
    session.pages[fluvius._SITE + address] = workbook
    return session


async def test_a_listed_sheet_giving_nothing_is_logged_once_a_backoff(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """2026's workbook listed as 2027's reads and gives neither fee nor
    network for 2027: each is named by its year, the area's with the year
    that stands in, and nothing the server sent; not again in the backoff."""
    caplog.set_level(logging.WARNING)
    session = _listing_2027(_SHEET_2026)
    for _ in range(2):
        await ensure_tariff_sheet(session, 2027)
        await fluvius.ensure_area_network(session, 2027, "fluvius_antwerpen")
    assert [record.getMessage() for record in caplog.records] == [
        "Fluvius lists a 2027 gas tariff sheet that gives no data management fee",
        "Fluvius lists a 2027 gas sheet for fluvius_antwerpen that gives no network, "
        "2026's stands in",
    ]
    assert fluvius.cached_area_network(2027, "fluvius_antwerpen") == fluvius.parse_area_network(
        _SHEET_2026, 2026
    )


async def test_a_listed_sheet_giving_nothing_with_none_before_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Neither 2027's sheet nor 2026's gives a network: each is named, and
    nothing stands in."""
    caplog.set_level(logging.WARNING)
    session = _listing_2027(_SHEET_2024)
    session.pages[fluvius._SITE + _WORKBOOK] = _SHEET_2024
    await fluvius.ensure_area_network(session, 2027, "fluvius_antwerpen")
    assert [record.getMessage() for record in caplog.records] == [
        f"Fluvius lists a {year} gas sheet for fluvius_antwerpen that gives no network, "
        "no earlier one stands in"
        for year in (2027, 2026)
    ]
    assert fluvius.cached_area_network(2027, "fluvius_antwerpen") is None


@pytest.mark.parametrize(
    ("label", "body"),
    [
        ("a maintenance page answered with 200", b"<html>maintenance</html>"),
        ("an empty body", b""),
        ("a truncated workbook", _SHEET_2026[:4000]),
        ("a workbook with damaged compressed data", _damaged(_SHEET_2026)),
        ("a directory entry flagged encrypted", _flagged(_SHEET_2026, 8, 0x01)),
        ("a directory entry of a zip version to come", _flagged(_SHEET_2026, 6, 199)),
        ("a sheet in an encoding the parser does not know", _UNKNOWN_ENCODING),
    ],
)
async def test_a_body_that_is_not_a_sheet_never_raises(label: str, body: bytes) -> None:
    """The fetch runs inside the coordinator tick, where anything escaping
    would fail the refresh."""
    session: Any = _Session(body)
    await ensure_tariff_sheet(session, 2026)
    assert fluvius.data_management_fee(2026) is None, label
    assert 2026 in fluvius._failed_at


def test_an_areas_network_is_read_off_its_sheet() -> None:
    """The T1 and T2 terms with every charge per kWh below them, and the fee,
    excluding VAT: with 6% VAT the 15,68 and 83,22 EUR a year, 2,26 and 0,91
    c/kWh and 18,92 EUR every card of October 2026 prints for Antwerpen. The
    2024 sheet names its levy row otherwise and reads all the same."""
    terms = fluvius.parse_area_network(_SHEET_2026, 2026)
    assert terms is not None
    assert terms.t1_fixed == 14.79
    assert terms.t1_proportional == pytest.approx(0.020533 + 0.0003667 + 0.0003405 + 0.0000467)
    assert terms.t2_fixed == 78.51
    assert terms.t2_proportional == pytest.approx(0.0077903 + 0.0003667 + 0.0003405 + 0.0000467)
    assert terms.metering_per_year == 17.85
    assert round(terms.t1_fixed * 1.06, 2) == 15.68
    assert round(terms.t2_fixed * 1.06, 2) == 83.22
    assert round(terms.t1_proportional * 106, 2) == 2.26
    assert round(terms.t2_proportional * 106, 2) == 0.91
    older = fluvius.parse_area_network(_SHEET_2024, 2024)
    assert older is not None
    assert older.t1_proportional == pytest.approx(0.0210994 + 0.0005831 + 0.0002389 + 0.0000512)
    assert fluvius.parse_area_network(_SHEET_2026, 2027) is None


async def test_a_custom_entry_reads_its_areas_network_and_the_year_before_stands_in() -> None:
    """Off the area's own sheet, kept; a year Fluvius lists no sheet for yet
    reads the year before's to stand in, never a later one, and a key that is
    not a Fluvius area asks for nothing."""
    session: Any = _Session()
    await fluvius.ensure_area_network(session, 2026, "fluvius_antwerpen")
    held = fluvius.cached_area_network(2026, "fluvius_antwerpen")
    assert held == fluvius.parse_area_network(_SHEET_2026, 2026)
    session.asked.clear()
    await fluvius.ensure_area_network(session, 2026, "fluvius_antwerpen")
    assert session.asked == [], "a held sheet was fetched again"
    await fluvius.ensure_area_network(session, 2027, "fluvius_antwerpen")
    assert fluvius.cached_area_network(2027, "fluvius_antwerpen") == held
    assert fluvius.cached_area_network(2025, "fluvius_antwerpen") is None
    assert fluvius.cached_area_network(2026, "fluvius_west") is None
    session.asked.clear()
    await fluvius.ensure_area_network(session, 2027, "fluvius_antwerpen")
    assert session.asked == [], "the backoff did not hold"
    await fluvius.ensure_area_network(session, 2026, "ores")
    assert session.asked == []


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"<html>maintenance</html>", id="a maintenance page"),
        pytest.param(_UNKNOWN_ENCODING, id="an encoding the parser does not know"),
    ],
)
async def test_an_areas_sheet_that_does_not_read_never_raises(body: bytes) -> None:
    session: Any = _Session(body)
    await fluvius.ensure_area_network(session, 2026, "fluvius_antwerpen")
    assert fluvius.cached_area_network(2026, "fluvius_antwerpen") is None
    assert (2026, "fluvius_antwerpen") in fluvius._area_failed_at


def test_the_store_round_trips_and_never_replaces_a_read() -> None:
    fluvius.hold(2026, 17.85)
    stored = fluvius.held_table()
    assert stored == {"2026": 17.85}
    fluvius._cache.clear()
    fluvius.restore(stored)
    assert fluvius.data_management_fee(2026) == 17.85
    fluvius.restore({"2026": 18.0, "2025": 1785.0, "x": 1.0, "2024": "n/a"})
    assert fluvius.held_table() == {"2026": 17.85}
    fluvius.restore(None)
    assert fluvius.held_table() == {"2026": 17.85}
