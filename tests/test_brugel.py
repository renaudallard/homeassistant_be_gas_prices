"""brugel.py: Sibelga's gas network off Brugel's yearly tariff sheet."""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.be_gas_prices import brugel
from custom_components.be_gas_prices.providers._pdf_render import extract_pdf_text
from custom_components.be_gas_prices.providers.base import (
    CardNotReadableError,
    ExtractorError,
    SheetNetwork,
)

_SHEET_2026 = (Path(__file__).parent / "fixtures" / "brugel" / "gaz_2026.pdf").read_bytes()
_SHEET_2027 = (Path(__file__).parent / "fixtures" / "brugel" / "gaz_2027.pdf").read_bytes()
_GRID = (Path(__file__).parent / "fixtures" / "brugel" / "grille_2025_2029.pdf").read_bytes()


def _text() -> str:
    return extract_pdf_text(_SHEET_2026)


def test_the_network_is_read_off_the_2026_sheet() -> None:
    """Each tier's fixed term and rate with the four rates per kWh below the
    table, and the yearly-reading meter's term, excluding VAT: with 6% VAT
    the 15,90 and 43,07 EUR a year, 1,99 and 1,45 c/kWh and 24,95 EUR every
    card of October 2026 prints for Sibelga."""
    terms = brugel.parse_network(_text())
    assert terms is not None
    charges = 0.0013227 + 0.0001662 + 0.0015719 + 0.0008964
    assert terms.t1_fixed == 15.0
    assert terms.t1_proportional == pytest.approx(0.0148166 + charges)
    assert terms.t2_fixed == 40.63
    assert terms.t2_proportional == pytest.approx(0.0096911 + charges)
    assert terms.metering_per_year == 23.54
    assert round(terms.t1_proportional * 106, 2) == 1.99
    assert round(terms.t2_proportional * 106, 2) == 1.45
    assert round(terms.metering_per_year * 1.06, 2) == 24.95


@pytest.mark.parametrize("row", ["X = EUR", "Y = EUR", "Comptage YMR", "Redevance de voirie"])
def test_a_sheet_missing_a_row_gives_no_network(row: str) -> None:
    """A term the sheet stops printing refuses it. The rates per kWh below
    the table are summed whatever their labels, which change from one year
    to the next, so one the sheet stops printing is billed as gone."""
    text = "\n".join(line for line in _text().splitlines() if row not in line)
    terms = brugel.parse_network(text)
    if row == "Redevance de voirie":
        assert terms is not None
        assert terms.t1_proportional < brugel.parse_network(_text()).t1_proportional  # type: ignore[union-attr]
    else:
        assert terms is None


_BALANCES = "3. Tarif pour les soldes régulatoires EUR / kWh"


def _with_balances(cells: str) -> SheetNetwork | None:
    """The 2026 sheet read with ``cells`` on its regulatory balances row,
    which it prints no figure on."""
    text = _text()
    assert f"{_BALANCES}\n" in text
    return brugel.parse_network(text.replace(_BALANCES, f"{_BALANCES} {cells}"))


@pytest.mark.parametrize("minus", ["-", "−", "–"], ids=["hyphen", "minus sign", "en dash"])
def test_a_refund_per_kwh_is_subtracted(minus: str) -> None:
    """A balance the operator gives back is printed with its minus sign,
    which the figure pattern read past: the refund was added."""
    whole = brugel.parse_network(_text())
    terms = _with_balances(" ".join(f"{minus}0,000{tier}000" for tier in range(1, 6)))
    assert whole is not None and terms is not None
    assert terms.t1_proportional == pytest.approx(whole.t1_proportional - 0.0001)
    assert terms.t2_proportional == pytest.approx(whole.t2_proportional - 0.0002)


def test_a_dash_alone_is_a_tier_the_row_does_not_charge() -> None:
    """As Brugel's 2026 electricity sheet prints it, "EUR / kWh HI - - -
    0,0572325 0,0572325": a cell in its place, and no sign of the figure
    after it."""
    whole = brugel.parse_network(_text())
    assert _with_balances("- - - 0,0572325 0,0572325") == whole
    assert _with_balances("- - - - -") == whole
    terms = _with_balances("- 0,0002000 0,0003000 0,0004000 0,0005000")
    assert whole is not None and terms is not None
    assert terms.t1_proportional == whole.t1_proportional
    assert terms.t2_proportional == pytest.approx(whole.t2_proportional + 0.0002)


@pytest.mark.parametrize(
    "cells",
    [
        pytest.param("0,0002000 0,0003000 0,0004000 0,0005000", id="a tier's cell missing"),
        pytest.param("0,0001 0,0002 0,0003 0,0004 0,0005 0,0006", id="a cell too many"),
        pytest.param(
            "- 0,0001 - 0,0002 - 0,0003 - 0,0004 - 0,0005",
            id="minus signs apart from their figures",
        ),
    ],
)
def test_a_row_per_kwh_without_every_tier_s_cell_refuses_the_sheet(cells: str) -> None:
    """Read by their place, its figures were billed to other tiers than
    their own: four cells put T2's rate on T1."""
    assert _with_balances(cells) is None


def test_a_rate_row_without_every_tier_s_cell_refuses_the_sheet() -> None:
    text = _text()
    assert "Y = EUR / kWh 0,0148166 0,0096911" in text
    assert brugel.parse_network(text.replace("kWh 0,0148166 0,0096911", "kWh 0,0096911")) is None


@pytest.mark.parametrize(
    ("printed", "cells"),
    [
        pytest.param("15,00 40,63 944,86", "15 40,63 944,86", id="a term in whole euros"),
        pytest.param("15,00 40,63 944,86", "40,63 944,86", id="a tier's cell missing"),
        pytest.param("15,00 40,63 944,86", "- 15,00 40,63 944,86", id="a cell too many"),
    ],
)
def test_a_fixed_term_row_without_every_tier_s_cell_refuses_the_sheet(
    printed: str, cells: str
) -> None:
    """Read by their place among the figures found, four cells gave T1 the
    40,63 EUR a year of T2 and T2 the 944,86 of T3."""
    text = _text()
    assert f"X = EUR / an  (°) {printed}" in text
    assert brugel.parse_network(text.replace(printed, cells)) is None


def test_a_long_run_of_thousands_groups_is_read_past_in_time() -> None:
    """A line of thousands groups that no comma ends, which the figure
    pattern once tried from every digit of: 80 kB of it held the event loop
    for 86 s. The sheet still reads as it does alone, and with such a run,
    signed, where a row per kWh prints its cells."""
    text = _text()
    run = "1." + "111." * 20000 + "x"
    started = time.monotonic()
    terms = brugel.parse_network(f"{run}\n{text}\nx EUR / kWh -{run}")
    assert time.monotonic() - started < 1.0
    assert terms == brugel.parse_network(text)


def test_a_figure_starts_where_a_number_does() -> None:
    """Never inside one, after a digit or a dot: the pattern read "345,6"
    off "12345,6" before. Every figure a sheet prints stands apart."""
    assert brugel._FIGURE_RE.findall("4.720,80 12345,6 x.5,25 0,0148166") == [
        "4.720,80",
        "0,0148166",
    ]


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
    """Brugel's sheets by year: a 2026 one, none for any other."""

    def __init__(self, body: bytes = _SHEET_2026) -> None:
        self.body = body
        self.asked: list[str] = []

    def get(self, url: str, *_a: object, **_k: object) -> _Response:
        self.asked.append(url)
        if "Gaz-2026" in url:
            return _Response(self.body)
        return _Response(b"", 404)


async def test_the_years_sheet_is_read_and_the_year_before_stands_in() -> None:
    """Read once and kept; a year Brugel does not serve yet reads the year
    before's to stand in, never a later one, and waits out the backoff."""
    session: Any = _Session()
    await brugel.ensure_network(session, 2026)
    held = brugel.cached_network(2026)
    assert held == brugel.parse_network(_text())
    assert session.asked == [
        "https://brugel.brussels/publication/document/notype/2025/fr/Tarif-distribution-Gaz-2026.pdf"
    ]
    session.asked.clear()
    await brugel.ensure_network(session, 2026)
    assert session.asked == [], "a held year was fetched again"
    await brugel.ensure_network(session, 2027)
    assert brugel.cached_network(2027) == held
    assert brugel.cached_network(2025) is None
    session.asked.clear()
    await brugel.ensure_network(session, 2027)
    assert session.asked == [], "the backoff did not hold"


_NOTYPE = "https://brugel.brussels/publication/document/notype/2026/fr/Tarif-distribution-"


class _NamedSession(_Session):
    """Brugel's 2027 sheet filed under the name in lower case, and the
    status the name in capitals answers."""

    def __init__(self, capitals: int) -> None:
        super().__init__(_SHEET_2027)
        self.capitals = capitals

    def get(self, url: str, *_a: object, **_k: object) -> _Response:
        self.asked.append(url)
        if url == f"{_NOTYPE}gaz-2027.pdf":
            return _Response(self.body)
        return _Response(b"", self.capitals)


@pytest.mark.parametrize("capitals", [404, 410])
async def test_2027_is_read_under_its_name_in_lower_case(capitals: int) -> None:
    """2026's sheet is "Tarif-distribution-Gaz-2026.pdf", 2027's
    "Tarif-distribution-gaz-2027.pdf": the name in capitals is asked first,
    then the other where nothing is filed under it."""
    session: Any = _NamedSession(capitals)
    terms = await brugel.read_network(session, 2027)
    assert session.asked == [f"{_NOTYPE}Gaz-2027.pdf", f"{_NOTYPE}gaz-2027.pdf"]
    assert terms == SheetNetwork(
        t1_fixed=18.0,
        t1_proportional=0.0172159,
        t2_fixed=41.43,
        t2_proportional=0.0127283,
        metering_per_year=23.89,
    )


@pytest.mark.parametrize("capitals", [403, 500, 503])
async def test_a_failure_that_may_pass_is_not_taken_for_the_wrong_name(capitals: int) -> None:
    """Brugel refusing or failing the name in capitals is no answer that
    nothing is filed there: it raises, and the tick asks again after the
    backoff."""
    session: Any = _NamedSession(capitals)
    with pytest.raises(ExtractorError, match=f"HTTP {capitals}"):
        await brugel.read_network(session, 2027)
    assert session.asked == [f"{_NOTYPE}Gaz-2027.pdf"]


async def test_the_sheet_is_read_off_the_event_loop() -> None:
    """Its text is the sheet's to make as long as it likes."""
    threads: list[threading.Thread] = []
    parse = brugel.parse_network

    def recorded(text: str) -> Any:
        threads.append(threading.current_thread())
        return parse(text)

    with patch.object(brugel, "parse_network", recorded):
        await brugel.ensure_network(_Session(), 2026)  # type: ignore[arg-type]
    assert threads
    assert threading.main_thread() not in threads
    assert brugel.cached_network(2026) == parse(_text())


async def test_a_sheet_that_is_not_a_pdf_never_raises() -> None:
    session: Any = _Session(b"<html>maintenance</html>")
    await brugel.ensure_network(session, 2026)
    assert brugel.cached_network(2026) is None
    assert 2026 in brugel._failed_at


async def test_2025_is_read_off_the_first_page_of_the_period_grid() -> None:
    """No sheet of its own: the grid's page headed "Année 2025", not its
    empty table after the remarks nor the later years. With 6% VAT the
    12,72 and 42,24 EUR a year and 24,59 EUR the 2025 cards print."""
    session: Any = _GridSession()
    terms = await brugel.read_network(session, 2025)
    assert session.asked == [
        "https://brugel.brussels/publication/document/notype/2024/fr/Grille-tarifaire-2025-2029-Gaz.pdf"
    ]
    assert terms is not None
    charges = 0.0007047 + 0.0001815 + 0.0015423 + 0.0008785
    assert terms.t1_fixed == 12.0
    assert terms.t1_proportional == pytest.approx(0.0150872 + charges)
    assert terms.t2_fixed == 39.85
    assert terms.t2_proportional == pytest.approx(0.0095180 + charges)
    assert terms.metering_per_year == 23.2
    assert round(terms.t1_fixed * 1.06, 2) == 12.72
    assert round(terms.t2_fixed * 1.06, 2) == 42.24
    assert round(terms.metering_per_year * 1.06, 2) == 24.59


def test_a_years_section_stops_at_its_remarks() -> None:
    """The empty table after the remarks and the later years are left out,
    and a year the text does not head has no section."""
    text = extract_pdf_text(_GRID)
    section = brugel.year_section(text, 2025)
    assert section is not None
    assert "Année 2026" not in section
    assert section.count("X = EUR / an") == 1
    assert brugel.parse_network(text) is None, "the whole grid read as one year"
    assert brugel.year_section(text, 2030) is None
    assert brugel.year_section(_text(), 2026) is not None


async def test_a_sheet_heading_another_year_gives_no_network() -> None:
    """The 2026 sheet served at 2027's address is not 2027's network."""
    session: Any = _Session()
    session.get = lambda url, *_a, **_k: _Response(_SHEET_2026)
    assert await brugel.read_network(session, 2027) is None


class _Misfiled(_Session):
    """2026's sheet, at its own address and at 2027's."""

    def get(self, url: str, *_a: object, **_k: object) -> _Response:
        self.asked.append(url)
        if url.endswith(("Gaz-2026.pdf", "gaz-2027.pdf")):
            return _Response(_SHEET_2026)
        return _Response(b"", 404)


async def test_a_served_sheet_giving_nothing_is_logged_once_a_backoff(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """2026's sheet served at 2027's address reads and gives no 2027
    network: named by its year, with the year that stands in, and nothing
    the server sent; not again in the backoff. The next year, not served
    yet, has no last one's to stand on, and says so once."""
    caplog.set_level(logging.INFO)
    session: Any = _Misfiled()
    for _ in range(2):
        await brugel.ensure_network(session, 2027)
    for _ in range(2):
        await brugel.ensure_network(session, 2028)
    assert [record.getMessage() for record in caplog.records] == [
        "Brugel serves a 2027 gas tariff sheet that gives no network, 2026's stands in",
        "Brugel serves no 2028 gas tariff sheet, 2026's stands in",
    ]
    assert brugel.cached_network(2027) == brugel.parse_network(_text())


async def test_a_sheet_not_fetched_is_logged_once_a_backoff(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Brugel down for 2027's sheet, 2026's bills, which was said to nobody."""

    class _Down(_Session):
        def get(self, url: str, *_a: object, **_k: object) -> _Response:
            self.asked.append(url)
            return _Response(_SHEET_2026) if url.endswith("Gaz-2026.pdf") else _Response(b"", 503)

    caplog.set_level(logging.INFO)
    session: Any = _Down()
    for _ in range(2):
        await brugel.ensure_network(session, 2027)
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    said = caplog.records[0].getMessage()
    assert said.startswith("Brugel 2027 gas tariff sheet not read: HTTP 503 fetching https://")
    assert brugel.cached_network(2027) == brugel.parse_network(_text())


@pytest.mark.parametrize("held", [None, 2027])
async def test_a_sheet_served_for_neither_year_is_logged_once_a_backoff(
    caplog: pytest.LogCaptureFixture, held: int | None
) -> None:
    """Nothing filed for the year nor the one before it, as after a move of
    the site: no year waiting for its sheet, and an older one read for a
    past bill stands in."""
    caplog.set_level(logging.INFO)
    session: Any = _Session()
    if held is not None:
        network = brugel.parse_network(_text())
        assert network is not None
        brugel._held[held] = network
    stands_in = "no earlier one stands in" if held is None else f"{held}'s stands in"
    for _ in range(2):
        await brugel.ensure_network(session, 2029)
    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        ("WARNING", f"Brugel serves no 2029 gas tariff sheet, {stands_in}")
    ]


@pytest.mark.parametrize(("year", "warned"), [(2024, []), (2027, ["WARNING"])])
async def test_only_the_sheet_known_to_be_images_is_left_unsaid(
    caplog: pytest.LogCaptureFixture, year: int, warned: list[str]
) -> None:
    """2024's is page images, which every reading of that year would tell."""

    class _Images(_Session):
        def get(self, url: str, *_a: object, **_k: object) -> _Response:
            self.asked.append(url)
            return _Response(_SHEET_2026) if f"az-{year}" in url else _Response(b"", 404)

    caplog.set_level(logging.INFO)
    images = CardNotReadableError("card has no text layer")
    session: Any = _Images()
    with patch.object(brugel, "render_in_thread", AsyncMock(side_effect=images)):
        await brugel.ensure_network(session, year)
    assert brugel.cached_network(year) is None
    assert [record.levelname for record in caplog.records] == warned


class _GridSession(_Session):
    """Brugel's 2025-2029 grid, nothing else."""

    def get(self, url: str, *_a: object, **_k: object) -> _Response:
        self.asked.append(url)
        if "Grille-tarifaire-2025-2029-Gaz" in url:
            return _Response(_GRID)
        return _Response(b"", 404)
