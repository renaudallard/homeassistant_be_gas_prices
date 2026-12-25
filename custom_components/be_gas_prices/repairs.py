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

"""The fix flow behind the stale-card Repairs card: fetch again now."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult

from .coordinator import GasCoordinator
from .markdown_text import escape_markdown


class RetryFetchFlow(RepairsFlow):
    """Ask the entry's coordinator to fetch its card again."""

    def __init__(self, entry_id: str) -> None:
        self._entry_id = entry_id

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is None:
            return self.async_show_form(step_id="confirm", data_schema=vol.Schema({}))
        coordinator = self._coordinator()
        if coordinator is not None:
            await coordinator.async_force_refresh(wait=True)
            # Looked up again: settings saved meanwhile gave the entry another
            # one, and a removal none.
            coordinator = self._coordinator()
            if coordinator is not None and coordinator.snapshot_stale():
                # Finishing the flow would delete the Repairs card although
                # nothing was fixed; aborted, it stays.
                if not coordinator.last_error:
                    # The fetch worked, so the card is fresh and still stale
                    # by its month: the supplier has published none since.
                    return self.async_abort(
                        reason="supplier_late",
                        description_placeholders={"supplier": coordinator.extractor.label},
                    )
                # The reason is markdown, and the error quotes what the
                # supplier's server answered.
                return self.async_abort(
                    reason="still_stale",
                    description_placeholders={"error": escape_markdown(coordinator.last_error)},
                )
        return self.async_create_entry(data={})

    def _coordinator(self) -> GasCoordinator | None:
        """The entry's coordinator as it stands, None once it is gone."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        return getattr(entry, "runtime_data", None)


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str | int | float | None] | None
) -> RepairsFlow:
    return RetryFetchFlow(str((data or {}).get("entry_id", "")))
