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

"""The doc reference checker, on a docs tree of its own, and on this one."""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import doc_ref_check as drc  # type: ignore[import-not-found]


def _tree(tmp_path: Path, *docs: tuple[str, str], readme: str = "# Readme\n\n## Setup\n") -> Path:
    root = tmp_path / "repo"
    (root / "docs" / "providers").mkdir(parents=True)
    (root / "README.md").write_text(readme, encoding="utf-8")
    for name, body in docs:
        (root / "docs" / name).write_text(body, encoding="utf-8")
    return root


def _run(monkeypatch: pytest.MonkeyPatch, root: Path) -> int:
    monkeypatch.setattr(drc, "ROOT", root)
    monkeypatch.setattr(drc, "DOCS", root / "docs")
    monkeypatch.setattr(sys, "argv", ["doc_ref_check.py"])
    return int(drc.main())


def test_the_docs_of_this_tree_name_nothing_that_is_gone(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """What CI runs: a file, anchor or private name a doc or the README
    names that is no longer there."""
    assert drc.main() == 0, capsys.readouterr().out


def test_links_that_resolve_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _tree(
        tmp_path,
        (
            "guide.md",
            "# Guide\n\n## The map\n\nSee [providers](providers/bolt.md#rows) and "
            "[readme](../README.md#setup).\n",
        ),
        ("providers/bolt.md", "# Bolt\n\n## Rows\n\nBack to [the guide](../guide.md#the-map).\n"),
    )
    assert _run(monkeypatch, root) == 0
    assert "MISSING" not in capsys.readouterr().out


def test_a_dangling_link_or_link_anchor_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _tree(
        tmp_path,
        (
            "guide.md",
            "# Guide\n\nSee [old](old-architecture.md#the-map) and "
            "[rows](providers/bolt.md#no-such-heading).\n",
        ),
        ("providers/bolt.md", "# Bolt\n\n## Rows\n"),
    )
    assert _run(monkeypatch, root) == 1
    out = capsys.readouterr().out
    assert "MISSING FILE   guide.md:3 (old-architecture.md)" in out
    assert "MISSING ANCHOR guide.md:3 providers/bolt.md#no-such-heading" in out


def test_a_link_a_browser_cannot_follow_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A link resolves relative to the doc, as a browser follows it, never
    from the repository root; a same-page anchor is checked too."""
    root = _tree(
        tmp_path,
        (
            "guide.md",
            "# Guide\n\n## The map\n\nSee [arch](docs/architecture.md), [tool](../scripts/tool.py), "
            "[gone](../scripts/gone.py), [me](#the-map) and [nowhere](#nowhere).\n",
        ),
        ("architecture.md", "# Architecture\n"),
        ("providers/bolt.md", "# Bolt\n\nBack to the [readme](README.md).\n"),
    )
    (root / "scripts").mkdir()
    (root / "scripts" / "tool.py").write_text("", encoding="utf-8")
    assert _run(monkeypatch, root) == 1
    out = capsys.readouterr().out
    assert "MISSING FILE   guide.md:5 (docs/architecture.md)" in out
    assert "MISSING FILE   guide.md:5 (../scripts/gone.py)" in out
    assert "MISSING ANCHOR guide.md:5 #nowhere" in out
    assert "MISSING FILE   bolt.md:3 (README.md)" in out
    assert "tool.py" not in out
    assert "#the-map" not in out


def test_a_heading_is_slugged_the_way_github_slugs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Underscores stay, each space is a hyphen once the punctuation is
    gone, runs are not collapsed, and a repeated heading takes ``-1``."""
    root = _tree(
        tmp_path,
        (
            "guide.md",
            "# Guide\n\n## Spot: `factor * mean(spot) + base`\n\n## Rows\n\n## Rows\n\n"
            "## fetch_for_month\n\n"
            "See [ok](#spot-factor--meanspot--base), [again](#rows-1), [own](#fetch_for_month) "
            "and [collapsed](#spot-factor-meanspot-base).\n",
        ),
    )
    assert _run(monkeypatch, root) == 1
    out = capsys.readouterr().out
    assert "MISSING ANCHOR guide.md:11 #spot-factor-meanspot-base" in out
    assert out.count("MISSING") == 1


def test_a_file_the_readme_names_is_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _tree(tmp_path, readme="# Readme\n\nSee `scripts/gone.py` and `configuration.yaml`.\n")
    assert _run(monkeypatch, root) == 1
    out = capsys.readouterr().out
    assert "MISSING FILE   README.md:3 `scripts/gone.py`" in out
    assert out.count("MISSING") == 1


def test_each_file_is_read_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A module is parsed once and a doc's headings read once, however many
    lines name them."""
    root = _tree(
        tmp_path,
        (
            "guide.md",
            "# Guide\n\n" + "`pricing.py` binds `kept`, see [it](../README.md#setup).\n" * 3,
        ),
    )
    package = root / "custom_components" / "be_gas_prices"
    package.mkdir(parents=True)
    (package / "pricing.py").write_text("def kept():\n    pass\n", encoding="utf-8")
    drc.symbols_of.cache_clear()
    drc.anchors_of.cache_clear()
    reads: Counter[Path] = Counter()
    read_text = Path.read_text

    def counting(self: Path, *args: Any, **kwargs: Any) -> str:
        reads[self.resolve()] += 1
        return read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting)
    assert _run(monkeypatch, root) == 0
    assert reads[(package / "pricing.py").resolve()] == 1
    # Once for what it names, once for its headings.
    assert reads[(root / "README.md").resolve()] == 2


def test_a_private_name_the_tree_does_not_define_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A test helper, an attribute, a stored key and a module name all count
    as defined, and so does a name behind a dotted module path; a URL piece
    ending in an underscore is no name."""
    root = _tree(
        tmp_path,
        (
            "guide.md",
            "# Guide\n\n"
            "`_kept` and `pricing._kept()` and `self_check._attr` stand.\n"
            "`_helper` lives in the tests, `_via` is a key, `_pdf` a module, `_res_` a URL piece.\n"
            "`_renamed` is gone.\n",
        ),
    )
    package = root / "custom_components" / "be_gas_prices"
    package.mkdir(parents=True)
    (package / "pricing.py").write_text(
        "def _kept():\n    pass\n\n\nclass C:\n    def f(self):\n"
        "        self._attr = 1\n        return {'_via': 1}\n",
        encoding="utf-8",
    )
    (package / "_pdf.py").write_text("", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_x.py").write_text("_helper = 1\n", encoding="utf-8")
    assert _run(monkeypatch, root) == 1
    out = capsys.readouterr().out
    assert "MISSING NAME   guide.md:5 `_renamed`" in out
    assert out.count("MISSING NAME") == 1
