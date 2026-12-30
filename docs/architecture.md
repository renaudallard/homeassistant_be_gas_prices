# Architecture

The big picture of the Belgian Gas Prices integration: what it computes, how
its modules divide the work, and the path a figure travels from a supplier's
tariff card to a Home Assistant sensor. Written for contributors who know
Python and Home Assistant but not this codebase or Belgian gas billing. Keep
[glossary.md](glossary.md) open beside it.

Related documents:

- [provider-framework.md](provider-framework.md): the extractor protocol, the
  dataclasses and the shared card readers.
- [pricing-model.md](pricing-model.md): how a month of gas is billed.
- [coordinator.md](coordinator.md): the refresh cycle, caching and fallbacks.
- [config-flow.md](config-flow.md): the setup wizard and the options menu.
- [data-sources.md](data-sources.md): index values, calorific values, the card
  archive and the recorder.
- [entities.md](entities.md): sensors, button, services, diagnostics, repairs.
- [ci-and-testing.md](ci-and-testing.md): tests, the live check and the
  workflows.
- [providers/](providers/): one page per supplier.

## What the integration does

It publishes what gas costs a Belgian household, all in: the price of one kWh
and of one cubic metre as the bill prices it today, the yearly fixed costs,
and, from the household's gas meter, the running bill of the year and of the
month, the cost of a rolling year and a projection to 31 December.

A Belgian gas bill fuses three sources:

1. The supplier's energy price, from its own published tariff card: a fixed
   price, or a formula on a market index of the delivery month.
2. The regulated network tariff of the household's distribution network
   operator (DSO), which every card reprints: a distribution tier chosen by
   the annual volume, transport and metering.
3. The federal and regional levies: the special excise (billed per slice of
   the annual volume), the energy contribution, the Walloon connection fee
   and the Brussels per-meter levy. VAT, the residential rate the cards of
   the month agree on (6%), is on all of it except the Walloon
   connection fee.

The rule that shapes the codebase comes from the electricity integration: no
supplier price is ever typed into Python source. Every figure comes from a
live card. The one supplier figure typed in is an index value Eneco's own bill
corrects (`_BILLED_INDEX` in `providers/eneco.py`). The excise and the energy
contribution are read from FPS Finance's excise tariff (`tarbel.py`) and the
law itself (`excise_law.py`), the
Fluvius data management fee from Fluvius's tariff sheet (`fluvius.py`), and
the residential VAT rate from the card archive's table of the rate the cards
of each month agree on (`vat_rates.py`). The few regulated figures in
`const.py` are set by law or by the regulator for everyone they apply to and
carry the months they are known to cover.

## The module map

Paths relative to `custom_components/be_gas_prices/`.

| Module | Responsibility |
| --- | --- |
| `__init__.py` | Entry setup and teardown, the `refresh`, `backfill_statistics`, `bill_cost` and `energy_rate` services, the automatic price and cost history backfills. |
| `coordinator.py` | `GasCoordinator`: one tick fetches or keeps the card, refreshes index and calorific values, reads the meter and builds `CoordinatorData`. Persists its state in a Store. Three mixins and a base hold the rest of it: |
| `coordinator_card.py` | `_CardMixin`: when the card is due, fetching it, and what stands in for it (a withdrawn contract's last card, the card archive's). |
| `coordinator_data.py` | `CoordinatorData`, the record every entity reads, and `Conversion`. |
| `coordinator_inputs.py` | `_InputsMixin`: the index and calorific values, the past months' cards and the energy leg a contract is billed on. |
| `coordinator_refresh.py` | `_RefreshBase`: runs the ticks one at a time, each to its end whatever becomes of its caller, the forced fetch and the reprice included. |
| `coordinator_store.py` | `_StoreMixin`: the entry's Store, read at setup and written after a tick, and the digests saying whether a held figure still stands. |
| `bill.py` | One month billed: the card, the energy leg (the month's card, the signing card or typed figures), the index value of the month, the volume and the days. Pure. |
| `running_costs.py` | The year walked month by month on each month's card, the rolling year and the year-end projection. Pure. |
| `pricing.py` | The per-kWh breakdown and the yearly fixed costs of one household on one card. Pure. |
| `bill_check.py` | Each line of an Eneco bill, matched by its label, held against the rate a month of its period is billed on here, before VAT, with the tolerance each rate's printing allows. Pure; the coordinator gives it the months (`_InputsMixin._bill_rates`) and fetches their cards with the year's. |
| `bill_cost.py` | The `bill_cost` action: a closed run of days billed as the running costs bill the year, on the current contract, with whether the meter's history covers it. |
| `energy_rate.py` | The `energy_rate` action: each month's energy price, VAT included, on its own card and index. |
| `gas_meter.py` | Finding the gas meter (configured or from the Energy dashboard) and reading its daily consumption, or its hourly changes, out of recorder statistics, in m³ or kWh; the gas of an outage shared out over its days. |
| `calorific.py` | Atrias's monthly gross calorific value per gas reception station: the kWh one cubic metre is worth. |
| `excise_law.py` | The residential special excise and its voted steps, and the energy contribution beside it, read daily from article 419 on Justel and kept in the Store. |
| `fluvius.py` | The data management fee of a yearly-read meter, off Fluvius's yearly gas tariff sheet (XLSX), per year and kept in the Store; and an area's whole network off its own sheet, for a card taking it from the sheet. |
| `brugel.py`, `cwape.py` | Sibelga's gas network off Brugel's yearly sheet (PDF), and ORES's and RESA's off the CWaPE's approved grids (XLSX), for a card taking its network from the sheet. |
| `network_sheet.py` | Whether a card takes its network off its DSO's sheet for a year (a custom card ticked so, a withdrawn contract's last card after its own year, a Belvus card that may reprint the year before's table), which sheet it reads, by its DSO, and the network held for a delivery month, which `providers/_resolve.py` bills on the month's VAT in place of the card's T1 and T2 terms and metering. |
| `tarbel.py` | The residential special excise by quarter, the notices of article 420 included, and the energy contribution, read daily from FPS Finance's excise tariff (XLSX) and kept in the Store. |
| `xlsx.py` | The cells of a workbook as text, for the readers above: the zip's directory bounded before it is parsed, and each member inflated no further than its own cap and the cap on what the workbook unpacks to. |
| `vat_rates.py` | The residential VAT rate by delivery month, read daily from the card archive's `vat.json` (the rate the cards of each month agree on) by an entry that lets the archive be read, and kept in the Store; `const.py`'s rate before it is read. |
| `law_archive.py` | What the integration billed each month on from the law, read daily from the card archive's `law.json` by an entry that lets the archive be read, and kept in the Store; billed only for a month the tariff and Justel no longer give. |
| `network_archive.py` | What each DSO's network sheet gave each month, read daily from the card archive's `network.json` by an entry with a contract taking its network from a sheet that lets the archive be read, and kept in its Store; `network_sheet.held_network` bills it only for a month no sheet held covers. |
| `archive_table.py` | The daily read of those three tables, a failure waiting six hours. |
| `month_cards.py` | The card of a past month: the card archive in be_price_cards, then the supplier's archive. `current_card`: the card a contract is priced on now, the card archive's OCR reading standing in for a card published as images. |
| `contract_periods.py` | Contracts the household held earlier in the year, recorded at a switch, billed on their own suppliers' cards, with what one left early owed of its yearly fee. |
| `manual_rate.py` | Figures the household typed from its own contract, laid over the signing card. |
| `compare.py`, `compare_table.py`, `daily_ranking.py` | Quoting other contracts for the household, the ranked table, and the daily ranking behind `potential_saving`. |
| `backfill.py` | The price sensors' hourly statistics back to the start of the year's window. |
| `price_history.py` | Last year's months' price history written again once their index and calorific value settle. |
| `backfill_cost.py` | `current_year_cost`'s hourly statistics over the year's window, from the last tick's bills and the meter's hours, joined to the total the recorder compiled. |
| `snapshot_codec.py` | A snapshot as JSON and back, shared by the Store, the month cache and the card archive. |
| `issues.py`, `repairs.py`, `markdown_text.py` | The Repairs cards and the retry fix flow, and the escaping of the remote text they and the flows show as markdown. |
| `postcodes.py`, `postcode_map.py` | Postcode to gas DSO, the map generated by `scripts/refresh_postcodes.py`. |
| `config_flow.py` | The setup wizard and the options flow, with the options flow's comparisons and change of contract. |
| `flow_steps.py` | `_FlowSteps`, the steps both flows walk (postcode, supplier, contract, network, household, conversion), and the helpers they share. |
| `sensor.py`, `button.py`, `diagnostics.py`, `icons.json` | The entities, their icons and the services', and the diagnostics download. |
| `const.py` | Keys, DSO ids, tier bounds and the regulated figures with their windows. |
| `providers/` | One module per supplier plus the shared framework; see [provider-framework.md](provider-framework.md). |

## The domain model

```
region  (flanders | wallonia | brussels)
  |
  +-- gas DSO   8 Fluvius areas | ores (one tariff for its 5 sub-areas) | resa | sibelga
  |
  +-- supplier  (a registry entry, providers/__init__.py)
        |
        +-- contract   kind fixed | variable | indexed
```

A household adds: its annual volume (typed, then measured), which picks the
distribution tier and the excise slices; in Brussels its meter caliber; its
gas meter; how a cubic metre becomes kWh; and optionally the contract's
signing month and dates.

## End-to-end data flow

```
config entry
    |
    v
async_setup_entry                       __init__.py
    GasCoordinator(hass, entry, defer_meter_reads=True)
    async_load_persistent()             last card, index table, calorific values,
                                        excise law and tariff, Fluvius fees,
                                        month cards, figures of the last meter
                                        read
    async_config_entry_first_refresh()
        |
        v
    _tick()                             coordinator.py
        card:      probe / 24 h TTL -> extractor.fetch()     providers/<supplier>.py
                   on failure: keep the card
                   none, unconfirmed for 24 h or its month over: the card archive
        index:     extractor.fetch_index() twice a day        (IndexedRates)
        calorific: Atrias GCV of the reception station daily  calorific.py
        excise:    article 419 from Justel daily              excise_law.py
                   FPS Finance's excise tariff daily          tarbel.py
        vat:       the card archive's VAT table daily         vat_rates.py
        law:       the card archive's law table daily         law_archive.py
                   (both for an entry reading the card archive)
                   its network table daily                     network_archive.py
                   (and a contract taking its network from a sheet)
        fluvius:   this year's gas tariff sheet, once         fluvius.py
                   (an entry billing a Flemish contract)
        network:   this year's sheet of the entry's DSO       network_sheet.py
                   (a card taking its network from it)
        months:    past months' cards, card archive then supplier archive
                   (the first tick's in the background, then async_reprice)
        meter:     recorder daily changes, m³ or kWh           gas_meter.py
                   (not on setup's own tick, which shows the held figures,
                   unless the card cannot price the volume it holds)
        bills:     running_costs() -> bill_month() -> pricing.compute_breakdown()
        -> CoordinatorData
    background: async_reprice(), the meter read with what is in hand
    forward platforms: sensor, button
    background, after the meter read: price history backfill  backfill.py
                                      cost history backfill   backfill_cost.py
                                      settled months, daily   price_history.py
```

## Freshness and fallbacks, at a glance

- The coordinator ticks hourly. A supplier with a cheap freshness key (a
  HEAD `Content-MD5`, an ETag) is probed every tick; any other card is
  fetched again after 24 hours. Either is fetched on every tick once its
  month is over until the next one is out.
- A card that cannot be fetched never stops the pricing: the last good one
  keeps serving, from the Store across a restart. With no card at all, one
  unconfirmed for 24 hours or one whose month is over, the card archive's
  latest row stands in where it is newer.
- Index values are fetched twice a day, calorific values daily, both kept in
  the Store.
- A month whose own card cannot be read is billed on the current card (for
  an earlier contract, its last month's card while it is held and can price
  the household, and for a contract its supplier withdrew, the last card it
  was sold on) and named in the year cost's `months_on_current_card`
  attribute, as is the running month where an earlier contract's supplier
  still serves the last one's card, or already the next one's, on the
  month's cost too. A contract its supplier withdrew has no card after the last it
  was sold on, which is the card of every month after it, current contract
  or earlier, and those months are not named.

## Adding a supplier

1. Add `providers/<supplier>.py` exposing `EXTRACTOR`, following
   `providers/engie.py`: contracts, `fetch`, `parse_snapshot`, and where the
   supplier offers them `fetch_for_month`, `fetch_index` and `probe`.
2. Register it in `providers/__init__.py`.
3. Add real cards under `tests/fixtures/<supplier>/` and a test module that
   pins the figures read off them, including the formula check (the formula
   at the index value the card names reproduces the printed price).
4. Add `docs/providers/<supplier>.md`.

The live check and the card archive walk the registry and need no change.
