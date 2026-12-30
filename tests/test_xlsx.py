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

"""xlsx.py: a workbook's cells, its zip held to what a workbook's is."""

from __future__ import annotations

import io
import struct
import time
import tracemalloc
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from custom_components.be_gas_prices import xlsx

_FLUVIUS = (Path(__file__).parent / "fixtures" / "fluvius" / "gas_antwerpen_2026.xlsx").read_bytes()
_SHEET = "xl/worksheets/sheet1.xml"
# Fluvius's cap on what its sheets unpack to.
_CAP = 4 * 1024 * 1024


def _rewritten(workbook: bytes, sheet: bytes, method: int = zipfile.ZIP_DEFLATED) -> bytes:
    """``workbook`` with its first sheet's member holding ``sheet``, written
    with ``method``. The member keeps its own date, so the bytes are the
    same in every process: a test module builds some at collection, and
    xdist refuses workers that collected different parameters."""
    out = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(workbook)) as src,
        zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst,
    ):
        for info in src.infolist():
            if info.filename == _SHEET:
                member = zipfile.ZipInfo(_SHEET, date_time=info.date_time)
                dst.writestr(member, sheet, compress_type=method)
            else:
                dst.writestr(info, src.read(info))
    return out.getvalue()


def _declaring(workbook: bytes, size: int) -> bytes:
    """``workbook`` with its first sheet's unpacked size declared as
    ``size``, in its local header and in the directory."""
    with zipfile.ZipFile(io.BytesIO(workbook)) as z:
        offset = z.getinfo(_SHEET).header_offset
    data = bytearray(workbook)
    struct.pack_into("<L", data, offset + 22, size)
    name = _SHEET.encode()
    entry = data.find(b"PK\x01\x02")
    while data[entry + 46 : entry + 46 + len(name)] != name:
        entry = data.find(b"PK\x01\x02", entry + 4)
    struct.pack_into("<L", data, entry + 24, size)
    return bytes(data)


def _directory(entries: int, extra: int) -> bytes:
    """A zip directory of ``entries`` entries, each with an ``extra`` byte
    long extra field of empty records, and the record ending it."""
    one = struct.pack(
        "<4s4B4HL2L5H2L", b"PK\x01\x02", 20, 0, 20, 0, 0, 0, 0, 0, 0, 0, 0, 1, extra, 0, 0, 0, 0, 0
    )
    directory = (one + b"a" + b"\x99\x99\x00\x00" * (extra // 4)) * entries
    end = struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, entries, entries, len(directory), 0, 0)
    return directory + end


def _peak(call: Callable[[], Any]) -> int:
    """The most memory ``call`` held at once, in bytes."""
    tracemalloc.start()
    try:
        call()
    finally:
        _now, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
    return peak


def test_a_real_workbook_reads() -> None:
    assert any(
        "Jaaropname" in text
        for row in xlsx.rows(_FLUVIUS, max_unpacked=_CAP)
        for text in row.values()
    )


def test_a_member_that_inflates_past_what_it_declares_is_held_to_the_cap() -> None:
    """A member declaring 1,000 bytes whose data inflates to 64 MiB: read
    whole, as ZipFile.read does before it finds the sizes differ, it held
    141 MiB at once. A read asks zlib for the cap and one byte, which its
    output may hold twice while it is joined."""
    lying = _declaring(_rewritten(_FLUVIUS, b" " * (64 * 1024 * 1024)), 1000)

    def read() -> None:
        with pytest.raises(xlsx.UNREADABLE):
            xlsx.rows(lying, max_unpacked=_CAP)

    assert _peak(read) < 4 * _CAP


@pytest.mark.parametrize(
    ("entries", "extra"),
    [(40, 65532), (2000, 0)],
    ids=["extra fields of 64 kB", "many entries"],
)
def test_a_directory_past_a_workbooks_is_refused_before_it_is_read(
    entries: int, extra: int
) -> None:
    """The zip reader builds every entry of the directory before anything
    can be checked, and decodes an extra field in time growing with the
    square of its length: forty 64 kB ones took 3,6 s."""
    payload = _directory(entries, extra)
    started = time.monotonic()
    with pytest.raises(ValueError, match="zip directory of"):
        xlsx.rows(payload, max_unpacked=_CAP)
    assert time.monotonic() - started < 1.0


@pytest.mark.parametrize(
    "payload",
    [
        _FLUVIUS[:-2] + b"\x05\x00" + b"hello",
        _FLUVIUS[:-22] + b"PK\x06\x07" + bytes(16) + _FLUVIUS[-22:],
    ],
    ids=["a comment", "a ZIP64 locator"],
)
def test_a_zip_that_does_not_end_as_a_workbooks_is_refused(payload: bytes) -> None:
    """The zip reader would take the directory's size from elsewhere than
    the record ending the payload, which no workbook read here does."""
    with pytest.raises(zipfile.BadZipFile, match=r"zip end record|ZIP64"):
        xlsx.rows(payload, max_unpacked=_CAP)


@pytest.mark.parametrize("method", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA], ids=["bzip2", "lzma"])
def test_a_member_compressed_as_no_workbook_is_refused(method: int) -> None:
    """Python 3.13 inflates bzip2 and LZMA members without a bound on one
    read; every workbook read here is stored or deflated."""
    with zipfile.ZipFile(io.BytesIO(_FLUVIUS)) as z:
        sheet = z.read(_SHEET)
    with pytest.raises(zipfile.BadZipFile, match="compressed with method"):
        xlsx.rows(_rewritten(_FLUVIUS, sheet, method), max_unpacked=_CAP)


def test_a_member_in_an_encoding_the_parser_does_not_know_is_unreadable() -> None:
    """The parser raises a bare LookupError on such a declaration, which is
    neither a KeyError nor an IndexError."""
    sheet = b'<?xml version="1.0" encoding="x-none"?><worksheet/>'
    with pytest.raises(xlsx.UNREADABLE, match="unknown encoding"):
        xlsx.rows(_rewritten(_FLUVIUS, sheet), max_unpacked=_CAP)


def test_what_the_members_inflate_to_is_counted_against_one_cap() -> None:
    """Whatever the directory declares: once the shared strings are read,
    the sheet past what is left of the cap is refused."""
    with zipfile.ZipFile(io.BytesIO(_FLUVIUS)) as z:
        shared = len(z.read("xl/sharedStrings.xml"))
        members = xlsx._Members(z, shared + 100, _CAP)
        assert len(members.read("xl/sharedStrings.xml")) == shared
        with pytest.raises(ValueError, match="workbook unpacks past the size cap"):
            members.read(_SHEET)


def test_a_member_is_held_to_a_cap_of_its_own() -> None:
    """The cap on the whole workbook does not bound what a parse costs: a
    sheet of 16 MiB of empty cells, within the excise tariff's cap, took
    27 s of processor time to parse and 557 MB."""
    with zipfile.ZipFile(io.BytesIO(_FLUVIUS)) as z:
        sheet = len(z.read(_SHEET))
        assert sheet > len(z.read("xl/sharedStrings.xml"))
    assert xlsx.rows(_FLUVIUS, max_unpacked=_CAP, max_member=sheet)
    with pytest.raises(ValueError, match="a member of the workbook unpacks past the size cap"):
        xlsx.rows(_FLUVIUS, max_unpacked=_CAP, max_member=sheet - 1)
    # Unless the caller says otherwise, 4 MiB: within the workbook's cap,
    # one byte past it is not parsed.
    padded = _rewritten(_FLUVIUS, b" " * (xlsx.MAX_MEMBER_BYTES + 1))
    with pytest.raises(ValueError, match="a member of the workbook unpacks past the size cap"):
        xlsx.rows(padded, max_unpacked=4 * _CAP)


_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_ONE_CELL = '<sheetData><row><c r="A1" t="s"><v>0</v></c></row></sheetData>'


def _sheet_of(data: str, strings: str = "") -> bytes:
    """A workbook of one sheet holding ``data``, with shared ``strings``."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/sharedStrings.xml", f'<sst xmlns="{_MAIN}">{strings}</sst>')
        z.writestr(_SHEET, f'<worksheet xmlns="{_MAIN}">{data}</worksheet>')
    return out.getvalue()


def _nested(tag: str, within: str, levels: int = 32_000) -> str:
    return f"<{tag}>" * levels + within + f"</{tag}>" * levels


@pytest.mark.parametrize(
    "payload",
    [
        _sheet_of(f"<sheetData>{_nested('row', '')}</sheetData>"),
        _sheet_of(_ONE_CELL, _nested("si", "<t>one</t><t>two</t>" * 1000)),
    ],
    ids=["rows", "strings"],
)
def test_elements_nested_in_their_own_kind_are_read_once(payload: bytes) -> None:
    """Each level of 32 000 nested rows was searched for every row below it,
    21 s for 761 zipped bytes, and each nested string copied the text of
    those it held, 153 MiB for 601."""
    started = time.monotonic()
    assert _peak(lambda: xlsx.rows(payload, max_unpacked=_CAP)) < 16 * 1024 * 1024
    assert time.monotonic() - started < 5.0


def test_a_string_s_runs_and_an_inline_string_are_read() -> None:
    """A shared string cut in runs, each with its own font, and a cell that
    holds its own text."""
    data = (
        '<sheetData><row><c r="A1" t="s"><v>0</v></c>'
        '<c r="B1" t="inlineStr"><is><r><t>per </t></r><r><t>kWh</t></r></is></c>'
        '<c r="C1" t="inlineStr"/></row></sheetData>'
    )
    strings = "<si><r><rPr><b/></rPr><t>Fluvius </t></r><r><t>Antwerpen</t></r></si>"
    assert xlsx.rows(_sheet_of(data, strings), max_unpacked=_CAP) == [
        {"A": "Fluvius Antwerpen", "B": "per kWh", "C": ""}
    ]


def _shown(text: str, cells: int) -> bytes:
    """A workbook with ``cells`` cells showing one shared string."""
    rows = "".join(f'<row><c r="A{n}" t="s"><v>0</v></c></row>' for n in range(1, cells + 1))
    return _sheet_of(f"<sheetData>{rows}</sheetData>", f"<si><t>{text}</t></si>")


def test_a_string_many_cells_show_is_counted_for_each() -> None:
    """2 kB of zip made each of its cells a copy of a million characters,
    and Home Assistant short of 3 GB."""
    payload = _shown(" " + "a" * 1_000_000, 4_000)
    assert len(payload) < 20_000

    def read() -> None:
        with pytest.raises(ValueError, match="more text than the size cap"):
            xlsx.rows(payload, max_unpacked=_CAP)

    assert _peak(read) < 32 * 1024 * 1024
    # Shown as often as fits, the string is one string.
    rows = xlsx.rows(_shown(" " + "a" * 1_000, 4_000), max_unpacked=_CAP)
    assert rows == [{"A": "a" * 1_000}] * 4_000
