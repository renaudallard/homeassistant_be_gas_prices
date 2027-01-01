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

"""scripts/archive_cards.py: the daily writer of the gas card archive.

The supplier here is synthetic: a listing page and a PDF whose text carries
the card month and a price, parsed through the integration's own readers, so
the memo, the render hook and the digests are the real ones.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import inspect
import io
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
import yaml  # type: ignore[import-untyped]
from freezegun import freeze_time
from homeassistant.util import dt as dt_util

from custom_components.be_gas_prices import excise_law, tarbel
from custom_components.be_gas_prices.const import (
    CARD_ARCHIVE_URL,
    EXCISE_LAW_URL,
    REGION_BRUSSELS,
)
from custom_components.be_gas_prices.month_cards import (
    ArchiveUnavailable,
    fetch_archived_card,
    fetch_archived_row,
)
from custom_components.be_gas_prices.providers import (
    _energyvision_index,
    _pdf,
    _pdf_bound,
    _pdf_bound_pdfminer,
    _pdf_bound_pypdf,
    _pdf_render,
    energyvision,
    frank,
    mega,
)
from custom_components.be_gas_prices.providers._network import excise_bands
from custom_components.be_gas_prices.providers._rates import Contract, FixedRates
from custom_components.be_gas_prices.providers._validity import end_of_month
from custom_components.be_gas_prices.providers.base import (
    CardNotListedError,
    CardNotReadableError,
    DsoOverlay,
    DsoTier,
    ExtractorError,
    OtherRegionCardError,
    SupplierExtractor,
    SupplierSnapshot,
    TaxOverlay,
)
from custom_components.be_gas_prices.snapshot_codec import snapshot_from_json, snapshot_to_json

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

# scripts/ is not a package, so it is added to sys.path above rather than
# imported by dotted path; mypy cannot follow that.
import archive_cards as ac  # type: ignore[import-not-found]
import card_texts  # type: ignore[import-not-found]
import live_check  # type: ignore[import-not-found]

NOW = datetime(2026, 9, 11, 6, 0, tzinfo=UTC)
LISTING_URL = "https://acme.test/tariffs"
CARD_URL = "https://acme.test/card.pdf"
ROW = "cards/acme/acme_fix/wallonia"


def _card(month: str, price: str) -> bytes:
    return f"%PDF-1.4 month {month} price {price}".encode("ascii")


class _Body:
    def __init__(self, body: bytes) -> None:
        self._body = body

    async def iter_chunked(self, _size: int) -> AsyncIterator[bytes]:
        yield self._body


class _Response:
    content_length = None
    history = ()

    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.content = _Body(body)
        self.status = status
        self.headers: dict[str, str] = {}

    async def text(self, errors: str = "strict") -> str:
        return self._body.decode("utf-8", errors=errors)

    async def read(self) -> bytes:
        return self._body

    async def json(self, content_type: str | None = None) -> Any:
        return json.loads(self._body)

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _Session:
    """Just enough of aiohttp for the readers: one canned body per URL, 404
    for the ones in ``missing``."""

    def __init__(self, pages: dict[str, bytes]) -> None:
        self.pages = pages
        self.missing: set[str] = set()
        self.asked: list[str] = []

    def get(self, url: str, **_kw: Any) -> _Response:
        self.asked.append(url)
        if url in self.missing:
            return _Response(b"", 404)
        if url not in self.pages:
            raise aiohttp.ClientConnectionError(url)
        return _Response(self.pages[url])

    def head(self, url: str, **_kw: Any) -> _Response:
        self.asked.append(url)
        return _Response(b"", 200 if url in self.pages else 404)

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> _Session:
    """The session the archiver opens, serving the synthetic supplier."""
    session = _Session({LISTING_URL: b"listing", CARD_URL: _card("2026-09", "0.08")})
    monkeypatch.setattr(ac.aiohttp, "ClientSession", lambda *_a, **_kw: session)
    return session


def _snapshot(contract: str, label: str, price: float) -> SupplierSnapshot:
    year, month = (int(part) for part in label.split("-"))
    return SupplierSnapshot(
        supplier="acme",
        contract=contract,
        energy=FixedRates(price=price, yearly_fixed_fee=50.0),
        dsos={
            "ores": DsoOverlay(
                tiers={
                    "t1": DsoTier(fixed_per_year=30.0, proportional=0.04),
                    "t2": DsoTier(fixed_per_year=140.0, proportional=0.02),
                },
                transport=0.0016,
            )
        },
        taxes=TaxOverlay(
            excise_bands=excise_bands(0.011, 0.012), connection_fee=0.00008, card_vat_rate=0.06
        ),
        source_url=CARD_URL,
        publication_label=label,
        valid_until=end_of_month(year, month),
    )


def _parse(text: str, factor: float, contract: str) -> SupplierSnapshot:
    month = re.search(r"month (\S+)", text)
    price = re.search(r"price (\S+)", text)
    if month is None or price is None:
        raise ExtractorError("Acme: card not read")
    return _snapshot(contract, month.group(1), float(price.group(1)) * factor)


class _Acme:
    """A supplier whose card is a listing page and a PDF. ``factor`` stands
    for a parser change; ``days`` records the day each parse ran on."""

    regions = frozenset({"wallonia"})

    def __init__(self, factor: float = 1.0) -> None:
        self.factor = factor
        self.renders = 0
        self.days: list[date] = []

    def render(self, payload: bytes) -> str:
        self.renders += 1
        return payload.decode("ascii")

    async def fetch(self, session: Any, contract: str, region: str) -> SupplierSnapshot:
        await _pdf.fetch_text(session, LISTING_URL)
        text = await _pdf.fetch_pdf_rendered(
            session, CARD_URL, variant="plain", timeout=30, render=self.render
        )
        self.days.append(dt_util.now().date())
        return _parse(text, self.factor, contract)

    def extractor(self, **kwargs: Any) -> SupplierExtractor:
        return SupplierExtractor(
            id="acme",
            label="Acme",
            contracts=(
                Contract(id="acme_fix", label="Acme Fix", kind="fixed", regions=self.regions),
            ),
            fetch=self.fetch,
            **kwargs,
        )


@pytest.fixture(autouse=True)
def law_reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """The run reads the law as the live check does. Tests see it as
    conftest holds it and reach no network: the reads made, by name and
    the pause they were handed."""
    made: list[tuple[str, Any]] = []

    def stub(name: str) -> Callable[..., Awaitable[Any]]:
        async def read(_session: Any, *, sleep: Any) -> Any:
            made.append((name, sleep))
            return SimpleNamespace(label=f"federal: {name}", status="ok", detail="")

        return read

    monkeypatch.setattr(ac, "check_excise_law", stub("gas excise law"))
    monkeypatch.setattr(ac, "check_excise_tariff", stub("gas excise tariff"))
    return made


# The run's own read of the network sheets, which the fixture below stands
# in for in every other test.
_NETWORK_MONTHS = ac._network_months


@pytest.fixture(autouse=True)
def network_reads(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The run reads the regulators' network sheets; tests read none unless
    they say what the sheets give."""
    read = AsyncMock(return_value={})
    monkeypatch.setattr(ac, "_network_months", read)
    return read


async def _no_sleep(_seconds: float) -> None:
    return None


def _tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _copy_shaped(label: str, vat: float, *, valid_until: str | None = None) -> dict[str, Any]:
    return {
        "publication_label": label,
        "valid_until": valid_until,
        "_via": "live",
        "taxes": {"card_vat_rate": vat},
    }


@pytest.mark.parametrize(
    ("row", "month", "copy"),
    [
        (_copy_shaped("2026-10", 0.06), "2026-12", True),
        (_copy_shaped("2026-12", 0.06), "2026-12", False),
        (_copy_shaped("2026-10", 0.06, valid_until="2026-10-31"), "2026-12", False),
        ({**_copy_shaped("2026-10", 0.06), "_via": "archive"}, "2026-12", False),
        (
            {k: v for k, v in _copy_shaped("2026-10", 0.06).items() if k != "valid_until"},
            "2026-12",
            False,
        ),
        (None, "2026-12", False),
    ],
)
def test_a_copy_is_known_by_its_shape(row: Any, month: str, copy: bool) -> None:
    """A live card with no end date naming an earlier month than its file."""
    assert ac.copied_row(row, month) is copy


def test_a_copy_adds_nothing_to_the_vat_table(tmp_path: Path) -> None:
    """A copy states the rate of the month its card names, counted there:
    in the month it was copied to, it would vote a second time and on a card
    no longer the month's own."""
    out = tmp_path / "gas"
    for where, row in {
        "a/a1/flanders/2026-12": _copy_shaped("2026-12", 0.06, valid_until="2026-12-31"),
        "b/b1/flanders/2026-12": _copy_shaped("2026-12", 0.06, valid_until="2026-12-31"),
        "bolt/bolt_variable/flanders/2026-10": _copy_shaped("2026-10", 0.21),
        "bolt/bolt_variable/flanders/2026-12": _copy_shaped("2026-10", 0.21),
    }.items():
        path = out / ac.ROWS / f"{where}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(row), encoding="utf-8")
    ac._write_vat(out)
    table = json.loads((out / "vat.json").read_text(encoding="utf-8"))["residential"]
    assert "bolt" not in json.dumps(table["2026-12"])
    assert "bolt" in json.dumps(table["2026-10"])


def test_a_copy_says_so_on_the_coverage_sheet(tmp_path: Path) -> None:
    out = tmp_path / "gas"
    for month, row in {
        "2026-10": _copy_shaped("2026-10", 0.06),
        "2026-11": _copy_shaped("2026-10", 0.06),
        "2026-12": _copy_shaped("2026-12", 0.06),
    }.items():
        path = out / ac.ROWS / "bolt" / "bolt_variable" / "flanders" / f"{month}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(row), encoding="utf-8")
    ac._write_coverage(out)
    sheet = (out / "coverage" / "bolt.md").read_text(encoding="utf-8")
    assert "| bolt_variable | flanders | json | json (copy of 2026-10) | json |" in sheet
    assert "`(copy of YYYY-MM)`" in sheet


def test_a_month_links_its_own_card_on_the_coverage_sheet(tmp_path: Path) -> None:
    """Bolt issued two cards in March 2026, and the first sorts before the
    one the row is for: the cell links the row's own, and none while that one
    is not uploaded."""
    out = tmp_path / "gas"
    first, own = "1" * 64, "2" * 64
    row = _copy_shaped("2026-03", 0.0642)
    row["source_url"] = "https://acme.test/fix_202603_2.pdf"
    row["_sources"] = [
        {"url": "https://acme.test/fix_202603.pdf", "variant": "layout", "pdf": first},
        {"url": "https://acme.test/fix_202603_2.pdf", "variant": "layout", "pdf": own},
    ]
    path = out / ac.ROWS / "bolt" / "bolt_fix" / "flanders" / "2026-03.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(row), encoding="utf-8")

    def line(*uploaded: str) -> str:
        kept = {digest: f"gas-2026-03/{digest}.pdf" for digest in uploaded}
        (out / "pdfs.json").write_text(json.dumps(kept), encoding="utf-8")
        ac._write_coverage(out, "https://cards.test")
        return (out / "coverage" / "bolt.md").read_text(encoding="utf-8").splitlines()[-1]

    linked = f"[pdf](https://cards.test/gas-2026-03/{own}.pdf)"
    assert line(first, own) == f"| bolt_fix | flanders | {linked} json |"
    assert line(first) == "| bolt_fix | flanders | pdf json |"


async def test_a_row_is_what_the_integration_reads_for_a_past_month(
    tmp_path: Path, web: _Session, law_reads: list[tuple[str, Any]]
) -> None:
    """The row is the codec's snapshot with the archive's own keys beside
    it, at the path month_cards asks for, and the reader ignores the extra
    keys and hands back the very snapshot the parse produced."""
    out = tmp_path / "gas"
    await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep)
    path = out / ROW / "2026-09.json"
    row = json.loads(path.read_text(encoding="utf-8"))

    assert row["_seen_on"] == "2026-09-11"
    assert row["_via"] == "live"
    assert [(s["url"], s["variant"]) for s in row["_sources"]] == [
        (LISTING_URL, "text"),
        (CARD_URL, "plain"),
    ]
    assert "pdf" not in row["_sources"][0]
    assert row["_sources"][1]["pdf"] == _digest(web.pages[CARD_URL])
    assert (out / row["_sources"][1]["text"]).read_bytes() == web.pages[CARD_URL]
    assert (out / row["_sources"][0]["text"]).read_text() == "listing"

    expected = _snapshot("acme_fix", "2026-09", 0.08)
    assert snapshot_from_json(row) == expected
    assert CARD_ARCHIVE_URL.endswith(f"/gas/{ac.ROWS}")
    # The VAT table is written beside the rows: one supplier stating a rate is
    # too few to bill a month on.
    assert json.loads((out / "vat.json").read_text(encoding="utf-8")) == {
        "residential": {"2026-09": {"too_few": {"0.06": ["acme"]}}}
    }
    # And the law table, the law read as the live check reads it, with the
    # run's pause: what the integration bills each month on, from the first
    # month it does.
    assert law_reads == [("gas excise law", _no_sleep), ("gas excise tariff", _no_sleep)]
    law = json.loads((out / "law.json").read_text(encoding="utf-8"))["residential"]
    assert (min(law), max(law)) == ("2025-01", "2026-09")
    reader = _Session(
        {f"{CARD_ARCHIVE_URL}/acme/acme_fix/wallonia/2026-09.json": path.read_bytes()}
    )
    assert await fetch_archived_card(reader, "acme", "acme_fix", "wallonia", "2026-09") == expected  # type: ignore[arg-type]


async def test_a_dropped_connection_to_justel_is_tried_again(
    tmp_path: Path,
    web: _Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A reset connection on its one read cost a run every month of the law
    in force. The read is tried again after a pause, as the live check's
    is, and a read that fails all the same is reported and costs the cards
    nothing."""
    monkeypatch.setattr(ac, "check_excise_law", live_check.check_excise_law)
    monkeypatch.setattr(ac, "check_excise_tariff", live_check.check_excise_tariff)
    for held in (
        excise_law._HELD,
        excise_law._PROTECTED_HELD,
        excise_law._CONTRIBUTION_HELD,
        tarbel._HELD,
        tarbel._PROTECTED_HELD,
        tarbel._CONTRIBUTION_HELD,
    ):
        held.clear()
    page = (
        Path(__file__).parent / "fixtures" / "justel" / "loi_programme_2004_fr.html"
    ).read_bytes()
    answers: list[Any] = [
        ExtractorError(
            f"network error fetching {EXCISE_LAW_URL}: [Errno 104] Connection reset by peer"
        ),
        page.decode("iso-8859-1"),
    ]

    async def justel(*_args: Any, **_kwargs: Any) -> str:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return str(answer)

    async def no_tariff(_session: Any) -> Any:
        raise tarbel.TarbelError("the workbook is not annex 7")

    monkeypatch.setattr(live_check, "fetch_text", justel)
    monkeypatch.setattr(tarbel, "fetch_tariff", no_tariff)
    out = tmp_path / "gas"
    summary = await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep)
    assert answers == []
    assert summary.failed == []
    assert (out / ROW / "2026-09.json").exists()
    law = json.loads((out / "law.json").read_text(encoding="utf-8"))["residential"]
    # The excise of August and September 2026 only Justel gives here.
    assert law["2026-09"]["excise"] == pytest.approx([0.01031, 0.01116])
    assert "federal: gas excise tariff: fail: " in capsys.readouterr().out


async def test_a_row_with_a_short_tier_pair_is_no_card() -> None:
    row = snapshot_to_json(_snapshot("acme_fix", "2026-09", 0.08))
    dso = next(iter(row["dsos"].values()))
    tier = next(iter(dso["tiers"]))
    dso["tiers"][tier] = dso["tiers"][tier][:1]
    reader = _Session(
        {f"{CARD_ARCHIVE_URL}/acme/acme_fix/wallonia/2026-09.json": json.dumps(row).encode()}
    )
    assert await fetch_archived_card(reader, "acme", "acme_fix", "wallonia", "2026-09") is None  # type: ignore[arg-type]


def _nested(depth: int) -> Any:
    value: Any = 1
    for _ in range(depth):
        value = [value]
    return value


@pytest.mark.parametrize(
    "damage",
    ["next month", "far ahead", "nested price", "nested formula", "nested schema"],
)
async def test_a_damaged_row_is_no_card(damage: str) -> None:
    """Dated another month than its own, a row would be kept in place of
    every later one, and one nested past what Python quotes took the whole
    entry down. Python 3.13 already gives up on decoding that one, where 3.14
    reads it: it is no row then, and asked for again."""
    row = snapshot_to_json(_snapshot("acme_fix", "2026-09", 0.08))
    if damage == "next month":
        row["valid_until"] = "2026-10-31"
    elif damage == "far ahead":
        row["valid_until"] = "9999-12-31"
    elif damage == "nested price":
        row["energy"]["price"] = "@"
    elif damage == "nested formula":
        row["energy"] |= {"kind": "variable", "formula": _nested(300)}
    else:
        row["schema"] = "@"
    body = json.dumps(row).replace('"@"', "[" * 50_000 + "1" + "]" * 50_000)
    reader = _Session({f"{CARD_ARCHIVE_URL}/acme/acme_fix/wallonia/2026-09.json": body.encode()})
    asked = fetch_archived_card(reader, "acme", "acme_fix", "wallonia", "2026-09")  # type: ignore[arg-type]
    try:
        json.loads(body)
    except RecursionError:
        with pytest.raises(ArchiveUnavailable, match="no card archive row"):
            await asked
    else:
        assert await asked is None


async def test_a_card_is_filed_under_the_month_its_label_names(
    tmp_path: Path, web: _Session
) -> None:
    """October's card published on 28 September is October's row."""
    web.pages[CARD_URL] = _card("2026-10", "0.08")
    out = tmp_path / "gas"
    await ac.archive(
        out,
        extractors=[_Acme().extractor()],
        now=datetime(2026, 9, 28, 6, tzinfo=UTC),
        sleep=_no_sleep,
    )
    assert [p.name for p in (out / ROW).iterdir()] == ["2026-10.json"]


class _OpenEnded(_Acme):
    """A card in force until another replaces it, as Bolt's variable ones."""

    async def fetch(self, session: Any, contract: str, region: str) -> SupplierSnapshot:
        return replace(await super().fetch(session, contract, region), valid_until=None)


def _rows(out: Path) -> dict[str, tuple[str, str]]:
    """Each row's month: the month its card names and the day it was seen."""
    return {
        path.stem: (row["publication_label"], row["_seen_on"])
        for path in sorted((out / ROW).iterdir())
        for row in [json.loads(path.read_text(encoding="utf-8"))]
    }


async def test_a_card_in_force_past_the_month_it_names_is_that_month_s_row_too(
    tmp_path: Path, web: _Session
) -> None:
    """Bolt left June 2026's variable card current, still titled June, through
    July and August. Seen in September, August's open-ended card is
    September's row as well, which an installation reads for the month once
    Bolt's CDN serves the card no more; its bytes go to August's release."""
    web.pages[CARD_URL] = _card("2026-08", "0.08")
    out = tmp_path / "gas"
    summary = await ac.archive(
        out,
        extractors=[_OpenEnded().extractor()],
        now=NOW,
        sleep=_no_sleep,
        pdf_dir=tmp_path / "pdfs",
    )
    assert summary.stored == 2
    assert _rows(out) == {
        "2026-08": ("2026-08", "2026-09-11"),
        "2026-09": ("2026-08", "2026-09-11"),
    }
    assert [p.name for p in (tmp_path / "pdfs").iterdir()] == ["gas-2026-08"]
    september = (out / ROW / "2026-09.json").read_bytes()
    reader = _Session({f"{CARD_ARCHIVE_URL}/acme/acme_fix/wallonia/2026-09.json": september})
    card = await fetch_archived_card(reader, "acme", "acme_fix", "wallonia", "2026-09")  # type: ignore[arg-type]
    assert card is not None
    assert card.publication_label == "2026-08"

    # The day after, nothing changed and nothing is written.
    before = _tree(out)
    again = await ac.archive(
        out, extractors=[_OpenEnded().extractor()], now=NOW + timedelta(days=1), sleep=_no_sleep
    )
    assert (again.stored, again.unchanged) == (0, 2)
    assert _tree(out) == before


async def test_a_card_naming_the_month_is_not_replaced_by_one_naming_an_earlier(
    tmp_path: Path, web: _Session
) -> None:
    """Retitled for September, the card takes September's row; a card still
    titled August seen later in the month leaves it alone."""
    web.pages[CARD_URL] = _card("2026-08", "0.08")
    out = tmp_path / "gas"
    await ac.archive(out, extractors=[_OpenEnded().extractor()], now=NOW, sleep=_no_sleep)
    web.pages[CARD_URL] = _card("2026-09", "0.09")
    await ac.archive(
        out, extractors=[_OpenEnded().extractor()], now=NOW + timedelta(days=1), sleep=_no_sleep
    )
    web.pages[CARD_URL] = _card("2026-08", "0.07")
    summary = await ac.archive(
        out, extractors=[_OpenEnded().extractor()], now=NOW + timedelta(days=2), sleep=_no_sleep
    )
    assert summary.stored == 1
    assert _rows(out) == {
        "2026-08": ("2026-08", "2026-09-13"),
        "2026-09": ("2026-09", "2026-09-12"),
    }


async def test_a_card_with_an_end_date_is_filed_only_under_the_month_it_names(
    tmp_path: Path, web: _Session
) -> None:
    """August's fixed card still up in September is August's alone: the
    supplier is late, and September's card is the one its archive serves."""
    web.pages[CARD_URL] = _card("2026-08", "0.08")
    out = tmp_path / "gas"
    await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep)
    assert list(_rows(out)) == ["2026-08"]


async def test_a_replay_keeps_the_row_of_a_month_a_card_was_seen_in_force(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parsed again, September's row still gives August's card, seen in
    force on its capture day in September: it is parsed again like any
    row, not removed as another month's card."""
    web.pages[CARD_URL] = _card("2026-08", "0.08")
    out = tmp_path / "gas"
    await ac.archive(out, extractors=[_OpenEnded().extractor()], now=NOW, sleep=_no_sleep)
    web.pages[CARD_URL] = _card("2026-10", "0.09")
    monkeypatch.setattr(ac, "_parser_digest", lambda: "a parser that changed")
    summary = await ac.archive(
        out,
        extractors=[_OpenEnded(factor=2.0).extractor()],
        now=NOW + timedelta(days=1),
        sleep=_no_sleep,
    )
    assert not summary.refused
    # October's card, put up in September, is October's row alone.
    assert (summary.replayed, summary.reparsed) == (3, 2)
    for month in ("2026-08", "2026-09"):
        row = json.loads((out / ROW / f"{month}.json").read_text(encoding="utf-8"))
        assert row["energy"]["price"] == pytest.approx(0.16)
        assert row["_seen_on"] == "2026-09-11"


async def test_an_unreadable_card_current_in_the_month_drops_the_earlier_card_s_row(
    tmp_path: Path, web: _Session
) -> None:
    """Bolt's version 12 did not read in Flanders while in force: a month it
    was current in is not billed on the card before it. September's row of
    August's card goes once another card, unreadable, is current, and the
    unreadable card stays named under September."""
    web.pages[CARD_URL] = _card("2026-08", "0.08")
    out = tmp_path / "gas"
    await ac.archive(out, extractors=[_OpenEnded().extractor()], now=NOW, sleep=_no_sleep)
    web.pages[CARD_URL] = b"%PDF-1.4 a layout no reader knows"
    summary = await ac.archive(
        out, extractors=[_OpenEnded().extractor()], now=NOW + timedelta(days=1), sleep=_no_sleep
    )
    assert summary.failed
    assert list(_rows(out)) == ["2026-08"]
    assert json.loads((out / "unparsed.json").read_text()) == {
        "acme/acme_fix/wallonia/2026-09": [{"url": CARD_URL, "pdf": _digest(web.pages[CARD_URL])}]
    }


async def test_a_month_an_unreadable_card_was_current_in_takes_no_earlier_card(
    tmp_path: Path, web: _Session
) -> None:
    """The other way round: a card that does not read is current first, and
    August's card comes back the day after. September keeps no row of it,
    and the unreadable card stays named under September."""
    web.pages[CARD_URL] = b"%PDF-1.4 a layout no reader knows"
    unread = _digest(web.pages[CARD_URL])
    out = tmp_path / "gas"
    await ac.archive(out, extractors=[_OpenEnded().extractor()], now=NOW, sleep=_no_sleep)
    web.pages[CARD_URL] = _card("2026-08", "0.08")
    await ac.archive(
        out, extractors=[_OpenEnded().extractor()], now=NOW + timedelta(days=1), sleep=_no_sleep
    )
    assert list(_rows(out)) == ["2026-08"]
    assert json.loads((out / "unparsed.json").read_text()) == {
        "acme/acme_fix/wallonia/2026-09": [{"url": CARD_URL, "pdf": unread}]
    }

    # Retitled for September, the card is September's row all the same.
    web.pages[CARD_URL] = _card("2026-09", "0.09")
    await ac.archive(
        out, extractors=[_OpenEnded().extractor()], now=NOW + timedelta(days=2), sleep=_no_sleep
    )
    assert list(_rows(out)) == ["2026-08", "2026-09"]
    assert not (out / "unparsed.json").exists()


async def test_another_region_s_card_leaves_the_month_to_the_card_in_force(
    tmp_path: Path, web: _Session
) -> None:
    """Bolt's January 2027 card is for Flanders alone and linked for every
    region. Offered to Wallonia it is no card of Wallonia's that does not
    read: the card in force there keeps its month, and nothing is named
    unreadable."""
    web.pages[CARD_URL] = _card("2026-08", "0.08")
    out = tmp_path / "gas"
    await ac.archive(out, extractors=[_OpenEnded().extractor()], now=NOW, sleep=_no_sleep)

    class _Flemish(_OpenEnded):
        async def fetch(self, session: Any, contract: str, region: str) -> SupplierSnapshot:
            await super().fetch(session, contract, region)
            raise OtherRegionCardError("Acme: the card is for flanders, not wallonia")

    web.pages[CARD_URL] = _card("2026-09", "0.09")
    summary = await ac.archive(
        out, extractors=[_Flemish().extractor()], now=NOW + timedelta(days=1), sleep=_no_sleep
    )
    assert summary.failed
    assert list(_rows(out)) == ["2026-08", "2026-09"]
    assert not (out / "unparsed.json").exists()


async def test_a_card_seen_in_force_that_stops_parsing_keeps_its_month(
    tmp_path: Path, web: _Session
) -> None:
    """A fetch that fails on the very card September's row holds says
    nothing new of the month: the row stays, as a named month's does."""
    web.pages[CARD_URL] = _card("2026-08", "0.08")
    out = tmp_path / "gas"
    await ac.archive(out, extractors=[_OpenEnded().extractor()], now=NOW, sleep=_no_sleep)

    class _Failing(_OpenEnded):
        async def fetch(self, session: Any, contract: str, region: str) -> SupplierSnapshot:
            await super().fetch(session, contract, region)
            raise ExtractorError("Acme: card not read")

    summary = await ac.archive(
        out, extractors=[_Failing().extractor()], now=NOW + timedelta(days=1), sleep=_no_sleep
    )
    assert summary.failed
    assert list(_rows(out)) == ["2026-08", "2026-09"]


async def test_a_day_on_which_nothing_changed_writes_nothing(tmp_path: Path, web: _Session) -> None:
    """The listing carries a nonce and the run is a day later, but the card
    is the same: not a byte of the archive moves, the PDF is not kept twice
    and the card, its bytes unchanged, is not rendered again."""
    web.pages[LISTING_URL] = b"listing nonce=1"
    out = tmp_path / "gas"
    acme = _Acme()
    first = await ac.archive(
        out, extractors=[acme.extractor()], now=NOW, sleep=_no_sleep, pdf_dir=tmp_path / "pdfs1"
    )
    assert first.stored == 1
    digest = _digest(web.pages[CARD_URL])
    kept = tmp_path / "pdfs1" / "gas-2026-09" / f"{digest}.pdf"
    assert kept.read_bytes() == web.pages[CARD_URL]
    # What the workflow does between two runs: upload it and record where.
    (out / "pdfs.json").write_text(json.dumps({digest: f"gas-2026-09/{digest}.pdf"}))
    before = _tree(out)

    web.pages[LISTING_URL] = b"listing nonce=2"
    second = await ac.archive(
        out,
        extractors=[acme.extractor()],
        now=NOW + timedelta(days=1),
        sleep=_no_sleep,
        pdf_dir=tmp_path / "pdfs2",
    )
    assert (second.stored, second.unchanged) == (0, 1)
    assert _tree(out) == before
    assert not (tmp_path / "pdfs2").exists()
    assert acme.renders == 1


async def test_a_changed_card_rewrites_its_month(tmp_path: Path, web: _Session) -> None:
    out = tmp_path / "gas"
    await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep)
    web.pages[CARD_URL] = _card("2026-09", "0.09")
    later = datetime(2026, 9, 20, 6, tzinfo=UTC)
    summary = await ac.archive(out, extractors=[_Acme().extractor()], now=later, sleep=_no_sleep)
    row = json.loads((out / ROW / "2026-09.json").read_text())
    assert summary.stored == 1
    assert (row["energy"]["price"], row["_seen_on"]) == (0.09, "2026-09-20")
    # The first capture's card text is named by no row any more.
    assert len(list((out / "texts").rglob("*.txt"))) == 2


def test_months_older_than_three_years_go_with_the_texts_nothing_names(tmp_path: Path) -> None:
    out = tmp_path
    for rel in ("texts/2023-08/old.txt", "texts/2026-09/kept.txt", "texts/2026-09/nonce.txt"):
        (out / rel).parent.mkdir(parents=True, exist_ok=True)
        (out / rel).write_text(rel)
    for month, text in (
        ("2023-08", "texts/2023-08/old.txt"),
        ("2023-09", "texts/2026-09/kept.txt"),
    ):
        path = out / ROW / f"{month}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"_sources": [{"url": LISTING_URL, "variant": "text", "text": text}]})
        )
    (out / "pdfs.json").write_text(json.dumps({"a": "gas-2023-08/a.pdf", "b": "gas-2023-09/b.pdf"}))
    (out / "indices").mkdir()
    (out / "indices" / "acme.json").write_text(
        json.dumps({"IDX": {"2023-08": 1.0, "2023-09": 2.0}, "GONE": {"2020-01": 3.0}})
    )

    today = date(2026, 9, 29)
    assert ac._prune(out, 36, today) == 3
    assert ac._drop_unnamed_texts(out) == 2

    assert sorted(_tree(out)) == [
        f"{ROW}/2023-09.json",
        "indices/acme.json",
        "pdfs.json",
        "texts/2026-09/kept.txt",
    ]
    assert json.loads((out / "pdfs.json").read_text()) == {"b": "gas-2023-09/b.pdf"}
    assert json.loads((out / "indices" / "acme.json").read_text()) == {"IDX": {"2023-09": 2.0}}


def test_prune_keeps_a_pdf_a_kept_row_still_names(tmp_path: Path) -> None:
    """An unchanged card is uploaded once, under the month it was first
    captured in, and every later row names that copy: its manifest entry,
    and with it the release, stays while a kept row or a refused card names
    it. Pruned by its release month, a kept row linked a deleted PDF."""
    path = tmp_path / ROW / "2026-02.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"_sources": [{"variant": "plain", "pdf": "jan"}]}))
    (tmp_path / "unparsed.json").write_text(
        json.dumps({"beta/beta_fix/wallonia/2026-03": [{"url": "u", "pdf": "img"}]})
    )
    (tmp_path / "pdfs.json").write_text(
        json.dumps(
            {
                "jan": "gas-2026-01/jan.pdf",
                "img": "gas-2026-01/img.pdf",
                "gone": "gas-2026-01/gone.pdf",
            }
        )
    )
    assert ac._prune(tmp_path, 12, date(2027, 2, 10)) == 1
    assert json.loads((tmp_path / "pdfs.json").read_text()) == {
        "jan": "gas-2026-01/jan.pdf",
        "img": "gas-2026-01/img.pdf",
    }
    # A row that cannot be read could be naming anything: nothing goes.
    path.write_text("{not json")
    assert ac._prune(tmp_path, 12, date(2028, 2, 10)) == 0
    assert len(json.loads((tmp_path / "pdfs.json").read_text())) == 2


def _keep_releases(tmp_path: Path, manifest: dict[str, Any]) -> tuple[int, str]:
    """The keep step run on ``manifest`` with nothing to upload, three old
    releases listed: its exit code and the releases it deleted."""
    (tmp_path / "tmp" / "cards" / "gas").mkdir(parents=True)
    (tmp_path / "tmp" / "cards" / "gas" / "pdfs.json").write_text(json.dumps(manifest))
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "gh").write_text(
        "#!/bin/sh\n"
        'case "$1 $2" in\n'
        '  "release list") printf "gas-2020-01\\ngas-2020-02\\nelectricity-2020-01\\n" ;;\n'
        '  "release delete") echo "$3" >> deleted.txt ;;\n'
        "esac\n"
        "exit 0\n"
    )
    (stubs / "gh").chmod(0o755)
    step = next(s for s in _archive_jobs()["keep"]["steps"] if s.get("id") == "keep")
    env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "CARDS_REPO": "o/r"}
    done = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, env=env, check=False)
    deleted = tmp_path / "deleted.txt"
    return done.returncode, deleted.read_text() if deleted.exists() else ""


def test_a_release_the_manifest_still_lists_is_not_deleted(tmp_path: Path) -> None:
    """Retention deletes the releases past the cutoff, except one pdfs.json
    still lists: the walk keeps the entry of an old card a kept row names,
    and deleting its release broke that row's link."""
    assert _keep_releases(tmp_path, {"aaa": "gas-2020-01/aaa.pdf"}) == (0, "gas-2020-02\n")


@pytest.mark.parametrize(
    "manifest",
    [
        {"000": 1, "aaa": "gas-2020-01/aaa.pdf"},
        {"aaa": "gas-2020-01/aaa.pdf", "zzz": 1},
    ],
)
def test_a_manifest_that_does_not_read_deletes_no_release(
    tmp_path: Path, manifest: dict[str, Any]
) -> None:
    """The step runs under bash -e without pipefail, and read the releases
    pdfs.json lists through a pipe into sort: jq stopping at a value that is
    no path left the list short and the step went on, deleting a release the
    manifest still named. The step fails before it deletes anything."""
    code, deleted = _keep_releases(tmp_path, manifest)
    assert code != 0
    assert deleted == ""


def test_a_withdrawn_products_last_row_outlives_the_retention(tmp_path: Path) -> None:
    """A withdrawn product's households are still billed on its last card:
    pruned by its month, that row went three years after the product was
    last sold and left them with no card. Its older rows go as before."""
    for month in ("2023-07", "2023-08"):
        path = tmp_path / ROW / f"{month}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")
    assert ac._prune(tmp_path, 36, date(2026, 11, 14)) == 1
    assert sorted(_tree(tmp_path)) == [f"{ROW}/2023-08.json"]


def test_no_text_goes_while_a_row_cannot_be_read(tmp_path: Path) -> None:
    (tmp_path / ROW).mkdir(parents=True)
    (tmp_path / ROW / "2026-09.json").write_text("{not json")
    (tmp_path / "texts" / "2026-09").mkdir(parents=True)
    (tmp_path / "texts" / "2026-09" / "a.txt").write_text("a")
    assert ac._drop_unnamed_texts(tmp_path) == 0
    assert (tmp_path / "texts" / "2026-09" / "a.txt").exists()


async def test_the_index_publication_is_kept_and_merged(tmp_path: Path, web: _Session) -> None:
    """Today's values go on top of what the archive held, a revised month
    takes its new figure, a month the page no longer lists stays, and a month
    past the retention goes."""
    out = tmp_path / "gas"
    index = out / "indices" / "acme.json"
    index.parent.mkdir(parents=True)
    index.write_text(
        json.dumps({"IDX": {"2026-07": 29.0, "2026-08": 28.0}, "OLD": {"2023-01": 50.0}})
    )

    async def fetch_index(_session: Any) -> dict[str, dict[str, float]]:
        return {"IDX": {"2026-08": 30.0, "2026-09": 31.0}}

    extractor = _Acme().extractor(fetch_index=fetch_index)
    summary = await ac.archive(out, extractors=[extractor], now=NOW, sleep=_no_sleep)
    assert json.loads(index.read_text()) == {
        "IDX": {"2026-07": 29.0, "2026-08": 30.0, "2026-09": 31.0}
    }
    assert summary.indices == 1

    again = await ac.archive(out, extractors=[extractor], now=NOW, sleep=_no_sleep)
    assert again.indices == 0

    async def broken(_session: Any) -> dict[str, dict[str, float]]:
        raise ExtractorError("Acme: indexation table not found")

    held = index.read_bytes()
    failed = await ac.archive(
        out, extractors=[_Acme().extractor(fetch_index=broken)], now=NOW, sleep=_no_sleep
    )
    assert index.read_bytes() == held
    assert [line.split(":")[0] for line in failed.failed] == ["acme index"]


async def test_backfill_mirrors_the_supplier_archive_for_months_not_held(
    tmp_path: Path, web: _Session
) -> None:
    asked: list[date] = []

    async def fetch_for_month(
        _session: Any, contract: str, _region: str, month: date
    ) -> SupplierSnapshot | None:
        asked.append(month)
        if month == date(2026, 7, 1):
            return None
        return _snapshot(contract, f"{month:%Y-%m}", 0.07)

    out = tmp_path / "gas"
    held = out / ROW / "2026-06.json"
    held.parent.mkdir(parents=True)
    held.write_text("{}")
    summary = await ac.archive(
        out,
        extractors=[_Acme().extractor(fetch_for_month=fetch_for_month)],
        now=NOW,
        sleep=_no_sleep,
        backfill_months=3,
    )
    assert asked == [date(2026, 8, 1), date(2026, 7, 1)]
    assert (summary.backfilled, summary.absent) == (1, 1)
    assert json.loads((out / ROW / "2026-08.json").read_text())["_via"] == "archive"
    assert not (out / ROW / "2026-07.json").exists()
    assert held.read_text() == "{}"


@pytest.mark.parametrize(("answer", "replaced"), [("2026-08", True), ("2026-07", False)])
async def test_backfill_asks_over_a_copy_of_an_earlier_month_s_card(
    tmp_path: Path, web: _Session, answer: str, replaced: bool
) -> None:
    """A month held only as a copy of July's card still in force in it has
    no card of its own yet: the supplier's archive is asked for it, and its
    own card replaces the copy. An answer naming July leaves both rows as
    they were. A month held with its own card is not asked."""
    asked: list[date] = []

    async def fetch_for_month(
        _session: Any, contract: str, _region: str, month: date
    ) -> SupplierSnapshot | None:
        asked.append(month)
        return replace(_snapshot(contract, answer, 0.07), valid_until=None)

    out = tmp_path / "gas"
    (out / ROW).mkdir(parents=True)
    july = json.dumps({"publication_label": "2026-07", "valid_until": None, "_via": "live"})
    for month in ("2026-07", "2026-08"):
        (out / ROW / f"{month}.json").write_text(july)
    summary = await ac.archive(
        out,
        extractors=[_Acme().extractor(fetch_for_month=fetch_for_month)],
        now=NOW,
        sleep=_no_sleep,
        backfill_months=2,
    )
    assert asked == [date(2026, 8, 1)]
    august = json.loads((out / ROW / "2026-08.json").read_text())
    assert (august["publication_label"], august["_via"]) == (
        ("2026-08", "archive") if replaced else ("2026-07", "live")
    )
    assert summary.backfilled == (1 if replaced else 0)
    assert (out / ROW / "2026-07.json").read_text() == july


async def test_backfill_offers_again_a_card_whose_upload_failed(
    tmp_path: Path, web: _Session
) -> None:
    """On 2026-10-20 the uploads stopped at the API's rate limit after the
    rows were pushed. Nothing would download those cards again, so a held
    month whose PDF is not in the manifest is fetched once more for its
    bytes, its row left as it was, until the upload records it."""
    month_url = "https://acme.test/2026-08.pdf"
    web.pages[month_url] = _card("2026-08", "0.07")
    asked: list[date] = []

    async def fetch_for_month(
        session: Any, contract: str, _region: str, month: date
    ) -> SupplierSnapshot | None:
        asked.append(month)
        text = await _pdf.fetch_pdf_rendered(
            session, month_url, variant="plain", timeout=30, render=lambda b: b.decode("ascii")
        )
        return _parse(text, 1.0, contract)

    out = tmp_path / "gas"
    extractor = _Acme().extractor(fetch_for_month=fetch_for_month)
    first = await ac.archive(
        out,
        extractors=[extractor],
        now=NOW,
        sleep=_no_sleep,
        backfill_months=1,
        pdf_dir=tmp_path / "pdfs1",
    )
    assert first.backfilled == 1
    digest = _digest(web.pages[month_url])
    row = out / ROW / "2026-08.json"
    held = row.read_text()
    # The upload failed: the manifest records the live card only.
    live = _digest(web.pages[CARD_URL])
    (out / "pdfs.json").write_text(json.dumps({live: f"gas-2026-09/{live}.pdf"}))

    second = await ac.archive(
        out,
        extractors=[extractor],
        now=NOW + timedelta(days=1),
        sleep=_no_sleep,
        backfill_months=1,
        pdf_dir=tmp_path / "pdfs2",
    )
    assert (second.reoffered, second.backfilled) == (1, 0)
    assert (tmp_path / "pdfs2" / "gas-2026-08" / f"{digest}.pdf").read_bytes() == web.pages[
        month_url
    ]
    assert row.read_text() == held

    (out / "pdfs.json").write_text(
        json.dumps({live: f"gas-2026-09/{live}.pdf", digest: f"gas-2026-08/{digest}.pdf"})
    )
    third = await ac.archive(
        out,
        extractors=[extractor],
        now=NOW + timedelta(days=2),
        sleep=_no_sleep,
        backfill_months=1,
        pdf_dir=tmp_path / "pdfs3",
    )
    assert third.reoffered == 0
    assert asked == [date(2026, 8, 1), date(2026, 8, 1)]


async def test_backfill_offers_again_a_card_an_earlier_ask_already_read(
    tmp_path: Path, web: _Session
) -> None:
    """Bolt's variable card stays in force for months: asked for August, its
    archive answers July's card, filed under July. That ask leaves the card's
    bytes pending, and counted as kept they had July skipped when the
    backfill reached it, then were dropped with the run, no row naming them."""
    july_url = "https://acme.test/card_v1.pdf"
    web.pages[july_url] = _card("2026-07", "0.07")

    async def fetch_for_month(
        session: Any, contract: str, _region: str, month: date
    ) -> SupplierSnapshot | None:
        text = await _pdf.fetch_pdf_rendered(
            session, july_url, variant="plain", timeout=30, render=lambda b: b.decode("ascii")
        )
        return _parse(text, 1.0, contract)

    out = tmp_path / "gas"
    extractor = _Acme().extractor(fetch_for_month=fetch_for_month)
    first = await ac.archive(
        out,
        extractors=[extractor],
        now=NOW,
        sleep=_no_sleep,
        backfill_months=2,
        pdf_dir=tmp_path / "pdfs1",
    )
    assert first.backfilled == 1
    july, live = _digest(web.pages[july_url]), _digest(web.pages[CARD_URL])
    # The upload failed after the live card's.
    (out / "pdfs.json").write_text(json.dumps({live: f"gas-2026-09/{live}.pdf"}))
    second = await ac.archive(
        out,
        extractors=[extractor],
        now=NOW + timedelta(days=1),
        sleep=_no_sleep,
        backfill_months=2,
        pdf_dir=tmp_path / "pdfs2",
    )
    assert second.reoffered == 1
    assert (tmp_path / "pdfs2" / "gas-2026-07" / f"{july}.pdf").read_bytes() == web.pages[july_url]


_BASE = "https://cards.test/download"


# Half a surrogate pair, which pypdf reads off a font whose ToUnicode map
# names one and strict UTF-8 refuses.
_HALF_PAIR = "\ud83d"


class _HalfPairAcme(_Acme):
    """Acme with a card that reads as half a surrogate pair. The parse of a
    region in ``quoted`` copies it into the row."""

    quoted: frozenset[str] = frozenset()

    def render(self, payload: bytes) -> str:
        return f"{_HALF_PAIR} {super().render(payload)}"

    async def fetch(self, session: Any, contract: str, region: str) -> SupplierSnapshot:
        snapshot = await super().fetch(session, contract, region)
        if region not in self.quoted:
            return snapshot
        return replace(snapshot, publication_label=f"{snapshot.publication_label} {_HALF_PAIR}")


async def test_a_card_reading_as_half_a_surrogate_pair_is_stored_as_read(
    tmp_path: Path, web: _Session
) -> None:
    """Such a text raised out of the walk when it was stored: no row of any
    supplier and no stamp, every day the card was served. It is written and
    read back as it was read, so the next walk is served it and a replay
    parses the same string."""
    out = tmp_path / "gas"
    acme = _HalfPairAcme()
    first = await ac.archive(out, extractors=[acme.extractor()], now=NOW, sleep=_no_sleep)
    assert (first.stored, first.failed) == (1, [])
    row = json.loads((out / ROW / "2026-09.json").read_text())
    card = next(s for s in row["_sources"] if s["url"] == CARD_URL)
    text = f"{_HALF_PAIR} {web.pages[CARD_URL].decode('ascii')}"
    assert card_texts.read_text(out / card["text"]) == text
    assert (out / "parser.txt").exists()
    before = _tree(out)

    second = await ac.archive(
        out,
        extractors=[acme.extractor()],
        now=NOW + timedelta(days=1),
        sleep=_no_sleep,
        reparse=True,
    )
    assert (second.unchanged, second.failed) == (1, [])
    assert (second.replayed, second.reparsed, second.unreplayable) == (1, 0, [])
    assert acme.renders == 1
    assert _tree(out) == before


async def test_a_row_no_utf8_file_can_hold_fails_its_card_alone(
    tmp_path: Path, web: _Session
) -> None:
    """A row is read as UTF-8 by every installation, so one quoting half a
    surrogate pair is not written. That is its card's failure: the walk goes
    on to the next card, and the row held from before stays whole, in the
    walk and in a replay."""
    out = tmp_path / "gas"
    acme = _HalfPairAcme()
    acme.regions = frozenset({"flanders", "wallonia"})
    await ac.archive(out, extractors=[acme.extractor()], now=NOW, sleep=_no_sleep)
    flanders = out / "cards/acme/acme_fix/flanders/2026-09.json"
    held = flanders.read_bytes()

    web.pages[CARD_URL] = _card("2026-09", "0.09")
    acme.quoted = frozenset({"flanders"})
    summary = await ac.archive(
        out, extractors=[acme.extractor()], now=NOW, sleep=_no_sleep, reparse=True
    )
    assert [line[:44] for line in summary.failed] == [
        "acme/acme_fix/flanders: UnicodeEncodeError: "
    ]
    assert summary.stored == 1
    assert json.loads((out / ROW / "2026-09.json").read_text())["energy"]["price"] == 0.09
    assert [line.split(": ")[:2] for line in summary.unreplayable] == [
        ["acme/acme_fix/flanders/2026-09", "UnicodeEncodeError"]
    ]
    assert summary.replayed == 1
    assert flanders.read_bytes() == held
    assert (out / "parser.txt").exists()


def test_a_table_no_utf8_file_can_hold_leaves_the_one_held(tmp_path: Path) -> None:
    """The index tables, the manifest and the other tables are written the
    same way as a row: a value holding half a surrogate pair raised once the
    file had been opened for writing, and left it empty."""
    path = tmp_path / "indices" / "acme.json"
    assert ac._write_json(path, {"TTF": {"2026-08": 61.72}})
    held = path.read_bytes()
    with pytest.raises(UnicodeEncodeError):
        ac._write_json(path, {f"TTF {_HALF_PAIR}": {"2026-09": 61.72}})
    assert path.read_bytes() == held


async def test_a_card_no_reader_could_read_is_kept_and_named(tmp_path: Path, web: _Session) -> None:
    """A live card that downloaded and did not parse was dropped with the
    run. It is kept under the month of the run and named on the sheet, a
    cell with the PDF and no JSON, until a month of it parses."""
    out, pdfs = tmp_path / "gas", tmp_path / "pdfs"
    web.pages[CARD_URL] = b"%PDF-1.4 a layout no reader knows"
    digest = _digest(web.pages[CARD_URL])
    summary = await ac.archive(
        out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep, pdf_dir=pdfs
    )
    assert summary.failed
    assert not (out / ROW / "2026-09.json").exists()
    assert json.loads((out / "unparsed.json").read_text()) == {
        "acme/acme_fix/wallonia/2026-09": [{"url": CARD_URL, "pdf": digest}]
    }
    assert (pdfs / "gas-2026-09" / f"{digest}.pdf").read_bytes() == web.pages[CARD_URL]
    (out / "pdfs.json").write_text(json.dumps({digest: f"gas-2026-09/{digest}.pdf"}))
    ac._write_coverage(out, _BASE, None)
    sheet = (out / "coverage" / "acme.md").read_text()
    assert (
        f"| acme_fix | wallonia | [pdf]({_BASE}/gas-2026-09/{digest}.pdf) (not parsed) |" in sheet
    )

    # The day the card parses, the month has a row and the entry goes.
    web.pages[CARD_URL] = _card("2026-09", "0.08")
    await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep, pdf_dir=pdfs)
    assert (out / ROW / "2026-09.json").exists()
    assert not (out / "unparsed.json").exists()


async def test_a_stand_in_is_not_kept_as_the_supplier_s_publication(
    tmp_path: Path, web: _Session
) -> None:
    """energie.be's table carries Trevion's TTF_RLP for the months its own
    document has not reached. Its index file keeps what energie.be publishes;
    Trevion's file keeps Trevion's."""
    out = tmp_path / "gas"

    async def fetch_index(_session: Any) -> dict[str, dict[str, float]]:
        return {"TTF_RLP": {"2026-08": 61.7}, "TTF_RLP stand-in": {"2026-09": 75.35}}

    await ac.archive(
        out, extractors=[_Acme().extractor(fetch_index=fetch_index)], now=NOW, sleep=_no_sleep
    )
    assert json.loads((out / "indices" / "acme.json").read_text()) == {"TTF_RLP": {"2026-08": 61.7}}


async def test_a_past_card_its_reader_refused_is_named_under_its_month(
    tmp_path: Path, web: _Session
) -> None:
    """A reader answers None for a past month whose card it would not read,
    so no error reaches the walk: Belvus's cards of January to April 2026
    were dropped that way. Such a card is named under the month asked and
    filed there; a card of another month read on the way is not, its own
    row names it, and a card no row names is kept under the month of the
    run."""
    old_url = "https://acme.test/2026-08/card.pdf"
    aside_url = "https://acme.test/notes.pdf"
    web.pages[old_url] = b"%PDF-1.4 the older layout"
    web.pages[aside_url] = b"%PDF-1.4 notes the reader reads and keeps no row of"

    async def fetch_for_month(
        session: Any, contract: str, _region: str, month: date
    ) -> SupplierSnapshot | None:
        url = old_url if month == date(2026, 8, 1) else CARD_URL
        text = await _pdf.fetch_pdf_rendered(
            session, url, variant="plain", timeout=30, render=lambda b: b.decode("ascii")
        )
        if month == date(2026, 7, 1):
            await _pdf.fetch_pdf_rendered(
                session, aside_url, variant="plain", timeout=30, render=lambda b: b.decode()
            )
        try:
            snap = _parse(text, 1.0, contract)
        except ExtractorError:
            return None
        return snap if snap.publication_label == f"{month:%Y-%m}" else None

    out, pdfs = tmp_path / "gas", tmp_path / "pdfs"
    extractor = _Acme().extractor(fetch_for_month=fetch_for_month)
    summary = await ac.archive(
        out,
        extractors=[extractor],
        now=NOW,
        sleep=_no_sleep,
        backfill_months=2,
        pdf_dir=pdfs,
    )
    assert (summary.stored, summary.backfilled, summary.absent) == (1, 0, 2)
    old, aside = _digest(web.pages[old_url]), _digest(web.pages[aside_url])
    # July read the live card and the notes: the live row names the one.
    assert json.loads((out / "unparsed.json").read_text()) == {
        "acme/acme_fix/wallonia/2026-08": [{"url": old_url, "pdf": old}],
        "acme/acme_fix/wallonia/2026-07": [{"url": aside_url, "pdf": aside}],
    }
    assert (pdfs / "gas-2026-08" / f"{old}.pdf").exists()
    assert (pdfs / "gas-2026-07" / f"{aside}.pdf").exists()

    # The day the reader reads it, the month has a row and the entry goes.
    web.pages[old_url] = _card("2026-08", "0.07")
    await ac.archive(
        out,
        extractors=[extractor],
        now=NOW,
        sleep=_no_sleep,
        backfill_months=2,
        pdf_dir=tmp_path / "pdfs2",
    )
    assert (out / ROW / "2026-08.json").exists()
    assert set(json.loads((out / "unparsed.json").read_text())) == {
        "acme/acme_fix/wallonia/2026-07"
    }


async def test_bytes_no_row_names_go_under_the_month_of_the_run(
    tmp_path: Path, web: _Session
) -> None:
    """An index publication read as a PDF is named by no row: its figures go
    to indices/, and its bytes were dropped with the run. They are kept
    under the month of the run, and are no card to name on the sheet."""
    sheet_url = "https://acme.test/indexatieparameters.pdf"
    web.pages[sheet_url] = b"%PDF-1.4 TTF 2026-08 31,5"

    async def fetch_index(session: Any) -> dict[str, dict[str, float]]:
        await _pdf.fetch_pdf_rendered(
            session, sheet_url, variant="plain", timeout=30, render=lambda b: b.decode()
        )
        return {"TTF": {"2026-08": 31.5}}

    out, pdfs = tmp_path / "gas", tmp_path / "pdfs"
    await ac.archive(
        out,
        extractors=[_Acme().extractor(fetch_index=fetch_index)],
        now=NOW,
        sleep=_no_sleep,
        pdf_dir=pdfs,
    )
    sheet = _digest(web.pages[sheet_url])
    assert (pdfs / "gas-2026-09" / f"{sheet}.pdf").read_bytes() == web.pages[sheet_url]
    assert json.loads((out / "indices" / "acme.json").read_text()) == {"TTF": {"2026-08": 31.5}}
    assert not (out / "unparsed.json").exists()


async def test_backfill_files_a_card_under_the_month_it_names(
    tmp_path: Path, web: _Session
) -> None:
    """A card in force from July still answers for August. It is filed under
    July once, the month a replay asks it for again, and a card from before
    the retention is not stored only to be pruned."""
    asked: list[date] = []

    async def fetch_for_month(
        _session: Any, contract: str, _region: str, month: date
    ) -> SupplierSnapshot | None:
        asked.append(month)
        label = "2026-07" if month >= date(2026, 7, 1) else "2025-01"
        return _snapshot(contract, label, 0.07)

    out = tmp_path / "gas"
    summary = await ac.archive(
        out,
        extractors=[_Acme().extractor(fetch_for_month=fetch_for_month)],
        now=NOW,
        sleep=_no_sleep,
        keep_months=12,
        backfill_months=3,
    )
    assert asked == [date(2026, 8, 1), date(2026, 6, 1)]
    assert summary.backfilled == 1
    row = json.loads((out / ROW / "2026-07.json").read_text())
    assert (row["_via"], row["publication_label"]) == ("archive", "2026-07")
    assert not (out / ROW / "2026-08.json").exists()
    assert not (out / ROW / "2025-01.json").exists()


async def test_a_parser_change_replays_the_stored_months_on_their_capture_day(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In October a parser fix doubles what the card is read as. September's
    row is parsed again from its own stored texts, on its capture day and
    without a request, and keeps the day it was captured."""
    out = tmp_path / "gas"
    await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep)
    web.pages[CARD_URL] = _card("2026-10", "0.09")
    fixed = _Acme(factor=2.0)
    monkeypatch.setattr(ac, "_parser_digest", lambda: "a parser that changed")

    summary = await ac.archive(
        out,
        extractors=[fixed.extractor()],
        now=datetime(2026, 10, 2, 6, tzinfo=UTC),
        sleep=_no_sleep,
    )
    september = json.loads((out / ROW / "2026-09.json").read_text())
    assert september["energy"]["price"] == pytest.approx(0.16)
    assert september["_seen_on"] == "2026-09-11"
    assert (summary.replayed, summary.reparsed) == (2, 1)
    # The live walk on the real clock, then each replay on its row's day.
    assert fixed.days[1:] == [date(2026, 9, 11), date(2026, 10, 2)]
    assert len(web.asked) == 4
    assert (out / "parser.txt").read_text().splitlines()[0] == "a parser that changed"


async def test_a_row_the_parser_now_refuses_is_removed(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parser fix that refuses a kind of card it once misread: the row
    stored from the misread is removed, so no installation bills on it."""
    out = tmp_path / "gas"
    await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep)
    assert (out / ROW / "2026-09.json").exists()

    class _Stricter(_Acme):
        async def fetch(self, session: Any, contract: str, region: str) -> SupplierSnapshot:
            await super().fetch(session, contract, region)
            raise ExtractorError("Acme: this card prints the network table of 2025")

    monkeypatch.setattr(ac, "_parser_digest", lambda: "a parser that changed")
    summary = await ac.archive(
        out,
        extractors=[_Stricter().extractor()],
        now=datetime(2026, 9, 12, 6, tzinfo=UTC),
        sleep=_no_sleep,
    )
    assert not (out / ROW / "2026-09.json").exists()
    assert summary.refused and summary.refused[0].startswith("acme/acme_fix/wallonia/2026-09")
    # Read off its text layer: not the OCR's.
    assert not summary.ocr_failed


@pytest.mark.parametrize("parser_refuses", [False, True])
async def test_a_reader_that_lays_a_card_out_otherwise_removes_no_row(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch, parser_refuses: bool
) -> None:
    """pypdf 7.2.0 joined the texts of a line, and no Mega card parsed: the
    row held was read right, so the parser is asked of the text it was read
    from. Refused there too, the row goes."""
    out, pdfs = tmp_path / "gas", tmp_path / "pdfs"

    def readers(line: str) -> None:
        for module in (ac, card_texts):
            monkeypatch.setattr(module, "readers_line", lambda: line)

    readers("pypdf==7.1.0")
    await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep, pdf_dir=pdfs)
    before = (out / ROW / "2026-09.json").read_bytes()
    web.pages[CARD_URL] = _card("2026-10", "0.10")

    def joined(payload: bytes) -> str:
        return payload.decode("ascii").replace("0.08", "")

    class _Stricter(_Acme):
        async def fetch(self, session: Any, contract: str, region: str) -> SupplierSnapshot:
            snapshot = await super().fetch(session, contract, region)
            if snapshot.publication_label == "2026-09":
                raise ExtractorError("Acme: this card prints the network table of 2025")
            return snapshot

    monkeypatch.setitem(ac._RENDERERS, "plain", joined)
    readers("pypdf==7.2.0")
    acme = _Stricter() if parser_refuses else _Acme()
    summary = await ac.archive(
        out,
        extractors=[acme.extractor()],
        now=datetime(2026, 10, 2, 6, tzinfo=UTC),
        sleep=_no_sleep,
        pdf_dir=pdfs,
    )
    (line,) = summary.unreplayable
    assert line.startswith("acme/acme_fix/wallonia/2026-09: not read by the readers installed: ")
    if parser_refuses:
        assert not (out / ROW / "2026-09.json").exists()
        assert len(summary.refused) == 1
        return
    assert summary.refused == []
    assert json.loads((out / ROW / "2026-09.json").read_text()) == json.loads(before)


async def test_a_card_embedded_in_an_answer_keeps_its_row_through_a_reader_change(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OCTA+'s archive hands its card over inside JSON, so the parse asks
    the render hook for the text, which made it afresh."""
    out, pdfs = tmp_path / "gas", tmp_path / "pdfs"
    # Long enough to be folded out of the stored answer, as a card is.
    card = _card("2026-09", "0.08") + b" " * 600
    web.pages[CARD_URL] = json.dumps({"sheet": base64.b64encode(card).decode()}).encode()

    class _Sheet(_Acme):
        async def fetch(self, session: Any, contract: str, region: str) -> SupplierSnapshot:
            sheet = base64.b64decode(json.loads(await _pdf.fetch_text(session, CARD_URL))["sheet"])
            text = await _pdf.render_pdf("plain", CARD_URL, sheet, self.render)
            return _parse(text, self.factor, contract)

    def readers(line: str) -> None:
        for module in (ac, card_texts):
            monkeypatch.setattr(module, "readers_line", lambda: line)

    readers("pypdf==7.1.0")
    await ac.archive(out, extractors=[_Sheet().extractor()], now=NOW, sleep=_no_sleep, pdf_dir=pdfs)
    before = json.loads((out / ROW / "2026-09.json").read_text())
    readers("pypdf==7.2.0")
    monkeypatch.setitem(
        ac._RENDERERS, "plain", lambda payload: payload.decode("ascii").replace("0.08", "")
    )
    summary = await ac.archive(
        out,
        only=frozenset({"nobody"}),
        extractors=[_Sheet().extractor()],
        now=datetime(2026, 10, 2, 6, tzinfo=UTC),
        sleep=_no_sleep,
        pdf_dir=pdfs,
    )
    assert summary.refused == []
    assert len(summary.unreplayable) == 1
    # The row still names the reader of the text it holds.
    assert json.loads((out / ROW / "2026-09.json").read_text()) == before


class _Renamed(_Acme):
    """A supplier whose resolver was taught the new name of its card, as
    Elegant's was on 3 November 2026: it asks the listing for a name the
    stored one never held, and does not come to the card."""

    async def fetch(self, session: Any, contract: str, region: str) -> SupplierSnapshot:
        if "card-2026.pdf" not in await _pdf.fetch_text(session, LISTING_URL):
            raise CardNotListedError("Acme: no Fix card on the listing")
        return await super().fetch(session, contract, region)


async def _replay_kept(
    out: Path, extractor: SupplierExtractor, monkeypatch: pytest.MonkeyPatch
) -> str:
    """Replay September's row through ``extractor`` and return the one line
    it is reported not replayable with, the row left as it was."""
    before = (out / ROW / "2026-09.json").read_bytes()
    monkeypatch.setattr(ac, "_parser_digest", lambda: "a parser that changed")
    summary = await ac.archive(
        out, only=frozenset({"nobody"}), extractors=[extractor], now=NOW, sleep=_no_sleep
    )
    assert (out / ROW / "2026-09.json").read_bytes() == before
    assert (summary.replayed, summary.refused) == (0, [])
    (line,) = summary.unreplayable
    return str(line)


async def test_a_row_whose_card_the_resolver_no_longer_finds_is_kept(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The parse gave up on the stored listing before it read the card, so
    the card was never judged: the row of a closed month is not removed for
    it, as Elegant's three rows of October 2026 were."""
    out = tmp_path / "gas"
    await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep)
    line = await _replay_kept(out, _Renamed().extractor(), monkeypatch)
    assert line == (
        "acme/acme_fix/wallonia/2026-09: the row's card was not read: "
        "Acme: no Fix card on the listing"
    )


async def test_a_replay_asks_the_supplier_s_own_fetch(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The registry wraps a fetch in the search for a card that moved. On a
    row's texts the search reads the card the stored listing names and
    turns it down for the month of the capture day, which made the row look
    refused. The replay asks the supplier's own fetch."""
    out = tmp_path / "gas"
    await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep)
    renamed = _Renamed()

    @functools.wraps(renamed.fetch)
    async def fetch_or_moved(session: Any, contract: str, region: str) -> SupplierSnapshot:
        try:
            return await renamed.fetch(session, contract, region)
        except CardNotListedError:
            await _pdf.fetch_pdf_rendered(
                session, CARD_URL, variant="plain", timeout=30, render=renamed.render
            )
            raise

    searching = replace(renamed.extractor(), fetch=fetch_or_moved)
    assert "the row's card was not read" in await _replay_kept(out, searching, monkeypatch)


@pytest.mark.parametrize("reads_card", [False, True])
async def test_a_mirrored_row_goes_only_when_its_card_was_read(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch, reads_card: bool
) -> None:
    """A supplier's archive answers None for a month it has no card for.
    Replayed, that removes the row when the card was read and is no longer
    this month's, and keeps it when the stored answer was not understood
    and the card never read."""
    index_url, month_url = "https://acme.test/archive?month=2026-08", "https://acme.test/08.pdf"
    web.pages[index_url] = b"offers"
    web.pages[month_url] = _card("2026-08", "0.07")
    understood = [True]

    async def fetch_for_month(
        session: Any, contract: str, _region: str, _month: date
    ) -> SupplierSnapshot | None:
        await _pdf.fetch_text(session, index_url)
        if not (understood[0] or reads_card):
            return None
        text = await _pdf.fetch_pdf_rendered(
            session, month_url, variant="plain", timeout=30, render=lambda b: b.decode("ascii")
        )
        if not understood[0]:
            return None
        return replace(_parse(text, 1.0, contract), source_url=month_url)

    out = tmp_path / "gas"
    extractor = _Acme().extractor(fetch_for_month=fetch_for_month)
    await ac.archive(out, extractors=[extractor], now=NOW, sleep=_no_sleep, backfill_months=1)
    august = out / ROW / "2026-08.json"
    before = august.read_bytes()
    understood[0] = False
    summary = await ac.archive(out, extractors=[extractor], now=NOW, sleep=_no_sleep, reparse=True)
    label = "acme/acme_fix/wallonia/2026-08"
    if reads_card:
        assert not august.exists()
        assert summary.refused == [f"{label}: the parse no longer gives this month's card"]
    else:
        assert august.read_bytes() == before
        assert summary.refused == []
        assert summary.unreplayable == [
            f"{label}: the row's card was not read: the parse no longer gives this month's card"
        ]


async def test_a_row_naming_no_source_as_its_card_goes_on_any_refusal(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Which source is the card cannot be told for such a row, so whatever
    the parse read before it refused counts as the card."""
    out = tmp_path / "gas"
    await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep)
    path = out / ROW / "2026-09.json"
    row = json.loads(path.read_text())
    path.write_text(json.dumps({**row, "source_url": "https://acme.test/elsewhere.pdf"}))
    monkeypatch.setattr(ac, "_parser_digest", lambda: "a parser that changed")
    summary = await ac.archive(
        out,
        only=frozenset({"nobody"}),
        extractors=[_Renamed().extractor()],
        now=NOW,
        sleep=_no_sleep,
    )
    assert not path.exists()
    assert len(summary.refused) == 1


@pytest.mark.parametrize(
    "contracts",
    [
        (),
        (Contract(id="acme_fix", label="Acme Fix", kind="fixed", regions=frozenset({"flanders"})),),
    ],
)
async def test_a_row_of_a_contract_no_longer_sold_there_is_kept(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch, contracts: tuple[Contract, ...]
) -> None:
    """The supplier no longer lists the contract, or stopped selling it in
    the region: its rows still price an earlier contract on it, and are not
    taken for rows the parser refuses."""
    out = tmp_path / "gas"
    await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep)

    async def refuse(_session: Any, contract: str, region: str) -> SupplierSnapshot:
        raise ExtractorError(f"Acme {contract}: not sold in region {region!r}")

    withdrawn = replace(_Acme().extractor(), contracts=contracts, fetch=refuse)
    monkeypatch.setattr(ac, "_parser_digest", lambda: "a parser that changed")
    summary = await ac.archive(
        out, extractors=[withdrawn], now=datetime(2026, 9, 12, 6, tzinfo=UTC), sleep=_no_sleep
    )
    assert (out / ROW / "2026-09.json").exists()
    assert not summary.refused


_AUGUST_URL = "https://acme.test/2026-08.pdf"


class _Withdrawn(_Acme):
    """Acme once it withdrew its contract. Its fetch refuses the product
    outright, as every supplier's does, and only its archive reads the
    cards: a past month's at its own address, the last month's where the
    listing linked it. ``how`` is what a parser change makes of a card."""

    def __init__(self, factor: float = 1.0, how: str = "read") -> None:
        super().__init__(factor)
        self.how = how

    async def fetch(self, session: Any, contract: str, region: str) -> SupplierSnapshot:
        raise ExtractorError(
            f"Acme withdrew {contract} on 2026-09-12: only its past cards are read"
        )

    async def fetch_for_month(
        self, session: Any, contract: str, _region: str, month: date
    ) -> SupplierSnapshot | None:
        if self.how == "asks the archive's listing":
            await _pdf.fetch_text(session, "https://acme.test/archive")
        url = CARD_URL if month == date(2026, 9, 1) else _AUGUST_URL
        text = await _pdf.fetch_pdf_rendered(
            session, url, variant="plain", timeout=30, render=self.render
        )
        if self.how == "refuses the card":
            raise ExtractorError("Acme: this card prints the network table of 2025")
        if self.how == "crashes":
            raise ValueError("no figure")
        if self.how == "gives none":
            return None
        snapshot = replace(_parse(text, self.factor, contract), source_url=url)
        if self.how == "reads another month":
            return replace(snapshot, publication_label="2026-07")
        return snapshot

    def extractor(self, **kwargs: Any) -> SupplierExtractor:
        contract = Contract(
            id="acme_fix",
            label="Acme Fix",
            kind="fixed",
            regions=self.regions,
            withdrawn=date(2026, 9, 12),
        )
        sold = super().extractor(fetch_for_month=self.fetch_for_month, **kwargs)
        return replace(sold, contracts=(contract,))


async def _sold_then_withdrawn(out: Path, web: _Session) -> dict[str, bytes]:
    """September's row captured while Acme sold the contract and August's
    mirrored from its archive, each as stored."""
    web.pages[_AUGUST_URL] = _card("2026-08", "0.07")
    selling = _Acme().extractor(fetch_for_month=_Withdrawn().fetch_for_month)
    await ac.archive(out, extractors=[selling], now=NOW, sleep=_no_sleep, backfill_months=1)
    return {month: (out / ROW / f"{month}.json").read_bytes() for month in ("2026-08", "2026-09")}


async def test_a_withdrawn_contract_s_rows_are_parsed_again(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Skipped, such rows stayed on the parse of the day they were written:
    OCTA+'s Flux rows never named the fields grossed on VAT. They are
    replayed through the supplier's archive, the one way to a withdrawn
    product's cards, the row captured while it was sold as well, from their
    stored texts and without a request."""
    out = tmp_path / "gas"
    await _sold_then_withdrawn(out, web)
    asked = len(web.asked)
    monkeypatch.setattr(ac, "_parser_digest", lambda: "a parser that changed")
    summary = await ac.archive(
        out, extractors=[_Withdrawn(factor=2.0).extractor()], now=NOW, sleep=_no_sleep
    )
    assert len(web.asked) == asked
    assert (summary.replayed, summary.reparsed) == (2, 2)
    assert (summary.unreplayable, summary.refused) == ([], [])
    august = json.loads((out / ROW / "2026-08.json").read_text())
    september = json.loads((out / ROW / "2026-09.json").read_text())
    assert (august["energy"]["price"], august["_via"]) == (pytest.approx(0.14), "archive")
    assert (september["energy"]["price"], september["_via"]) == (pytest.approx(0.16), "live")
    assert september["_seen_on"] == "2026-09-11"
    # The live row goes on naming the page it was captured with.
    assert [source["url"] for source in september["_sources"]] == [LISTING_URL, CARD_URL]


@pytest.mark.parametrize(
    ("how", "reason"),
    [
        ("refuses the card", "the contract is withdrawn: Acme: this card prints"),
        ("gives none", "the contract is withdrawn: the parse no longer gives this month's card"),
        (
            "reads another month",
            "the contract is withdrawn: the parse no longer gives this month's card",
        ),
        ("asks the archive's listing", "a replay is offline: https://acme.test/archive"),
        ("crashes", "ValueError: no figure"),
    ],
)
async def test_a_withdrawn_contract_s_row_is_never_removed(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch, how: str, reason: str
) -> None:
    """Nothing can fetch a withdrawn product's card again, and it still
    prices the contracts signed on it. Whatever the parse makes of it now,
    the row stays byte for byte and the reason is reported; it never comes
    back as another month's card."""
    out = tmp_path / "gas"
    stored = await _sold_then_withdrawn(out, web)
    monkeypatch.setattr(ac, "_parser_digest", lambda: "a parser that changed")
    summary = await ac.archive(
        out, extractors=[_Withdrawn(factor=2.0, how=how).extractor()], now=NOW, sleep=_no_sleep
    )
    for month, row in stored.items():
        assert (out / ROW / f"{month}.json").read_bytes() == row
    assert (summary.replayed, summary.refused) == (0, [])
    assert len(summary.unreplayable) == 2
    assert all(reason in line for line in summary.unreplayable)


async def test_a_row_the_parser_cannot_rebuild_offline_is_left_as_it_was(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "gas"
    await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep)
    before = (out / ROW / "2026-09.json").read_bytes()

    class _Wider(_Acme):
        async def fetch(self, session: Any, contract: str, region: str) -> SupplierSnapshot:
            await _pdf.fetch_text(session, "https://acme.test/a-page-the-row-never-read")
            return await super().fetch(session, contract, region)

    monkeypatch.setattr(ac, "_parser_digest", lambda: "a parser that changed")
    summary = await ac.archive(
        out,
        only=frozenset({"nobody"}),
        extractors=[_Wider(factor=2.0).extractor()],
        now=NOW,
        sleep=_no_sleep,
    )
    assert (out / ROW / "2026-09.json").read_bytes() == before
    assert summary.replayed == 0
    assert len(summary.unreplayable) == 1
    assert "a replay is offline" in summary.unreplayable[0]
    assert not summary.download_failed


class _Reissued(_Acme):
    """A supplier that keeps each card it uploaded again beside the earlier
    ones, as Drupal does, and asks for the names in turn before reading the
    newest that answers, as EnergyVision's fetch does."""

    async def fetch(self, session: Any, contract: str, region: str) -> SupplierSnapshot:
        newest = CARD_URL
        for upload in range(3):
            name = CARD_URL.removesuffix(".pdf") + f"_{upload}.pdf"
            try:
                await _pdf.head_or_raise(session, name)
            except ExtractorError:
                break
            newest = name
        text = await _pdf.fetch_pdf_rendered(
            session, newest, variant="plain", timeout=30, render=self.render
        )
        return _parse(text, self.factor, contract)


async def test_a_replay_answers_the_names_a_parse_asks_for(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row read the second upload after the first. The replay answers a
    HEAD for it and for the uploads before it, and 404 for the next name,
    so the parse comes to the card the row read without a request."""
    out = tmp_path / "gas"
    second = CARD_URL.removesuffix(".pdf") + "_1.pdf"
    web.pages[CARD_URL.removesuffix(".pdf") + "_0.pdf"] = _card("2026-09", "0.07")
    web.pages[second] = _card("2026-09", "0.08")
    await ac.archive(out, extractors=[_Reissued().extractor()], now=NOW, sleep=_no_sleep)
    row = json.loads((out / ROW / "2026-09.json").read_text())
    assert [source["url"] for source in row["_sources"]] == [second]
    asked = len(web.asked)

    monkeypatch.setattr(ac, "_parser_digest", lambda: "a parser that changed")
    summary = await ac.archive(
        out,
        only=frozenset({"nobody"}),
        extractors=[_Reissued(factor=2.0).extractor()],
        now=NOW,
        sleep=_no_sleep,
    )
    assert (summary.replayed, summary.reparsed) == (1, 1)
    assert not summary.unreplayable
    row = json.loads((out / ROW / "2026-09.json").read_text())
    assert row["energy"]["price"] == pytest.approx(0.16)
    assert len(web.asked) == asked


# The real one, taken before the conftest's patch is in place.
_INDEX_FILES = _energyvision_index.index_files


class _ReadsTheIndex(_Acme):
    """A supplier whose fetch asks EnergyVision's document index first, as
    the EnergyVision provider does, noting what it holds."""

    def __init__(self, held: list[dict[int, str]], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.held = held

    async def fetch(self, session: Any, contract: str, region: str) -> SupplierSnapshot:
        self.held.append(await _energyvision_index.index_files(session))
        return await super().fetch(session, contract, region)


async def test_a_replay_gives_the_index_the_row_s_own_cards(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not the index the live walk left held for the process: the row read
    no EnergyVision card, so its replay's index holds none."""
    live = {8562: "/sites/default/files/2026-12/EV-1226-GSG-nl-2_0412.pdf"}
    script = _energyvision_index._Script(live, 8562, "", 12)
    held_now = _energyvision_index._Held(
        script=script, script_at=float("inf"), walked_at=float("inf")
    )
    monkeypatch.setattr(_energyvision_index, "_HELD", held_now)
    monkeypatch.setattr(_energyvision_index, "index_files", _INDEX_FILES)
    out = tmp_path / "gas"
    web.pages[CARD_URL] = _card("2026-09", "0.08")
    seen: list[dict[int, str]] = []
    await ac.archive(out, extractors=[_ReadsTheIndex(seen).extractor()], now=NOW, sleep=_no_sleep)
    monkeypatch.setattr(ac, "_parser_digest", lambda: "a parser that changed")
    summary = await ac.archive(
        out,
        only=frozenset({"nobody"}),
        extractors=[_ReadsTheIndex(seen, factor=2.0).extractor()],
        now=NOW,
        sleep=_no_sleep,
    )
    assert (summary.replayed, summary.reparsed) == (1, 1)
    assert seen == [live, {}]


def test_a_replay_answers_a_number_the_walk_moved_past_with_a_404() -> None:
    """Bolt's Plenty cards have no version 12: the walk read 14, 13 and 11,
    and moved past 12 on its 404. Offline, 12 answers 404 again and the row
    replays; a number outside those read is never asked of a site."""
    files = "https://files.boltenergie.be/pricelists/var/plenty_res_ng_fr_{}.pdf"
    offline = ac._Offline(files.format(n) for n in (11, 13, 14))
    assert offline.get(files.format(12)).status == 404
    for outside in (10, 15):
        with pytest.raises(aiohttp.ClientConnectionError):
            offline.get(files.format(outside))


async def test_a_replay_answers_a_later_month_s_card_with_a_404() -> None:
    """Brusol's row of December 2026, captured on 1 January 2027: its page
    linked the card in English alone, so the walk asked for January's Dutch
    card first, in both upload folders, and came to December's on their 404s.
    Offline it comes to December's again; an earlier month's card and another
    product's are never asked of a site."""
    files = "https://www.brusol.be/sites/default/files/{}-BXL-nl.pdf"
    read = files.format("2026-11/EV-1226-GSG")
    offline: Any = ac._Offline([read])
    for folder in ("2027-01", "2026-12"):
        assert offline.get(files.format(f"{folder}/EV-0127-GSG")).status == 404
    for never in ("2026-10/EV-1126-GSG", "2027-01/EV-0127-GS1JVG", "2026-12/EV-GSG"):
        with pytest.raises(aiohttp.ClientConnectionError):
            offline.get(files.format(never))
    english = read.replace("-nl.pdf", "-en.pdf")
    memo = {
        energyvision._BRUSOL_PAGE_URL: f'<a href="{english}">Card</a>',
        f"layout\0{read}": "month 2026-12 price 0.08",
    }
    asked: list[str] = []

    def parse(contract: str, _region: str, text: str, *, source_url: str) -> SupplierSnapshot:
        asked.append(source_url)
        return replace(_parse(text, 1.0, contract), source_url=source_url)

    with (
        freeze_time("2027-01-01T12:00:00+01:00"),
        ac.memoise_text_fetches(memo),
        patch.object(energyvision, "parse_snapshot", parse),
    ):
        snapshot = await energyvision.fetch(offline, "energyvision_gas", REGION_BRUSSELS)
    assert (snapshot.source_url, asked) == (read, [read])


async def test_a_replay_comes_to_the_card_a_mega_row_read() -> None:
    """Mega's cards of a month are asked for by HEAD, the last day first: a
    row filed on the card of 6 March goes on being read from it, whatever
    card Mega has for a later day."""
    card = "https://my.mega.be/resources/tarif/Mega-FR-NG-B2C-WL-{}-Fixed.pdf"
    read = card.format("032026-Smart0603")
    offline: Any = ac._Offline([read])
    current = card.format("092026-Smart0809")
    assert await mega._last_issue(offline, current, date(2026, 3, 31)) == read
    assert await mega._last_issue(offline, current, date(2026, 2, 28)) is None


_REPLAYED = Path(__file__).parent / "fixtures" / "archive_replay"
_FRANK_JN = _REPLAYED / "frank_jn"
_FRANK_JN_ROW = Path("cards/frank/frank_variable_jn/flanders/2026-12.json")


async def test_a_replay_names_the_card_a_waiver_takes_its_fee_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Frank's JN card of December 2026 waives its subscription and bills the
    fee of October's card, which its row names with October's query among
    its four sources. Frank keeps the fee it read in a cache, which the live
    walk had filled by the time the rows were replayed in the same run: the
    replay read no October card and rewrote the row with two sources."""
    out = tmp_path / "gas"
    shutil.copytree(_FRANK_JN, out)
    path = out / _FRANK_JN_ROW
    before = json.loads(path.read_text())
    monkeypatch.setattr(frank, "_NAMED_FEES", {("frank_variable_jn", date(2026, 10, 1)): 26.04})
    summary = await _replay_stored(path, out, monkeypatch)
    assert not summary.unreplayable
    assert json.loads(path.read_text()) == before


async def _replay_stored(
    path: Path, out: Path, monkeypatch: pytest.MonkeyPatch, **changed: Any
) -> Any:
    """Replay one row of the archive at ``out`` with its supplier's own
    reader, ``changed`` where the test says."""
    row = json.loads(path.read_text())
    readers = next(s["readers"] for s in row["_sources"] if "readers" in s)
    monkeypatch.setattr(ac, "readers_line", lambda: readers)

    async def kept(_digest: str) -> bytes:
        raise AssertionError("every text is the readers' own: no card is rendered again")

    summary = ac._Summary()
    registry = {ex.id: ex for ex in ac.all_extractors()}
    registry[row["supplier"]] = replace(registry[row["supplier"]], **changed)
    # The clock pinned to the row's capture day, as the replay pins it.
    with freeze_time(f"{row['_seen_on']}T12:00:00+01:00", tick=True):
        await ac._replay_row(path, registry, ac._Cards(out, None), kept, summary)
    return summary


@pytest.mark.parametrize("changed", [{}, {"fetch_for_month": None}], ids=["listing", "no archive"])
async def test_a_withdrawn_contract_s_live_row_is_read_from_its_own_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: dict[str, Any]
) -> None:
    """OCTA+ withdrew Eco Boost Fix on 1 January 2027. Its December card was
    captured live, and OCTA+'s archive answers a listing the row never read,
    so the row could not be replayed and no parser fix reached it. Here its
    price was misread, and the replay puts it right from the stored card."""
    out = tmp_path / "gas"
    shutil.copytree(_REPLAYED / "octaplus_ecoboost", out)
    path = out / "cards/octaplus/octaplus_ecoboostfix/flanders/2026-12.json"
    right = json.loads(path.read_text())
    # Captured with the page that linked it, which the row goes on naming.
    page = {
        "text": ac._write_text(out, "2026-12", "the page"),
        "url": "https://www.octaplus.be/tarifs",
        "variant": "text",
    }
    right["_sources"].insert(0, page)
    wrong = {**right, "energy": {**right["energy"], "price": 1.0}}
    path.write_text(json.dumps(wrong))
    summary = await _replay_stored(path, out, monkeypatch, **changed)
    assert (summary.replayed, summary.reparsed, summary.unreplayable) == (1, 1, [])
    assert json.loads(path.read_text()) == right


@pytest.mark.parametrize("cards", [2, 1])
async def test_a_withdrawn_contract_s_row_of_two_cards_is_not_read_from_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cards: int
) -> None:
    """Were Frank's JN withdrawn, its December card read on its own would
    lose the subscription it waives, which October's card names: the row
    stays byte for byte and is reported. So does a row that names its own
    card alone, as those of November and December first did."""
    out = tmp_path / "gas"
    shutil.copytree(_FRANK_JN, out)
    path = out / _FRANK_JN_ROW
    if cards == 1:
        row = json.loads(path.read_text())
        row["_sources"] = [s for s in row["_sources"] if s["url"] == row["source_url"]]
        path.write_text(json.dumps(row))
    before = path.read_bytes()
    gone = tuple(replace(c, withdrawn=date(2027, 1, 1)) for c in frank.EXTRACTOR.contracts)
    for month, reason in (
        (frank.EXTRACTOR.fetch_for_month, "a replay is offline"),
        (None, "the supplier keeps no archive now"),
    ):
        summary = await _replay_stored(
            path, out, monkeypatch, contracts=gone, fetch_for_month=month
        )
        assert summary.replayed == 0
        assert [reason in line for line in summary.unreplayable] == [True]
        assert path.read_bytes() == before


async def test_a_row_mirrored_from_an_archive_is_not_read_from_its_own_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An archive can change what the card reads as, as Bolt's does for a
    version another year's network is printed on: a mirrored row is that
    archive's to read, and one it cannot be asked for stays as it was."""
    out = tmp_path / "gas"
    shutil.copytree(_REPLAYED / "octaplus_ecoboost", out)
    path = out / "cards/octaplus/octaplus_ecoboostfix/flanders/2026-12.json"
    path.write_text(path.read_text().replace('"_via": "live"', '"_via": "archive"'))
    before = path.read_bytes()
    for changed in ({}, {"fetch_for_month": None}):
        summary = await _replay_stored(path, out, monkeypatch, **changed)
        assert (summary.replayed, len(summary.unreplayable)) == (0, 1)
        assert path.read_bytes() == before


# The folders of the month a card prices and of the month before.
_THIS_FOLDER = "https://acme.test/2026-09/card.pdf"
_LAST_FOLDER = "https://acme.test/2026-08/card.pdf"


class _Refiled(_Acme):
    """A supplier that files each card under the month it uploaded it, as
    Brusol does, so the parse asks the month's own folder first."""

    folders = (_THIS_FOLDER, _LAST_FOLDER)

    async def fetch(self, session: Any, contract: str, region: str) -> SupplierSnapshot:
        for url in self.folders:
            try:
                text = await _pdf.fetch_pdf_rendered(
                    session, url, variant="plain", timeout=30, render=self.render
                )
            except ExtractorError as err:
                if not _pdf.is_missing_card_error(str(err)):
                    raise
                continue
            return _parse(text, self.factor, contract)
        raise ExtractorError("Acme: no card in either folder")


async def test_a_replay_answers_a_card_asked_under_another_folder_with_a_404(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row read the card the month before's folder holds, the month's
    own having answered 404. The replay answers that one 404 too, so the
    parse goes on to the card the row read, where refusing it as a network
    error left the month unreplayable."""
    out = tmp_path / "gas"
    web.missing.add(_THIS_FOLDER)
    web.pages[_LAST_FOLDER] = _card("2026-09", "0.08")
    await ac.archive(out, extractors=[_Refiled().extractor()], now=NOW, sleep=_no_sleep)
    row = json.loads((out / ROW / "2026-09.json").read_text())
    assert [source["url"] for source in row["_sources"]] == [_LAST_FOLDER]
    asked = len(web.asked)

    monkeypatch.setattr(ac, "_parser_digest", lambda: "a parser that changed")
    summary = await ac.archive(
        out,
        only=frozenset({"nobody"}),
        extractors=[_Refiled(factor=2.0).extractor()],
        now=NOW,
        sleep=_no_sleep,
    )
    assert (summary.replayed, summary.reparsed) == (1, 1)
    assert not summary.unreplayable
    row = json.loads((out / ROW / "2026-09.json").read_text())
    assert row["energy"]["price"] == pytest.approx(0.16)
    assert len(web.asked) == asked


async def test_a_card_gone_from_every_folder_asked_is_no_refusal(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The replay answers 404 for the row's card asked under a folder it was
    not read from. A parse that then runs out of folders has not read the
    card either, and the row stays."""
    out = tmp_path / "gas"
    web.missing.add(_THIS_FOLDER)
    web.pages[_LAST_FOLDER] = _card("2026-09", "0.08")
    await ac.archive(out, extractors=[_Refiled().extractor()], now=NOW, sleep=_no_sleep)

    class _OtherFolders(_Refiled):
        folders = (_THIS_FOLDER, "https://acme.test/2026-10/card.pdf")

    line = await _replay_kept(out, _OtherFolders().extractor(), monkeypatch)
    assert line.endswith("the row's card was not read: Acme: no card in either folder")


async def test_a_card_handed_over_inside_json_is_kept_once_and_put_back_for_a_replay(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The card arrives base64 inside a JSON answer, as OCTA+'s archive
    hands it over. The stored text names the kept PDF instead of carrying it
    a second time, and a replay gets the bytes back from the release."""
    payload = _card("2026-09", "0.08") + b" " + b"x" * 600
    sheet_url = "https://acme.test/sheet?name=card"
    envelope = "data:application/pdf;base64," + base64.b64encode(payload).decode("ascii")
    web.pages[sheet_url] = json.dumps({"TariffSheet": envelope}).encode("ascii")

    class _Sheet(_Acme):
        async def fetch(self, session: Any, contract: str, region: str) -> SupplierSnapshot:
            reply = json.loads(await _pdf.fetch_text(session, sheet_url))
            card = base64.b64decode(reply["TariffSheet"].split("base64,", 1)[1])
            text = await _pdf.render_pdf("layout", sheet_url, card, self.render)
            self.days.append(dt_util.now().date())
            return _parse(text, self.factor, contract)

    out = tmp_path / "gas"
    await ac.archive(
        out, extractors=[_Sheet().extractor()], now=NOW, sleep=_no_sleep, pdf_dir=tmp_path / "pdfs"
    )
    digest = _digest(payload)
    row = json.loads((out / ROW / "2026-09.json").read_text())
    by_variant = {s["variant"]: s for s in row["_sources"]}
    assert by_variant["layout"]["pdf"] == digest
    stored = (out / by_variant["text"]["text"]).read_text()
    assert f"{{{{card:{digest}}}}}" in stored
    assert "base64," in stored and len(stored) < 200
    assert (tmp_path / "pdfs" / "gas-2026-09" / f"{digest}.pdf").read_bytes() == payload

    # A later run: the PDF is in its release now, and the parser changed.
    (out / "pdfs.json").write_text(json.dumps({digest: f"gas-2026-09/{digest}.pdf"}))
    release = "https://cards.test/releases/download"
    web.pages[f"{release}/gas-2026-09/{digest}.pdf"] = payload
    monkeypatch.setattr(ac, "_parser_digest", lambda: "a parser that changed")
    summary = await ac.archive(
        out,
        only=frozenset({"nobody"}),
        extractors=[_Sheet(factor=2.0).extractor()],
        now=datetime(2026, 10, 2, 6, tzinfo=UTC),
        sleep=_no_sleep,
        pdf_base_url=release,
    )
    assert summary.unreplayable == []
    assert (summary.replayed, summary.reparsed) == (1, 1)
    assert json.loads((out / ROW / "2026-09.json").read_text())["energy"]["price"] == pytest.approx(
        0.16
    )


async def test_a_supplier_that_does_not_answer_is_given_up_on_for_the_day(
    tmp_path: Path, web: _Session
) -> None:
    asked: list[str] = []

    async def fetch(_session: Any, contract: str, _region: str) -> SupplierSnapshot:
        asked.append(contract)
        raise ExtractorError(f"network error fetching {CARD_URL}: TimeoutError")

    extractor = SupplierExtractor(
        id="acme",
        label="Acme",
        contracts=tuple(
            Contract(id=f"acme_{n}", label="Acme", kind="fixed", regions=frozenset({"wallonia"}))
            for n in range(5)
        ),
        fetch=fetch,
    )
    summary = await ac.archive(tmp_path, extractors=[extractor], now=NOW, sleep=_no_sleep)
    # Three cards of three attempts each, then the rest of the day off.
    assert asked == ["acme_0"] * 3 + ["acme_1"] * 3 + ["acme_2"] * 3
    assert summary.given_up == ["acme"]
    assert summary.stored == summary.unchanged == 0


async def test_the_coverage_sheet_links_each_month_to_its_card_and_row(
    tmp_path: Path, web: _Session
) -> None:
    out = tmp_path / "gas"
    await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep)
    digest = _digest(web.pages[CARD_URL])
    (out / "pdfs.json").write_text(json.dumps({digest: f"gas-2026-09/{digest}.pdf"}))
    ac._write_coverage(out, "https://cards.test/download", "https://cards.test/blob/main/gas")
    sheet = (out / "coverage" / "acme.md").read_text()
    assert (
        f"| acme_fix | wallonia | [pdf](https://cards.test/download/gas-2026-09/{digest}.pdf) "
        f"[json](https://cards.test/blob/main/gas/{ROW}/2026-09.json) |"
    ) in sheet
    assert (
        "- [acme](coverage/acme.md): 1 row, 2026-09 to 2026-09" in (out / "coverage.md").read_text()
    )


def test_main_fails_the_run_only_when_nothing_was_archived(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = iter((ac._Summary(), ac._Summary(unchanged=1)))

    async def archive(_out: Path, **_kwargs: Any) -> Any:
        return next(results)

    monkeypatch.setattr(ac, "archive", archive)
    monkeypatch.setattr(sys, "argv", ["archive_cards.py", "--out", str(tmp_path)])
    assert ac.main() == 1
    assert ac.main() == 0


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _push_race(tmp_path: Path) -> tuple[Path, Path, str, date]:
    """The cards repository, a job's clone of it with today's gas rows, the
    workflow's push step, and the UTC day read before the step runs. Between
    the clone and the push, the electricity archive pushed a commit that
    rewrote the README."""
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    seed.mkdir()
    _git("init", "-q", "-b", "main", cwd=seed)
    (seed / "README.md").write_text("# Price cards\n")
    _git("add", "README.md", cwd=seed)
    _git("commit", "-q", "-m", "start", cwd=seed)
    _git("clone", "-q", "--bare", str(seed), str(origin), cwd=tmp_path)

    work = tmp_path / "work"
    (work / "tmp").mkdir(parents=True)
    _git("clone", "-q", "--depth=1", f"file://{origin}", "tmp/cards", cwd=work)
    other = tmp_path / "electricity"
    _git("clone", "-q", "--depth=1", f"file://{origin}", str(other), cwd=tmp_path)
    (other / "README.md").write_text("# Price cards\n\nelectricity and water\n")
    (other / "electricity").mkdir()
    (other / "electricity" / "row.json").write_text("{}\n")
    _git("add", "-A", cwd=other)
    _git("commit", "-q", "-m", "Cards seen", cwd=other)
    _git("push", "-q", "origin", "HEAD:main", cwd=other)

    cards = work / "tmp" / "cards"
    (cards / "README.md").write_text("# Price cards\n\nelectricity, gas and water\n")
    (cards / "gas").mkdir()
    (cards / "gas" / "row.json").write_text("{}\n")

    workflow = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / ".github/workflows/archive_cards.yml").read_text()
    )
    step = next(s for s in workflow["jobs"]["push"]["steps"] if s.get("id") == "push")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "sleep").write_text("#!/bin/sh\nexit 0\n")
    (stubs / "sleep").chmod(0o755)
    return origin, work, step["run"], datetime.now(UTC).date()


def _assert_landed(origin: Path, day: date) -> None:
    """The step names its commit by its own clock, after ``day`` was read:
    on a run across 00:00 UTC that is the day after."""
    log = _git("log", "--format=%s", "main", cwd=origin).splitlines()
    days = (day, day + timedelta(days=1))
    assert log[0] in [f"Gas cards seen on {seen.isoformat()}" for seen in days]
    assert log[1] == "Cards seen"
    assert (
        _git("show", "main:README.md", cwd=origin)
        == "# Price cards\n\nelectricity, gas and water\n"
    )
    assert _git("show", "main:electricity/row.json", cwd=origin) == "{}\n"
    assert _git("show", "main:gas/row.json", cwd=origin) == "{}\n"


def test_the_push_survives_another_archive_rewriting_the_readme(tmp_path: Path) -> None:
    """The electricity and water workflows push to the same main and write
    the root README too, with the same text. Should one of them drift and
    land between this job's clone and its push, README included, the run
    must not be lost: the push step rebases, keeps this job's README, which
    lists every namespace, and lands."""
    origin, work, run, day = _push_race(tmp_path)
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}
    done = subprocess.run(
        ["bash", "-e", "-c", run], cwd=work, env=env, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    _assert_landed(origin, day)


def test_the_push_survives_a_pull_that_fails(tmp_path: Path) -> None:
    """A network blip on the first pull is left to the next attempt."""
    origin, work, run, day = _push_race(tmp_path)
    real = shutil.which("git")
    assert real is not None
    stub = tmp_path / "bin" / "git"
    stub.write_text(
        "#!/bin/sh\n"
        'case " $* " in *" pull "*)\n'
        f'  if [ ! -e "{tmp_path}/pulled" ]; then touch "{tmp_path}/pulled"; exit 128; fi ;;\n'
        "esac\n"
        f'exec "{real}" "$@"\n'
    )
    stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}
    done = subprocess.run(
        ["bash", "-e", "-c", run], cwd=work, env=env, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "pulled").exists()
    _assert_landed(origin, day)


def test_the_push_refuses_a_gas_tree_changed_during_the_walk(tmp_path: Path) -> None:
    """The walk's gas/ replaces the clone's whole, so a hand repair pushed
    while the walk ran was reverted. The push job compares the tree the walk
    cloned with its own clone's and fails before it commits; an id that is
    not one fails it too."""
    jobs = _archive_jobs()
    clone = next(s for s in jobs["walk"]["steps"] if s.get("id") == "cards")
    assert jobs["walk"]["outputs"]["gas_tree"] == "${{ steps.cards.outputs.gas_tree }}"
    names = [s.get("name") or s.get("uses", "") for s in jobs["push"]["steps"]]
    check = names.index("Check gas/ is the tree the walk started from")
    assert check < names.index("Lay the indexed files over the clone")
    assert "walk" in jobs["push"]["needs"]
    step = jobs["push"]["steps"][check]
    assert step["env"]["WALKED"] == "${{ needs.walk.outputs.gas_tree }}"

    seed = tmp_path / "seed"
    (seed / "gas").mkdir(parents=True)
    _git("init", "-q", "-b", "main", cwd=seed)
    (seed / "gas" / "row.json").write_text('{"sources": 2}\n')
    _git("add", "-A", cwd=seed)
    _git("commit", "-q", "-m", "start", cwd=seed)
    origin = tmp_path / "origin.git"
    _git("clone", "-q", "--bare", str(seed), str(origin), cwd=tmp_path)
    clone_run = clone["run"].replace("https://github.com/${CARDS_REPO}.git", f"file://{origin}")
    walk = tmp_path / "walk"
    walk.mkdir()
    output = tmp_path / "output"
    env = {**os.environ, "GITHUB_OUTPUT": str(output)}
    subprocess.run(["bash", "-e", "-c", clone_run], cwd=walk, env=env, check=True)
    walked = output.read_text().strip().removeprefix("gas_tree=")
    assert re.fullmatch(r"[0-9a-f]{40}", walked)

    runs = iter(range(10))

    def push(tree: str) -> subprocess.CompletedProcess[str]:
        work = tmp_path / f"push{next(runs)}"
        (work / "tmp").mkdir(parents=True)
        _git("clone", "-q", "--depth=1", f"file://{origin}", "tmp/cards", cwd=work)
        return subprocess.run(
            ["bash", "-e", "-c", step["run"]],
            cwd=work,
            env={**os.environ, "WALKED": tree},
            capture_output=True,
            text=True,
        )

    assert push(walked).returncode == 0
    for wrong in ("", "none", walked.upper(), f"{walked}\nx"):
        done = push(wrong)
        assert done.returncode == 1
        assert "the walk named no gas/ tree" in done.stderr
    # A hand repair lands while the walk runs.
    (seed / "gas" / "row.json").write_text('{"sources": 4}\n')
    _git("commit", "-q", "-am", "Refill sources", cwd=seed)
    _git("push", "-q", str(origin), "HEAD:main", cwd=seed)
    done = push(walked)
    assert done.returncode == 1
    assert "gas/ changed in the cards repository while the walk ran" in done.stderr


def _archive_jobs() -> dict[str, Any]:
    workflow = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / ".github/workflows/archive_cards.yml").read_text()
    )
    jobs: dict[str, Any] = workflow["jobs"]
    return jobs


@pytest.mark.parametrize("token", ["secrets.BE_GAS_CARDS", "github.token"])
def test_a_token_never_shares_a_job_with_third_party_code(token: str) -> None:
    """The walk, the OCR engine among it, ran in the one job that later
    uploaded the cards and pushed them with the token that writes the cards
    of all three integrations, and filed issues with github.token: a
    process, a git hook, a git config entry or a GITHUB_ENV line the walk
    left would have run with either. A job that installs or runs Python must
    not see either token, in its env or in a checkout credential; a job that
    sees one runs only gh, git and jq on files handed over as artifacts."""
    holders = set()
    for name, job in _archive_jobs().items():
        assert token not in json.dumps(job.get("env", {})), name
        steps = job["steps"]
        holds = any(
            token in json.dumps(s.get("env", {})) or token in json.dumps(s.get("with", {}))
            for s in steps
        )
        runs_python = any(
            "setup-python" in s.get("uses", "")
            or re.search(r"\b(python|pip)\b|^\s*ocr-price-cards\b", s.get("run", ""), re.M)
            for s in steps
        )
        assert not (holds and runs_python), name
        for step in steps:
            if step.get("uses", "").startswith("actions/checkout"):
                assert token not in json.dumps(step.get("with", {})), name
                assert step["with"]["persist-credentials"] is False, name
        if holds:
            holders.add(name)
    if token == "github.token":
        assert holders == {"ocr", "token", "report"}
    else:
        assert holders == {"keep", "push", "token"}


def test_only_the_jobs_that_file_issues_may_write_them() -> None:
    """Every job got a github.token that writes issues, the walk's and the
    index's included. Neither files one, but their runner holds it while the
    PDF readers and the OCR engine run on what the suppliers serve. Only a
    job that files an issue may write one, and no job writes this
    repository."""
    workflow = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / ".github/workflows/archive_cards.yml").read_text()
    )
    assert workflow["permissions"] == {"contents": "read"}
    for name, job in workflow["jobs"].items():
        files = any("github.token" in json.dumps(s.get("env", {})) for s in job["steps"])
        wanted = {"contents": "read", "issues": "write"} if files else None
        assert job.get("permissions") == wanted, name


def test_every_hand_over_comes_from_a_job_run_before() -> None:
    """The walk's files reach the other jobs only as artifacts: each one a
    job downloads is uploaded by a job it waits for."""
    jobs = _archive_jobs()

    def before(name: str) -> set[str]:
        needs = jobs[name].get("needs", [])
        direct = {needs} if isinstance(needs, str) else set(needs)
        return direct.union(*(before(n) for n in direct))

    def artifacts(job: dict[str, Any], action: str) -> set[str]:
        return {
            s["with"]["name"]
            for s in job["steps"]
            if s.get("uses", "").startswith(f"actions/{action}-artifact")
        }

    handed = set()
    for name, job in jobs.items():
        for wanted in artifacts(job, "download"):
            assert any(wanted in artifacts(jobs[b], "upload") for b in before(name)), (
                name,
                wanted,
            )
            handed.add(wanted)
    assert handed == {"walk-cards", "walk-pdfs", "walk-ocr", "kept-manifest", "indexed-cards"}


def test_only_the_cards_the_walk_names_are_uploaded(tmp_path: Path) -> None:
    """The keep job holds the cards token and takes the walk's files from an
    artifact, and it made a release of every gas-* folder in it, named after
    the folder, and uploaded every PDF in one. Only a month folder and a card
    named as the walk names them are uploaded, and nothing else that came
    with them."""
    log = tmp_path / "gh.log"
    stubs = tmp_path / "bin"
    stubs.mkdir()
    # No release exists until the step makes one; one made lists no file.
    (stubs / "gh").write_text(
        f'#!/bin/sh\necho "$*" >> "{log}"\n'
        'case "$1 $2" in\n'
        '  "release view") case "$*" in *--json*) exit 0 ;; esac; exit 1 ;;\n'
        "esac\n"
        "exit 0\n"
    )
    (stubs / "gh").chmod(0o755)
    work = tmp_path / "work"
    (work / "tmp" / "cards" / "gas").mkdir(parents=True)
    card = f"{'e' * 64}.pdf"
    for rel in (
        f"gas-2026-10/{card}",
        "gas-2026-10/notes.pdf",
        f'gas-x"+env.GH_TOKEN+"/{"d" * 64}.pdf',
        f"gas-2026-1/{'c' * 64}.pdf",
    ):
        path = work / "tmp" / "pdfs" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF")
    step = next(s for s in _archive_jobs()["keep"]["steps"] if s.get("id") == "keep")
    env = {
        **os.environ,
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "GH_TOKEN": "t0ken",
        "CARDS_REPO": "o/r",
    }
    done = subprocess.run(
        ["bash", "-e", "-c", step["run"]], cwd=work, env=env, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    calls = log.read_text().splitlines()
    assert [c.split(" --")[0] for c in calls if c.startswith("release create")] == [
        "release create gas-2026-10"
    ]
    assert [c for c in calls if c.startswith("release upload")] == [
        f"release upload gas-2026-10 tmp/pdfs/gas-2026-10/{card} --repo o/r --clobber"
    ]
    assert not any("env.GH_TOKEN" in c or "gas-2026-1 " in c for c in calls)
    manifest = json.loads((work / "tmp" / "cards" / "gas" / "pdfs.json").read_text())
    assert manifest == {"e" * 64: f"gas-2026-10/{card}"}


@pytest.mark.parametrize("failures", [1, 3])
def test_an_upload_is_tried_again_and_what_landed_is_recorded(
    tmp_path: Path, failures: int
) -> None:
    """The API once answered "release not found" for a release that exists,
    on the seventh upload of a month, and the step stopped there, leaving
    that month's six uploads and every later month out of the manifest. An
    upload failing once is tried again; one failing three times ends the
    step, after the month's files that landed are recorded."""
    log = tmp_path / "gh.log"
    count = tmp_path / "count"
    stubs = tmp_path / "bin"
    stubs.mkdir()
    # Every release exists and lists no file; the second upload fails
    # ``failures`` times.
    (stubs / "gh").write_text(
        f'#!/bin/sh\necho "$*" >> "{log}"\n'
        'case "$1 $2" in\n'
        '  "release upload")\n'
        f'    n=$(($(cat "{count}" 2>/dev/null || echo 0) + 1)); echo $n > "{count}"\n'
        f"    if [ $n -ge 2 ] && [ $n -le {failures + 1} ]; then\n"
        '      echo "release not found" >&2; exit 1\n'
        "    fi ;;\n"
        "esac\n"
        "exit 0\n"
    )
    (stubs / "sleep").write_text("#!/bin/sh\nexit 0\n")
    for stub in ("gh", "sleep"):
        (stubs / stub).chmod(0o755)
    work = tmp_path / "work"
    (work / "tmp" / "cards" / "gas").mkdir(parents=True)
    names = {"gas-2024-08": ("a", "b", "c"), "gas-2024-09": ("d",)}
    for month, digits in names.items():
        (work / "tmp" / "pdfs" / month).mkdir(parents=True)
        for digit in digits:
            (work / "tmp" / "pdfs" / month / f"{digit * 64}.pdf").write_bytes(b"%PDF")
    step = next(s for s in _archive_jobs()["keep"]["steps"] if s.get("id") == "keep")
    env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "CARDS_REPO": "o/r"}
    done = subprocess.run(
        ["bash", "-e", "-c", step["run"]], cwd=work, env=env, capture_output=True, text=True
    )
    manifest = json.loads((work / "tmp" / "cards" / "gas" / "pdfs.json").read_text())
    if failures == 1:
        assert done.returncode == 0, done.stderr
        assert sorted(manifest) == ["a" * 64, "b" * 64, "c" * 64, "d" * 64]
    else:
        assert done.returncode == 1
        assert manifest == {"a" * 64: f"gas-2024-08/{'a' * 64}.pdf"}
        assert "gas-2024-09" not in log.read_text()


def test_a_release_the_check_missed_is_taken_as_there(tmp_path: Path) -> None:
    """The check for the month's release fails once on a release that
    exists, and making it again fails as GitHub refuses a tag it holds: the
    release is read again and the month uploaded."""
    log = tmp_path / "gh.log"
    flag = tmp_path / "missed"
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "gh").write_text(
        f'#!/bin/sh\necho "$*" >> "{log}"\n'
        'case "$1 $2" in\n'
        '  "release view")\n'
        f'    [ -e "{flag}" ] && exit 0; touch "{flag}"; exit 1 ;;\n'
        '  "release create") echo "already_exists" >&2; exit 1 ;;\n'
        "esac\n"
        "exit 0\n"
    )
    (stubs / "sleep").write_text("#!/bin/sh\nexit 0\n")
    for stub in ("gh", "sleep"):
        (stubs / stub).chmod(0o755)
    work = tmp_path / "work"
    (work / "tmp" / "cards" / "gas").mkdir(parents=True)
    (work / "tmp" / "pdfs" / "gas-2026-12").mkdir(parents=True)
    (work / "tmp" / "pdfs" / "gas-2026-12" / f"{'a' * 64}.pdf").write_bytes(b"%PDF")
    step = next(s for s in _archive_jobs()["keep"]["steps"] if s.get("id") == "keep")
    env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "CARDS_REPO": "o/r"}
    done = subprocess.run(
        ["bash", "-e", "-c", step["run"]], cwd=work, env=env, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    manifest = json.loads((work / "tmp" / "cards" / "gas" / "pdfs.json").read_text())
    assert manifest == {"a" * 64: f"gas-2026-12/{'a' * 64}.pdf"}
    assert any(c.startswith("release create gas-2026-12") for c in log.read_text().splitlines())


def test_the_glyphs_the_walk_finds_are_filed_by_the_ocr_job(tmp_path: Path) -> None:
    """The walk runs the OCR engine on the day's cards and hands what it
    finds over; the ocr job, which alone holds the issue token, files it."""
    jobs = _archive_jobs()
    find = next(s for s in jobs["walk"]["steps"] if s.get("name", "").startswith("Find glyphs"))
    report = next(s for s in jobs["ocr"]["steps"] if s.get("name", "").startswith("Report glyphs"))
    stubs = tmp_path / "bin"
    stubs.mkdir()
    # A gap found exits 1 without a traceback.
    (stubs / "ocr-price-cards").write_text('#!/bin/sh\necho "$2 Bold 4 7"\nexit 1\n')
    (stubs / "ocr-price-cards").chmod(0o755)
    env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}"}

    walk = tmp_path / "walk"
    (walk / "tmp" / "pdfs" / "gas-2026-10").mkdir(parents=True)
    (walk / "tmp" / "pdfs" / "gas-2026-10" / "a.pdf").write_bytes(b"%PDF a")
    (walk / "tmp" / "ocr").mkdir()
    subprocess.run(["bash", "-e", "-c", find["run"]], cwd=walk, env=env, check=True)
    found = (walk / "tmp" / "ocr" / "unlearnt.txt").read_text()
    assert found == "tmp/pdfs/gas-2026-10/a.pdf Bold 4 7\n"

    ocr = tmp_path / "ocr"
    (ocr / "tmp" / "ocr").mkdir(parents=True)
    (ocr / "tmp" / "ocr" / "unlearnt.txt").write_text(found)
    (ocr / "scripts").mkdir()
    (ocr / "scripts" / "file_ci_issue.sh").write_text(
        'while [ $# -gt 0 ]; do case "$1" in\n'
        '  --body) cp "$2" filed_body.md ;; --fingerprint) cp "$2" filed_fingerprint.txt ;;\n'
        "esac; shift; done\n"
    )
    subprocess.run(["bash", "-e", "-c", report["run"]], cwd=ocr, env=env, check=True)
    assert found in (ocr / "filed_body.md").read_text()
    assert (ocr / "filed_fingerprint.txt").read_text() == "Bold 4 7\n"


def test_the_glyph_check_cannot_hold_the_hand_over() -> None:
    """The check runs the OCR tool on the cards before the uploads that hand
    the walk over. With no limit of its own, a card the tool never returned
    on held the job to its limit: nothing was uploaded and a walk that had
    succeeded was lost. Stopped at its limit the step fails, which
    continue-on-error lets pass, and the longest walk still leaves it room."""
    walk = _archive_jobs()["walk"]
    names = [step.get("name") or step.get("uses", "") for step in walk["steps"]]
    find = next(n for n, name in enumerate(names) if name.startswith("Find glyphs"))
    uploads = [n for n, name in enumerate(names) if name.startswith("actions/upload-artifact")]
    assert len(uploads) == 3 and find < min(uploads)
    step = walk["steps"][find]
    assert step["continue-on-error"] is True
    store = next(s for s in walk["steps"] if s.get("id") == "store")
    longest = max(int(n) for n in re.findall(r"\b\d+\b", store["timeout-minutes"].split("&&")[-1]))
    assert 0 < step["timeout-minutes"] < walk["timeout-minutes"] - longest


@pytest.mark.parametrize(
    ("step", "listed"),
    [
        ("Report cards the OCR could not read", "ocr_failed.txt"),
        ("Report glyphs the OCR library has not learnt", "unlearnt.txt"),
        ("Report rows the replay removed", "removed.txt"),
        ("Report rows the replay could not replay", "unreplayable.txt"),
    ],
)
def test_the_walk_s_lists_stay_in_their_code_block(tmp_path: Path, step: str, listed: str) -> None:
    """The ocr job files the lists the walk hands over, and the walk runs
    third-party code on what the suppliers serve. Pasted into a code block
    as they came, a line of three backticks, or a CR before one, closed the
    block, and what followed rendered: a mention, a link, a remote image.
    No line of a list can close its block."""
    work = tmp_path / "work"
    (work / "tmp" / "ocr").mkdir(parents=True)
    (work / "tmp" / "ocr" / listed).write_bytes(
        b"ecofix/a/flanders: x\r```\n```\n"
        b"@renaudallard [x](https://evil.example) ![](https://evil.example/p.png)\n"
    )
    (work / "scripts").mkdir()
    (work / "scripts" / "file_ci_issue.sh").write_text(
        'while [ $# -gt 0 ]; do case "$1" in --body) cp "$2" filed_body.md ;; esac; shift; done\n'
    )
    script = next(s["run"] for s in _archive_jobs()["ocr"]["steps"] if s.get("name") == step)
    subprocess.run(["bash", "-e", "-c", script], cwd=work, check=True)
    # Read as bytes: text mode would turn a CR into a line ending.
    lines = (work / "filed_body.md").read_bytes().decode("utf-8").split("\n")
    assert not any("\r" in line for line in lines)
    fences = [i for i, line in enumerate(lines) if line.startswith("```")]
    assert len(fences) == 2
    assert lines[fences[0] + 1 : fences[1]] == [
        "- ecofix/a/flanders: x ```",
        "- ```",
        "- @renaudallard [x](https://evil.example) ![](https://evil.example/p.png)",
    ]


def test_the_cards_token_is_on_no_command_line(tmp_path: Path) -> None:
    """The push handed the token to every push and pull as an extraheader
    argument, base64 hiding nothing: it sat in git's command line for as
    long as git ran. The step, run with a git that logs its arguments
    through a push that has to rebase, leaves it to gh's credential helper,
    which reads GH_TOKEN, and keeps it out of the clone's config."""
    token = "t0ken"
    hidden = (token, base64.b64encode(f"x-access-token:{token}".encode()).decode())
    origin, work, run, day = _push_race(tmp_path)
    log = tmp_path / "argv.log"
    real = shutil.which("git")
    assert real is not None
    stub = tmp_path / "bin" / "git"
    stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\nexec "{real}" "$@"\n')
    stub.chmod(0o755)
    step = next(s for s in _archive_jobs()["push"]["steps"] if s.get("id") == "push")
    # The step's own env, the cards secret standing in as the token.
    given = {
        name: token if "secrets." in str(value) else str(value)
        for name, value in step.get("env", {}).items()
    }
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", **given}
    done = subprocess.run(
        ["bash", "-e", "-c", run], cwd=work, env=env, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    _assert_landed(origin, day)
    argv = log.read_text()
    assert "push -q" in argv and "pull -q" in argv
    for secret in hidden:
        assert secret not in argv
    config = (work / "tmp" / "cards" / ".git" / "config").read_text()
    assert token not in config
    assert "helper = !gh auth git-credential" in config


class _ImageAcme(_Acme):
    """Acme publishing its card as page images: no text reader reads it."""

    def render(self, payload: bytes) -> str:
        self.renders += 1
        raise CardNotReadableError("card has no text layer")


async def test_a_card_published_as_images_is_read_by_the_ocr_engine(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine reads what the text readers refuse, the row says so, and
    the reading is served again until another engine is installed."""
    out = tmp_path / "gas"
    read = []

    def ocr(payload: bytes) -> str:
        read.append(payload)
        return "month 2026-09 price 0.09"

    monkeypatch.setattr(ac, "_ocr_text", ocr)
    monkeypatch.setattr(ac, "engine_version", lambda: "0.3.0+aaaaaaaaaaaa")
    await ac.archive(out, extractors=[_ImageAcme().extractor()], now=NOW, sleep=_no_sleep)
    path = out / ROW / "2026-09.json"
    row = json.loads(path.read_text(encoding="utf-8"))
    card = next(s for s in row["_sources"] if s["url"] == CARD_URL)
    assert card["ocr"] == "0.3.0+aaaaaaaaaaaa"
    assert snapshot_from_json(row) == _snapshot("acme_fix", "2026-09", 0.09)
    assert len(read) == 1
    # What an installation reads: the row, that it was read off an image, and
    # the day it was first read.
    reader = _Session(
        {f"{CARD_ARCHIVE_URL}/acme/acme_fix/wallonia/2026-09.json": path.read_bytes()}
    )
    got = await fetch_archived_row(reader, "acme", "acme_fix", "wallonia", "2026-09")  # type: ignore[arg-type]
    assert got == (_snapshot("acme_fix", "2026-09", 0.09), True, NOW.date())

    # The same bytes the next day: the stored reading, not the engine.
    await ac.archive(out, extractors=[_ImageAcme().extractor()], now=NOW, sleep=_no_sleep)
    assert len(read) == 1
    # A new engine reads the card again.
    monkeypatch.setattr(ac, "engine_version", lambda: "0.3.0+bbbbbbbbbbbb")
    await ac.archive(out, extractors=[_ImageAcme().extractor()], now=NOW, sleep=_no_sleep)
    assert len(read) == 2
    row = json.loads(path.read_text(encoding="utf-8"))
    assert next(s for s in row["_sources"] if s["url"] == CARD_URL)["ocr"] == "0.3.0+bbbbbbbbbbbb"


async def test_a_card_the_ocr_cannot_read_is_listed_for_the_workflow(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reading that misses a figure, or no reading at all: the walk still
    succeeds on the other cards, so these are what the workflow files."""
    out = tmp_path / "gas"
    monkeypatch.setattr(ac, "engine_version", lambda: "0.3.0+aaaaaaaaaaaa")
    # The engine refused the marks of the price line.
    monkeypatch.setattr(ac, "_ocr_text", lambda payload: "month 2026-09")
    summary = await ac.archive(out, extractors=[_ImageAcme().extractor()], now=NOW, sleep=_no_sleep)
    assert summary.ocr_failed == summary.failed
    assert summary.ocr_failed[0].startswith("acme/acme_fix/wallonia: ExtractorError")

    def refuse(payload: bytes) -> str:
        raise ac.CardNotReadableError("OCR could not read the card: no glyph")

    monkeypatch.setattr(ac, "_ocr_text", refuse)
    summary = await ac.archive(out, extractors=[_ImageAcme().extractor()], now=NOW, sleep=_no_sleep)
    assert summary.ocr_failed == summary.failed
    assert "CardNotReadableError" in summary.ocr_failed[0]
    # A card read off its text layer that fails is not the OCR's.
    web.pages[CARD_URL] = b"%PDF-1.4 month 2026-09"
    summary = await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep)
    assert summary.failed and not summary.ocr_failed


class _ImageAcmeTwoRegions(_ImageAcme):
    """One card, read for both regions: the second is served the first's
    reading from the run's memo."""

    regions = frozenset({"wallonia", "flanders"})


async def test_an_ocr_reading_served_from_the_memo_is_listed_too(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ac, "engine_version", lambda: "0.3.0+aaaaaaaaaaaa")
    read: list[bytes] = []

    def ocr(payload: bytes) -> str:
        read.append(payload)
        return "month 2026-09"

    monkeypatch.setattr(ac, "_ocr_text", ocr)
    acme = _ImageAcmeTwoRegions()
    summary = await ac.archive(
        tmp_path / "gas", extractors=[acme.extractor()], now=NOW, sleep=_no_sleep
    )
    assert len(read) == 1
    assert len(summary.failed) == 2
    assert summary.ocr_failed == summary.failed


@pytest.mark.parametrize(
    ("option", "listed"),
    [
        ("--ocr-failures", "ocr_failed"),
        ("--removed-rows", "refused"),
        ("--unreplayable", "unreplayable"),
    ],
)
def test_main_writes_its_lists_one_a_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str, listed: str
) -> None:
    first = ac._Summary(stored=1)
    getattr(first, listed).append("ecofix/flexy/flanders: ExtractorError: a\nb")
    results = iter((first, ac._Summary(stored=1)))

    async def archive(_out: Path, **_kwargs: Any) -> Any:
        return next(results)

    report = tmp_path / "listed.txt"
    monkeypatch.setattr(ac, "archive", archive)
    argv = ["archive_cards.py", "--out", str(tmp_path), option, str(report)]
    monkeypatch.setattr(sys, "argv", argv)
    assert ac.main() == 0
    assert report.read_text() == "ecofix/flexy/flanders: ExtractorError: a b\n"
    assert ac.main() == 0
    assert report.read_text() == ""


def test_a_failure_quoting_half_a_surrogate_pair_is_printed_and_listed(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure can quote its card. Printed to a strict stream, or written
    to the workflow's list, it raised once the rows were written and failed
    a walk that had succeeded. It is shown as an escape."""

    def refuse(payload: bytes) -> str:
        raise CardNotReadableError(f"OCR could not read the card: no glyph for {_HALF_PAIR}")

    monkeypatch.setattr(ac, "_ocr_text", refuse)
    monkeypatch.setattr(ac, "all_extractors", lambda: [_ImageAcme().extractor()])
    printed = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(printed, encoding="utf-8"))
    report = tmp_path / "ocr_failed.txt"
    argv = ["archive_cards.py", "--out", str(tmp_path / "gas"), "--ocr-failures", str(report)]
    monkeypatch.setattr(sys, "argv", argv)
    assert ac.main() == 1
    sys.stdout.flush()
    line = (
        "acme/acme_fix/wallonia: CardNotReadableError: "
        "OCR could not read the card: no glyph for \\ud83d"
    )
    assert f"  failed {line}\n" in printed.getvalue().decode("utf-8")
    assert report.read_text(encoding="utf-8") == f"{line}\n"


async def test_a_new_engine_reads_a_month_no_longer_downloaded_again(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In October a new engine is installed and nothing else changed:
    September's card, read off page images, is read again from its kept
    bytes, and the row names the engine that read it."""
    out = tmp_path / "gas"
    pdfs = tmp_path / "pdfs"
    read: list[bytes] = []

    def ocr(misread: str) -> Callable[[bytes], str]:
        def read_card(payload: bytes) -> str:
            read.append(payload)
            return payload.decode("ascii").replace("0.08", misread)

        return read_card

    def no_text_layer(payload: bytes) -> str:
        raise CardNotReadableError("card has no text layer")

    monkeypatch.setitem(ac._RENDERERS, "plain", no_text_layer)
    monkeypatch.setattr(ac, "_ocr_text", ocr("0.03"))
    monkeypatch.setattr(ac, "engine_version", lambda: "0.3.0+aaaaaaaaaaaa")
    await ac.archive(
        out, extractors=[_ImageAcme().extractor()], now=NOW, sleep=_no_sleep, pdf_dir=pdfs
    )
    september = out / ROW / "2026-09.json"
    assert json.loads(september.read_text(encoding="utf-8"))["energy"]["price"] == 0.03
    web.pages[CARD_URL] = _card("2026-10", "0.10")
    monkeypatch.setattr(ac, "_ocr_text", ocr("0.08"))
    monkeypatch.setattr(ac, "engine_version", lambda: "0.3.0+bbbbbbbbbbbb")
    summary = await ac.archive(
        out,
        extractors=[_ImageAcme().extractor()],
        now=datetime(2026, 10, 2, 6, tzinfo=UTC),
        sleep=_no_sleep,
        pdf_dir=pdfs,
    )
    assert (summary.replayed, summary.reparsed) == (2, 1)
    assert read[1:] == [_card("2026-10", "0.10"), _card("2026-09", "0.08")]
    row = json.loads(september.read_text(encoding="utf-8"))
    assert row["energy"]["price"] == 0.08
    card = next(s for s in row["_sources"] if s["url"] == CARD_URL)
    assert card["ocr"] == "0.3.0+bbbbbbbbbbbb"
    # The next run holds both readings and replays nothing.
    summary = await ac.archive(
        out,
        extractors=[_ImageAcme().extractor()],
        now=datetime(2026, 10, 3, 6, tzinfo=UTC),
        sleep=_no_sleep,
        pdf_dir=pdfs,
    )
    assert (summary.replayed, len(read)) == (0, 3)


async def test_a_row_read_off_an_image_the_replay_removes_is_an_ocr_failure(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new engine reads a closed month's card worse, so that the parse
    fails: the row goes, and it is listed with the cards the OCR could not
    read as well as with the rows removed."""
    out = tmp_path / "gas"
    pdfs = tmp_path / "pdfs"

    def no_text_layer(payload: bytes) -> str:
        raise CardNotReadableError("card has no text layer")

    monkeypatch.setitem(ac._RENDERERS, "plain", no_text_layer)
    monkeypatch.setattr(ac, "_ocr_text", lambda payload: payload.decode("ascii"))
    monkeypatch.setattr(ac, "engine_version", lambda: "0.3.0+aaaaaaaaaaaa")
    await ac.archive(
        out, extractors=[_ImageAcme().extractor()], now=NOW, sleep=_no_sleep, pdf_dir=pdfs
    )
    assert (out / ROW / "2026-09.json").exists()
    web.pages[CARD_URL] = _card("2026-10", "0.10")
    # The new engine refused the marks of September's price.
    monkeypatch.setattr(
        ac, "_ocr_text", lambda payload: payload.decode("ascii").replace("0.08", "")
    )
    monkeypatch.setattr(ac, "engine_version", lambda: "0.3.0+bbbbbbbbbbbb")
    summary = await ac.archive(
        out,
        extractors=[_ImageAcme().extractor()],
        now=datetime(2026, 10, 2, 6, tzinfo=UTC),
        sleep=_no_sleep,
        pdf_dir=pdfs,
    )
    assert not (out / ROW / "2026-09.json").exists()
    (line,) = summary.refused
    assert line.startswith("acme/acme_fix/wallonia/2026-09: ")
    assert summary.ocr_failed == [line]


def test_the_rows_the_replay_removed_are_filed_by_the_ocr_job(tmp_path: Path) -> None:
    """The walk writes the list and hands it over; the ocr job, which alone
    holds the issue token, files it under a label of its own, the same rows
    posted once a week at most."""
    jobs = _archive_jobs()
    store = next(s for s in jobs["walk"]["steps"] if s.get("id") == "store")
    assert "--removed-rows tmp/ocr/removed.txt" in store["run"]
    handed = next(s for s in jobs["walk"]["steps"] if s.get("with", {}).get("name") == "walk-ocr")
    assert "tmp/ocr/removed.txt" in handed["with"]["path"].split()
    report = next(
        s for s in jobs["ocr"]["steps"] if s.get("name") == "Report rows the replay removed"
    )
    work = tmp_path / "work"
    (work / "tmp" / "ocr").mkdir(parents=True)
    (work / "tmp" / "ocr" / "removed.txt").write_text(
        "elegant/flex/wallonia/2026-10: the parse no longer gives this month's card\n"
        "elegant/flex/flanders/2026-10: Elegant: no Flex card on the listing\n"
    )
    (work / "scripts").mkdir()
    (work / "scripts" / "file_ci_issue.sh").write_text(
        'while [ $# -gt 0 ]; do case "$1" in\n'
        '  --label) echo "$2" > filed_label.txt ;;\n'
        '  --fingerprint) cp "$2" filed_fingerprint.txt ;;\n'
        "esac; shift; done\n"
    )
    subprocess.run(["bash", "-e", "-c", report["run"]], cwd=work, check=True)
    assert (work / "filed_label.txt").read_text() == "archive-cards-removed\n"
    assert (work / "filed_fingerprint.txt").read_text() == (
        "elegant/flex/flanders/2026-10\nelegant/flex/wallonia/2026-10\n"
    )
    # GitHub fails twice, and would refuse a body of 800 rows.
    rows = "".join(f"mega/flex/wallonia/{n}: Mega: no price\n" for n in range(800))
    (work / "tmp" / "ocr" / "removed.txt").write_text(rows)
    (work / "scripts" / "file_ci_issue.sh").write_text(
        'echo x >> tries.txt; [ "$(wc -l < tries.txt)" = 3 ] || exit 1\n'
        'while [ $# -gt 0 ]; do case "$1" in --body) cp "$2" filed_body.md ;; esac; shift; done\n'
    )
    run = "sleep() { :; }; " + report["run"]
    subprocess.run(["bash", "-e", "-c", run], cwd=work, check=True)
    body = (work / "filed_body.md").read_text()
    assert body.count("mega/flex") == 100
    assert "And 700 more, in the walk's log." in body
    # A fourth failure is not hidden.
    assert subprocess.run(["bash", "-e", "-c", run], cwd=work, check=False).returncode == 1
    # Nothing removed, nothing filed.
    (work / "tmp" / "ocr" / "removed.txt").write_text("")
    (work / "filed_label.txt").unlink()
    subprocess.run(["bash", "-e", "-c", report["run"]], cwd=work, check=True)
    assert not (work / "filed_label.txt").exists()


def test_the_rows_the_replay_could_not_replay_are_filed_by_the_ocr_job(tmp_path: Path) -> None:
    """Handed over beside the removed rows and filed the same way, under a
    label of their own; past a hundred rows the body names how many more."""
    jobs = _archive_jobs()
    store = next(s for s in jobs["walk"]["steps"] if s.get("id") == "store")
    assert "--unreplayable tmp/ocr/unreplayable.txt" in store["run"]
    handed = next(s for s in jobs["walk"]["steps"] if s.get("with", {}).get("name") == "walk-ocr")
    assert "tmp/ocr/unreplayable.txt" in handed["with"]["path"].split()
    report = next(
        s
        for s in jobs["ocr"]["steps"]
        if s.get("name") == "Report rows the replay could not replay"
    )
    work = tmp_path / "work"
    (work / "tmp" / "ocr").mkdir(parents=True)
    listed = work / "tmp" / "ocr" / "unreplayable.txt"
    listed.write_text(
        "".join(f"acme/acme_fix/wallonia/{n:04d}-01: no kept copy of card\n" for n in range(103))
    )
    (work / "scripts").mkdir()
    (work / "scripts" / "file_ci_issue.sh").write_text(
        'while [ $# -gt 0 ]; do case "$1" in\n'
        '  --label) echo "$2" > filed_label.txt ;;\n'
        '  --body) cp "$2" filed_body.md ;;\n'
        '  --fingerprint) cp "$2" filed_fingerprint.txt ;;\n'
        "esac; shift; done\n"
    )
    subprocess.run(["bash", "-e", "-c", report["run"]], cwd=work, check=True)
    assert (work / "filed_label.txt").read_text() == "archive-cards-unreplayable\n"
    body = (work / "filed_body.md").read_text()
    assert body.count("\n- acme/") == 100
    assert "And 3 more, in the walk's log." in body
    assert len((work / "filed_fingerprint.txt").read_text().splitlines()) == 103
    # Nothing listed, nothing filed.
    listed.write_text("")
    (work / "filed_label.txt").unlink()
    subprocess.run(["bash", "-e", "-c", report["run"]], cwd=work, check=True)
    assert not (work / "filed_label.txt").exists()


class _NewReadersAcme(_Acme):
    """Acme read by a pypdf release that lays its card out otherwise."""

    def render(self, payload: bytes) -> str:
        self.renders += 1
        return payload.decode("ascii").replace("price", "p r i c e")


async def test_only_a_text_reader_change_is_a_rerender(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The workflow sizes a run's budget on this answer. A card read off its
    pixels does not count: a new OCR engine reads only those again. Once the
    replay ran under these readers it is no longer due, and an archive never
    stamped is only stamped."""
    out = tmp_path / "gas"

    def readers(line: str) -> None:
        monkeypatch.setattr(card_texts, "readers_line", lambda: line)
        monkeypatch.setattr(ac, "readers_line", lambda: line)

    readers("pypdf==1 pdfplumber==1")
    await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep)
    stamp = out / "parser.txt"
    assert not ac.rerender_due(out)
    stamp.write_text("an older parser\n", encoding="utf-8")
    assert not ac.rerender_due(out)
    readers("pypdf==2 pdfplumber==1")
    assert ac.rerender_due(out)
    stamp.write_text(f"{ac._parser_digest()}\n", encoding="utf-8")
    assert not ac.rerender_due(out)
    stamp.unlink()
    assert not ac.rerender_due(out)
    stamp.write_text("an older parser\n", encoding="utf-8")
    path = out / ROW / "2026-09.json"
    row = json.loads(path.read_text(encoding="utf-8"))
    for source in row["_sources"]:
        if "pdf" in source:
            source["ocr"] = "0.4"
    path.write_text(json.dumps(row), encoding="utf-8")
    assert not ac.rerender_due(out)


async def test_new_readers_render_the_card_again_on_every_run(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stored text is served only to the readers that rendered it, so a
    card the new readers break keeps failing, in the archive and in the live
    check, rather than being seen failing once and then read off the old
    readers' text."""
    out = tmp_path / "gas"

    def readers(line: str) -> None:
        monkeypatch.setattr(card_texts, "readers_line", lambda: line)
        monkeypatch.setattr(ac, "readers_line", lambda: line)

    readers("pypdf==1 pdfplumber==1")
    await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep)
    row = json.loads((out / ROW / "2026-09.json").read_text(encoding="utf-8"))
    card = next(s for s in row["_sources"] if s["url"] == CARD_URL)
    assert card["readers"] == "pypdf==1 pdfplumber==1"
    assert card_texts.StoredTexts(out).texts
    readers("pypdf==2 pdfplumber==1")
    for _ in range(2):
        acme = _NewReadersAcme()
        summary = await ac.archive(out, extractors=[acme.extractor()], now=NOW, sleep=_no_sleep)
        assert acme.renders == 1
        assert summary.failed
    assert card_texts.StoredTexts(out).texts == {}


async def test_a_reader_upgrade_reaches_a_month_no_longer_downloaded(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pypdf release and nothing else: the replay it starts renders a
    closed month's card again from its kept bytes."""
    out = tmp_path / "gas"
    pdfs = tmp_path / "pdfs"

    def readers(line: str) -> None:
        monkeypatch.setattr(card_texts, "readers_line", lambda: line)
        monkeypatch.setattr(ac, "readers_line", lambda: line)

    readers("pypdf==1 pdfplumber==1")
    await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep, pdf_dir=pdfs)
    web.pages[CARD_URL] = _card("2026-10", "0.09")
    readers("pypdf==2 pdfplumber==1")
    upgraded = _Acme()
    monkeypatch.setitem(ac._RENDERERS, "plain", upgraded.render)
    summary = await ac.archive(
        out,
        extractors=[_Acme().extractor()],
        now=datetime(2026, 10, 11, 6, 0, tzinfo=UTC),
        sleep=_no_sleep,
        pdf_dir=pdfs,
    )
    row = json.loads((out / ROW / "2026-09.json").read_text())
    assert (summary.replayed, upgraded.renders) == (2, 1)
    assert [s["readers"] for s in row["_sources"] if "pdf" in s] == ["pypdf==2 pdfplumber==1"]


def test_the_engine_moves_with_the_libraries_it_reads_with(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """numpy and pypdfium2 are pinned beside the engine, so moving either pin
    reads the cards again like a new engine."""

    class _Installed:
        def read_text(self, name: str) -> str:
            return '{"vcs_info": {"commit_id": "a5c8a17ccad7b3e4"}}'

    versions = {"ocr-price-cards": "0.4.2", "pypdfium2": "5.14.0", "numpy": "2.5.3"}
    versions["pdfplumber"] = "0.11.9"
    monkeypatch.setattr(card_texts, "_version", versions.__getitem__)
    monkeypatch.setattr(card_texts.importlib.metadata, "distribution", lambda name: _Installed())
    before = card_texts.engine_version()
    assert before.startswith("0.4.2+a5c8a17ccad7 ")
    versions["numpy"] = "2.6.0"
    assert card_texts.engine_version() != before


def test_the_render_stamp_covers_every_reader_and_no_download_code() -> None:
    """A stored text is served again only to the render code that made it
    (``card_texts._RENDER_CODE``): every reader must live in a module the
    stamp hashes, and so must the bounds they read under, which decide
    whether a card is read at all, while the download code must not, or a
    change to how a card is fetched would render the whole archive again."""
    hashed = {path.resolve() for path in card_texts._RENDER_CODE}
    readers = (
        _pdf_render.extract_pdf_text,
        _pdf_render.extract_pdf_text_layout,
        _pdf_render.extract_pdf_text_rows,
    )
    for reader in readers:
        source = inspect.getsourcefile(reader)
        assert source is not None and Path(source).resolve() in hashed, reader.__name__
    for bound in (_pdf_bound, _pdf_bound_pdfminer, _pdf_bound_pypdf):
        source = inspect.getsourcefile(bound)
        assert source is not None and Path(source).resolve() in hashed, bound.__name__
    source = inspect.getsourcefile(_pdf.fetch_pdf_text)
    assert source is not None and Path(source).resolve() not in hashed


def test_the_ci_text_cache_key_moves_with_the_render_code() -> None:
    """The tests key the texts they read on the render code
    (``card_texts.render_digest``), so the CI cache key must name it: under a
    key that did not move, a render change restores texts none of which are
    of use and saves none of the new ones."""
    root = Path(__file__).resolve().parent.parent
    workflow = yaml.safe_load((root / ".github" / "workflows" / "test.yml").read_text())
    (key,) = (
        step["with"]["key"]
        for job in workflow["jobs"].values()
        for step in job["steps"]
        if step.get("with", {}).get("path") == "tmp/fixture_text"
    )
    for code in card_texts._RENDER_CODE:
        assert str(code.resolve().relative_to(root)) in key, code.name


async def test_a_render_fix_renders_the_card_again(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stored text is served only to the render code that made it, so a
    fix to how a card is rendered reaches a card whose bytes the archive
    already holds, and the next run serves what the fix rendered."""
    out = tmp_path / "gas"
    code = tmp_path / "_pdf_render.py"
    code.write_text("one render\n", encoding="utf-8")
    monkeypatch.setattr(card_texts, "_RENDER_CODE", (code,))
    await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep)
    code.write_text("a fixed render\n", encoding="utf-8")
    for renders in (1, 0):
        acme = _Acme()
        await ac.archive(out, extractors=[acme.extractor()], now=NOW, sleep=_no_sleep)
        assert acme.renders == renders


async def test_a_render_fix_reaches_a_month_no_longer_downloaded(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A replay renders a closed month's card again from its kept bytes
    when other render code made its text, and parses what the fix reads."""
    out = tmp_path / "gas"
    code = tmp_path / "_pdf_render.py"
    code.write_text("one render\n", encoding="utf-8")
    monkeypatch.setattr(card_texts, "_RENDER_CODE", (code,))
    await ac.archive(
        out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep, pdf_dir=tmp_path / "pdfs"
    )
    # A month on, the render code is fixed to read the price it misread.
    web.pages[CARD_URL] = _card("2026-10", "0.09")
    code.write_text("a fixed render\n", encoding="utf-8")
    fixed = _Acme()
    monkeypatch.setitem(
        ac._RENDERERS, "plain", lambda payload: fixed.render(payload).replace("0.08", "0.07")
    )
    summary = await ac.archive(
        out,
        extractors=[_Acme().extractor()],
        now=datetime(2026, 10, 11, 6, 0, tzinfo=UTC),
        sleep=_no_sleep,
        pdf_dir=tmp_path / "pdfs",
        reparse=True,
    )
    row = json.loads((out / ROW / "2026-09.json").read_text())
    assert (summary.reparsed, fixed.renders) == (1, 1)
    assert row["energy"]["price"] == 0.07
    assert [s["readers"] for s in row["_sources"] if "pdf" in s] == [card_texts.readers_line()]


async def test_a_card_rendered_again_for_a_sibling_row_names_the_current_code(
    tmp_path: Path, web: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A replayed row whose card another row already holds a current text of
    is served that text, and names the render code that made it from then on
    rather than the code it was first read with."""

    class _TwoRegions(_Acme):
        regions = frozenset({"wallonia", "flanders"})

    out = tmp_path / "gas"
    code = tmp_path / "_pdf_render.py"
    code.write_text("one render\n", encoding="utf-8")
    monkeypatch.setattr(card_texts, "_RENDER_CODE", (code,))
    await ac.archive(
        out,
        extractors=[_TwoRegions().extractor()],
        now=NOW,
        sleep=_no_sleep,
        pdf_dir=tmp_path / "pdfs",
    )
    # The flanders row was replayed under the fixed code on a day the
    # wallonia one could not get its card back.
    code.write_text("a fixed render\n", encoding="utf-8")
    flanders = out / "cards/acme/acme_fix/flanders/2026-09.json"
    row = json.loads(flanders.read_text())
    for source in row["_sources"]:
        if "pdf" in source:
            source["readers"] = card_texts.readers_line()
    flanders.write_text(json.dumps(row))
    web.pages[CARD_URL] = _card("2026-10", "0.09")
    await ac.archive(
        out,
        extractors=[_TwoRegions().extractor()],
        now=datetime(2026, 10, 11, 6, 0, tzinfo=UTC),
        sleep=_no_sleep,
        pdf_dir=tmp_path / "pdfs",
        reparse=True,
    )
    row = json.loads((out / ROW / "2026-09.json").read_text())
    assert [s["readers"] for s in row["_sources"] if "pdf" in s] == [card_texts.readers_line()]


async def test_a_card_read_by_its_text_layer_is_not_marked(tmp_path: Path, web: _Session) -> None:
    out = tmp_path / "gas"
    await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep)
    path = out / ROW / "2026-09.json"
    row = json.loads(path.read_text(encoding="utf-8"))
    assert all("ocr" not in source for source in row["_sources"])
    reader = _Session(
        {f"{CARD_ARCHIVE_URL}/acme/acme_fix/wallonia/2026-09.json": path.read_bytes()}
    )
    got = await fetch_archived_row(reader, "acme", "acme_fix", "wallonia", "2026-09")  # type: ignore[arg-type]
    assert got is not None and got.read_by_ocr is False


@pytest.mark.parametrize("seen_on", [None, 20260911, "", "11/09/2026"])
async def test_a_row_without_the_day_it_was_read_is_read_all_the_same(seen_on: Any) -> None:
    row = {**snapshot_to_json(_snapshot("acme_fix", "2026-09", 0.09)), "_seen_on": seen_on}
    url = f"{CARD_ARCHIVE_URL}/acme/acme_fix/wallonia/2026-09.json"
    reader = _Session({url: json.dumps(row).encode()})
    got = await fetch_archived_row(reader, "acme", "acme_fix", "wallonia", "2026-09")  # type: ignore[arg-type]
    assert got == (_snapshot("acme_fix", "2026-09", 0.09), False, None)


_KEMPEN = {
    "t1_fixed": 14.79,
    "t1_proportional": 0.0212869,
    "t2_fixed": 78.51,
    "t2_proportional": 0.0085442,
    "metering_per_year": 17.85,
}


async def test_the_run_writes_the_network_sheets_table(
    tmp_path: Path, web: _Session, network_reads: AsyncMock
) -> None:
    """What each DSO's sheet gives a custom entry, by month: a month read
    again is written again, one no longer read keeps what was written, and a
    month past the rows' retention goes with them."""
    out = tmp_path / "gas"
    network_reads.return_value = {
        "2023-08": {"fluvius_kempen": _KEMPEN},
        "2026-09": {"fluvius_kempen": _KEMPEN},
    }
    await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep)
    assert network_reads.await_args is not None
    assert network_reads.await_args.args[1] == date(2026, 9, 11)
    table = json.loads((out / "network.json").read_text())["months"]
    assert table == {"2026-09": {"fluvius_kempen": _KEMPEN}}
    network_reads.return_value = {"2026-09": {"sibelga": {**_KEMPEN, "t1_fixed": 15.0}}}
    await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep)
    table = json.loads((out / "network.json").read_text())["months"]
    assert sorted(table["2026-09"]) == ["fluvius_kempen", "sibelga"]
    moved = {**_KEMPEN, "t1_proportional": 0.0213}
    network_reads.return_value = {"2026-09": {"fluvius_kempen": moved}}
    await ac.archive(out, extractors=[_Acme().extractor()], now=NOW, sleep=_no_sleep)
    table = json.loads((out / "network.json").read_text())["months"]
    assert table["2026-09"]["fluvius_kempen"] == moved


async def test_each_sheet_gives_the_months_of_its_own_year() -> None:
    """Last year's months and this year's up to this one, each off the sheet
    of its own year, through the integration's readers, to the seventh
    decimal. A sheet that does not read gives none of its months, and a
    dropped connection is tried again."""
    from custom_components.be_gas_prices.providers.base import SheetNetwork

    def network(year: int) -> SheetNetwork:
        return SheetNetwork(
            t1_fixed=15.0,
            t1_proportional=year / 1e5 + 1e-9,
            t2_fixed=80.0,
            t2_proportional=0.0085,
            metering_per_year=17.85,
        )

    tries: dict[str, int] = {}

    async def area(_session: Any, year: int, slug: str) -> Any:
        if slug == "west":
            raise ValueError("no row")
        if slug == "kempen" and year == 2026 and not tries.get(slug):
            tries[slug] = 1
            raise ExtractorError("network error fetching the listing: reset")
        return network(year)

    async def brugel(_session: Any, year: int) -> Any:
        if year == 2025:
            raise ExtractorError("HTTP 404 fetching the 2025 sheet")
        return network(year)

    async def listing(_session: Any) -> list[str]:
        return ["listed"]

    grid = ac.cwape.GridNetwork(date(2026, 1, 1), date(2026, 12, 31), network(2026))

    async def grids(_session: Any, _docs: Any, year: int, dso: str) -> list[Any]:
        return [grid] if dso == "ores" and year == 2026 else []

    with (
        patch.object(ac.fluvius, "read_area_network", area),
        patch.object(ac.brugel, "read_network", brugel),
        patch.object(ac.cwape, "read_listing", listing),
        patch.object(ac.cwape, "read_grids", grids),
    ):
        months = await _NETWORK_MONTHS(None, date(2026, 3, 9), _no_sleep)
    assert sorted(months) == [f"2025-{m:02d}" for m in range(1, 13)] + [
        "2026-01",
        "2026-02",
        "2026-03",
    ]
    assert months["2025-06"]["fluvius_antwerpen"]["t1_proportional"] == 0.02025
    assert months["2026-03"]["fluvius_kempen"]["t1_proportional"] == 0.02026
    assert "fluvius_west" not in months["2026-03"]
    assert "sibelga" not in months["2025-12"] and "sibelga" in months["2026-01"]
    assert "ores" in months["2026-02"] and "resa" not in months["2026-02"]
