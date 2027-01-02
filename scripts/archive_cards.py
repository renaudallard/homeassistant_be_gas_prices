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

"""Store today's gas tariff cards in the card archive.

Walks every registered (supplier, contract, region), fetches the card the
integration would price on right now and writes what it parsed to
``<out>/cards/<supplier>/<contract>/<region>/<YYYY-MM>.json``, filed under the
month the card's own publication label names. A card with no end date whose
label names an earlier month is in force in the month of the run as well, and
is filed under that month too, unless a card naming it is held there or a
card no reader could read was current in that month. A row is the snapshot
exactly as ``snapshot_codec.snapshot_to_json`` writes it, which is what
``month_cards.fetch_archived_card`` reads for a month a supplier's own archive
cannot serve, plus three keys of the archive's own:

  - ``_seen_on``: the day the card was read, moved on when it or what reads
    it changed, and kept by a replay;
  - ``_sources``: every page and PDF the parse read, each with its text under
    ``<out>/texts/<YYYY-MM>/<sha256>.txt`` and, for a PDF, its digest and
    what read it: the PDF readers' versions with a digest of the render
    code, or the OCR engine's version;
  - ``_via``: ``live`` for the card that was current, ``archive`` for one
    mirrored from the supplier's own archive.

Run daily by .github/workflows/archive_cards.yml into the gas/ directory of
the be_price_cards repository, which the electricity and water integrations
share. A row is rewritten only when the parse changed, so a quiet day leaves
nothing to commit, and months more than ``--keep-months`` before this one are
removed with the texts no row names any more.

With ``--pdfs DIR`` the PDF behind every row that the archive has not recorded
yet is written to ``DIR/gas-<YYYY-MM>/<sha256>.pdf``, the month being the
card's, and the workflow uploads each directory as the assets of the release
of that name; ``<out>/pdfs.json`` then says which release holds each digest.
The digest is also what keeps a daily run cheap: a card whose bytes the
archive already holds is served its stored text instead of being rendered
again, by the same readers and render code only. A card no row names is kept
too: one that downloaded and no reader could read, a past month's card its
reader refused included, is named in ``<out>/unparsed.json`` by the row it
would have become and filed under that row's month, and any other goes under
the month of the run.

Every supplier's index publication (its ``fetch_index``) is kept as
``<out>/indices/<supplier>.json``, {index: {"YYYY-MM": EUR/MWh}}, merged into
what earlier runs kept, so a month the supplier's page stopped listing stays.
The law is read the way the live check reads it, and what the integration
bills each month on from it goes to ``<out>/law.json`` the same way, so a
month FPS Finance's tariff and Justel no longer give stays, and a figure the
tariff gave is not replaced by the yearly step Justel prints. The network sheet
of every DSO a custom entry can take its network from is read with the
integration's readers too, and what each gives every month of last year and
this one goes to ``<out>/network.json``, so a year the regulator stops
listing stays.

A parser fix reaches the stored months by itself. When the parser sources,
the PDF readers or the OCR engine changed since the rows were last replayed
(their digest is stamped in ``parser.txt``), or with ``--reparse``, every row
is parsed again from the texts it names, the clock pinned to the day it was
captured and no supplier contacted, and rewritten where the parse came out
differently. A card whose text other readers, render code or OCR engine made
is read again from its kept bytes, so a render fix, a reader upgrade and a
new glyph library reach them as well. ``--removed-rows FILE`` lists the rows
the replay removed, ``--unreplayable FILE`` those it could not replay, and
``--ocr-failures FILE`` the cards the OCR engine could not read, a removed row
read off an image among them, for the workflow to file.

``--backfill N`` also asks every supplier that keeps an archive of its own for
the N closed months before this one, through the ``fetch_for_month`` the
integration uses, and stores each card not held yet, under the month it names
like a live row: insurance against a supplier dropping its archive. A held
month whose PDF no upload recorded is fetched again for its bytes alone.

Exits 0 when at least one card was stored or found unchanged and 1 when none
was. That is the runner's problem rather than a supplier's; the live check is
what reports the suppliers.

Usage:
    python scripts/archive_cards.py --out tmp/archive [--pdfs tmp/pdfs]
        [--only engie ...] [--backfill 12] [--reparse] [--index-only]
        [--ocr-failures FILE] [--removed-rows FILE] [--unreplayable FILE]
        [--pdf-base-url https://github.com/<owner>/be_price_cards/releases/download]
        [--archive-base-url https://github.com/<owner>/be_price_cards/blob/main/gas]
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import functools
import hashlib
import inspect
import json
import re
import sys
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import aiohttp
from freezegun import freeze_time

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

# scripts/ is not a package; the lines above put it on sys.path so the render
# cache is the one the live check reads too, and the retry, the patience with a
# supplier that does not answer, the card month and the target list are the
# live check's own.
from card_texts import (  # type: ignore[import-not-found]  # noqa: E402
    PARSER_STAMP,
    ROWS,
    ROWS_GLOB,
    StoredTexts,
    engine_version,
    in_daemon_thread,
    read_stamp,
    read_text,
    readers_line,
)
from homeassistant.util import dt as dt_util  # noqa: E402
from live_check import (  # type: ignore[import-not-found]  # noqa: E402
    BRUSSELS,
    GIVE_UP_AFTER,
    Patience,
    check_excise_law,
    check_excise_tariff,
    copied_row,
    escape_stdout,
    fetch_with_retry,
    is_transient,
    label_month,
    targets,
)

from custom_components.be_gas_prices import (  # noqa: E402
    brugel,
    cwape,
    excise_law,
    fluvius,
    tarbel,
)
from custom_components.be_gas_prices.const import (  # noqa: E402
    BRUSSELS_DSO_KEYS,
    GAS_EXCISE_KNOWN_FROM,
    GAS_EXCISE_KNOWN_UNTIL,
)
from custom_components.be_gas_prices.providers import (  # noqa: E402
    _energyvision_index as energyvision_index,
)
from custom_components.be_gas_prices.providers import all_extractors, frank  # noqa: E402
from custom_components.be_gas_prices.providers._pdf import (  # noqa: E402
    fetch_pdf_bytes,
    memoise_text_fetches,
    render_through,
)
from custom_components.be_gas_prices.providers._pdf_render import (  # noqa: E402
    MIN_TEXT_LAYER_CHARS,
    extract_pdf_text,
    extract_pdf_text_layout,
    extract_pdf_text_rows,
)
from custom_components.be_gas_prices.providers._resolve import (  # noqa: E402
    law_contribution,
    law_excise,
    law_protected_excise,
)
from custom_components.be_gas_prices.providers.base import (  # noqa: E402
    CardNotReadableError,
    ExtractorError,
    IndexTable,
    OtherRegionCardError,
    SheetNetwork,
    SupplierExtractor,
    SupplierSnapshot,
    is_stand_in,
)
from custom_components.be_gas_prices.snapshot_codec import snapshot_to_json  # noqa: E402

# This integration's namespace in the cards repository: its releases are
# gas-<YYYY-MM>, one per month of cards.
_RELEASE_PREFIX = "gas"
_TEXTS = "texts"
_INDICES = "indices"
_MANIFEST = "pdfs.json"
_COVERAGE = "coverage.md"
_VAT = "vat.json"
_LAW = "law.json"
_NETWORK = "network.json"
_UNPARSED = "unparsed.json"
_COVERAGE_DIR = "coverage"
# The running month and the thirty-six before it, the same retention the
# other two namespaces keep: a fixed contract runs up to three years on the
# card of the month it was signed, and a product withdrawn since has no other
# copy of it.
_KEEP_MONTHS = 36
# What a parse depends on: the extractors, the shared readers and dataclasses
# beside them, the constants they key on and the codec the rows are written
# with.
_PKG = ROOT / "custom_components" / "be_gas_prices"
_PARSER_SOURCES = ("providers/*.py", "const.py", "snapshot_codec.py")
# The renderer behind each reader variant a row's card is read with, so a
# replay can render a card again. Eneco's and Luminus's own renderers read
# only their index tables, which no row names.
_RENDERERS: dict[str, Callable[[bytes], str]] = {
    "plain": extract_pdf_text,
    "layout": extract_pdf_text_layout,
    "rows": extract_pdf_text_rows,
}
_LEGEND = (
    "Each month links to what it was parsed from and to what came out of it: `pdf` is the",
    "card itself, in the releases of this repository, `page` the text of a page as it was",
    "read, and `json` the card as the integration parsed it. A month marked `(mirror)` was",
    "copied from the supplier's own archive rather than captured while it was current; a",
    "month marked `(not parsed)` is a card the archive holds but no reader could read, so",
    "there is no JSON to link; a month marked `(copy of YYYY-MM)` holds that earlier",
    "month's card, still in force in it; a blank cell is a month the archive does not hold.",
)


class _RecordingMemo(dict[str, str]):
    """The text memo the fetch helpers consult, noting what one fetch touched.

    One memo spans the run so a listing page, or a card two products share, is
    downloaded and parsed once. Each row still names only what its own parse
    read, so every read and write lands in ``touched``, which the caller
    clears before each fetch. The helpers test membership and then index, so
    a hit is a read here and a miss is a write.
    """

    def __init__(self) -> None:
        super().__init__()
        self.touched: set[str] = set()

    def __getitem__(self, key: str) -> str:
        self.touched.add(key)
        return super().__getitem__(key)

    def __setitem__(self, key: str, value: str) -> None:
        self.touched.add(key)
        super().__setitem__(key, value)


def _ocr_text(payload: bytes) -> str:
    """What the OCR engine reads off a card that carries no text layer.

    The last thing tried, and only here: an installation never runs the
    engine, it reads the row this walk writes. ``ocr_price_cards`` returns
    text shaped like pdfplumber's, so the supplier's own extractor parses it
    as it would a text layer.

    Taken from the engine's trusted text: a line on which it refused a mark
    is left out, so a figure that is there was read whole and one it could
    not read is missing, which fails the parse of a mandatory figure rather
    than pricing without it. A reading that holds too little of the card is
    held to the floor a text layer is held to.
    """
    try:
        from ocr_price_cards import read_pdf
    except ImportError as err:
        raise CardNotReadableError(
            "card has no text layer and ocr_price_cards is not installed"
        ) from err
    try:
        text = str(read_pdf(payload, strict=False).trusted_text)
    except Exception as err:  # the engine's own errors, whatever they are
        raise CardNotReadableError(f"OCR could not read the card: {err}") from err
    if len(text.strip()) < MIN_TEXT_LAYER_CHARS:
        raise CardNotReadableError(
            f"OCR read only {len(text.strip())} characters it was sure of, "
            "which is too little of a card to price on"
        )
    return text


def _ocr_failure(cards: _Cards, memo: _RecordingMemo, err: BaseException) -> bool:
    """Whether a failed fetch is the OCR engine's: it could not read the
    card, or what it read of the card failed the parse."""
    if isinstance(err, CardNotReadableError):
        return True
    return not is_transient(err) and _read_by_ocr(cards, memo)


def _read_by_ocr(cards: _Cards, memo: _RecordingMemo) -> bool:
    """Whether the parse read a card the OCR engine read. The reading may
    have been made for this parse or served from the memo, as a card two
    regions share is, or a replayed row's is."""
    read = {(variant, digest) for variant, _url, digest, _text in cards.calls}
    for key in memo.touched:
        variant, _, url = key.partition("\0")
        if url and url in cards.digests:
            read.add((variant, cards.digests[url]))
    return any(key in cards.ocr for key in read)


class _Cards(StoredTexts):
    """The render cache, plus where the card bytes are kept.

    ``pdfs.json`` says which digests are uploaded already. Bytes the archive
    has not recorded are held until a row names them and then written under
    ``pdf_dir`` in the directory of that row's month; bytes no row names, a
    card whose parse failed among them, are written under the month of the
    run (:meth:`file_the_rest`), or of the row a refused card would have
    become (``_name_refused``).

    A card the text readers refuse as page images is read by the OCR engine.
    A stored reading is served only to the engine that made it: a new glyph
    library reads more, or reads otherwise, so its cards are read again.
    """

    def __init__(self, out: Path, pdf_dir: Path | None) -> None:
        super().__init__(out)
        engine = engine_version()
        for key, read_with in list(self.ocr.items()):
            if read_with != engine:
                self.texts.pop(key, None)
                del self.ocr[key]
        # (variant, digest) -> the readers a replayed row names on a source,
        # whose text the replay parses again. A text served or rendered in
        # this run is the installed readers'.
        self.readers: dict[tuple[str, str], str] = {}
        self.pdf_dir = pdf_dir
        manifest = _read_json(out / _MANIFEST)
        self.kept: dict[str, str] = manifest if isinstance(manifest, dict) else {}
        self.saved: dict[str, str] = {}
        self.pending: dict[str, bytes] = {}
        # Every card downloaded for the target being walked, as (url, digest),
        # whether or not it rendered: a card published as page images raises
        # in the render, and that is the card to be named. Cleared per target.
        self.seen: list[tuple[str, str]] = []

    async def render(
        self, variant: str, url: str, payload: bytes, renderer: Callable[[bytes], str]
    ) -> str:
        self.seen.append((url, hashlib.sha256(payload).hexdigest()))
        try:
            text = await super().render(variant, url, payload, renderer)
        except CardNotReadableError:
            pass
        else:
            self.readers.pop((variant, self.digests[url]), None)
            return text
        digest = hashlib.sha256(payload).hexdigest()
        text = await in_daemon_thread(_ocr_text, payload)
        self.rendered += 1
        self.fresh[(variant, digest)] = text
        self.ocr[(variant, digest)] = engine_version()
        self.calls.append((variant, url, digest, text))
        return text

    def keep(self, digest: str, payload: bytes) -> None:
        if self.pdf_dir is None or digest in self.kept or digest in self.saved:
            return
        self.pending[digest] = payload

    def knows(self, digest: str) -> bool:
        """Whether this card is kept, or about to be: only then may a text
        that embeds it be folded down to a reference."""
        return digest in self.kept or digest in self.saved or digest in self.pending

    def missing(self, row: dict[str, Any] | None) -> list[str]:
        """The PDFs a held row names that no upload has recorded: an upload
        that failed after the row was pushed. Nothing is missing where this
        run keeps no PDFs at all. Bytes only pending count as missing: no row
        of this run may name them, and unnamed they go under the month of the
        run. Bolt's were: asked for a later month, its archive answered the
        card of a month held already, which left that card's bytes pending."""
        if row is None or self.pdf_dir is None:
            return []
        return [
            digest
            for digest in _pdfs_of(row.get("_sources", []))
            if digest not in self.kept and digest not in self.saved
        ]

    def file(self, month: str, digests: Iterable[str]) -> None:
        """Write the pending bytes a row read under that row's month."""
        for digest in digests:
            payload = self.pending.pop(digest, None)
            if payload is None or self.pdf_dir is None:
                continue
            rel = f"{_RELEASE_PREFIX}-{month}/{digest}.pdf"
            path = self.pdf_dir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
            self.saved[digest] = rel

    def file_the_rest(self, month: str) -> None:
        """Bytes no row named go under the month of the run: kept, findable by
        digest, without a row to say what they are."""
        self.file(month, list(self.pending))


@dataclass
class _Summary:
    stored: int = 0
    unchanged: int = 0
    backfilled: int = 0
    # Held months fetched again for the PDFs their upload never recorded.
    reoffered: int = 0
    absent: int = 0
    indices: int = 0
    replayed: int = 0
    reparsed: int = 0
    # Set when a kept card could not be downloaded for a replay for a reason
    # that says nothing about the card: the parser stamp then stays as it was,
    # so the next run replays again rather than never.
    download_failed: bool = False
    failed: list[str] = field(default_factory=list)
    # The failures that are the OCR engine's, those of ``failed`` and of
    # ``refused``: this walk is the only reader of such a card, so the
    # workflow files them.
    ocr_failed: list[str] = field(default_factory=list)
    given_up: list[str] = field(default_factory=list)
    unreplayable: list[str] = field(default_factory=list)
    # Rows whose own card the parser read and now refuses outright: a misread
    # an installation would otherwise go on billing, so they are removed, and
    # the workflow files them.
    refused: list[str] = field(default_factory=list)


def _read_json(path: Path) -> Any:
    """A stored JSON file, or None when there is none or it does not parse."""
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None


def _read_row(path: Path) -> dict[str, Any] | None:
    row = _read_json(path)
    return row if isinstance(row, dict) else None


def _dump(value: Any) -> str:
    """One key per line, sorted, so a day's diff on the archive is readable."""
    return json.dumps(value, indent=1, sort_keys=True, ensure_ascii=False) + "\n"


def _month_id(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def _months_before(today: date, months: int) -> str:
    """The month id ``months`` before ``today``'s month."""
    index = today.year * 12 + today.month - 1 - months
    return _month_id(index // 12, index % 12 + 1)


def _card_month(snapshot: SupplierSnapshot, today: date) -> str:
    """The month to file a card under: the one its label names, else today's."""
    named = label_month(snapshot.publication_label)
    return _month_id(*named) if named is not None else _month_id(today.year, today.month)


def _seen_in_force(snapshot: SupplierSnapshot, seen_on: date) -> str | None:
    """The month of ``seen_on`` for a card with no end date whose label names
    an earlier month, else None.

    Such a card is in force until another replaces it: Bolt left its variable
    card of June 2026 current, still titled June, through July. A month like
    that would hold no row, and once the card is replaced no supplier serves
    it (Bolt's own archive stops at December 2026), so the live card is filed
    under the month it was seen in as well, until a card naming that month
    comes.
    """
    if snapshot.valid_until is not None:
        return None
    seen = _month_id(seen_on.year, seen_on.month)
    return seen if _card_month(snapshot, seen_on) < seen else None


def _named_month(row: dict[str, Any] | None) -> str | None:
    """The month a held row's card names, or None where it names none."""
    label = row.get("publication_label") if row is not None else None
    named = label_month(label) if isinstance(label, str) else None
    return _month_id(*named) if named is not None else None


def _another_card(read: Iterable[dict[str, str]], sources: Iterable[dict[str, str]]) -> bool:
    """Whether the unreadable cards ``read`` name one ``sources`` do not.

    Such a card was current in the month, which is then not the earlier
    card's alone. A row of it filed for being seen in force
    (:func:`_seen_in_force`) would bill the month on that card, as July 2026
    would have been billed on Bolt's version 11 in Flanders while version 12,
    which does not read there, was in force. It would also take
    the unreadable card out of unparsed.json, which drops an entry whose
    month has a row. So no such row is written, and one held goes.
    """
    held = set(_pdfs_of(sources))
    return any(source["pdf"] not in held for source in read)


def _drop_seen_in_force(path: Path, read: list[dict[str, str]]) -> None:
    """Remove the row at ``path`` if :func:`_seen_in_force` filed it, now that
    :func:`_another_card`, unreadable, was current in its month."""
    row = _read_row(path)
    named = _named_month(row)
    if row is None or row.get("valid_until") is not None or named is None or named >= path.stem:
        return
    if _another_card(read, row.get("_sources", [])):
        path.unlink()


# A card handed over inside a document rather than downloaded on its own:
# OCTA+'s archive answers {"TariffSheet":"data:application/pdf;base64,..."}.
# The bytes are kept as a release asset like any other card, so storing the
# base64 as well would keep the same PDF a second time, a third larger. The
# payload is folded to a reference and put back from the kept copy when a
# replay needs it.
_EMBEDDED_CARD = re.compile(r"(data:[\w/+.-]+;base64,)([A-Za-z0-9+/=]{512,})")
_CARD_REF = re.compile(r"\{\{card:([0-9a-f]{64})\}\}")


def _fold_embedded_cards(text: str, cards: _Cards) -> str:
    """Replace every embedded card the archive keeps with a reference to it."""

    def fold(match: re.Match[str]) -> str:
        try:
            payload = base64.b64decode(match.group(2), validate=True)
        except (ValueError, binascii.Error):
            return match.group(0)
        digest = hashlib.sha256(payload).hexdigest()
        if not cards.knows(digest):
            # Nothing to put it back from later, so it stays as it came.
            return match.group(0)
        return f"{match.group(1)}{{{{card:{digest}}}}}"

    return _EMBEDDED_CARD.sub(fold, text)


async def _unfold_embedded_cards(text: str, kept_pdf: Callable[[str], Awaitable[bytes]]) -> str:
    """Put the kept cards back into a stored text, for a parse to read."""
    for digest in dict.fromkeys(_CARD_REF.findall(text)):
        payload = base64.b64encode(await kept_pdf(digest)).decode("ascii")
        text = text.replace(f"{{{{card:{digest}}}}}", payload)
    return text


def _write_text(out: Path, month: str, text: str) -> str:
    """Store ``text`` once, content-addressed, and return its path in ``out``.

    With surrogatepass, as ``card_texts.read_text`` reads it back: pypdf
    decodes a font's ToUnicode map that way, so a card can read as half a
    surrogate pair, which strict UTF-8 refuses."""
    payload = text.encode("utf-8", "surrogatepass")
    rel = f"{_TEXTS}/{month}/{hashlib.sha256(payload).hexdigest()}.txt"
    path = out / rel
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    return rel


def _source_entry(key: str, text: str, cards: _Cards) -> dict[str, str]:
    """One memo entry as a source. The readers key a rendered document
    ``<variant>\\0<url>`` and a text fetch by its URL alone, query included;
    a rendered document also names the digest of its bytes."""
    variant, sep, url = key.partition("\0")
    if not sep:
        return {"url": key, "variant": "text", "text": text}
    entry = {"url": url, "variant": variant, "text": text}
    digest = cards.digests.get(url)
    if digest is not None:
        entry["pdf"] = digest
        _mark_reading(entry, cards)
    return entry


def _mark_reading(entry: dict[str, str], cards: _Cards) -> None:
    """Name what read a PDF source: the OCR engine, which is also how an
    installation learns that its card was read off an image, or the PDF
    readers, whose text is served again to the same versions and render code
    only."""
    key = (entry["variant"], entry["pdf"])
    engine = cards.ocr.get(key)
    if engine is not None:
        entry["ocr"] = engine
    else:
        entry["readers"] = cards.readers.get(key, readers_line())


def _sources_of(memo: _RecordingMemo, cards: _Cards, month: str) -> list[dict[str, str]]:
    """Everything one parse read, each text stored under ``month``: the memo
    entries it touched, and any card the render hook was handed that never
    passed through the memo."""
    out = cards.archive
    sources = [
        _source_entry(key, _write_text(out, month, _fold_embedded_cards(memo[key], cards)), cards)
        for key in sorted(memo.touched)
    ]
    named = {(s["variant"], s["url"]) for s in sources}
    for variant, url, digest, text in cards.calls:
        if (variant, url) in named:
            continue
        named.add((variant, url))
        entry = {
            "url": url,
            "variant": variant,
            "text": _write_text(out, month, text),
            "pdf": digest,
        }
        _mark_reading(entry, cards)
        sources.append(entry)
    return sorted(sources, key=lambda s: (s["variant"] != "text", s["variant"], s["url"]))


def _memo_key(source: dict[str, str]) -> str:
    """The memo key a source was read under, the inverse of _source_entry."""
    if source["variant"] == "text":
        return source["url"]
    return f"{source['variant']}\0{source['url']}"


def _pdfs_of(sources: Iterable[dict[str, str]]) -> list[str]:
    return [s["pdf"] for s in sources if "pdf" in s]


def _row(
    snapshot: SupplierSnapshot, sources: list[dict[str, str]], seen_on: date, via: str
) -> dict[str, Any]:
    row = snapshot_to_json(snapshot)
    row["_seen_on"] = seen_on.isoformat()
    row["_sources"] = sources
    row["_via"] = via
    return row


def _same_card(existing: dict[str, Any], fresh: dict[str, Any]) -> bool:
    """Whether two rows hold the same card.

    The capture day is not the card, and neither is the path of a text a
    source was read from: a page carrying a nonce gives a new text every day
    while the parse, the URL, the reader and the PDF are all the same.
    """

    def settled(row: dict[str, Any]) -> dict[str, Any]:
        out = {k: v for k, v in row.items() if k != "_seen_on"}
        out["_sources"] = [
            {k: v for k, v in source.items() if k != "text"}
            for source in row.get("_sources", [])
            if isinstance(source, dict)
        ]
        return out

    return settled(existing) == settled(fresh)


def _write_whole(path: Path, text: str) -> None:
    """Write ``text`` as UTF-8, encoded before the file is opened: a text
    holding half a surrogate pair raises UnicodeEncodeError and leaves what
    the file held, which write_text had emptied by then."""
    payload = text.encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


def _write_row(path: Path, row: dict[str, Any]) -> bool:
    """Write a row unless the file already holds the same card; True when
    the file changed.

    Raises UnicodeEncodeError on a field holding half a surrogate pair, read
    off a card's text: an installation reads the row as UTF-8, and the row
    held there stays whole."""
    existing = _read_row(path)
    if existing is not None and _same_card(existing, row):
        return False
    _write_whole(path, _dump(row))
    return True


def _merge_index(held: Any, table: IndexTable, cutoff: str) -> IndexTable:
    """What the archive held for a supplier's indices with today's values on
    top, a value the supplier revised taking its new figure, and every month
    before ``cutoff`` dropped."""
    merged: IndexTable = {}
    old = held if isinstance(held, dict) else {}
    for name in sorted(set(old) | set(table)):
        months = old.get(name)
        values = {
            **(months if isinstance(months, dict) else {}),
            **table.get(name, {}),
        }
        kept = {m: float(v) for m, v in sorted(values.items()) if m >= cutoff}
        if kept:
            merged[name] = kept
    return merged


def _write_json(path: Path, value: Any) -> bool:
    """Write ``value`` unless the file already holds it; True when it changed."""
    text = _dump(value)
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    _write_whole(path, text)
    return True


def _prune(out: Path, keep_months: int, today: date) -> int:
    """Remove the months more than ``keep_months`` before today's: rows,
    index values and manifest entries. Returns how many went.

    A product's newest row stays whatever its month: a withdrawn product's
    households are still billed on its last card, and a product still sold
    has a newer row anyway."""
    cutoff = _months_before(today, keep_months)
    removed = 0
    rows = sorted(out.glob(ROWS_GLOB))
    # Sorted, so each directory's last row is its newest month.
    newest = {path.parent: path for path in rows}
    for path in rows:
        if path.stem < cutoff and newest[path.parent] != path:
            path.unlink()
            removed += 1
    for path in out.glob(f"{_INDICES}/*.json"):
        held = _read_json(path)
        # A file that cannot be read is left for a person to look at.
        if not isinstance(held, dict):
            continue
        merged = _merge_index(held, {}, cutoff)
        if merged == held:
            continue
        removed += 1
        if merged:
            _write_json(path, merged)
        else:
            path.unlink()
    kept = _read_json(out / _MANIFEST)
    named = _named_pdfs(out)
    if isinstance(kept, dict) and named is not None:
        # A release path is gas-<YYYY-MM>/<digest>.pdf, and the workflow
        # deletes the release itself on the same cutoff, unless this file
        # still lists it. An unchanged card is uploaded once, under the month
        # it was first captured in, and every later row names that copy, so
        # an entry stays while a kept row or a refused card names it.
        current = {
            digest: rel
            for digest, rel in kept.items()
            if str(rel).split("/")[0].removeprefix(f"{_RELEASE_PREFIX}-") >= cutoff
            or digest in named
        }
        if len(current) != len(kept):
            removed += len(kept) - len(current)
            _write_json(out / _MANIFEST, current)
    # Deepest first, so a contract directory emptied above goes too.
    for top in (ROWS, _TEXTS):
        for folder in sorted(
            (p for p in (out / top).rglob("*") if p.is_dir()), key=lambda p: -len(p.parts)
        ):
            if not any(folder.iterdir()):
                folder.rmdir()
    return removed


def _named_pdfs(out: Path) -> set[str] | None:
    """Every PDF a stored row or a refused card names, or None when a row
    cannot be read: such a row could be naming anything, so nothing may go."""
    named: set[str] = set()
    for path in out.glob(ROWS_GLOB):
        row = _read_row(path)
        if row is None:
            return None
        named.update(_pdfs_of(s for s in row.get("_sources", []) if isinstance(s, dict)))
    for value in _read_unparsed(out).values():
        named.update(s["pdf"] for s in _as_sources(value))
    return named


def _drop_unnamed_texts(out: Path) -> int:
    """Remove every stored text no row names; count them.

    Everything that reads a text reaches it through a row's sources, so one no
    row names is dead weight: a page that carries a nonce is stored under a new
    digest every day while the unchanged row keeps naming the first one, a
    rewritten row leaves its old texts, and a pruned row all of its own. A row
    that cannot be read could be naming anything, so then nothing goes.
    """
    named: set[str] = set()
    for path in out.glob(ROWS_GLOB):
        row = _read_row(path)
        if row is None:
            return 0
        for source in row.get("_sources", []):
            if isinstance(source, dict) and isinstance(source.get("text"), str):
                named.add(source["text"])
    removed = 0
    for text in out.glob(f"{_TEXTS}/????-??/*.txt"):
        if text.relative_to(out).as_posix() not in named:
            text.unlink()
            removed += 1
    for folder in out.glob(f"{_TEXTS}/????-??"):
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
    return removed


# ---- the cards no reader could read -----------------------------------------


def _unparsed_key(supplier: str, contract: str, region: str, month: str) -> str:
    return f"{supplier}/{contract}/{region}/{month}"


def _unparsed_sources(cards: _Cards) -> list[dict[str, str]]:
    """The cards this target downloaded, shaped like a row's ``_sources``."""
    seen: dict[str, str] = dict(cards.seen)
    return [{"url": url, "pdf": digest} for url, digest in sorted(seen.items())]


def _read_unparsed(out: Path) -> dict[str, list[Any]]:
    """What earlier runs recorded as downloaded but unreadable."""
    loaded = _read_json(out / _UNPARSED)
    return loaded if isinstance(loaded, dict) else {}


def _as_sources(value: Any) -> list[dict[str, str]]:
    """One entry's cards, each an object naming its url and digest."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict) and isinstance(item.get("pdf"), str)]


def _name_refused(
    out: Path,
    cards: _Cards,
    refused: dict[str, list[dict[str, str]]],
    unreadable: dict[str, list[dict[str, str]]],
) -> None:
    """Name the cards a past month's fetch refused, under the month asked.

    A reader answers None for a month whose card it downloaded and would not
    read, so the month cache does not ask again every hour, and no error
    reaches the walk: Belvus's cards of January to April 2026 went that way.
    Only the bytes no row names are taken, since a fetch may read another
    month's card on its way to None, which that month's row names. A card
    not uploaded yet goes under the month asked, the first that asked for it.
    """
    if not refused:
        return
    named = {
        digest
        for by_month in _held_rows(out).values()
        for months in by_month.values()
        for held in months.values()
        for digest in held.pdfs
    }
    for key, sources in sorted(refused.items()):
        left = [source for source in sources if source["pdf"] not in named]
        if not left or key in unreadable:
            continue
        unreadable[key] = left
        named.update(source["pdf"] for source in left)
        cards.file(key.rsplit("/", 1)[1], [source["pdf"] for source in left])


def _write_unparsed(
    out: Path, seen: dict[str, list[dict[str, str]]], keep_months: int, today: date
) -> None:
    """Merge this run's unreadable cards into the store and drop what no
    longer belongs there.

    Merged rather than replaced, so a run over one supplier does not forget
    the others. An entry whose month now has a row is dropped, so a card
    that starts parsing leaves by itself, and so is one whose cards a live
    row of the same contract and region reads, a card filed under the month
    it names rather than the one it was captured in. The retention is the
    rows'.
    """
    known = {key: _as_sources(value) for key, value in _read_unparsed(out).items()}
    known.update(seen)
    held = _held_rows(out)
    cutoff = _months_before(today, keep_months)
    entries: dict[str, list[dict[str, str]]] = {}
    for key, sources in known.items():
        parts = key.split("/")
        if len(parts) != 4 or not sources:
            continue
        supplier, contract, region, month = parts
        if month < cutoff:
            continue
        rows = held.get(supplier, {}).get((contract, region), {})
        if month in rows:
            continue
        read = {d for row in rows.values() if row.via == "live" for d in row.pdfs}
        if all(source["pdf"] in read for source in sources):
            continue
        entries[key] = sorted(sources, key=lambda source: source.get("url", ""))
    path = out / _UNPARSED
    if not entries:
        path.unlink(missing_ok=True)
        return
    _write_json(path, dict(sorted(entries.items())))


# ---- the coverage sheets ----------------------------------------------------


@dataclass
class _Held:
    """One stored month, as a coverage cell needs it."""

    via: str
    # The row's own card first.
    pdfs: list[str]
    page: str | None
    # None for a card the archive holds but could not parse: there is no row.
    path: str | None
    # The month a copy's card names (copied_row), for a copy.
    copy_of: str | None = None


def _held_rows(out: Path) -> dict[str, dict[tuple[str, str], dict[str, _Held]]]:
    """Every row on disk by supplier, then (contract, region), then month."""
    held: dict[str, dict[tuple[str, str], dict[str, _Held]]] = {}
    for path in sorted(out.glob(ROWS_GLOB)):
        row = _read_row(path)
        if row is None:
            continue
        supplier, contract, region = path.parts[-4:-1]
        sources = [s for s in row.get("_sources", []) if isinstance(s, dict)]
        pages = [s["text"] for s in sources if s.get("variant") == "text"]
        # An earlier card the parse read on its way can sort before the one
        # the row is for.
        own = row.get("source_url")
        held.setdefault(supplier, {}).setdefault((contract, region), {})[path.stem] = _Held(
            via=str(row.get("_via", "live")),
            pdfs=_pdfs_of(sorted(sources, key=lambda s: s.get("url") != own)),
            page=pages[0] if pages else None,
            path=path.relative_to(out).as_posix(),
            copy_of=_named_month(row) if copied_row(row, path.stem) else None,
        )
    return held


def _link(label: str, base: str | None, rel: str) -> str:
    """A link into the archive, or the bare label with nowhere to link to."""
    return f"[{label}]({base}/{rel})" if base else label


def _cell(
    held: _Held | None,
    kept: dict[str, str],
    pdf_base_url: str | None,
    archive_base_url: str | None,
) -> str:
    """What a month links to: its own card when one was read (once that one
    is uploaded), the page it was parsed from otherwise, and the JSON the
    parse produced; a mirrored month and a copy of an earlier month's card
    say so."""
    if held is None:
        return ""
    parts: list[str] = []
    if held.pdfs:
        card = kept.get(held.pdfs[0])
        parts.append(_link("pdf", pdf_base_url, card) if card else "pdf")
    elif held.page is not None:
        parts.append(_link("page", archive_base_url, held.page))
    if held.path is None:
        parts.append("(not parsed)")
        return " ".join(parts)
    parts.append(_link("json", archive_base_url, held.path))
    if held.via == "archive":
        parts.append("(mirror)")
    if held.copy_of is not None:
        parts.append(f"(copy of {held.copy_of})")
    return " ".join(parts)


def _write_coverage(
    out: Path, pdf_base_url: str | None = None, archive_base_url: str | None = None
) -> None:
    """Rewrite the coverage sheets from the rows on disk: one per supplier
    under ``coverage/`` and an index naming them.

    Deterministic, so a day that changed nothing rewrites them to the same
    bytes. A sheet whose supplier has no rows any more is removed.
    """
    held = _held_rows(out)
    for key, value in _read_unparsed(out).items():
        supplier, contract, region, month = key.split("/")
        by_month = held.setdefault(supplier, {}).setdefault((contract, region), {})
        pdfs = [s["pdf"] for s in _as_sources(value) if s.get("pdf")]
        by_month.setdefault(month, _Held(via="live", pdfs=pdfs, page=None, path=None))
    manifest = _read_json(out / _MANIFEST)
    kept: dict[str, str] = manifest if isinstance(manifest, dict) else {}
    folder = out / _COVERAGE_DIR
    folder.mkdir(parents=True, exist_ok=True)
    index = [
        "# Coverage",
        "",
        "One sheet per supplier, each a table with a row per contract and region and a",
        "column per month the archive holds.",
        *_LEGEND,
        "",
    ]
    for supplier, rows in sorted(held.items()):
        months = sorted({m for have in rows.values() for m in have})
        lines = [
            f"# {supplier}",
            "",
            "One row per contract and region, one column per month the archive holds.",
            *_LEGEND,
            "",
            "| contract | region | " + " | ".join(months) + " |",
            "| --- | --- | " + " | ".join("---" for _ in months) + " |",
        ]
        for (contract, region), have in sorted(rows.items()):
            cells = [_cell(have.get(m), kept, pdf_base_url, archive_base_url) for m in months]
            lines.append(f"| {contract} | {region} | " + " | ".join(cells) + " |")
        lines.append("")
        (folder / f"{supplier}.md").write_text("\n".join(lines), encoding="utf-8")
        count = f"{len(rows)} row" + ("" if len(rows) == 1 else "s")
        index.append(
            f"- [{supplier}]({_COVERAGE_DIR}/{supplier}.md): {count}, {months[0]} to {months[-1]}"
        )
    for stale in folder.glob("*.md"):
        if stale.stem not in held:
            stale.unlink()
    index.append("")
    (out / _COVERAGE).write_text("\n".join(index), encoding="utf-8")


# ---- replaying the stored rows through the current parser -------------------


# How many suppliers have to state one rate for a month, none stating another,
# before it is the month's rate (vat_rates.py reads the result).
_VAT_AGREEING = 3


def _vat_consensus(stated: dict[str, set[float]]) -> dict[str, Any]:
    """One month's entry from ``{supplier: rates its cards state}``.

    ``rate`` only when at least ``_VAT_AGREEING`` suppliers state one rate and
    none states another, one of which may be the same supplier stating two.
    A disagreement is written out as ``disputed``, a single rate stated by too
    few as ``too_few``: an installation reads neither and keeps the last month
    that agreed.
    """
    by_rate: dict[float, list[str]] = {}
    for supplier, rates in stated.items():
        for rate in rates:
            by_rate.setdefault(rate, []).append(supplier)
    listed = {f"{rate:g}": sorted(names) for rate, names in sorted(by_rate.items())}
    if len(by_rate) > 1:
        return {"disputed": listed}
    ((rate, names),) = by_rate.items()
    if len(names) < _VAT_AGREEING:
        return {"too_few": listed}
    return {"rate": rate, "suppliers": sorted(names)}


def _write_vat(out: Path) -> None:
    """``vat.json``: the residential VAT rate the cards of each month agree on.

    Built from the rows on disk, each carrying the rate its card states
    (``taxes.card_vat_rate``), per card month. A row whose card states none
    adds nothing, and every gas card is residential. A copy of an earlier
    month's card (``copied_row``) adds nothing either: its rate is that
    month's, counted there. Deterministic, so a day that changed nothing
    rewrites the same bytes.
    """
    stated: dict[str, dict[str, set[float]]] = {}
    for path in sorted(out.glob(ROWS_GLOB)):
        row = _read_row(path)
        if copied_row(row, path.stem):
            continue
        rate = (row or {}).get("taxes", {}).get("card_vat_rate")
        if not isinstance(rate, (int, float)) or isinstance(rate, bool):
            continue
        supplier = path.parts[-4]
        stated.setdefault(path.stem, {}).setdefault(supplier, set()).add(round(float(rate), 4))
    table = {"residential": {month: _vat_consensus(by) for month, by in sorted(stated.items())}}
    (out / _VAT).write_text(json.dumps(table, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def _law_month(month: date) -> tuple[dict[str, Any], dict[str, Any]]:
    """What the integration bills ``month`` on from the law, as it reads the
    law now (providers/_resolve.py): the excise of both slices, the
    protected customer's rate and the energy contribution, each one left out
    while it is not known. In two parts: the figures that came from the
    source the integration asks first for them, and the figures only a later
    source in their order gave in this run.

    The excise is asked of FPS Finance's tariff, then of the quarters
    const.py types from the same notices, which count as the tariff here,
    and only then of Justel, whose article 419 prints the voted yearly step
    and no quarterly notice. The protected customer's rate is asked of
    Justel first, which the notices do not move, and the contribution of
    the tariff first.
    """
    first: dict[str, Any] = {}
    later: dict[str, Any] = {}
    excise = law_excise(month)
    if excise is not None:
        listed = (
            tarbel.excise_for(month) is not None
            or (month.year, month.month) < GAS_EXCISE_KNOWN_UNTIL
        )
        (first if listed else later)["excise"] = [excise[0], excise[1]]
    for name, rate, asked_first in (
        ("protected", law_protected_excise(month), excise_law.protected_excise_for(month)),
        ("contribution", law_contribution(month), tarbel.contribution_for(month)),
    ):
        if rate is not None:
            (later if asked_first is None else first)[name] = rate
    return first, later


def _write_law(out: Path, today: date) -> int:
    """``law.json``: what the integration bills each month on from the law,
    from the first month it does up to this one. Returns the months held.

    Neither source keeps every month it once gave: FPS Finance's tariff
    lists the quarters it still publishes and Justel the wording in force.
    So a figure the integration no longer bills from them keeps what was
    written, which is what an installation reads for it (law_archive.py).

    A run holds nothing of the days before it, and does not always read
    both sources. So only a figure from the source asked first for it is
    written over one already there; a figure a later source gave fills a
    month that holds none and replaces nothing (:func:`_law_month`).
    Otherwise a run that read Justel and not the tariff, or any run after
    FPS Finance dropped the quarter, would put the law's yearly step over
    the quarterly notice the tariff had given. What this gives up: a month
    written from a later source keeps that figure, even where that source
    is amended, until the first one gives the month.
    Deterministic, so a day that changed nothing rewrites the same bytes.
    """
    path = out / _LAW
    held = _read_json(path)
    section = held.get("residential") if isinstance(held, dict) else None
    months: dict[str, Any] = dict(section) if isinstance(section, dict) else {}
    year, month = GAS_EXCISE_KNOWN_FROM
    while (year, month) <= (today.year, today.month):
        first, later = _law_month(date(year, month, 1))
        if first or later:
            label = _month_id(year, month)
            kept = months.get(label)
            months[label] = {**later, **(kept if isinstance(kept, dict) else {}), **first}
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    _write_json(path, {"residential": dict(sorted(months.items()))})
    return len(months)


async def _network_months(
    session: aiohttp.ClientSession,
    today: date,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> dict[str, dict[str, dict[str, float]]]:
    """What the network sheet of every DSO gives a custom entry for every
    month of last year and of this one up to this month, by month and DSO
    key: each tier's terms and the metering, excluding VAT, off the sheet of
    the month's own year, read with the integration's readers and fetched as
    the live check fetches, a network failure tried again after a pause. A
    sheet that cannot be read gives none of its months."""
    out: dict[str, dict[str, dict[str, float]]] = {}

    async def read(what: str, fetch: Callable[[], Awaitable[Any]]) -> Any:
        try:
            return await fetch_with_retry(fetch, sleep=sleep)
        except Exception as err:  # one sheet must not stop the others
            print(f"{what} could not be read: {type(err).__name__}: {err}")
            return None

    def put(day: date, dso: str, network: SheetNetwork | None) -> None:
        # To the seventh decimal the regulators publish at, so a sum the
        # reader made reads as the tariff.
        if network is not None:
            out.setdefault(_month_id(day.year, day.month), {})[dso] = {
                name: round(value, 7) for name, value in asdict(network).items()
            }

    documents = await read("the CWaPE's listing", functools.partial(cwape.read_listing, session))
    for year in (today.year - 1, today.year):
        last = today.month if year == today.year else 12
        days = [date(year, month, 1) for month in range(1, last + 1)]
        for dso, area in sorted(fluvius._AREA_SLUGS.items()):
            terms = await read(
                f"Fluvius's {year} gas sheet for {area}",
                functools.partial(fluvius.read_area_network, session, year, area),
            )
            for day in days:
                put(day, dso, terms)
        sheet = await read(
            f"Brugel's {year} gas sheet", functools.partial(brugel.read_network, session, year)
        )
        for dso in sorted(BRUSSELS_DSO_KEYS):
            for day in days:
                put(day, dso, sheet)
        if documents is None:
            continue
        for dso in sorted(cwape._OPERATORS):
            grids = await read(
                f"the CWaPE's {year} gas grid for {dso}",
                functools.partial(cwape.read_grids, session, documents, year, dso),
            )
            for day in days:
                grid = cwape.valid_on(grids or (), day)
                put(day, dso, None if grid is None else grid.network)
    return out


def _write_network(
    out: Path,
    read: Mapping[str, Mapping[str, Mapping[str, float]]],
    today: date,
    keep_months: int = _KEEP_MONTHS,
) -> int:
    """``network.json``: what the network sheet of every DSO gives a custom
    entry, by month and DSO key (:func:`_network_months`). Returns the months
    held.

    A DSO's month read today is written again, one not read keeps what was
    written, which is what an installation reads for a month its own reading
    of the sheets does not give (network_archive.py), and a month more than
    ``keep_months`` before this one goes, as the rows do. Deterministic, so a
    day that changed nothing rewrites the same bytes.
    """
    path = out / _NETWORK
    held = _read_json(path)
    section = held.get("months") if isinstance(held, dict) else None
    months: dict[str, dict[str, Any]] = {
        str(label): dict(dsos)
        for label, dsos in (section.items() if isinstance(section, dict) else ())
        if isinstance(dsos, dict)
    }
    for label, dsos in read.items():
        months[label] = {**months.get(label, {}), **dsos}
    cutoff = _months_before(today, keep_months)
    table = {"months": {label: months[label] for label in sorted(months) if label >= cutoff}}
    _write_json(path, table)
    return len(table["months"])


def _parser_digest() -> str:
    """One digest over every source a parse depends on, and what reads the
    cards: the PDF readers and the OCR engine, so a new release of either
    replays the months the walk no longer downloads."""
    digest = hashlib.sha256(f"{readers_line()} {engine_version()}".encode())
    for pattern in _PARSER_SOURCES:
        for path in sorted(_PKG.glob(pattern)):
            digest.update(path.relative_to(_PKG).as_posix().encode("utf-8"))
            digest.update(path.read_bytes())
    return digest.hexdigest()


def rerender_due(out: Path) -> bool:
    """Whether the next run replays the archive and renders kept cards afresh
    in it, their texts made by other text readers or render code than the
    installed ones; the workflow sizes that run's budget on the same answer.
    Only until the replay has run under these readers: a row it could not
    replay keeps its old texts, and must not hold every later run on the
    long budget. A card read off its pixels does not count: a new OCR engine
    reads only those again, a dozen, which the ordinary budget covers. An
    archive never stamped is not replayed, only stamped."""
    stamp = read_stamp(out)
    if stamp is None or stamp == _parser_digest():
        return False
    readers = readers_line()
    for path in out.glob(ROWS_GLOB):
        try:
            sources = json.loads(path.read_text(encoding="utf-8")).get("_sources", [])
        except ValueError:
            continue
        for source in sources:
            if (
                isinstance(source, dict)
                and "pdf" in source
                and "ocr" not in source
                and source.get("readers") != readers
            ):
                return True
    return False


def _upload(url: str) -> tuple[str, int]:
    """A card's address without Drupal's re-upload suffix, and which upload
    it names: -1 for the plain name, n for ``<name>_<n>.pdf``."""
    stem = url.removesuffix(".pdf")
    plain, sep, upload = stem.rpartition("_")
    if sep and upload.isdigit():
        return plain, int(upload)
    return stem, -1


def _file_name(url: str) -> str:
    return url.rsplit("/", 1)[-1]


# A card's file as EnergyVision and Brusol name it: its month as MMYY, then
# the product and the language.
_DATED_NAME_RE = re.compile(r"EV-(\d\d)(\d\d)-(.+)")


def _dated_name(url: str) -> tuple[str, str]:
    """What EnergyVision names a card after its month, and that month as
    YYMM: both empty for any other name."""
    found = _DATED_NAME_RE.fullmatch(_file_name(url))
    return (found[3], found[2] + found[1]) if found else ("", "")


class _Answer:
    """An answer the replay gives itself: a status, no header and no body."""

    history = ()

    def __init__(self, status: int) -> None:
        self.status = status
        self.headers: dict[str, str] = {}

    async def __aenter__(self) -> _Answer:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _Offline:
    """The session a replayed parse runs on: it contacts nobody.

    Every text the row read is in the memo before the parse starts, so the
    readers never reach this for those. A HEAD answers for each card the row
    read and for the uploads Drupal keeps from before it, and 404 for any
    other name, so a parse that asks for names before it reads one, as
    EnergyVision's does, comes to the card the row read. A GET for a card
    the row read, asked under another folder, answers 404 as the site did
    when the row was read: Brusol files each card under the month it
    uploaded it, and the parse asks the delivery month's folder first. So
    does a GET for a number between two the row read of one name: the walk
    that wrote the row moved past it, which only a name nothing is filed
    under lets it do, as Bolt's Plenty cards have no version 12. And so does
    a GET for a later month's card under the name of one the row read: the
    newest month is asked for first, so the walk came to the card it read on
    a 404 for that one, as Brusol's of December 2026 on 1 January 2027.
    Anything else the parse asks for is refused as a network error, which
    the readers wrap the way they wrap a real one, and the row is left as it
    was and reported. A parse that gives up on these answers before it has
    read the row's card leaves the row as it was too (``_why_kept``).
    """

    def __init__(self, cards: Iterable[str] = ()) -> None:
        self._cards = frozenset(cards)
        self._uploads = {_upload(url) for url in self._cards}
        self._names = {_file_name(url) for url in self._cards}
        self._dated = {_dated_name(url) for url in self._cards}

    def get(self, url: str, **_kw: Any) -> Any:
        if url not in self._cards and _file_name(url) in self._names:
            return _Answer(404)
        plain, upload = _upload(url)
        read = [number for name, number in self._uploads if name == plain]
        if url not in self._cards and read and min(read) < upload < max(read):
            return _Answer(404)
        name, month = _dated_name(url)
        if any(name == other and held < month for other, held in self._dated):
            return _Answer(404)
        raise aiohttp.ClientConnectionError(f"a replay is offline: {url}")

    def post(self, url: str, **_kw: Any) -> Any:
        raise aiohttp.ClientConnectionError(f"a replay is offline: {url}")

    def head(self, url: str, **_kw: Any) -> _Answer:
        plain, upload = _upload(url)
        held = any(name == plain and upload <= read for name, read in self._uploads)
        return _Answer(200 if held else 404)


async def _kept_pdf(
    digest: str,
    cards: _Cards,
    session: aiohttp.ClientSession,
    pdf_base_url: str | None,
) -> bytes:
    """The bytes of a card the archive keeps: from this run when it wrote
    them, else from the release that holds them."""
    if digest in cards.pending:
        return cards.pending[digest]
    if cards.pdf_dir is not None:
        local = next(cards.pdf_dir.glob(f"*/{digest}.pdf"), None)
        if local is not None:
            return local.read_bytes()
    rel = cards.kept.get(digest)
    if rel is None or pdf_base_url is None:
        raise ExtractorError(f"no kept copy of card {digest}")
    payload = await fetch_with_retry(
        functools.partial(fetch_pdf_bytes, session, f"{pdf_base_url}/{rel}", timeout=60)
    )
    if hashlib.sha256(payload).hexdigest() != digest:
        raise ExtractorError(f"the kept copy of card {digest} does not match its digest")
    return payload


def _card_read(row: dict[str, Any], memo: _RecordingMemo, cards: _Cards) -> bool:
    """Whether a replayed parse read the row's own card, the document its
    snapshot names as its source.

    Offline, a card's text reaches a parser two ways only: served from the
    memo, which notes the key, or handed to the render hook, which notes the
    call. A row whose sources do not include the card it names gives
    nothing to go by, so anything the parse read counts as its card.
    """
    read = {key.rpartition("\0")[2] for key in memo.touched}
    read.update(url for _variant, url, _digest, _text in cards.calls)
    named = {s["url"] for s in row["_sources"] if isinstance(s, dict)}
    own = row.get("source_url")
    return own in read if own in named else bool(read)


def _why_kept(
    row: dict[str, Any], memo: _RecordingMemo, cards: _Cards, withdrawn: bool
) -> str | None:
    """Why a row whose replay gave no card of its month stays as it was, or
    None when it goes.

    A withdrawn contract's row always stays: nothing can fetch its card
    again, and it still prices the months a contract signed on it runs.

    Otherwise the parser cannot refuse a card it has not read. Where it had
    read the row's own card, it refuses that card, or reads it as another
    month's, and the row goes: an installation would go on billing the old
    reading. Where it had not, the way to the card failed and the card was
    never judged: a resolver taught a supplier's new file names asks the
    stored listing for names it never held, which removed Elegant's three
    rows of October 2026 on 3 November.
    """
    if withdrawn:
        return "the contract is withdrawn"
    if not _card_read(row, memo, cards):
        return "the row's card was not read"
    return None


def _own_card(
    extractor: SupplierExtractor,
    region: str,
    row: dict[str, Any],
    memo: _RecordingMemo,
    cards: _Cards,
) -> SupplierSnapshot | None:
    """The card ``row`` names as its source, as the supplier's parser reads
    its stored text, or None where the supplier's module has no
    ``parse_snapshot``, the row was read from any other card text too, or the
    parse alone misses the fee the row's card waives: Frank's ``fetch`` adds
    that one, off another card.

    For a row captured live of a product withdrawn since: the supplier's
    ``fetch`` refuses the product, and its archive asks a listing the row
    never read, as OCTA+'s does for the Eco Boost cards of October to
    December 2026. What a ``fetch`` does after the parse is not done here,
    nor what an archive does, so a row mirrored from one is not read so.
    """
    parse = getattr(inspect.getmodule(inspect.unwrap(extractor.fetch)), "parse_snapshot", None)
    url = row.get("source_url")
    texts = [s for s in row["_sources"] if "pdf" in s]
    if parse is None or [s["url"] for s in texts] != [url]:
        return None
    cards.calls.clear()
    snapshot: SupplierSnapshot = parse(
        row["contract"], region, memo[_memo_key(texts[0])], source_url=url
    )
    if row.get("fee_waived_months") and not snapshot.fee_waived_months:
        return None
    return snapshot


def _settle_refusal(
    path: Path, label: str, why: str, kept: str | None, ocr: bool, summary: _Summary
) -> None:
    """Remove a row whose replay gave no card of its month, or report it
    with the reason it is ``kept`` for (:func:`_why_kept`). A removed row
    whose card the OCR engine read is one of its failures too."""
    if kept is None:
        path.unlink()
        summary.refused.append(f"{label}: {why}")
        if ocr:
            summary.ocr_failed.append(f"{label}: {why}")
    else:
        summary.unreplayable.append(f"{label}: {kept}: {why}")


def _forget_named_fees() -> None:
    """Forget the subscriptions Frank's waived-fee cards were read for
    (providers/frank.py ``_NAMED_FEES``). The cache saves an installation a
    render of the card a waiver names; here a row read after that card in
    the same run would name neither its query nor the card, and every run
    that replayed the rows rewrote Frank's JN cards of November 2026 with
    two sources of their four."""
    frank._NAMED_FEES.clear()


def _row_label(path: Path) -> str:
    """How the walk names a stored row: supplier/contract/region/month."""
    return "/".join((*path.parts[-4:-1], path.stem))


async def _replay_row(
    path: Path,
    registry: dict[str, SupplierExtractor],
    cards: _Cards,
    kept_pdf: Callable[[str], Awaitable[bytes]],
    summary: _Summary,
    *,
    as_stored: bool = False,
) -> None:
    """Parse one stored row again from the texts it names, offline, and
    rewrite it when the parse came out differently. A card whose text other
    readers, render code or OCR engine made is read again from its kept
    bytes. The caller pins the clock to the row's capture day.

    A row whose parse gives no card of its month is removed or kept as
    :func:`_why_kept` says; a withdrawn contract's is always kept. Where its
    texts were made afresh by other readers, the parser is first asked of
    the stored ones, ``as_stored``: a release of a reader that lays a card
    out in another way says nothing of the reading held, and the 27 November
    2026 release of pypdf alone would have taken 479 of Mega's 653 rows.
    """
    out = cards.archive
    supplier, contract, region = path.parts[-4:-1]
    label = _row_label(path)
    row = _read_row(path)
    extractor = registry.get(supplier)
    if row is None or extractor is None:
        summary.unreplayable.append(f"{label}: no readable row or no extractor registered")
        return
    sold = [c for c in extractor.contracts if c.id == contract and region in c.regions]
    if not sold:
        # A contract the supplier no longer sells in the region: the parser
        # refuses the region outright, and its rows still price the months
        # an earlier contract on it supplied, so they stay as they are.
        summary.unreplayable.append(f"{label}: the contract is no longer sold there")
        return
    # A withdrawn contract's row is parsed again like any other, so that a
    # parser fix reaches it, and is kept whatever the parse makes of it.
    withdrawn = sold[0].withdrawn_in(region) is not None
    try:
        seen_on = date.fromisoformat(row["_seen_on"])
        sources = [s for s in row["_sources"] if isinstance(s, dict)]
        via = str(row["_via"])
    except (KeyError, TypeError, ValueError):
        summary.unreplayable.append(f"{label}: no capture day or sources")
        return
    memo = _RecordingMemo()
    readers = readers_line()
    engine = engine_version()
    rendered: set[tuple[str, str]] = set()
    # The stored texts of an ``as_stored`` parse, by variant and card.
    given: dict[tuple[str, str], str] = {}
    for source in sources:
        text_path = out / source["text"]
        if not text_path.exists():
            summary.unreplayable.append(f"{label}: {source['text']} is missing")
            return
        renderer = _RENDERERS.get(source["variant"])
        if "pdf" not in source:
            stale = False
        elif "ocr" in source:
            stale = source["ocr"] != engine
        else:
            stale = source.get("readers") != readers
        try:
            if stale and renderer is not None and ("ocr" in source or not as_stored):
                payload = await kept_pdf(source["pdf"])
                text = await cards.render(source["variant"], source["url"], payload, renderer)
                rendered.add((source["variant"], source["pdf"]))
            else:
                text = await _unfold_embedded_cards(read_text(text_path), kept_pdf)
                if as_stored and "pdf" in source:
                    given[(source["variant"], source["pdf"])] = text
        except Exception as err:  # a card not read back is a row not replayed
            summary.download_failed |= is_transient(err)
            summary.unreplayable.append(f"{label}: {type(err).__name__}: {err}")
            return
        # Seeded, not touched: only what the parse reads counts as read.
        dict.__setitem__(memo, _memo_key(source), text)
    cards.digests.update({s["url"]: s["pdf"] for s in sources if "pdf" in s})
    # A text the replay did not read again from its card goes on naming what
    # read it: an installation learns from the engine that the card was read
    # off an image.
    for source in sources:
        if "pdf" not in source:
            continue
        key = (source["variant"], source["pdf"])
        if key in rendered:
            continue
        if "ocr" in source:
            cards.ocr[key] = source["ocr"]
        else:
            cards.readers[key] = source.get("readers", "")
    cards.calls.clear()
    _forget_named_fees()

    async def settle(why: str) -> None:
        kept = _why_kept(row, memo, cards, withdrawn)
        reread = {(s["variant"], s["pdf"]) for s in sources if "pdf" in s and "ocr" not in s}
        if kept is None and rendered & reread:
            summary.unreplayable.append(f"{label}: not read by the readers installed: {why}")
            await _replay_row(path, registry, cards, kept_pdf, summary, as_stored=True)
            return
        _settle_refusal(path, label, why, kept, _read_by_ocr(cards, memo), summary)

    async def render(
        variant: str, url: str, payload: bytes, renderer: Callable[[bytes], str]
    ) -> str:
        # A provider handed its card inside an answer (OCTA+'s archive) asks
        # the hook for the text, not the memo.
        digest = hashlib.sha256(payload).hexdigest()
        text = given.get((variant, digest))
        if text is None:
            return await cards.render(variant, url, payload, renderer)
        cards.digests[url] = digest
        cards.calls.append((variant, url, digest, text))
        return text

    read_cards = [s["url"] for s in sources if "pdf" in s]
    offline: Any = _Offline(read_cards)
    # EnergyVision's document index holds the row's own cards, not the one
    # held from the live walk: the row is priced on what it was read from.
    with (
        memoise_text_fetches(memo),
        render_through(render),
        energyvision_index.files_given(read_cards),
    ):
        try:
            # A withdrawn contract's fetch refuses it outright, or reads a
            # page that may be gone: only the supplier's archive reads its
            # cards. So a row captured while it was sold is asked of the
            # archive as well, and where that cannot be asked offline, the
            # row's own card is read.
            if via == "archive" or withdrawn:
                own = functools.partial(_own_card, extractor, region, row, memo, cards)
                if extractor.fetch_for_month is None:
                    snapshot = own() if via == "live" else None
                    if snapshot is None:
                        summary.unreplayable.append(f"{label}: the supplier keeps no archive now")
                        return
                else:
                    first = date(int(path.stem[:4]), int(path.stem[5:]), 1)
                    try:
                        snapshot = await extractor.fetch_for_month(offline, contract, region, first)
                    except ExtractorError as err:
                        snapshot = own() if via == "live" and is_transient(err) else None
                        if snapshot is None:
                            raise
            else:
                # The supplier's own fetch, not the registry's: the search
                # for a card that moved (providers/_moved.py) is for the
                # pages as they are today. On a row's texts it would read
                # the row's card on its own, turn it down for the month of
                # the capture day, and leave the row looking refused.
                snapshot = await inspect.unwrap(extractor.fetch)(offline, contract, region)
        except ExtractorError as err:
            if is_transient(err):
                # Something the row never read, asked of the offline
                # session: the row stays as it was.
                summary.unreplayable.append(f"{label}: {type(err).__name__}: {err}")
            else:
                await settle(str(err))
            return
        except Exception as err:  # reported, and the row stays as it was
            summary.unreplayable.append(f"{label}: {type(err).__name__}: {err}")
            return
    if snapshot is None or path.stem not in (
        _card_month(snapshot, seen_on),
        _seen_in_force(snapshot, seen_on),
    ):
        await settle("the parse no longer gives this month's card")
        return
    if withdrawn and via == "live":
        # Read without the page it was captured with, which the supplier's
        # ``fetch`` asks for again once the product is back on sale.
        memo.touched.update(_memo_key(s) for s in sources)
    fresh = _row(
        snapshot, _sources_of(memo, cards, _month_id(seen_on.year, seen_on.month)), seen_on, via
    )
    try:
        changed = _write_row(path, fresh)
    except UnicodeEncodeError as err:  # reported, and the row stays as it was
        summary.unreplayable.append(f"{label}: {type(err).__name__}: {err}")
        return
    summary.replayed += 1
    cards.file(path.stem, _pdfs_of(fresh["_sources"]))
    if changed:
        summary.reparsed += 1


async def _replay_all(
    registry: dict[str, SupplierExtractor],
    cards: _Cards,
    kept_pdf: Callable[[str], Awaitable[bytes]],
    summary: _Summary,
) -> None:
    """Every stored row, grouped by capture day so the clock is pinned once
    per day rather than once per row."""
    by_day: dict[str, list[Path]] = {}
    for path in sorted(cards.archive.glob(ROWS_GLOB)):
        row = _read_row(path) or {}
        by_day.setdefault(str(row.get("_seen_on", "")), []).append(path)
    for day, paths in sorted(by_day.items()):
        try:
            date.fromisoformat(day)
        except ValueError:
            summary.unreplayable.extend(f"{_row_label(path)}: no capture day" for path in paths)
            continue
        # Ticking, so the loop's own timers and the render threads keep
        # working; the date stays the capture day for the seconds this takes.
        with freeze_time(f"{day}T12:00:00+02:00", tick=True):
            for path in paths:
                await _replay_row(path, registry, cards, kept_pdf, summary)


# ---- the walk -----------------------------------------------------------------


async def archive(
    out: Path,
    *,
    only: frozenset[str] = frozenset(),
    keep_months: int = _KEEP_MONTHS,
    backfill_months: int = 0,
    pdf_dir: Path | None = None,
    pdf_base_url: str | None = None,
    archive_base_url: str | None = None,
    reparse: bool = False,
    extractors: Iterable[SupplierExtractor] | None = None,
    now: datetime | None = None,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> _Summary:
    """Fetch every card, store what changed, keep the index publications,
    replay the rows if the parser changed, prune the old, report."""
    now = now or datetime.now(UTC)
    today = now.astimezone(BRUSSELS).date()
    seen_month = _month_id(today.year, today.month)
    cutoff = _months_before(today, keep_months)
    out.mkdir(parents=True, exist_ok=True)
    summary = _Summary()
    registry = tuple(all_extractors() if extractors is None else extractors)
    wanted = targets(registry, today, only)
    # A withdrawn contract's past months are mirrored too: its households
    # are billed on them for as long as their contract runs.
    mirrored = targets(registry, today, only, withdrawn=True)
    parser = _parser_digest()
    stamp = read_stamp(out)
    cards = _Cards(out, pdf_dir)
    memo = _RecordingMemo()
    patience = Patience()
    # A card that downloaded but did not parse, by the row it would have
    # become, and the cards a past month's fetch answered None for, by the
    # month asked (_name_refused).
    unreadable: dict[str, list[dict[str, str]]] = {}
    refused: dict[str, list[dict[str, str]]] = {}
    held_unreadable = _read_unparsed(out)

    async def walk(
        ex: SupplierExtractor,
        fetch: Callable[[], Awaitable[Any]],
        label: str,
        key: str | None = None,
    ) -> Any:
        """One fetch, retried; None when it failed, which is recorded, with
        the cards it downloaded under ``key`` when it names a row."""
        memo.touched.clear()
        cards.calls.clear()
        cards.seen.clear()
        _forget_named_fees()
        try:
            got = await fetch_with_retry(fetch, sleep=sleep)
        except Exception as err:  # one card must not stop the walk
            line = f"{label}: {type(err).__name__}: {err}"
            summary.failed.append(line)
            if _ocr_failure(cards, memo, err):
                summary.ocr_failed.append(line)
            read = _unparsed_sources(cards)
            # A card read as another region's says nothing of this one's.
            if key is not None and read and not isinstance(err, OtherRegionCardError):
                unreadable[key] = read
            if patience.note(ex.id, err):
                summary.given_up.append(ex.id)
            return None
        patience.ok(ex.id)
        return got

    def store(path: Path, row: dict[str, Any], label: str) -> bool | None:
        """Write a row: whether its file changed, or None when the row
        cannot be written, which is that card's failure and is recorded."""
        try:
            return _write_row(path, row)
        except UnicodeEncodeError as err:  # one card must not stop the walk
            summary.failed.append(f"{label}: {type(err).__name__}: {err}")
            return None

    async with aiohttp.ClientSession() as session:
        with memoise_text_fetches(memo), render_through(cards.render):
            for ex, contract, region in wanted:
                if ex.id in patience.given_up:
                    continue
                label = f"{ex.id}/{contract}/{region}"
                key = _unparsed_key(ex.id, contract, region, seen_month)
                snapshot = await walk(
                    ex, functools.partial(ex.fetch, session, contract, region), label, key
                )
                if snapshot is None:
                    if key in unreadable:
                        where = out / ROWS / ex.id / contract / region / f"{seen_month}.json"
                        _drop_seen_in_force(where, unreadable[key])
                    continue
                month = _card_month(snapshot, today)
                sources = _sources_of(memo, cards, seen_month)
                row = _row(snapshot, sources, today, "live")
                for filed in (month, _seen_in_force(snapshot, today)):
                    if filed is None:
                        continue
                    path = out / ROWS / ex.id / contract / region / f"{filed}.json"
                    if filed != month and (
                        _named_month(_read_row(path)) == filed
                        or _another_card(_as_sources(held_unreadable.get(key)), sources)
                    ):
                        continue
                    changed = store(path, row, label)
                    if changed is None:
                        break
                    if changed:
                        summary.stored += 1
                    else:
                        summary.unchanged += 1
                    cards.file(month, _pdfs_of(sources))
            for ex, contract, region in mirrored:
                if ex.fetch_for_month is None:
                    continue
                # Past the retention a month would be stored only to be pruned.
                for back in range(1, min(backfill_months, keep_months) + 1):
                    month = _months_before(today, back)
                    path = out / ROWS / ex.id / contract / region / f"{month}.json"
                    # A held month whose PDF upload failed is fetched again for
                    # its bytes alone: the row went out with the run, so
                    # nothing else would ever download that card again, and
                    # the upload is only ever offered what a run downloaded.
                    held = _read_row(path) if path.exists() else None
                    reoffer = cards.missing(held)
                    # A copy of an earlier month's card (copied_row) stands
                    # until the month's own: the supplier's archive is asked
                    # over it.
                    copy = copied_row(held, month)
                    if ex.id in patience.given_up or (path.exists() and not reoffer and not copy):
                        continue
                    first = date(int(month[:4]), int(month[5:]), 1)
                    key = _unparsed_key(ex.id, contract, region, month)
                    label = f"{ex.id}/{contract}/{region}/{month}"
                    past = await walk(
                        ex,
                        functools.partial(ex.fetch_for_month, session, contract, region, first),
                        label,
                        key,
                    )
                    if reoffer:
                        # The row stays exactly as it was; only the bytes it
                        # names, if the answer carried them, go to the upload.
                        cards.file(month, reoffer)
                        summary.reoffered += 1
                        continue
                    if past is None:
                        # A month the supplier does not serve, or a failure
                        # already recorded: either way left for a later
                        # backfill. A card it downloaded on the way is named
                        # at the end of the run, if no row names it.
                        summary.absent += 1
                        read = _unparsed_sources(cards)
                        if read:
                            refused[key] = read
                        continue
                    # Filed under the month the card names, as a live row
                    # is: a replay refuses a row whose card names another
                    # month than its file but for a live card seen in force
                    # in that month.
                    named = _card_month(past, today)
                    path = out / ROWS / ex.id / contract / region / f"{named}.json"
                    if named < cutoff or (path.exists() and not copied_row(_read_row(path), named)):
                        continue
                    sources = _sources_of(memo, cards, seen_month)
                    if store(path, _row(past, sources, today, "archive"), label) is None:
                        continue
                    summary.backfilled += 1
                    cards.file(named, _pdfs_of(sources))
            # Inside the memo: a supplier reading its index off its own cards
            # is served them rather than downloading them again.
            for ex in registry:
                if ex.fetch_index is None or ex.id in patience.given_up:
                    continue
                if not any(target[0] is ex for target in wanted):
                    continue
                table = await walk(ex, functools.partial(ex.fetch_index, session), f"{ex.id} index")
                if table is not None:
                    # A stand-in is not the value the supplier settles the
                    # month at, and can still change.
                    table = {name: v for name, v in table.items() if not is_stand_in(name)}
                    index_path = out / _INDICES / f"{ex.id}.json"
                    merged = _merge_index(_read_json(index_path), table, cutoff)
                    if merged and _write_json(index_path, merged):
                        summary.indices += 1
        # A fresh archive holds nothing older than this parser, so the first
        # run only stamps it.
        if reparse or (stamp is not None and stamp != parser):
            await _replay_all(
                {ex.id: ex for ex in registry},
                cards,
                functools.partial(
                    _kept_pdf, cards=cards, session=session, pdf_base_url=pdf_base_url
                ),
                summary,
            )
        # The law the months are billed on, for law.json, read as the live
        # check reads it: as an installation does, a network failure tried
        # again after a pause, and any other reported rather than raised, so
        # it costs the cards nothing. Outside the memo, so no card counts it
        # a source.
        for read in (check_excise_law, check_excise_tariff):
            check = await read(session, sleep=sleep)
            if check.status != "ok":
                print(f"{check.label}: {check.status}: {check.detail}")
        # The network sheets a custom entry takes its network from, for
        # network.json, read the same way and outside the memo too: a sheet
        # that failed costs the cards nothing, and network.json keeps what it
        # held of its months.
        network = await _network_months(session, today, sleep)
    if summary.download_failed and stamp is not None:
        # Stamping now would call the rows it missed replayed, and no later
        # run would look at them again until an unrelated parser change.
        parser = stamp
        print("a kept card could not be downloaded; the next run replays the rows again")
    (out / PARSER_STAMP).write_text(f"{parser}\n", encoding="utf-8")
    _name_refused(out, cards, refused, unreadable)
    cards.file_the_rest(seen_month)
    _write_unparsed(out, unreadable, keep_months, today)
    removed = _prune(out, keep_months, today) + _drop_unnamed_texts(out)
    _write_coverage(out, pdf_base_url, archive_base_url)
    _write_vat(out)
    law = _write_law(out, today)
    sheets = _write_network(out, network, today, keep_months)
    print(
        f"{summary.stored} stored, {summary.unchanged} unchanged, "
        f"{summary.backfilled} backfilled, {summary.reoffered} offered again, "
        f"{summary.absent} absent, {law} months of the law, {sheets} of the network sheets, "
        f"{len(summary.failed)} failed, {summary.indices} index tables changed, "
        f"{removed} pruned, {len(wanted)} cards asked; {cards.rendered} rendered, "
        f"{cards.served} served from stored text, {len(cards.saved)} new PDFs kept; "
        f"{summary.replayed} replayed, {summary.reparsed} reparsed, "
        f"{len(summary.unreplayable)} not replayable, {len(summary.refused)} refused and removed"
    )
    for line in summary.failed:
        print(f"  failed {line[:300]}")
    for supplier in summary.given_up:
        print(f"  gave up on {supplier} after {GIVE_UP_AFTER} network failures in a row")
    for line in summary.unreplayable:
        print(f"  not replayable {line[:300]}")
    for line in summary.refused:
        print(f"  refused and removed {line[:300]}")
    return summary


def _write_lines(path: Path, lines: Iterable[str]) -> None:
    """A list for the workflow to file, one item a line, a character the
    encoding cannot write shown as an escape."""
    path.write_text(
        "".join(" ".join(line.split()) + "\n" for line in lines),
        encoding="utf-8",
        errors="backslashreplace",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, required=True, help="the archive directory")
    parser.add_argument("--only", action="append", default=[], help="restrict to a supplier id")
    parser.add_argument("--keep-months", type=int, default=_KEEP_MONTHS)
    parser.add_argument(
        "--pdfs",
        type=Path,
        default=None,
        metavar="DIR",
        help="write every PDF the archive has not recorded yet under DIR",
    )
    parser.add_argument(
        "--pdf-base-url",
        default=None,
        metavar="URL",
        help="where the kept PDFs are downloaded from, for the links and for a replay",
    )
    parser.add_argument(
        "--archive-base-url",
        default=None,
        metavar="URL",
        help="where the archive is browsed, for the coverage sheets' links",
    )
    parser.add_argument(
        "--reparse",
        action="store_true",
        help="replay every stored row through the parser even if it did not change",
    )
    parser.add_argument(
        "--backfill",
        type=int,
        default=0,
        metavar="N",
        help="also mirror the N closed months before this one from the supplier archives",
    )
    parser.add_argument(
        "--ocr-failures",
        type=Path,
        default=None,
        metavar="FILE",
        help="write the cards the OCR engine could not read to FILE, one a line",
    )
    parser.add_argument(
        "--removed-rows",
        type=Path,
        default=None,
        metavar="FILE",
        help="write the rows the replay removed to FILE, one a line with the reason",
    )
    parser.add_argument(
        "--unreplayable",
        type=Path,
        default=None,
        metavar="FILE",
        help="write the rows the replay could not replay to FILE",
    )
    parser.add_argument(
        "--index-only",
        action="store_true",
        help="only rewrite the coverage sheets from what is on disk; no fetch",
    )
    args = parser.parse_args()
    if args.index_only:
        # After the workflow's upload has extended the manifest, so the links
        # the walk wrote before it point at files that now exist.
        _write_coverage(args.out, args.pdf_base_url, args.archive_base_url)
        return 0
    # The providers take the month off Home Assistant's clock, which an
    # installation sets to its own zone, and a Belgian one is in Brussels.
    dt_util.set_default_time_zone(BRUSSELS)
    escape_stdout()
    summary = asyncio.run(
        archive(
            args.out,
            only=frozenset(args.only),
            keep_months=args.keep_months,
            backfill_months=args.backfill,
            pdf_dir=args.pdfs,
            pdf_base_url=args.pdf_base_url,
            archive_base_url=args.archive_base_url,
            reparse=args.reparse,
        )
    )
    if args.ocr_failures is not None:
        _write_lines(args.ocr_failures, summary.ocr_failed)
    if args.removed_rows is not None:
        _write_lines(args.removed_rows, summary.refused)
    if args.unreplayable is not None:
        _write_lines(args.unreplayable, summary.unreplayable)
    return 0 if summary.stored or summary.unchanged else 1


if __name__ == "__main__":
    sys.exit(main())
