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

"""Find the figures a card moved far from its own card of the month before.

A misread seldom lands near the figure it stands for: a value taken from
the next row or the wrong line is off by a factor, and it can still parse
and pass every bound. The card archive keeps each contract's card per
month, so each figure is held to the same contract's figure the month
before, and one that moved by more than a factor is shown to a person, who
decides whether the supplier changed it.

Only the comparison lives here; which rows are compared, and what is
allowed, is the live check's (``month_jumps``). Electricity's
scripts/month_jump.py, walking the lists a gas row keeps its tiers in and
watching its figures per kWh, which are in EUR.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

# A figure that moved by more than this factor, either way, is a jump.
FACTOR = 3.0

# And it has to move by at least this much, in its own unit, so a figure
# printed to the cent is not one when a supplier reprices it by a cent.
MIN_CHANGE = 0.01

# The same for a figure below 1, which on a gas card is one per kWh in EUR
# (the formula's factor and base, a tier's or transport's price): a few
# thousandths of a euro, which MIN_CHANGE would never see move.
MIN_CHANGE_SMALL = 0.0005

# What is no figure of the card, the row's schema, and what the law sets and
# the live check holds to the law and to every other card each month: the
# energy contribution, the excise and the VAT rates.
_NOT_JUDGED = re.compile(r"^schema$|^taxes\.(?:contribution|excise|vat_rate|card_vat_rate)(?:\.|$)")


@dataclass(frozen=True)
class Jump:
    """One figure of a card, as the month before's card and this one hold it."""

    field: str
    before: float
    after: float


def figures(row: Mapping[str, Any] | list[Any], prefix: str = "") -> Iterator[tuple[str, float]]:
    """Every number of an archive row, by its dotted path, a list's items by
    their place ("dsos.ores_namur.tiers.t1.1", a tier's price per kWh).

    Keys starting with ``_`` are the archive's own bookkeeping, and a flag is
    no figure, though Python counts a bool as an int.
    """
    items = row.items() if isinstance(row, Mapping) else enumerate(row)
    for key, value in items:
        if isinstance(key, str) and key.startswith("_"):
            continue
        path = f"{prefix}{key}"
        if isinstance(value, (Mapping, list)):
            yield from figures(value, f"{path}.")
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            yield path, float(value)


def jumps(before: object, after: object) -> list[Jump]:
    """The figures of ``after`` that moved far from ``before``.

    A figure is compared only where both cards hold it. It jumped when it
    changed by at least ``MIN_CHANGE``, or ``MIN_CHANGE_SMALL`` where both
    are below 1, and went to or from zero, changed sign, or moved by more
    than ``FACTOR``. A row that is no JSON object raises ValueError.
    """
    if not isinstance(before, Mapping) or not isinstance(after, Mapping):
        raise ValueError("an archive row is a JSON object")
    held = dict(figures(before))
    out: list[Jump] = []
    for field, now in figures(after):
        was = held.get(field)
        if was is None or _NOT_JUDGED.search(field):
            continue
        floor = MIN_CHANGE if max(abs(was), abs(now)) >= 1 else MIN_CHANGE_SMALL
        if abs(now - was) < floor:
            continue
        # A figure going to or from zero moved more than any factor.
        low, high = sorted((abs(was), abs(now)))
        if (was > 0) != (now > 0) or high > FACTOR * low:
            out.append(Jump(field, was, now))
    return out
