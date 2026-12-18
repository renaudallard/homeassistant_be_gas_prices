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

"""A card's figures held to its contract's card of the month before."""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

# scripts/ is not a package, so it is added to sys.path above rather than
# imported by dotted path; mypy cannot follow that.
import live_check as lc  # type: ignore[import-not-found]
import month_jump  # type: ignore[import-not-found]

FIXTURES = Path(__file__).parent / "fixtures"


def _row(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(
        (FIXTURES / "octaplus" / f"archive_row_{name}.json").read_text(encoding="utf-8")
    )
    return data


def test_the_octaplus_fee_cut_is_the_one_figure_that_jumped() -> None:
    """The archive's November and December 2026 Basic Online rows in
    Flanders: the fixed fee went from 40,00 to 10,00 EUR a year, and nothing
    else moved by a factor."""
    moved = month_jump.jumps(
        _row("basiconline_flanders_2026-11"), _row("basiconline_flanders_2026-12")
    )
    assert moved == [month_jump.Jump("energy.fee", 40.0, 10.0)]


def test_figures_skip_bookkeeping_and_flags() -> None:
    row = {"_seen_on": 7, "a": {"b": 1.5, "flag": True, "c": None}, "d": 2}
    assert dict(month_jump.figures(row)) == {"a.b": 1.5, "d": 2.0}


def test_figures_walk_the_lists_a_tier_is_kept_in() -> None:
    row = {"tiers": {"t1": [15.68, 0.0226], "t2": [None, 0.0091]}}
    assert dict(month_jump.figures(row)) == {
        "tiers.t1.0": 15.68,
        "tiers.t1.1": 0.0226,
        "tiers.t2.1": 0.0091,
    }


def test_a_tier_price_per_kwh_is_judged() -> None:
    def row(price: float) -> dict[str, Any]:
        return {"dsos": {"ores_namur": {"tiers": {"t1": [15.68, price]}}}}

    assert month_jump.jumps(row(0.0226), row(0.0026)) == [
        month_jump.Jump("dsos.ores_namur.tiers.t1.1", 0.0226, 0.0026)
    ]
    assert month_jump.jumps(row(0.0226), row(0.0231)) == []


@pytest.mark.parametrize(
    ("before", "after", "jumped"),
    [
        (0.0156, 0.0817, True),  # more than three times
        (0.02, 0.06, False),  # three times, not more
        (0.001, 0.005, True),  # five times a tenth of a cent per kWh
        (0.0001, 0.0004, False),  # four times, but by less than MIN_CHANGE_SMALL
        (0.5, 2.009, True),  # by more than a cent, the floor of a figure of 1 or more
        (2.0, 2.009, False),
        (0.0, 70.0, True),  # from nothing
        (0.0303, 0.0, True),  # to nothing
        (-0.02, 0.025, True),  # changed sign
        (100.0, 15.0, True),
        (90.1, 95.0, False),
    ],
)
def test_a_figure_jumps_by_factor_sign_or_zero(before: float, after: float, jumped: bool) -> None:
    moved = month_jump.jumps({"energy": {"x": before}}, {"energy": {"x": after}})
    assert bool(moved) is jumped


@pytest.mark.parametrize(
    "path",
    [
        ("schema",),
        ("taxes", "contribution"),
        ("taxes", "excise"),
        ("taxes", "vat_rate"),
        ("taxes", "card_vat_rate"),
    ],
)
def test_what_the_law_sets_or_no_figure_is_not_compared(path: tuple[str, ...]) -> None:
    def nest(value: float) -> dict[str, Any]:
        out: dict[str, Any] = {path[-1]: value}
        for key in reversed(path[:-1]):
            out = {key: out}
        return out

    assert month_jump.jumps(nest(0.05), nest(0.5)) == []


def test_the_excise_bands_are_not_compared() -> None:
    def row(rate: float) -> dict[str, Any]:
        return {"taxes": {"excise": [[12000.0, rate], [None, 0.01183]]}}

    assert month_jump.jumps(row(0.010929), row(0.05)) == []


def test_a_figure_only_one_card_holds_is_not_compared() -> None:
    assert month_jump.jumps({}, {"energy": {"x": 1.0}}) == []
    assert month_jump.jumps({"energy": {"x": 1.0}}, {}) == []


def _archive(root: Path, rows: dict[str, dict[str, Any]]) -> Path:
    for name, row in rows.items():
        path = root / "cards" / f"{name}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(row), encoding="utf-8")
    return root


def _fee(value: float) -> dict[str, Any]:
    return {"energy": {"fee": value}}


def test_the_newest_row_is_held_to_the_month_before(tmp_path: Path) -> None:
    archive = _archive(
        tmp_path,
        {
            "s/c/flanders/2026-10": _fee(10.0),
            "s/c/flanders/2026-11": _fee(100.0),
            "s/c/flanders/2026-12": _fee(100.0),
            "s/d/flanders/2026-11": _fee(10.0),
            "s/d/flanders/2026-12": _fee(100.0),
        },
    )
    checks = lc.month_jumps(archive, date(2026, 12, 5))
    assert [(c.label, c.status) for c in checks] == [
        ("s/d/flanders: energy.fee against the month before", "fail")
    ]
    assert checks[0].detail.startswith("10.0 on the 2026-11 card, 100.0 on the 2026-12 card")


@pytest.mark.parametrize(
    ("rows", "why"),
    [
        (
            {"s/c/flanders/2026-09": _fee(10.0), "s/c/flanders/2026-10": _fee(100.0)},
            "a newest row two months old is a withdrawn product's",
        ),
        (
            {"s/c/flanders/2026-10": _fee(10.0), "s/c/flanders/2026-12": _fee(100.0)},
            "a gap leaves no month before to compare with",
        ),
        ({"s/c/flanders/2026-12": _fee(100.0)}, "a first card has nothing before it"),
    ],
)
def test_rows_with_nothing_to_compare_are_left_out(
    tmp_path: Path, rows: dict[str, dict[str, Any]], why: str
) -> None:
    assert lc.month_jumps(_archive(tmp_path, rows), date(2026, 12, 5)) == [], why


@pytest.mark.parametrize(
    "broken",
    ["{not json", "[1.0, 2.0]", "5", "null", b"\xff\xfe"],
    ids=["json", "list", "number", "null", "bytes"],
)
def test_a_row_that_is_no_card_leaves_the_others_judged(
    tmp_path: Path, broken: str | bytes
) -> None:
    archive = _archive(
        tmp_path,
        {
            "a/bad/flanders/2026-11": _fee(10.0),
            "s/c/flanders/2026-11": _fee(10.0),
            "s/c/flanders/2026-12": _fee(100.0),
        },
    )
    newest = archive / "cards" / "a" / "bad" / "flanders" / "2026-12.json"
    if isinstance(broken, bytes):
        newest.write_bytes(broken)
    else:
        newest.write_text(broken, encoding="utf-8")
    checks = lc.month_jumps(archive, date(2026, 12, 5))
    assert [c.label.split(":")[0] for c in checks] == ["s/c/flanders"]


def test_a_card_of_the_month_before_or_after_is_judged(tmp_path: Path) -> None:
    archive = _archive(
        tmp_path,
        {
            "s/late/flanders/2026-10": _fee(10.0),
            "s/late/flanders/2026-11": _fee(100.0),
            "s/ahead/flanders/2026-12": _fee(10.0),
            "s/ahead/flanders/2027-01": _fee(100.0),
        },
    )
    checks = lc.month_jumps(archive, date(2026, 12, 5))
    assert sorted(c.label.split(":")[0] for c in checks) == ["s/ahead/flanders", "s/late/flanders"]


def test_a_known_jump_is_a_notice_until_it_lapses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        lc,
        "_KNOWN_JUMPS",
        {("c", "flanders", "energy.fee", 15.0, 100.0): (date(2027, 1, 1), "the card prints 100")},
    )
    rows = {
        "s/c/flanders/2026-11": _fee(15.0),
        "s/c/flanders/2026-12": _fee(100.0),
        "s/c/flanders/2027-01": _fee(15.0),
        "s/c/flanders/2027-02": _fee(100.0),
    }
    archive = _archive(tmp_path, {k: v for k, v in rows.items() if k < "s/c/flanders/2027"})
    checks = lc.month_jumps(archive, date(2026, 12, 5))
    assert [c.status for c in checks] == ["notice"]
    assert checks[0].detail.endswith("the card prints 100")
    later = lc.month_jumps(_archive(tmp_path / "later", rows), date(2027, 2, 5))
    assert [c.status for c in later] == ["fail"]


def test_another_move_of_an_allowed_figure_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        lc,
        "_KNOWN_JUMPS",
        {("c", "flanders", "energy.fee", 15.0, 100.0): (date(2027, 1, 1), "the card prints 100")},
    )
    archive = _archive(
        tmp_path, {"s/c/flanders/2026-11": _fee(15.0), "s/c/flanders/2026-12": _fee(110.0)}
    )
    assert [c.status for c in lc.month_jumps(archive, date(2026, 12, 5))] == ["fail"]


def test_the_octaplus_december_fee_is_allowed(tmp_path: Path) -> None:
    """The allowance written for the real December 2026 cut, on both regions."""
    november = _row("basiconline_flanders_2026-11")
    december = _row("basiconline_flanders_2026-12")
    archive = _archive(
        tmp_path,
        {
            f"octaplus/octaplus_basiconline/{region}/{month}": row
            for region in ("flanders", "wallonia")
            for month, row in (("2026-11", november), ("2026-12", december))
        },
    )
    checks = lc.month_jumps(archive, date(2026, 12, 18))
    assert [c.status for c in checks] == ["notice", "notice"]


def test_no_archive_checks_nothing() -> None:
    assert lc.month_jumps(None, date(2026, 12, 5)) == []
