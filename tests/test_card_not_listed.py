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

"""A listing that links the supplier's other gas cards and not the product's
is a card missing; one that links none is a page no longer read."""

from __future__ import annotations

import re
from collections.abc import Callable
from types import ModuleType
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.be_gas_prices.const import (
    REGION_BRUSSELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
)
from custom_components.be_gas_prices.providers import (
    belvus,
    bolt,
    eneco,
    energiebe,
    energy_together,
    energyvision,
    frank,
    mega,
    sparki,
    trevion,
)
from custom_components.be_gas_prices.providers.base import CardNotListedError, ExtractorError
from tests import fixture_page


def _without(pattern: str) -> Callable[[str], str]:
    return lambda page: re.sub(pattern, "gone", page)


_CASES: list[tuple[ModuleType, str, str, str, str, Callable[[str], str], str]] = [
    (
        mega,
        "mega_smart_flex",
        REGION_WALLONIA,
        "mega",
        "cartes-tarifaires.html",
        _without('data-product-element="Smart Flex"'),
        "<html></html>",
    ),
    (
        eneco,
        "eneco_aardgas_flex_one",
        REGION_FLANDERS,
        "eneco",
        "listing_nl_2026-11.html",
        _without("GAS_FLEX_ONE"),
        "<html></html>",
    ),
    (
        bolt,
        "bolt_variable_online",
        REGION_FLANDERS,
        "bolt",
        "listing_fr_20261218.html",
        _without("/online_res_ng"),
        "<html></html>",
    ),
    (
        energiebe,
        "energiebe_fixed",
        REGION_FLANDERS,
        "energiebe",
        "contracts.json",
        lambda page: page.replace('"Fixed"', '"Gone"'),
        '{"contracts": []}',
    ),
    (
        energy_together,
        "power2you_flex",
        REGION_FLANDERS,
        "power2you",
        "products.html",
        _without(r">\s*Flex\s*<"),
        "<html></html>",
    ),
    (
        belvus,
        "belvus_smart_plus",
        REGION_FLANDERS,
        "belvus",
        "historische-tariefkaarten.html",
        _without("Tariefkaart_SmartPlus_GAS"),
        "<html></html>",
    ),
    (
        sparki,
        "sparki_at_your_service",
        REGION_FLANDERS,
        "sparki",
        "tariefkaarten-202612.html",
        _without("Particulier_AtYourService"),
        "<html></html>",
    ),
    (
        frank,
        "frank_variable_hv",
        REGION_FLANDERS,
        "frank",
        "sanity_gas_assets_nov.json",
        _without(r"HV "),
        '{"result": []}',
    ),
    (
        trevion,
        "trevion_gas_flex",
        REGION_FLANDERS,
        "trevion",
        "tariefkaarten.html",
        _without("Gas-Flex-Particulier"),
        '<a href="/tariefkaarten/Tariefkaart-Groene-Stroom-Flex-Particulier-202609.pdf">',
    ),
]


@pytest.mark.parametrize(
    ("module", "contract", "region", "folder", "page", "drop", "empty"),
    _CASES,
    ids=[case[0].__name__.rpartition(".")[2] for case in _CASES],
)
async def test_a_product_dropped_from_the_listing_is_a_card_missing(
    module: ModuleType,
    contract: str,
    region: str,
    folder: str,
    page: str,
    drop: Callable[[str], str],
    empty: str,
) -> None:
    listing = fixture_page(folder, page)
    dropped = drop(listing)
    assert dropped != listing
    for served, missing in ((dropped, True), (empty, False)):
        with (
            patch.object(module, "fetch_text", AsyncMock(return_value=served)),
            pytest.raises(ExtractorError) as raised,
        ):
            await module.fetch(AsyncMock(), contract, region)
        assert isinstance(raised.value, CardNotListedError) is missing, raised.value


@pytest.mark.parametrize("others", [True, False])
async def test_brusols_page_without_the_card_is_a_card_missing(others: bool) -> None:
    href = '<a href="/sites/default/files/2026-12/EV-1226-GSE-BXL-nl.pdf">' if others else ""
    with (
        patch.object(energyvision, "fetch_text", AsyncMock(return_value=f"<html>{href}</html>")),
        patch.object(energyvision, "fetch_for_month", AsyncMock(return_value=None)),
        pytest.raises(ExtractorError, match="card linked from") as raised,
    ):
        await energyvision.fetch(AsyncMock(), "energyvision_gas", REGION_BRUSSELS)
    assert isinstance(raised.value, CardNotListedError) is others


async def test_no_file_under_any_name_of_two_months_is_a_card_missing() -> None:
    """No Walloon GGSG card was filed for December 2025 or January 2026."""
    with (
        patch.object(
            energyvision,
            "head_or_raise",
            AsyncMock(side_effect=ExtractorError("HTTP 404 fetching x")),
        ),
        pytest.raises(CardNotListedError, match="or the month before"),
    ):
        await energyvision.fetch(
            AsyncMock(), "energyvision_gas_goedkope_groene_stroom", REGION_WALLONIA
        )
