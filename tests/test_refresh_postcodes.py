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

"""scripts/refresh_postcodes.py: a source that comes back short or fails
writes nothing."""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory

from custom_components.be_gas_prices import postcode_map

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import refresh_postcodes as rp  # type: ignore[import-not-found]

KEYS = sorted(set(rp.SYNERGRID_GAS_DSOS.values()))


@pytest.fixture
def output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Where the map would be written, and no pause between requests."""
    path = tmp_path / "postcode_map.py"
    monkeypatch.setattr(rp, "OUTPUT", path)
    monkeypatch.setattr(rp.time, "sleep", lambda _s: None)
    return path


def _bpost(count: int) -> dict[str, list[str]]:
    return {f"{1000 + n}": [f"Town {n}"] for n in range(count)}


def _table(count: int) -> dict[str, tuple[str, ...]]:
    """``count`` postcodes, every DSO key served by one of them."""
    return {f"{1000 + n}": (KEYS[n % len(KEYS)],) for n in range(count)}


def test_a_short_bpost_list_writes_nothing(
    output: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A truncated file or a changed layout, not a smaller Belgium."""
    monkeypatch.setattr(rp, "bpost_postcodes", lambda: ("https://x/list.xls", _bpost(40)))
    built: list[Any] = []
    monkeypatch.setattr(rp, "build", lambda bpost: built.append(bpost))
    assert rp.main() == 1
    assert "aborting, nothing written: bpost lists 40 postcodes" in capsys.readouterr().err
    assert not built
    assert not output.exists()


def test_a_lookup_that_keeps_failing_writes_nothing(
    output: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Synergrid down: each request is tried ATTEMPTS times, then the run is
    given up rather than a map written without the postcodes it lost."""
    monkeypatch.setattr(
        rp, "bpost_postcodes", lambda: ("https://x/list.xls", _bpost(rp.MIN_POSTCODES))
    )
    calls: list[object] = []

    def down(request: object) -> bytes:
        calls.append(request)
        raise TimeoutError("timed out")

    monkeypatch.setattr(rp, "_read", down)
    assert rp.main() == 1
    assert len(calls) == rp.ATTEMPTS
    assert "aborting, nothing written: Synergrid" in capsys.readouterr().err
    assert not output.exists()


def test_a_lookup_answering_garbage_writes_nothing(
    output: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        rp, "bpost_postcodes", lambda: ("https://x/list.xls", _bpost(rp.MIN_POSTCODES))
    )
    monkeypatch.setattr(rp, "_read", lambda _request: b'"<html>maintenance</html>"')
    assert rp.main() == 1
    assert "unexpected answer" in capsys.readouterr().err
    assert not output.exists()


def test_a_flaky_lookup_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rp.time, "sleep", lambda _s: None)
    answers: list[Any] = [OSError("reset"), ValueError("half a body"), b'{"results": []}']

    def flaky(_request: object) -> bytes:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return bytes(answer)

    monkeypatch.setattr(rp, "_read", flaky)
    assert rp.search("1000") == []
    assert not answers


def test_a_short_map_writes_nothing(
    output: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Synergrid answering for too few postcodes is a broken walk."""
    monkeypatch.setattr(
        rp, "bpost_postcodes", lambda: ("https://x/list.xls", _bpost(rp.MIN_POSTCODES))
    )
    monkeypatch.setattr(rp, "build", lambda _bpost: (_table(rp.MIN_POSTCODES - 1), {}))
    assert rp.main() == 1
    assert f"only {rp.MIN_POSTCODES - 1} postcodes" in capsys.readouterr().err
    assert not output.exists()


def test_a_map_missing_a_dso_writes_nothing(
    output: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        rp, "bpost_postcodes", lambda: ("https://x/list.xls", _bpost(rp.MIN_POSTCODES))
    )
    table = {code: keys for code, keys in _table(rp.MIN_POSTCODES).items() if keys != (KEYS[0],)}
    table.update({f"{5000 + n}": (KEYS[1],) for n in range(rp.MIN_POSTCODES)})
    monkeypatch.setattr(rp, "build", lambda _bpost: (table, {}))
    assert rp.main() == 1
    assert f"no postcode for ['{KEYS[0]}']" in capsys.readouterr().err
    assert not output.exists()


def test_a_whole_map_is_written(output: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The control: the same run with nothing short writes the map."""
    monkeypatch.setattr(
        rp, "bpost_postcodes", lambda: ("https://x/list.xls", _bpost(rp.MIN_POSTCODES))
    )
    monkeypatch.setattr(rp, "build", lambda _bpost: (_table(rp.MIN_POSTCODES), {}))
    assert rp.main() == 0
    assert '"1000": (' in output.read_text(encoding="utf-8")


@pytest.mark.parametrize("lost", ["the file", "POSTCODES", "its postcodes", "UNPRICED"])
def test_a_map_the_last_run_left_broken_is_not_compared_with(
    output: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], lost: str
) -> None:
    """Compared with nothing, the run named no postcode that lost its gas
    and passed for one without a change. Told before Synergrid is asked."""
    kept = rp.render(_table(rp.MIN_POSTCODES), {}, "https://x/list.xls")
    broken = {
        "the file": "",
        "its postcodes": rp.render({}, {}, "https://x/list.xls"),
    }.get(lost, kept.replace(f"{lost}: dict", "OTHER: dict"))
    output.write_text(broken, encoding="utf-8")
    asked: list[None] = []
    monkeypatch.setattr(rp, "bpost_postcodes", lambda: asked.append(None))
    assert rp.main() == 1
    assert "aborting, nothing written: " in (err := capsys.readouterr().err)
    assert "holds no map to compare with" in err
    assert output.read_text(encoding="utf-8") == broken
    assert asked == []


def test_a_name_that_cannot_be_written_leaves_the_map(
    output: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Half a surrogate pair, which JSON can hold, emptied the module."""
    table = _table(rp.MIN_POSTCODES)
    kept = rp.render(table, {}, "https://x/list.xls")
    output.write_text(kept, encoding="utf-8")
    monkeypatch.setattr(
        rp, "bpost_postcodes", lambda: ("https://x/list.xls", _bpost(rp.MIN_POSTCODES))
    )
    monkeypatch.setattr(rp, "build", lambda _bpost: (table, {"1005": ("Ene\ud800xis",)}))
    with pytest.raises(UnicodeEncodeError):
        rp.main()
    assert output.read_text(encoding="utf-8") == kept


def test_a_name_synergrid_gives_is_written_as_a_string() -> None:
    """A gas DSO without a key is written under UNPRICED as Synergrid names
    it. Put between quotes as it came, a name holding a quote became code in
    a module every installation imports."""
    names = (
        'Enexis", __import__("os").getpid(), "',
        "back\\slash",
        "two\nlines",
        "Réseau d'Énergies",
    )
    module = rp.render({"2387": ()}, {"2387": names}, "https://x/list.xls")
    # Read as literals, so a name that became code is refused, never run.
    tables = {
        node.target.id: ast.literal_eval(node.value)
        for node in ast.parse(module).body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.value is not None
    }
    assert tables == {"POSTCODES": {"2387": ()}, "UNPRICED": {"2387": names}}


def test_the_writer_gives_back_the_table_in_the_repository(
    freezer: FrozenDateTimeFactory,
) -> None:
    """The module installations import is what the writer makes of the
    tables it holds, byte for byte, on the day and source its header names."""
    kept = rp.OUTPUT.read_text(encoding="utf-8")
    day = re.search(r"^# Generated by scripts/refresh_postcodes\.py on (\S+)\.$", kept, re.M)
    source = re.search(r"^# \((\S+\.xls)\)$", kept, re.M)
    assert day is not None and source is not None
    freezer.move_to(day.group(1))
    assert rp.render(postcode_map.POSTCODES, postcode_map.UNPRICED, source.group(1)) == kept


def test_a_postcode_without_a_province_is_read_where_an_override_names_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """bpost gives SHAPE's 7010 no province, as it does institutions'
    postcodes, but ORES counts its gas access points: kept for its override."""
    page = b'<a href="https://x/zipcodes_num_fr_2025.xls">'
    header = dict(enumerate(rp.BPOST_HEADER))
    rows: list[dict[int, Any]] = [
        header,
        {0: 7000.0, 1: "Mons", 2: "", 3: "Mons", 4: "Hainaut"},
        {0: 7010.0, 1: "SHAPE", 2: "", 3: "", 4: ""},
        {0: 1011.0, 1: "Bruxelles (Parlement)", 2: "", 3: "", 4: ""},
    ]
    monkeypatch.setattr(rp, "_get", lambda _url: page)
    monkeypatch.setattr(rp, "xls_rows", lambda _data: rows)
    _url, postcodes = rp.bpost_postcodes()
    assert postcodes == {"7000": ["Mons"], "7010": ["SHAPE"]}
    assert rp.OVERRIDES["7010"] == ("ores",)


def _gas(*parts: str) -> str:
    """Synergrid's answer for a locality, gas alone."""
    shown = "".join(f"<h3>{part}" for part in parts)
    return (
        '<div class="dnb_result g"><div class="type">Gas</div><div class="info">'
        f"{shown}</div></div>"
    )


@pytest.mark.parametrize(
    ("answer", "names"),
    [
        (
            _gas(
                "Distributienetbeheerder</h3><p>RESA</p>",
                'Netoperator</h3><p><a href="https://www.resa.be" target="_blank">RESA</a></p>',
            ),
            ["RESA"],
        ),
        (
            _gas(
                "Distributienetbeheerder</h3>"
                '<p><a href="https://www.ores.be" target="_blank">ORES Assets</a></p>'
            ),
            [],
        ),
        (_gas("Distributienetbeheerder</h3><p>-</p>"), []),
        ('<div class="dnb_result e"></div>', None),
    ],
    ids=["4000 Liège", "6880 Bertrix", "none", "no answer"],
)
def test_a_linked_operator_is_not_a_dso_that_serves_gas(
    monkeypatch: pytest.MonkeyPatch, answer: str, names: list[str] | None
) -> None:
    """Synergrid's answers of 28 December 2026: a place without gas has the
    operator to ask as a link, where it had a dash in October. Read as its
    DSO, it gave 183 Walloon postcodes gas."""
    monkeypatch.setattr(rp, "_synergrid", lambda _form: answer)
    assert rp.gas_dsos("6880", "Bertrix") == names


def test_a_postcode_that_gains_gas_is_named(
    output: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Synergrid names a DSO in 1367 since, where ORES counts no connection."""
    table = _table(rp.MIN_POSTCODES)
    before = {**table, "1367": (), "1368": ()}
    output.write_text(rp.render(before, {}, "https://x/list.xls"), encoding="utf-8")
    monkeypatch.setattr(
        rp, "bpost_postcodes", lambda: ("https://x/list.xls", _bpost(rp.MIN_POSTCODES))
    )
    monkeypatch.setattr(rp, "build", lambda _bpost: ({**table, "1368": ()}, {}))
    assert rp.main() == 0
    warned = [line for line in capsys.readouterr().err.splitlines() if "no gas before" in line]
    assert warned == [
        f"warning: 1367: no gas before, now {table['1367']}; check the DSO counts a connection"
    ]


def test_a_postcode_that_loses_a_dso_is_named(
    output: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Synergrid answering short in one postcode reads as its DSO gone, and
    the run wrote it without a word: one gone from the list, one without its
    gas, one with a DSO of two left, one on another, and a name without a
    key no longer given."""
    table = _table(rp.MIN_POSTCODES)
    before = {
        **table,
        "9990": ("ores",),
        "1001": ("ores",),
        "1002": tuple(sorted({KEYS[2], "sibelga"})),
        "1003": ("resa",),
    }
    now = {**table, "1001": ()}
    output.write_text(
        rp.render(before, {"1004": ("Enexis",), "1005": ("Enexis",)}, "https://x/list.xls"),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        rp, "bpost_postcodes", lambda: ("https://x/list.xls", _bpost(rp.MIN_POSTCODES))
    )
    monkeypatch.setattr(rp, "build", lambda _bpost: (now, {"1005": ("Enexis",)}))
    assert rp.main() == 0
    changed = "check the DSO changed there"
    assert [line for line in capsys.readouterr().err.splitlines() if "warning" in line] == [
        f"warning: 1001: was ('ores',), now (); {changed}",
        f"warning: 1002: was {before['1002']}, now {now['1002']}; {changed}",
        f"warning: 1003: was ('resa',), now {now['1003']}; {changed}",
        "warning: 9990: was ('ores',), no longer listed",
        "warning: 1004: Enexis no longer named there",
    ]
