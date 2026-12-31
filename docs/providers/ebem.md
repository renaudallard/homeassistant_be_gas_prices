# EBEM

Module: `custom_components/be_gas_prices/providers/ebem.py`. Tests:
`tests/test_ebem.py`, fixtures in `tests/fixtures/ebem/`.

## Where the cards are

- Listing: https://www.ebem.be/tarieven/ (a 302 to `/tarieven/tarieven/`),
  "Download Ebem Tariefkaarten Gas". Each card sits under an opaque media
  folder that changes per file:
  `/media/<hash>/ebem_tariefkaart-gas-MM-YYYY.pdf`.
- `fetch` takes the newest month the listing links. One PDF holds both
  products, so a sweep reading both parses it once through the text memo.
- From 1 January 2027 there is a card per product, and one for households and
  one for small businesses, as the law of 12 July 2026 asks, their names
  ending in the year and the month: `ebem_tariefkaart-aardgas-variabel-27_01-hh-2027-01.pdf`
  and `...-gas-27_01-hh-2027-01.pdf` (G@s+) for households, `-kz-` for small
  businesses, linked on 31 December 2026 beside December's card. Every
  document of the month with "gas" or "g@s" in its words is read, in either
  form of the name, and the one that heads its block with
  the product and prints a household's VAT rate is taken. None, or two, is
  refused, and so is a card at 21% VAT. A document that cannot be read, a
  dead link or an empty file, is left out where a card of the product reads:
  which card it was cannot be told, so of two editions of one the other is
  taken. Where none reads, the first failure is the one told.
- The same notice says customers signed before 2027 keep their formula, which
  EBEM may no longer publish month by month. The formulas were unchanged for
  the time being.
- No probe: the listing answers with `Cache-Control: private` and neither
  Last-Modified nor ETag.

## Products and regions

| Contract id | Label (card heading) | Kind | Regions |
|---|---|---|---|
| `ebem_variable` | EBEM Aardgas Variabel | indexed, monthly | flanders |
| `ebem_gas_plus` | EBEM G@S+ | indexed, monthly | flanders |

- "Variabel tarief voor levering aan particulieren en klein zakelijk
  verbruik", "DIT CONTRACT IS VAN ONBEPAALDE DUUR"; G@S+ is "Webonly". The
  DSO table is Fluvius only.
- Each product is the block from its "TARIEFKAART EBEM <product>" heading to
  the next heading or to "Nettarieven aardgas". A card without the block
  asked for is refused, and neither block can lend the other its formula.

## How each figure is read (pdfplumber layout text)

- Card month: the block heading, "TARIEFKAART EBEM Aardgas
  Variabel_26_04 september 2026" (the 2025 cards print "... - januari
  2025").
- Energy row: "0,105 ZTP +0,675 7,1661 c€/kWh 7,5961 c€/kWh 7,2070 c€/kWh
  7,6394 c€/kWh". The formula in c EUR/kWh excl. VAT with ZTP in EUR/MWh,
  then the price excl. and incl. VAT at the previous month's index, then both
  at the VNR estimate. `price` is the second figure, 7,5961 (a known index,
  not a forecast). factor = 0,105 / 100 x 1,06, base = 0,675 / 100 x 1,06,
  grossed by the rate the header prints ("INCL. BTW 6%").
- Formula check: the card states no unit for its formula, so at the index
  its prices are worked out at ("Vorige maand bedroeg deze index 61,82",
  which the right-hand column "ONBEPAALDE DUUR" cuts into before or after
  "index", read with a comma or a dot) the formula as read has to give back
  `price` within 0,1%, or the card is refused. A base ten times off moves
  the price by more than 5,6% on every archived card, a factor by far more,
  and a misread rate or price misses too. A card without that sentence is
  refused.
- Formula unit: the first figure, the formula worked out excl. VAT, is
  printed in "c€/kWh" on every card since January 2025, and a card printing
  it in another unit is refused. A formula restated in €/kWh together with
  its four figures would still give its price back; this is what refuses
  it. G@S+'s "€/kWh" misprint is taken on this figure as on the next while
  the figure is 1 or more: every card prints 3,5472 to 9,9308, a euro per
  kWh would be ten times the dearest, and a figure restated in €/kWh falls
  under one. The index is printed without a unit, so a restatement of the
  index alone cannot be seen.
- Fee: "Vaste vergoeding 66,04 €/jaar 70,00 €/jaar", the second (incl. VAT).
- DSO table, "NETBEHEERDER" to "Belastingen, heffingen": T1 VAST (EUR/year),
  VARIABEL (c EUR/kWh), T2 VAST, VARIABEL, T3 VAST, VARIABEL, TARIEF
  DATABEHEER (EUR/year), TRANSPORT (EUR/MWh, `TRANSPORT_MWH`). Labels match
  the shared `FLUVIUS_LABELS` ("Fluvius Halle Vilvoorde" scores 0,957).
- Excise: "0-12 MWh 1,09286 c€/kWh" and "12-20.000 MWh 1,18296 c€/kWh", each
  on its own line between the lines of a paragraph.
- Energy contribution: "Huishoudelijk: 0,00000 c€/kWh" (0,105764 before
  August 2026), required on a card from before August 2026; from August,
  the month the law zeroed the levy, a missing row reads as zero.
  "Zakelijk (excl BTW): 0,09978" is not read.
- No Flemish levies on the card.

### From January 2027

- Card month: "Tariefkaart EBEM Aardgas Variabel 27_01 particulieren", the
  month on the line below, "Versie 2027 G01 – januari 2027". VAT: "incl. 6%
  BTW".
- One row holds the fee, the formula and the prices, each excluding and
  including VAT: "66,0377 70,00 1,050 * Index + 0,675 8,2068 8,6992 6,9853
  7,4044". The formula is written on the index in c€/kWh, so 1,050 is the
  0,105 of the cards before, and the row is read only under its headings in
  €/jaar and c€/kWh.
- The formula has to give back the price at the VNR's estimate on the card
  ("6,009788 c€/kWh") within 0,1%, which it does to the last figure. The
  price at the previous month's index, still the one kept as `price`, is
  held to 1%: both products' cards print it 0,3% under what the formula
  gives at the 7,1971 they name, as at 7,1731.
- Network: transport is in c€/kWh ("0,172"), the column's unit being read
  off the heading. Kempen's T1 proportional term is right again (2,16).
- Levies: "0 - 12.000 kWh 1,09286 c€/kWh" and "12.000 kWh- 20.000 MWh
  1,18296 c€/kWh", still 2026's where the law's are 1,20734 and 1,29744 with
  VAT, which is what is billed; "ENERGIEBIJDRAGE 0,00 c€/kWh".

## Index

- The formula cell prints "ZTP" over "RLP0"; the parameters document calls
  it "De gewogen parameter ZTP-RLP0", weighted with "het gemiddelde van de
  RLP's in Vlaanderen van Synergrid". The index is filed as `ZTP-RLP0`.
- The cards of January 2027 name "D ZTP EOD EEX", the price of each day, and
  spread the volume over the days by Synergrid's RLP0 profile: the same
  weighting, so they are priced on ZTP-RLP0. A card without either sentence
  is refused. Whether the parameters document goes on giving it was not
  known on 31 December 2026, December's being the newest.
- The card says "Voor de huidige maand is deze index nog niet gekend.
  Vorige maand bedroeg deze index 61,82", so the delivery month's value is
  only known later: `settled` is False.
- `fetch_index` reads the newest `ebem_parameters_indexen-MM-YYYY.pdf` the
  listing links ("Download uitleg en waarden parameters en indexen"), page 4,
  under the heading line "TTF101 Argus ZTP-RLP0" ("ZTP-RPL" until September
  2026), whose "Argus" belongs to the TTF101 table on its left (the bare
  "ZTP-RLP" also names the simulator's table, so the whole heading is the
  anchor). Page 4 prints it to the right of TTF101, one line
  per month for both ("juni 93,05595 31,32900 juni 34,08 35,66 44,70"); the
  values follow the month's second occurrence, one per year heading, dots
  for a month not over, or no cell at all in December 2025's document: a row
  short of cells is short of the last years', and is refused when a later
  month has more figures than it. pypdf scatters this table, so it is read with the
  layout text too.
- Reliable: for every card from January 2025 to September 2026 its
  "vorige maand" figure equals the document's previous month (December 2024
  44,81 to August 2026 61,82).

## Archive

- The same listing keeps every month back to January 2023 under its month.
  `fetch_for_month` takes the link of the month asked for; no clock is
  involved.
- Names before 2025 break the pattern (`gas-10-2024_web2.pdf`,
  `gas-09-20244_web.pdf`, `gas-mei-2023_web.pdf`) and those cards list
  Gaselwest, Iveka, Iverlek, Intergem and Sibelgas, so they are not linked
  as cards at all (None without a download).
- Every 2025 and 2026 card parses for both products. A card naming another
  month than its file is refused.

## Known quirks and card errors

- Fluvius Kempen T1 proportional prints 2,12 on every card from January
  2025 to December 2026. It is the 2025 figure: Frank's 2025 cards print
  Kempen T1 as 14,70 and 2,12 like EBEM's, and from January 2026 16,17 and
  2,27, where EBEM moved the fixed term to 16,17 and kept 2,12. Fluvius's
  2026 tariff is 2,27489 and every other supplier prints 2,27 or 2,275.
  Read as printed.
- Imewo T1 proportional is 2,627 on every 2026 card, printed over two lines:
  the 7 stands under the 2,62 at the cell's left edge and comes out of the
  text as a line of its own, which is put back.
- West T2 proportional prints 1,06 for Fluvius' 1,05500: rounding, where
  energie.be prints 1,05.
- The October 2026 card says its figures are rounded to two decimals and
  that "Bij berekeningen en facturatie wordt er met 7 cijfers na de komma
  gewerkt in €": EBEM bills the regulated figures unrounded, the 2,12 of
  Kempen likely included. Billed as printed, there being no regulated DSO
  table: transport 1,65 for 1,6536 EUR/MWh and the two-decimal terms put a
  bill at most about 0,8 EUR a year off at 17 000 kWh, apart from Kempen.
- Tolerated: "17.59" with a dot (Halle-Vilvoorde T1 fixed, every 2026
  card), "75 ,60" (Antwerpen
  T2 fixed, every 2025 card, joined before the table is read), "7,5431
  €/kWh" for c EUR/kWh (G@S+'s second figure, August to November 2026, and
  the first figure too while it is 1 or more), a missing space before the
  unit ("4,3154c€/kWh"), and a header printing "€/kWh" over proportional
  terms in c EUR/kWh (January 2025 to April 2026).
- September 2025 Aardgas Variabel prints 4,2817 incl. VAT for 4,0403 excl.,
  which is 4,2827; read as printed. Every other card matches its formula at
  the named index to the fourth decimal. That 0,023% is the widest gap the
  formula check meets on the archive.
- March 2025 says "Deze transportkost van 1,44 €/MWh (excl BTW), 1,53 €/MWh
  (incl BTW)" above a table printing 1,62. The table is read.
- The parameters page says the ZTP-RLP0 value is
  computed "aan de hand van de officiële slotkoersen ... van de EEX-beurs";
  which assessment it is was not verified.
- The September 2026 card limits itself to "een maximum jaarverbruik van
  100.00 kWh" while printing a T3 up to 1 000 000 kWh, and the G@S+ block
  gives the latest start date as both 4 and 6 months after signing.

## Tests

- `test_aardgas_variabel_is_priced_at_the_previous_months_index`,
  `test_gas_plus_shares_the_pdf_with_its_own_formula`, `test_august_card`:
  formula, price, fee, VAT and the check at the "vorige maand" index.
- `test_a_formula_that_misses_the_printed_price_is_refused` (base and factor
  ten times off, G@S+'s price in euros),
  `test_the_formula_check_allows_a_tenth_of_a_percent`,
  `test_a_formula_worked_out_in_euros_is_refused`,
  `test_a_card_without_the_previous_months_index_is_refused`,
  `test_the_previous_months_index_is_read_with_a_dot`.
- `test_a_card_without_the_product_block_is_refused`, `test_only_flanders`.
- `test_dso_table`: the Antwerpen row in full, "17.59", Kempen's 2,12.
- `test_levies_as_printed`, `test_december_2025_card_and_its_split_figure`.
- `test_parameters_document`, `test_parameters_agree_with_the_cards`.
- `test_a_card_per_product_and_customer_is_told_by_what_it_prints`,
  `test_a_month_without_one_household_card_of_the_product_is_refused`,
  `test_a_lone_small_business_card_is_refused`,
  `test_the_page_of_december_31_links_january_s_cards_beside_december_s`,
  `test_the_january_2027_cards_are_read`,
  `test_a_january_2027_card_that_does_not_give_its_own_prices_is_refused`,
  `test_two_january_2027_products_on_one_card_lend_each_other_nothing`:
  the four real cards of January 2027.
- `test_a_month_not_over_may_have_no_cell_at_all`,
  `test_a_row_short_of_a_figure_a_later_month_has_is_refused`.
- `fetch`, `fetch_for_month` (link, month refusal, pre-2025 names,
  transient raise) and `fetch_index`, with the fetch helpers mocked.
