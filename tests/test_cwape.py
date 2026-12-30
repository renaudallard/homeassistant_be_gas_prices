"""cwape.py: the CWaPE's approved Walloon gas grids."""

from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.be_gas_prices import cwape
from custom_components.be_gas_prices.const import DSO_ORES, DSO_RESA
from custom_components.be_gas_prices.providers.base import SheetNetwork

_FIXTURES = Path(__file__).parent / "fixtures" / "cwape"
_LISTING = (_FIXTURES / "documents.json").read_text(encoding="utf-8")
_ORES_2026 = (_FIXTURES / "ores_gaz_2026.xlsx").read_bytes()
_RESA_2026 = (_FIXTURES / "resa_gaz_2026.xlsx").read_bytes()
_ORES_2025 = (_FIXTURES / "ores_gaz_2025.xlsx").read_bytes()
# A workbook that reads and is no grid: Fluvius's tariff list.
_NOT_A_GRID = (
    Path(__file__).parent / "fixtures" / "fluvius" / "gas_antwerpen_2026.xlsx"
).read_bytes()


def test_each_operators_2026_grid_is_what_the_cards_print() -> None:
    """The fixed term and the rate of gas carried by pipe, with the public
    service, levy and regulatory balance rates added, excluding VAT: with 6%
    VAT the 31,91 and 140,93 EUR a year and 4,29 and 2,21 c/kWh every card of
    October 2026 prints on ORES. Wallonia bills no metering term."""
    grid = cwape.parse_grid(_ORES_2026)
    assert grid is not None
    assert (grid.valid_from, grid.valid_to) == (date(2026, 1, 1), date(2026, 12, 31))
    ores = grid.network
    assert ores.t1_fixed == 30.1
    assert ores.t1_proportional == pytest.approx(
        0.0302172 + 0.0038412 + 0.00191 + 0.0024917 + 0.0000357 + 0.0019706
    )
    assert ores.t2_fixed == 132.95
    assert round(ores.t1_proportional * 106, 2) == 4.29
    assert round(ores.t2_proportional * 106, 2) == 2.21
    assert ores.metering_per_year == 0.0


def test_gas_carried_by_road_is_left_out() -> None:
    """RESA bills a supplement only where the gas is carried by road; every
    card's rate leaves it out: 4,64 c/kWh with VAT on T1."""
    grid = cwape.parse_grid(_RESA_2026)
    assert grid is not None
    assert grid.network.t1_fixed == 32.63
    assert round(grid.network.t1_proportional * 106, 2) == 4.64
    assert round(grid.network.t2_proportional * 106, 2) == 2.53


def test_the_2025_grid_reads_the_same_way() -> None:
    grid = cwape.parse_grid(_ORES_2025)
    assert grid is not None and grid.valid_to == date(2025, 12, 31)
    assert grid.network.t1_fixed == 29.11


def test_the_listing_gives_each_grid_its_year_operator_and_address() -> None:
    documents = cwape.parse_listing(_LISTING)
    ores = cwape.grid_documents(documents, 2026, cwape._OPERATORS[DSO_ORES])
    resa = cwape.grid_documents(documents, 2026, cwape._OPERATORS[DSO_RESA])
    assert [doc.url.rsplit("/", 1)[-1][:8] for doc in ores] == ["ORES%20G"]
    assert [doc.url.rsplit("/", 1)[-1][:8] for doc in resa] == ["RESA%20G"]
    assert all(doc.url.endswith(".xlsx") for doc in ores + resa)
    # An id that came to mean another operator is not read for it.
    assert cwape.grid_documents(documents, 2026, ("453", "RESA")) == []


class _Body:
    def __init__(self, body: bytes) -> None:
        self._body = body

    async def iter_chunked(self, _size: int) -> Any:
        yield self._body


class _Response:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self.status = status
        self.content_length = None
        self.history = ()
        self.url = None
        self.headers: dict[str, str] = {}
        self.content = _Body(body)

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *_a: object) -> bool:
        return False


class _Session:
    """The listing, and ORES's and RESA's 2026 grids, by address."""

    def __init__(self) -> None:
        self.pages: dict[str, bytes] = {cwape._LISTING_URL: _LISTING.encode()}
        for doc in cwape.parse_listing(_LISTING):
            if doc.year == 2026 and doc.url.endswith(".xlsx"):
                self.pages[doc.url] = _ORES_2026 if doc.operator == "453" else _RESA_2026
        self.asked: list[str] = []

    def get(self, url: str, *_a: object, **_k: object) -> _Response:
        self.asked.append(url)
        body = self.pages.get(url)
        return _Response(b"", 404) if body is None else _Response(body)


async def test_a_year_is_read_once_and_the_year_before_stands_in() -> None:
    """Read off one listing and kept; a year whose grid is not listed yet
    reads the year before's, which stands in as the latest begun."""
    session: Any = _Session()
    await cwape.ensure_network(session, 2026, DSO_ORES)
    assert session.asked[0] == cwape._LISTING_URL and len(session.asked) == 2
    held = cwape.cached_network(date(2026, 11, 1), DSO_ORES)
    assert held == cwape.parse_grid(_ORES_2026).network  # type: ignore[union-attr]
    session.asked.clear()
    await cwape.ensure_network(session, 2026, DSO_ORES)
    assert session.asked == [], "a year held was read again"
    await cwape.ensure_network(session, 2028, DSO_RESA)
    assert cwape.cached_network(date(2028, 3, 1), DSO_RESA) is None
    await cwape.ensure_network(session, 2027, DSO_RESA)
    assert cwape.cached_network(date(2027, 3, 1), DSO_RESA) is not None
    assert cwape.cached_network(date(2025, 12, 1), DSO_ORES) is None
    await cwape.ensure_network(session, 2026, "sibelga")


def _listed(path: str, node: int) -> dict[str, str]:
    return {
        "title": "Gaz - Tarif de prélèvement 2026 (xlsx)",
        "rendered_entity": f'<article id="node-{node}"  class="node node--type-document">',
        "field_file": path,
        "field_date_application": "2026 - 2026",
        "field_document_type": "203",
        "field_grd": "453",
    }


async def test_a_grid_revised_for_the_same_days_is_billed_once_listed() -> None:
    """A grid listed again for the same days beside the first, as RESA's
    2027 grid was on 30 November 2026 (here ORES's of 2026 twice): the
    document the service numbered last is billed, whichever the listing
    names first, and one listed once the year was held is read when the
    listing is read again."""
    first = "/sites/default/files/cwape-documents/ORES%20GAZ%202026.xlsx"
    again = "/sites/default/files/cwape-documents/ORES%20GAZ%202026%20bis.xlsx"
    session: Any = _Session()
    session.pages = {
        cwape._LISTING_URL: json.dumps([_listed(first, 6202)]).encode(),
        cwape._SITE + first: _ORES_2026,
        cwape._SITE + again: _ORES_2026,
    }
    await cwape.ensure_network(session, 2026, DSO_ORES)
    held = cwape.valid_on(cwape._grids[DSO_ORES].values(), date(2026, 6, 1))
    assert held is not None and held.revision == 6202

    session.pages[cwape._LISTING_URL] = json.dumps(
        [_listed(first, 6202), _listed(again, 7076)]
    ).encode()
    session.asked.clear()
    await cwape.ensure_network(session, 2026, DSO_ORES)
    assert session.asked == [], "the listing was read again within six hours"
    cwape._listing = None
    await cwape.ensure_network(session, 2026, DSO_ORES)
    assert session.asked == [cwape._LISTING_URL, cwape._SITE + again]
    for order in (list, reversed):
        held = cwape.valid_on(order(list(cwape._grids[DSO_ORES].values())), date(2026, 6, 1))
        assert held is not None and held.revision == 7076


async def test_a_workbook_giving_no_grid_is_read_once_and_any_other_again() -> None:
    """The listing files RESA's 2028 electricity grid among the gas ones:
    a workbook that gives no grid is not downloaded again each time the
    listing is read, where one that could not be fetched is, once the
    backoff is over, and so is a page the site sent in a grid's place,
    which kept the operator on last year's until Home Assistant restarted."""
    good = "/sites/default/files/cwape-documents/ORES%20GAZ%202026.xlsx"
    other = "/sites/default/files/cwape-documents/ORES%20ELEC%202026.xlsx"
    gone = "/sites/default/files/cwape-documents/ORES%20GAZ%202026%20bis.xlsx"
    page = "/sites/default/files/cwape-documents/ORES%20GAZ%202026%20ter.xlsx"
    session: Any = _Session()
    session.pages = {
        cwape._LISTING_URL: json.dumps(
            [_listed(good, 6202), _listed(other, 7077), _listed(gone, 7078), _listed(page, 7079)]
        ).encode(),
        cwape._SITE + good: _ORES_2026,
        cwape._SITE + other: _NOT_A_GRID,
        cwape._SITE + page: b"<html>One moment, please...</html>",
    }
    await cwape.ensure_network(session, 2026, DSO_ORES)
    every = (good, other, gone, page)
    assert session.asked == [cwape._LISTING_URL, *(cwape._SITE + path for path in every)]
    session.asked.clear()
    cwape._listing = None
    await cwape.ensure_network(session, 2026, DSO_ORES)
    assert session.asked == [cwape._LISTING_URL], "asked again within the backoff"
    session.asked.clear()
    cwape._listing = None
    cwape._failed_at.clear()
    session.pages[cwape._SITE + page] = _ORES_2026
    await cwape.ensure_network(session, 2026, DSO_ORES)
    assert session.asked == [cwape._LISTING_URL, cwape._SITE + gone, cwape._SITE + page]
    assert cwape._SITE + page in cwape._grids[DSO_ORES]


async def test_a_workbook_giving_no_grid_is_logged_once(caplog: pytest.LogCaptureFixture) -> None:
    """A workbook that reads and gives no grid is named by its year and
    operator, with the grid that stands in, and nothing the server sent;
    not again once it is known to give none."""
    good = "/sites/default/files/cwape-documents/ORES%20GAZ%202026.xlsx"
    other = "/sites/default/files/cwape-documents/ORES%20GAZ%202026%20bis.xlsx"
    session: Any = _Session()
    session.pages = {
        cwape._LISTING_URL: json.dumps([_listed(good, 6202), _listed(other, 7077)]).encode(),
        cwape._SITE + good: _ORES_2026,
        cwape._SITE + other: _NOT_A_GRID,
    }
    caplog.set_level(logging.WARNING)
    await cwape.ensure_network(session, 2026, DSO_ORES)
    cwape._listing = None
    await cwape.ensure_network(session, 2026, DSO_ORES)
    assert [record.getMessage() for record in caplog.records] == [
        "The CWaPE lists a 2026 gas grid for ores that gives no network, 2026's stands in"
    ]
    cwape._grids.clear()
    cwape._no_grid.clear()
    caplog.clear()
    del session.pages[cwape._SITE + good]
    await cwape.ensure_network(session, 2026, DSO_ORES)
    assert [record.getMessage() for record in caplog.records if "no network" in record.msg] == [
        "The CWaPE lists a 2026 gas grid for ores that gives no network, no earlier one stands in"
    ]


async def test_a_grid_that_does_not_read_is_logged_on_one_short_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The address is the listing's own text, as long as the listing makes
    it: a newline in it forged a line of the log."""
    path = "/sites/x\n2026-11-19 09:00:00.000 ERROR (MainThread) forged\n/ORES " + "x" * 100_000
    listed = {
        "field_document_type": "203",
        "field_grd": "453",
        "field_date_application": "2026 - 2026",
        "field_file": path + ".xlsx",
    }
    session: Any = _Session()
    session.pages[cwape._LISTING_URL] = json.dumps([listed]).encode()
    await cwape.ensure_network(session, 2026, DSO_ORES)
    [message] = [record.getMessage() for record in caplog.records if record.name == cwape.__name__]
    assert message.startswith("CWaPE https://www.cwape.be/sites/x%0A2026-11-19%2009:00:00.000")
    assert "could not be read" in message
    assert "\n" not in message and len(message) < 1200


async def test_a_grid_or_a_listing_that_does_not_read_is_logged_cut(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The error can quote the workbook or the listing, and the grid's
    address is the listing's own: each warning shows 500 characters of
    either."""
    quoted = ValueError("could not convert string to float: " + "9" * 200_000)
    address = f"{cwape._SITE}/{'a' * 200_000}/ORES%20GAZ%202026.xlsx"
    grid = cwape._Document(cwape._OPERATORS[DSO_ORES][0], 2026, address)
    caplog.set_level(logging.WARNING)
    with (
        patch.object(cwape, "read_listing", AsyncMock(return_value=[grid])),
        patch.object(cwape, "read_grid", AsyncMock(side_effect=quoted)),
    ):
        await cwape.ensure_network(AsyncMock(), 2026, DSO_ORES)
    cwape._listing = None
    with patch.object(cwape, "read_listing", AsyncMock(side_effect=quoted)):
        await cwape.ensure_network(AsyncMock(), 2026, DSO_RESA)
    warnings = [record.getMessage() for record in caplog.records]
    assert len(warnings) == 2
    assert warnings[0].startswith(f"CWaPE {cwape._SITE}/aaa")
    assert warnings[1].startswith("CWaPE document listing could not be read: ")
    assert max(len(message) for message in warnings) < 1200


async def test_a_listing_that_does_not_answer_never_raises() -> None:
    session: Any = _Session()
    session.pages[cwape._LISTING_URL] = b"not json"
    await cwape.ensure_network(session, 2026, DSO_ORES)
    assert cwape.cached_network(date(2026, 11, 1), DSO_ORES) is None
    session.asked.clear()
    await cwape.ensure_network(session, 2026, DSO_ORES)
    assert session.asked == [], "a listing that failed was asked again at once"


@pytest.mark.parametrize(
    "answer",
    [{"message": "Service unavailable"}, None, [], [{"field_document_type": "203"}]],
    ids=["an error", "null", "empty", "unreadable"],
)
async def test_a_listing_without_a_gas_grid_is_logged(
    caplog: pytest.LogCaptureFixture, answer: object
) -> None:
    """Read as the CWaPE publishing none, it left the network to what the
    household typed, in silence for six hours."""
    session: Any = _Session()
    session.pages[cwape._LISTING_URL] = json.dumps(answer).encode()
    caplog.set_level(logging.WARNING)
    for _ in range(2):
        await cwape.ensure_network(session, 2026, DSO_ORES)
    assert [record.getMessage() for record in caplog.records] == [
        "CWaPE document listing could not be read: it lists no gas grid"
    ]


@pytest.mark.parametrize(
    "changed",
    [
        {"field_grd": "225"},
        {"field_file": "/sites/default/files/Tarifs%202026.xlsx"},
        {"field_file": "/sites/default/files/ORES%20GAZ%202026.xls"},
        {"field_date_application": "2024 - 2024"},
    ],
    ids=["another operator", "renamed", "another format", "older"],
)
async def test_an_operator_listed_for_neither_year_is_logged_once_a_backoff(
    caplog: pytest.LogCaptureFixture, changed: dict[str, str]
) -> None:
    """A listing that names gas grids and none of the household's operator
    left the network to what was typed, in silence."""
    row = _listed("/sites/default/files/ORES%20GAZ%202026.xlsx", 6202) | changed
    session: Any = _Session()
    session.pages[cwape._LISTING_URL] = json.dumps([row]).encode()
    caplog.set_level(logging.INFO)
    for year in (2023, 2026, 2023, 2026):
        await cwape.ensure_network(session, year, DSO_ORES)
        cwape._listing = None
    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        (
            "WARNING",
            f"The CWaPE lists no gas grid for ores of {years}, no earlier one stands in",
        )
        for years in ("2023 or 2022", "2026 or 2025")
    ]
    # The year before's stands in while the year's is not out.
    caplog.clear()
    cwape._failed_at.clear()
    file = "/sites/default/files/ORES%20GAZ%202026.xlsx"
    session.pages[cwape._LISTING_URL] = json.dumps([_listed(file, 6202)]).encode()
    session.pages[cwape._SITE + file] = _ORES_2026
    await cwape.ensure_network(session, 2027, DSO_ORES)
    assert cwape.cached_network(date(2027, 1, 1), DSO_ORES) is not None
    assert caplog.records == []


async def test_an_address_holding_half_a_surrogate_pair_never_raises(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The listing's JSON can escape one: the message naming the address
    raised, and with it the whole refresh."""
    session: Any = _Session()
    session.pages[cwape._LISTING_URL] = json.dumps([_listed("/ORES \ud83d.xlsx", 6202)]).encode()
    await cwape.ensure_network(session, 2026, DSO_ORES)
    [message] = [record.getMessage() for record in caplog.records if record.name == cwape.__name__]
    assert message.startswith("CWaPE https://www.cwape.be/ORES%20?.xlsx could not be read: ")


def test_a_document_s_replaced_file_is_the_one_billed() -> None:
    """The CWaPE put another file under a document already listed: both are
    held, for the same days and under the same number."""
    network = SheetNetwork(
        t1_fixed=10.0,
        t1_proportional=0.01,
        t2_fixed=20.0,
        t2_proportional=0.008,
        metering_per_year=15.0,
    )
    first = cwape.GridNetwork(date(2027, 1, 1), date(2027, 12, 31), network, 6205)
    replaced = cwape.GridNetwork(date(2027, 1, 1), date(2027, 12, 31), network, 6205)
    assert cwape.valid_on([first, replaced], date(2027, 3, 1)) is replaced
    later = cwape.GridNetwork(date(2027, 1, 1), date(2027, 12, 31), network, 6300)
    assert cwape.valid_on([later, first, replaced], date(2027, 3, 1)) is later
