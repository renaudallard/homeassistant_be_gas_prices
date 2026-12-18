#!/usr/bin/env python3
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

"""Check the source references in docs/ and the README.

The docs name files, and the symbols inside them, by name and never by line
number: a path and a symbol are what a reader greps for, and neither moves
when a function grows. What can rot is a rename the prose did not follow,
which is what is checked:

  1. Every file a doc names in backticks resolves to one on disk.
  2. Every ``file.md#anchor`` resolves to a heading in that file.
  3. Every markdown link to a file, ``[text](file.md#anchor)``, resolves the
     same way, relative to the linking doc as a browser reads it.
  4. Every private name a doc or the README spells in backticks, ``_name``
     or ``module._name``, is defined somewhere in the tree: a function,
     class, assignment, attribute, argument, string key or module. A
     leading underscore is never a prose word, so a miss is a rename. Test
     helpers count, since the docs describe the tests too.

All four fail the run, each being provably wrong. One more thing is
reported and never gated: any other backticked name beside a file that the
tree defines nowhere. Some are renames; most are prose words and Home
Assistant's own names, and no rule tells them apart.

The same check as electricity's scripts/doc_ref_check.py, on this tree.

Usage:  doc_ref_check.py [--verbose]
"""

from __future__ import annotations

import ast
import functools
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"

# Where a doc's path token may live. The docs write provider refs bare
# ("mega.py", not "providers/mega.py"), which is why the list is not just "".
BASES = (
    "",
    "custom_components/be_gas_prices/",
    "custom_components/be_gas_prices/providers/",
    "custom_components/be_gas_prices/translations/",
    "scripts/",
    "tests/",
    "tests/recorder/",
    ".github/workflows/",
)
SOURCE_EXT = "py|yml|yaml|json|sh|toml|cfg|txt|md"
FILE_REF = re.compile(rf"`([A-Za-z0-9_./-]+\.(?:{SOURCE_EXT}))`")
ANCHOR_REF = re.compile(r"\b([A-Za-z0-9_./-]+\.md)#([a-z0-9_-]+)")
LINK_REF = re.compile(rf"\]\(([A-Za-z0-9_./-]+\.(?:{SOURCE_EXT}))(?:#([a-z0-9_-]+))?\)")
SELF_ANCHOR = re.compile(r"\]\(#([a-z0-9_-]+)\)")
IDENT = re.compile(r"`([A-Za-z_][A-Za-z0-9_]*)`")
# A private name, bare or behind a dotted module path, with or without the
# call parentheses: the part after the last dot is what must exist. It ends
# on a letter or digit, so a URL piece such as `_res_` is not one.
PRIVATE_REF = re.compile(
    r"`(?:[A-Za-z_][A-Za-z0-9_]*\.)*(_[A-Za-z](?:[A-Za-z0-9_]*[A-Za-z0-9])?)(?:\(\))?`"
)
PRIVATE_KEY = re.compile(r"_[A-Za-z][A-Za-z0-9_]*")
HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*$")

# Names that are no file of this repository: what the workflows write into
# the card archive, and Home Assistant's own configuration file. A doc
# naming them is right.
NOT_OURS = frozenset(
    {
        "configuration.yaml",
        "coverage.md",
        "gas/law.json",
        "gas/network.json",
        "gas/vat.json",
        "indices/bolt.json",
        "indices/energiebe.json",
        "law.json",
        "network.json",
        "parser.txt",
        "pdfs.json",
        "unparsed.json",
        "vat.json",
    }
)
# Words in backticks that look like identifiers and are no symbol of this
# tree: literals, and the builtins the docs contrast types with.
LITERALS = frozenset(
    {
        "True",
        "False",
        "None",
        "int",
        "str",
        "float",
        "bool",
        "dict",
        "list",
        "set",
        "tuple",
        "bytes",
        "true",
        "false",
        "null",
    }
)


def resolve(rel: str) -> Path | None:
    """The file a doc's path token names, or None."""
    for base in BASES:
        candidate = ROOT / f"{base}{rel}"
        if candidate.is_file():
            return candidate
    return None


def resolve_link(doc: Path, rel: str) -> Path | None:
    """The file a markdown link names, relative to the linking doc as a
    browser reads it. No fallback to the path-token bases: a link that only
    resolves from the repository root is one the browser answers 404 to."""
    candidate = (doc.parent / rel).resolve()
    return candidate if candidate.is_file() else None


@functools.cache
def anchors_of(path: Path) -> set[str]:
    """Every heading in a markdown file, as GitHub slugs it: lowercased,
    punctuation dropped, then each space a hyphen. Runs are not collapsed,
    so ``a * b`` is ``a--b``, and a heading seen before gets ``-1``, ``-2``."""
    out: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        found = HEADING.match(line)
        if not found:
            continue
        text = re.sub(r"[^\w\- ]", "", found.group(1).replace("`", "").lower())
        slug = text.replace(" ", "-")
        anchor, n = slug, 0
        while anchor in out:
            n += 1
            anchor = f"{slug}-{n}"
        out.add(anchor)
    return out


@functools.cache
def symbols_of(path: Path) -> set[str]:
    """Every name a module defines: functions, classes, assignments,
    attributes, arguments and the private string keys it writes."""
    if path.suffix != ".py":
        return set()
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, ValueError):
        return set()
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            out.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            out.add(node.id)
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            out.add(node.attr)
        elif isinstance(node, ast.arg):
            out.add(node.arg)
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and PRIVATE_KEY.fullmatch(node.value)
        ):
            # A stored key the code writes, "_seen_on" or "_via".
            out.add(node.value)
    return out


def defined_anywhere() -> set[str]:
    """Every name the tree defines, test helpers and module names included,
    for the private-name check."""
    out: set[str] = set()
    for folder in ("custom_components", "scripts", "tests"):
        for source in (ROOT / folder).rglob("*.py"):
            out.add(source.stem)
            out |= symbols_of(source)
    return out


def main() -> int:
    verbose = "--verbose" in sys.argv
    everywhere: set[str] = set()
    for base in BASES[1:]:
        folder = ROOT / base
        if folder.is_dir():
            for source in folder.glob("*.py"):
                everywhere |= symbols_of(source)

    files_seen = anchors_seen = 0
    defined = defined_anywhere()
    docs = [*sorted(DOCS.rglob("*.md")), ROOT / "README.md"]
    missing_private: list[str] = []
    missing_files: list[str] = []
    missing_anchors: list[str] = []
    unknown_symbols: list[str] = []

    for doc in docs:
        if not doc.is_file():
            continue
        for number, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            for name in PRIVATE_REF.findall(line):
                if name not in defined:
                    missing_private.append(f"{doc.name}:{number} `{name}`")
            named: set[str] = set()
            for rel in FILE_REF.findall(line):
                if rel in NOT_OURS:
                    continue
                files_seen += 1
                target = resolve(rel)
                if target is None:
                    missing_files.append(f"{doc.name}:{number} `{rel}`")
                    continue
                named |= symbols_of(target)
            for rel, anchor in LINK_REF.findall(line):
                files_seen += 1
                target = resolve_link(doc, rel)
                if target is None:
                    missing_files.append(f"{doc.name}:{number} ({rel})")
                    continue
                if not anchor:
                    continue
                anchors_seen += 1
                if anchor not in anchors_of(target):
                    missing_anchors.append(f"{doc.name}:{number} {rel}#{anchor}")
            for anchor in SELF_ANCHOR.findall(line):
                anchors_seen += 1
                if anchor not in anchors_of(doc):
                    missing_anchors.append(f"{doc.name}:{number} #{anchor}")
            # Bare tokens outside a link; the links were counted above.
            for rel, anchor in ANCHOR_REF.findall(LINK_REF.sub("", line)):
                target = resolve(rel)
                if target is None:
                    continue
                anchors_seen += 1
                if anchor not in anchors_of(target):
                    missing_anchors.append(f"{doc.name}:{number} {rel}#{anchor}")
            if not named:
                continue
            for ident in IDENT.findall(line):
                if ident in LITERALS or ident in named or ident in everywhere:
                    continue
                unknown_symbols.append(f"{doc.name}:{number} `{ident}`")

    print(f"file references : {files_seen}")
    print(f"markdown anchors: {anchors_seen}")
    print(f"names beside a file that this tree does not define: {len(unknown_symbols)}")
    if verbose:
        for line in unknown_symbols:
            print(f"    {line}")
    for line in missing_files:
        print(f"    MISSING FILE   {line}")
    for line in missing_anchors:
        print(f"    MISSING ANCHOR {line}")
    for line in missing_private:
        print(f"    MISSING NAME   {line}")
    if missing_files or missing_anchors or missing_private:
        print(
            f"\nFAIL: {len(missing_files)} file reference(s), "
            f"{len(missing_anchors)} anchor(s) and {len(missing_private)} private "
            "name(s) name something that is not there. A file or a symbol was "
            "renamed or removed and the prose did not follow; fix the name, or "
            "add a file to NOT_OURS if it is something a workflow writes."
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
