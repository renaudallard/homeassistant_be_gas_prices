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

"""providers/_validity.py: a past month's card and a signing day's."""

from __future__ import annotations

from datetime import date

import pytest

from custom_components.be_gas_prices.const import REGION_WALLONIA
from custom_components.be_gas_prices.providers import engie
from custom_components.be_gas_prices.providers._validity import day_card, month_card
from custom_components.be_gas_prices.providers.base import ExtractorError, SupplierSnapshot
from tests import fixture_text

_SEPTEMBER = engie.parse_snapshot(
    "engie_flow", REGION_WALLONIA, fixture_text("engie", "G_FLOW_R_GREY_C_I_24_W_F_202609.pdf")
)


async def _card(card: SupplierSnapshot | None) -> SupplierSnapshot | None:
    return card


async def _failing(message: str) -> SupplierSnapshot | None:
    raise ExtractorError(message)


@pytest.mark.parametrize(
    "message",
    ["HTTP 404 fetching https://x/card.pdf", "HTTP 410 fetching https://x/card.pdf"],
)
async def test_a_day_with_nothing_filed_is_the_month_s(message: str) -> None:
    assert await day_card(_failing(message), date(2026, 9, 1)) is None


async def test_a_day_s_card_of_another_month_is_none() -> None:
    assert await day_card(_card(_SEPTEMBER), date(2026, 8, 1)) is None
    assert await day_card(_card(None), date(2026, 9, 1)) is None
    assert await day_card(_card(_SEPTEMBER), date(2026, 9, 1)) == _SEPTEMBER


@pytest.mark.parametrize(
    "message",
    [
        "expected a PDF at https://x/card.pdf, got a web page",
        "network error fetching https://x/card.pdf: reset",
        "HTTP 503 fetching https://x/card.pdf",
    ],
)
async def test_a_day_whose_read_may_pass_raises(message: str) -> None:
    """A site under maintenance serving a page in the card's place, or not
    answering: the day raises, so it is asked again at the next tick and
    named not read, rather than priced on the month's card with nothing to
    say so. A month waits a day on the page as no card."""
    with pytest.raises(ExtractorError):
        await day_card(_failing(message), date(2026, 9, 1))
    if message.startswith("expected a PDF"):
        assert await month_card(_failing(message), date(2026, 9, 1)) is None


@pytest.mark.parametrize(
    "message",
    [
        # Bolt's variable card of 22 June 2026 prints no Flemish network.
        "Bolt: DSO rows not found: fluvius_antwerpen",
        # OCTA+'s archive answering that it holds no sheet for the month.
        "OCTA+: no card in the reply",
    ],
)
async def test_a_day_whose_card_will_not_read_is_the_month_s(message: str) -> None:
    """No read at the next tick mends a card that does not parse or an
    archive that says it holds none: the day has no card of its own, and
    is not asked again every hour for good."""
    assert await day_card(_failing(message), date(2026, 9, 1)) is None
