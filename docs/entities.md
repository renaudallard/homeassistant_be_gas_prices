# Entities, services, diagnostics and Repairs

Every entity of an entry hangs off one device named after the entry. The
icons of the entities and services are in `icons.json`; a cost sensor and
the contract end date keep their device class's icon.

## Sensors

| Key | Unit | Value |
| --- | --- | --- |
| `current_price` | EUR/kWh | The all-in price of one kWh this month. Attributes: `tier`, `annual_kwh`, `annual_kwh_measured`, `index_value`, `index_month`, `index_stand_in` (true while the index value is not the supplier's own settled one: another supplier's publication standing in for it, as Trevion's TTF_RLP for energie.be's, the value TotalEnergies' own cards were priced at, or Bolt's value for the month just closed on the first two days of the next), `price_provisional`, `card_month`, `valid_until`, `card_source` (`live`, `cache` from the Store, `archive` for a row of the card archive, either standing in while the supplier cannot be read or still serves the card of a month over, or its reading of a card no reader here reads, `ocr` for the card archive's reading of a card published as images), `source_url`, `snapshot_age_hours`, `snapshot_stale`, `last_error`. |
| `current_price_m3` | EUR/m³ | The same per cubic metre at this month's conversion factor. For an Energy dashboard gas source in m³. |
| `energy_component`, `network_component`, `taxes_component` | EUR/kWh | The three parts of `current_price`, VAT inclusive. |
| `fixed_costs_eur_per_year` | EUR | Supplier fee, distribution fixed term, metering and Brussels levy for a year, each an attribute, as billed today: no supplier fee while the card the contract was signed on waives it (`bill.fee_waiver`). |
| `supplier_fixed_fee_eur_per_year` | EUR | The supplier's part alone, 0 while it is waived. |
| `conversion_factor` | kWh/m³ | The factor in use and where it comes from. |
| `current_year_cost` | EUR, `TOTAL`, monetary | The year's running bill, each month on its own card; `months` attribute with each month's parts (`left_early_eur` within `fixed_eur`, on the last month of a contract that owed some of its yearly fee when it was left), `months_on_current_card` naming the months billed on another month's card, the running one for an earlier contract alone, and `unpriced_contracts` naming any earlier contract of the year that could not be priced. The state is unknown until it is: short by a whole contract, it would read on the recorder as a drop and then a rise. |
| `current_month_cost` | EUR, `TOTAL`, monetary | The running month, with `unpriced_contracts` naming an earlier contract that supplied part of it and could not be priced, which leaves the state unknown, and `months_on_current_card` naming the month where one is billed on another month's card. `energy_eur`, `network_eur`, `taxes_eur` and `fixed_eur` are its parts, VAT included, which add up to it but for rounding. |
| `year_to_date_consumption` | kWh | What the meter recorded this year, from the contract start when the entry counts the year from it, the days of an earlier contract that could not be priced included. |
| `projected_year_cost` | EUR | Shown as *Rolling year cost*. The rolling year: the volume of the 365 days before today at today's price plus a year of fixed costs. Without a rolling volume the yearly volume typed at setup stands in, as it does for the tier; `volume_basis` is `measured` or `entered`. Unknown only on a tick that read no meter and holds no figures from one that did, since it cannot tell which applies. |
| `projected_year_end_cost` | EUR | The year so far (from the contract start when the entry counts from it) plus last year's remaining days at today's price, with `unpriced_contracts` as the year's cost has it, and unknown when the year's cost is. |
| `projected_year_consumption` | kWh | The year so far (from the contract start when the entry counts from it) plus last year's remaining days. |
| `rolling_year_consumption` | kWh | The 365 days before today. |
| `contract_end_date` | timestamp | Only with an end date set; removed when the date is removed in the settings. |
| `potential_saving` | EUR | Only with the daily ranking on, removed when it is turned off: the cheapest contract's saving against the household's own (on the custom supplier, its typed card, quoted beside the ranking), the ranking as an attribute. Monetary with no state class, so no long-term statistics are kept of it. |
| `bill_check` | | Only on an Eneco entry with an Eneco bill named in the options (`bill_entity`), removed when it is cleared: how many lines of the bill the Eneco integration's last bill sensor shows are `off` (`bill_check.py`). Attributes: `issued`, `period_start`, `period_end` and `lines`, each with `label`, `section`, `start`, `end`, `unit`, `billed` and `priced` (EUR per unit before VAT), `status` (`ok`, `off`, `not_compared`) and `reason`; `lines` is kept out of the recorder. Unknown while that sensor shows no bill. |

The running costs report `unknown` until a gas meter is readable. Right after
a restart they show the figures they showed before it, without their per-month
attributes, until the meter is read in the background; one for a month or year
that has ended since, or after a setting was edited or the gas meter changed,
reads `unknown` until then.

## Button

*Refresh tariff card* (diagnostic): fetch the card, the index values and the
calorific values, by the update running if it has yet to check its card,
else by the next one. An update running to read the meter after startup
checks none, so the next one does. It forces at most one fetch a quarter of
an hour after the last update that asked the supplier, the setup's included
(`MIN_FETCH_INTERVAL` in `coordinator.py`): any user who is not read-only can
press a button, and pressing in a loop fetched in a loop. A press within that
time is refused with the translated `refresh_pressed_recently` error. Home
Assistant's `update_entity` on any entity of the entry is held to the same
interval, with no error: within it the update asks nobody and the entities
keep what they show.

## Services

- `be_gas_prices.refresh` (`entry_id` optional). Registered with
  `async_register_admin_service`, as the backfill below: every call fetches
  the card, the index values and the calorific values again whatever their
  age, so a user who is not an administrator is refused; an automation is
  not.
- `be_gas_prices.backfill_statistics` (`entry_id`, `start_date`, `clear`),
  returning the rows written per statistic, `current_year_cost`'s included,
  and as `not_cleared` the price sensors a `clear` only overwrote, with how
  many of their hours are an earlier contract's or could not be priced.
  It is registered with `async_register_admin_service`, so a user who is not
  an administrator is refused; an automation, which has no user, is not.
- `be_gas_prices.bill_cost` (`entry_id`, `start`, `end`), response only and
  admin only (`bill_cost.py`): the closed days from `start` to `end` billed
  as the running costs bill the year, on the current contract only, from 1
  January two years back at the earliest. It answers `cost` (VAT included),
  `kwh`, `days`, `days_on_record`, `first_day_on_record`, `covered` (every
  day from the one before `start` to `end` on record, the hourly rows
  ending at `start`'s and at the day after `end`'s local midnight held, no
  total started over in between, and the signing card held, or held by
  nobody and its figures typed), `annual_kwh`,
  `months_on_stand_in_card`, `signing_month_not_read` (the month of the card
  a fixed or indexed contract was signed on, where reading that day's card,
  or that month's once over, failed just now, the site or the card archive not
  answering, or a page answered at the signing day's card's own address, so
  each month was billed off its own card, or off the signing month's where
  only the signing day's read failed; a card that does not parse counts as
  none published, asked again a day later; null otherwise),
  `months_on_own_card` (every month asked where that month is over and no
  card of it is held, so the energy and the fee are each month's own card's
  for good, unless the household typed the price, or the factor and base,
  and the fee; empty otherwise), `provisional_months`
  and each month's `kwh`, `days`, `energy`, `network`, `taxes`, `fixed` and
  `total`. The Eneco integration reads `cost` and `covered`, and adds
  `months_on_stand_in_card`, `signing_month_not_read` and, from its
  2026.12.10 on, `months_on_own_card` to the reason it gives for a bill not
  covered.
- `be_gas_prices.energy_rate` (`entry_id`, `start`, `end`), response only
  and admin only (`energy_rate.py`): the energy price of each month from
  `start`'s to `end`'s, VAT included, up to 14 months after this one, as
  `months[]` of `month`, `eur_per_kwh`, `provisional` and `stand_in_card`,
  and `signing_month_not_read` as `bill_cost` gives it: the rates are then
  not on the contract's signed figures, but each month's card's as
  `stand_in_card` and `provisional` say (the card in hand for a month to
  come, or for this one while the one in hand is another month's, which a
  card without an end date no longer is once seen served this month), or the
  signing month's where only the signing day's read failed;
  `months_on_own_card` as `bill_cost` gives it, but for a fee not typed,
  which no rate holds. The Eneco integration reads `month` and
  `eur_per_kwh`, and takes no rate where `signing_month_not_read` names a
  month or, from its 2026.12.10 on, `months_on_own_card` any.

## Repairs

| Card | Raised when |
| --- | --- |
| `snapshot_stale` | The card is a week old or a week past its month. Fixable: fetch again, the card staying while the fetch fails (the flow aborts with `still_stale` and the error) or works and still gives the card of a month that ended over a week ago (`supplier_late`, naming the supplier: it is asked again every hour, and the repair stays until a newer card is published). |
| `extractor_unreachable` | Two fetches in a row the supplier's site did not answer (`_pdf.is_transient_fetch_error`, a page without links such as a bot check or a refusal included, or the fetch running past `CARD_FETCH_BUDGET_S`). While it shows, `extractor_failed` and `extractor_card_missing` are left as they were. It goes with the site's next answer: a fetch it answered, or the probe answering with the card in hand, so nothing is fetched. |
| `extractor_failed` | A fetch failed for a reason a retry will not fix. Held back from the 1st to the 5th of a month while a card prices the entry and the failures began that month. |
| `extractor_card_missing` | As `extractor_failed`, but the last fetch found no card at the address: a 404 or 410, a web page served in the card's place (`_pdf.is_missing_card_error`), or a supplier's listing that names no card for the product (`CardNotListedError`). The supplier has not published the card yet, withdrew the product or moved its cards. |
| `extractor_unreadable` | The supplier published its card as images and the card archive holds no reading of it for the month, while an earlier card prices the entry. |
| `extractor_unreadable_no_prices` | As `extractor_unreadable`, with no card to price the entry on. |
| `card_read_by_ocr` | The entry prices on the card archive's OCR reading of a card published as images (Ecofix). Informational; clears by itself when the supplier publishes a readable card again. |
| `meter_unit` | The gas meter cannot be read: its statistics are in a unit that converts neither to a volume nor to energy, it is a measurement the recorder keeps no total of, the recorder could not be queried, or the meter gets no more statistics (`gas_meter.no_statistics_cause`, asked once Home Assistant runs): it has neither a state nor an entity registry entry, it is disabled or left out of the recorder, or it has no state class. Until a tick reads it again; the costs keep the last figures meanwhile, stay unknown for a meter with no statistics, and go on without gas for one whose statistics ended, which is said once they are a day old. A sensor with a state class whose first statistics are still to come, or an imported statistic (an id with a colon) not there yet, raises nothing. A meter set in the household step and renamed while the entry is loaded is followed to its new id, where the recorder moves its statistics. |
| `several_meters` | The Energy dashboard lists several gas meters and none is set in the options. |
| `recorder_missing` | Home Assistant runs without its recorder, so no meter can be read and the costs and volumes stay unknown; it goes once the recorder runs. The price sensors are not affected. |
| `bill_lines_off` | A line of the Eneco bill checked is billed further from the rate priced here than the printing of the two explains (`bill_check.py`), with the count and the day the bill was issued. Left as it is while the bill's sensor shows no bill, as before the Eneco integration sets up after a restart, and cleared once no line is off, no bill is named or the sensor is gone from the entity registry. A sensor renamed while the entry is loaded is followed to its new id. |
| `contract_withdrawn` | The supplier withdrew the entry's contract: nothing is fetched, the last card held (from the store, else the card of the last month it was sold, from the card archive or the supplier's own archive) keeps pricing and never goes stale, its distribution and metering terms taken off the DSO's sheet of the delivery year from the year after its own, and the card suggests recording a change of contract. With no card at all the entry retries setup. |

`extractor_card_missing`, `extractor_unreadable` and
`extractor_unreadable_no_prices` were `card_missing`, `card_unreadable` and
`card_unreadable_no_prices` up to 2026.12.15, before they took electricity's
names. A card raised under an old name is deleted at setup
(`issues.OLD_NAMES`), and the first tick raises it again under its new name
where it still holds, once more if it was ignored.

Home Assistant renders a card, its fix flow and the reason that flow aborts
with as markdown, and lets links and images with an https address through.
The `error` placeholder quotes a fetch error, which can carry what a
supplier's server answered (aiohttp quotes a piece of a malformed status or
header line), or the unit another integration gave the meter, so
`sync_issues` (`issues.py`) and the fix flow's `still_stale` abort
(`repairs.py`) pass it through `escape_markdown` (`markdown_text.py`; the
`supplier_late` abort quotes no error, only the supplier's name): every
ASCII punctuation character is backslash-escaped and the text put on one line,
every run of whitespace a single space, so nothing in it forms a link, an
image or a tag, and it reads as given. The fix flow's form shows the card's
own placeholders, escaped already. The `last_error` attribute stays plain
text. The electricity and water integrations escape their Repairs text the
same way.

## Diagnostics

The download holds the entry's settings (postcode, meter, station and bill
sensor redacted), the card as parsed, the computed state, and `meter_coverage`
(`running_costs.meter_coverage`): the first day read, the rolling year's
days on record and the number it needs, and the first of last year's days
the year-end projection reads that is missing, as the last tick that read
the meter left them, or null before one or when it gave no days.
