# Engie

Module: `custom_components/be_gas_prices/providers/engie.py`.
Tests: `tests/test_engie.py`, fixtures in `tests/fixtures/engie/`.

## Where the cards are

- The public document endpoint Engie's own site uses, one card per product
  and region:
  `https://www.engie.be/api/engie/be/ms/pricing/v1/public/pricesAndConditionsPDF?document=<CODE>&monthOffset=0&segment=R&language=F`.
- A gas code reads `G_<FAMILY>_R_GREY_C_<F|I>_<MM>_<V|W|B>_F`: every gas
  family is GREY, `F` is fixed and `I` indexed, `MM` the contract term as
  Engie writes it (`00` for an open-ended one) and the last letter the
  region. The term differs by region for some products (EASY is 12 months
  in Flanders and Wallonia, 36 in Brussels), so each contract carries its
  term per region.
- The code follows the term, and the endpoint files a card under the code
  of its own month only. Empty House became a three-year product in
  November 2026 ("durée de 3 ans") and moved from `00` to `36`: on 3
  November 2026 the `36` code answered November at offset 0 and 404 at
  offset 1, the `00` code 404 at offset 0 and October at 1. The contract
  carries `renumbered`, the first month under the new code and the code
  each region had before, and every card is asked under its own month's:
  `fetch` takes Home Assistant's date, which is also the day the card
  archive replays a card at, and `fetch_for_month` the month asked.
  Flow's cards up to December 2024 are filed under `12` (`36` in
  Brussels) and answer 404 under `24` (`48`); from January to September
  2025 both codes serve the same card, so Flow carries `renumbered` too,
  from January 2025.
- Direct Online and Basic Online were sold as DIRECT and BASIC up to
  November 2025: their cards are filed under `G_DIRECT_` and `G_BASIC_`
  with the same terms and answer 404 under the new names, and the other way
  round from December 2025. Both contracts carry `renamed`, the first month
  under the new family and the family before. BASIC's first card is January
  2025's, for Flanders and Wallonia; DIRECT's go back to 2022 at least. All
  94 cards of the two from December 2023 on read (31 December 2026).
- The cards of November 2023 to March 2024 have no space before the ">" of
  the upper excise row ("Consommation> 12.000 kWh"), and up to January 2024
  the ZTPDAM formula and its footnote name the index "ZTP DAM". Both are
  read as the later spelling. Of the 60 cards of December 2023 to March 2024
  only Empty House's of December and January are refused, six in all:
  December's is still indexed by quarter, on TTF103, and January's keeps the
  heading "Prix trimestriels" though it is indexed by month on ZTP DAM.
  November's is refused as December's. The cards of October 2023 and before
  are laid out otherwise and are refused (Wallonia, back to December 2022).
- The other Walloon cards of November and December 2023 print another rate
  for each ORES area, so they give the price and the fee alone, as the
  Flemish ones before 2025 do.
- Engie's prices page (`/fr/energie/electricite-gaz/prix-conditions/`)
  links every residential card through the endpoint, so it names every
  current code; the extractor builds the codes itself.
- There is no probe: the card is fetched on the coordinator's time-based
  schedule.

## Products and regions

| Contract id | Label | Code family | Kind | Regions |
|---|---|---|---|---|
| `engie_easy_fixed` | Engie Easy Fixe | EASY, F | fixed | Flanders, Wallonia, Brussels |
| `engie_easy_variable` | Engie Easy Variable | EASY, I | indexed (ZTP101, settled) | Flanders, Wallonia, Brussels |
| `engie_flow` | Engie Flow | FLOW, I | indexed (ZTPDAM) | Flanders, Wallonia, Brussels |
| `engie_direct_online` | Engie Direct Online | DIRECT_ONLINE, I | indexed (ZTPDAM) | Flanders, Wallonia, Brussels |
| `engie_basic_online` | Engie Basic Online | BASIC_ONLINE, I | indexed (ZTPDAM) | Flanders, Wallonia |
| `engie_empower_fixed` | Engie Empower Fixe | EMPOWER, F | fixed | Flanders, Wallonia, Brussels |
| `engie_empower_variable` | Engie Empower Variable | EMPOWER, I | indexed (ZTPDAM) | Flanders, Wallonia, Brussels |
| `engie_empty_house` | Engie Empty House | EMPTYHOUSE, I | indexed (ZTPDAM) | Flanders, Wallonia, Brussels |

Dynamic has no gas card, Basic Online no Brussels one, and the social tariff
is set by the CREG and assigned rather than chosen, so it is not listed.

## How each figure is read

Reader: pypdf (`fetch_pdf_text`). The energy price is the same on the
three regional cards; the DSO table and the levies are not, so the
configured region's card is read.

- The card is held to its contract first: its first line opens on the
  product ("Flow (Type : Variable)", "EASY Fixe 1 an", "Tarif bâtiment
  vide"; "DIRECT Variable 1 an" and "BASIC Variable 2 ans" on the cards
  before the two became Online), with the rate when it prints one, and it
  names one region ("Pour les particuliers en Région Wallonne"). A card of
  another product, rate or region is refused: the cards before 2025 print no
  DSO row the merged Fluvius areas can take, and would parse clean as an
  energy leg.

- Card month: "contrats conclus en Septembre 2026".
- VAT: "Prix, 6 % de tva comprise" gives `card_vat_rate`. Every figure is
  VAT inclusive except the formula.
- Fixed energy: the line after the "Redevance fixe" heading carries the fee
  and the price ("60,00 7,939" on the September 2026 EASY Fixe card).
- Units of the fee and the price: the heading over them, "Redevance fixe
  (€/an)(11) Prix par kWh(1) (c€/kWh)", is their only statement and is read
  with the figures, on the fixed card and on the variable one, where it
  stands right before "Prix mensuels" (pypdf 6.18 ends its line there, 6.20
  runs the two together and 7 sets a space between them). All 525 archived rows of April 2024 to November
  2026 print the fee in "€/an" and the price in "€cent/kWh" up to December
  2025 and "c€/kWh" since, with a footnote mark after the fee's unit from
  December 2025. A card heading either in another unit is refused, and one
  without the heading has no price block: a fixed price restated in €/MWh
  would read ten times itself, a fee restated a month a twelfth.
- Indexed energy: the monthly price and the fee after "Prix mensuels", and
  the formula "Prélèvement: 1,4055 + (0,1020 x ZTP101 (Heren)" in c EUR/kWh
  excluding VAT against an index in EUR/MWh. It is grossed up here by the
  card's rate: `factor = 0,1020 x 1,06 / 100`, `base = 1,4055 x 1,06 / 100`.
  The printed price is the formula at the value the card names.
  Since October 2025 the formula is followed by "Le résultat de ces
  formules est un montant exprimé en c€/kWh.", and only c€/kWh is accepted
  there: a card stating another unit is refused. It is the only statement of
  the formula's own unit, since a formula and its price restated together
  still agree, so a card for October 2025 on without it, or with it more
  than a few lines below the formula, is refused too. The cards up to
  September 2025 have no such sentence and state no unit near the formula,
  and are read without it.
  Every card, with the sentence or without, is also held to its printed
  price: the formula at the value the footnote names ("du mois = 61,7680
  €/MWh", "connue (Août 2026: 61,5370 €/MWh)", a decimal comma or dot) has
  to give it back within 0,05%, as every archived card does within 0,012%,
  while a factor ten times off misses it by 53% or more and a base by 4,1%
  or more. That covers the older cards, and the index the sentence says
  nothing of: a card restating it alone in c€/kWh, its factor ten times
  larger, misses its price or names no value in €/MWh. Either way it is
  refused rather than read ten times off.
- DSO table, after "Coûts de réseaux": per tier the fixed term then the
  proportional one, then in Flanders data management, in Brussels the two
  metering fees, then transport. Brussels prints the yearly-read fee and the
  monthly-read one ("SIBELGA 15,90 1,990 43,07 1,447 1001,55 0,808 24,95
  449,24 0,165"); the reader keeps the yearly-read one. Wallonia's five
  ORES rows collapse into one and must agree.
- Excise: "Consommation entre 0 & 12.000 kWh" and "Consommation > 12.000
  kWh".
- Energy contribution: "Cotisation sur l'énergie 0,10577" on the cards up to
  July 2026; a card from before August 2026 without it is refused. The
  August cards dropped the row, the month the law set the levy to zero.
- Walloon connection fee: "Redevance raccordement(3) 0,00750"; a Walloon
  card without it reads as zero, since the law's fee is billed whatever a
  card prints.
- Brussels levy: the amounts under "Obligations de Service Public", one per
  meter caliber.

## The index

Two kinds of variable product:

- EASY Variable indexes on ZTP101, the mean of month-ahead quotes taken in
  the month before delivery. It is known when the card is printed and the
  card prices the month on it ("ZTP101 (Heren) du mois = 61,7680 €/MWh,
  d'application pour Septembre 2026"), so its price is `settled`, provided
  the month named is the card's own. The October 2026 card first went out
  on September's value, and such a card is not settled.
- FLOW, EMPOWER, DIRECT ONLINE, BASIC ONLINE and Empty House index on
  ZTPDAM, the mean of the delivery month's day-ahead and weekend
  assessments, known only once the month is over. The printed price is the
  formula at the last known value ("Août 2026: 61,5370 €/MWh").

A month cut by a start or a reading is billed at the mean of the days
supplied; here it takes the month's index. Engie may change the price of the
open-ended contracts and of the Brussels ones every year (the card's note
10).

`fetch_index` reads Engie's gas indexation page
(`/fr/energie/electricite-gaz/prix-conditions/parametres-indexation/parametres-indexation-gaz`):
one HTML row per month, newest first, with TTF103, TTF101, ZTP101, ZIGDAM
and ZTPDAM in that order. Quarter rows (older than any product read here),
empty cells and dashes are skipped. Since 13 November 2026 the page prints
the table twice, in €/MWh and then in c€/kWh, each under a heading ending
"en <unit>."; only the rows under a heading in €/MWh are read, and a page
without one is refused. Reading every row let the c€/kWh table win, and
every index came out a tenth of itself (issue #15).

## Archive

`monthOffset` counts months back from the endpoint's current month, so the
same URL is the archive. `fetch_for_month` takes the offset in Home
Assistant's zone (on a UTC host the OS clock is still on the previous month
for the first hours of the 1st in Brussels), refuses a month ahead of
today, and refuses a card naming another month than the one asked for. A
Flemish card from before 2025 names the Fluvius areas that merged away: it
gives the energy leg a contract signed on it is priced on, and no DSO row
(`signing_dsos`).

## Card errors

Billed as printed:

- The Walloon cards of January and February 2025 add the trucked-gas
  supplement CWaPE sets for RESA ("supplément pour gaz porté", 0,0058066
  EUR/kWh excluding VAT, 0,6155 c€/kWh with it) to RESA's proportional
  terms: 4,862 / 2,927 / 2,668 where Eneco's February cards print 4,25 /
  2,31 for T1 and T2, as Engie's own do from March (4,247 / 2,312).
  CWaPE's decision 1009 applies it only on an isolated network fed by
  trucked gas.
- The Walloon cards of January 2026 print RESA's T2 term as 2,259, the
  digits of 2,529 swapped; Engie's February cards print 2,529, and Eneco's
  and TotalEnergies' January cards 2,53.

## What the tests pin

- EASY Variable: ZTP101, settled, price, fee, factor, base, the formula at
  61,768 reproducing the printed 8,168 c€/kWh, month and VAT.
- FLOW: ZTPDAM, not settled, the formula at 61,537.
- Empty House: its own formula and no fee. EASY Fixe and Empower Fixe.
- A card read as another product, the other rate or another region:
  refused.
- The heading's units: a fixed card headed in €/MWh, with its fee a month
  or without units refused; the older "€cent/kWh" read; a variable card
  with its fee headed a month refused in both renderings of the heading.
- Wallonia: the ORES collapse and RESA row in full, the connection fee, the
  August 2026 excise, no energy contribution. The July 2026 EASY Variable
  card: its energy contribution and excise, July's law for a July delivery,
  and refused without the contribution row.
- Flanders: the Kempen row with data management. Brussels: the Sibelga row
  and the nine levy amounts.
- Refusals: another region's card, an unknown contract, a lost formula.
- The formula's unit: a card restating the result sentence refused; one
  with a line between the formula and its sentence read. A card for
  September 2026 with its sentence dropped or moved past the reach refused,
  as is one whose formula and price are restated in €/MWh with the sentence
  dropped. On the September 2025 card, the older layout without it and
  still read, a factor or base ten times off, or a ZTPDAM value in another
  unit, refused. On a card with it, the
  index alone restated in c€/kWh with its factor ten times larger refused,
  whether the card names the value in €/MWh or in c€/kWh. The tolerance at
  its edge, and a value printed with a dot.
- The index page, contract regions, and `fetch_for_month` (the offset in
  Brussels time, a card for another month, a transient failure, a future
  month).
- Empty House's renumbered code, on the October 2026 card under `00` and
  the November 2026 card under `36`: the current card, a past month on
  each side of the change, and a card read in October asked again where
  it was read.
- Flow's December 2024 card asked under `12` and its September 2025 card
  under `24`, the December card read in full.
- Direct Online's January 2024 card for Brussels, with both older spellings.
- Basic Online's April 2025 card and Direct Online's November 2025 one asked
  under the old names and read in full, both asked under the old name for
  November 2025 and the new one for December,
  and a card under an old name refused as the other product's and for a
  month after the change.
