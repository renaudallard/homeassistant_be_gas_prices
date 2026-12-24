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

"""excise_law.py: the residential gas excise read from article 419."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from homeassistant.util import dt as dt_util

from custom_components.be_gas_prices import excise_law
from custom_components.be_gas_prices.excise_law import ensure_excise_law
from custom_components.be_gas_prices.providers.base import ExtractorError

_PAGE = (
    (Path(__file__).parent / "fixtures" / "justel" / "loi_programme_2004_fr.html")
    .read_bytes()
    .decode("iso-8859-1")
)


@pytest.fixture(autouse=True)
def _nothing_held() -> None:
    """conftest holds the published article; these tests read it."""
    excise_law._HELD.clear()
    excise_law._PROTECTED_HELD.clear()
    excise_law._CONTRIBUTION_HELD.clear()
    excise_law._fetched_at = None
    excise_law._failed_at = None


def test_the_two_slices_are_read_with_their_steps() -> None:
    """The rate in force dated by the amendment that wrote it, 1 August
    2026, and the steps the same law voted."""
    assert excise_law.parse(_PAGE) == (
        (date(2026, 8, 1), 0.01031, 0.01116),
        (date(2027, 1, 1), 0.01139, pytest.approx(0.01224)),
        (date(2028, 1, 1), 0.01247, 0.01332),
        (date(2029, 1, 1), 0.0136, 0.01445),
    )


def test_the_protected_customer_s_rate_is_read_with_its_steps() -> None:
    """3,09 EUR/MWh from 1 August 2026, the same law's wording, and its own
    steps after it."""
    assert excise_law.parse_protected(_PAGE) == (
        (date(2026, 8, 1), 0.00309),
        (date(2027, 1, 1), 0.00342),
        (date(2028, 1, 1), pytest.approx(0.00374)),
        (date(2029, 1, 1), 0.00408),
    )
    excise_law.hold_protected(excise_law.parse_protected(_PAGE))
    assert excise_law.protected_excise_for(date(2026, 7, 1)) is None
    assert excise_law.protected_excise_for(date(2026, 12, 31)) == 0.00309
    assert excise_law.protected_excise_for(date(2027, 1, 1)) == 0.00342


def test_the_energy_contribution_is_read_beside_the_excise() -> None:
    """Each slice prints "cotisation sur l'énergie" beside its excise: zero
    in the wording of 1 August 2026 and in every step after it, and nothing
    before that wording, whose months FPS Finance's tariff gives."""
    assert excise_law.parse_contribution(_PAGE) == (
        (date(2026, 8, 1), 0.0),
        (date(2027, 1, 1), 0.0),
        (date(2028, 1, 1), 0.0),
        (date(2029, 1, 1), 0.0),
    )
    # A step the law raised is read in its own month, off both slices.
    raised = _PAGE
    for rate in ("11,39", "12,24"):
        raised = _raise_contribution(raised, rate)
    excise_law.hold_contribution(excise_law.parse_contribution(raised))
    assert excise_law.contribution_for(date(2026, 7, 1)) is None
    assert excise_law.contribution_for(date(2026, 12, 1)) == 0.0
    assert excise_law.contribution_for(date(2027, 3, 1)) == 0.0005
    # One slice alone raised: a bill levies one contribution, so the law is
    # not read for it.
    with pytest.raises(excise_law.ExciseLawError, match="different energy contributions"):
        excise_law.parse_contribution(_raise_contribution(_PAGE, "11,39"))


def _raise_contribution(page: str, special: str) -> str:
    """``page`` with the contribution beside the gas step whose special
    excise is ``special`` raised to 0,5 EUR/MWh, in the HTML Justel serves."""
    old = (
        f"spécial: {special} euros par MWh (pouvoir calorifique supérieur);<BR>&nbsp;&nbsp;  "
        "- cotisation sur l'énergie: 0 euro"
    )
    assert page.count(old) == 1, special
    return page.replace(old, old.replace("énergie: 0 euro", "énergie: 0,5 euro"))


async def test_a_contribution_that_cannot_be_read_leaves_the_excise_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = _PAGE.replace("cotisation sur l'énergie: 0 euro par MWh", "cotisation: 0 euro par MWh")

    async def fetch_text(_session: Any, _url: str, **_kwargs: Any) -> str:
        return page

    monkeypatch.setattr(excise_law, "fetch_text", fetch_text)
    await ensure_excise_law(None)  # type: ignore[arg-type]
    assert excise_law.excise_for(date(2026, 8, 1)) == (0.01031, 0.01116)
    assert excise_law.contribution_for(date(2026, 8, 1)) is None
    assert excise_law._failed_at is None


async def test_a_protected_rate_that_cannot_be_read_leaves_the_household_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = _PAGE.replace("client protégé résidentiel", "client résidentiel visé")

    async def fetch_text(_session: Any, _url: str, **_kwargs: Any) -> str:
        return page

    monkeypatch.setattr(excise_law, "fetch_text", fetch_text)
    await ensure_excise_law(None)  # type: ignore[arg-type]
    assert excise_law.excise_for(date(2026, 8, 1)) == (0.01031, 0.01116)
    assert excise_law.protected_excise_for(date(2026, 8, 1)) is None
    assert excise_law._failed_at is None


@pytest.mark.parametrize(
    ("label", "old", "new"),
    [
        ("the band moved", "tranche de 0 à 12 MWh", "tranche de 0 à 15 MWh"),
        ("a unit slipped", "spécial: 10,31 euros", "spécial: 103,1 euros"),
        ("no gas paragraph", "gaz naturel relevant", "gaz relevant"),
    ],
)
def test_an_article_that_is_not_as_expected_is_refused(label: str, old: str, new: str) -> None:
    assert _PAGE.count(old) == 1, label
    with pytest.raises(excise_law.ExciseLawError):
        excise_law.parse(_PAGE.replace(old, new))


_GAS_PARAGRAPH = "NAME='Art.419' gaz naturel relevant des codes NC 2711 11 00 et 2711 21 00 "
# Pages that took a pattern the article was once read with to the end of the
# page from every place it could start, each holding the event loop for
# seconds to a minute: the article's anchor with no article after it,
# amendment brackets that no title end follows, an opening bracket that
# repeats its entry into force, tags that never close, and the protected
# customer's label that no colon follows.
_CRAFTED = {
    "anchors": "NAME='Art.419'" * 8000,
    "closing brackets": "NAME='Art.419'" + "]<sup>" * 4000 + "NAME='Art.420'",
    "opening brackets": "NAME='Art.419'"
    + "[<sup>En vigueur : 01-08-2026 " * 200
    + "NAME='Art.420'",
    "tags": "NAME='Art.419'" + "<" * 64000 + "NAME='Art.420'",
    "protected labels": _GAS_PARAGRAPH
    + "consommation non professionnelle : "
    + "a) client protégé résidentiel " * 10000
    + "b) autres : houille, coke et lignite NAME='Art.420'",
}


@pytest.mark.parametrize("shape", sorted(_CRAFTED))
def test_a_crafted_page_is_refused_in_time_linear_in_it(shape: str) -> None:
    page = _CRAFTED[shape]
    started = time.monotonic()
    for parse in (excise_law.parse, excise_law.parse_protected, excise_law.parse_contribution):
        with pytest.raises(excise_law.ExciseLawError):
            parse(page)
    assert time.monotonic() - started < 1.0, shape


async def test_the_law_is_read_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each reader takes time linear in the page, which is still seconds for
    a page of a few MiB on a Raspberry Pi."""
    threads: list[threading.Thread] = []

    def recorded(read: Callable[[str], Any]) -> Callable[[str], Any]:
        def call(page: str) -> Any:
            threads.append(threading.current_thread())
            return read(page)

        return call

    async def fetch_text(_session: Any, _url: str, **_kwargs: Any) -> str:
        return _PAGE

    for name in ("parse", "parse_protected", "parse_contribution"):
        monkeypatch.setattr(excise_law, name, recorded(getattr(excise_law, name)))
    monkeypatch.setattr(excise_law, "fetch_text", fetch_text)
    await ensure_excise_law(None)  # type: ignore[arg-type]
    assert len(threads) == 3
    assert threading.main_thread() not in threads
    assert excise_law.excise_for(date(2026, 8, 1)) == (0.01031, 0.01116)
    assert excise_law.protected_excise_for(date(2026, 8, 1)) == 0.00309
    assert excise_law.contribution_for(date(2026, 8, 1)) == 0.0


def test_a_month_takes_the_step_in_force_on_its_first_day() -> None:
    excise_law.hold(excise_law.parse(_PAGE))
    assert excise_law.excise_for(date(2026, 7, 31)) is None
    assert excise_law.excise_for(date(2026, 8, 15)) == (0.01031, 0.01116)
    assert excise_law.excise_for(date(2027, 1, 1)) == (0.01139, pytest.approx(0.01224))
    assert excise_law.excise_for(date(2031, 6, 1)) == (0.0136, 0.01445)


def test_a_later_wording_keeps_the_steps_before_it() -> None:
    """An amendment rewriting the article drops what it replaced from the
    text: the steps read before stay billed up to its first day."""
    excise_law.hold(excise_law.parse(_PAGE))
    excise_law.hold(((date(2027, 4, 1), 0.012, 0.013),))
    assert excise_law.excise_for(date(2027, 2, 1)) == (0.01139, pytest.approx(0.01224))
    assert excise_law.excise_for(date(2027, 4, 1)) == (0.012, 0.013)
    assert excise_law.excise_for(date(2028, 6, 1)) == (0.012, 0.013)


def test_the_store_round_trips_and_never_replaces_a_read() -> None:
    excise_law.hold(excise_law.parse(_PAGE))
    stored = excise_law.held_table()
    excise_law._HELD.clear()
    excise_law.restore(stored)
    assert excise_law.held_table() == stored
    excise_law.restore([["2026-08-01", 0.5, 0.5]])
    assert excise_law.held_table() == stored
    excise_law._HELD.clear()
    for broken in (None, [["2026-08-01", 0.5, 0.5]], [["not a day", 0.01, 0.01]], [[1]]):
        excise_law.restore(broken)
        assert excise_law._HELD == [], broken
    excise_law.hold_protected(excise_law.parse_protected(_PAGE))
    protected = excise_law.protected_held_table()
    excise_law._PROTECTED_HELD.clear()
    excise_law.restore_protected(protected)
    assert excise_law.protected_held_table() == protected
    excise_law.restore_protected([["2026-08-01", 0.5]])
    assert excise_law.protected_held_table() == protected
    excise_law.hold_contribution(excise_law.parse_contribution(_PAGE))
    contribution = excise_law.contribution_held_table()
    assert contribution
    excise_law._CONTRIBUTION_HELD.clear()
    excise_law.restore_contribution(contribution)
    assert excise_law.contribution_held_table() == contribution
    excise_law.restore_contribution([["2026-08-01", 0.5]])
    assert excise_law.contribution_held_table() == contribution


async def test_the_law_is_read_once_a_day(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    async def fetch_text(_session: Any, url: str, **_kwargs: Any) -> str:
        asked.append(url)
        return _PAGE

    monkeypatch.setattr(excise_law, "fetch_text", fetch_text)
    await ensure_excise_law(None)  # type: ignore[arg-type]
    await ensure_excise_law(None)  # type: ignore[arg-type]
    assert len(asked) == 1
    assert excise_law.excise_for(date(2027, 1, 1)) == (0.01139, pytest.approx(0.01224))
    excise_law._fetched_at = dt_util.utcnow() - timedelta(days=2)
    await ensure_excise_law(None)  # type: ignore[arg-type]
    assert len(asked) == 2


@pytest.mark.parametrize(
    "failure",
    [
        ExtractorError("network error fetching https://www.ejustice.just.fgov.be: timeout"),
        '<html><a href="/">Moniteur belge</a></html>',
        _PAGE.replace("1er janvier 2027", "31 février 2027"),
    ],
)
async def test_a_failure_never_raises_and_waits_before_asking_again(
    monkeypatch: pytest.MonkeyPatch, failure: Exception | str
) -> None:
    """The caller is the coordinator tick: nothing may escape it, and a
    failure is not asked again every hour."""
    asked: list[str] = []

    async def fetch_text(_session: Any, url: str, **_kwargs: Any) -> str:
        asked.append(url)
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr(excise_law, "fetch_text", fetch_text)
    await ensure_excise_law(None)  # type: ignore[arg-type]
    await ensure_excise_law(None)  # type: ignore[arg-type]
    assert len(asked) == 1
    assert excise_law._HELD == []


@pytest.mark.parametrize("reader", ["parse", "parse_protected", "parse_contribution"])
async def test_an_article_that_does_not_read_is_logged_cut(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, reader: str
) -> None:
    """A reader's error quotes the figure it could not convert, as long as
    the page makes it: the warning shows 500 characters of it."""

    async def fetch_text(_session: Any, _url: str, **_kwargs: Any) -> str:
        return _PAGE

    def refuse(_page: str) -> Any:
        raise excise_law.ExciseLawError("unreadable article: " + "9" * 200_000)

    monkeypatch.setattr(excise_law, "fetch_text", fetch_text)
    monkeypatch.setattr(excise_law, reader, refuse)
    caplog.set_level(logging.WARNING)
    await ensure_excise_law(None)  # type: ignore[arg-type]
    warnings = [
        record.getMessage() for record in caplog.records if "9" * 100 in record.getMessage()
    ]
    assert len(warnings) == 1
    assert len(warnings[0]) < 700


async def test_a_failure_with_nothing_held_names_the_months_left_on_the_card(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """const.py's quarters bill up to July 2026 whatever Justel answers, so
    only the months from August 2026 a tariff read does not list fall to
    the card's own excise."""

    async def fetch_text(_session: Any, url: str, **_kwargs: Any) -> str:
        raise ExtractorError(f"network error fetching {url}: timeout")

    monkeypatch.setattr(excise_law, "fetch_text", fetch_text)
    await ensure_excise_law(None)  # type: ignore[arg-type]
    assert "a month from 2026-08 on" in caplog.text
