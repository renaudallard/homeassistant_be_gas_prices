# The config flow

`config_flow.py` holds the setup wizard (`BeGasPricesConfigFlow`) and the
options flow (`BeGasPricesOptionsFlow`). Both walk the same steps, defined
once in `_FlowSteps` (`flow_steps.py`) over `self._data`.

## Setup steps

| Step | Asks | Notes |
| --- | --- | --- |
| `postcode` (`user`) | Postcode, optional | `postcodes.resolve` gives the region and the gas DSOs of the postcode. Unknown postcode: error. A postcode with no gas DSO designated: error, clear it to pick by hand. Part of it on a DSO no card prices (`UNPRICED`): `unpriced_network`. Blank: `region`. Suggested rather than defaulted, so clearing the field reaches `region`. |
| `unpriced_network` | Nothing | A warning: part of the postcode is on a network no Belgian card prices (Baarle-Hertog's Enexis), so continue only on the postcode's Belgian DSO. |
| `region` | Region | Only when no postcode resolved. |
| `supplier` | Supplier | Suppliers with a contract in the region, withdrawn ones hidden, the custom supplier last. |
| `contract` | Contract (a withdrawn one marked †, for a household still on it), start date; folded in an `advanced` section: tariff card date, end date, count from start, type the contract's figures, and with any of the three dates stored a switch removing all three | The section's fields are stored flat with the others; the last two are not stored. The section opens unfolded when the entry uses one of its settings. A start in the future, a start before the last change of contract recorded (the contract set up supplies from it on), a tariff card date after today and an end before the start are refused. A date sent empty is removed; the frontend's date fields cannot be emptied, hence the switch. Count from start is not offered while a change of contract is recorded this year, since the year then starts with the earlier contract. Typing the figures is not offered for the custom supplier, whose card is already the typed figures, nor for the social tariff, the CREG's for every protected household, and turning it off removes them. |
| `signed_rate` | Price or factor and base, yearly fee | Only when the contract form asks to type the figures; all optional, text fields read like the household's factor, from 0 to 1000. The factor is at most 0,5 c€/kWh per €/MWh (`MANUAL_FACTOR_MAX`), where cards print 0,10 to 0,20: the multiplier a formula prints ("ZTP x 1,08" on an index in c€/kWh, "TTF_RLP x 1" on one in €/MWh) is ten times the factor, and a factor past the cap stored before it is not billed, the card's standing in. See `manual_rate.py`. |
| `dso` | DSO | Narrowed to the postcode's DSOs when it resolved, and skipped when one is left: every postcode with gas names a single DSO, and Brussels has only Sibelga. |
| `custom_energy`, `custom_network` | The typed card | Only for the custom supplier. The energy step also asks, optionally, whose contract it is (`custom_supplier`), which prices nothing and is dropped at a change of contract. Every figure required, a text field read like the household's factor, from 0 to 10 000; a refused one brings the form back as typed, the sheet box as ticked. The Brussels levy only in Brussels. The energy contribution and the Walloon connection fee are not asked, since the law sets them for every month billed; an older entry's typed figures for them go when it is saved. The network step starts with a box, off by default, that takes the T1 and T2 terms and the metering off the DSO's tariff sheet of each delivery year instead (`network_sheet.py`); the figures typed stand in until a sheet is read, and the transport stays as typed. |
| `household` | Annual consumption, Brussels meter caliber, gas meter, conversion factor, card archive, daily ranking | The consumption goes up to 1 000 000 kWh, the top of T3, or 150 000 kWh on the custom supplier, whose card types T1 and T2 only; a measured year past it still falls in T3, which that card cannot price. A NaN, which the number field's bounds let through from a client other than the frontend, brings the form back with `invalid_number` and the volume the entry had; so does one under 100 kWh, with `volume_too_small`, since the number field reads a Belgian thousands dot as a decimal point (11.280 comes as 11,28). The caliber only in Brussels. The factor (kWh/m³ from the bill) is a text field read with a decimal comma or point, since a browser number field refuses the comma Belgian bills print or sends it on empty; a value that is not digits with one comma or point, or falls outside 9 to 13, brings the form back with it as typed and the error `invalid_factor` (`invalid_number` on the other forms). It is suggested rather than defaulted, like the meter, so a cleared one is removed: given, the entry converts with it and saves; left empty, the flow moves to `station`. The card archive cannot be off when the contract, or an earlier one of this year, is with a supplier whose cards are page images (`images_only`, Ecofix). |
| `station` | Reception station | The stations Atrias gave a value in either of its two latest months, plus the entry's own station when it is in neither, so its settings save without another pick. If Atrias cannot be read, an entry that names its station already keeps it and saves; otherwise the flow moves to `factor` with an error. |
| `factor` | Conversion factor | Only when Atrias cannot be read for an entry that names no station. Read like the household field. Left empty, the flow moves to `station` again. |

The entry's title is the contract's label. Everything is stored in
`entry.data`; the options flow writes it back and the update listener
reloads the entry. A rename of the gas meter or the Eneco bill sensor the
entry names, seen in the entity registry while the entry is loaded, is
written into `entry.data` the same way (`__init__.py`), since the recorder
moves the statistics to the new id.

## The options menu

- **Edit settings**: the setup steps, pre-filled. Another supplier or region
  leaves out the contract's start date, tariff card date, end date, count from
  start and typed figures, since the new contract was signed on none of them;
  a start date on the day of a change of contract recorded this year stays,
  so correcting that change's supplier keeps it. Another product of the same
  supplier leaves out the same terms, the dates only where they are
  submitted as the form shows them, a value changed being the new product's,
  and the count from start with the start date. To keep them for a product picked by mistake, pick it, then
  enter them again in a second Edit settings.
- **Compare another contract**: pick a supplier (the custom supplier, with
  no card of its own, is not offered, nor the social tariff, which only a
  protected household can be on) and a contract; both it and
  the household's own contract are quoted (`compare.quote_contract`) and
  shown side by side, numbered cheapest first as the ranking is, the own one
  on the card the entry holds, with its signing card's and typed figures,
  or a custom entry's typed card. Nothing is saved.
- **Compare every contract**: a progress step ranks every contract sold in
  the region, the social tariff and the contracts not open to every household
  (`Contract.unranked`) left out (`compare.rank`, 120 s budget, three cards at a time, one
  supplier's in turn so a page or card they share is read once, and the
  household's own contract quoted the same way as above), then the ranked
  table with the household's own row in bold. Nothing is saved. When the
  entry's daily ranking already holds today's (`coordinator.daily_ranking`,
  whose rows keep the price per kWh, the ~ and the OCR mark the table
  shows), that ranking is shown instead (`compare_all_stored`), without the
  contracts it could not price, and a *price again* box ranks live. A
  ranking an older release stored without those fields is never shown.
- In both tables an indexed contract is priced at the month's own index
  value once its supplier has published it, else at the month before's,
  which most cards are set at, else at the price its card prints; an index
  published per quarter at the quarter's or the quarter before's. An index
  set before delivery skips the month or quarter before, and none is priced
  at an older value: suppliers publish on their own schedules, so the rows
  would sit on different months. The household's own contract signed on
  another index than its card's, which prints no price on it, is priced at
  that index's newest value instead, as its running costs are
  (`compare.quoted_leg`). A ~ marks a provisional price,
  `OCR` a card published as images, quoted on the card archive's
  reading of it when the entry lets the archive be read
  (`month_cards.current_card`), and a † the household's own product no
  longer sold, as the product list marks it.
- **Record a change of contract**: the first day of the new contract, and
  whether the contract left was a renewal, kept on it as `renewed` for the
  fee it owes when left early ([the pricing
  model](pricing-model.md#the-fee-of-a-contract-left-early)). That is not
  asked of a contract that began on a recorded change from another supplier,
  which cannot be a renewal; it is after the social tariff or a typed card
  that names no supplier, which do not say whose they were. The current
  settings become an earlier contract ending the day before
  (`contract_periods.record_switch`) and the supplier steps set up the new
  one, without the old contract's tariff card date, end date or typed figures.
  A renewal is recorded the same way, for the same product too: under *Edit
  settings* a new date reprices the months before it.
  The date must fall in this year, after the current contract's start and
  the last recorded change, so the contract it closes supplied a day, and
  not in the future. A contract closed on 1 January has no day in the year
  and is billed for none; it is kept for how long the household has been its
  supplier's customer, which a minimum fee can count from.
- **Remove the last change of contract**, offered while the last change
  recorded falls in this year: it names the change and the contract it
  closed, and on submit (`contract_periods.remove_last_switch`) that
  contract is the current one again with what the change kept of it
  (`PERIOD_KEYS`); the new contract's settings go, its end date too, since
  a change keeps none for the contract it closes. The household's settings
  and the earlier changes stay. A change recorded with the wrong date is
  corrected by removing it and recording it again; a new one cannot be
  earlier than the last. The form has no field, so the step itself checks
  that it was submitted and not reached by the menu choice sent twice. An
  entry changed in another window since the form was shown ends the dialog
  and removes nothing (`entry_changed`): the change the form named may no
  longer be the last one.
- **Check an Eneco bill**: offered on an Eneco entry only. An entity
  selector limited to the sensors of the `eneco_be` integration; any sensor
  but its Last yearly bill (`*_last_bill`) is refused
  (`eneco_bill_not_a_bill`), and so is an electricity meter's
  (`eneco_bill_other_energy`). Saved as `bill_entity`, removed when the
  field is cleared, and dropped by a move to another supplier. It prices
  nothing, so it is left out of the settings digest (`_settings_digest`)
  that held figures, the stored ranking and the history stamps are keyed
  on.
