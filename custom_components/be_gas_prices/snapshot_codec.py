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

"""A snapshot as JSON and back.

One format serves three stores: the entry's own ``.storage`` blob, the
per-month card cache, and the card archive the ``archive_cards`` workflow
writes to be_price_cards. A blob of an older schema down to
``SNAPSHOT_SCHEMA_FLOOR`` is read as it is, so a bump keeps the cards an
installation stored and the archive's rows it has not rewritten yet, the
rows of contracts the supplier withdrew included, which its replay keeps as
they are. A blob of a newer schema, or one below the floor, is refused.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import date
from typing import Any

from .providers._parse import finite_number
from .providers._rates import EnergyRates, FixedRates, IndexedRates, VariableRates
from .providers.base import DsoOverlay, DsoTier, MinimumFee, SupplierSnapshot, TaxOverlay

# Bumped whenever a field is added, removed or changes meaning. A field added
# is read with a default from an older blob, which still prices: the card it
# holds is fetched again at once and kept only while no fetch succeeds.
# 3: fee_waived_months, the supplier fee a card waives for a contract's
# first months, which Frank's November 2026 JN card read as no fee at all.
# minimum_fee came without a bump: an older release leaves it out and prices
# as it did, where it refuses the rows of a newer schema altogether.
SNAPSHOT_SCHEMA_VERSION = 3
# The oldest schema still read. Raised to the version only by a bump that
# changes what a stored field means, or that refuses a card an older release
# misread: those blobs are then dropped, as every other one was before.
SNAPSHOT_SCHEMA_FLOOR = 1


class SnapshotDecodeError(ValueError):
    """The blob is not a snapshot this release can read."""


def _figure(value: Any) -> float:
    """A stored figure, which must be a finite JSON number: the card
    archive's rows come over the network, and ``json`` reads NaN and
    Infinity, which would price every bill as NaN."""
    number = finite_number(value)
    if number is None:
        raise SnapshotDecodeError(f"not a finite figure: {str(value)[:40]!r}")
    return number


# Frank waives a year; the bound only keeps a row's count within the dates
# the bill can reach.
_MAX_WAIVED_MONTHS = 99


def _formula(value: Any) -> str | None:
    if value is not None and not isinstance(value, str):
        raise SnapshotDecodeError("a formula that is no text")
    return value


def _waived_months(value: Any) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 0 <= value <= _MAX_WAIVED_MONTHS
    ):
        raise SnapshotDecodeError(f"not a count of waived months: {str(value)[:40]!r}")
    return value


def _minimum_fee(value: Any) -> MinimumFee | None:
    if value is None:
        return None
    months = value.get("months")
    if isinstance(months, bool) or not isinstance(months, int) or not 1 <= months <= 12:
        raise SnapshotDecodeError(f"not a minimum fee's months: {str(months)[:40]!r}")
    return MinimumFee(
        months=months,
        each_year=value.get("each_year") is True,
        new_customer=value.get("new_customer") is True,
        on_change=value.get("on_change") is True,
    )


# The fields of an indexed leg a parser may gross by an assumed VAT rate.
_VAT_GROSSABLE = {"factor", "base", "price"}


def _energy_to_json(energy: EnergyRates) -> dict[str, Any]:
    if isinstance(energy, FixedRates):
        return {"kind": "fixed", "price": energy.price, "fee": energy.yearly_fixed_fee}
    if isinstance(energy, VariableRates):
        return {
            "kind": "variable",
            "price": energy.price,
            "fee": energy.yearly_fixed_fee,
            "formula": energy.formula,
        }
    return {
        "kind": "indexed",
        "factor": energy.factor,
        "base": energy.base,
        "index": energy.index,
        "price": energy.price,
        "fee": energy.yearly_fixed_fee,
        "formula": energy.formula,
        "settled": energy.settled,
        "period": energy.period,
        "vat_grossed": list(energy.vat_grossed),
    }


def _energy_from_json(blob: dict[str, Any]) -> EnergyRates:
    kind = blob["kind"]
    if kind == "fixed":
        return FixedRates(price=_figure(blob["price"]), yearly_fixed_fee=_figure(blob["fee"]))
    if kind == "variable":
        return VariableRates(
            price=_figure(blob["price"]),
            yearly_fixed_fee=_figure(blob["fee"]),
            formula=_formula(blob.get("formula")),
        )
    if kind == "indexed":
        period = blob["period"]
        if period not in ("month", "quarter"):
            raise SnapshotDecodeError(f"unknown index period {period!r}")
        grossed = blob.get("vat_grossed", [])
        if not isinstance(grossed, list) or not set(grossed) <= _VAT_GROSSABLE:
            raise SnapshotDecodeError(f"unknown grossed fields {grossed!r}")
        return IndexedRates(
            factor=_figure(blob["factor"]),
            base=_figure(blob["base"]),
            index=str(blob["index"]),
            price=_figure(blob["price"]),
            yearly_fixed_fee=_figure(blob["fee"]),
            formula=_formula(blob.get("formula")),
            settled=bool(blob["settled"]),
            period=period,
            vat_grossed=tuple(str(name) for name in grossed),
        )
    raise SnapshotDecodeError(f"unknown energy kind {kind!r}")


def _dso_to_json(overlay: DsoOverlay) -> dict[str, Any]:
    return {
        "tiers": {
            tier: [values.fixed_per_year, values.proportional]
            for tier, values in overlay.tiers.items()
        },
        "transport": overlay.transport,
        "metering": overlay.metering_per_year,
    }


def _dso_from_json(blob: dict[str, Any]) -> DsoOverlay:
    return DsoOverlay(
        tiers={
            tier: DsoTier(fixed_per_year=_figure(pair[0]), proportional=_figure(pair[1]))
            for tier, pair in blob["tiers"].items()
        },
        transport=_figure(blob["transport"]),
        metering_per_year=_figure(blob["metering"]),
    )


def _taxes_to_json(taxes: TaxOverlay) -> dict[str, Any]:
    return {
        "excise": [[upper, rate] for upper, rate in taxes.excise_bands],
        "contribution": taxes.energy_contribution,
        "connection_fee": taxes.connection_fee,
        "osp": taxes.osp_by_caliber,
        "vat_rate": taxes.vat_rate,
        "card_vat_rate": taxes.card_vat_rate,
    }


def _taxes_from_json(blob: dict[str, Any]) -> TaxOverlay:
    osp = blob.get("osp")
    card_vat = blob.get("card_vat_rate")
    return TaxOverlay(
        excise_bands=tuple(
            (None if upper is None else _figure(upper), _figure(rate))
            for upper, rate in blob["excise"]
        ),
        energy_contribution=_figure(blob["contribution"]),
        connection_fee=_figure(blob["connection_fee"]),
        osp_by_caliber=None if osp is None else {k: _figure(v) for k, v in osp.items()},
        vat_rate=_figure(blob["vat_rate"]),
        card_vat_rate=None if card_vat is None else _figure(card_vat),
    )


def snapshot_to_json(snapshot: SupplierSnapshot) -> dict[str, Any]:
    """A JSON-safe dict for ``snapshot``, stamped with the schema version."""
    out: dict[str, Any] = {
        "schema": SNAPSHOT_SCHEMA_VERSION,
        "supplier": snapshot.supplier,
        "contract": snapshot.contract,
        "energy": _energy_to_json(snapshot.energy),
        "dsos": {key: _dso_to_json(overlay) for key, overlay in snapshot.dsos.items()},
        "taxes": _taxes_to_json(snapshot.taxes),
        "source_url": snapshot.source_url,
        "publication_label": snapshot.publication_label,
        "valid_until": None if snapshot.valid_until is None else snapshot.valid_until.isoformat(),
    }
    if snapshot.fee_waived_months:
        # Only a card that waives its fee carries it.
        out["fee_waived_months"] = snapshot.fee_waived_months
    if snapshot.minimum_fee is not None:
        # Only a card that sets one does.
        out["minimum_fee"] = asdict(snapshot.minimum_fee)
    if snapshot.network_from_sheet:
        # Only a custom card taking its network off the sheets does.
        out["network_from_sheet"] = True
    return out


def snapshot_from_json(blob: Any) -> SupplierSnapshot:
    """The snapshot ``blob`` holds, or :class:`SnapshotDecodeError`."""
    schema = blob.get("schema") if isinstance(blob, dict) else None
    if (
        not isinstance(schema, int)
        or not SNAPSHOT_SCHEMA_FLOOR <= schema <= SNAPSHOT_SCHEMA_VERSION
    ):
        raise SnapshotDecodeError(f"not a snapshot of a schema this release reads: {schema!r}")
    try:
        valid_until = blob.get("valid_until")
        return SupplierSnapshot(
            supplier=str(blob["supplier"]),
            contract=str(blob["contract"]),
            energy=_energy_from_json(blob["energy"]),
            dsos={str(key): _dso_from_json(value) for key, value in blob["dsos"].items()},
            taxes=_taxes_from_json(blob["taxes"]),
            source_url=str(blob["source_url"]),
            publication_label=str(blob.get("publication_label", "")),
            valid_until=None if valid_until is None else date.fromisoformat(valid_until),
            fee_waived_months=_waived_months(blob.get("fee_waived_months", 0)),
            minimum_fee=_minimum_fee(blob.get("minimum_fee")),
            network_from_sheet=bool(blob.get("network_from_sheet", False)),
        )
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as err:
        raise SnapshotDecodeError(f"malformed snapshot: {err}") from err
