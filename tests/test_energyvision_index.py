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

"""providers/_energyvision_index.py: EnergyVision's document index, and the
later versions of a card the integration reads off it."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import ExitStack
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest
from freezegun import freeze_time
from yarl import URL

from custom_components.be_gas_prices.const import REGION_FLANDERS, REGION_WALLONIA
from custom_components.be_gas_prices.providers import _energyvision_index as evi
from custom_components.be_gas_prices.providers import energyvision
from custom_components.be_gas_prices.providers._pdf import is_transient_fetch_error
from custom_components.be_gas_prices.providers._rates import FixedRates
from custom_components.be_gas_prices.providers.base import ExtractorError
from tests import fixture_text

_FILES = "/sites/default/files/"
_SITE_FILES = f"https://www.energyvision.be{_FILES}"
_GS1JVG = "energyvision_gas_1_jaar_vast"
_NOVEMBER = date(2026, 11, 1)


def test_the_index_keeps_the_newest_document_and_one_with_a_day_first() -> None:
    """November 2026's second Flemish one-year fixed card, as the script's
    snapshot holds it: "-2_0" (8470) and "-2_1011_1" (8473), the one with a
    day kept. A day of another month is no version of the card's."""
    index = evi.build_index(
        {
            8473: f"{_FILES}2026-11/EV-1126-GS1JVG-nl-2_1011_1.pdf",
            8470: f"{_FILES}2026-11/EV-1126-GS1JVG-nl-2_0.pdf",
            8471: f"{_FILES}2026-11/EV-1126-GS1JVG-WAL-fr-2.pdf",
            8475: f"{_FILES}2026-11/EV-1126-GS1JVG-WAL-fr-2_0.pdf",
            8476: f"{_FILES}2026-11/EV-1126-GSG-nl-2_0312.pdf",
            8477: f"{_FILES}2026-11/022_MOB20270101_Conditions.pdf",
        }
    )
    assert index[evi.Key("2026-11", "GS1JVG", "nl", 2)] == evi.Indexed(
        f"{_FILES}2026-11/EV-1126-GS1JVG-nl-2_1011_1.pdf", 10, 8473
    )
    assert index[evi.Key("2026-11", "GS1JVG-WAL", "fr", 2)].doc == 8475
    assert evi.Key("2026-11", "GSG", "nl", 2) not in index
    assert len(index) == 2


def test_a_card_is_indexed_under_its_code_and_region_and_its_language() -> None:
    assert evi.indexed_as("GS1JVG", "nl") == ("GS1JVG", "nl")
    assert evi.indexed_as("GSG", "WAL-fr") == ("GSG-WAL", "fr")


_SCRIPT = (
    'filesPath:"/sites/default/files/",documentPath:"/nl-be/document/",documentGap:12,'
    'docSnapshot:{max:8490,files:{8470:"2026-11/EV-1126-GS1JVG-nl-2_0.pdf",'
    '8473:"2026-11/EV-1126-GS1JVG-nl-2_1011_1.pdf",8480:"2026-11/conditions.pdf"}},'
    'products:[{code:"GSG",lang:"nl",name:"Goedkope stroom - Gas"},'
    '{code:"GS1JVG",lang:"nl",name:"Goedkope stroom 1 jaar vast - Gas"},'
    '{code:"GS1JVG-WAL",lang:"fr",name:"Électricité bon marché fixe 1 an - Gaz"}]'
)
_LISTING = '<script src="/sites/default/files/ftp/tariefkaarten-new.min.js?v=2.29"></script>'


# The real one, taken before the conftest's patch is in place.
_INDEX_FILES = evi.index_files
# The site down: the first batch after the snapshot failing, and the
# snapshot's last document, asked to tell a run of failing documents from it.
_BATCH_DOWN = set(range(8490, 8499))


@pytest.fixture
def held() -> Iterator[None]:
    """The real index_files over a fresh index."""
    evi.forget()
    with patch.object(evi, "index_files", _INDEX_FILES):
        yield
    evi.forget()


def _seconds_pass(seconds: float) -> None:
    """Move the index's reads back by ``seconds`` on the loop's clock."""
    held = evi._HELD
    for name in ("script_at", "walked_at", "failed_at"):
        if (at := getattr(held, name)) is not None:
            setattr(held, name, at - seconds)


def _site(
    after: Mapping[int, str], asked: list[int], down: set[int] | None = None
) -> Callable[[object, str], Awaitable[str | None]]:
    async def document(_session: object, url: str) -> str | None:
        n = int(url.rsplit("/", 1)[1])
        asked.append(n)
        if down and n in down:
            raise ExtractorError(f"network error fetching {url}: reset")
        return after.get(n)

    return document


def _pages() -> AsyncMock:
    return AsyncMock(
        side_effect=lambda _s, url, **_k: _LISTING if url.endswith("/tariefkaart") else _SCRIPT
    )


async def _files(
    pages: AsyncMock, document: Callable[[object, str], Awaitable[str | None]]
) -> dict[int, str]:
    with patch.object(evi, "fetch_text", pages), patch.object(evi, "_document", document):
        return await evi.index_files(AsyncMock())


async def test_the_index_is_the_snapshot_and_the_documents_after_it(held: None) -> None:
    """Documents past the snapshot are asked eight at a time until twelve in
    a row answer nothing; a file that is no card is left out."""
    after = {
        8491: f"{_FILES}2026-11/EV-1126-GGS1JVG-PRO-nl-2_1011_1.pdf",
        8495: f"{_FILES}2026-11/conditions.pdf",
        8502: f"{_FILES}2026-12/EV-1226-GS1JVG-nl.pdf",
    }
    asked: list[int] = []
    pages = _pages()
    files = await _files(pages, _site(after, asked))
    assert pages.call_args_list[1].args[1] == (
        "https://www.energyvision.be/sites/default/files/ftp/tariefkaarten-new.min.js?v=2.29"
    )
    assert files == {
        8470: f"{_FILES}2026-11/EV-1126-GS1JVG-nl-2_0.pdf",
        8473: f"{_FILES}2026-11/EV-1126-GS1JVG-nl-2_1011_1.pdf",
        8491: after[8491],
        8502: after[8502],
    }
    # 8503 to 8514 miss: twelve in a row end the walk, at a whole batch.
    assert max(asked) == 8514


async def test_the_index_is_held_an_hour_then_walked_on_from_its_last_document(
    held: None,
) -> None:
    after = {8491: f"{_FILES}2026-12/EV-1226-GSG-nl.pdf"}
    asked: list[int] = []
    pages = _pages()
    await _files(pages, _site(after, asked))
    assert min(asked) == 8491
    _seconds_pass(3500)
    asked.clear()
    await _files(pages, _site(after, asked))
    assert asked == []
    _seconds_pass(100)
    after = {**after, 8500: f"{_FILES}2026-12/EV-1226-GSG-nl-2_0412.pdf"}
    files = await _files(pages, _site(after, asked))
    # On from the last document found, the script read once a day.
    assert min(asked) == 8492
    assert 8500 in files
    assert pages.await_count == 2


async def test_a_walk_that_fails_leaves_what_was_held_for_an_hour(held: None) -> None:
    asked: list[int] = []
    pages = _pages()
    before = await _files(pages, _site({}, asked))
    _seconds_pass(3600)
    asked.clear()
    assert await _files(pages, _site({}, asked, down=_BATCH_DOWN)) == before
    assert asked
    _seconds_pass(1800)
    asked.clear()
    assert await _files(pages, _site({}, asked)) == before
    assert asked == []


async def test_an_index_never_read_raises_its_failure_as_it_was(held: None) -> None:
    """Asked again within the hour, it raises without asking the site, with
    the message that says the failure may pass."""
    down = AsyncMock(side_effect=ExtractorError("network error fetching x: reset"))
    for _ in range(2):
        with pytest.raises(ExtractorError) as raised:
            await _files(down, _site({}, []))
        assert is_transient_fetch_error(str(raised.value))
    assert down.await_count == 1


async def test_the_walk_stops_three_thousand_documents_past_the_snapshot(held: None) -> None:
    """All walks together, as the script bounds its own."""
    asked: list[int] = []
    every = {n: f"{_FILES}2026-12/x{n}.pdf" for n in range(8491, 20000)}
    await _files(_pages(), _site(every, asked))
    assert max(asked) == 8490 + 3000
    _seconds_pass(3600)
    asked.clear()
    await _files(_pages(), _site(every, asked))
    assert asked == []


async def test_a_first_walk_that_fails_is_no_index(held: None) -> None:
    """The script read and the walk after it failing: the snapshot alone
    would hide what came after it, so the index is not read, and asked
    again only after an hour."""
    asked: list[int] = []
    for _ in range(2):
        with pytest.raises(ExtractorError) as raised:
            await _files(_pages(), _site({}, asked, down=_BATCH_DOWN))
        assert is_transient_fetch_error(str(raised.value))
    assert len(asked) == 9
    # Today's card is asked by name; a day gone by is asked again later
    # rather than kept on a card a dated name hid.
    assert (
        await evi.later_in_force(
            AsyncMock(), "GSG", "nl", _NOVEMBER, date(2026, 11, 20), uploaded_by=False
        )
        is None
    )
    with pytest.raises(ExtractorError, match="reset"):
        await evi.later_in_force(
            AsyncMock(), "GSG", "nl", _NOVEMBER, date(2026, 11, 20), uploaded_by=True
        )


async def test_a_new_script_walks_again_from_its_snapshot(held: None) -> None:
    """Once a day, as a document's file can change: the snapshot over what
    was walked before it, and the documents after it asked again."""
    asked: list[int] = []
    pages = _pages()
    first = await _files(pages, _site({8491: f"{_FILES}2026-11/EV-1126-GSG-nl-2.pdf"}, asked))
    assert first[8491].endswith("-2.pdf")
    _seconds_pass(86400)
    asked.clear()
    moved = {8491: f"{_FILES}2026-11/EV-1126-GSG-nl-2_0.pdf"}
    again = await _files(pages, _site(moved, asked))
    assert min(asked) == 8491 and again[8491] == moved[8491]
    assert pages.await_count == 4
    rebuilt = AsyncMock(
        side_effect=lambda _s, url, **_k: (
            _LISTING
            if url.endswith("/tariefkaart")
            else _SCRIPT.replace("max:8490", "max:8495").replace(
                '8480:"2026-11/conditions.pdf"', '8491:"2026-11/EV-1126-GSG-nl-2_1.pdf"'
            )
        )
    )
    _seconds_pass(86400)
    asked.clear()
    files = await _files(rebuilt, _site(moved, asked))
    assert files[8491] == f"{_FILES}2026-11/EV-1126-GSG-nl-2_1.pdf"
    assert min(asked) == 8496


async def test_a_document_failing_among_answering_ones_is_passed_over(held: None) -> None:
    """As the script passes it over, and asked again at each walk after,
    so one that keeps failing does not stop the index."""
    asked: list[int] = []
    after = {8492: f"{_FILES}2026-12/EV-1226-GSG-nl-2_0412.pdf"}
    files = await _files(_pages(), _site(after, asked, down={8491}))
    assert 8492 in files and 8491 not in files
    assert set(evi._HELD.skipped) == {8491}
    _seconds_pass(3600)
    asked.clear()
    found = {**after, 8491: f"{_FILES}2026-12/EV-1226-GSG-nl-3_1012.pdf"}
    files = await _files(_pages(), _site(found, asked))
    assert asked[0] == 8491 and files[8491] == found[8491]
    assert evi._HELD.skipped == frozenset()


async def test_a_document_that_keeps_failing_does_not_stop_the_index(held: None) -> None:
    asked: list[int] = []
    after = {8492: f"{_FILES}2026-12/EV-1226-GSG-nl-2_0412.pdf"}
    files = await _files(_pages(), _site(after, asked, down={8491}))
    for _ in range(2):
        _seconds_pass(3600)
        asked.clear()
        assert await _files(_pages(), _site(after, asked, down={8491})) == files
        assert asked[0] == 8491 and set(evi._HELD.skipped) == {8491}
        assert evi._HELD.failed_at is None


async def _past_and_today() -> tuple[object, object]:
    """later_in_force for a day gone by and for today, each its answer or
    the error it raised."""
    found: list[object] = []
    for uploaded_by in (True, False):
        try:
            found.append(
                await evi.later_in_force(
                    AsyncMock(),
                    "GSG",
                    "nl",
                    date(2026, 12, 1),
                    date(2026, 12, 10),
                    uploaded_by=uploaded_by,
                )
            )
        except ExtractorError as err:
            found.append(err)
    return found[0], found[1]


async def test_a_document_failing_once_is_read_at_the_walk_s_end(held: None) -> None:
    """Asked once more at the end of the walk: one answering then is read,
    and a day gone by reads its version."""
    after = {8491: f"{_FILES}2026-12/EV-1226-GSG-nl-2_0412.pdf"}
    asks: dict[int, int] = {}

    async def document(_session: object, url: str) -> str | None:
        n = int(url.rsplit("/", 1)[1])
        asks[n] = asks.get(n, 0) + 1
        if n == 8491 and asks[n] == 1:
            raise ExtractorError(f"network error fetching {url}: reset")
        return after.get(n)

    files = await _files(_pages(), document)
    assert files[8491] == after[8491] and asks[8491] == 2
    assert evi._HELD.skipped == frozenset()


async def test_a_document_failing_twice_holds_no_day_gone_by(held: None) -> None:
    """The script counts it as missing: a closed month or a signing day is
    read without it, and it is asked again at the next walk."""
    after = {8492: f"{_FILES}2026-12/EV-1226-GSG-nl-2_0412.pdf"}
    asked: list[int] = []
    await _files(_pages(), _site(after, asked, down={8491}))
    assert asked.count(8491) == 2 and set(evi._HELD.skipped) == {8491}
    with patch.object(evi, "head_or_raise", AsyncMock(return_value=None)):
        past, today = await _past_and_today()
    second = f"{_SITE_FILES}2026-12/EV-1226-GSG-nl-2_0412.pdf"
    assert past == [second] and today == [second]


async def test_a_script_that_fails_again_leaves_the_walk_going_on(held: None) -> None:
    """The snapshot stands and the documents after it are walked on, so a
    new version is seen while the listing page fails."""
    asked: list[int] = []
    await _files(_pages(), _site({}, asked))
    _seconds_pass(86400)
    down = AsyncMock(side_effect=ExtractorError("network error fetching x: reset"))
    new = {8495: f"{_FILES}2026-12/EV-1226-GSG-nl-2_0412.pdf"}
    asked.clear()
    files = await _files(down, _site(new, asked))
    assert files[8495] == new[8495] and min(asked) == 8491
    assert evi._HELD.failed_at is not None


async def test_an_index_a_day_without_a_walk_is_not_served(held: None) -> None:
    """Today's card goes back to names, a day gone by raises the failure as
    it was, which may pass."""
    await _files(_pages(), _site({}, []))
    down = AsyncMock(side_effect=ExtractorError("network error fetching x: reset"))
    for _ in range(24):
        _seconds_pass(3600)
        with contextlib.suppress(ExtractorError):
            await _files(down, _site({}, [], down=_BATCH_DOWN))
    with pytest.raises(ExtractorError, match="reset"):
        await _files(down, _site({}, [], down=_BATCH_DOWN))
    past, today = await _past_and_today()
    assert isinstance(past, ExtractorError) and today is None


async def test_a_batch_failing_whole_raises_the_failure_that_may_pass(held: None) -> None:
    async def document(_session: object, url: str) -> str | None:
        if url.endswith("/8491"):
            raise ExtractorError(f"refusing {url}: not a public address")
        raise ExtractorError(f"network error fetching {url}: reset")

    with pytest.raises(ExtractorError, match="network error") as raised:
        await _files(_pages(), document)
    assert is_transient_fetch_error(str(raised.value))


async def test_a_run_of_failing_documents_is_passed_over_while_the_site_answers(
    held: None,
) -> None:
    """A batch failing whole while the snapshot's last document answers is
    a run of documents that fail, passed over one by one as the script
    passes them over; with that one failing too the site is down."""
    after = {8500: f"{_FILES}2026-12/EV-1226-GSG-nl-2_0412.pdf"}
    files = await _files(_pages(), _site(after, [], down=set(range(8491, 8499))))
    assert 8500 in files and set(evi._HELD.skipped) == set(range(8491, 8499))
    evi.forget()
    with pytest.raises(ExtractorError, match="reset"):
        await _files(_pages(), _site(after, [], down=_BATCH_DOWN))


async def test_a_new_script_s_walk_that_fails_leaves_the_hourly_walk_going_on(
    held: None,
) -> None:
    """The script read again, its walk from the snapshot failing: the held
    script is walked on from the last document found."""
    await _files(_pages(), _site({8491: f"{_FILES}2026-11/EV-1126-GSG-nl-2.pdf"}, []))
    _seconds_pass(86400)
    asked: list[int] = []
    new = {8500: f"{_FILES}2026-12/EV-1226-GSG-nl-2_0412.pdf"}

    async def document(session: object, url: str) -> str | None:
        n = int(url.rsplit("/", 1)[1])
        asked.append(n)
        # The walk from the snapshot: its first batch and the snapshot's
        # last fail on their first ask, the site down for that walk alone.
        if 8490 <= n <= 8498 and asked.count(n) == 1:
            raise ExtractorError(f"network error fetching {url}: reset")
        return new.get(n)

    files = await _files(_pages(), document)
    assert files[8500] == new[8500]
    assert evi._HELD.failed_at is not None
    # The hourly walk from the last document found ran clean.
    assert evi._HELD.skipped == frozenset() and evi._HELD.walked_to == 8500


async def test_a_day_gone_by_needs_a_walk_after_it_ended(held: None) -> None:
    """A version put up late on the day: the index walked before the day
    ended is walked again before the day is read, and a day it cannot be
    walked for raises as a failure that may pass."""
    from datetime import UTC, datetime, timedelta

    await _files(_pages(), _site({}, []))
    evi._HELD.walked_on = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    late = {8491: f"{_FILES}2026-12/EV-1226-GSG-nl-2.pdf"}
    asked: list[int] = []
    with (
        patch.object(evi, "_document", _site(late, asked)),
        patch.object(evi, "head_or_raise", AsyncMock(return_value=None)),
    ):
        found = await evi.later_in_force(
            AsyncMock(), "GSG", "nl", date(2026, 12, 1), date(2026, 12, 10), uploaded_by=True
        )
    assert found == [f"{_SITE_FILES}2026-12/EV-1226-GSG-nl-2.pdf"] and asked
    assert evi._HELD.walked_on is not None and evi._HELD.walked_on > datetime.now(UTC) - timedelta(
        minutes=1
    )
    evi._HELD.walked_on = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
    with (
        patch.object(evi, "_document", _site({}, [], down=set(range(8000, 9000)))),
        patch.object(evi, "head_or_raise", AsyncMock(return_value=None)),
        pytest.raises(ExtractorError, match="not walked since 2026-12-10 23:00") as raised,
    ):
        await evi.later_in_force(
            AsyncMock(), "GSG", "nl", date(2026, 12, 1), date(2026, 12, 10), uploaded_by=True
        )
    assert is_transient_fetch_error(str(raised.value))


async def test_a_walk_is_dated_from_when_it_began(held: None) -> None:
    """A version put up while the walk runs is no part of it: the day that
    ended during the walk is walked again before it is read."""
    from datetime import UTC, datetime, timedelta

    with freeze_time("2026-12-10 22:59:58") as frozen:

        async def document(_session: object, url: str) -> str | None:
            frozen.tick(timedelta(seconds=1))
            return None

        await _files(_pages(), document)
    assert evi._HELD.walked_on == datetime(2026, 12, 10, 22, 59, 58, tzinfo=UTC)


async def test_a_day_not_ended_does_not_wait_on_a_walk(held: None) -> None:
    """The month's last day still to come, as for the running month: read
    off the index held, nothing walked again."""
    from datetime import UTC, datetime

    from homeassistant.util import dt as dt_util

    await _files(_pages(), _site({}, []))
    evi._HELD.walked_on = datetime(2026, 12, 1, tzinfo=UTC)
    asked: list[int] = []
    today = dt_util.now().date()
    with patch.object(evi, "_document", _site({}, asked)):
        found = await evi.later_in_force(
            AsyncMock(), "GSG", "nl", today.replace(day=1), today, uploaded_by=True
        )
    assert found == [] and asked == []


async def test_a_product_the_script_does_not_list_is_asked_by_name(held: None) -> None:
    """GGSG, which the listing does not show: the snapshot holds none of its
    cards, so the index is no account of them."""
    after = {8491: f"{_FILES}2026-12/EV-1226-GGSG-nl-2_0412.pdf"}
    await _files(_pages(), _site(after, []))
    with patch.object(evi, "head_or_raise", AsyncMock(return_value=None)):
        for uploaded_by in (True, False):
            assert (
                await evi.later_in_force(
                    AsyncMock(),
                    "GGSG",
                    "nl",
                    date(2026, 12, 1),
                    date(2026, 12, 10),
                    uploaded_by=uploaded_by,
                )
                is None
            )
        listed_ones = await evi.later_in_force(
            AsyncMock(), "GSG", "nl", date(2026, 12, 1), date(2026, 12, 10), uploaded_by=False
        )
    assert listed_ones == []


async def test_a_product_the_script_does_not_list_is_asked_by_name_from_the_first_read(
    held: None,
) -> None:
    """The first read of a process, no script held yet: GGSG takes none of
    the versions the walk found."""
    after = {8491: f"{_FILES}2026-12/EV-1226-GGSG-nl-2_0412.pdf"}
    with (
        patch.object(evi, "fetch_text", _pages()),
        patch.object(evi, "_document", _site(after, [])),
        patch.object(evi, "head_or_raise", AsyncMock(return_value=None)),
    ):
        found = await evi.later_in_force(
            AsyncMock(), "GGSG", "nl", date(2026, 12, 1), date(2026, 12, 10), uploaded_by=True
        )
    assert found is None and evi._HELD.script is not None


async def test_a_script_that_comes_to_list_a_product_is_seen(held: None) -> None:
    """Read again where due for an unlisted product too: once the script
    lists GGSG its versions come off the index."""
    await _files(_pages(), _site({}, []))
    _seconds_pass(86400)
    listing_ggsg = _SCRIPT.replace(
        "products:[", 'products:[{code:"GGSG",lang:"nl",name:"Goedkope groene stroom - Gas"},'
    )
    pages = AsyncMock(
        side_effect=lambda _s, url, **_k: _LISTING if url.endswith("/tariefkaart") else listing_ggsg
    )
    after = {8491: f"{_FILES}2026-12/EV-1226-GGSG-nl-2_0412.pdf"}
    with patch.object(evi, "fetch_text", pages), patch.object(evi, "_document", _site(after, [])):
        found = await evi.later_in_force(
            AsyncMock(), "GGSG", "nl", date(2026, 12, 1), date(2026, 12, 10), uploaded_by=False
        )
    assert found == [f"{_SITE_FILES}2026-12/EV-1226-GGSG-nl-2_0412.pdf"]


async def test_a_product_the_script_does_not_list_waits_on_no_index(held: None) -> None:
    """A day gone by of GGSG's is not held up by an index that fails: the
    index is neither read nor waited on for it."""
    await _files(_pages(), _site({}, []))
    evi._HELD.walked_on = None
    asked: list[int] = []
    with patch.object(evi, "_document", _site({}, asked, down=set(range(8000, 9000)))):
        found = await evi.later_in_force(
            AsyncMock(), "GGSG", "nl", date(2026, 12, 1), date(2026, 12, 10), uploaded_by=True
        )
    assert found is None and asked == []


async def test_a_script_with_no_product_list_is_no_index(held: None) -> None:
    """Products named elsewhere in the script are no product list."""
    bare = _SCRIPT.replace("products:[", "legacy:[")
    pages = AsyncMock(
        side_effect=lambda _s, url, **_k: _LISTING if url.endswith("/tariefkaart") else bare
    )
    with pytest.raises(ExtractorError, match="lists no products"):
        await _files(pages, _site({}, []))


async def test_a_script_that_lists_no_product_is_no_index(held: None) -> None:
    bare = _SCRIPT[: _SCRIPT.index("products:[")] + "products:[]"
    pages = AsyncMock(
        side_effect=lambda _s, url, **_k: _LISTING if url.endswith("/tariefkaart") else bare
    )
    with pytest.raises(ExtractorError, match="lists no products"):
        await _files(pages, _site({}, []))


def test_a_card_name_is_read_off_the_file_name_of_a_bounded_path() -> None:
    assert evi._card_path(f"{_FILES}2026-11/EV-1126-GS1JVG-nl-2_1011_1.pdf")
    assert evi._card_path(_FILES + "EV-1126-x/" * 60 + "EV-1126-GSG-nl.pdf") is None
    assert evi._card_path(_FILES + "/EV-1226-x" * 4000) is None


async def test_a_snapshot_read_off_the_site_s_own_address(held: None) -> None:
    absolute = _SCRIPT.replace(
        'filesPath:"/sites/default/files/"',
        'filesPath:"https://www.energyvision.be/sites/default/files/"',
    )
    pages = AsyncMock(
        side_effect=lambda _s, url, **_k: _LISTING if url.endswith("/tariefkaart") else absolute
    )
    files = await _files(pages, _site({}, []))
    assert files[8473] == f"{_FILES}2026-11/EV-1126-GS1JVG-nl-2_1011_1.pdf"


async def test_a_snapshot_whose_cards_do_not_read_is_no_index(held: None) -> None:
    elsewhere = _SCRIPT.replace('filesPath:"/sites/default/files/"', 'filesPath:"/files/"')
    pages = AsyncMock(
        side_effect=lambda _s, url, **_k: _LISTING if url.endswith("/tariefkaart") else elsewhere
    )
    with pytest.raises(ExtractorError, match="no card read off the snapshot"):
        await _files(pages, _site({}, []))


async def test_two_callers_at_once_read_the_index_once(held: None) -> None:
    import asyncio

    pages = _pages()
    asked: list[int] = []
    with patch.object(evi, "fetch_text", pages), patch.object(evi, "_document", _site({}, asked)):
        first, second = await asyncio.gather(
            evi.index_files(AsyncMock()), evi.index_files(AsyncMock())
        )
    assert first == second
    assert pages.await_count == 2
    assert len(asked) == 16


async def test_a_script_link_that_does_not_read_is_no_index(held: None) -> None:
    broken = AsyncMock(return_value='<script src="http://[::1/tariefkaarten.js"></script>')
    with pytest.raises(ExtractorError, match="does not read"):
        await _files(broken, _site({}, []))


def _answer(
    status: int, url: str = "https://www.energyvision.be/x.pdf"
) -> Callable[..., AsyncMock]:
    request = AsyncMock()
    request.__aenter__.return_value = AsyncMock(status=status, url=URL(url))
    return lambda *_a, **_k: request


_DOCUMENT = "https://www.energyvision.be/nl-be/document/1"


@pytest.mark.parametrize("status", [404, 410])
async def test_a_document_not_there_is_a_miss(status: int) -> None:
    with patch.object(evi, "checked_request", _answer(status)):
        assert await evi._document(AsyncMock(), _DOCUMENT) is None


@pytest.mark.parametrize("status", [403, 408, 429, 503])
async def test_a_document_refused_or_failed_raises(status: int) -> None:
    """A walk that is refused or rate-limited is not taken for one with
    nothing after: it fails, as transient, and the index waits."""
    with (
        patch.object(evi, "checked_request", _answer(status)),
        pytest.raises(ExtractorError, match=f"HTTP {status}") as raised,
    ):
        await evi._document(AsyncMock(), _DOCUMENT)
    assert is_transient_fetch_error(str(raised.value))


async def test_a_page_in_place_of_a_file_is_no_card() -> None:
    page = _answer(200, "https://www.energyvision.be/nl-be/onderhoud")
    with patch.object(evi, "checked_request", page):
        assert await evi._document(AsyncMock(), _DOCUMENT) == ""


async def test_a_site_answering_every_document_with_one_page_is_down(held: None) -> None:
    """It answered as 3000 documents, and the walk held no later one for as
    long as the script was not read again."""
    asked: list[int] = []

    async def document(_session: object, url: str) -> str | None:
        asked.append(int(url.rsplit("/", 1)[1]))
        return ""

    with pytest.raises(ExtractorError, match="a page, not a file") as raised:
        await _files(_pages(), document)
    assert is_transient_fetch_error(str(raised.value))
    assert len(asked) == 9
    _seconds_pass(3600)
    late = {8491: f"{_FILES}2026-12/EV-1226-GSG-nl-2_0412.pdf"}
    assert (await _files(_pages(), _site(late, [])))[8491] == late[8491]


async def test_a_run_of_documents_that_are_no_files_does_not_end_the_walk(held: None) -> None:
    pages = dict.fromkeys(range(8491, 8499), "")
    card = f"{_FILES}2026-12/EV-1226-GSG-nl-2_0412.pdf"
    files = await _files(_pages(), _site({**pages, 8500: card}, []))
    assert files[8500] == card


async def test_a_document_off_the_site_is_found_but_no_card() -> None:
    elsewhere = _answer(200, "https://cdn.example/sites/default/files/2026-11/EV-1126-GSG-nl-2.pdf")
    with patch.object(evi, "checked_request", elsewhere):
        assert await evi._document(AsyncMock(), _DOCUMENT) == ""
    here = _answer(200, f"{_SITE_FILES}2026-11/EV-1126-GSG-nl-2.pdf")
    with patch.object(evi, "checked_request", here):
        assert (
            await evi._document(AsyncMock(), _DOCUMENT) == f"{_FILES}2026-11/EV-1126-GSG-nl-2.pdf"
        )


# The index of 19 December 2026 for November's one-year fixed cards and the
# Last-Modified of each file: the Flemish second version up on the 10th
# without a day and on the 25th with one, the Walloon one without.
_INDEX = {
    8469: f"{_FILES}2026-11/EV-1126-GS1JVG-WAL-fr-2_0.pdf",
    8470: f"{_FILES}2026-11/EV-1126-GS1JVG-nl-2_0.pdf",
    8473: f"{_FILES}2026-11/EV-1126-GS1JVG-nl-2_1011_1.pdf",
}
_DATED = f"{_SITE_FILES}2026-11/EV-1126-GS1JVG-nl-2_1011_1.pdf"
_UNDATED_NL = f"{_SITE_FILES}2026-11/EV-1126-GS1JVG-nl-2_0.pdf"
_UNDATED = f"{_SITE_FILES}2026-11/EV-1126-GS1JVG-WAL-fr-2_0.pdf"
_FIRST = f"{_SITE_FILES}2026-11/EV-1126-GS1JVG-nl.pdf"
_FIRST_WAL = f"{_SITE_FILES}2026-11/EV-1126-GS1JVG-WAL-fr.pdf"
_STAMPS = {
    _FIRST: "Wed, 04 Nov 2026 11:28:55 GMT",
    _FIRST_WAL: "Wed, 04 Nov 2026 11:28:40 GMT",
    _UNDATED_NL: "Tue, 10 Nov 2026 15:17:44 GMT",
    _UNDATED: "Tue, 10 Nov 2026 15:18:11 GMT",
    _DATED: "Wed, 25 Nov 2026 08:51:27 GMT",
}


async def _stamped(_session: object, url: str) -> str:
    if url not in _STAMPS:
        raise ExtractorError(f"HTTP 404 fetching {url}")
    return _STAMPS[url]


async def _later(
    token: str,
    day: date,
    *,
    uploaded_by: bool,
    head: AsyncMock | None = None,
    files: Mapping[int, str] = _INDEX,
) -> list[str] | None:
    with (
        patch.object(evi, "index_files", AsyncMock(return_value=files)),
        patch.object(evi, "head_or_raise", head or AsyncMock(side_effect=_stamped)),
    ):
        return await evi.later_in_force(
            AsyncMock(), "GS1JVG", token, _NOVEMBER, day, uploaded_by=uploaded_by
        )


async def test_today_a_version_shows_as_the_listing_shows_it() -> None:
    """The newest document, one with a day from that day, nothing asked."""
    head = AsyncMock()
    assert await _later("nl", date(2026, 11, 9), uploaded_by=False, head=head) == []
    assert await _later("nl", date(2026, 11, 10), uploaded_by=False, head=head) == [_DATED]
    assert await _later("WAL-fr", date(2026, 11, 2), uploaded_by=False, head=head) == [_UNDATED]
    assert await _later("nl", date(2026, 12, 3), uploaded_by=False, head=head) == [_DATED]
    assert await _later("nl", date(2026, 10, 31), uploaded_by=False, head=head) == []
    head.assert_not_awaited()


@pytest.mark.parametrize(
    ("token", "day", "found"),
    [
        # Nothing up yet on the 9th, in Belgium.
        ("nl", date(2026, 11, 9), []),
        # On the 10th only the upload without a day was up.
        ("nl", date(2026, 11, 10), [_UNDATED_NL]),
        ("nl", date(2026, 11, 24), [_UNDATED_NL]),
        # From the 25th the one with a day, the script's first choice.
        ("nl", date(2026, 11, 25), [_DATED]),
        ("nl", date(2026, 11, 30), [_DATED]),
        ("WAL-fr", date(2026, 11, 9), []),
        ("WAL-fr", date(2026, 11, 10), [_UNDATED]),
        # A month after the day's has none in force.
        ("nl", date(2026, 10, 31), []),
    ],
)
async def test_a_day_gone_by_takes_the_uploads_made_by_it(
    token: str, day: date, found: list[str]
) -> None:
    assert await _later(token, day, uploaded_by=True) == found


async def test_a_day_the_listing_kept_an_upload_whose_day_is_to_come_has_none() -> None:
    """Version 2 up without a day on the 5th, and with a day, sold from the
    15th, on the 12th: from the 12th the listing keeps the one with a day
    and stops at it, showing the first version until the 15th."""
    files = {
        1: f"{_FILES}2026-11/EV-1126-GS1JVG-nl-2.pdf",
        2: f"{_FILES}2026-11/EV-1126-GS1JVG-nl-2_1511.pdf",
    }
    undated = f"{_SITE_FILES}2026-11/EV-1126-GS1JVG-nl-2.pdf"
    dated = f"{_SITE_FILES}2026-11/EV-1126-GS1JVG-nl-2_1511.pdf"
    stamps = {undated: "Thu, 05 Nov 2026 09:00:00 GMT", dated: "Thu, 12 Nov 2026 09:00:00 GMT"}
    head = AsyncMock(side_effect=lambda _s, url: stamps[url])
    for day, found in (
        (date(2026, 11, 11), [undated]),
        (date(2026, 11, 12), []),
        (date(2026, 11, 14), []),
        (date(2026, 11, 15), [dated]),
    ):
        assert await _later("nl", day, uploaded_by=True, head=head, files=files) == found


async def test_an_upload_after_the_month_is_no_card_of_the_month() -> None:
    """A version with a day put up again after its month, as the October
    2026 cards got uploads on 1 and 2 November: the one up by the month's
    end is read."""
    stamps = {**_STAMPS, _DATED: "Tue, 01 Dec 2026 09:00:00 GMT"}
    head = AsyncMock(side_effect=lambda _s, url: stamps[url])
    assert await _later("nl", date(2026, 11, 30), uploaded_by=True, head=head) == [_UNDATED_NL]


async def test_an_upload_s_day_is_the_one_in_belgium() -> None:
    """23:30 GMT on the 9th is the 10th in Belgium."""
    head = AsyncMock(return_value="Mon, 09 Nov 2026 23:30:00 GMT")
    assert await _later("WAL-fr", date(2026, 11, 9), uploaded_by=True, head=head) == []
    assert await _later("WAL-fr", date(2026, 11, 10), uploaded_by=True, head=head) == [_UNDATED]


async def test_an_upload_gone_or_unanswered() -> None:
    gone = AsyncMock(side_effect=ExtractorError(f"HTTP 404 fetching {_UNDATED}"))
    assert await _later("WAL-fr", date(2026, 11, 20), uploaded_by=True, head=gone) == []
    down = AsyncMock(side_effect=ExtractorError(f"HTTP 503 fetching {_UNDATED}"))
    with pytest.raises(ExtractorError, match="503"):
        await _later("WAL-fr", date(2026, 11, 20), uploaded_by=True, head=down)


async def test_an_upload_with_no_date_is_taken_as_up() -> None:
    assert await _later(
        "WAL-fr", date(2026, 11, 3), uploaded_by=True, head=AsyncMock(return_value=None)
    ) == [_UNDATED]


@pytest.mark.parametrize("uploaded_by", [True, False])
async def test_versions_count_up_to_the_first_missing_or_not_in_force(uploaded_by: bool) -> None:
    files = {
        1: f"{_FILES}2026-11/EV-1126-GS1JVG-nl-2_0411.pdf",
        2: f"{_FILES}2026-11/EV-1126-GS1JVG-nl-3_1011.pdf",
        3: f"{_FILES}2026-11/EV-1126-GS1JVG-nl-5.pdf",
    }
    head = AsyncMock(return_value="Mon, 02 Nov 2026 09:00:00 GMT")
    second = f"{_SITE_FILES}2026-11/EV-1126-GS1JVG-nl-2_0411.pdf"
    third = f"{_SITE_FILES}2026-11/EV-1126-GS1JVG-nl-3_1011.pdf"
    found = await _later("nl", date(2026, 11, 20), uploaded_by=uploaded_by, head=head, files=files)
    before = await _later("nl", date(2026, 11, 9), uploaded_by=uploaded_by, head=head, files=files)
    assert found == [third, second]
    assert before == [second]


async def test_an_index_not_read_gives_none() -> None:
    assert (
        await evi.later_in_force(
            AsyncMock(), "GSG", "nl", _NOVEMBER, date(2026, 11, 20), uploaded_by=True
        )
        is None
    )


async def test_files_given_are_the_index_and_nothing_is_asked() -> None:
    """The card archive's replay: the row's own cards, on EnergyVision's
    site, and the site never asked."""
    urls = [
        _DATED,
        "https://www.brusol.be/sites/default/files/2026-11/EV-1126-GSG-BXL-nl.pdf",
        f"{_SITE_FILES}2026-11/conditions.pdf",
    ]
    with (
        evi.files_given(urls),
        patch.object(evi, "fetch_text", AsyncMock(side_effect=AssertionError)),
    ):
        files = await _INDEX_FILES(AsyncMock())
    assert files == {0: f"{_FILES}2026-11/EV-1126-GS1JVG-nl-2_1011_1.pdf"}


async def test_the_index_reads_past_a_caller_s_text_memo(held: None) -> None:
    """The archive keeps what each card's parse read: the listing and its
    script, held for the process, are no source of the first card."""
    from custom_components.be_gas_prices.providers._pdf import memoise_text_fetches

    store: dict[str, str] = {}
    with memoise_text_fetches(store), patch.object(evi, "_document", _site({}, [])):
        seen: list[object] = []

        async def page(_s: object, url: str, **_k: object) -> str:
            from custom_components.be_gas_prices.providers import _pdf

            seen.append(_pdf._TEXT_MEMO.get())
            return _LISTING if url.endswith("/tariefkaart") else _SCRIPT

        with patch.object(evi, "fetch_text", page):
            await evi.index_files(AsyncMock())
    assert seen and all(memo is not store for memo in seen)


# The provider on November 2026's Flemish one-year fixed cards: the first
# version at 9,95 under its plain name, the second at 9,20.


async def _card_text(_session: object, url: str) -> str:
    name = "EV-1126-GS1JVG-nl.pdf" if url == _FIRST else "EV-1126-GS1JVG-nl_1.pdf"
    return fixture_text("energyvision", name, "layout")


def _provider(head: AsyncMock) -> ExitStack:
    stack = ExitStack()
    stack.enter_context(patch.object(evi, "index_files", AsyncMock(return_value=_INDEX)))
    stack.enter_context(patch.object(evi, "head_or_raise", AsyncMock(side_effect=_stamped)))
    stack.enter_context(patch.object(energyvision, "head_or_raise", head))
    stack.enter_context(patch.object(energyvision, "fetch_pdf_text_layout", _card_text))
    return stack


def _by_name() -> AsyncMock:
    """The names the provider asks: the first version's, and no later one."""

    async def head(_session: object, url: str) -> str:
        assert not url.endswith(("-nl-2.pdf", "-fr-2.pdf")), url
        return await _stamped(_session, url)

    return AsyncMock(side_effect=head)


def _price(snap: object) -> float:
    energy = getattr(snap, "energy", None)
    assert isinstance(energy, FixedRates)
    return energy.price


@pytest.mark.parametrize(
    ("today", "url", "price"),
    [
        ("2026-11-09 10:00:00", _FIRST, 0.0995),
        ("2026-11-26 10:00:00", _DATED, 0.092),
    ],
)
async def test_today_s_card_is_the_version_in_force_today(
    today: str, url: str, price: float
) -> None:
    with freeze_time(today), _provider(_by_name()):
        snap = await energyvision.fetch(AsyncMock(), _GS1JVG, REGION_FLANDERS)
        key = await energyvision.probe(AsyncMock(), _GS1JVG, REGION_FLANDERS)
    assert snap.source_url == url
    assert _price(snap) == pytest.approx(price)
    assert key is not None and key.startswith(url)


@pytest.mark.parametrize(
    ("day", "url"),
    [
        (date(2026, 11, 9), _FIRST),
        (date(2026, 11, 10), _UNDATED_NL),
        (date(2026, 11, 30), _DATED),
    ],
)
async def test_a_signing_day_and_a_closed_month_take_the_version_in_force(
    day: date, url: str
) -> None:
    with freeze_time("2026-12-18 10:00:00"), _provider(_by_name()):
        signed = await energyvision.fetch_on_day(AsyncMock(), _GS1JVG, REGION_FLANDERS, day)
        month = await energyvision.fetch_for_month(AsyncMock(), _GS1JVG, REGION_FLANDERS, _NOVEMBER)
    assert signed is not None and signed.source_url == url
    assert month is not None and month.source_url == _DATED
    assert month.valid_until == date(2026, 11, 30)


async def test_today_s_later_version_gone_gives_the_one_below() -> None:
    """A file the index names that answers 404: the first version, by name,
    and the probe key with the Last-Modified of the file read."""

    async def head(_session: object, url: str) -> str:
        if url == _DATED:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        return await _by_name().side_effect(_session, url)

    with freeze_time("2026-11-26 10:00:00"), _provider(AsyncMock(side_effect=head)):
        snap = await energyvision.fetch(AsyncMock(), _GS1JVG, REGION_FLANDERS)
        key = await energyvision.probe(AsyncMock(), _GS1JVG, REGION_FLANDERS)
    assert snap.source_url == _FIRST
    assert key == f"{_FIRST} {_STAMPS[_FIRST]}"


@pytest.mark.parametrize("indexed", [False, True])
async def test_today_s_later_version_shows_over_a_first_one_only(indexed: bool) -> None:
    """The listing's findMonth: with no first version by name or in the
    index the month shows nothing, and the month before is shown."""

    async def head(_session: object, url: str) -> str:
        if url == _FIRST:
            raise ExtractorError(f"HTTP 404 fetching {url}")
        return await _by_name().side_effect(_session, url)

    files = {**_INDEX, 8400: f"{_FILES}2026-11/EV-1126-GS1JVG-nl.pdf"} if indexed else _INDEX
    with (
        freeze_time("2026-11-26 10:00:00"),
        _provider(AsyncMock(side_effect=head)),
        patch.object(evi, "index_files", AsyncMock(return_value=files)),
    ):
        if indexed:
            snap = await energyvision.fetch(AsyncMock(), _GS1JVG, REGION_FLANDERS)
            assert snap.source_url == _DATED
        else:
            with pytest.raises(ExtractorError, match="2026-11 or the month before"):
                await energyvision.fetch(AsyncMock(), _GS1JVG, REGION_FLANDERS)


async def test_today_s_first_version_held_by_the_index_alone_is_shown() -> None:
    """The listing's findMonth takes the index's versions from the first
    where it holds one, a first version the walk by name cannot reach."""
    december = f"{_SITE_FILES}2026-12/EV-1226-GS1JVG-nl-1_0112.pdf"
    files = {8600: "/sites/default/files/2026-12/EV-1226-GS1JVG-nl-1_0112.pdf"}

    async def head(_session: object, url: str) -> str:
        if url == december:
            return "Tue, 01 Dec 2026 09:00:00 GMT"
        raise ExtractorError(f"HTTP 404 fetching {url}")

    with (
        freeze_time("2026-12-18 10:00:00"),
        patch.object(evi, "index_files", AsyncMock(return_value=files)),
        patch.object(energyvision, "head_or_raise", AsyncMock(side_effect=head)),
    ):
        url, modified = await energyvision._current_upload(
            AsyncMock(),
            energyvision._CONTRACTS_BY_ID[_GS1JVG],
            energyvision._CONTRACTS_BY_ID[_GS1JVG].cards[REGION_FLANDERS],
        )
    assert (url, modified) == (december, "Tue, 01 Dec 2026 09:00:00 GMT")


async def test_a_replay_takes_a_later_version_read_live_with_its_first_up() -> None:
    """A row the fetch stored off a later version holds that card alone:
    its replay shows it, the first version having been up when it was read."""
    second = f"{_SITE_FILES}2026-11/EV-1126-GS1JVG-nl-2_0.pdf"
    with evi.files_given([second]), patch.object(evi, "index_files", _INDEX_FILES):
        found = await evi.later_in_force(
            AsyncMock(),
            "GS1JVG",
            "nl",
            _NOVEMBER,
            date(2026, 11, 12),
            uploaded_by=False,
            first_up=False,
        )
    assert found == [second]


async def test_a_day_gone_by_takes_a_first_version_the_index_alone_holds() -> None:
    """Not found by name: the index's, dated by its upload as the later ones."""
    first = f"{_SITE_FILES}2026-12/EV-1226-GS1JVG-WAL-fr-1_0112.pdf"
    files = {8600: "/sites/default/files/2026-12/EV-1226-GS1JVG-WAL-fr-1_0112.pdf"}

    async def text(_session: object, url: str) -> str:
        assert url == first
        return fixture_text("energyvision", "EV-1226-GS1JVG-WAL-fr.pdf", "layout")

    with (
        freeze_time("2026-12-18 10:00:00"),
        patch.object(evi, "index_files", AsyncMock(return_value=files)),
        patch.object(evi, "head_or_raise", AsyncMock(return_value="Tue, 01 Dec 2026 09:00:00 GMT")),
        patch.object(
            energyvision,
            "head_or_raise",
            AsyncMock(side_effect=ExtractorError("HTTP 404 fetching x")),
        ),
        patch.object(energyvision, "fetch_pdf_text_layout", text),
    ):
        signed = await energyvision.fetch_on_day(
            AsyncMock(), _GS1JVG, REGION_WALLONIA, date(2026, 12, 10)
        )
    assert signed is not None and signed.source_url == first


async def test_today_s_sold_from_day_is_belgium_s() -> None:
    """Home Assistant in Auckland, already the 10th there at noon UTC on the
    9th: the version sold from the 10th is not up yet in Belgium."""
    from zoneinfo import ZoneInfo

    from homeassistant.util import dt as dt_util

    original = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(ZoneInfo("Pacific/Auckland"))
    try:
        with freeze_time("2026-11-09 12:00:00"), _provider(_by_name()):
            snap = await energyvision.fetch(AsyncMock(), _GS1JVG, REGION_FLANDERS)
    finally:
        dt_util.set_default_time_zone(original)
    assert snap.source_url == _FIRST


async def test_the_first_version_s_names_are_asked_once_without_the_index() -> None:
    """The index not read: the later versions by name, the first's not asked
    again."""
    head = AsyncMock(side_effect=_stamped)
    with (
        patch.object(energyvision, "head_or_raise", head),
        patch.object(energyvision, "fetch_pdf_text_layout", _card_text),
    ):
        await energyvision.fetch_on_day(AsyncMock(), _GS1JVG, REGION_FLANDERS, date(2026, 11, 20))
    asked = [call.args[1] for call in head.call_args_list]
    assert asked.count(_FIRST) == 1


async def test_a_month_before_the_upload_folders_does_not_wait_on_the_index() -> None:
    index = AsyncMock(side_effect=ExtractorError("network error fetching x: reset"))
    with (
        patch.object(evi, "index_files", index),
        patch.object(
            energyvision,
            "head_or_raise",
            AsyncMock(side_effect=ExtractorError("HTTP 404 fetching x")),
        ),
    ):
        assert (
            await energyvision.fetch_for_month(
                AsyncMock(), _GS1JVG, REGION_FLANDERS, date(2026, 9, 1)
            )
            is None
        )
        with pytest.raises(ExtractorError, match="reset"):
            await energyvision.fetch_for_month(AsyncMock(), _GS1JVG, REGION_FLANDERS, _NOVEMBER)
    assert index.await_count == 1


async def test_a_later_version_that_is_not_the_month_s_card_falls_to_the_first() -> None:
    """A later version that reads as another month's card is passed over for
    the first, as any upload of the wrong month is."""

    async def text(_session: object, url: str) -> str:
        name = "EV-0926-GS1JVG-nl.pdf" if url == _DATED else "EV-1126-GS1JVG-nl.pdf"
        return fixture_text("energyvision", name, "layout")

    with (
        freeze_time("2026-12-18 10:00:00"),
        _provider(_by_name()),
        patch.object(energyvision, "fetch_pdf_text_layout", text),
    ):
        signed = await energyvision.fetch_on_day(
            AsyncMock(), _GS1JVG, REGION_FLANDERS, date(2026, 11, 26)
        )
    assert signed is not None and signed.source_url == _FIRST


async def test_the_walloon_version_without_a_day_is_dated_by_its_upload() -> None:
    read: list[str] = []

    async def text(_session: object, url: str) -> str:
        read.append(url)
        raise ExtractorError(f"HTTP 404 fetching {url}")

    with (
        _provider(_by_name()),
        patch.object(energyvision, "fetch_pdf_text_layout", text),
    ):
        for day in (date(2026, 11, 9), date(2026, 11, 10)):
            await energyvision.fetch_on_day(AsyncMock(), _GS1JVG, REGION_WALLONIA, day)
    assert read == [_FIRST_WAL, _UNDATED, _FIRST_WAL]


@pytest.mark.parametrize("shape", ["script link", "src", "snapshot", "setting", "id", "digits"])
async def test_a_crafted_listing_is_read_in_time_linear_in_it(shape: str, held: None) -> None:
    """The page and the script were read on the event loop by patterns
    quadratic in them, and an id of 5000 digits raised a ValueError."""
    listing, script = _LISTING, _SCRIPT
    if shape == "script link":
        listing = 'src="/tariefkaarten' + ".js" * 300_000
    elif shape == "src":
        listing = 'src="/tariefkaarten' * 60_000
    elif shape == "snapshot":
        script = "docSnapshot:{max:1,files:{" * 40_000
    elif shape == "setting":
        script = 'filesPath:"' + "a" * 500_000 + script + "filesPath:" * 50_000
    elif shape == "id":
        script = script.replace("files:{", "files:{" + "1" * 5_000, 1)
    else:
        script = script.replace("files:{", "files:{" + "1" * 1_000_000, 1)
    assert (listing, script) != (_LISTING, _SCRIPT)

    async def pages(_session: object, url: str, **_kwargs: object) -> str:
        return listing if url == evi.LISTING_URL else script

    started = time.process_time()
    with patch.object(evi, "fetch_text", pages), contextlib.suppress(ExtractorError):
        await evi._read_script(AsyncMock())
    assert time.process_time() - started < 2.0
