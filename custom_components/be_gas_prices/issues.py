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

"""The Repairs cards an entry raises and clears.

Each card is raised from the state the tick left behind and deleted as soon
as that state clears, so none outlives the problem it names.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from .bill_check import bill_checked
from .const import DOMAIN
from .gas_meter import recorder_loaded
from .markdown_text import escape_markdown

if TYPE_CHECKING:
    from .coordinator import GasCoordinator

# A site that did not answer is usually a passing outage the next tick
# recovers from, so the card saying so waits for this many in a row. A card
# the supplier answered with and that does not read, or no card at all, is
# raised at the first.
EXTRACTOR_ISSUE_THRESHOLD = 2

# From the 1st to the 5th of a month a card that is missing or does not
# parse raises no Repairs card while the entry still prices on a card, if
# its run of failures began that month. Suppliers are often late then and
# change their cards then, and the daily live check files such a failure
# on its next run, so a fix can be out before the 6th. A run that began
# earlier keeps its card, and an entry with no card raises it at once,
# since nothing prices it.
MONTH_START_HOLD_DAYS = 5

ISSUES = (
    "snapshot_stale",
    "extractor_unreachable",
    "extractor_failed",
    "extractor_card_missing",
    "extractor_unreadable",
    "extractor_unreadable_no_prices",
    "card_read_by_ocr",
    "meter_unit",
    "several_meters",
    "contract_withdrawn",
    "recorder_missing",
    "bill_lines_off",
)

# Their names up to 2026.12.15, before they took electricity's: a card
# raised under one is deleted at setup, and the first tick raises it again
# under its new name where it still holds.
OLD_NAMES = ("card_missing", "card_unreadable", "card_unreadable_no_prices")


def issue_id(entry_id: str, name: str) -> str:
    return f"{name}_{entry_id}"


def _sync(
    hass: HomeAssistant,
    entry_id: str,
    name: str,
    active: bool,
    placeholders: dict[str, str],
    *,
    fixable: bool = False,
) -> None:
    key = issue_id(entry_id, name)
    if not active:
        ir.async_delete_issue(hass, DOMAIN, key)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        key,
        is_fixable=fixable,
        severity=ir.IssueSeverity.WARNING,
        translation_key=name,
        translation_placeholders=placeholders,
        data={"entry_id": entry_id},
    )


def _held_at_month_start(coordinator: GasCoordinator) -> bool:
    since = coordinator.failing_since
    today = dt_util.now().date()
    return (
        coordinator.card_held
        and since is not None
        and since >= today.replace(day=1)
        and today.day <= MONTH_START_HOLD_DAYS
    )


def sync_issues(hass: HomeAssistant, coordinator: GasCoordinator) -> None:
    """Raise or clear every card of the coordinator's entry."""
    entry = coordinator.entry
    base = {"entry": entry.title, "supplier": coordinator.extractor.label}
    # The cards are markdown, and a fetch error quotes what the supplier's
    # server answered, which may have put a link or an image there.
    fetch_error = escape_markdown(coordinator.last_error or "-")
    stale = coordinator.snapshot_stale()
    _sync(
        hass,
        entry.entry_id,
        "snapshot_stale",
        stale,
        {**base, "error": fetch_error},
        fixable=True,
    )
    unreachable = coordinator.unreachable >= EXTRACTOR_ISSUE_THRESHOLD
    _sync(
        hass,
        entry.entry_id,
        "extractor_unreachable",
        unreachable,
        {**base, "error": fetch_error},
    )
    # While the site does not answer, the card of its last answer is left
    # as it was: deleting it there and raising it again once the site
    # answers would lose a user's choice to ignore it.
    if not unreachable:
        failed = (
            coordinator.failures > 0
            and not coordinator.card_unreadable
            and not _held_at_month_start(coordinator)
        )
        # No card at the address is a card not published yet, a product
        # withdrawn or a card moved, which a layout report fits none of.
        _sync(
            hass,
            entry.entry_id,
            "extractor_failed",
            failed and not coordinator.card_missing,
            {**base, "error": fetch_error},
        )
        _sync(
            hass,
            entry.entry_id,
            "extractor_card_missing",
            failed and coordinator.card_missing,
            {**base, "error": fetch_error},
        )
    # With no card held nothing prices the entry, which is the one thing
    # the user then needs to know.
    held = coordinator.card_held
    _sync(hass, entry.entry_id, "extractor_unreadable", coordinator.card_unreadable and held, base)
    _sync(
        hass,
        entry.entry_id,
        "extractor_unreadable_no_prices",
        coordinator.card_unreadable and not held,
        base,
    )
    _sync(
        hass,
        entry.entry_id,
        "contract_withdrawn",
        coordinator.withdrawn,
        {
            **base,
            "contract": coordinator.extractor.contract_label(coordinator.contract)
            or coordinator.contract,
        },
    )
    # The card cannot be read here either way, but while the archive's OCR
    # reading prices the entry, that is what the user needs to know.
    _sync(hass, entry.entry_id, "card_read_by_ocr", coordinator.card_read_by_ocr, base)
    if (
        not coordinator.meter_reads_pending
        and coordinator.meter_count is not None
        and (coordinator.meter_error or hass.state is CoreState.running)
    ):
        # Setup's own tick reads no meter and says nothing of it, nor does
        # one still waiting for the energy manager, and a meter found with
        # no fault before Home Assistant has started may be one whose
        # integration is still to come (no_statistics_cause): deleting the card there
        # and creating it again once the meter is read would lose a user's
        # choice to ignore it.
        _sync(
            hass,
            entry.entry_id,
            "meter_unit",
            bool(coordinator.meter_error),
            # Quotes the unit another integration gave the meter, or the
            # recorder's own error.
            {**base, "error": escape_markdown(coordinator.meter_error or "-")},
        )
    # Every cost is priced from the meter's history the recorder keeps, so
    # without it they stay unknown for good, which reads like a frozen
    # sensor unless something says why.
    _sync(hass, entry.entry_id, "recorder_missing", not recorder_loaded(hass), base)
    if coordinator.meter_count is not None:
        # Left alone by a tick that failed before it looked for the meter,
        # like the meter card above.
        _sync(
            hass,
            entry.entry_id,
            "several_meters",
            coordinator.meter_count > 1,
            {**base, "count": str(coordinator.meter_count)},
        )
    # Lines of the Eneco bill billed at a rate other than the one priced
    # here, by more than the printing of the two explains (bill_check.py).
    # Left alone while the bill's sensor shows no bill, as before the Eneco
    # integration has set up: deleting the card there and raising it again
    # moments later would lose a choice to ignore it. A sensor gone from the
    # entity registry shows no bill again, and its card goes.
    check = coordinator.bill_check
    bill = bill_checked(entry.data)
    if check is not None or bill is None or er.async_get(hass).async_get(bill) is None:
        off = 0 if check is None else check.off
        _sync(
            hass,
            entry.entry_id,
            "bill_lines_off",
            off > 0,
            {
                **base,
                "count": str(off),
                # An ISO date, or "-".
                "issued": (check.issued if check else None) or "-",
            },
        )


def clear_issues(
    hass: HomeAssistant, entry_id: str, names: tuple[str, ...] = (*ISSUES, *OLD_NAMES)
) -> None:
    for name in names:
        ir.async_delete_issue(hass, DOMAIN, issue_id(entry_id, name))
