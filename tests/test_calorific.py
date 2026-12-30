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

"""Reading Atrias's monthly calorific value files."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import certifi
import pytest
from aiohttp import web
from cryptography import x509
from cryptography.x509.oid import NameOID
from cryptography.x509.verification import PolicyBuilder, Store, VerificationError

from custom_components.be_gas_prices import calorific
from custom_components.be_gas_prices.calorific import CalorificError, Station, parse_gcv_file
from tests.local_https import client_context, device, https_site, malformed_status_line, raw_site

_FIXTURES = Path(__file__).parent / "fixtures" / "atrias"

# The August 2026 file's shape: a byte order mark, quoted decimal commas, a
# station out of use listed at zero.
_FILE = (
    "﻿GCVMonth,ARSName,ARSEanGSRN,GCVValue\r\n"
    '2026-08,GOS FLUVIUS - AALST,541454827090000155,"11,5192589960"\r\n'
    '2026-08,GOS FLUVIUS - GENT MANUPORT,541454827090000100,"0,0000000000"\r\n'
    "2026-08,GOS FLUVIUS - GENT,541454827090000087,\r\n"
)


def test_a_station_out_of_use_or_without_a_value_is_left_out() -> None:
    assert parse_gcv_file(_FILE.encode()) == {
        Station(ean="541454827090000155", name="GOS FLUVIUS - AALST"): pytest.approx(11.519258996)
    }


_AALST = Station(ean="541454827090000155", name="GOS FLUVIUS - AALST")


@pytest.mark.parametrize(
    "cell",
    [
        "n/a",
        "115.19",
        "1151925",
        '"115,19"',
        "1e1",
        "inf",
        "Infinity",
        "nan",
        "-11.5",
        "8.99",
        "13.01",
        pytest.param("9" * 400, id="400 digits"),
    ],
)
def test_a_station_whose_value_is_no_calorific_value_is_left_out(cell: str) -> None:
    """Refused by the row, not the file: the other stations keep their
    values, and no parser's ExtractorError escapes, which no caller of this
    catches. A value past the band a typed factor is held to would scale
    every bill, and an infinity was stored as null."""
    broken = _FILE + f"2026-08,GOS FLUVIUS - BEVEREN,541454827090000056,{cell}\r\n"
    assert parse_gcv_file(broken.encode()) == {_AALST: pytest.approx(11.519258996)}


@pytest.mark.parametrize(("cell", "value"), [("9", 9.0), ("13.0", 13.0), ('"10,0962"', 10.0962)])
def test_a_value_at_the_edge_of_the_band_is_kept(cell: str, value: float) -> None:
    beveren = Station(ean="541454827090000056", name="GOS FLUVIUS - BEVEREN")
    edge = _FILE + f"2026-08,GOS FLUVIUS - BEVEREN,541454827090000056,{cell}\r\n"
    assert parse_gcv_file(edge.encode())[beveren] == value


def test_a_row_longer_than_the_header_is_left_out() -> None:
    """A decimal comma no quotes hold splits the value over two cells, the
    first of which read as 11 kWh/m3."""
    split = _FILE + "2026-08,GOS FLUVIUS - BEVEREN,541454827090000056,11,5192589960\r\n"
    assert parse_gcv_file(split.encode()) == {_AALST: pytest.approx(11.519258996)}


def test_a_file_whose_every_value_is_refused_is_a_calorific_error() -> None:
    """In another unit, say: 41,5 MJ a cubic metre for every station."""
    file = (
        "GCVMonth,ARSName,ARSEanGSRN,GCVValue\r\n"
        '2026-08,GOS FLUVIUS - AALST,541454827090000155,"41,5"\r\n'
        '2026-08,GOS FLUVIUS - GENT,541454827090000087,"41,4"\r\n'
    )
    with pytest.raises(CalorificError, match="lists no station"):
        parse_gcv_file(file.encode())


def test_an_unknown_header_is_quoted_cut() -> None:
    """The header line is the file's own, 200 kB of it here, and the error
    reaches the warning log."""
    payload = ("ARSName," + ("A" * 1000 + ",") * 200 + "\r\nx\r\n").encode()
    with pytest.raises(CalorificError, match="unknown header") as err:
        parse_gcv_file(payload)
    assert len(str(err.value)) < 700


def test_a_file_that_is_no_csv_is_a_calorific_error() -> None:
    """A quote that never closes runs past the csv field limit."""
    payload = b'ARSName,ARSEanGSRN,GCVValue\n"X' + b"x" * 140_000 + b"\n"
    with pytest.raises(CalorificError, match="not CSV"):
        parse_gcv_file(payload)


async def test_a_month_file_past_the_cap_is_refused(
    socket_enabled: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A month's file is 4 kB. A larger one is refused as it streams rather
    than parsed, at about 1,6 s a MiB on a Raspberry Pi."""
    big = (_FILE + '2026-08,GOS X,541454827090000001,"11,1"\r\n' * 8000).encode()

    async def answer(request: web.Request) -> web.Response:
        return web.Response(body=big)

    app = web.Application()
    app.router.add_get("/download/{path:.+}", answer)
    async with https_site(app, tmp_path) as site:
        monkeypatch.setattr(calorific, "ATRIAS_API_URL", site.url(""))
        with pytest.raises(CalorificError, match=r"\(limit 262144\)"):
            await calorific.fetch_month(site.session, client_context(), "0123abcd", "x.txt")


async def test_a_month_file_is_parsed_off_the_event_loop(
    socket_enabled: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    threads: list[threading.Thread] = []
    parse = calorific.parse_gcv_file

    def parse_where(payload: bytes) -> dict[Station, float]:
        threads.append(threading.current_thread())
        return parse(payload)

    async def answer(request: web.Request) -> web.Response:
        return web.Response(body=_FILE.encode())

    app = web.Application()
    app.router.add_get("/download/{path:.+}", answer)
    monkeypatch.setattr(calorific, "parse_gcv_file", parse_where)
    async with https_site(app, tmp_path) as site:
        monkeypatch.setattr(calorific, "ATRIAS_API_URL", site.url(""))
        values = await calorific.fetch_month(site.session, client_context(), "0123abcd", "x.txt")
    assert values == {
        Station(ean="541454827090000155", name="GOS FLUVIUS - AALST"): pytest.approx(11.519258996)
    }
    assert threads and threads[0] is not threading.main_thread()


async def test_the_key_goes_in_a_header_and_stays_out_of_errors(
    socket_enabled: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """aiohttp puts the request URL in some of its error messages, too many
    redirects here, a connect timeout in the field."""
    key = "0123abcd"
    listing = [{"name": "2026", "children": [{"name": "GCV202608.txt", "url": "2026/GCV.txt"}]}]
    queries: list[str] = []

    async def folder_list(request: web.Request) -> web.Response:
        queries.append(request.query_string)
        if request.headers.get("subscription-key") != key:
            raise web.HTTPUnauthorized
        return web.json_response(listing)

    async def loop(request: web.Request) -> web.Response:
        queries.append(request.query_string)
        raise web.HTTPFound(request.rel_url)

    app = web.Application()
    app.router.add_get("/folder/list", folder_list)
    app.router.add_get("/download/{path:.+}", loop)
    async with https_site(app, tmp_path) as site:
        monkeypatch.setattr(calorific, "ATRIAS_API_URL", site.url(""))
        months = await calorific.list_months(site.session, client_context(), key)
        assert months == {"2026-08": "2026/GCV.txt"}
        with pytest.raises(CalorificError, match="network error fetching") as err:
            await calorific.fetch_month(site.session, client_context(), key, months["2026-08"])
    assert key not in str(err.value)
    assert queries and all(key not in query for query in queries)


async def test_a_path_holding_half_a_surrogate_pair_is_a_calorific_error(
    socket_enabled: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The list's JSON can escape one, and quoting it raised an error the
    refresh does not catch."""
    async with https_site(web.Application(), tmp_path) as site:
        monkeypatch.setattr(calorific, "ATRIAS_API_URL", site.url(""))
        with pytest.raises(CalorificError, match=r"^HTTP 404 fetching .*/2026%2F%3F\.txt$"):
            await calorific.fetch_month(
                site.session, client_context(), "0123abcd", "2026/\ud83d.txt"
            )


async def test_a_folder_list_nested_past_the_decoder_s_depth_is_a_calorific_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """100 kB of opening brackets, under the cap: the JSON decoder raises
    RecursionError on it, no ValueError, which failed the whole tick and
    the station step of the flow as an unexpected error."""
    monkeypatch.setattr(calorific, "_get", AsyncMock(return_value=b"[" * 100_000))
    with pytest.raises(CalorificError, match=r"^Atrias folder list is not what it was: ") as err:
        await calorific.list_months(AsyncMock(), client_context(), "0123abcd")
    assert len(str(err.value)) < 200


async def test_a_malformed_answer_from_atrias_keeps_its_text_out_of_the_error(
    socket_enabled: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """aiohttp quotes the whole chunk a status line it cannot parse came in,
    60 kB of a host's choosing: the error names aiohttp's error alone."""
    async with raw_site(malformed_status_line, tmp_path) as site:
        monkeypatch.setattr(calorific, "ATRIAS_API_URL", site.url(""))
        with pytest.raises(CalorificError, match=r"^network error fetching ") as err:
            await calorific.fetch_month(site.session, client_context(), "0123abcd", "x.txt")
        url = site.url("/download/x.txt")
    assert str(err.value) == f"network error fetching {url}: ClientResponseError 400"


async def test_a_redirect_from_atrias_is_checked_before_it_is_followed(
    socket_enabled: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Both of Atrias's hosts, its site with the key and its API, answering
    with a redirect to an appliance on the household's network."""
    async with device() as lan:

        async def away(request: web.Request) -> web.Response:
            raise web.HTTPFound(f"{lan.url}/admin/delete_all")

        app = web.Application()
        app.router.add_get("/{tail:.*}", away)
        async with https_site(app, tmp_path) as site:
            monkeypatch.setattr(calorific, "ATRIAS_CONFIG_URL", site.url("/runtime-config.js"))
            monkeypatch.setattr(calorific, "ATRIAS_API_URL", site.url(""))
            with pytest.raises(CalorificError, match="refusing to follow it"):
                await calorific.subscription_key(site.session)
            with pytest.raises(CalorificError, match="refusing to follow it"):
                await calorific.list_months(site.session, client_context(), "0123abcd")
            with pytest.raises(CalorificError, match="refusing to follow it"):
                await calorific.fetch_month(site.session, client_context(), "0123abcd", "x.txt")
    assert lan.asked == []
    assert len(site.asked) == 3


# certifi carries a root with a serial number of zero, which cryptography
# loads with a warning.
@pytest.mark.filterwarnings("ignore:Parsed a serial number which wasn't positive")
def test_the_shipped_intermediates_complete_the_chain_atrias_serves() -> None:
    """The certificate api.atrias.be served from 10 November 2026, with no
    intermediate, verified through the shipped file against certifi's roots,
    as Home Assistant's client context does. Its R1 root is in no bundle yet,
    so the chain only closes through the cross-signed copy."""
    leaf = x509.load_pem_x509_certificate((_FIXTURES / "api_leaf_2026_11.pem").read_bytes())
    shipped = x509.load_pem_x509_certificates(calorific._INTERMEDIATES.read_bytes())
    roots = x509.load_pem_x509_certificates(Path(certifi.where()).read_bytes())
    verifier = (
        PolicyBuilder()
        .store(Store(roots))
        .time(datetime(2026, 11, 10, 12, tzinfo=UTC))
        .build_server_verifier(x509.DNSName("api.atrias.be"))
    )
    names = [
        str(cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value)
        for cert in verifier.verify(leaf, shipped)
    ]
    assert names == [
        "api.atrias.be",
        "GoDaddy TLS Intermediate CA DV - R1v1",
        "GoDaddy TLS Root CA - R1",
        "Go Daddy Root Certificate Authority - G2",
    ]
    with pytest.raises(VerificationError):
        verifier.verify(leaf, [])
