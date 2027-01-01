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

"""A card that left its usual address, read where its supplier lists it.

Each case is a move of November 2026, replayed on the registry as it stood
before the fix, the real page that listed the new address and the real card
there."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime
from typing import Any

import pytest
from freezegun import freeze_time

from custom_components.be_gas_prices.const import REGION_FLANDERS, REGION_WALLONIA
from custom_components.be_gas_prices.providers import (
    EXTRACTORS,
    _moved,
    belvus,
    dots,
    elegant,
    eneco,
    energyvision,
    engie,
    luminus,
)
from custom_components.be_gas_prices.providers.base import (
    CardNotListedError,
    ExtractorError,
    SupplierSnapshot,
)
from tests import FIXTURES, fixture_text

PAGES = FIXTURES / "card_finder"
# A day November 2026's cards stood at their new addresses.
NOVEMBER_3 = datetime(2026, 11, 3, 8)
_DOTS_PAGE = (PAGES / "dots_tariefkaarten.html").read_text()
_DOTS_NOVEMBER = "Tariefkaart NG Dots Connect - Digital 11_2026.pdf"
# The Odoo attachment the product page linked before Dots rebuilt its site
# between 3 and 4 November 2026; it now leads to the home page.
_DOTS_ODOO = (
    "https://www.dotsenergy.be/web/content/98918"
    "?unique=adb0e23a7ee37894023a0016f9738428b50941fb&download=true"
)
Fetch = Callable[..., Awaitable[str]]


def _serve(answers: dict[str, str | ExtractorError], asked: list[str] | None = None) -> Fetch:
    """A fetch helper answering by the part of the address given, raising
    an answer that is an error, and anything else as the 404 it would be."""

    async def fetch(_session: Any, url: str, **_kw: Any) -> str:
        if asked is not None:
            asked.append(url)
        for part, answer in answers.items():
            if part in url:
                if isinstance(answer, ExtractorError):
                    raise answer
                return answer
        raise ExtractorError(f"HTTP 404 fetching {url}")

    return fetch


def _pages(monkeypatch: pytest.MonkeyPatch, pages: dict[str, str]) -> list[str]:
    """Serve the supplier pages the candidates read. Returns what was asked."""
    asked: list[str] = []
    monkeypatch.setattr(_moved, "fetch_text", _serve(dict(pages), asked))
    return asked


def _calls(monkeypatch: pytest.MonkeyPatch, name: str) -> list[str]:
    """The text each call of ``_moved``'s ``name`` is made on, its last
    argument, as a search runs."""
    texts: list[str] = []
    real = getattr(_moved, name)

    def call(*args: str) -> Any:
        texts.append(args[-1])
        return real(*args)

    monkeypatch.setattr(_moved, name, call)
    return texts


def _elegant_before_the_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    """Elegant's Flex gas card under the name the registry asked before
    November 2026's rename, and the listing of 4 November that names it
    "Flex Gas" to the extractor and the candidates alike."""
    contract = elegant._CONTRACTS_BY_ID["elegant_flex"]
    before = replace(contract, file="FlexGas", withdrawn=None)
    monkeypatch.setitem(elegant._CONTRACTS_BY_ID, "elegant_flex", before)
    listing = (PAGES / "elegant_tariefkaarten.html").read_text()
    monkeypatch.setattr(elegant, "fetch_text", _serve({"elegant.be/tariefkaarten": listing}))
    _pages(monkeypatch, {"elegant.be/tariefkaarten": listing})


async def test_elegant_is_read_under_the_name_its_listing_gives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On 2 November 2026 Elegant renamed its files, "FlexGas" to "Flex Gas",
    and the extractor refused every card as missing from the listing. The
    registry reads the card where the listing names it; the module's own
    fetch, which the live check asks, still refuses it."""
    _elegant_before_the_fix(monkeypatch)
    card = fixture_text("elegant", "Flex Gas_Residential_2026-11.pdf", "layout")
    monkeypatch.setattr(
        elegant, "fetch_pdf_text_layout", _serve({"/Flex%20Gas_Residential.pdf": card})
    )
    with freeze_time(NOVEMBER_3):
        with pytest.raises(CardNotListedError):
            await elegant.fetch(None, "elegant_flex", REGION_FLANDERS)  # type: ignore[arg-type]
        snap = await EXTRACTORS["elegant"].fetch(None, "elegant_flex", REGION_FLANDERS)  # type: ignore[arg-type]
    assert snap.publication_label == "2026-11"
    assert snap.source_url.endswith("/Current/Flex%20Gas_Residential.pdf")


async def test_elegant_looks_at_the_first_names_of_a_listing_each_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A listing is a few cards long. Of one that names thousands the first
    hundred are compared with the product's, and a name is decoded by itself,
    "&" as an entity or as JSON spells it, not the page before the search."""
    spelt = ("Zeker &amp; Vast Gas", "Zeker \\u0026 Vast Gas", "Zeker & Vast Gas")
    names = [*spelt, *spelt, *(f"Card {n}" for n in range(5000)), "Flex Gas"]
    page = " ".join(f'"/Current/{name}_Residential.pdf"' for name in names)
    _pages(monkeypatch, {"elegant.be/tariefkaarten": page})
    decoded = _calls(monkeypatch, "unescape")
    compared = _calls(monkeypatch, "_squash")
    found = await _moved._elegant(None, "elegant_zeker_vast", REGION_FLANDERS, NOVEMBER_3.date())  # type: ignore[arg-type]
    assert [url.rsplit("/", 1)[1] for url, _where, _exact in found] == [
        "Zeker%20%26%20Vast%20Gas_Residential.pdf"
    ]
    assert len(decoded) == _moved._MAX_LISTED
    assert max(len(text) for text in decoded) < 30
    # The product's own name, then each listed name once decoded.
    assert len(compared) == 1 + _moved._MAX_LISTED - 2
    assert await _moved._elegant(None, "elegant_flex", REGION_FLANDERS, NOVEMBER_3.date()) == []  # type: ignore[arg-type]


async def test_elegant_s_percent_encoded_names_are_compared_decoded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """January 2027's listing spells the spaces "%20", beside the electricity
    and the business cards."""
    listing = (FIXTURES / "elegant" / "tariefkaarten_2027-01.html").read_text()
    _pages(monkeypatch, {"elegant.be/tariefkaarten": listing})
    month = datetime(2027, 1, 1).date()
    found = await _moved._elegant(None, "elegant_budget_fix", REGION_FLANDERS, month)  # type: ignore[arg-type]
    assert [url.rsplit("/", 1)[1] for url, _where, _exact in found] == [
        "Budget%20Fix%20Gas_Residential.pdf"
    ]


async def test_engie_is_read_under_the_code_its_prices_page_gives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty House's November 2026 card answered 404 under "_00_" and its
    prices page named "_36_". The registry asks "_00_", as before the fix,
    and only the French page answers."""
    contract = engie._CONTRACTS_BY_ID["engie_empty_house"]
    monkeypatch.setitem(
        engie._CONTRACTS_BY_ID,
        "engie_empty_house",
        replace(contract, months_per_region={"V": "00", "W": "00", "B": "00"}, renumbered=None),
    )
    _pages(monkeypatch, {"/fr/energie/": (PAGES / "engie_prix_conditions.html").read_text()})
    code = "G_EMPTYHOUSE_R_GREY_C_I_36_W_F"
    card = fixture_text("engie", f"{code}_202611.pdf")
    monkeypatch.setattr(engie, "fetch_pdf_text", _serve({f"{code}&": card}))
    with freeze_time(NOVEMBER_3):
        snap = await EXTRACTORS["engie"].fetch(None, "engie_empty_house", REGION_WALLONIA)  # type: ignore[arg-type]
    assert snap.publication_label == "2026-11"
    assert code in snap.source_url


@pytest.mark.parametrize(
    ("contract", "code"),
    [
        ("engie_direct_online", "G_DIRECT_ONLINE_R_GREY_C_I_24_W_F"),
        ("engie_basic_online", "G_BASIC_ONLINE_R_GREY_C_I_36_W_F"),
    ],
)
async def test_an_engie_code_of_two_words_is_found(
    monkeypatch: pytest.MonkeyPatch, contract: str, code: str
) -> None:
    """Under a new term on the prices page, as Empty House's was."""
    _pages(monkeypatch, {"/fr/energie/": f'<a href="?document={code}&x">{code}</a>'})
    found = await _moved._engie(None, contract, REGION_WALLONIA, NOVEMBER_3.date())  # type: ignore[arg-type]
    assert [(code in url, exact) for url, _where, exact in found] == [(True, True)]


@pytest.mark.parametrize("old", ["web page", "older card"])
async def test_dots_is_read_where_its_product_page_links_it(
    monkeypatch: pytest.MonkeyPatch, old: str
) -> None:
    """Dots rebuilt its site between 3 and 4 November 2026: the attachment the
    extractor read before leads to the home page, which is no card, and the
    product page embeds the card at a new address. An old address that
    still served September's card, as it once did, is no error, and sends
    the search to the product page as well."""
    monkeypatch.setattr(dots, "_CARD_URL", _DOTS_ODOO)
    if old == "web page":
        stale: str | ExtractorError = ExtractorError(
            f"expected a PDF at {_DOTS_ODOO}, got a web page"
        )
    else:
        stale = fixture_text("dots", "Tariefkaart NG Dots Connect - Digital 09_2026.pdf")
    asked: list[str] = []
    monkeypatch.setattr(
        dots,
        "fetch_pdf_text",
        _serve(
            {
                "/web/content/98918": stale,
                "/api/tariefkaarten/dots-connect-gas-digital": fixture_text("dots", _DOTS_NOVEMBER),
            },
            asked,
        ),
    )
    _pages(monkeypatch, {"dotsenergy.be/": _DOTS_PAGE})
    with freeze_time(NOVEMBER_3):
        snap = await EXTRACTORS["dots"].fetch(None, "dots_connect_digital", REGION_FLANDERS)  # type: ignore[arg-type]
    assert snap.publication_label == "2026-11"
    assert snap.source_url == "https://www.dotsenergy.be/api/tariefkaarten/dots-connect-gas-digital"
    assert asked == [_DOTS_ODOO, snap.source_url]


async def test_dots_reads_only_the_links_on_its_own_site(monkeypatch: pytest.MonkeyPatch) -> None:
    """A product page that also links card addresses on other hosts, plain
    http and the household's network among them, as a page someone else
    wrote could: only the address on Dots's own site is asked."""
    monkeypatch.setattr(dots, "_CARD_URL", _DOTS_ODOO)
    elsewhere = (
        '<a href="https://www.dotsenergy.be.example.com/web/content/1">a</a>'
        '<a href="https://www.dotsenergy.be@example.com/web/content/2">b</a>'
        '<a href="http://www.dotsenergy.be/web/content/3">c</a>'
        '<a href="http://192.168.1.1/cgi-bin/luci/admin?x=/web/content/4">d</a>'
        '<img src="//10.0.0.1/api/tariefkaarten/dots-connect-gas-digital">'
    )
    asked: list[str] = []
    monkeypatch.setattr(
        dots,
        "fetch_pdf_text",
        _serve(
            {
                "/web/content/98918": ExtractorError(f"HTTP 404 fetching {_DOTS_ODOO}"),
                "/api/tariefkaarten/dots-connect-gas-digital": fixture_text("dots", _DOTS_NOVEMBER),
            },
            asked,
        ),
    )
    _pages(monkeypatch, {"dotsenergy.be/": elsewhere + _DOTS_PAGE})
    with freeze_time(NOVEMBER_3):
        snap = await EXTRACTORS["dots"].fetch(None, "dots_connect_digital", REGION_FLANDERS)  # type: ignore[arg-type]
    assert snap.source_url == "https://www.dotsenergy.be/api/tariefkaarten/dots-connect-gas-digital"
    assert asked == [_DOTS_ODOO, snap.source_url]


@pytest.mark.parametrize(
    ("links", "cards"),
    [
        # Links to anything but a card, as most of a page's are.
        pytest.param("".join(f'<a href="/nl/klant/{n}">' for n in range(5000)), [], id="none"),
        # One card linked over and over.
        pytest.param('<a href="/web/content/7?a=1&amp;b=2">' * 5000, [7], id="one"),
        # More cards than any page lists: the first hundred.
        pytest.param(
            "".join(f'<a href="/web/content/{n}?a=1&amp;b=2">' for n in range(5000)),
            list(range(100)),
            id="many",
        ),
    ],
)
async def test_dots_joins_only_the_card_links_of_a_page_each_once(
    monkeypatch: pytest.MonkeyPatch, links: str, cards: list[int]
) -> None:
    """Every link of a page was joined to the page's address before it was
    looked at, 600 000 of them in over a minute on the event loop, and the
    page had its entities decoded whole. A link is now joined, and decoded,
    once it spells a card's address, and a hundred of them at most."""
    asked = _pages(monkeypatch, {"dotsenergy.be/": links})
    joins = _calls(monkeypatch, "urljoin")
    decoded = _calls(monkeypatch, "unescape")
    found = await _moved._dots(None, "dots_connect_digital", REGION_FLANDERS, NOVEMBER_3.date())  # type: ignore[arg-type]
    assert len(asked) == len(_moved._DOTS_PAGES)
    assert len(joins) == len(cards) * len(asked)
    assert decoded == [link.replace("&", "&amp;") for link in joins]
    assert [url for url, _where, _exact in found] == [
        f"https://www.dotsenergy.be/web/content/{n}?a=1&b=2" for n in cards
    ]


@pytest.mark.parametrize(
    "page",
    [
        # urljoin refuses the link: "Invalid IPv6 URL".
        pytest.param('<a href="https://[bad/web/content/1">card</a>', id="link"),
        # html.unescape refuses a numeric entity of more than 4300 digits.
        pytest.param('<a href="/web/content/1?x=&#' + "9" * 5000 + ';">card</a>', id="entity"),
    ],
)
@pytest.mark.parametrize("old", ["web page", "older card"])
async def test_a_search_that_trips_over_a_page_leaves_the_usual_answer(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, page: str, old: str
) -> None:
    """A product page the search raises a ValueError on. It is a search that
    found nothing: the refusal at the usual address stands, or September's
    card read there, and the error goes to the debug log."""
    monkeypatch.setattr(dots, "_CARD_URL", _DOTS_ODOO)
    stale: str | ExtractorError = ExtractorError(f"expected a PDF at {_DOTS_ODOO}, got a web page")
    if old == "older card":
        stale = fixture_text("dots", "Tariefkaart NG Dots Connect - Digital 09_2026.pdf")
    monkeypatch.setattr(dots, "fetch_pdf_text", _serve({"/web/content/98918": stale}))
    asked = _pages(monkeypatch, {"dotsenergy.be/": page})
    caplog.set_level(logging.DEBUG, logger=_moved.__name__)
    fetch = EXTRACTORS["dots"].fetch
    with freeze_time(NOVEMBER_3):
        if old == "older card":
            snap = await fetch(None, "dots_connect_digital", REGION_FLANDERS)  # type: ignore[arg-type]
            assert snap.publication_label == "2026-09"
        else:
            with pytest.raises(ExtractorError, match=r"got a web page$"):
                await fetch(None, "dots_connect_digital", REGION_FLANDERS)  # type: ignore[arg-type]
    assert asked
    logged = [record for record in caplog.records if record.name == _moved.__name__]
    assert [record.levelno for record in logged] == [logging.DEBUG]
    assert "no moved card looked for: ValueError: " in logged[0].getMessage()


@pytest.mark.parametrize("old", ["web page", "older card"])
async def test_a_candidate_the_parser_trips_over_leaves_the_usual_answer(
    monkeypatch: pytest.MonkeyPatch, old: str
) -> None:
    """A candidate card whose read raises an IndexError is no card: the
    refusal at the usual address stands, or September's card read there."""
    stale: SupplierSnapshot | ExtractorError = ExtractorError("HTTP 404 fetching the card")
    if old == "older card":
        stale = dots.parse_snapshot(
            "dots_connect_digital",
            REGION_FLANDERS,
            fixture_text("dots", "Tariefkaart NG Dots Connect - Digital 09_2026.pdf"),
            "x",
        )

    async def fetch(*_args: Any) -> SupplierSnapshot:
        if isinstance(stale, ExtractorError):
            raise stale
        return stale

    async def candidates(*_args: Any) -> list[tuple[str, str, bool]]:
        return [("https://www.dotsenergy.be/x.pdf", "https://www.dotsenergy.be/", True)]

    async def read_at(*_args: Any) -> SupplierSnapshot:
        raise IndexError("list index out of range")

    monkeypatch.setitem(_moved.FALLBACKS, "dots", (read_at, candidates))
    wrapped = _moved._with_moved_fallback("dots", fetch)
    with freeze_time(NOVEMBER_3):
        if isinstance(stale, ExtractorError):
            with pytest.raises(ExtractorError, match="HTTP 404"):
                await wrapped(None, "dots_connect_digital", REGION_FLANDERS)  # type: ignore[arg-type]
        else:
            snap = await wrapped(None, "dots_connect_digital", REGION_FLANDERS)  # type: ignore[arg-type]
            assert snap.publication_label == "2026-09"


async def test_a_search_the_fetch_budget_cuts_short_is_a_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The coordinator's budget ends a fetch by cancelling it, in the search
    as anywhere: that is no search that found nothing."""

    async def fetch(_session: Any, contract_id: str, region: str) -> SupplierSnapshot:
        raise ExtractorError("HTTP 404 fetching x")

    async def never(_session: Any, url: str, **_kw: Any) -> str:
        await asyncio.sleep(3600)
        return ""

    monkeypatch.setattr(_moved, "fetch_text", never)
    fetch_or_moved = _moved._with_moved_fallback("dots", fetch)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await fetch_or_moved(None, "dots_connect_digital", REGION_FLANDERS)  # type: ignore[arg-type]


async def test_a_sibling_product_is_never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Engie's prices page lists Easy Fixe beside Easy Variable under one
    family code. With Easy Variable's card missing everywhere, its own code
    is asked and its fixed sibling's never is: the 404 stands."""

    async def fetch(_session: Any, contract_id: str, region: str) -> SupplierSnapshot:
        raise ExtractorError("HTTP 404 fetching G_EASY_R_GREY_C_I_12_W_F")

    _pages(monkeypatch, {"/fr/energie/": (PAGES / "engie_prix_conditions.html").read_text()})
    asked: list[str] = []
    monkeypatch.setattr(engie, "fetch_pdf_text", _serve({}, asked))
    fetch_or_moved = _moved._with_moved_fallback("engie", fetch)
    with freeze_time(NOVEMBER_3), pytest.raises(ExtractorError, match="HTTP 404"):
        await fetch_or_moved(None, "engie_easy_variable", REGION_WALLONIA)  # type: ignore[arg-type]
    assert [url.split("document=")[1].split("&")[0] for url in asked] == [
        "G_EASY_R_GREY_C_I_12_W_F"
    ]


async def test_a_card_of_another_month_at_the_new_address_is_not_taken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The listing's card is read only when it is the running month's: a
    March card there, which parses, leaves the refusal standing."""
    _elegant_before_the_fix(monkeypatch)
    march = fixture_text("elegant", "archive_FlexGas_20260301.pdf", "layout")
    assert elegant.parse_snapshot("elegant_flex", REGION_FLANDERS, march, source_url="x")
    asked: list[str] = []
    monkeypatch.setattr(
        elegant, "fetch_pdf_text_layout", _serve({"/Flex%20Gas_Residential.pdf": march}, asked)
    )
    with freeze_time(NOVEMBER_3), pytest.raises(CardNotListedError):
        await EXTRACTORS["elegant"].fetch(None, "elegant_flex", REGION_FLANDERS)  # type: ignore[arg-type]
    assert [url.rsplit("/", 1)[1] for url in asked] == ["Flex%20Gas_Residential.pdf"]


@pytest.mark.parametrize(
    "error",
    ["Elegant: energy price not found", "HTTP 503 fetching x", "network error fetching x"],
)
async def test_a_card_that_fails_otherwise_is_not_searched_for(
    monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    """A layout the parser does not know or a network failure says nothing
    of the card's address: the error stands and no page is read."""

    async def fetch(_session: Any, contract_id: str, region: str) -> SupplierSnapshot:
        raise ExtractorError(error)

    asked = _pages(monkeypatch, {})
    fetch_or_moved = _moved._with_moved_fallback("elegant", fetch)
    with freeze_time(NOVEMBER_3), pytest.raises(ExtractorError, match=error):
        await fetch_or_moved(None, "elegant_flex", REGION_FLANDERS)  # type: ignore[arg-type]
    assert asked == []


def test_only_the_registry_falls_back() -> None:
    """Home Assistant and the card archive read the registry, and fall back;
    the live check unwraps it to ask each module's own fetch. The wrapper
    keeps the module's name, which tells the readers apart."""
    for supplier, module in (("elegant", elegant), ("engie", engie), ("dots", dots)):
        wrapped = EXTRACTORS[supplier].fetch
        assert module.EXTRACTOR.fetch is module.fetch
        assert wrapped is not module.fetch
        assert inspect.unwrap(wrapped) is module.fetch
        assert inspect.getmodule(wrapped) is module
    for supplier, module in (
        ("belvus", belvus),
        ("energyvision", energyvision),
        ("luminus", luminus),
        ("eneco", eneco),
    ):
        assert EXTRACTORS[supplier].fetch is module.fetch
