# The coordinator

`GasCoordinator` (`coordinator.py`) is a `DataUpdateCoordinator` ticking
hourly (`UPDATE_INTERVAL_MINUTES`). This page follows one tick and what the
coordinator keeps between them. The card, the inputs it is priced with and
the store are mixins of it (`coordinator_card.py`, `coordinator_inputs.py`,
`coordinator_store.py`), and it is built on `_RefreshBase`
(`coordinator_refresh.py`), which runs the ticks.

A refresh is a task of the entry's own (`_async_refresh`), so it goes on to
its end when the caller waiting for it is cancelled: an automation turned
off, reloaded or started over, or a browser tab closed during the Repairs
card's retry. Home Assistant marks an entry failed whose refresh is
cancelled, and arms the hourly tick anew. The next refresh waits for the one
left running, whose caller held the lock. Only an unload or a stop ends one
early. The setup's first refresh stays in the setup's task, to be cancelled
with it.

## One tick

`_async_update_data` runs `_tick` and, success or failure, syncs the Repairs
cards (`issues.sync_issues`).

1. **The card** (`_refresh_snapshot`). It is fetched when there is none, when
   the refresh button or service forced it, when the card in hand came from
   the Store or stands in from the card archive, when the supplier's probe
   key changed, without a probe when it is 24 hours old, and, probe or not,
   when its month is over. The probe is asked before every fetch, so the key
   a card was fetched under is kept.
   It is read through `month_cards.current_card`: a card published as page
   images, which no reader here reads, is priced on the card archive's row
   for the running month, which the archive read with its OCR engine
   (`card_source` `ocr`, the `card_read_by_ocr` Repairs card); that reading
   is asked for again on the same schedule and once a day besides, since the
   archive reads a card reissued in the month after its key moved. Until the
   archive reads a new month's card, its reading of an earlier one, held,
   restored from the Store or standing in, is a wait rather than an
   unreadable card. A card put up before its month began gives way to the
   running month's own card from the supplier's archive or, for a supplier
   that keeps none (Dots), from the card archive, where it has one; an
   archive that fails to answer fails the fetch, asked again next tick.
   With neither, the running month's card in hand is kept over the early
   one until the month ends.
   A card linked for the region that reads as another region's
   (`OtherRegionCardError`, Bolt's of January 2027) is a failed fetch as any,
   but while the probe answers the key it was fetched under it is fetched
   once a day, or on a press, and not on every tick (`_current_card`).
   The fetch has 180 s (`CARD_FETCH_BUDGET_S`, twice Bolt's slowest path
   measured on a Raspberry Pi 4); one that runs past it is given up like a
   network failure.
   A failure keeps the card in hand and records `last_error`; a failure a
   retry will not fix raises the `extractor_failed` card, or the
   `extractor_card_missing` card when it found no card at the address, and
   a network failure or timeout counts towards `extractor_unreachable`
   (`unreachable`, two in a row), which leaves the other two as they were
   while it shows, so an ignored one stays ignored. An answer ends the
   run: a fetch the site answered, the probe answering with the card in
   hand, so nothing is fetched, or the wait on the card archive's OCR
   reading, which counts towards neither. A probe answering with a card
   still to fetch leaves the count to that fetch. The first of a run
   records its day (`failing_since`): from the 1st to the 5th of a
   month a run that began that month raises neither card while a card
   prices the entry (`issues.MONTH_START_HOLD_DAYS`). An error
   no extractor raises on purpose (a parser meeting a page it does not
   expect) is failed the same way, through `providers._pdf.guarded`, its
   message logged as a warning and its traceback at debug; a probe raising
   one is no signal, and is logged the same way. `last_error` and every
   warning hold at most 500 characters of a reader's message. With no
   card at all, one unconfirmed for 24 hours or one whose month is over,
   the card archive is asked for its latest row (`_adopt_archived_card`),
   whether the fetch failed or the supplier answered with the card of a
   month over. A row that does not name the household's operator is as good
   as none, and so is one answer that is no row, such as a page in its place:
   the month before's is taken until the next tick asks again. A second such
   answer ends the look back. The row is taken when it is of a later month,
   or of the same one, says something else and was read (`_seen_on`) on a day
   after the card
   in hand was last confirmed (`_outdated_by`), and an answer whose month is
   over does not take its place. A card with no end date (Bolt's variable
   ones) is never over. With still no card the
   tick writes the Store, so the next setup retry counts the failures on, and
   raises `UpdateFailed`, which is what makes a first setup retry. A card read
   that cannot price the household fails setup too, and Home Assistant
   tries again every 80 s: the Store names the release and the settings it
   was read for (`unpriced_for`), and within the hour a retry prices it
   again instead of fetching it and the index values anew. The expert
   custom supplier builds its card from the entry instead, and a contract
   the supplier withdrew fetches nothing: the card held, or when none is
   the card of the last month it was sold (`last_month_sold`), from the
   card archive where the entry reads it, else from the supplier's own
   archive, prices it and never goes stale, its network off its DSO's
   sheet from the year after its own (`network_sheet.takes_network_sheet`).
   A card another release stored
   is asked for there once more after an update (`_reread_last_card`), as
   the month cards are, since that release may have read it short of what
   this one reads (the fields the month's VAT rate is applied to, named
   since 0.3.10); it stays where no card is found, and a failure that may
   recover is asked again on the next tick, after a restart too: the Store
   keeps the mark (`reread_last_card`) beside the release it names, which
   the first write after the update already makes this one.
2. **Index values** (`_refresh_index`), twice a day, from the supplier's own
   publication. A failure keeps the table held, or with none held and a
   failure a retry may cure (network, storage, HTTP 5xx, 403, 408, 429) is
   asked again on the next tick. A value held for a closed month stays
   when the publication no longer gives it (`bill.merged_index`), as a
   value printed on a card does once the card leaves the supplier's
   listing; the running month's and later ones are the publication's own.
3. **Calorific values** (`_refresh_calorific`), daily, for a household that
   converts on its reception station: every month Atrias lists since
   January of last year, only the months not held yet. Atrias's key or month
   list failing is asked again on the next tick; a month file failing is
   too, while nothing is held for the station and a retry may cure it.
   Then **the excise law** (`excise_law.ensure_excise_law`), daily for the
   whole process, from Justel, and **FPS Finance's excise tariff**
   (`tarbel.ensure_tariff`), the quarters the notices set, the same way: a
   failure keeps what is held (read before, or restored from the Store) and
   is asked again six hours later. An
   entry billing a Flemish contract this year, the current one or one it
   left before moving, then reads **Fluvius's gas tariff sheet**
   (`fluvius.ensure_tariff_sheet`) of this year, once for the process,
   with the same six hour wait after a failure. An entry whose card takes
   its network off its DSO's tariff sheet this year, a custom one ticked so,
   a withdrawn contract's last card past its own year or a Belvus one, whose
   cards of January to April may print the year before's, reads that sheet
   of this year (`network_sheet.ensure_network_sheet`), the year before's
   standing in until the year's is published, and `PeriodBilling.fill` does
   the same for an earlier such contract of the year, once its card is
   held (`PeriodBilling.sheet_cards`).
4. **Past months' cards** (`async_fill_month_cards`) for every closed month
   the current contract supplied this year, a withdrawn contract's months
   after its last card excepted (`published_months`: `_month_card` answers
   those months with the last card, as `PeriodBilling` does for an earlier
   contract), the signing month (and the signing day, for a supplier with
   `fetch_on_day`; the last card's month alone for a contract supplied from
   after it was sold, `signing_keys`) and the closed months of the bill to
   check (`_bill_months`), and (`PeriodBilling.fill`) the earlier
   contracts' own, each from the card archive, else the supplier's archive
   (`MonthCardCache.card`). A signing
   day or month, and an earlier contract's month, is asked for once it is
   over in Belgium (`card_key_due` on `belgian_today`), not by Home
   Assistant's date: east of Belgium that turns while a card can still be
   uploaded for the day. The card in hand is filed under its own month at
   each tick (`_keep_card`): the month it ends with, or for a card in force
   until another replaces it the last one it was known in force in
   (`_card_month`): when the supplier served it, or the month of the
   archive's row. An earlier contract's is filed as it is read
   (`PeriodBilling._current_card`). A card with no end date is filed under no
   month before the one it names, and an older version of it does not replace
   the one filed (`MonthCardCache.keep`). Such a card stands while neither
   archive answers, and where neither has the month (Dots's with the card
   archive kept out), is asked for once a day as an absent month is, and
   gives way to their answer. The first
   tick does this in the background, because it is what setup waits on, and
   prices again on them when done (`async_reprice`), without asking the
   supplier or Atrias again.
5. **The meter** (`_read_meter`): the configured sensor, else the first gas
   source of the Energy dashboard (`discover_energy_gas_meter`, which knows
   the dashboard's settings as stored before and since Home Assistant 2027.1
   and warns when they hold no list of sources), read as daily changes from
   sixteen days before today's date last year (`running_costs.meter_start`),
   which covers this year, the rolling year and the year-end projection, and
   the day before an outage that date falls in; nothing before is read.
   Setup's own tick reads no meter: Home Assistant waits on it, with 300 s
   for every integration together, and a year of statistics can take
   seconds on a database on a NAS. That tick publishes the figures the last
   tick that read the meter left (`_held_for`): the measured volume, and
   the year's and month's costs and volumes while they still cover this
   year and month, were priced under the entry's settings and were read off
   the meter in use. Setup then starts the tick that reads the meter in the
   background (`async_reprice`, `meter_reads_pending`), which asks neither
   the supplier nor Atrias again, seconds after its own tick did, unless a
   fetch was forced meanwhile. It and the past months' reprice each run
   only while their work is still to do, so whichever runs first reads the
   meter for both: a restart whose past months' cards are all in the store
   reads it once, and cards fetched again land later and are priced by a
   second read. Where the card cannot price the volume setup's tick has,
   held or typed, setup's tick reads the meter after all, since the
   measured volume may fall in a tier the card does price. A tick that
   finds the energy manager still loading, where discovery gives no count,
   reads no meter either: it publishes the held figures as setup's tick
   does, for the meter they were read off, keeps them in the Store and
   leaves the meter card alone. It does not leave `meter_reads_pending`
   set, since before Home Assistant 2026.7 a load asked for after one that
   failed never ends: the ranking and the price history go ahead on the held
   volume, or the typed one when none is held, and the next tick that names
   the meter reads it. A load seen to fail is logged and reads as a dashboard
   without a gas meter; from 2026.7 the next tick loads again. A read the
   recorder fails (`meter_error`, the `meter_unit` card) is held the same way
   as a slow load: the last figures stand for that tick, priced on the held
   volume, rather than unknown, and the Store keeps the figures of the last
   read that answered.
   A meter that gets no more statistics (`no_statistics_cause`: no state
   and no entity registry entry, disabled or left out of the recorder, or no
   state class) is not held: with none its costs stay unknown as before a
   first read, with some that ended over a day ago they go on without gas,
   and `meter_error` names the cause.
6. **The bill** (`_build`): the measured rolling year replaces the typed
   volume where there is one, the current contract's months are walked from
   its first day this year, earlier contracts are billed on their own cards,
   and the current price is the current month billed at zero kWh. A past
   month whose own card cannot price the household is billed on the current
   card; when the current card cannot either (its DSO row or the tier is
   missing), the tick records `last_error`, writes the Store, so a setup
   retry does not count on a failure count the fetch reset, and raises
   `UpdateFailed`.
7. **The daily ranking** (`maybe_rank`), when the entry asks for it, once a
   day at a minute derived from the entry id, in the background, never
   before the meter read setup starts after its own tick has landed, nor
   before the first tick's month cards have, the signing card that prices
   the household's own row among them. A time
   listener starts it at that minute; a tick after it catches a day the
   minute was missed on, or came before a tick had asked for the day's card
   and priced on it, unless Home Assistant does not poll the entry. A stored
   ranking made for another contract, or under other settings, is not
   restored, so a change of contract or of the household's settings ranks
   the day again. The household's own row is
   quoted on the card in hand with its signing and typed figures, the same
   way as every other row. A sweep that priced no other contract is not
   kept, so the next tick tries again.
8. The Store is written. A write that fails, on a full disk or a storage
   folder that cannot be made, is logged and costs the tick nothing: the next
   one writes again.

## What is kept, and where

The entry's Store (`.storage/be_gas_prices.<entry_id>`) holds the last card,
when it was fetched, how many fetches of it failed in a row and whether it
was found unreadable or missing, the index table, the calorific values of the
configured station, the past months' cards, the price-history stamp, the last
daily ranking and the figures the last meter read gave, with the meter,
settings, year and month they were read and priced for. The failure count,
the day the run began, the network failures in a row and the unreadable and
missing marks, kept for the supplier, contract and region the card is fetched
for, carry the `extractor_unreachable`, `extractor_failed`,
`extractor_card_missing`, `extractor_unreadable` and
`extractor_unreadable_no_prices` Repairs cards
across a restart, so one the user ignored stays ignored, and across setup
retries with no card, so `extractor_failed` is raised there
too. A blob of an older snapshot schema, down to `SNAPSHOT_SCHEMA_FLOOR`,
is read as it is, so a bump that adds a field keeps the stored cards and the
archive's rows not yet rewritten: the card is asked for again at once and
kept only while no fetch succeeds. A blob of a newer schema or below the
floor is dropped. The past months' cards another release of the integration
stored are read again, even across a restart, so a release that reads a card
better reaches them, and kept when no card of the month can be found any
more. A release that refuses a card an older one misread raises the floor to
its schema, which drops them all. A stored index value or calorific value
that is no finite number is left out: the Store writes a NaN or an infinity
as null, on which the restore failed setup at every start. The calorific
value's month is then read again.

The Repairs cards outlive an unload. A reload is an unload and a setup, and
saving the settings is a reload: a card deleted at the unload lost the
user's choice to ignore it, and the first tick raised it afresh. That tick
deletes the cards that no longer hold instead, the meter's two once the
meter is read. Where no setup follows, the cards go with the entry: when it
is disabled, on the signal Home Assistant sends as the entry stops, loaded or
with its setup still retrying (`_entry_changed`), and when it is removed
(`async_remove_entry`). An unload waits for a write of the Store under way
(`async_written`), and none starts once it has begun (`_set_up`): the thread
writing it cannot be stopped, and it put the file of a removed entry back.

## Staleness

`snapshot_stale()` is true once the card is a week old (a week without a
successful fetch, or a probe answering the key of the card in hand, which
counts as one) or a week past the last day it prices (a supplier that has
not published a new month). A card the archive gives, in place of the one in
hand or the same, is a day old, since the archive reads every card once a day,
and an earlier month's as old as the end of that month. It raises the
`snapshot_stale` Repairs card,
whose fix flow fetches again at once and keeps the card when the card in
hand is still stale, saying whether the fetch failed or the supplier still
serves the card of a month over.

## Services and the button

- `be_gas_prices.refresh` and the *Refresh tariff card* button fetch the card,
  the index values and the calorific values whatever their age, in a tick
  that waits for the one running to end rather than a requested refresh,
  which Home Assistant drops when a long tick holds the lock at the end of
  its cooldown. A full tick that checks its card after the press, past the
  supplier's probe, makes the fetch for it, so one press fetches once; a
  card already being fetched when the press comes is the one it gets, unless
  that fetch fails, when the press makes one of its own. Index or calorific
  values already being fetched are the ones it gets; if that fetch fails,
  they are retried when any failed fetch of theirs would be. The service
  returns once the fetch is done, so what follows it reads the prices it
  gave; the button does not wait. The fetch is made even when the caller is
  cancelled before its turn. Settings saved meanwhile end it with the
  coordinator, and the service and the Repairs card's retry then return once
  the entry is set up again (`async_settled`). The service is for
  administrators only
  (`async_register_admin_service`); an automation, which has no user, can
  call it too. The button, which any user who is not read-only can press,
  is refused with the translated `refresh_pressed_recently` error within
  `MIN_FETCH_INTERVAL` (15 minutes) of the last full tick, or while a fetch
  it or the service forced is still to be made. The error gives the time
  the last full tick began and the time the next can, rounded up to the
  minute.
- A refresh that is not forced and not a reprice, within
  `MIN_FETCH_INTERVAL` of the start of the last full tick, runs no tick:
  `_async_update_data` returns the data it holds, or raises `UpdateFailed`
  again when the last tick failed, so the entry is not marked recovered
  with nothing tried. Nothing is probed, fetched, priced or read. Home
  Assistant's `update_entity`, which any user who may control an entity can
  call, runs the debounced refresh, at most one every ten seconds, and each
  was a full tick: the supplier's probe, and the card whenever
  `_card_is_due`. The hourly tick goes through the same check and is never
  held by it: Home Assistant arms it `UPDATE_INTERVAL_MINUTES` after the end
  of the last refresh, on the loop clock the interval is counted on.
- `be_gas_prices.backfill_statistics` rewrites the price sensors' hourly
  statistics from a start date (default: the start of the year's window) to
  the newest hour the recorder has compiled, which after a restart can be
  hours behind the clock until its catch-up runs, never before the last recorded
  change of contract, whatever its year, nor before a contract start date
  of 1 January or of an earlier year: the hours before it were the
  earlier contract's. A month before the year's window is priced on
  its own card only, fetched for the occasion, and skipped where none is
  found. A start date before 1 January of last year is refused, the index
  values read off cards (Trevion, Belvus) reaching no further back, and so
  is one in the future.
  `clear: true` deletes a sensor's statistics in full right before its rows
  are written, and requires an `entry_id`: a run that fails or is stopped
  before deletes nothing. A sensor with an hour from the start date on left
  out, an earlier contract's or in a month before the window whose card is
  not read just now, is only overwritten and named in the answer
  (`not_cleared`). The last day is written once more at
  the end, since a clear also takes an hour the recorder compiled on the way.
  The service also rewrites the year's cost over the year's window, whatever
  the start date, and a clear leaves it alone: deleting it would take the
  years before with it.

## The automatic price history

`backfill.backfill_once_a_year` runs after each update once a tick goes to
read the meter (never while setup's own tick, which reads none, is all there
is; one still waiting for the energy manager draws on the held volume, or the
typed one when none is held), from the start of the year's window
(`window_start`: 1 January, or the contract start when the entry counts from
it, or that of an earlier contract of the year that counted from it, so a
switch recorded or removed leaves the year's `last_reset` where it was), and
does nothing unless what the year is drawn from has moved: the calendar year,
the entry's settings, each past month's own card and the current card as read
(so a card read again after an update redraws it), and the index values and
calorific values (so the value of an index that lags the supplier's others
redraws it when it lands or is revised), the figures of the law (so a release,
a Justel or FPS Finance read or a Fluvius sheet that gives another month's
redraws it), the network a contract of the year takes off its DSO's tariff
sheet, a custom one ticked so or a withdrawn one past its last card's year,
month by month (so a sheet read after the history was drawn, or
changed, redraws it; left out where no contract takes one), and the tier the
measured volume falls in (so a year that crosses into another tier redraws its
hours on it; the excise blend within a tier, a few hundredths of a cent, does
not). It is stamped in the Store once the recorder has written the rows, so a
stop or a reload before that draws them again, and skipped where Home Assistant runs no
recorder. A price sensor the recorder never compiles, disabled or excluded
from it, gets no rows (`gas_meter.compiled`, the check the cost history
makes), from the service either, and a clear leaves what it holds alone.

## Last year's months settling

The yearly backfill reaches back to the start of the window only, so a month
before it keeps the price its sensors showed: December, priced on November's
index or calorific value while it ran, once January has begun.
`price_history.settle_price_history` runs after the cost history, once a day,
and checks the last twelve closed months, none before the watch began
(`price_history_since`: the running month when it first ran, or the month
after the running one when the store was written under other settings) nor
before the present terms (`terms_start`: the contract start, the month of the
tariff card date and the last switch, rounded up to a whole month). Where
the running card, through `_energy_for`, is neither on an index nor at an
estimate and no station prices the cubic metre (`may_settle`), nothing is
fetched and nothing settles. Otherwise each month is read on its own card
(`month_figures`), the month's card fetched as the backfill fetches it; one
with none held, or with nothing that settles after the month (a fixed price
on a factor typed by hand), is left alone.
A month is settled once `is_provisional` no longer holds on its own card and,
where a station prices the cubic metre, its calorific value is its own; its
figures are the energy leg's kind, the price of one on an index or an
estimate with the month of the index value and whether it stands in, and
the month of the calorific value: one held is never fetched again, so the
month tells it.

A settled month whose figures are not the ones held for it is written again
by `backfill_prices` up to its end, where the recorder holds rows of any of
the compiled price sensors at either end of it (`_holding`, each sensor
asked on its own by `_held_in`: one enabled since holds none of the month
while the others hold it; a month none holds is only noted, and one a
sensor did not answer for is left for the next day). The figures are kept
once every sensor holding the month got every hour of it (743 or 745 at a
change of clock), the price per cubic metre only where the month has a
factor to write it on. A month still to settle 14 days after it closed
(`UNSETTLED_AFTER`) is written on what is known, marked open, and written
again when its figures move; a month kept settled is never written back to
an open state, as after an index list that did not read. A month in the
year's window is the yearly backfill's: its figures are only noted, once its
stamp says the window was drawn on what is priced now. The check is stored
under `price_history` with the day it last ran and the settings digest the
coordinator was built with, so an edit saved by the coordinator it replaces
is not taken for the new settings. The meter is left out of that digest, as
the bill to check is: the tier its measured year picks drifts with no edit
and is not watched, and a renamed meter is followed into the settings.

## The automatic cost history

Home Assistant counts a new `TOTAL` sensor's statistics from its first value,
so without this a monthly graph of `current_year_cost` on a fresh entry starts
at the install. `backfill_cost.backfill_cost_once` runs after the price
history and writes the sensor's hourly rows from the start of the year's
window to the newest hour the recorder has compiled, on the bills of the last
tick: each bill's gas spread over its days' hours as the meter's hourly
changes rose (a day the meter fell on weighs what its daily change, the one
the bill counted, gives), each day's share of the fixed costs at its local
midnight, as the sensor counts it. The last row is then the sensor's figure.
It waits for a tick that read the meter and knows the cost (setup's own tick
holds the figure without its bills), for the sensor to be registered, and for
the recorder to have compiled some of the sensor's own statistics, which it
does within five minutes. A sensor the recorder never compiles, disabled or
excluded from it, is not written at all (`gas_meter.compiled`): no tick
would find those statistics.

The rows are joined to what the recorder compiled from the live sensor: they
continue the total recorded before the window (last year's whole bill, on an
entry that ran through it, since the compile carries its total on across a
new cycle; the last hour recorded before the window, which for one opening
at a contract start in the middle of a month can lie in the month before,
`_total_before`), and the recorder moves the sensor's own rows, short-term and
hourly, onto the imported total in its own queue: a sum adjustment from the
start of the window, queued ahead of the import, so a row it compiles
meanwhile is moved with the rest. The adjustment is what the reads found
between the two totals, so two joins that read before either was written, a
tick's and a service call's, moved the rows twice: one join of a sensor runs
at a time, and it holds until the recorder has committed what it queued.
The sensor's total is read off its newest five minutes, the row the compile
carries on from, and only when that row is of the window's cycle (its
`last_reset`, `_live_anchor`). Once the window has moved (the contract start
edited, the year counted from it or no longer, New Year) the newest row
stays the cycle before's until the sensor's next five minutes compile, and
the compile then adds the new figure on top of that cycle's whole total:
joined to the old row, the hour after the last one written rose by the old
cycle's cost. Nothing is written until then, and the next update asks again.
When the recorder does not answer one of those reads nothing is written. It is stamped in the Store on what the price
history is stamped on and the meter, so it runs again when either moves.
With an earlier contract of the year the stamp also holds what that
contract is priced from (`PeriodBilling.priced_from`: its months' cards, its
signing card, today's card of it and its supplier's index values), which the
entry's own stamp does not: the month a contract was left in stays
provisional until its supplier publishes that month's index, and its hours
are drawn again when the value lands.
