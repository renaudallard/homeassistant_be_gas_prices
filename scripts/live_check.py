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

"""Live check of every registered gas tariff card.

Fetches every registered (supplier, contract, region) from the supplier's own
publication with the extractor the integration uses, retrying a failure that
says nothing about the card, and checks what came back:

  - the card is for the current month, unless it has no end date: such a
    card is in force until replaced, and its regulated figures are compared
    with the cards of the run's month;
  - every supplier's index publication (its ``fetch_index``) reads, lists
    every index its cards are priced on, and has a recent value for each
    and one for every month since its first, on the scale of the cards
    priced on it;
  - an index several suppliers publish reads alike at each of them, month by
    month;
  - every supplier's list of the products it sells (its ``discover``) names
    the contracts registered for it, no more and no fewer;
  - the regulated figures agree across the fleet: per DSO the T1, T2 and
    T3 terms, transport and metering, and the federal excise, the energy
    contribution, the VAT rate a card states, the Walloon connection fee and
    the Brussels per-meter levy.
    The regulators and the law set these for everyone, so a card printing
    something the other suppliers' cards of the same month do not is stale or
    misread, and the integration bills what the card prints. Where it bills
    the law or the regulated figure instead (the federal levies and the Walloon
    connection fee of a month it knows the law for, a Fluvius data management
    fee the card leaves out), or the card prints a figure its provider notes
    document as the card's error, the departure is a notice rather than a
    failure;
  - the excise law on Justel, FPS Finance's excise tariff and this year's
    Fluvius gas tariff sheet read as the integration reads them, and the
    fleet's excise, energy contribution, VAT rate, Walloon connection fee
    and Fluvius metering fee measured against what the integration bills,
    on the month's VAT rate in the card archive's table (``vat.json`` in
    the ``--texts`` checkout, 6 % without one);
  - the law and FPS Finance's tariff agreeing on the household excise and
    the energy contribution in every month around this one that both give,
    since the fleet is measured against the tariff wherever it lists a month;
  - this year's network sheet of every DSO a custom entry can take its
    network from (Fluvius's area sheets, Brugel's, the CWaPE's grids for ORES
    and RESA) read as the integration reads it, and each of its T1, T2 and
    metering figures on the month's VAT measured against what the fleet
    prints for the DSO;
  - the energy leg, which no two suppliers share, against the card's own row
    of the month before in the ``--texts`` checkout: a supplier's fixed fee
    about twelve times that month's or a twelfth of it, or a price, factor
    or base about ten, a hundred or a thousand times off it, is a unit read
    wrong and fails, and a formula on another index is a notice.

A card published as page images is parsed on the card archive's OCR reading
of its bytes (``--texts``); one the archive has not read yet is a notice.

Prints a markdown report to stdout and writes the labels of the failures to
``--fingerprint``, which the workflow hands to file_ci_issue.sh so the same
failures are filed once. Exits 0 when everything passed, 1 on a failure that
is not transient, 2 when every failure is transient (on every attempt a
timeout, a 5xx, 408 or 429, or a page that only reloads itself such as a bot
check), which is reported and never filed, and 3 when the check itself
crashed. A site that still turns the check away on the last attempt (a 403, a
page without links that does not reload itself, or an object store refusing
the card) is a failure.

``--texts DIR`` reads the gas card archive (the gas/ directory of a checkout of
be_price_cards): a card whose bytes it already holds is served its stored
text instead of being rendered again, which is most of a run's time, and its
rows are what each card's energy leg is held against.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import inspect
import io
import itertools
import json
import re
import sys
import traceback
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

# scripts/ is not a package, so it is put on sys.path above rather than
# imported by dotted path; mypy cannot follow that.
import card_finder  # type: ignore[import-not-found]  # noqa: E402
import energyvision_listing  # type: ignore[import-not-found]  # noqa: E402
import month_jump  # type: ignore[import-not-found]  # noqa: E402
from card_texts import (  # type: ignore[import-not-found]  # noqa: E402
    ROWS,
    StoredTexts,
    in_daemon_thread,
)
from homeassistant.util import dt as dt_util  # noqa: E402

from custom_components.be_gas_prices import (  # noqa: E402
    brugel,
    calorific,
    cwape,
    excise_law,
    fluvius,
    tarbel,
    vat_rates,
)
from custom_components.be_gas_prices.const import (  # noqa: E402
    BRUSSELS_DSO_KEYS,
    EXCISE_LAW_URL,
    FLUVIUS_KEYS,
    REGION_BRUSSELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
    SUPPLIER_CUSTOM,
    SUPPLIER_SOCIAL,
    TIER_T1,
    TIER_T2,
    TIER_T3,
    VAT_RATE_REDUCED,
    WALLOON_CONNECTION_FEE,
    WALLOON_CONNECTION_FEE_KNOWN_FROM,
)
from custom_components.be_gas_prices.providers import all_extractors  # noqa: E402
from custom_components.be_gas_prices.providers._pdf import (  # noqa: E402
    TURNED_AWAY,
    fetch_text,
    is_transient_fetch_error,
    memoise_text_fetches,
    render_through,
)
from custom_components.be_gas_prices.providers._rates import (  # noqa: E402
    EnergyRates,
    IndexedRates,
)
from custom_components.be_gas_prices.providers._resolve import (  # noqa: E402
    law_contribution,
    law_excise,
)
from custom_components.be_gas_prices.providers.base import (  # noqa: E402
    CardNotReadableError,
    SheetNetwork,
    SupplierExtractor,
    SupplierSnapshot,
    stand_in_name,
)
from custom_components.be_gas_prices.snapshot_codec import snapshot_from_json  # noqa: E402
from custom_components.be_gas_prices.vat_rates import residential_vat  # noqa: E402

BRUSSELS = ZoneInfo("Europe/Brussels")

_ATTEMPTS = 3
_BACKOFF_S = (10.0, 30.0)
# One fetch, download and parse together. The readers bound each download on
# their own; this bounds a parse that never returns, so the rest of the fleet
# is still checked and the report still prints.
_ATTEMPT_TIMEOUT_S = 300.0
# Days into a month during which a card still labelled for the previous month
# is a supplier publishing a little late rather than a stale card.
_GRACE_DAYS = 5
# How far behind the current month the newest value of an index a card is
# priced on may be. A monthly index is published in the first days after its
# month, so early in a month the newest value can be two months back, and one
# month back after that: in October 2026 every one gained September's value
# by the 5th. A quarterly one is filed under each month of its quarter and
# published in the first days after it, so its newest value is one to three
# months back through the next quarter and four early in the one after: in
# October 2026 Luminus's and Eneco's gained the third quarter's between the
# 2nd and the 7th.
_INDEX_MAX_LAG = {"month": 1, "quarter": 3}
# Days into a month an index may still lack the value that came due with it.
_INDEX_GRACE_DAYS = 10
# Series that run further behind by design: TotalEnergies' history ends two
# months back (docs/providers/totalenergies.md). Its TTF_M is not in it: the
# card of the month gives the month before's.
_INDEX_LAG_BY_SERIES = {("totalenergies", "TTF_M_RLP"): 2}
# Series a publication must reach back to, by supplier: Eneco's older
# indexation PDF gives TTFDAW-RLP from January 2023, and fetch_index leaves
# its months out when it fails, rather than the current PDF's.
_INDEX_FIRST_MONTHS: dict[str, dict[str, str]] = {"eneco": {"TTFDAW-RLP": "2023-01"}}
# The series no card names any more while contracts signed on the cards before
# are still billed on them, by supplier, each with its period: held to a recent
# value as if a card did. Eneco's Flex cards name TTFDAW-RLP-M from April 2023
# and TTFDAH-AVG-M from January 2027, Luminus's BasicFlex ones TTF DAH M from
# November 2026, and from January 2027 OCTA+'s name ZTP M, and Frank's and
# EnergyVision's "M ZTP rek gem EOD EEX".
# OCTA+'s Eco Flux card of June 2026 alone named TTF RLP M. Elegant's Flex
# and ComfortFlex, withdrawn in January 2027, name TTFDAM. TotalEnergies' cards
# name TTF_M from January 2027 on and TTF_M_RLP before.
_INDEX_STILL_BILLED: dict[str, set[tuple[str, str]]] = {
    "elegant": {("TTFDAM", "month")},
    "eneco": {("TTFDAW-RLP", "quarter"), ("TTFDAW-RLP-M", "month")},
    "energyvision": {("ZTP-RLP-M", "month")},
    "frank": {("M ZTP RLP0N EOD EEX", "month")},
    "luminus": {("TTF DAH RLP M", "month")},
    "octaplus": {("ZTP RLP M", "month"), ("TTF RLP M", "month")},
    "totalenergies": {("TTF_M_RLP", "month")},
}
# The series whose stand-in borrows months of another index, and that index. The
# cards give it a new month every month, so those months do not excuse a
# publication that stopped.
_INDEX_LENT_BY = {("totalenergies", "TTF_M_RLP"): "TTF_M"}
# Index publications behind even that, or without the index yet, already looked
# at, by supplier and index: the day the allowance lapses and why. Nothing here
# can make the supplier publish, so until then the row is a notice; a
# publication still behind on that day is news again and fails. Eneco's
# document of December 2026 has no TTFDAH-AVG-M, the index of its January 2027
# cards: until it does a month is priced at the card's Maandprijs, that index's
# value of the month before. Its value for January is due in early February.
_KNOWN_INDEX_DELAYS: dict[tuple[str, str], tuple[date, str]] = {
    ("eneco", "TTFDAH-AVG-M"): (
        date(2027, 2, 11),
        "new on the cards of January 2027, each month is priced at the card's own price",
    ),
}
# A supplier whose fetches fail on the network this many times in a row is
# not answering this runner today, and every further fetch would cost the
# same retries and pauses: a host that accepts and never answers would run
# the job into its timeout before anything is reported or committed. Give up
# on it for the run instead.
GIVE_UP_AFTER = 3
# How far apart two suppliers' values of one index may be, in EUR/MWh: they
# print it to one, two or three decimals, rounded or cut off, and a card
# made before its month began can state the month just closed before it
# settled: November 2026's read 88,54 on Trevion's December card and 88,5
# on energie.be's page, where Belvus's card, Bolt's and OCTA+'s tables give
# 88,652. A value ten times off or filed under another month is still far
# outside it.
_INDEX_TOLERANCE = 0.2
# How far the index a card's price implies may be from the publication's
# value for the card's month or the three before it, as a ratio either way.
# On the card archive's indexed rows of January 2024 to November 2026 the
# furthest was 1,48 (Luminus's ComfyFlex Plus card of January 2024, against
# the one value listed near it), cards printing a forecast included. A table
# or a formula on another scale is ten times off: Engie's index page read in
# c€/kWh gave 8,5777 for October 2026, where the cards named 85,777.
_INDEX_SCALE_RATIO = 2.0
_INDEX_SCALE_MONTHS = 4
# Days into a month the value of the month just closed may still move:
# Bolt's for October 2026 read 87,87 on 1 November and 88,06 on the 2nd.
_INDEX_SETTLE_DAYS = 2
# The series that are one index under several suppliers, by supplier and the
# name it publishes it under. A name proves nothing: OCTA+'s TTF RLP M and
# TotalEnergies' TTF_M_RLP gave 61,729 and 61,662 for August 2026. Each
# group is the series of the card archive's indices on 13 November 2026
# that, two by two, are within the tolerance in every month both give, six
# months or more, and that three suppliers' readers or more publish, since
# two series that part do not say which one left. That leaves one group:
# over December 2024 to October 2026 its members were never more than 0,1
# apart. Two more series give the same values today and are left out for
# the months they did not: Bolt's TTF, which until August 2025 was the
# series Elegant publishes as TTFDAM (36,223 for June 2025 against 36,39),
# and OCTA+'s TTF RLP M, for its 50,272 of February 2025 against 51,27.
_SAME_INDEX: tuple[frozenset[tuple[str, str]], ...] = (
    frozenset(
        (supplier, "TTF_RLP")
        for supplier in (
            "belvus",
            "energiebe",
            "evident",
            "hoa_energy",
            "power2you",
            "prijspunten",
            "servolt",
            "smappee_smiles",
            "trevion",
        )
    ),
)
# The months either side of the current one in which the law and FPS
# Finance's tariff are held against each other wherever both give a rate.
_LAW_AGAINST_TARIFF_MONTHS = 12

Status = Literal["ok", "fail", "transient", "notice"]


@dataclass(frozen=True)
class Check:
    """One line of the report. The label names what was checked and never
    carries a measurement, since the failing labels are what an issue is
    fingerprinted on; the figures go in the detail."""

    label: str
    status: Status
    detail: str = ""
    # The site did not hand over what was asked for, whether that is filed or
    # not: nothing is known of the card or sheet.
    unread: bool = False


@dataclass(frozen=True)
class Card:
    """A card that fetched and parsed, as the fleet checks need it."""

    extractor: SupplierExtractor
    contract: str
    region: str
    snapshot: SupplierSnapshot


def is_transient(err: BaseException) -> bool:
    """Whether a failure says nothing about the card: a timeout, or what the
    readers wrap a network error, a page without links or a 5xx, 403, 408 or
    429 status in."""
    return isinstance(err, TimeoutError) or is_transient_fetch_error(str(err))


class Patience:
    """Per-supplier count of transient failures in a row, and the verdict."""

    def __init__(self) -> None:
        self.failures: dict[str, int] = {}
        self.given_up: set[str] = set()

    def note(self, supplier: str, err: BaseException) -> bool:
        """Record one failed fetch; True when the supplier is now given up on."""
        if not is_transient(err):
            self.failures[supplier] = 0
            return False
        self.failures[supplier] = self.failures.get(supplier, 0) + 1
        if self.failures[supplier] >= GIVE_UP_AFTER:
            self.given_up.add(supplier)
            return True
        return False

    def ok(self, supplier: str) -> None:
        self.failures[supplier] = 0


async def fetch_with_retry[T](
    factory: Callable[[], Awaitable[T]],
    *,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> T:
    """``factory()`` awaited, again after a pause when it failed transiently.

    A fresh awaitable per attempt, since one can only be awaited once. A
    failure that is not transient (a parse error, a 404) is raised at once:
    retrying it only delays the report.
    """
    for attempt in range(_ATTEMPTS):
        try:
            return await asyncio.wait_for(factory(), _ATTEMPT_TIMEOUT_S)
        except Exception as err:
            if attempt == _ATTEMPTS - 1 or not is_transient(err):
                raise
            await sleep(_BACKOFF_S[attempt])
    raise AssertionError("unreachable")


def label_month(label: str) -> tuple[int, int] | None:
    """(year, month) of a card's publication label, which every gas
    extractor writes as "YYYY-MM", or None for anything else."""
    match = re.fullmatch(r"(\d{4})-(\d{2})", label)
    if match is None or not 1 <= int(match.group(2)) <= 12:
        return None
    return int(match.group(1)), int(match.group(2))


def copied_row(held: object, month: str) -> bool:
    """Whether ``held``, the archive's row for ``month``, is a copy of an
    earlier month's card, filed there for being seen in force in it
    (``_seen_in_force``, scripts/archive_cards.py), not a card published for
    that month: a live card with no end date whose label names an earlier
    month. Known by its shape alone, as electricity knows its copies."""
    if not isinstance(held, Mapping) or held.get("_via", "live") != "live":
        return False
    label = held.get("publication_label")
    named = label_month(label) if isinstance(label, str) else None
    return (
        "valid_until" in held
        and held["valid_until"] is None
        and named is not None
        and f"{named[0]:04d}-{named[1]:02d}" < month
    )


def _lag(today: date, month: tuple[int, int]) -> int:
    """How many months ``month`` is before today's."""
    return (today.year - month[0]) * 12 + today.month - month[1]


def targets(
    extractors: Iterable[SupplierExtractor],
    today: date,
    only: frozenset[str] = frozenset(),
    *,
    withdrawn: bool = False,
) -> list[tuple[SupplierExtractor, str, str]]:
    """Every (extractor, contract, region) with a card to fetch today, and
    with ``withdrawn`` the contracts the supplier no longer sells too.

    The custom supplier is typed in by the household and has no card, and a
    supplier past its withdrawal date has left the market: its last card
    stays up and stays stale, which is not worth a daily failure. So does a
    withdrawn contract's, whose past months only the archive's backfill asks
    for.
    """
    out: list[tuple[SupplierExtractor, str, str]] = []
    for ex in extractors:
        if ex.id == SUPPLIER_CUSTOM or (only and ex.id not in only):
            continue
        if ex.deprecated_until is not None and today > ex.deprecated_until:
            continue
        for contract in ex.contracts:
            out.extend(
                (ex, contract.id, region)
                for region in sorted(contract.regions)
                if withdrawn or contract.withdrawn_in(region) is None
            )
    return out


def certificate_refused(err: BaseException) -> bool:
    """Whether ``err`` was raised from a TLS certificate the client could
    not verify. The fetch helpers wrap it as a network error, which reads as
    transient, but a host that changed its chain stays unverifiable until
    the integration ships what verifies it."""
    seen: set[int] = set()
    cause: BaseException | None = err
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, aiohttp.ClientConnectorCertificateError):
            return True
        seen.add(id(cause))
        cause = cause.__cause__
    return False


# The codes Azure Blob and S3 send with a 5xx, for a store that is down or
# busy. Behind a proxy they come under a 200, as any other does.
_STORE_DOWN = frozenset(
    {"InternalError", "OperationTimedOut", "ServerBusy", "ServiceUnavailable", "SlowDown"}
)


def turned_away(err: BaseException) -> bool:
    """Whether the site refused the check: a 403, a page without links that
    does not reload itself, or an object store's error document but one that
    says the store is down. A retry gets past some, so it is transient until
    the last one, and may be for good after it: reported as transient then,
    nobody would hear of it."""
    message = str(err)
    if message.startswith("storage error fetching "):
        return message.rpartition(": ")[2] not in _STORE_DOWN
    return message.startswith("HTTP 403 ") or message.endswith(TURNED_AWAY)


def _failure(label: str, err: BaseException) -> Check:
    detail = f"{type(err).__name__}: {err}"
    if isinstance(err, CardNotReadableError):
        # A card published as page images, which only the card archive's
        # OCR reading of these very bytes lets the check parse. Until the
        # archive has read them no change here can: reported, never filed.
        # The archive files a card its OCR could not read.
        return Check(label, "notice", detail)
    unread = is_transient(err)
    lasts = certificate_refused(err) or turned_away(err)
    return Check(label, "transient" if unread and not lasts else "fail", detail, unread)


def _behind(month: tuple[int, int], today: date) -> bool:
    """Whether a card for ``month`` is behind today's: any earlier month,
    but for the one before in the first days of a month."""
    return _lag(today, month) > (1 if today.day <= _GRACE_DAYS else 0)


def _freshness(label: str, snapshot: SupplierSnapshot, today: date) -> Check:
    """Whether the card is for the current month. A card for a later month
    is a supplier publishing early, which is fine. A card with no end date
    applies until the supplier replaces it, and the fetch reads the one the
    supplier links today, so it cannot be late; its figures are held against
    the cards of the run's month (:func:`_figure_month`)."""
    name = f"{label}: card month"
    if snapshot.valid_until is None:
        return Check(name, "ok", f"{snapshot.publication_label}, in force until replaced")
    month = label_month(snapshot.publication_label)
    if month is None:
        return Check(name, "fail", f"unreadable publication label {snapshot.publication_label!r}")
    if _behind(month, today):
        return Check(
            name,
            "fail",
            f"the card is for {snapshot.publication_label}, {_lag(today, month)} month(s) "
            f"before {today}",
        )
    return Check(name, "ok", snapshot.publication_label)


def _gaps(series: Mapping[str, float]) -> list[str]:
    """The months between a series' first and newest value that it gives no
    value for. A name that does not read as a month is the caller's to
    refuse."""
    held = {m[0] * 12 + m[1] - 1 for m in map(label_month, series) if m is not None}
    return [f"{i // 12:04d}-{i % 12 + 1:02d}" for i in range(min(held), max(held)) if i not in held]


def _index_checks(
    ex: SupplierExtractor, table: dict[str, dict[str, float]], cards: list[Card], today: date
) -> Iterator[Check]:
    """The index publication against the cards priced on it.

    Only the indices a card names, or that older contracts are still billed
    on (:data:`_INDEX_STILL_BILLED`), are held to a recent value and to one
    for every month since their first: a publication also lists indices no
    product uses any more, and their last value can be years old without
    anything being wrong. A month without a value in the middle of a series
    is priced on an earlier month's, as one not published yet is: Trevion's
    February 2026 was missing from 20 to 24 October 2026, its March card
    naming the wrong month.
    """
    if not any(table.values()):
        yield Check(f"{ex.id}: index publication", "fail", "the publication lists no value")
        return
    yield Check(f"{ex.id}: index publication", "ok", ", ".join(sorted(table)))
    for index, first in sorted(_INDEX_FIRST_MONTHS.get(ex.id, {}).items()):
        start = min(table.get(index) or {}, default=None)
        if start is None or start > first:
            yield Check(
                f"{ex.id}: index {index} since {first}",
                "fail",
                f"the publication starts at {start or 'no month'}",
            )
    named = sorted(
        {
            (card.snapshot.energy.index, card.snapshot.energy.period)
            for card in cards
            if isinstance(card.snapshot.energy, IndexedRates)
        }
        | _INDEX_STILL_BILLED.get(ex.id, set())
    )
    for index, period in named:
        label = f"{ex.id}: index {index}"
        borrowed = table.get(stand_in_name(index)) or {}
        # A supplier that publishes no value of its index (Ecofix, Sparki,
        # Dots) is billed on another's alone, which is then the one checked.
        series = table.get(index) or borrowed
        known = _KNOWN_INDEX_DELAYS.get((ex.id, index))
        excuse = f"; {known[1]}" if known is not None and today < known[0] else ""
        if not series:
            yield Check(
                label,
                "notice" if excuse else "fail",
                f"contracts are priced on {index}, which the publication does not list{excuse}",
            )
            continue
        newest = max(series)
        month = label_month(newest)
        unreadable = sorted(name for name in series if label_month(name) is None)
        if month is None or unreadable:
            yield Check(label, "fail", f"unreadable month {unreadable[0]!r}")
            continue
        gaps = _gaps(series)
        if gaps:
            more = f" and {len(gaps) - 6} more" if len(gaps) > 6 else ""
            yield Check(
                label,
                "fail",
                f"no value for {', '.join(gaps[:6])}{more}, between {min(series)} and {newest}",
            )
            continue
        allowed = _INDEX_MAX_LAG[period]
        if today.day <= _INDEX_GRACE_DAYS:
            allowed += 1
        if period == "month":
            allowed = max(allowed, _INDEX_LAG_BY_SERIES.get((ex.id, index), 0))
        if _lag(today, month) > allowed:
            detail = f"the newest value is for {newest}, more than {allowed} months before {today}"
            lender = _INDEX_LENT_BY.get((ex.id, index), "")
            lent = {*table.get(lender, {}), *table.get(stand_in_name(lender), {})}
            stood_in = max((m for m in borrowed if m not in lent), default="")
            stood_month = label_month(stood_in) if stood_in else None
            if excuse:
                yield Check(label, "notice", f"{detail}{excuse}")
            elif stood_month is not None and _lag(today, stood_month) <= allowed:
                last = max(borrowed)
                yield Check(
                    label,
                    "notice",
                    f"{detail}; the months after it are billed on the index's stand-in, up to "
                    f"{last} ({borrowed[last]:g} EUR/MWh), marked provisional",
                )
            else:
                yield Check(label, "fail", detail)
            continue
        off = _off_scale(index, series, cards, today)
        if off:
            yield Check(label, "fail", off)
            continue
        source = "" if series is not borrowed else ", off the index's stand-in alone"
        yield Check(label, "ok", f"{newest}: {series[newest]:g} EUR/MWh{source}")


def _months_back(month: tuple[int, int], count: int) -> list[str]:
    """``month`` and the ``count - 1`` months before it, as "YYYY-MM"."""
    first = month[0] * 12 + month[1] - 1
    return [f"{i // 12:04d}-{i % 12 + 1:02d}" for i in range(first, first - count, -1)]


def _off_scale(index: str, series: Mapping[str, float], cards: Iterable[Card], today: date) -> str:
    """Why a card priced on ``index`` and the publication's ``series`` are not
    on one scale, or "" when they are.

    The index a card's printed price implies, (price - base) / factor, has
    to lie within ``_INDEX_SCALE_RATIO`` of the series' value for the card's
    month or one of the months before it. Where none is listed the lag and
    gap checks speak instead."""
    for card in cards:
        energy = card.snapshot.energy
        if not isinstance(energy, IndexedRates) or energy.index != index or energy.factor <= 0:
            continue
        month = label_month(card.snapshot.publication_label) or (today.year, today.month)
        near = [
            (key, series[key]) for key in _months_back(month, _INDEX_SCALE_MONTHS) if key in series
        ]
        implied = (energy.price - energy.base) / energy.factor
        if near and not any(
            value > 0 and 1 / _INDEX_SCALE_RATIO <= implied / value <= _INDEX_SCALE_RATIO
            for _key, value in near
        ):
            given = ", ".join(f"{key}: {value:g}" for key, value in near)
            return (
                f"{card.contract}/{card.region} prints a price its formula gives at "
                f"{implied:.4g} EUR/MWh, where the publication lists {given}: one of "
                "them is on another scale"
            )
    return ""


def _settling(month: str, today: date) -> bool:
    """Whether ``month``'s value may still move today: the month just
    closed, or the running one, in the first days of a month."""
    parsed = label_month(month)
    return parsed is not None and today.day <= _INDEX_SETTLE_DAYS and _lag(today, parsed) <= 1


def _same_index(
    label: str,
    series: Mapping[str, float],
    others: Mapping[str, Mapping[str, float]],
    today: date,
) -> Check | None:
    """One supplier's series against the same index as ``others`` publish
    it, by supplier: the months in which it is further than the tolerance
    from every one of them, where two or more give the month. None when no
    month can be compared. A month whose value may still move is a notice."""
    compared = 0
    apart: list[str] = []
    for month in sorted(series, reverse=True):
        given = [values[month] for values in others.values() if month in values]
        if len(given) < 2:
            continue
        compared += 1
        # 33,2 and 33,3 are the tolerance apart, and a hair more as floats.
        if all(abs(series[month] - value) > _INDEX_TOLERANCE + 1e-9 for value in given):
            apart.append(month)
    if not compared:
        return None
    if not apart:
        return Check(label, "ok", f"{compared} months, with {', '.join(sorted(others))}")
    settled = [month for month in apart if not _settling(month, today)]
    month = (settled or apart)[0]
    elsewhere = ", ".join(
        f"{values[month]:g} at {supplier}"
        for supplier, values in sorted(others.items())
        if month in values
    )
    detail = f"{month}: {series[month]:g} EUR/MWh where it is {elsewhere}"
    if len(apart) > 1:
        detail += f"; {len(apart) - 1} more months apart, back to {apart[-1]}"
    if not settled:
        return Check(label, "notice", detail + "; the month's value can still move")
    return Check(label, "fail", detail)


def against_same_index(
    tables: Iterable[tuple[SupplierExtractor, Mapping[str, Mapping[str, float]]]], today: date
) -> list[Check]:
    """Each series of a group of :data:`_SAME_INDEX` against the others of
    its group, as the suppliers publish them today.

    A value ten times off, a month filed under another, or a publication
    that took another series under the same name all read as a recent value,
    and no card says otherwise. The other suppliers do, where three or more
    publish the index: brands on one reader are one publication read once,
    so they count once, and never against each other (:func:`voter`). A
    series with no group has nothing to be held against.
    """
    published = sorted(tables, key=lambda pair: pair[0].id)
    checks: list[Check] = []
    for group in _SAME_INDEX:
        members = [
            (ex, index, table[index])
            for ex, table in published
            for index in sorted(table)
            if (ex.id, index) in group and table[index]
        ]
        for ex, index, series in members:
            others: dict[str, tuple[str, Mapping[str, float]]] = {}
            for other, _index, values in members:
                if voter(other) != voter(ex):
                    others.setdefault(voter(other), (other.id, values))
            check = _same_index(
                f"{ex.id}: index {index} against the same index elsewhere",
                series,
                dict(others.values()),
                today,
            )
            if check is not None:
                checks.append(check)
    return checks


async def _check_supplier(
    session: aiohttp.ClientSession,
    ex: SupplierExtractor,
    wanted: list[tuple[str, str]],
    today: date,
    sleep: Callable[[float], Awaitable[Any]],
) -> tuple[list[Check], list[Card], dict[str, dict[str, float]]]:
    """One supplier's cards in turn, then its index publication, which is
    handed back for the fleet's (empty where it has none or it did not
    read). What is left once the supplier is given up on is reported as
    transient."""
    checks: list[Check] = []
    cards: list[Card] = []
    table: dict[str, dict[str, float]] = {}
    patience = Patience()
    skipped = f"not fetched: gave up on {ex.id} after {GIVE_UP_AFTER} network failures in a row"
    for contract, region in wanted:
        label = f"{ex.id}/{contract}/{region}"
        if ex.id in patience.given_up:
            checks.append(Check(f"{label}: fetch", "transient", skipped))
            continue
        try:
            # The supplier's own fetch, not the registry's: a card read where
            # it moved still fails here until the extractor reads it there.
            snapshot = await fetch_with_retry(
                functools.partial(inspect.unwrap(ex.fetch), session, contract, region),
                sleep=sleep,
            )
        except Exception as err:  # one card must not stop the check
            checks.append(_failure(f"{label}: fetch", err))
            patience.note(ex.id, err)
            continue
        patience.ok(ex.id)
        checks.append(Check(f"{label}: fetch", "ok"))
        checks.append(_freshness(label, snapshot, today))
        checks.append(_tiers(label, ex, snapshot, today))
        cards.append(Card(ex, contract, region, snapshot))
    if ex.fetch_index is not None and ex.id in patience.given_up:
        checks.append(Check(f"{ex.id}: index publication", "transient", skipped))
    elif ex.fetch_index is not None:
        try:
            table = await fetch_with_retry(functools.partial(ex.fetch_index, session), sleep=sleep)
        except Exception as err:  # reported like a card
            checks.append(_failure(f"{ex.id}: index publication", err))
        else:
            checks.extend(_index_checks(ex, table, cards, today))
    return checks, cards, table


async def check_catalogs(
    session: aiohttp.ClientSession,
    extractors: Iterable[SupplierExtractor],
    *,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> list[Check]:
    """Each supplier's list of the products it sells (its ``discover``)
    against the contracts registered for it.

    A product listed that no contract is wants adding, and a contract the
    list no longer names was withdrawn or renamed. A withdrawn contract does
    not count as registered, so its product listed again reads as new.
    Frank's gas Plus tier went unseen for five days after its first card, on
    30 October 2026, while nothing compared the two.
    """
    checks: list[Check] = []
    for ex in extractors:
        if ex.discover is None:
            continue
        label = f"{ex.id}/catalog"
        try:
            listed = await fetch_with_retry(functools.partial(ex.discover, session), sleep=sleep)
        except Exception as err:  # reported like a card
            checks.append(_failure(f"{label}: products listed", err))
            continue
        if not listed:
            checks.append(
                Check(
                    f"{label}: products listed",
                    "fail",
                    "the list names no product: its page changed",
                )
            )
            continue
        registered = {c.id for c in ex.contracts if c.withdrawn is None}
        new = ", ".join(sorted(listed - registered))
        gone = ", ".join(sorted(registered - listed))
        checks.append(Check(f"{label}: no new products", "fail" if new else "ok", new))
        checks.append(Check(f"{label}: no products gone", "fail" if gone else "ok", gone))
    return checks


# ---- the regulated figures across the fleet --------------------------------

_EXCISE_LOW = "excise up to 12000 kWh"
_EXCISE_HIGH = "excise above 12000 kWh"
_CONTRIBUTION = "energy contribution"
_CONNECTION_FEE = "connection fee"
_VAT = "VAT rate"
# The levies the integration bills from the law rather than from the card
# (providers/_resolve.py): the excise, the energy contribution and the
# Walloon connection fee, for the months _law_figure gives. A card printing
# another figure for such a month is still wrong and reported, but nobody is
# billed on it, so it does not fail the check.
_EXCISE_SLICES = {_EXCISE_LOW: 0, _EXCISE_HIGH: 1}


# Card errors the provider notes in docs/providers document, by supplier,
# scope and figure: the value the card prints, the day the allowance lapses
# and why it is allowed. They are billed as printed, but already known, so a
# card printing that value is a notice and has no vote on what the fleet
# prints (_fleet_figure); one printing anything else for them
# is a new departure and fails again, and so does the same value once the
# allowance has lapsed. The 2026 network terms and levies lapse with the
# tariff year, and what the cards of January 2027 got wrong of the 2027 ones
# lapses with that month: a later card printing it is news again. The month
# is the card's, not the run's (_allowed): a December card is still the one
# served in the first days of January.
_TARIFF_YEAR_END = date(2027, 1, 1)
_JANUARY_END = date(2027, 2, 1)


def _january(
    supplier: str, why: str, figures: tuple[str, ...], rows: Mapping[str, tuple[float, ...]]
) -> dict[tuple[str, str, str], tuple[float, date, str]]:
    """The entries of _KNOWN_CARD_ERRORS for what the January 2027 cards of
    ``supplier`` print: by scope, a value for each of ``figures``."""
    return {
        (supplier, scope, figure): (value, _JANUARY_END, why)
        for scope, values in rows.items()
        for figure, value in zip(figures, values, strict=True)
    }


_KNOWN_CARD_ERRORS: dict[tuple[str, str, str], tuple[float, date, str]] = {
    ("bolt", "ores", "T1 proportional"): (
        0.04198,
        _TARIFF_YEAR_END,
        "the 2026 grid with an older regulatory balance term",
    ),
    ("bolt", "ores", "T2 proportional"): (
        0.02115,
        _TARIFF_YEAR_END,
        "the 2026 grid with an older regulatory balance term",
    ),
    ("bolt", "resa", "T2 proportional"): (
        0.02259,
        _JANUARY_END,
        "2026's 2,529 with two digits swapped, kept in January 2027",
    ),
    ("bolt", REGION_BRUSSELS, "levy q10_gt5000"): (
        12.54,
        _TARIFF_YEAR_END,
        "12,59 on the other cards",
    ),
    ("ebem", "fluvius_kempen", "T1 proportional"): (
        0.0212,
        _TARIFF_YEAR_END,
        "the 2025 figure kept in 2026",
    ),
    ("ecofix", "ores", "T1 proportional"): (
        0.04198,
        _TARIFF_YEAR_END,
        "the ORES term Bolt prints",
    ),
    ("ecofix", "ores", "T2 proportional"): (
        0.02115,
        _TARIFF_YEAR_END,
        "the ORES term Bolt prints",
    ),
    ("ecofix", "ores", "T3 proportional"): (
        0.01548,
        _TARIFF_YEAR_END,
        "as short of the grid as its T1 and T2 terms",
    ),
    ("ecofix", "resa", "T2 fixed"): (
        140.93,
        _TARIFF_YEAR_END,
        "ORES's term printed for RESA",
    ),
    ("ecofix", "resa", "T2 proportional"): (
        0.02259,
        _TARIFF_YEAR_END,
        "the RESA term Bolt prints",
    ),
    **_january(
        "bolt",
        "RESA's 2026 row",
        ("T1 fixed", "T1 proportional", "T2 fixed"),
        {"resa": (34.59, 0.0464, 122.05)},
    ),
    **_january(
        "bolt",
        "Sibelga's 2026 row",
        ("T1 fixed", "T1 proportional", "T2 fixed", "T2 proportional", "metering"),
        {"sibelga": (15.90, 0.0199, 43.07, 0.01447, 24.95)},
    ),
    **_january(
        "bolt",
        "2026's transport, on the first copy of the Variable Online card",
        ("transport",),
        dict.fromkeys(FLUVIUS_KEYS, (0.001654,)),
    ),
    **_january(
        "eneco",
        "ORES's row short of the 2027 grid",
        ("T1 fixed", "T1 proportional", "T2 fixed", "T2 proportional"),
        {"ores": (33.25, 0.0452, 148.2, 0.0231)},
    ),
    **_january(
        "energyvision",
        "transport short of the other cards'",
        ("transport",),
        {**dict.fromkeys(FLUVIUS_KEYS, (0.001484,)), "ores": (0.00148,), "resa": (0.00148,)},
    ),
    **_january(
        "luminus",
        "each area short by one amount on its three tiers",
        ("T1 proportional", "T2 proportional", "T3 proportional"),
        {
            "fluvius_antwerpen": (0.0211, 0.0080, 0.0049),
            "fluvius_halle_vilvoorde": (0.0223, 0.0085, 0.0052),
            "fluvius_imewo": (0.0251, 0.0095, 0.0058),
            "fluvius_kempen": (0.0209, 0.0079, 0.0049),
            "fluvius_limburg": (0.0194, 0.0073, 0.0045),
            "fluvius_midden_vlaanderen": (0.0214, 0.0081, 0.0050),
            "fluvius_west": (0.0237, 0.0090, 0.0055),
            "fluvius_zenne_dijle": (0.0234, 0.0089, 0.0054),
        },
    ),
    **{
        key: entry
        for supplier in ("luminus", "mega", "totalenergies")
        for key, entry in _january(
            supplier,
            "RESA's with the trucked-gas supplement",
            ("T1 proportional", "T2 proportional", "T3 proportional"),
            {"resa": (0.0580, 0.0344, 0.0313)},
        ).items()
    },
    **_january(
        "mega",
        "2026's levy",
        tuple(
            f"levy {caliber}"
            for caliber in (
                "q10_le5000",
                "q10_gt5000",
                "q16",
                "q25",
                "q40",
                "q65",
                "q100",
                "q160",
                "gt160",
            )
        ),
        {REGION_BRUSSELS: (3.56, 12.59, 30.40, 75.18, 150.35, 376.00, 522.79, 671.36, 970.41)},
    ),
    **_january(
        "mega",
        "2026's transport",
        ("transport",),
        dict.fromkeys((*FLUVIUS_KEYS, "ores", "resa", "sibelga"), (0.00165,)),
    ),
    **_january(
        "octaplus",
        "December's network table",
        ("T1 fixed", "T1 proportional", "T2 fixed", "T2 proportional"),
        {
            "fluvius_antwerpen": (15.68, 0.0226, 83.22, 0.0091),
            "fluvius_halle_vilvoorde": (17.59, 0.0250, 93.38, 0.0098),
            "fluvius_imewo": (18.61, 0.0263, 98.81, 0.0102),
            "fluvius_kempen": (16.17, 0.0227, 85.83, 0.0088),
            "fluvius_limburg": (14.59, 0.0224, 77.46, 0.0098),
            "fluvius_midden_vlaanderen": (16.33, 0.0232, 86.71, 0.0091),
            "fluvius_west": (19.03, 0.0269, 101.02, 0.0105),
            "fluvius_zenne_dijle": (18.40, 0.0260, 97.72, 0.0102),
            "ores": (31.91, 0.0429, 140.93, 0.0221),
            "resa": (34.59, 0.0464, 122.05, 0.0253),
        },
    ),
    **_january(
        "octaplus",
        "December's data management fee",
        ("metering",),
        dict.fromkeys(FLUVIUS_KEYS, (18.92,)),
    ),
    **_january(
        "octaplus",
        "December's transport",
        ("transport",),
        dict.fromkeys((*FLUVIUS_KEYS, "ores", "resa"), (0.00165,)),
    ),
}


# DSO rows whose T2 a card is documented to misprint, by supplier and DSO:
# the day the allowance lapses, and why. The parser drops a T2 whose rate
# is not below T1's, and the household above 5 000 kWh there gets a pricing
# error rather than a bill.
_KNOWN_MISSING_T2: dict[tuple[str, str], tuple[date, str]] = {
    ("dots", "fluvius_limburg"): (_TARIFF_YEAR_END, "its T1 term printed as T2"),
}

# A figure that moved far from the same contract's card of the month before
# (month_jump), read right on both cards: the supplier changed it. Keyed on
# (contract, region, field, before, after), seven decimals, so another move
# of the same figure is news again; each lapses with the month after the
# card's, when the card is no longer the newest compared.
_KNOWN_JUMPS: dict[tuple[str, str, str, float, float], tuple[date, str]] = {
    ("octaplus_basiconline", region, "energy.fee", 40.0, 10.0): (
        date(2027, 1, 1),
        "the December 2026 card prints a fixed fee of 10,00 EUR a year",
    )
    for region in (REGION_FLANDERS, REGION_WALLONIA)
}


def _allowed(until: date, month: str) -> bool:
    """Whether an allowance lapsing on ``until`` covers a card compared in
    ``month`` (:func:`_figure_month`), which a month that does not read
    never is."""
    parsed = label_month(month)
    return parsed is not None and date(parsed[0], parsed[1], 1) < until


def _tiers(label: str, ex: SupplierExtractor, snapshot: SupplierSnapshot, today: date) -> Check:
    """Whether every DSO row of a residential card prices T2, the tier of
    most households: a row without it leaves every one of them there
    unpriced, and gives the fleet no figure to compare. T3 is not asked of
    a row, since many cards print none; the terms a card does print are
    compared across the fleet like the others (:func:`figures`)."""
    name = f"{label}: T2 rows"
    if snapshot.taxes.vat_rate != 0.0:
        return Check(name, "ok", "a professional card")
    missing = sorted(dso for dso, overlay in snapshot.dsos.items() if TIER_T2 not in overlay.tiers)
    if not missing:
        return Check(name, "ok")
    month = _figure_month(snapshot, today)
    known = {
        dso: _KNOWN_MISSING_T2[(ex.id, dso)][1]
        for dso in missing
        if (ex.id, dso) in _KNOWN_MISSING_T2 and _allowed(_KNOWN_MISSING_T2[(ex.id, dso)][0], month)
    }
    detail = "; ".join(
        f"{dso}: {known[dso]}" if dso in known else f"{dso}: no T2 term read" for dso in missing
    )
    return Check(name, "notice" if len(known) == len(missing) else "fail", detail)


@dataclass(frozen=True)
class Figure:
    """One regulated figure as one card prints it.

    ``scope`` is what the figure belongs to: a DSO key for the network terms,
    "federal" for the excise and the energy contribution, the region for a
    regional levy.
    """

    month: str
    scope: str
    name: str
    unit: str
    value: float
    supplier: str
    voter: str
    card: str


def voter(ex: SupplierExtractor) -> str:
    """Whom a card's figures count for: the module that reads it.

    Several brands can sell on one platform's card template, read by one
    module (six on Energy Together's): their cards are one reading of the
    regulated figures printed six times, and counted six times they would
    outvote every other supplier on whatever that template gets wrong.
    """
    fetch: Any = ex.fetch
    while isinstance(fetch, functools.partial):
        fetch = fetch.func
    return str(getattr(fetch, "__module__", ex.id))


def _figure_month(snapshot: SupplierSnapshot, today: date) -> str:
    """The month a card's figures are compared in: the one it is labelled
    for, or the run's month for a card with no end date whose own month a
    dated card would be stale for (:func:`_behind`).

    Such a card is the one in force today, so the cards of today's month are
    what it is held against. Under its own label, in a month the supplier
    did not reissue it, it had no other card to be compared with and was
    not checked at all. In the first days of a month it stays with the cards
    of the month before, which the suppliers publishing late still print,
    and one labelled for a month to come stays there, as a dated card does.
    """
    month = label_month(snapshot.publication_label)
    if snapshot.valid_until is None and month is not None and _behind(month, today):
        return f"{today:%Y-%m}"
    return snapshot.publication_label


def figures(card: Card, today: date) -> Iterator[Figure]:
    """Every regulated figure the card prints, filed under the month it is
    compared in on a run of ``today`` (:func:`_figure_month`).

    A card priced excluding VAT (a professional one) is on another basis, and
    on another excise scale, so it is left out rather than converted. So is
    the social tariff's: its network part is the CREG's, not any operator's,
    and its levies are the protected customer's.
    """
    snapshot = card.snapshot
    if (
        snapshot.taxes.vat_rate != 0.0
        or snapshot.supplier == SUPPLIER_SOCIAL
        or label_month(snapshot.publication_label) is None
    ):
        return
    rows: list[tuple[str, str, str, float]] = []
    for dso, overlay in snapshot.dsos.items():
        for tier in (TIER_T1, TIER_T2, TIER_T3):
            terms = overlay.tiers.get(tier)
            if terms is not None:
                rows.append((dso, f"{tier.upper()} fixed", "EUR/year", terms.fixed_per_year))
                rows.append((dso, f"{tier.upper()} proportional", "EUR/kWh", terms.proportional))
        rows.append((dso, "transport", "EUR/kWh", overlay.transport))
        rows.append((dso, "metering", "EUR/year", overlay.metering_per_year))
    taxes = snapshot.taxes
    # A card printing one excise rate holds one open band, which then stands
    # for both slices; one printing no gas excise holds none.
    if taxes.excise_bands:
        rows.append(("federal", _EXCISE_LOW, "EUR/kWh", taxes.excise_bands[0][1]))
        rows.append(("federal", _EXCISE_HIGH, "EUR/kWh", taxes.excise_bands[-1][1]))
    rows.append(("federal", _CONTRIBUTION, "EUR/kWh", taxes.energy_contribution))
    if taxes.card_vat_rate is not None:
        # The rate the card states for its customers: the law's figures and
        # the formulas printed excluding VAT are put on 6 % on every card
        # that states none.
        rows.append(("federal", _VAT, "rate", taxes.card_vat_rate))
    if card.region == REGION_WALLONIA:
        rows.append((REGION_WALLONIA, _CONNECTION_FEE, "EUR/kWh", taxes.connection_fee))
    if card.region == REGION_BRUSSELS:
        for caliber, amount in (taxes.osp_by_caliber or {}).items():
            rows.append((REGION_BRUSSELS, f"levy {caliber}", "EUR/year", amount))
    month = _figure_month(snapshot, today)
    for scope, name, unit, value in rows:
        yield Figure(
            month=month,
            scope=scope,
            name=name,
            unit=unit,
            value=value,
            supplier=card.extractor.id,
            voter=voter(card.extractor),
            card=f"{card.contract}/{card.region}",
        )


# The coarsest digit a card prints a regulated figure to: the second decimal
# of a c EUR/kWh and of a euro a year. A figure read back coarser than that
# lost its trailing zeros, not its digits: EnergyVision's "2,20" reads as
# 0.022, and taken at face value it would agree with Bolt's 2,115 and hide it.
_COARSEST = {"EUR/kWh": 1e-4, "EUR/year": 1e-2, "rate": 1e-4}


def _step(value: float, unit: str) -> float:
    """One unit of the last digit ``value`` carries. The cards print the
    regulators' figures to as few as two decimals, and a card rounding or
    truncating a figure is still printing that figure. Zero is exact."""
    if value == 0.0:
        return 0.0
    for places in range(12):
        if abs(round(value, places) - value) < 1e-12:
            return min(10.0**-places, _COARSEST[unit])
    return 1e-12


def shown(value: float, unit: str) -> str:
    """A figure the way the cards print it: per kWh in c EUR, per year in EUR."""
    if unit == "EUR/kWh":
        return f"{round(value * 100, 7):.10g} c EUR/kWh"
    if unit == "rate":
        return f"{round(value * 100, 5):.10g} %"
    return f"{round(value, 5):.10g} {unit}"


def agree(a: float, b: float, unit: str) -> bool:
    """Whether two printed figures are the same figure: they differ by no
    more than one unit of the last digit the less precise one carries."""
    return abs(a - b) <= max(_step(a, unit), _step(b, unit)) + 1e-12


def _law_figure(name: str, month: str) -> float | None:
    """What the integration bills ``month`` on for the figure ``name``, as a
    residential card prints it: the excise of a slice and the energy
    contribution including VAT, the VAT exempt Walloon connection fee, and
    the residential VAT rate it puts a figure printed excluding VAT on where
    a card states none: the month's in the card archive's VAT table, as held
    (check_vat_table). None when it bills the card's."""
    parsed = label_month(month)
    if parsed is None:
        return None
    first = date(parsed[0], parsed[1], 1)
    rate = residential_vat(first)
    if name == _VAT:
        return rate
    if name == _CONNECTION_FEE:
        return WALLOON_CONNECTION_FEE if parsed >= WALLOON_CONNECTION_FEE_KNOWN_FROM else None
    if name == _CONTRIBUTION:
        contribution = law_contribution(first)
        return None if contribution is None else contribution * (1 + rate)
    slice_ = _EXCISE_SLICES.get(name)
    if slice_ is None:
        return None
    rates = law_excise(first)
    return None if rates is None else rates[slice_] * (1 + rate)


def _billed_from_law(name: str, month: str) -> bool:
    # A card stating another VAT rate Belgium levies is billed on it.
    return name != _VAT and _law_figure(name, month) is not None


def _sheet_fee(figure: Figure) -> float | None:
    """The data management fee including VAT a Fluvius row of a card is
    billed when it prints none, from the year's tariff sheet on the month's
    residential rate, or None for any other figure and a year whose sheet
    was not read."""
    parsed = label_month(figure.month)
    if figure.name != "metering" or figure.scope not in FLUVIUS_KEYS or parsed is None:
        return None
    fee = fluvius.data_management_fee(parsed[0])
    return None if fee is None else fee * (1 + residential_vat(date(parsed[0], parsed[1], 1)))


def _filled_from_regulation(figure: Figure) -> bool:
    """A Fluvius row that prints no data management fee, in a year whose
    tariff sheet was read: the integration bills the sheet's fee
    (providers/_resolve.py), so the card is wrong but nobody is billed on it."""
    return figure.value == 0.0 and _sheet_fee(figure) is not None


def _awaits_sheet(figure: Figure) -> bool:
    """A Fluvius row that prints no data management fee: billed the year's
    fee off the tariff sheet once the integration has read it."""
    return figure.name == "metering" and figure.scope in FLUVIUS_KEYS and figure.value == 0.0


def _billed(first: Figure) -> tuple[float, str] | None:
    """What the integration bills for ``first``'s figure and month whatever
    the card prints, and where that comes from, or None."""
    law = _law_figure(first.name, first.month)
    if law is not None:
        return law, "the law"
    fee = _sheet_fee(first)
    return None if fee is None else (fee, "the Fluvius sheet")


def _known_error(figure: Figure) -> str | None:
    """Why a figure the provider notes document as the card's error is
    allowed for the month it is compared in, or None."""
    known = _KNOWN_CARD_ERRORS.get((figure.supplier, figure.scope, figure.name))
    if (
        known is None
        or not _allowed(known[1], figure.month)
        or not agree(figure.value, known[0], figure.unit)
    ):
        return None
    return known[2]


def _departures(group: list[Figure], sheet_unread: bool) -> Iterator[Check]:
    """The cards of one figure, month and scope that depart from the rest.

    The consensus comes in two steps. First the figures most voters agree
    with. Then, among them, the one the fleet prints: the figure most voters
    print as it is or to fewer digits, taken among those two voters print as
    they are where there are any, the most precise one among equals so the
    report shows the regulator's digits. A figure printed to fewer digits
    agrees with finer ones on both sides of it ("0,99" with 0,9891 and with
    a stale 0,9864 alike), so it is the consensus only where no finer one is
    shared, and one voter's own digits (EBEM's 0,105764 for the law's
    0,1057668 the others round) are not the consensus over the others'. A
    consensus printed to fewer digits than figures it agrees with that
    disagree with each other cannot tell which is right. That, and a
    disagreement with no majority, is reported as a notice: two voters
    against two is not a verdict on either. While the Fluvius sheet could not
    be fetched (``sheet_unread``), a Fluvius row printing no fee is transient:
    that says nothing about the card.
    """
    first = group[0]
    unit = first.unit
    what = f"{first.scope} {first.name} for {first.month}"
    values, support, cluster, best = _fleet_figure(group)
    billed = _billed(first)
    if (
        billed is not None
        and len(support[best]) >= 2
        and not agree(best, billed[0], unit)
        and len(support[best]) > len({f.voter for f in group if agree(f.value, billed[0], unit)})
    ):
        # Most of the fleet prints another figure than the one billed: the
        # law or the sheet changed and was misread or not followed, or a
        # figure typed in const.py is wrong. Every residential month is
        # billed on it.
        yield Check(
            f"{first.scope}: {first.name} for {first.month} against {billed[1]}",
            "fail",
            f"{', '.join(sorted({f.supplier for f in group if agree(f.value, best, unit)}))} "
            f"print {shown(best, unit)} where the integration bills {shown(billed[0], unit)}",
        )
    elif billed is not None and agree(best, billed[0], unit):
        # A consensus printed to fewer digits agrees with a stale figure
        # too: a finer one it agrees with that the billed figure does not is
        # the one comparison left, made by too few voters for a verdict.
        for v in cluster:
            if _step(v, unit) < _step(best, unit) and not agree(v, billed[0], unit):
                yield Check(
                    f"{first.scope}: {first.name} for {first.month} against {billed[1]}",
                    "notice",
                    f"{', '.join(sorted({f.supplier for f in group if f.value == v}))} "
                    f"print {shown(v, unit)} where the integration bills "
                    f"{shown(billed[0], unit)}; the others print fewer digits",
                )
    if all(agree(f.value, best, unit) for f in group) and not _split(values, best, unit):
        return
    agreeing = sorted({f.supplier for f in group if agree(f.value, best, unit)})
    if _no_majority(values, support, best, unit):
        printed = "; ".join(
            f"{shown(v, unit)} on {', '.join(sorted({f.supplier for f in group if f.value == v}))}"
            for v in sorted({f.value for f in group})
        )
        yield Check(f"fleet: {what}", "notice", f"no majority: {printed}")
        return
    from_law = _billed_from_law(first.name, first.month)
    departing: dict[str, list[Figure]] = {}
    for f in group:
        if not agree(f.value, best, unit):
            departing.setdefault(f.supplier, []).append(f)
    for supplier, printed_by in sorted(departing.items()):
        printed = "; ".join(
            f"{shown(v, unit)} on {', '.join(sorted(f.card for f in printed_by if f.value == v))}"
            for v in sorted({f.value for f in printed_by})
        )
        detail = f"prints {printed} where {', '.join(agreeing)} print {shown(best, unit)}"
        status: Status = "fail"
        if from_law:
            status, detail = "notice", detail + "; billed from the law for this month"
        elif all(_filled_from_regulation(f) for f in printed_by):
            status, detail = "notice", detail + "; billed the regulated fee for this month"
        elif sheet_unread and all(_awaits_sheet(f) for f in printed_by):
            status, detail = "transient", detail + "; the Fluvius sheet could not be fetched"
        elif None not in (reasons := {_known_error(f) for f in printed_by}):
            why = "; ".join(sorted(reason for reason in reasons if reason))
            status, detail = (
                "notice",
                detail + f"; a known card error ({why}), see docs/providers/{supplier}.md",
            )
        yield Check(f"{supplier}: {what}", status, detail)


def _fleet_figure(
    group: list[Figure],
) -> tuple[list[float], dict[float, set[str]], list[float], float]:
    """The figures ``group`` votes on, the voters agreeing with each, the ones
    agreeing with the most voters and, among them, the one the fleet prints
    (:func:`_departures` says how it is settled). A known card error has no
    vote: three cards adding one supplement to RESA's rate outvoted the two
    printing the grid's. Where every card prints one, they all have."""
    group = [f for f in group if _known_error(f) is None] or group
    unit = group[0].unit
    values = sorted({f.value for f in group})
    support = {v: {f.voter for f in group if agree(f.value, v, unit)} for v in values}
    top = max(values, key=lambda v: (len(support[v]), -_step(v, unit), v))
    cluster = [v for v in values if agree(v, top, unit)]
    printed_as = {
        v: {
            f.voter
            for f in group
            if f.value == v or (_step(f.value, unit) > _step(v, unit) and agree(f.value, v, unit))
        }
        for v in cluster
    }
    shared = [v for v in cluster if len({f.voter for f in group if f.value == v}) >= 2]
    best = max(shared or cluster, key=lambda v: (len(printed_as[v]), -_step(v, unit), v))
    return values, support, cluster, best


def _split(values: list[float], best: float, unit: str) -> bool:
    """Whether finer figures the consensus agrees with disagree with each
    other: printed to fewer digits, it cannot tell which one is right."""
    finer = [v for v in values if _step(v, unit) < _step(best, unit) and agree(v, best, unit)]
    return any(not agree(a, b, unit) for a, b in itertools.combinations(finer, 2))


def _no_majority(
    values: list[float], support: dict[float, set[str]], best: float, unit: str
) -> bool:
    """Whether the fleet's figure is no verdict: split, printed by fewer
    than two voters, or matched by as many on another figure."""
    rivals = [v for v in values if not agree(v, best, unit)]
    return (
        _split(values, best, unit)
        or len(support[best]) < 2
        or any(len(support[v]) >= len(support[best]) for v in rivals)
    )


def consensus(
    cards: Iterable[Card], today: date | None = None, *, sheet_unread: bool = False
) -> list[Check]:
    """Every card that departs from what the fleet prints, figure by figure,
    among the cards of the same month. ``today``, Brussels's by default,
    gives the month a card with no end date is compared in, and the known
    card errors lapse on the month a card is compared in; ``sheet_unread``
    says a Fluvius sheet the run reads could not be fetched."""
    today = today or datetime.now(BRUSSELS).date()
    groups: dict[tuple[str, str, str], list[Figure]] = {}
    for card in cards:
        for figure in figures(card, today):
            groups.setdefault((figure.month, figure.scope, figure.name), []).append(figure)
    checks: list[Check] = []
    for key in sorted(groups):
        checks.extend(_departures(groups[key], sheet_unread))
    return checks


async def check_fleet(
    session: aiohttp.ClientSession,
    extractors: Iterable[SupplierExtractor],
    today: date,
    *,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    sheet_unread: bool = False,
    sheets: Mapping[str, tuple[str, SheetNetwork]] | None = None,
    archive: Path | None = None,
) -> list[Check]:
    """Every check of the run, in report order, the fleet held against the
    network ``sheets`` read before it (:func:`read_network_sheets`) and
    against the rows of the card ``archive``'s checkout, where one is given.

    The suppliers are checked side by side and each one's cards in turn,
    which keeps the load on any one site what an installation puts on it.
    One text memo spans the run, so a listing page several products share is
    downloaded once.
    """
    registry = tuple(extractors)
    wanted: dict[str, list[tuple[str, str]]] = {}
    for ex, contract, region in targets(registry, today):
        wanted.setdefault(ex.id, []).append((contract, region))
    checked = [ex for ex in registry if ex.id in wanted]
    with memoise_text_fetches({}):
        parts = await asyncio.gather(
            *(_check_supplier(session, ex, wanted[ex.id], today, sleep) for ex in checked)
        )
    checks = [check for part, _cards, _table in parts for check in part]
    fleet = [card for _part, cards, _table in parts for card in cards]
    tables = [(ex, table) for ex, (_part, _cards, table) in zip(checked, parts, strict=True)]
    checks.extend(against_same_index(tables, today))
    checks.extend(consensus(fleet, today, sheet_unread=sheet_unread))
    checks.extend(against_sheets(fleet, sheets or {}, today))
    checks.extend(against_month_before(fleet, archive))
    checks.extend(month_jumps(archive, today))
    # EnergyVision's listing shows the card its document index gives, which
    # the integration reads too but dates by upload for a past day.
    checks.extend(
        Check(label, status, detail)
        for label, status, detail in await energyvision_listing.against_listing(
            session, fleet, today
        )
    )
    return checks


async def check_excise_law(
    session: aiohttp.ClientSession,
    *,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> Check:
    """Article 419 read from Justel, as the integration reads it, and held
    for the fleet's excise to be measured against: run before the fleet."""
    label = "federal: gas excise law"
    try:
        page = await fetch_with_retry(
            functools.partial(fetch_text, session, EXCISE_LAW_URL, timeout=30), sleep=sleep
        )
        excise_law.hold(excise_law.parse(page))
        excise_law.hold_protected(excise_law.parse_protected(page))
        excise_law.hold_contribution(excise_law.parse_contribution(page))
    except Exception as err:  # reported like a card
        return _failure(label, err)
    return Check(label, "ok")


async def check_excise_tariff(
    session: aiohttp.ClientSession,
    *,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> Check:
    """FPS Finance's excise tariff read as the integration reads it, and held
    for the fleet's excise to be measured against: run before the fleet. It
    gives the quarters the notices of art. 420 set, which Justel does not."""
    label = "federal: gas excise tariff"
    try:
        periods, protected, contribution = await fetch_with_retry(
            functools.partial(tarbel.fetch_tariff, session), sleep=sleep
        )
        tarbel.hold(periods)
        if not protected:
            raise tarbel.TarbelError("no protected customer rate read")
        tarbel.hold_protected(protected)
        if not contribution:
            raise tarbel.TarbelError("no energy contribution read")
        tarbel.hold_contribution(contribution)
    except Exception as err:  # reported like a card
        return _failure(label, err)
    return Check(label, "ok")


def check_protected_excise(today: date, *, law_read: bool, tariff_read: bool) -> Check | None:
    """The protected customer's excise the social tariff bills this month,
    Justel's against FPS Finance's tariff: no card prints it, so no fleet
    can measure it. Both read and listing the month, they must agree; both
    read and neither listing it, the social tariff prices nothing. None
    while a source that failed leaves nothing to compare, its own check
    being the failure."""
    label = f"federal: protected excise for {today:%Y-%m}"
    law = excise_law.protected_excise_for(today) if law_read else None
    listed = tarbel.protected_excise_for(today) if tariff_read else None
    rate = law if law is not None else listed
    if rate is None:
        if not (law_read and tariff_read):
            return None
        return Check(label, "fail", "neither the law nor FPS Finance's tariff gives one")
    if law is not None and listed is not None and abs(law - listed) > 1e-9:
        return Check(
            label,
            "fail",
            f"the law gives {shown(law, 'EUR/kWh')} where FPS Finance's tariff gives "
            f"{shown(listed, 'EUR/kWh')}, excluding VAT",
        )
    return Check(label, "ok", f"{shown(rate, 'EUR/kWh')} excluding VAT")


def _rates(value: float | tuple[float, ...] | None) -> tuple[float, ...] | None:
    return (value,) if isinstance(value, float) else value


def check_law_against_tariff(today: date, *, law_read: bool, tariff_read: bool) -> list[Check]:
    """The household excise and the energy contribution, Justel's against
    FPS Finance's tariff, in every month around this one that both give.
    The integration bills the tariff first, and the fleet is measured
    against what it bills, so a misread of the law would only show once the
    tariff stops listing a month and the law is billed: where both give a
    month, they must agree. A month only one gives cannot be compared, and
    nothing is while a source that failed leaves nothing to compare, its own
    check being the failure."""
    if not (law_read and tariff_read):
        return []
    now = today.year * 12 + today.month - 1
    months = [
        date(index // 12, index % 12 + 1, 1)
        for index in range(now - _LAW_AGAINST_TARIFF_MONTHS, now + _LAW_AGAINST_TARIFF_MONTHS + 1)
    ]
    sources: tuple[tuple[str, Callable[[date], Any], Callable[[date], Any]], ...] = (
        ("household excise", excise_law.excise_for, tarbel.excise_for),
        ("energy contribution", excise_law.contribution_for, tarbel.contribution_for),
    )
    checks = []
    for what, by_law, by_tariff in sources:
        label = f"federal: {what}, the law against FPS Finance's tariff"
        both = []
        for month in months:
            law = _rates(by_law(month))
            listed = _rates(by_tariff(month))
            if law is not None and listed is not None:
                both.append((month, law, listed))
        apart = [
            (month, law, listed)
            for month, law, listed in both
            if any(abs(a - b) > 1e-9 for a, b in zip(law, listed, strict=True))
        ]
        if apart:
            month, law, listed = apart[0]
            more = f", and {len(apart) - 1} months after" if len(apart) > 1 else ""
            checks.append(
                Check(
                    label,
                    "fail",
                    f"{month:%Y-%m}: the law gives "
                    f"{' and '.join(shown(r, 'EUR/kWh') for r in law)} where FPS Finance's "
                    f"tariff gives {' and '.join(shown(r, 'EUR/kWh') for r in listed)}, "
                    f"excluding VAT{more}",
                )
            )
        elif both:
            checks.append(Check(label, "ok", f"{both[0][0]:%Y-%m} to {both[-1][0]:%Y-%m}"))
        else:
            checks.append(Check(label, "notice", "no month both give"))
    return checks


def check_vat_table(texts: Path | None) -> Check:
    """The card archive's VAT table, read from its checkout and held for the
    fleet to be measured against the month's rate, as an installation
    bills it: run before the fleet. Without a checkout or a table the
    figures are measured on const.py's rate, as an installation that has
    read none bills them, which is a notice. A table that does not read
    fails, since every installation then keeps the table it held."""
    label = "archive: VAT table"
    path = None if texts is None else texts / "vat.json"
    if path is None or not path.is_file():
        return Check(
            label, "notice", f"no table to read, measured on {shown(VAT_RATE_REDUCED, 'rate')}"
        )
    try:
        table = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(table, Mapping) or "residential" not in table:
            raise ValueError("no residential rates")
    except (OSError, ValueError) as err:
        return Check(label, "fail", f"{path.name}: {err}")
    vat_rates.hold(table)
    return Check(label, "ok")


def _sheet_years(today: date) -> list[int]:
    """The years whose Fluvius tariff sheet a run measures cards on: this
    one, and the one before while its December card is still accepted
    (:func:`_behind`). A card leaving the fee out is billed its own year's."""
    return [today.year] if _behind((today.year - 1, 12), today) else [today.year, today.year - 1]


async def check_fluvius_sheet(
    session: aiohttp.ClientSession,
    year: int,
    *,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> Check:
    """``year``'s Fluvius gas tariff sheet read as the integration reads
    it, and held for the fleet's Fluvius fees to be measured against: run
    before the fleet. A year Fluvius lists no sheet for, or a sheet that no
    longer gives the fee, fails: the fee a Flemish card leaves out is then
    left out of the bill too."""
    label = f"fluvius: {year} gas tariff sheet"
    try:
        fee = await fetch_with_retry(
            functools.partial(fluvius.fetch_fee, session, year), sleep=sleep
        )
    except Exception as err:  # reported like a card
        return _failure(label, err)
    if fee is None:
        return Check(label, "fail", "the sheet listed gives no yearly-read data management fee")
    fluvius.hold(year, fee)
    return Check(label, "ok")


# The figures of a DSO's network a sheet gives (providers/base.SheetNetwork),
# by the name the fleet's figures carry, and their unit.
_SHEET_FIGURES: dict[str, tuple[str, str]] = {
    "T1 fixed": ("t1_fixed", "EUR/year"),
    "T1 proportional": ("t1_proportional", "EUR/kWh"),
    "T2 fixed": ("t2_fixed", "EUR/year"),
    "T2 proportional": ("t2_proportional", "EUR/kWh"),
    "metering": ("metering_per_year", "EUR/year"),
}


async def read_network_sheets(
    session: aiohttp.ClientSession,
    today: date,
    *,
    year: int | None = None,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> tuple[dict[str, tuple[str, SheetNetwork]], list[Check]]:
    """This year's sheet of every DSO, as a custom entry taking its network
    from it reads it: each Fluvius area's, Brugel's and ORES's and RESA's
    CWaPE grid valid today, held by DSO key with the regulator's name, and a
    row per regulator. A sheet not listed or that does not read fails, since
    such an entry then bills the figures typed into it; a site that did not
    answer is transient. ``year`` reads another year's, the grid valid on
    its 1 January."""
    year = today.year if year is None else year
    valid = today if year == today.year else date(year, 1, 1)
    sheets: dict[str, tuple[str, SheetNetwork]] = {}
    problems: dict[str, list[Check]] = {"fluvius": [], "brugel": [], "cwape": []}

    async def read(regulator: str, dso: str, fetch: Callable[[], Awaitable[Any]]) -> Any:
        try:
            return await fetch_with_retry(fetch, sleep=sleep)
        except Exception as err:  # reported like a card
            problems[regulator].append(_failure(dso, err))
            return None

    for dso, area in sorted(fluvius._AREA_SLUGS.items()):
        terms = await read(
            "fluvius", dso, functools.partial(fluvius.read_area_network, session, year, area)
        )
        if terms is not None:
            sheets[dso] = ("fluvius", terms)
        elif not any(check.label == dso for check in problems["fluvius"]):
            problems["fluvius"].append(Check(dso, "fail", "listed and not read"))
    brussels = await read(
        "brugel", "sibelga", functools.partial(brugel.read_network, session, year)
    )
    for dso in sorted(BRUSSELS_DSO_KEYS):
        if brussels is not None:
            sheets[dso] = ("brugel", brussels)
        elif not problems["brugel"]:
            problems["brugel"].append(Check(dso, "fail", "does not read"))
    documents = await read("cwape", "listing", functools.partial(cwape.read_listing, session))
    for dso in sorted(cwape._OPERATORS) if documents is not None else ():
        grids = await read(
            "cwape", dso, functools.partial(cwape.read_grids, session, documents, year, dso)
        )
        grid = None if grids is None else cwape.valid_on(grids, valid)
        if grid is not None:
            sheets[dso] = ("cwape", grid.network)
        elif grids is not None:
            problems["cwape"].append(Check(dso, "fail", "no grid listed or read"))
    labels = {
        "fluvius": f"fluvius: {year} gas network sheets",
        "brugel": f"brugel: {year} gas network sheet",
        "cwape": f"cwape: {year} gas network grids",
    }
    checks: list[Check] = []
    for regulator, found in problems.items():
        failed = [c for c in found if c.status == "fail"]
        status: Status = "fail" if failed else "transient" if found else "ok"
        detail = "; ".join(f"{c.label}: {c.detail}" for c in found)
        if failed:
            detail += "; a custom entry taking its network from it bills the figures typed"
        checks.append(Check(labels[regulator], status, detail))
    return sheets, checks


# From this day of December, next year's sheets are read as the readers will
# read them on 1 January.
_NEXT_YEAR_FROM = (12, 15)


async def check_next_year_sheets(
    session: aiohttp.ClientSession,
    today: date,
    *,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> list[Check]:
    """From 15 December, next year's Fluvius fee sheet and every DSO's
    network sheet, read as the integration will read them on 1 January. A
    sheet the readers do not find is a notice, never filed: either it is not
    published yet, or it moved where the readers do not look, as Fluvius's
    and Brugel's 2027 sheets did, which would otherwise show only once the
    year has begun."""
    if (today.month, today.day) < _NEXT_YEAR_FROM:
        return []
    year = today.year + 1
    fee = await check_fluvius_sheet(session, year, sleep=sleep)
    _sheets, read = await read_network_sheets(session, today, year=year, sleep=sleep)
    return [
        replace(check, status="notice", detail=f"{check.detail}; next year's, not filed yet")
        if check.status == "fail"
        else check
        for check in (fee, *read)
    ]


async def check_atrias(
    session: aiohttp.ClientSession,
    *,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> Check:
    """The newest month of calorific values, read from Atrias as an entry
    converting on a reception station reads it: the key from Atrias's site,
    the month list and that month's file, through the client context the
    integration builds with the intermediates api.atrias.be does not send.
    A chain those do not verify fails (see certificate_refused)."""
    label = "atrias: calorific values"
    try:
        context = calorific.build_ssl_context()
        key = await fetch_with_retry(
            functools.partial(calorific.subscription_key, session), sleep=sleep
        )
        months = await fetch_with_retry(
            functools.partial(calorific.list_months, session, context, key), sleep=sleep
        )
        newest = max(months)
        values = await fetch_with_retry(
            functools.partial(calorific.fetch_month, session, context, key, months[newest]),
            sleep=sleep,
        )
    except Exception as err:  # reported like a card
        return _failure(label, err)
    return Check(label, "ok", f"{newest}: {len(values)} stations")


def against_sheets(
    cards: Iterable[Card],
    sheets: Mapping[str, tuple[str, SheetNetwork]],
    today: date,
) -> list[Check]:
    """Every figure of a sheet the fleet's cards of this year print
    otherwise, as a custom entry taking its network from the sheet is billed
    it: on the month's VAT, compared the way two cards are, against what most
    voters print. A figure the fleet has no majority on, or that its cards do
    not print, says nothing of the sheet."""
    groups: dict[tuple[str, str, str], list[Figure]] = {}
    for card in cards:
        for figure in figures(card, today):
            if figure.scope in sheets and figure.name in _SHEET_FIGURES:
                groups.setdefault((figure.month, figure.scope, figure.name), []).append(figure)
    checks: list[Check] = []
    for (month, dso, name), group in sorted(groups.items()):
        parsed = label_month(month)
        if parsed is None or parsed[0] != today.year:
            continue
        regulator, network = sheets[dso]
        attribute, unit = _SHEET_FIGURES[name]
        values, support, _cluster, best = _fleet_figure(group)
        if _no_majority(values, support, best, unit):
            continue
        billed = getattr(network, attribute) * (1 + residential_vat(date(*parsed, 1)))
        if agree(best, billed, unit):
            continue
        checks.append(
            Check(
                f"{regulator}: {dso} {name} for {month} against the sheet",
                "fail",
                f"the sheet gives {shown(billed, unit)} with VAT where "
                f"{', '.join(sorted({f.supplier for f in group if agree(f.value, best, unit)}))} "
                f"print {shown(best, unit)}; a custom entry taking its network from the sheet "
                "is billed the sheet's",
            )
        )
    return checks


# ---- the energy leg against the card of the month before --------------------

# What a unit read wrong multiplies a figure by: a fee a month taken for a
# fee a year, and a price or a formula's term in EUR/MWh, c EUR/kWh or
# EUR/kWh taken for another of the three.
_FEE_SLIPS: tuple[float, ...] = (12.0,)
_UNIT_SLIPS: tuple[float, ...] = (10.0, 100.0, 1000.0)
# How far from a slip a ratio may be and still be read as one: the figure
# can have moved on its own in the same month. From November 2023 to November
# 2026 no card of the archive moved its fee by more than 4 times or to less
# than 0,34 of the month before, its price by more than 1,74 or to less than
# 0,72, its base by more than 2,3 or to less than 0,51, and its factor by
# more than 3 %.
_SLIP_BAND = 1.5


def _month_before(month: tuple[int, int]) -> str:
    year, number = month
    return f"{year - (number == 1):04d}-{(number - 2) % 12 + 1:02d}"


def _slip(new: float, old: float, slips: tuple[float, ...]) -> float | None:
    """The slip ``new`` is off ``old`` by, either way, or None. A figure
    that is zero or changed sign has no ratio to read one from."""
    if new * old <= 0.0:
        return None
    ratio = max(new / old, old / new)
    return next((slip for slip in slips if slip / _SLIP_BAND <= ratio <= slip * _SLIP_BAND), None)


def _energy_leg(label: str, now: EnergyRates, then: EnergyRates, month: str) -> Check:
    """One card's energy leg against its own of ``month``, the month before.

    The fee is compared whatever the two cards are; a price, and a formula's
    terms, only between two cards of one kind, since a product that went
    from a fixed price to a formula has no earlier figure of its own.
    """
    pairs = [("fixed fee", "EUR/year", _FEE_SLIPS, now.yearly_fixed_fee, then.yearly_fixed_fee)]
    if type(now) is type(then):
        pairs.append(("price", "EUR/kWh", _UNIT_SLIPS, now.price, then.price))
    if isinstance(now, IndexedRates) and isinstance(then, IndexedRates):
        pairs.append(("factor", "EUR/kWh per EUR/MWh", _UNIT_SLIPS, now.factor, then.factor))
        pairs.append(("base", "EUR/kWh", _UNIT_SLIPS, now.base, then.base))
    slipped = [
        f"the {name} is {new:.6g} {unit} where the {month} card has {old:.6g}, "
        f"about {slip:g} times {'more' if abs(new) > abs(old) else 'less'}"
        for name, unit, slips, new, old in pairs
        if (slip := _slip(new, old, slips)) is not None
    ]
    if slipped:
        return Check(label, "fail", "; ".join(slipped) + ": a unit read wrong")
    if isinstance(now, IndexedRates) and isinstance(then, IndexedRates) and now.index != then.index:
        return Check(
            label, "notice", f"priced on {now.index} where the {month} card is on {then.index}"
        )
    return Check(label, "ok", month)


def against_month_before(cards: Iterable[Card], archive: Path | None) -> list[Check]:
    """Each card's energy leg against the same contract and region's row of
    the month before the card's, in the card archive's checkout.

    Nothing else looks at the energy leg: no two suppliers share a price, a
    fee or a formula, so the fleet has nothing to say of them, and
    TotalEnergies' gas card prints no index value its parser could work its
    price out from. A card has no row without a checkout, or where the
    archive holds none for that month, as for a product's first month. A row
    that does not read is a notice: the archive's to mend, and nothing was
    compared.
    """
    if archive is None:
        return []
    checks: list[Check] = []
    for card in cards:
        month = label_month(card.snapshot.publication_label)
        if month is None:
            continue
        before = _month_before(month)
        where = f"{card.extractor.id}/{card.contract}/{card.region}"
        path = archive / ROWS / where / f"{before}.json"
        if not path.is_file():
            continue
        label = f"{where}: energy leg against the month before"
        try:
            then = snapshot_from_json(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError) as err:
            checks.append(
                Check(label, "notice", f"the archive's {before} row does not read: {err}")
            )
            continue
        checks.append(_energy_leg(label, card.snapshot.energy, then.energy, before))
    return checks


def month_jumps(archive: Path | None, today: date) -> list[Check]:
    """Each contract and region's newest row against its row of the month
    before, every figure of the two (:mod:`month_jump`), in the card
    archive's checkout.

    The newest row is judged when it is of the running month, the one before
    (a card published in arrears or late) or the next (one published ahead);
    an older newest row is a withdrawn product, which would repeat its last
    move for good. A row that does not read is left out, as the archive's to
    mend. A jump is a failure for a person to read both cards, unless
    ``_KNOWN_JUMPS`` allows it.
    """
    if archive is None:
        return []
    running = (today.year, today.month)
    after = (today.year + (today.month == 12), today.month % 12 + 1)
    recent = {_month_before(running), f"{running[0]:04d}-{running[1]:02d}"}
    recent.add(f"{after[0]:04d}-{after[1]:02d}")
    checks: list[Check] = []
    for folder in sorted(p for p in (archive / ROWS).glob("*/*/*") if p.is_dir()):
        rows = sorted(folder.glob("????-??.json"))
        if len(rows) < 2 or rows[-1].stem not in recent:
            continue
        before, newest = rows[-2], rows[-1]
        month = label_month(newest.stem)
        if month is None or before.stem != _month_before(month):
            continue
        try:
            moved = month_jump.jumps(
                json.loads(before.read_text(encoding="utf-8")),
                json.loads(newest.read_text(encoding="utf-8")),
            )
        except (OSError, ValueError, AttributeError):
            continue
        supplier, contract, region = folder.parts[-3:]
        for jump in moved:
            # Seven decimals, as _KNOWN_JUMPS keys them, so an allowance can
            # be written from the report.
            was, now = round(jump.before, 7), round(jump.after, 7)
            label = f"{supplier}/{contract}/{region}: {jump.field} against the month before"
            detail = f"{was!r} on the {before.stem} card, {now!r} on the {newest.stem} card"
            known = _KNOWN_JUMPS.get((contract, region, jump.field, was, now))
            if known is not None and _allowed(known[0], newest.stem):
                checks.append(Check(label, "notice", f"{detail}: {known[1]}"))
            else:
                checks.append(Check(label, "fail", f"{detail}: a misread or the supplier's change"))
    return checks


def exit_code(checks: Iterable[Check]) -> int:
    statuses = {check.status for check in checks}
    if "fail" in statuses:
        return 1
    if "transient" in statuses:
        return 2
    return 0


def escape_stdout() -> None:
    """Have stdout print as an escape what strict UTF-8 refuses.

    A failure can quote its card, and pypdf reads a font map naming half a
    surrogate pair as just that. Printed to a strict stream it raised once
    the work was done: the archive's walk failed after its rows were
    written, and the live check exited as crashed and filed nothing."""
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="backslashreplace")


def render_fingerprint(checks: Iterable[Check]) -> str:
    """The failing labels, one per line and sorted: what the issue is filed on."""
    return "".join(
        f"{label}\n" for label in sorted({c.label for c in checks if c.status == "fail"})
    )


def _code_span(text: str) -> str:
    """``text`` as a code span for a table cell, or nothing when it is blank.

    A detail quotes what a supplier serves (an error about its card, an
    address the card finder read off its pages), a label can carry the
    month a card names itself for, as the card prints it, and the report is
    posted as an issue. Inside a code span GitHub renders no mention, link,
    image, issue reference or HTML. A backtick would close the span, so none
    is kept. A CR or LF would end the table row, and the runner splits the
    printed report on either, so what followed could start a workflow
    command. A pipe ends the cell even inside a span, so it keeps its escape.
    """
    flat = text.replace("`", "").replace("\r", " ").replace("\n", " ")
    if not flat.strip():
        return ""
    escaped = flat.replace("|", "\\|")
    return f"`{escaped}`"


def _table(lines: list[str], title: str, note: str | None, checks: list[Check]) -> None:
    if not checks:
        return
    lines += [f"## {title}", ""]
    if note:
        lines += [note, ""]
    lines += ["| Check | Detail |", "| --- | --- |"]
    for check in checks:
        lines.append(f"| {_code_span(check.label)} | {_code_span(check.detail)} |")
    lines.append("")


def render_report(checks: list[Check]) -> str:
    by_status: dict[str, list[Check]] = {"ok": [], "fail": [], "transient": [], "notice": []}
    for check in checks:
        by_status[check.status].append(check)
    lines = [
        f"# Live check: {len(by_status['ok'])} pass, {len(by_status['fail'])} fail, "
        f"{len(by_status['transient'])} transient, {len(by_status['notice'])} notices",
        "",
    ]
    _table(lines, "Failures", None, by_status["fail"])
    _table(
        lines,
        "Transient failures",
        "On every attempt the site did not answer, or sent a page that only "
        "reloads itself such as a bot check. That says nothing about the card, "
        "so they are reported and never filed.",
        by_status["transient"],
    )
    _table(
        lines,
        "Notices",
        "Figures the integration does not bill as printed, figures the cards "
        "disagree on with no majority to measure them against, cards published "
        "as page images the card archive has not read yet, index publications "
        "known to run late, index values that can still move, and formulas that "
        "moved to another index. Reported, never filed.",
        by_status["notice"],
    )
    lines += ["## All checks", ""]
    lines += [f"- [{'x' if c.status == 'ok' else ' '}] {c.label}" for c in checks]
    return "\n".join(lines) + "\n"


async def _render(
    _variant: str, _url: str, payload: bytes, renderer: Callable[[bytes], str]
) -> str:
    return str(await in_daemon_thread(renderer, payload))


async def _run(texts: Path | None, fingerprint: Path) -> int:
    today = datetime.now(BRUSSELS).date()
    cache = StoredTexts(texts) if texts is not None else None
    async with aiohttp.ClientSession() as session:
        with ExitStack() as hooks:
            # Every render goes through a hook that runs it in a daemon
            # thread, so one that never returns cannot hold the exit.
            hooks.enter_context(render_through(_render if cache is None else cache.render))
            checks = [await check_excise_law(session), await check_excise_tariff(session)]
            protected = check_protected_excise(
                today, law_read=checks[0].status == "ok", tariff_read=checks[1].status == "ok"
            )
            if protected is not None:
                checks.append(protected)
            checks += check_law_against_tariff(
                today, law_read=checks[0].status == "ok", tariff_read=checks[1].status == "ok"
            )
            checks.append(check_vat_table(texts))
            fee_sheets = [await check_fluvius_sheet(session, year) for year in _sheet_years(today)]
            checks += fee_sheets
            sheets, read = await read_network_sheets(session, today)
            checks += read
            checks += await check_next_year_sheets(session, today)
            checks.append(await check_atrias(session))
            checks += await check_fleet(
                session,
                all_extractors(),
                today,
                sheet_unread=any(sheet.unread for sheet in fee_sheets),
                sheets=sheets,
                archive=texts,
            )
            checks += await check_catalogs(session, all_extractors())
            # Report only, last: where a covered card failed to fetch or is
            # still the month before's, say where the supplier's own pages
            # put this month's card, if anywhere (scripts/card_finder.py).
            try:
                checks = await card_finder.annotate(checks, session, today)
            except Exception as err:
                print(f"card finder: {type(err).__name__}: {err}", file=sys.stderr)
    print(render_report(checks))
    if cache is not None:
        print(
            f"_{cache.served} of {cache.served + cache.rendered} cards were served "
            f"from the archive's texts; {cache.rendered} were rendered._"
        )
    # Escaped like the report: the issue job posts the labels and hashes the
    # file, so it has to be UTF-8 and the same bytes on every run.
    fingerprint.write_text(render_fingerprint(checks), encoding="utf-8", errors="backslashreplace")
    return exit_code(checks)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--texts",
        type=Path,
        default=None,
        metavar="DIR",
        help=(
            "the gas directory of a be_price_cards checkout; cards it holds are not "
            "rendered again, its VAT table is the one the fleet is measured on, and "
            "its rows are what each card's energy leg is held against"
        ),
    )
    parser.add_argument(
        "--fingerprint",
        type=Path,
        default=ROOT / "live_check_failures.txt",
        metavar="FILE",
        help="where to write the failing labels",
    )
    args = parser.parse_args()
    # The providers take the month off Home Assistant's clock, which an
    # installation sets to its own zone, and a Belgian one is in Brussels:
    # on UTC the 1st starts two hours late.
    dt_util.set_default_time_zone(BRUSSELS)
    escape_stdout()
    try:
        return asyncio.run(_run(args.texts, args.fingerprint))
    except Exception:
        # Not a card's failure but this script's, so it gets its own code and
        # the workflow fails the run instead of filing it against a supplier.
        traceback.print_exc()
        return 3


if __name__ == "__main__":
    sys.exit(main())
