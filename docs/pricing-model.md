# The pricing model

How a month of gas is billed, as `bill.py`, `pricing.py` and
`providers/_resolve.py` implement it. Every function here is pure: no Home
Assistant, no network.

## One kWh

```
all_in = (energy + tier_proportional + transport + excise + energy_contribution)
         x (1 + VAT) + walloon_connection_fee
```

- `energy` is the supplier's price for the delivery month (see below).
- `tier_proportional` is the distribution tariff's proportional term of the
  household's tier. The tier is chosen by the annual volume and prices every
  kWh of the year, not a slice of it ("de maniere non-cumulative, a
  l'ensemble des kWh", CWaPE): T1 up to 5 000 kWh, T2 up to 150 000, T3 up to
  1 000 000.
- `transport` is Fluxys's national transport tariff, which cards print per
  DSO or once.
- `excise` is the federal special excise, billed per slice of the annual
  volume ("tarief per verbruiksschijf, berekend op jaarbasis"): the first
  12 000 kWh at the lower rate and the rest at the higher one.
  `effective_excise` blends the two into one rate per kWh at the household's
  volume. CWaPE publishes 1,119360 c EUR/kWh for its 17 000 kWh reference
  household from August 2026, which is exactly that blend (a test pins it).
- `energy_contribution` is 0,9978 EUR/MWh excluding VAT up to July 2026 and
  zero for residential gas since 1 August 2026.
- The Walloon connection fee (0,0075 c EUR/kWh) carries no VAT, so it is added
  after VAT.

Residential cards print everything VAT inclusive, so `TaxOverlay.vat_rate` is
0.0 and the multiplier is 1. A formula printed excluding VAT is grossed up in
its parser by the residential 6 % (`VAT_RATE_REDUCED`): Bolt's, energie.be's,
OCTA+'s and the Energy Together brands' cards state no rate, and that rate
reproduces their printed prices. The parser names what it grossed
(`IndexedRates.vat_grossed`), and the month billed moves it onto that month's
residential rate (`on_vat`, in `bill.contract_leg`), as it grosses the
figures a household typed from its contract: the rate of the card archive's
VAT table (`vat_rates.py`), which the cards of the month agree on, 6 % in
every month it holds so far, and the law's 6 % in `const.py` before it has
been read or for a month before the first it holds. An entry with the card
archive option off never reads the table and bills on the one it last read.
The live check fails
when most cards that state a rate state another one than the law's. `PriceBreakdown` reports each part VAT
inclusive, so `energy + network + taxes == all_in`.

## The year's fixed costs

```
fixed = supplier_fee + tier_fixed_term + metering + brussels_levy
```

Each accrues by the day over the billed window (`days / days_in_year`). The
supplier's fee follows the energy leg, since it is part of the offer signed.
Metering is Fluvius's data management fee in Flanders, Sibelga's yearly
reading fee in Brussels, nothing in Wallonia. The Brussels levy depends on
the meter caliber, and for the smallest caliber on whether the standardised
annual consumption is above 5 000 kWh. A card whose levy table leaves out
the household's caliber cannot price it, like a card missing its DSO.

## The energy price of a month

| Leg | Price of month M |
| --- | --- |
| `FixedRates` | its price |
| `VariableRates` | the card's printed price; provisional where the row keeps a formula beside it (Dots and Sparki in archive rows an earlier release wrote), since the bill follows the formula |
| `IndexedRates` | `factor x index(M) + base` once the supplier has published the index for M; before that, at the latest value it has published (the month is then *provisional*), or at a stand-in its table carries for the months its own publication has not reached, the same index as another supplier publishes it or the supplier's own monthly means of an index it settles by the quarter (`stand_in_name`; energie.be's TTF_RLP from Trevion's, Luminus's TTF DAHW from its TTF DAH M; the index of Ecofix, Sparki and Dots, which publish none, from Mega's means of the EGSI prices they name; the "M ZTP rek gem EOD EEX" of Frank's and EnergyVision's cards from January 2027, from the RLP-weighted index their cards named before; TotalEnergies's two from the values its own cards were priced at, TTF_M's standing in for TTF_M_RLP on the months no card names that for), provisional too, as is Bolt's own value for the month just closed on the first two days of the next, while it can still move; with no value published up to M, the card's printed figure, or a signed or typed formula at the index that figure was set at |

An index is the supplier's own: Engie's ZTPDAM (ICIS Heren), OCTA+'s
ZTP RLP M, TotalEnergies's TTF_M_RLP and TTF_M each come from that supplier's
publication (`SupplierExtractor.fetch_index`), because two publishers of
"the same" market rarely publish the same figure. The stand-in of the table
above is the one exception, for an index two suppliers were measured to
publish alike. A quarterly index fills
each month of its quarter. An index set before delivery (Engie's ZTP101, a
month-ahead average) is `settled`: the card prices its month on it and the
printed price is final. A settled month the supplier's table does not hold
yet is still priced at the latest value it holds, and is provisional like
any other. With no table at all, a settled card's printed price is final for
its own month only; another month priced on it is provisional.

Which card's leg (`bill.contract_leg`): the card of month M by default, or
the signing card when the entry names a contract start date or a tariff card
date and the contract is fixed or indexed. Where the supplier reissues its
card within a month (Elegant's Zeker & Vast, EnergyVision's uploads, Mega's
issues), the signing card is the one in force on the tariff card date, else on
the contract start date (`contract_periods.signing_day`), once
that day is over in Belgium, whatever zone Home Assistant keeps:
the card found for a day is kept for good, and one uploaded later that day
would never be read. A variable price is
the supplier's for each month, so the card of month M sets it whatever the
signing date. A signing card no one serves any more (neither the supplier's
archive nor the project's, which keeps thirty-six months) leaves each month on
its own card's leg, save the figures the household typed: `bill_cost` and
`energy_rate` list those months and the bill check leaves out the lines
(`bill_cost.terms_not_held`). A card from before its supplier's current table layout
is read for its energy leg with no DSO rows: a Flemish card from before the
2025 Fluvius merger, an Eneco, Luminus or fixed Mega Walloon card of 2023
(Eneco's of January 2024 too), an Engie Walloon card of November or December
2023 other than Empty House's and an EnergyVision card from before February 2026
(`_network.signing_dsos`), an OCTA+ card from before June 2026
(`octaplus.parse_older`), and an Eneco Flex card from April 2022 to March
2023, which indexed per quarter on TTFDAW-RLP. It prices a contract signed on it, and its own
month is billed on another card. Figures the household typed from its
contract (`manual_rate.py`) are laid over that leg. Where the supplier has
published no index value up to month M (Trevion's and
Belvus's begin with the value last year's January card names), the card of
month M prints only its own price: the index that price was set at is read
back off it, and the signed or typed formula is priced at that index.

A comparison (`compare.quote_contract`) prices an indexed leg at the index
value of the month quoted or, while the supplier has not published that,
the month before, which most cards print their price at; failing both, at
the card's printed figure (or the formula at the index read back off it).
A settled leg takes the month quoted only, since its card is set at that
month's own value. A leg on an index published per quarter (Eneco's
TTFDAW-RLP, Luminus's TTF DAHW) takes the quarter quoted, at the newest of
its months the monthly means give while it runs, or, unsettled, the quarter
before, each value standing for every month of its quarter.
An older value is never used: suppliers publish on their own schedules,
so it would put each row on a different month. The household's own
contract signed on another index than its card's (an Eneco Flex contract
of October 2022 on TTFDAW-RLP, quoted on a card on TTFDAW-RLP-M) is the
exception: the card prints no price on that index, and the signing card's
is years old, so failing both it is priced at the newest value published
up to the month quoted, as its running costs are (`compare.quoted_leg`).

## The regulated figures the law sets for the delivery month

`resolve_for_delivery` applies them before a month is billed, whatever month
the card was printed for:

- The special excise, which article 419 of the programme law of
  27 December 2004 sets per year and article 420 §3/1 moves every quarter
  on the quarter's gas price, by a notice in the Moniteur belge that Justel
  does not consolidate. A month is billed, in this order:
  - on the period FPS Finance's excise tariff lists for it (TarBel's annex
    7, `tarbel.py`), the quarterly notices included: 8,23 EUR/MWh excluding
    VAT on the first slice and 9,0782 on the second in January to March
    2026, 9,3061 in April to June, 9,3315 in July, then 10,31 and 11,16 from
    August to December 2026;
  - else on the quarters from January 2025 to July 2026 typed in `const.py`
    from the same tariff, for an entry that has not read it;
  - else on article 419 as Justel serves it (`excise_law.py`), from the day
    its wording dates (1 August 2026), with the steps the programme law of
    30 May 2026 voted (11,39 and 12,24 from 1 January 2027, and on through
    2029), each billed from its own month until a notice for its quarter is
    listed;
  - else on what the card archive kept of the month (`law_archive.py`,
    the archive's `law.json`), for a month neither still gives.

  Both are read daily and kept in the entry's Store; while neither has
  been read and the archive holds nothing for it, a month from August 2026
  bills the excise its card prints, and a card that prints none for gas
  (EnergyVision's Walloon fixed card) cannot price it.
  Most April to June 2026 cards still printed the first quarter's rate.
  Ecofix, Sparki, Belvus and the Energy Together brands still printed the
  pre-August excise on their September 2026 cards, and OCTA+ and
  TotalEnergies a pre-August energy contribution.
- The protected residential customer's special excise, on the social
  tariff's card (`providers/social.py`), which prints none: one rate on
  every kWh, which the quarterly notices do not move, so it is billed on
  article 419 as Justel serves it from the day its wording dates (3,09
  EUR/MWh excluding VAT from 1 August 2026, 3,42 from 2027, and on through
  2029), else on the period FPS Finance's excise tariff lists (exempt from
  April to June 2023, 2,77 EUR/MWh from July 2023 to July 2026, 3,09 to
  December 2026), else on what the card archive kept of the month. A month
  none of them gives cannot be priced. That card bills no energy contribution,
  which protected customers are exempt from, and no Fluvius data management
  fee: its network part is the CREG's and stands in for the operator's
  tariffs.
- The energy contribution, read like the excise: the period FPS Finance's
  excise tariff lists for the month (0,9978 EUR/MWh excluding VAT on its rows
  of the contribution alone, which run to 31 July 2026, and zero on the rows
  of August and September 2026 that carry both), else article 419 on Justel,
  which prints it beside each slice's excise (zero in the wording of
  1 August 2026 and in every step voted after it), else what the card
  archive kept of the month. `const.py` holds the same figures for an entry
  that has read none of them: 0,9978 EUR/MWh from January 2025 to July 2026,
  zero from 1 August 2026.
- Fluvius's data management fee for a yearly-read meter, read off Fluvius's
  gas tariff sheet of the delivery year (`fluvius.py`; 17,51 EUR/year
  excluding VAT in 2025, 17,85 in 2026, one figure for every area), where a
  Flemish card prints none (Luminus's), the custom supplier's typed card
  with metering left at 0 included. A year whose sheet has not been read
  bills the card as printed.
- The T1 and T2 terms and the metering of a card that takes its network off
  its DSO's sheet (`network_sheet.takes_network_sheet`): a custom entry's
  typed card with the box ticked, in every month, and the last card of a
  contract its supplier withdrew, in a month of a year after the card's own
  (the year of its `valid_until`, else of the month its `publication_label`
  names), since the network it prints is that year's; and Belvus's card of
  January to April, in every month it bills, since those of 2026 reprinted
  the 2025 table and nothing on a card says which year's it is
  (`Contract.earlier_network_cards`). They come off the
  regulator's sheet of the delivery year, put on the month's VAT
  (`network_sheet.held_network`: the year's own sheet, else the card
  archive's `network.json` row of the month, else the latest earlier sheet
  held, but on a card of the month's own year, whose table may be the right
  one), and a DSO none is held for keeps the card's figures. The transport,
  which no sheet prints, and the Brussels levy stay the card's. The months
  of a withdrawn contract's last card's own year are billed as printed.
- The Walloon connection fee, 0,000075 EUR/kWh (0,0075 c EUR/kWh) below
  1 GWh a year, VAT exempt, set by the Walloon order of 19 June 2003 (art. 2)
  and in force since 15 July 2003, on a card of the Walloon DSOs.
  EnergyVision's September 2026 Walloon cards print the low-voltage
  electricity rate, 0,00075, instead. The order has never been amended, so
  no end is assumed; the live check fails when most Walloon cards print
  another fee.

The energy contribution and the Walloon connection fee have no end: the
card is read as printed only before them, January 2025 and July 2003. Until
the end of 2026 `bill_cost` still takes days of 2024: a month of it priced on
a later card that prints no contribution leaves it out. Only residential cards are touched. The figures excluding
VAT are put on the rate the card states for its customers (`card_vat_rate`)
when it is one Belgium levies (6, 12 or 21 %), else on the month's
residential rate from the card archive's VAT table (`vat_rates.py`, 6 % in
every month it holds so far): every card read so far states 6 % or nothing,
and a stated rate outside those three is taken for a misread.

A card may waive its supplier fee for the first months of a contract signed
on it (`SupplierSnapshot.fee_waived_months`: twelve on Frank's November 2026
JN card, whose energy leg carries the fee billed after them). `bill.fee_waiver`
turns the signing card and the contract start date into the days
`[start, start + N months)`, and `bill_month` bills none of the supplier's
fee over those of its days, whichever card prices the month. Without a
contract start date, or with a signing card not held, the fee is billed: a
contract signed on another card pays it. The running costs of the current
contract and of each earlier one of the year (on its own signing card and
start), the yearly fixed-cost sensors (no supplier fee while today is in the
window) and the comparisons use it; a comparison quotes a card it reads as
a new customer signing on it this month, and the household's own row on its
own window.

### The fee of a contract left early

Most cards set a minimum on their yearly fee for a customer who leaves
early. `providers/_minimum_fee.py` reads the clause into
`SupplierSnapshot.minimum_fee`, a `MinimumFee`:

| Owed at least | Counted from | Cards |
| --- | --- | --- |
| 6 months | the contract | Belvus since November 2026, Dots, Elegant Flex and ComfortFlex, Mega variable from April 2025 to December 2026, OCTA+ variable up to December 2026 |
| 6 months | the first day as a customer (`new_customer`) | Belvus before, the Energy Together brands, energie.be variable, Eneco variable up to December 2026, Frank HV, JN, Plus and, since September 2026, Korting (all up to December 2026), Luminus variable up to December 2026, Mega variable before, TotalEnergies variable |
| 12 months | the first day as a customer (`new_customer`) | Bolt and Luminus (both up to December 2026), Eneco fixed up to December 2026, energie.be and TotalEnergies fixed |
| 12 months | the contract, another Elegant contract included (`on_change`) | Elegant Zeker Vast |
| every contract year begun (`each_year`) | the contract, another product of the supplier included (`on_change`) | Mega and OCTA+ fixed, both up to December 2026 |

Bolt's variable cards, EBEM, Ecofix, Elegant Budget Flex and Budget Fix,
EnergyVision, Engie, Frank Variabel and Slim, Sparki and Trevion set none.

`contract_periods.owed_fee_share` turns the signing card's minimum into the
share of a year's fee an earlier contract still owed when it was left: the
months of the term less the days it ran, each a 365th or a 366th as the days
are billed. `bill_month` adds it to the fixed costs of the contract's last
month (`MonthBill.fee_owed`) at the fee that month is billed at, and the cost
history puts it on the last day. It is 0:

- without a start date, or with a signing card not held;
- once the term is over. A term from the 31st, or from 29 February, ends on
  the 1st of the next month where its last month is too short;
- for a contract signed from 1 January 2027 on: the law of 12 July 2026 has
  a household pay the fee by the day whatever the card says. It reaches the
  open-ended contracts signed before then on 1 January 2028, which is not
  applied;
- when the next contract is with the same supplier, unless the card says it
  is owed then too, and when the same product billed per year begun is
  renewed;
- when it was left for the social tariff, which the household's own supplier
  applies;
- over the months the signing card waives.

A typed card counts as the contract of the supplier the household named on it
(`contract_periods.real_supplier`), and of none of them when it named none.

`new_customer` counts from the first of the recorded contracts held with the
supplier without a break. A contract recorded as a renewal (`renewed` on the
period) was not the first, and since when the household was a customer is not
known, so it owes nothing but a year begun. A term counted from the contract
owes nothing after a renewal either, and runs on through a change recorded to
the same product, but on Elegant Zeker Vast: its card charges for a new
Elegant contract, so each counts from its own start.

## The running costs

`running_costs` walks the window (1 January, or the contract start when the
entry bills from it) month by month: the meter's kWh of the month's days,
billed on the month's own card, or on the current card when the month's own
card cannot be read or cannot price the household. Earlier contracts of the
year recorded at a switch are walked the same way on their own suppliers'
cards (`contract_periods.py`) and added: each from 1 January or the day
after the one before it, or from its own contract start when the entry
billed from it, on its own signing card and typed figures (a contract on
the custom supplier on the card typed for it). Their last month's card is
their current card: a month without a card of its own is billed on it, or
on today's card when it is not held or cannot price the household. A
contract its supplier withdrew has no card of today's: the months after it
was last sold, and a month whose own card cannot price the household, are
billed on the last card it was sold on, its network off the sheets from the
year after that card's (above).

- `rolling_year_kwh`: the 365 days before today, whose own row holds only
  the hours so far, up to 15 missing days scaled across; more missing and it
  is unknown. Gas is too seasonal for a shorter window to be scaled to a
  year.
- The rolling year and the projection read the meter's days with each
  outage shared out (`gas_meter.spread_outages`), for a `total_increasing`
  meter (`carries_outages`). The recorder resumes such a sensor's sum from
  the last five-minute row it compiled, so the first day back holds the gas
  of the days without rows before it, and its figure is split evenly over
  them and itself; scaled across instead, that gas counted twice. A first
  day back that changed by exactly 0 is a meter that stood still, so the
  days it was away are on record at 0. A negative one is a sum the recorder
  started over, once the outage outlasted `purge_keep_days` and the last
  five-minute row was purged, the new sum less the old one: that gas is
  lost, the day counts none and the days stay missing (a meter whose whole
  earlier sum is no more than the day back's gas reads 0 or more there,
  and is taken for the other two). The meter is read from
  sixteen days before today's date last year (`meter_start`), so that the
  day before an outage that date falls in is on record; with none on
  record ahead of it, the first day read holds an outage that began before
  the read, over days nobody can count, and is left out as a missing day.
  A total that starts a new cycle, or an imported statistic, is read as
  recorded. A day the share
  lands on without a factor leaves the days as recorded. The months are
  billed as recorded.
- A measured rolling year replaces the typed annual volume for the tier and
  the excise slices, and for the rolling year cost, which prices the typed
  volume until there is one.
- `projected_year_end_cost`: the year so far as billed, plus last year's
  same remaining days at today's price and the remaining days' fixed costs;
  unknown unless every one of those days is on record. Today counts among
  them, for what last year's same day used beyond what today has so far,
  and a 29 February still to come on last year's 28 February.

## Cubic metres and kWh

A meter in kWh needs nothing. A meter in m³ is converted per month: by the
factor typed from the bill, the default, or by the calorific value of the
household's reception station for that month (Atrias, kWh per m³(n)), the
latest published before it while the month's own is not out or is refused
(no figure, or outside the 9 to 13 the typed factor is held to). A billed month
without any is no bill at all; a day before the first one billed without
any, last year's or this year's before the contract start the year is
counted from, as before a station Atrias lists only since a later month, is
left out of the rolling year and the projection, which take it as a missing
day. The station
value is per normal cubic metre and leaves out the DSO's correction for the
pressure and temperature at the meter: Fluvius takes 9 °C without a volume
converter, which alone is 273,15 / 282,15 = 0,968, and the pressure terms
only take back part of it (Pa 1016,20 mbar, PHgos 1,54 to 10,74 mbar, and a
gas pressure at the meter taken between 0 and 25 mbar, the one Fluvius uses
not verified), so the station value bills under 1% to about 4% more kWh than
the bill's factor, which includes the correction. That factor is fixed,
while a station's value moves by a median 0,29% from its own mean (1,0% at
the 95th percentile, 60 stations over January 2025 to August 2026).
