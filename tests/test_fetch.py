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

"""The shared HTTP helpers, against a local server."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from aiohttp import web
from homeassistant.helpers.json import json_bytes
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from custom_components.be_gas_prices import month_cards
from custom_components.be_gas_prices.archive_table import ArchiveTable
from custom_components.be_gas_prices.const import (
    REGION_BRUSSELS,
    REGION_FLANDERS,
    SUPPLIER_CUSTOM,
)
from custom_components.be_gas_prices.providers import (
    _messages,
    _pdf,
    all_extractors,
    energy_together,
    energyvision,
    engie,
    frank,
    mega,
    octaplus,
    trevion,
)
from custom_components.be_gas_prices.providers._pdf import (
    fetch_bytes,
    fetch_pdf_bytes,
    fetch_text,
    guarded,
    head_freshness_key,
    head_or_raise,
    is_missing_card_error,
    is_transient_fetch_error,
    parse_json,
)
from custom_components.be_gas_prices.providers.base import ExtractorError, SupplierExtractor
from tests.local_https import (
    cut_short_head,
    device,
    https_site,
    malformed_status_line,
    raw_site,
)


def _app(handler: Any, path: str = "/") -> web.Application:
    app = web.Application()
    app.router.add_get(path, handler)
    return app


async def test_a_page_in_another_charset_is_read_not_raised(
    socket_enabled: None, tmp_path: Path
) -> None:
    """A maintenance page in Latin-1 sent without a charset: the decode
    must not escape as anything but text the parser then refuses."""

    async def page(request: web.Request) -> web.Response:
        return web.Response(
            body="Maintenance planifiée".encode("latin-1"), content_type="text/html"
        )

    async with https_site(_app(page), tmp_path) as site:
        text = await fetch_text(site.session, site.url("/"))
    assert text.startswith("Maintenance planifi")


# What the sites of Sparki, Trevion and the CWaPE sent GitHub's machines at
# Amazon in December 2026 under HTTP 200, cut to its outline.
_BOT_CHECK = """<!DOCTYPE html>
<html lang="en">
<head>
  <script nonce="a">setTimeout(function(){ window.location.reload(); }, 5000);</script>
  <link rel="icon" href="data:,">
  <title>One moment, please...</title>
</head>
<body>
  <svg xmlns:xlink="http://www.w3.org/1999/xlink"><use xlink:href="#path-1"></use></svg>
  <div id="text">Please wait while your request is being verified...</div>
</body>
</html>
"""


async def test_a_bot_check_in_place_of_a_page_is_a_site_not_answering(
    socket_enabled: None, tmp_path: Path
) -> None:
    """Read as the listing, it would be one that names no card. The page is
    asked for again, and no memo keeps the check in its place."""
    listing = '<html><a href="/gas.pdf">Gas</a></html>'
    answers = iter([_BOT_CHECK, listing])

    async def page(request: web.Request) -> web.Response:
        return web.Response(text=next(answers), content_type="text/html")

    async with https_site(_app(page), tmp_path) as site:
        with _pdf.memoise_text_fetches({}):
            with pytest.raises(ExtractorError, match=r"such as a bot check$") as err:
                await fetch_text(site.session, site.url("/"))
            assert await fetch_text(site.session, site.url("/")) == listing
    assert is_transient_fetch_error(str(err.value))


@pytest.mark.parametrize(
    ("body", "ending"),
    [
        ("<html><script>window.location.reload();</script>", "such as a bot check"),
        ("<html><script>location.reload (true)</script>", "such as a bot check"),
        ('<html><meta http-equiv="Refresh" content="5">', "such as a bot check"),
        (
            "<html><title>Request Rejected</title>The requested URL was rejected."
            "<a href='javascript:history.back();'>[Go Back]</a></html>",
            _pdf.TURNED_AWAY,
        ),
        ("<html><h1>403 Forbidden</h1></html>", _pdf.TURNED_AWAY),
        ("<html><p>Maintenance planifiée, please reload</p>", _pdf.TURNED_AWAY),
    ],
)
async def test_a_page_that_reloads_itself_is_told_from_a_refusal(body: str, ending: str) -> None:
    """Both read as a site not answering, but only the live check is to file
    the second."""
    with pytest.raises(ExtractorError) as err:
        await fetch_text(_answering(body), "https://site.test/")
    assert str(err.value).endswith(ending)
    assert is_transient_fetch_error(str(err.value))


def _answering(body: str) -> Any:
    """A session whose every address answers ``body`` under HTTP 200."""

    async def chunks(_size: int) -> AsyncIterator[bytes]:
        yield body.encode()

    resp = MagicMock(status=200, headers={"Content-Type": "text/html"}, content_length=None)
    resp.content.iter_chunked = chunks
    resp.__aenter__.return_value = resp
    session = MagicMock()
    session.get.return_value = session.head.return_value = resp
    return session


@pytest.mark.parametrize(
    "extractor",
    [extractor for extractor in all_extractors() if extractor.id != SUPPLIER_CUSTOM],
    ids=lambda extractor: extractor.id,
)
async def test_no_supplier_s_layout_is_blamed_for_a_bot_check(
    extractor: SupplierExtractor,
) -> None:
    """Its site did not answer or, for a card asked for at its own address,
    has no card there."""
    session = _answering(_BOT_CHECK)
    contract = next(contract for contract in extractor.contracts if contract.withdrawn is None)
    calls: list[Awaitable[Any]] = [extractor.fetch(session, contract.id, min(contract.regions))]
    if extractor.fetch_index is not None:
        calls.append(extractor.fetch_index(session))
    for call in calls:
        with pytest.raises(ExtractorError) as err:
            await call
        message = str(err.value)
        assert is_transient_fetch_error(message) or is_missing_card_error(message), message


@pytest.mark.parametrize(
    "body",
    [
        '<!DOCTYPE html><a href="/gas.pdf">',
        "\r\n<HTML><A HREF = gas.pdf>",
        "<html><script src='https://cdn.test/app.js'></script>",
        # A supplier that moved is for its reader to refuse.
        '<html><p>Nous avons déménagé : <a href="https://elsewhere.test/">ici</a></p>',
        '<html><meta http-equiv="refresh" content="0; URL=\'https://elsewhere.test/\'">',
        # No web page: an API's answer, a script, a sitemap, text.
        '{"cards": []}',
        "!function(){}();",
        '<?xml version="1.0"?><urlset><url><loc>https://card.test/</loc></url></urlset>',
        "",
    ],
)
def test_a_page_with_an_address_or_no_web_page_is_read(body: str) -> None:
    assert not _pdf._links_nowhere(body)


@pytest.mark.parametrize(
    "body",
    [
        "\r\n<html><p>Maintenance planifiée</p>",
        '<html><meta http-equiv="refresh" content="5">',
        '<!doctype html><a href="">x</a><a href="#top">x</a><a name=src>',
        '<HTML><IMG SRC = "DATA:image/png;base64,AA=="><div data-hrefs="/a">',
        "<html><a href='javascript:history.back();'>x</a><script>var pageurl = '/x'</script>",
    ],
)
def test_blanks_fragments_and_what_is_written_out_are_no_address(body: str) -> None:
    assert _pdf._links_nowhere(body)


# 1 MiB of what the pattern could go over again and again.
_NO_ADDRESS = {
    "href": "href" * (1 << 18),
    "href and blanks": "href" + " " * (1 << 20),
    "href= and blanks": "href=" + " " * (1 << 20),
    "many of them": ("href=" + " " * 1000 + "#") * (1 << 10),
    "empty": 'src="" ' * (1 << 17),
    "tags": "<p>x</p>" * (1 << 17),
}


@pytest.mark.parametrize("shape", sorted(_NO_ADDRESS))
def test_a_page_is_searched_for_an_address_in_time_linear_in_it(shape: str) -> None:
    started = time.monotonic()
    assert _pdf._links_nowhere("<html>" + _NO_ADDRESS[shape])
    assert time.monotonic() - started < 1.0, shape


_PUNYCODE_BOMB = b"-" + b"a" * 200_000


async def test_a_charset_off_the_list_is_read_as_utf8(socket_enabled: None, tmp_path: Path) -> None:
    """200 kB that name punycode, whose decoder takes seconds on them: the
    decode runs on the event loop, so the codec a server names is not
    trusted. Read as punycode they would be other text."""

    async def page(request: web.Request) -> web.Response:
        return web.Response(
            body=_PUNYCODE_BOMB, headers={"Content-Type": "text/html; charset=punycode"}
        )

    async with https_site(_app(page), tmp_path) as site:
        text = await fetch_text(site.session, site.url("/"))
    assert text == _PUNYCODE_BOMB.decode("ascii")


def test_a_body_that_names_punycode_decodes_in_well_under_a_second() -> None:
    start = time.monotonic()
    _PUNYCODE_BOMB.decode(_pdf._charset("text/html; charset=punycode"), errors="replace")
    assert time.monotonic() - start < 0.5


@pytest.mark.parametrize(
    ("declared", "body", "text"),
    [
        # Justel's page, which declares it.
        ("ISO-8859-1", "planifiée".encode("latin-1"), "planifiée"),
        ("windows-1252", "5 €".encode("cp1252"), "5 €"),
        ("US-ASCII", b"5 EUR", "5 EUR"),
        ("UTF8", "planifiée".encode(), "planifiée"),
        (None, "planifiée".encode(), "planifiée"),
        # Unknown to Python, or a codec off the list: UTF-8.
        ("utf8mb4", "planifiée".encode(), "planifiée"),
        ("idna", "planifiée".encode(), "planifiée"),
        ("utf-16", "planifiée".encode(), "planifiée"),
    ],
)
def test_a_declared_charset_is_read_in_its_codec_when_listed(
    declared: str | None, body: bytes, text: str
) -> None:
    header = "text/html" if declared is None else f"text/html; charset={declared}"
    assert body.decode(_pdf._charset(header), errors="replace") == text


@pytest.mark.parametrize(
    ("header", "codec"),
    [
        ('text/html;charset="ISO-8859-1"', "iso8859-1"),
        ("text/html; Charset = utf-8; x=1", "utf-8"),
        ("", "utf-8"),
        # aiohttp's own reading raised on these two.
        ("text/html; charset=latin-1; x*", "iso8859-1"),
        ("text/html; charset=utf\0-8", "utf-8"),
        # And took seconds on these.
        ("text/html" + ";" * 8000, "utf-8"),
        ("text/html" + "; charset " * 8000, "utf-8"),
    ],
)
def test_a_content_type_is_read_whatever_it_holds(header: str, codec: str) -> None:
    started = time.process_time()
    assert _pdf._charset(header) == codec
    assert time.process_time() - started < 0.1


async def test_a_content_type_aiohttp_cannot_read_does_not_raise(
    socket_enabled: None, tmp_path: Path
) -> None:
    async def page(request: web.Request) -> web.Response:
        return web.Response(body=b"text", headers={"Content-Type": "text/html; charset=utf-8; x*"})

    async with https_site(_app(page), tmp_path) as site:
        assert await fetch_text(site.session, site.url("/")) == "text"


async def _streamed(request: web.Request) -> web.StreamResponse:
    """A body sent in chunks with no Content-Length, as a chunked answer is."""
    resp = web.StreamResponse()
    resp.content_type = "application/pdf"
    await resp.prepare(request)
    await resp.write(b"%PDF-1.7\n")
    for _ in range(8):
        await resp.write(b" " * 1024)
    await resp.write_eof()
    return resp


@pytest.mark.parametrize(
    ("fetch", "cap"), [(fetch_text, "MAX_TEXT_BYTES"), (fetch_pdf_bytes, "MAX_RESPONSE_BYTES")]
)
async def test_a_body_past_the_cap_is_refused_as_it_streams(
    socket_enabled: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fetch: Any, cap: str
) -> None:
    monkeypatch.setattr(_pdf, cap, 4096)
    async with https_site(_app(_streamed), tmp_path) as site:
        with pytest.raises(ExtractorError, match="more than 4096 bytes"):
            await fetch(site.session, site.url("/"))


async def test_a_body_declared_past_the_cap_is_refused_unread(
    socket_enabled: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(_pdf, "MAX_RESPONSE_BYTES", 4096)

    async def large(request: web.Request) -> web.Response:
        return web.Response(body=b"%PDF" + b" " * 8192, content_type="application/pdf")

    async with https_site(_app(large), tmp_path) as site:
        with pytest.raises(ExtractorError, match="declared 8196 bytes"):
            await fetch_pdf_bytes(site.session, site.url("/"))


def test_a_text_is_held_to_a_tighter_cap_than_a_card() -> None:
    assert _pdf.MAX_TEXT_BYTES < _pdf.MAX_RESPONSE_BYTES


async def test_a_caller_sizes_the_cap_of_its_own_text(socket_enabled: None, tmp_path: Path) -> None:
    async with https_site(_app(_streamed), tmp_path) as site:
        with pytest.raises(ExtractorError, match="more than 4096 bytes"):
            await fetch_text(site.session, site.url("/"), limit=4096)
        assert len(await fetch_text(site.session, site.url("/"), limit=9 + 8 * 1024)) == 9 + 8192


# The readers of the pages that hold a link, a heading or a name per card.
_LISTING_READERS: dict[str, Callable[[Any], Awaitable[Any]]] = {
    "energy together's products": lambda session: energy_together.fetch(
        session, "hoa_energy_nova", REGION_FLANDERS
    ),
    "energy together's history": lambda session: energy_together._read_month(
        session, energy_together._CONTRACTS_BY_ID["hoa_energy_nova"], date(2026, 11, 1)
    ),
    "brusol's page": lambda session: energyvision.fetch(
        session, "energyvision_gas", REGION_BRUSSELS
    ),
    "energyvision's indices": energyvision.fetch_index,
    "trevion's listing": lambda session: trevion.fetch(
        session, "trevion_gas_flex", REGION_FLANDERS
    ),
    "trevion's pages": lambda session: trevion._cards_back_to(session, date(2026, 11, 1)),
    "octa+'s archive": lambda session: octaplus._archive_name(
        session, octaplus._CONTRACTS_BY_ID["octaplus_boostflex"], "WL", date(2026, 11, 1)
    ),
}


# The readers of the pages that hold a table row per month of an index.
_INDEX_PAGE_READERS: dict[str, Callable[[Any], Awaitable[Any]]] = {
    "engie's indices": engie.fetch_index,
    "frank's indices": frank.fetch_index,
    "frank's products, off the same page": frank.discover,
    "mega's indices": mega.fetch_index,
}


@pytest.mark.parametrize(
    ("read", "size"),
    [
        *(pytest.param(r, _pdf.MAX_LISTING_BYTES, id=k) for k, r in _LISTING_READERS.items()),
        *(pytest.param(r, _pdf.MAX_INDEX_PAGE_BYTES, id=k) for k, r in _INDEX_PAGE_READERS.items()),
    ],
)
async def test_a_page_read_piece_by_piece_is_held_to_a_tighter_cap(
    monkeypatch: pytest.MonkeyPatch, read: Callable[[Any], Awaitable[Any]], size: int
) -> None:
    """8 MiB of links, headings, names or rows stalled the event loop for 3
    to 8 s on a Raspberry Pi. A page of the cap is read, and one a byte
    longer is refused by the request itself."""

    @asynccontextmanager
    async def answer(*_args: Any, **_kwargs: Any) -> AsyncIterator[Any]:
        async def chunks(_size: int) -> AsyncIterator[bytes]:
            yield b" " * size

        resp = MagicMock(status=200, content_length=None, headers={})
        resp.content.iter_chunked = chunks
        yield resp

    monkeypatch.setattr(_pdf, "checked_request", answer)
    # Brusol's page linking no card sends its reader to the site's folders.
    monkeypatch.setattr(energyvision, "fetch_for_month", AsyncMock(return_value=None))
    refusal = f"more than {size} bytes"
    try:
        await read(MagicMock())
    except ExtractorError as err:
        assert refusal not in str(err)
    size += 1
    with pytest.raises(ExtractorError, match=refusal):
        await read(MagicMock())


# 100 kB, under every cap: the JSON decoder gives up on its depth with a
# RecursionError, which is no ValueError.
_NESTED = "[" * 100_000


@pytest.mark.parametrize(
    ("body", "says"),
    [
        # Rows are a few kB. A larger one is refused as it streams, before
        # json.loads would hold the event loop on it.
        ("[" + "{}, " * 100_000 + "{}]", r"declared 400004 bytes \(limit 262144\)"),
        (_NESTED, "2026-11.json"),
        ("<!DOCTYPE html><title>Back soon</title>", "Expecting value"),
        ("", "Expecting value"),
        ('{"schema": 21, "supplier": "acme", "contr', "Unterminated string"),
        ("null", "2026-11.json: it holds no card$"),
        ('{"message": "Not now"}', "2026-11.json: it holds no card$"),
    ],
    ids=["too large", "too deep", "a page", "empty", "cut short", "null", "another document"],
)
async def test_an_archive_answer_that_is_no_row_is_not_an_absent_month(
    socket_enabled: None,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    body: str,
    says: str,
) -> None:
    """It was taken for a month the archive does not hold, not asked again
    for a day: a new entry was priced on another month's card meanwhile.
    Asked again at every tick, it is told once."""
    monkeypatch.setattr(month_cards, "_NO_ROW_TOLD", set())

    async def row(request: web.Request) -> web.Response:
        return web.Response(text=body, content_type="application/json")

    app = web.Application()
    app.router.add_get("/rows/{tail:.*}", row)
    async with https_site(app, tmp_path) as site:
        for _tick in range(3):
            with pytest.raises(month_cards.NoArchivedRow, match=says) as raised:
                await _archived_row(site.session, site.url("/card"))
    assert "[[[" not in str(raised.value)
    (told,) = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "2026-11.json not read" in told.getMessage()


@pytest.mark.parametrize(
    ("status", "body"),
    [(404, "404: Not Found"), (200, '{"schema": 9999}'), (200, '{"schema": "x"}')],
    ids=["none", "another release's", "damaged"],
)
async def test_a_month_the_archive_has_no_readable_row_of_is_absent(
    socket_enabled: None, tmp_path: Path, status: int, body: str
) -> None:
    async def row(request: web.Request) -> web.Response:
        return web.Response(text=body, status=status)

    app = web.Application()
    app.router.add_get("/rows/{tail:.*}", row)
    async with https_site(app, tmp_path) as site:
        assert await _archived_row(site.session, site.url("/card")) is None


def test_json_nested_past_the_decoder_s_depth_is_an_extractor_error() -> None:
    with pytest.raises(ExtractorError, match=r"^Acme: product list is not JSON: ") as raised:
        parse_json(_NESTED, "Acme: product list")
    assert len(str(raised.value)) < 200


async def test_an_archive_table_past_its_cap_is_not_held(
    socket_enabled: None, tmp_path: Path
) -> None:
    """vat.json, law.json and network.json are tens of kB at most."""
    table = {
        "residential": {
            f"{year}-{month:02d}": 0.06 for year in range(2025, 2027) for month in range(1, 13)
        }
    }

    async def answer(request: web.Request) -> web.Response:
        return web.Response(
            text=json.dumps(table) + " " * (1024 * 1024), content_type="application/json"
        )

    held: list[Any] = []
    async with https_site(_app(answer, "/vat.json"), tmp_path) as site:
        reader = ArchiveTable(site.url("/vat.json"), held.append)
        await reader.ensure(site.session)
    assert held == []
    assert reader.failed_at is not None


async def test_a_body_under_the_cap_is_read_whole(socket_enabled: None, tmp_path: Path) -> None:
    async with https_site(_app(_streamed), tmp_path) as site:
        payload = await fetch_pdf_bytes(site.session, site.url("/"))
    assert payload.startswith(b"%PDF-1.7") and len(payload) == 9 + 8 * 1024


@pytest.mark.parametrize(
    "fetch",
    [fetch_text, fetch_bytes, fetch_pdf_bytes, head_or_raise, head_freshness_key],
)
@pytest.mark.parametrize(
    "where",
    [
        "{device}/card",
        "https://127.0.0.1:{port}/card",
        "https://[::ffff:127.0.0.1]:{port}/card",
        "https://localhost:{port}/card",
        # The resolver reads a host only up to a NUL.
        "https://127.0.0.1\x00x:{port}/card",
    ],
)
async def test_an_address_off_https_or_on_the_household_network_is_never_asked(
    socket_enabled: None, tmp_path: Path, fetch: Any, where: str
) -> None:
    """A link read off a page that names a plain http address, or an https
    one only the Home Assistant host can reach."""
    async with device() as lan, https_site(_app(_streamed, "/card"), tmp_path) as site:
        url = where.format(device=lan.url, port=site.port)
        try:
            answer = await fetch(site.session, url)
        except ExtractorError as err:
            assert str(err).startswith(f"refusing {_messages.shown_url(url)}: not a")
        else:
            # The probe, which answers None for what it cannot read.
            assert answer is None
    assert lan.asked == []
    assert site.asked == []


@pytest.mark.parametrize(
    "host", ["127.0.0.1\x00x", "store.test\x00", "sto\x01re.test", "store.test\x7f"]
)
def test_a_host_holding_a_control_character_is_refused(host: str) -> None:
    """The resolver reads a host only up to a NUL, and inet_aton raised on
    the NUL where the check reads an address, so 127.0.0.1 and a NUL were
    asked."""
    assert _pdf._refusal(_pdf.URL(f"https://{host}/card")) == "not a valid host"


@pytest.mark.parametrize("login", ["admin:hunter2", "admin", ":hunter2"])
async def test_an_address_carrying_a_login_is_never_asked(
    socket_enabled: None, tmp_path: Path, login: str
) -> None:
    """aiohttp sends the user and password of an address as an Authorization
    header. Neither a link read off a page nor a redirect gets to write one."""
    app = _redirecting(f"https://{login}@store.test:{{port}}/assets")
    async with https_site(app, tmp_path) as site:
        direct = f"https://{login}@card.test:{site.port}/assets"
        with pytest.raises(ExtractorError, match=r"^refusing .*: an address carrying credentials$"):
            await fetch_text(site.session, direct)
        assert site.asked == []
        with pytest.raises(ExtractorError, match="refusing to follow it") as err:
            await fetch_text(site.session, site.url("/card"))
    assert site.asked == ["GET /card"]
    assert str(err.value).endswith("the target is an address carrying credentials")
    assert login not in str(err.value)


@pytest.mark.parametrize(
    ("url", "on"),
    [
        ("https://www.brusol.be/sites/default/files/x.pdf", True),
        # A path on Brusol's site, however it is spelt.
        ("https://www.brusol.be//www.example.com/x.pdf", True),
        ("https://www.brusol.be", False),
        ("https://www.brusol.be.example.com/x.pdf", False),
        ("https://www.brusol.be@example.com/x.pdf", False),
        ("https://www.brusol.be\\@example.com/x.pdf", False),
        ("https://www.brusol.be:8443/x.pdf", False),
        ("http://www.brusol.be/x.pdf", False),
        ("//www.brusol.be/x.pdf", False),
    ],
)
def test_a_link_is_on_a_site_by_its_scheme_host_and_port(url: str, on: bool) -> None:
    assert _pdf.on_site(url, "https://www.brusol.be") is on


_ADMIN = "/cgi-bin/reboot?confirm=1"
_CARD = b"%PDF-1.7\n"


def _redirecting(target: str, status: int = 302) -> web.Application:
    """A site whose /card, and every address under /rows/, redirects to
    ``target``, where "{port}" is the site's own port."""

    async def card(request: web.Request) -> web.Response:
        port = request.url.port
        return web.Response(status=status, headers={"Location": target.format(port=port)})

    app = web.Application()
    app.router.add_route("*", "/card", card)
    app.router.add_route("*", "/rows/{tail:.*}", card)
    return app


async def _archived_row(session: aiohttp.ClientSession, url: str) -> Any:
    """The card archive's row read through month_cards, the archive's address
    being ``url``."""
    with patch.object(month_cards, "CARD_ARCHIVE_URL", url.removesuffix("/card") + "/rows"):
        return await month_cards.fetch_archived_row(session, "acme", "fix", "wallonia", "2026-11")


def _server_sends_nul() -> bool:
    """Whether this aiohttp's server writes a header holding a NUL: 3.14
    refuses to, so a redirect carrying one cannot be served here, and the
    refusal of such a host is held by its own test."""
    try:
        from aiohttp.http_writer import _safe_header
    except ImportError:
        return False
    try:
        _safe_header("https://127.0.0.1\x00x/")
    except ValueError:
        return False
    return True


@pytest.mark.parametrize(
    "target",
    [
        "{device}" + _ADMIN,
        "https://127.0.0.1:{port}" + _ADMIN,
        "https://[::ffff:127.0.0.1]:{port}" + _ADMIN,
        "https://0x7f000001:{port}" + _ADMIN,
        "https://localhost:{port}" + _ADMIN,
        pytest.param(
            "https://127.0.0.1\x00x:{port}" + _ADMIN,
            marks=pytest.mark.skipif(
                not _server_sends_nul(), reason="this aiohttp's server sends no NUL in a header"
            ),
        ),
        "https://169.254.169.254/latest/meta-data/",
        "https://[fe80::1]/",
        "//10.0.0.1/admin",
        "https://[1:2:3]/admin",
    ],
)
async def test_a_redirect_is_checked_before_it_is_followed(
    socket_enabled: None, tmp_path: Path, target: str
) -> None:
    """A site that answers with a redirect to an address only the Home
    Assistant host can reach: the address is never asked, and does not
    reach the error the user is shown. One that is no address raised a bare
    ValueError, which failed the whole tick where the law was asked for."""
    async with device() as lan:
        app = _redirecting(target.replace("{device}", lan.url))
        async with https_site(app, tmp_path) as site:
            with pytest.raises(ExtractorError, match="refusing to follow it") as err:
                await fetch_text(site.session, site.url("/card"))
    assert lan.asked == []
    assert site.asked == ["GET /card"]
    assert "reboot" not in str(err.value)
    assert "127.0.0.1" not in str(err.value)


@pytest.mark.parametrize(
    "fetch",
    [fetch_text, fetch_bytes, fetch_pdf_bytes, head_or_raise, head_freshness_key, _archived_row],
)
async def test_every_fetch_checks_a_redirect_before_following_it(
    socket_enabled: None, tmp_path: Path, fetch: Any
) -> None:
    async with device() as lan, https_site(_redirecting(lan.url + _ADMIN), tmp_path) as site:
        try:
            answer = await fetch(site.session, site.url("/card"))
        except (ExtractorError, month_cards.ArchiveUnavailable) as err:
            assert "refusing to follow it" in str(err)
        else:
            # The one that answers None for what it cannot read.
            assert answer is None
    assert lan.asked == []
    assert len(site.asked) == 1


async def test_a_redirect_over_https_to_another_site_is_followed(
    socket_enabled: None, tmp_path: Path
) -> None:
    """energie.be's document key answers with its storage on another host,
    and TotalEnergies' index publication with its CDN. A relative address
    is the answering site's, and the query goes with the first request
    only, as aiohttp sends them."""

    async def start(request: web.Request) -> web.Response:
        port = request.url.port
        raise web.HTTPFound(f"https://store.test:{port}/assets/key")

    async def key(request: web.Request) -> web.Response:
        raise web.HTTPSeeOther("/assets/card.pdf")

    async def card(request: web.Request) -> web.Response:
        return web.Response(body=_CARD, headers={"Last-Modified": "Thu, 05 Nov 2026 08:00:00 GMT"})

    app = web.Application()
    app.router.add_get("/document", start)
    app.router.add_get("/assets/key", key)
    app.router.add_get("/assets/card.pdf", card)
    async with https_site(app, tmp_path) as site:
        url = site.url("/document")
        assert await fetch_pdf_bytes(site.session, url) == _CARD
        assert await fetch_text(site.session, url, params={"key": "Indexation"}) == "%PDF-1.7\n"
        assert await head_or_raise(site.session, url) == "Thu, 05 Nov 2026 08:00:00 GMT"
    assert site.asked == [
        *("GET /document", "GET /assets/key", "GET /assets/card.pdf"),
        *("GET /document?key=Indexation", "GET /assets/key", "GET /assets/card.pdf"),
        *("HEAD /document", "HEAD /assets/key", "HEAD /assets/card.pdf"),
    ]


@pytest.mark.parametrize("headers", [{}, {"Location": ""}])
async def test_a_redirect_without_a_target_is_the_answer(
    socket_enabled: None, tmp_path: Path, headers: dict[str, str]
) -> None:
    """As aiohttp has it: a redirect status with no Location, or an empty one,
    is handed over as the answer."""

    async def moved(request: web.Request) -> web.Response:
        return web.Response(status=302, headers=headers, text="moved")

    app = web.Application()
    app.router.add_get("/card", moved)
    async with https_site(app, tmp_path) as site:
        assert await fetch_text(site.session, site.url("/card")) == "moved"
    assert site.asked == ["GET /card"]


async def test_a_redirect_loop_is_a_network_error(socket_enabled: None, tmp_path: Path) -> None:
    async with https_site(_redirecting("/card"), tmp_path) as site:
        with pytest.raises(ExtractorError, match=r"^network error fetching") as err:
            await fetch_text(site.session, site.url("/card"))
    assert is_transient_fetch_error(str(err.value))
    assert len(site.asked) == _pdf.MAX_REDIRECTS + 1


async def test_the_timeout_covers_every_redirect(socket_enabled: None, tmp_path: Path) -> None:
    """Three hops of 0,4 s each are past a total of one second, though no
    single one is."""

    async def hop(request: web.Request) -> web.Response:
        await asyncio.sleep(0.4)
        step = int(request.match_info["step"])
        if step == 3:
            return web.Response(text="end")
        raise web.HTTPFound(f"/hop/{step + 1}")

    app = web.Application()
    app.router.add_get("/hop/{step}", hop)
    async with https_site(app, tmp_path) as site:
        with pytest.raises(ExtractorError, match=r"^network error fetching .*TimeoutError"):
            await fetch_text(site.session, site.url("/hop/0"), timeout=1)
    assert len(site.asked) <= 3


async def test_a_head_tells_a_name_not_there_from_a_site_that_is_down(
    socket_enabled: None, tmp_path: Path
) -> None:
    async def card(request: web.Request) -> web.Response:
        return web.Response(
            body=b"%PDF", headers={"Last-Modified": "Thu, 01 Oct 2026 07:34:44 GMT"}
        )

    async def busy(request: web.Request) -> web.Response:
        return web.Response(status=503)

    app = web.Application()
    app.router.add_get("/card.pdf", card)
    app.router.add_get("/busy.pdf", busy)
    async with https_site(app, tmp_path) as site:
        url = site.url("/card.pdf")
        assert await head_or_raise(site.session, url) == "Thu, 01 Oct 2026 07:34:44 GMT"
        with pytest.raises(ExtractorError) as missing:
            await head_or_raise(site.session, site.url("/card_0.pdf"))
        with pytest.raises(ExtractorError) as down:
            await head_or_raise(site.session, site.url("/busy.pdf"))
        # Nothing listens on port 1: the site is down.
        with pytest.raises(ExtractorError) as gone:
            await head_or_raise(site.session, "https://card.test:1/card.pdf")
    assert is_missing_card_error(str(missing.value))
    assert not is_transient_fetch_error(str(missing.value))
    assert is_transient_fetch_error(str(down.value))
    assert not is_missing_card_error(str(down.value))
    assert str(gone.value).startswith("network error fetching")


@pytest.mark.parametrize(
    "page", [b"<!DOCTYPE html><title>Admin</title>LAN-DEVICE-SECRET", b"\r\n  <html>SECRET"]
)
async def test_a_web_page_in_a_cards_place_is_named_not_quoted(
    socket_enabled: None, tmp_path: Path, caplog: pytest.LogCaptureFixture, page: bytes
) -> None:
    """TotalEnergies answers a card it does not publish with a web page. What
    the page holds stays out of the message, which reaches the Repairs
    cards, the diagnostics and a sensor's attributes: only the debug log
    has it."""

    async def card(request: web.Request) -> web.Response:
        return web.Response(body=page, content_type="text/html")

    caplog.set_level(logging.DEBUG, logger=_pdf.__name__)
    async with https_site(_app(card, "/card.pdf"), tmp_path) as site:
        url = site.url("/card.pdf")
        with pytest.raises(ExtractorError) as err:
            await fetch_pdf_bytes(site.session, url)
    assert str(err.value) == f"expected a PDF at {url}, got a web page"
    assert is_missing_card_error(str(err.value))
    assert "SECRET" in caplog.text


async def test_a_payload_that_is_no_card_is_named_by_its_size(
    socket_enabled: None, tmp_path: Path
) -> None:
    answer = json.dumps({"error": "![x](https://example.com/i.png)"})

    async def card(request: web.Request) -> web.Response:
        return web.Response(text=answer, content_type="application/json")

    async with https_site(_app(card, "/card.pdf"), tmp_path) as site:
        url = site.url("/card.pdf")
        with pytest.raises(ExtractorError) as err:
            await fetch_pdf_bytes(site.session, url)
    assert str(err.value) == f"expected a PDF at {url}, got {len(answer)} bytes of something else"
    assert not is_missing_card_error(str(err.value))
    assert not is_transient_fetch_error(str(err.value))


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("PublicAccessNotPermitted", "storage error fetching {url}: PublicAccessNotPermitted"),
        # Markup is no code: the document is not quoted, and stands as a
        # page in the card's place, as any markup there does.
        ("![x](https://example.com/i.png)", "expected a PDF at {url}, got a web page"),
    ],
)
async def test_a_storage_error_is_named_by_its_code_alone(
    socket_enabled: None, tmp_path: Path, code: str, message: str
) -> None:
    """Luminus's storage answered every card with such a document from
    10 August 2026, under a 200."""
    document = f'<?xml version="1.0" encoding="utf-8"?><Error><Code>{code}</Code></Error>'

    async def card(request: web.Request) -> web.Response:
        return web.Response(text=document, content_type="application/xml")

    async with https_site(_app(card, "/card.pdf"), tmp_path) as site:
        url = site.url("/card.pdf")
        with pytest.raises(ExtractorError) as err:
            await fetch_pdf_bytes(site.session, url)
    assert str(err.value) == message.format(url=url)


def test_a_payload_of_blanks_is_told_from_its_first_kilobyte() -> None:
    """What a payload is gets decided on the event loop. On 64 MiB of blanks
    the storage error pattern skipped them all, then gave them back one by
    one: 6 s on a Raspberry Pi. The document itself, behind a BOM and blank
    lines, is still read."""
    blanks = b" " * _pdf.MAX_RESPONSE_BYTES
    document = b"\xef\xbb\xbf\r\n<?xml version='1.0'?>\n<Error><Code>AccessDenied</Code>"
    for head, code in ((b"", None), (b"<?xml ?>", None), (document, "AccessDenied")):
        payload = head + blanks
        start = time.monotonic()
        assert _pdf._storage_error_code(payload) == code
        assert not _pdf.is_pdf_payload(payload)
        assert time.monotonic() - start < 0.5
    # A BOM after a blank line is no BOM.
    assert _pdf._storage_error_code(b"\n" + document) is None


async def test_an_address_in_a_message_is_escaped_and_cut(
    socket_enabled: None, tmp_path: Path
) -> None:
    """A link a page gave, markup and all, a few kB long."""
    async with https_site(web.Application(), tmp_path) as site:
        url = site.url("/files/![x](https://example.com/i.png)<img src=x>" + "a" * 4000)
        with pytest.raises(ExtractorError, match=r"^HTTP 404 fetching ") as err:
            await fetch_text(site.session, url)
    message = str(err.value)
    assert not {"[", "]", "<", ">"} & set(message)
    assert len(message) == len("HTTP 404 fetching ") + _messages._SHOWN + len("...")


@pytest.mark.parametrize("fetch", [fetch_text, fetch_bytes, head_or_raise])
@pytest.mark.parametrize(
    ("answer", "named"),
    [
        (malformed_status_line, "ClientResponseError 400"),
        (cut_short_head, "ServerDisconnectedError"),
    ],
)
async def test_a_malformed_answer_keeps_its_text_out_of_the_message(
    socket_enabled: None, tmp_path: Path, fetch: Any, answer: Any, named: str
) -> None:
    """aiohttp's error for a status line it cannot parse quotes the whole
    chunk the server sent, 60 kB of a host's choosing in last_error and the
    log, and a head cut short its reason phrase and headers. The message
    names the error, and its status, alone."""
    async with raw_site(answer, tmp_path) as site:
        url = site.url("/card.pdf")
        with pytest.raises(ExtractorError, match=r"^network error fetching ") as err:
            await fetch(site.session, url)
    assert str(err.value) == f"network error fetching {url}: {named}"
    assert is_transient_fetch_error(str(err.value))


def test_a_redirect_loop_is_named_without_a_status() -> None:
    """TooManyRedirects carries no status of its own: aiohttp leaves it at
    0, which the message would show as if a server had answered it."""
    info = aiohttp.RequestInfo(URL("https://x.test/a"), "GET", CIMultiDictProxy(CIMultiDict()))
    assert _messages.error_text(aiohttp.TooManyRedirects(info, ())) == "TooManyRedirects"
    # aiohttp's own parser, without its C extensions, quotes a malformed
    # chunk of the body in its ClientPayloadError.
    payload = aiohttp.ClientPayloadError("400, message: ZZ ![pixel](https://example.com/p.png)")
    assert _messages.error_text(payload) == "ClientPayloadError"
    error = aiohttp.ClientResponseError(info, (), status=400)
    assert _messages.error_text(error) == "ClientResponseError 400"


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        (
            "https://totalenergies.be/fr/files/Historique-valeurs-param%C3%A8tres-gaz.pdf",
            "https://totalenergies.be/fr/files/Historique-valeurs-param%C3%A8tres-gaz.pdf",
        ),
        ("https://www.energie.be/api/v1/data/document?key=Indexation", None),
        ("https://cdn.elegant.be/Current/Flex Gas_Residential.pdf", None),
        ("https://x.be/a`b`<i>[c](d)", "https://x.be/a%60b%60%3Ci%3E%5Bc%5D(d)"),
        # What JSON makes of an escaped half of a surrogate pair.
        ("https://x.be/ORES \ud83d.xlsx", "https://x.be/ORES%20?.xlsx"),
    ],
)
def test_an_address_is_quoted_as_a_url_holds_it(url: str, shown: str | None) -> None:
    assert _messages.shown_url(url) == (shown or url.replace(" ", "%20"))


@pytest.mark.parametrize("length", [1, _messages._SHOWN - 1, _messages._SHOWN + 1])
def test_a_card_quoted_with_half_a_surrogate_pair_can_be_sent(length: int) -> None:
    """Home Assistant leaves a state that JSON refuses out of what it sends."""
    text = "\ud800".rjust(length, "x") + "\U0001f525é"
    assert _messages.error_text(ExtractorError(text)) == _messages.shown_text(text)
    shown = _messages.shown_text(text)
    assert "\ud800" not in shown
    assert json_bytes({"last_error": shown})
    assert _messages.shown_text("Tarief é\U0001f525") == "Tarief é\U0001f525"


async def _card_behind(prefix: bytes, folder: Path) -> bytes:
    async def card(request: web.Request) -> web.Response:
        return web.Response(body=prefix + b"%PDF-1.7\n", content_type="application/pdf")

    async with https_site(_app(card), folder) as site:
        return await fetch_pdf_bytes(site.session, site.url("/"))


@pytest.mark.parametrize("prefix", [b"", b"\xef\xbb\xbf", b"\r\n", b"\xef\xbb\xbf\n \t"])
async def test_a_pdf_behind_a_bom_or_blank_lines_is_read_from_its_signature(
    socket_enabled: None, tmp_path: Path, prefix: bytes
) -> None:
    assert await _card_behind(prefix, tmp_path) == b"%PDF-1.7\n"


async def test_a_bom_after_a_blank_line_is_no_bom(socket_enabled: None, tmp_path: Path) -> None:
    with pytest.raises(ExtractorError, match="expected a PDF"):
        await _card_behind(b"\n\xef\xbb\xbf", tmp_path)


async def test_an_unexpected_parser_error_is_logged_and_raised_cut(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A parser that trips over a page names what it read, as long as the
    page makes it: the warning and the message last_error keeps were the
    whole value, 66 kB of a supplier's markup on every failed tick."""

    async def parse() -> None:
        float("![x](https://evil.example/p.png)" * 2000)

    caplog.set_level(logging.WARNING)
    with pytest.raises(ExtractorError) as raised:
        await guarded("Frank", parse())
    assert len(str(raised.value)) < 600
    assert caplog.records
    assert all(record.exc_info is None for record in caplog.records)
    assert max(len(record.getMessage()) for record in caplog.records) < 600


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (KeyError("tier"), "Frank: KeyError: 'tier'"),
        (TimeoutError(), "Frank: TimeoutError"),
        (
            aiohttp.ClientResponseError(
                aiohttp.RequestInfo(
                    URL("https://x.test/a"), "GET", CIMultiDictProxy(CIMultiDict())
                ),
                (),
                status=400,
            ),
            "Frank: ClientResponseError 400",
        ),
    ],
)
async def test_an_unexpected_error_names_its_class_once(error: Exception, message: str) -> None:
    """error_text names some errors by their class already: the message
    does not name it twice."""

    async def parse() -> None:
        raise error

    with pytest.raises(ExtractorError) as raised:
        await guarded("Frank", parse())
    assert str(raised.value) == message
