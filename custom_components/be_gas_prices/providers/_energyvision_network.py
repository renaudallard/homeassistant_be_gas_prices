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

"""The network tables and levies of an EnergyVision or Brusol gas card."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date

from ..const import (
    DSO_FLUVIUS_MIDDEN_VLAANDEREN,
    DSO_ORES,
    DSO_RESA,
    DSO_SIBELGA,
    REGION_BRUSSELS,
    REGION_FLANDERS,
    REGION_WALLONIA,
)
from ._network import (
    FLUVIUS_LABELS,
    METERING,
    ORES_LABELS,
    T1_FIXED,
    T1_PROP,
    T2_FIXED,
    T2_PROP,
    T3_FIXED,
    T3_PROP,
    TRANSPORT,
    excise_bands,
    osp_table,
    read_dsos,
    require_region,
    signing_dsos,
)
from ._parse import cell_value, to_float
from .base import DsoOverlay, ExtractorError, TaxOverlay

_WALLONIA_LABELS = {
    "BRABANT WALLON": DSO_ORES,
    "HAINAUT GAZ": DSO_ORES,
    "ORES LUXEMBOURG": DSO_ORES,
    "MOUSCRON": DSO_ORES,
    "NAMUR": DSO_ORES,
    "TECTEO RESA": DSO_RESA,
}
# Each region's table in its own column order. Flanders: per tier "Vaste
# vergoeding" then "Afname", then databeheer and transport. Wallonia: per
# tier "Consommation" then "Terme fixe", then transport, no metering.
# Brussels: per tier "Afname" then "Vaste vergoeding", then transport and
# the metering fee last.
_TABLES: dict[str, tuple[str, Mapping[str, str], Sequence[str]]] = {
    REGION_FLANDERS: (
        "Vlaams Gewest",
        FLUVIUS_LABELS,
        (T1_FIXED, T1_PROP, T2_FIXED, T2_PROP, T3_FIXED, T3_PROP, METERING, TRANSPORT),
    ),
    REGION_WALLONIA: (
        "la Région Wallonne",
        _WALLONIA_LABELS,
        (T1_PROP, T1_FIXED, T2_PROP, T2_FIXED, T3_PROP, T3_FIXED, TRANSPORT),
    ),
    REGION_BRUSSELS: (
        "Transport- en distributiekosten",
        {"SIBELGA": DSO_SIBELGA},
        (T1_PROP, T1_FIXED, T2_PROP, T2_FIXED, T3_PROP, T3_FIXED, TRANSPORT, METERING),
    ),
}


# The first card printing the transport column. The ones before price each
# DSO without it, and are read for their energy leg alone.
_TRANSPORT_COLUMN = date(2026, 2, 1)


def network(text: str, region: str, card_month: date) -> dict[str, DsoOverlay]:
    """The rows of ``region``'s table, none on a card from before the
    transport column whose table does not read."""
    return signing_dsos(lambda: _dsos(text, region), card_month, _TRANSPORT_COLUMN)


# From January 2027 every card, Dutch or French, prints the tables of the
# three regions one below the other, "Waals Gewest - Nettarieven fossiel
# gas", then their levies side by side in the same order. Per tier the fixed
# term comes first in all of them. The Brussels ones are not read: no card
# is sold there any more.
_SHARED: dict[str, tuple[re.Pattern[str], Mapping[str, str], Sequence[str]]] = {
    REGION_FLANDERS: (
        re.compile(
            r"(?:Vlaams Gewest|Région flamande) [–-] "
            r"(?:Nettarieven fossiel gas|Tarifs de réseau gaz fossile)"
        ),
        {**FLUVIUS_LABELS, "Fluvius Midden-Vl.": DSO_FLUVIUS_MIDDEN_VLAANDEREN},
        (T1_FIXED, T1_PROP, T2_FIXED, T2_PROP, T3_FIXED, T3_PROP, METERING, TRANSPORT),
    ),
    REGION_WALLONIA: (
        re.compile(
            r"(?:Waals Gewest|Région wallonne) [–-] "
            r"(?:Nettarieven fossiel gas|Tarifs de réseau gaz fossile)"
        ),
        {**ORES_LABELS, "TECTEO RESA": DSO_RESA},
        (T1_FIXED, T1_PROP, T2_FIXED, T2_PROP, T3_FIXED, T3_PROP, TRANSPORT),
    ),
}
_SHARED_LEVIES = (REGION_FLANDERS, REGION_WALLONIA, REGION_BRUSSELS)


def _shared(text: str, region: str) -> re.Match[str] | None:
    """The heading of ``region``'s table on a card holding every region's."""
    return _SHARED[region][0].search(text) if region in _SHARED else None


def _dsos(text: str, region: str) -> dict[str, DsoOverlay]:
    shared = _shared(text, region)
    if shared is not None:
        _heading, labels, columns = _SHARED[region]
        after = shared.group(0)
    else:
        after, labels, columns = _TABLES[region]
    dsos = read_dsos(text, labels, columns, supplier="EnergyVision", after=after)
    require_region(dsos, region, "EnergyVision")
    return dsos


def taxes(text: str, region: str, vat_rate: float | None) -> TaxOverlay:
    """The levies a card of ``region`` prints, ``vat_rate`` None on one
    that states no rate."""
    if _shared(text, region) is not None:
        return _shared_taxes(text, region, vat_rate)
    return TaxOverlay(
        excise_bands=_excise(text),
        energy_contribution=_energy_contribution(text),
        connection_fee=_connection_fee(text) if region == REGION_WALLONIA else 0.0,
        osp_by_caliber=_osp(text) if region == REGION_BRUSSELS else None,
        card_vat_rate=vat_rate,
    )


# "Federale accijns, verbruik 0 - 12.000 kWh (€cent/kWh) 1,09286 1,09286
# 1,09286", a column a region, "-" where it bills none.
_SHARED_ROW = r" \(€cent/kWh\) (-|\d+,\d+) (-|\d+,\d+) (-|\d+,\d+)$"
_ACCISE = r"^(?:Federale accijns, verbruik|Accise fédérale, consommation) "
_SHARED_LOW_RE = re.compile(_ACCISE + r"0 - 12[ .]000 kWh" + _SHARED_ROW, re.MULTILINE)
_SHARED_HIGH_RE = re.compile(_ACCISE + r"12[ .]000 - 150[ .]000 kWh" + _SHARED_ROW, re.MULTILINE)
_SHARED_FEE_RE = re.compile(
    r"^(?:Aansluitingsvergoeding|Redevance de raccordement)" + _SHARED_ROW, re.MULTILINE
)


def _shared_taxes(text: str, region: str, vat_rate: float | None) -> TaxOverlay:
    """The levies of ``region`` on a card printing every region's: the
    excise and the Walloon connection fee, which reads as printed or as
    zero as on the cards before."""
    column = _SHARED_LEVIES.index(region) + 1

    def levy(row: re.Pattern[str]) -> float | None:
        match = row.search(text)
        rate = None if match is None else cell_value(match.group(column))
        return None if rate is None else rate / 100.0

    low, high = levy(_SHARED_LOW_RE), levy(_SHARED_HIGH_RE)
    if low is None or high is None:
        raise ExtractorError("EnergyVision: federal excise rows not found")
    return TaxOverlay(
        excise_bands=excise_bands(low, high),
        connection_fee=(levy(_SHARED_FEE_RE) or 0.0) if region == REGION_WALLONIA else 0.0,
        card_vat_rate=vat_rate,
    )


# The two bands, worded differently over the months: "Verbruik tussen 0 &
# 12.000 kWh", then "Verbruik boven 12.000 kWh", "Verbruik tussen 12.000 &
# 150.000 kWh", "Consommation au-dessus de 12 000 kWh" and more. The first
# "12.000" of the second line is taken for good, which reads the same: a
# later one only leaves less of the line to find the rate in, and trying
# every pair of the two took time growing with the square of the line. The
# first rate's decimals are read whole too: the rest of its line follows
# them however many are read, and trying each count scanned the line again.
_EXCISE_RE = re.compile(
    r"^(?:Verbruik|Consommation) (?:tussen|entre) 0 & 12[ .]000 kWh (\d+,(?>\d+))[^\n]*\n"
    r"(?:Verbruik|Consommation) (?>[^\n]*?12[ .]000)[^\n]*? kWh (\d+,\d+)",
    re.MULTILINE,
)
_SINGLE_EXCISE_RE = re.compile(r"Accise spéciale (\d+,\d+)\s*€cent/kWh")
# A single rate past this is no gas excise: the highest the law has voted
# for gas is under 1,6 c EUR/kWh with VAT, the electricity one 4,876.
_GAS_EXCISE_MAX = 0.02


def _excise(text: str) -> tuple[tuple[float | None, float], ...]:
    bands = _EXCISE_RE.search(text)
    if bands is not None:
        return excise_bands(to_float(bands.group(1)) / 100.0, to_float(bands.group(2)) / 100.0)
    single = _SINGLE_EXCISE_RE.search(text)
    if single is None:
        raise ExtractorError("EnergyVision: federal excise rows not found")
    rate = to_float(single.group(1)) / 100.0
    if rate > _GAS_EXCISE_MAX:
        # The Walloon fixed card's electricity excise (see the docstring of
        # energyvision.py): no gas excise is printed.
        return ()
    return excise_bands(rate, None)


_CONTRIBUTION_RE = re.compile(r"(?:Energiebijdrage|Contribution énergétique) (\d+,\d+)")


def _energy_contribution(text: str) -> float:
    """0,10577 up to July 2026 on every card but the April GS1JVG one. The
    law zeroed the levy from August and the cards dropped the row, so a
    missing row is zero."""
    match = _CONTRIBUTION_RE.search(text)
    return 0.0 if match is None else to_float(match.group(1)) / 100.0


_CONNECTION_FEE_RE = re.compile(r"Redevance de raccordement (\d+,\d+)")


def _connection_fee(text: str) -> float:
    """The Walloon connection fee as printed, which from September 2026 is
    ten times the regulated one (energyvision.py). The August 2026
    fixed card prints none: the law's fee is billed whatever a card prints,
    so a missing row reads as zero."""
    match = _CONNECTION_FEE_RE.search(text)
    return 0.0 if match is None else to_float(match.group(1)) / 100.0


# "<= 10 m3/h 2 3,56": the smallest caliber carries its footnote digit
# inline, so the amount is the row's last figure. The first "m3/h" is taken
# for good, as the excise's "12.000" is.
_OSP_ROW_RE = re.compile(r"^(?:<=|Tussen|>)(?>[^\n]*?m3/h)[^\n]*?\s(\d+,\d+)\s*$", re.MULTILINE)


def _osp(text: str) -> dict[str, float]:
    start = text.find("openbaredienstverplichtingen")
    if start < 0:
        raise ExtractorError("EnergyVision: Brussels levy table not found")
    amounts = [to_float(value) for value in _OSP_ROW_RE.findall(text[start:])]
    return osp_table(amounts, supplier="EnergyVision")
