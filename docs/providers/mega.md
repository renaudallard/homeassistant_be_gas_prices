# Mega

Module: `custom_components/be_gas_prices/providers/mega.py`. Tests:
`tests/test_mega.py`, fixtures in `tests/fixtures/mega/`.

## Where the cards are

Every card is a PDF on Mega's CDN:

    https://my.mega.be/resources/tarif/Mega-FR-NG-B2C-<BX|VL|WL>-<MMYYYY>-<Suffix>.pdf

`NG` is gas (`EL` is electricity), `B2C` residential, `MMYYYY` the card's
month. The suffix names the product and, on most products, the day and month
the issue took effect (`Smart0109` is Smart Flex issued on 1 September). It
cannot be predicted, and it is not the electricity suffix (Online Flex is
`Online0109` for gas, `Online0109-Green` for electricity), so `fetch` reads
the listing, https://www.mega.be/fr/energie/cartes-tarifaires, and takes the
`href` of the anchor carrying `data-product-element="<Product>"` whose URL is
in the `Mega-FR-NG-B2C-<region>-` segment. When the listing drops one
region's anchor of a product while the card is still published (the
electricity listing lost Dynamic Wallonia overnight in July 2026), another
region's URL is rewritten to the region's segment; a card not published
there fails on the CDN's stub, one for another region on `require_region`.
A product no region links any more takes its `last_card`, moved to this
month: Zen Fixed, which the first November 2026 listing dropped in every
region while the fixed-price page still sold it and the CDN served its
November card. It was back on the listing by 5 November. Off-peak Impact has
one too: the listing of 1 January 2027 dropped it, while the CDN served its
January card, "valables pour tout contrat signé en 01/2027".

That listing had moved the month of the other links and kept December's issue
dates: `012027-Smart0112` led to a web page saying the card was being
generated ("Carte tarifaire en cours de génération"), with January's card
under `012027-Smart0101`. So `fetch` asks the CDN for the link first, and where
it has no card reads the last one issued this month (`_last_issue`, below). A
month with none fails on the link, as Smart Fixed, Cosy Fixed, Online Fixed and
Cosy Flex did in Brussels, which were listed and not published.

`discover` reads the same anchors for the live check's catalog rows: every
product with a residential gas card (`-NG-B2C-`) on the listing, by its
contract (`mega_<words>` for a name no contract has); the SME cards are
`-NG-B2B-`. A product read off its `last_card` while it is still sold counts
whether listed or not, so Zen Fixed leaving the listing again is no news.
The listing of September 2026 linked the off-peak and prepaid products,
withdrawn since; that of 5 November the eight products sold.

The CDN answers a card it does not have with a 200 HTML page (11721 bytes in
September 2026), to a HEAD as to a GET. `fetch_pdf_text` refuses it by its
magic bytes, `_is_filed` tells it by its Content-Type.

Mega's CDN sends every card with `Content-Encoding: UTF-8`. curl asked for
compressed transfer fails on it (error 61, "Unrecognized content encoding
type"); aiohttp only decodes gzip, deflate, br and zstd, so it reads the body
as is. Checked live on 2026-09-29.

## Products and regions

| Contract id | Label | Kind | Listing name | Card prints | Suffix (09/2026) | Regions |
|---|---|---|---|---|---|---|
| mega_smart_flex | Mega Smart Flex | indexed (ZTP) | Smart Flex | Smart Flex 2Y | Smart0109 | V W B |
| mega_cosy_flex | Mega Cosy Flex | indexed (ZTP) | Cosy Flex | Cosy Flex 2Y | Cosy0809 | V W B |
| mega_online_flex | Mega Online Flex | indexed (ZTP) | Online Flex | Online Flex 2Y | Online0109 | V W B |
| mega_prepaid_flex | Mega Prepaid Flex | indexed (ZTP) | Prepaid Flex | Prepaid Flex | Prepaid | V W B |
| mega_offpeak_flex | Mega Off-peak Flex | indexed (TTF) | Off-peak Flex | Offpeak Flex | Offpeak-Bi-Var | V W B |
| mega_offpeak_impact | Mega Off-peak Impact | indexed (TTF) | Off-peak Impact | Offpeak Impact Flex | Offpeak-Impact-Var | W |
| mega_smart_fixed | Mega Smart Fixed | fixed | Smart Fixed | Smart Fixed 2Y | Smart0809-Fixed | V W B |
| mega_cosy_fixed | Mega Cosy Fixed | fixed | Cosy Fixed | Cosy Fixed 2Y | Cosy0109-Fixed | V W B |
| mega_online_fixed | Mega Online Fixed | fixed | Online Fixed | Online Fixed | Online0109-Fixed | V W B |
| mega_prepaid_fixed | Mega Prepaid Fixed | fixed | Prepaid Fixed | Prepaid Fixed | Prepaid0109-Fix | V W B |
| mega_offpeak_fixed | Mega Off-peak Fixed | fixed | Off-peak Fixed | Offpeak Fixed | Offpeak-Bi0109-Fix | V W B |
| mega_zen_fixed | Mega Zen Fixed | fixed | Zen Fixed | Zen Fixed 3Y | Zen0109-Fixed | V W B |

The listing says "Mega commercialise ses produits à Bruxelles uniquement aux
clients professionnels ou par l'intermédiaire d'achats groupés" while it still
links residential Brussels cards. The ranking leaves Mega out in Brussels
(`Contract.unranked`); a household there on a group purchase can choose its
contract and is priced on its card.

There is no Dynamic gas card. The listing also links `SME Fixed` and `SME
Flex` gas cards in the `B2B` segment; they are professional and not
registered. The electricity integration leaves both Prepaid products out as
top-up products; the gas Prepaid cards bill metered consumption on the same
formula and table as the others ("payez votre energie par avance de 3
mois"), so they are registered here.

Off-peak Flex, Off-peak Fixed, Prepaid Flex and Prepaid Fixed left the
listing on 30 October 2026, in every region, and no product page sells them
any more; the only off-peak product sold since is Off-peak Impact, in
Wallonia. They are withdrawn from that day (`withdrawn`): the setup still
offers them, marked †, to a household whose contract runs on one, an entry
on one keeps pricing on its last card, October's (the Flex ones go on
following the monthly index), `fetch` refuses them and the comparisons and
the live check leave them out. `last_card` keeps the last card's name past
the region code, which their archive is built off.

## How each figure is read

The card is read with pypdf (`fetch_pdf_text`). Up to 7.1 it puts every piece
the card draws on a line of its own, `Gaz naturel` / `Cosy Flex` /
`(Variable)`; from 7.2 it keeps the pieces of one line together, `Gaz naturel
Cosy Flex (Variable)`, `Coût énergie (c€/kWh) 11.43`. An installation keeps the
pypdf it has, so a label and its figure may be parted by a line break or a
space, and both read to the same figures (issue #19). pdfplumber lays the table out better but took 12,9 s on a Smart Flex card on
a Raspberry Pi against 1,5 s for pypdf.

- Product: what follows `Gaz naturel` up to `(Variable)` or `(Fixe)`, on its
  line or the next, at most 80 characters, less a trailing term (`2Y`,
  `3Y`), must equal the contract's card name. The January 2025 card printed
  `Smart Flex` without a term.
- Month: `Prix du mois MM/YYYY`. `valid_until` is the end of that month.
- VAT: `TVA 6% incluse`, stored as `card_vat_rate`. Mandatory.
- Price and fee: the figure after `Coût énergie (c€/kWh)` and after
  `Redevance fixe (€/an)`. A price of 0 is refused: the CDN has a Zen Fixed
  card for January 2026, the month before Mega first sold it, that prints 0
  for both.
- Formula (Flex only): `La formule tarifaire pour le gaz est la suivante
  (HTVA): ZTP x 1,08 + 1,15 c€/kWh`. The index is in c EUR/kWh, so factor =
  1,08 / 1000 x 1,06 per EUR/MWh and base = 1,15 / 100 x 1,06 EUR/kWh.
  Since January 2027 the yearly fee excluding VAT comes first, `66,04€ + ZTP
  x 1,08 + 1,6 c€/kWh` beside a fee of 70. It is the same fee, so the card is
  refused where the two differ by more than 0,02 EUR and the formula kept is
  the rest. The index must also be defined on the card as `moyenne
  arithmétique des cotations journalières Day Ahead et Weekend ZTP (EGSI) durant le mois de
  fourniture` (or TTF), which is the definition of the series the index
  page publishes.
- `IndexedRates.price` on a Flex card is the last known price, not the
  headline: `Les derniers prix constatés ... pour le mois de août 2026 (...)
  sont les suivants (c€/kWh) : Compteur mono-horaire : 8.28`. The headline
  (8.34) is `une prévision des prix de l'énergie pour une livraison les 12
  prochains mois`. The 8.28 is the card's own formula at the previous
  month's index. The headline is used only if the sentence is missing.
- DSO table: between `Prix de la distribution et du transport` and `Taxes,
  redevances`. Columns: the three proportional terms (0-5000, 5001-150 000,
  150 001-1 000 000 kWh, c EUR/kWh), the three fixed terms (EUR/year), then
  `Gestion des données (€/an)` on the Flemish card and `Mesure et comptage
  (€/an)` on the Brussels one; the Walloon card has no metering column.
  `_table_rows` joins each label and its figures into one line and completes
  labels wrapped at a hyphen or an open parenthesis (`Fluvius Halle-` /
  `Vilvoorde`, `ORES (Brabant` / `wallon)`) before `read_dsos`.
- Transport: `Coût du transport` then `0.165`, printed once, passed as
  `transport=`. Under pypdf 7.2 some cards run the footnote into it,
  `0.165(1) Ces prix`.
- Excise: `Consommation entre 0 et 12.000 kWh` and `Consommation de plus de
  12.000 kWh`, one figure each. Cards before August 2026 print the energy
  contribution in a second column (`0.10577` on both slices); later ones
  state `La contribution énergétique est fixée à 0 à partir du 1er août
  2026`. One of the two is required.
- Walloon connection fee: `Redevance de raccordement` then `0.0075` (c
  EUR/kWh). A Walloon card without it reads as zero, since the law's fee is
  billed whatever a card prints.
- Brussels levy: after `Obligations de Service Public`, each amount is the
  figure after `/heure`, `/heure*` or `/heure**` (the caliber prints as `6 ou
  10 m`, `3`, `/heure*` up to pypdf 7.1, `6 ou 10 m3/heure*` from 7.2). Nine
  amounts, in order, go to `osp_table`. The table is headed `(€/an)` since
  July 2024 and `(€/mois)` on the cards before. Up to February 2024 the
  amounts are a month's (`0.29` for the smallest caliber) and are taken
  twelve times. From March to June 2024 they are a year's under the same
  heading (`3.43`), so the heading counts only where that amount is under
  `_OSP_YEARLY_FROM`.

Decimals use a dot and drop trailing zeros (`2.5`, `376`, `15.9`); the formula
uses a comma. `to_float` reads both.

## Index values

`fetch_index` reads https://www.mega.be/fr/energie/indexation-de-nos-produits-variables
(the Dutch page carries the same figures). Each series is a table of rows
`<tr data-line="<name>" data-to="YYYY-MM-01">` with three cells: from, to,
`€0.0617121` in EUR/kWh excluding VAT. The two gas series the cards use:

- `ZTP mensuel`: "moyenne arithmétique des cotations journalières Day Ahead
  et Weekend ZTP (EGSI) durant le mois de fourniture", monthly from January
  2023.
- `TTF1`: "moyenne arithmétique mensuelle des cotations journalières Day
  Ahead et Weekend TTF (EGSI) durant le mois de fourniture", monthly from
  January 2021.

Each table opens on a heading row, "Du | Au | Prix €/kWh (htva)", whose last
cell is the only statement of the unit and VAT basis of the values under it.
Rows are read under that heading alone: those of a table headed otherwise
(c€/kWh, €/MWh, TVAC, or no such cell) are skipped, so a page restated in
another unit gives no values and is refused, where it would have read a
hundred or a thousand times off, and a table added in another unit beside
the one in €/kWh, as Engie's page gained in November 2026, changes nothing.

A row counts when it runs from the 1st of a month to the 1st of the next; the
value is stored x 1000 as EUR/MWh under `YYYY-MM` of its first day. On
2026-09-29 the last row of both was August 2026 (ZTP 61,7121, TTF 61,54081
EUR/MWh). The page also lists older gas series no card uses (TTF101, TTF103,
ZTP S41) and the electricity ones; they are ignored. Its "Ces données n'étant
pas actualisées" line is an element hidden by default (`class="hidden"`),
not a statement about the data.

Every Flex card checked (July, August and September 2026, all six products)
prints a last known price the formula reproduces at this page's value to
0,01 c EUR/kWh. The October 2026 cards do not all: their September price on
ZTP is 0,02 to 0,03 c EUR/kWh under the formula at the page's ZTP mensuel of
75,49847 EUR/MWh (Smart and Cosy Flex 9,84 for 9,862, Online Flex 9,52 for
9,544, Prepaid Flex 8,83 for 8,855), as if the index were about 75,26 to
75,32, while Off-peak Flex and Off-peak Impact, on TTF, still round the same
(9,17 for 9,173). The earlier cards were also published on the last day of
the month they price, so the publication date does not explain the gap.
Billing is not affected: a month the page lists is priced at the page's
value. The card alone would not do: its rounded price pins the index only to
about 0,04 EUR/MWh.

## Archive

`fetch_for_month` gives the last card issued in a month, by today in the
running one, `fetch_on_day` the last one issued by a day, the one in force on
it. Both rewrite the URL the listing links today, or the last one it linked
(`last_card`) for a product it no longer links (`issued_urls`):
the `-MMYYYY-` segment moves, and the suffix's issue date, whatever month it
is of, goes from the day
asked for back to the 1st (`Cosy0809` for September becomes `Cosy3108` to
`Cosy0108` for August). A HEAD is sent for each, eight at a time, up to the
first one there is a card under, which is read. The name without a date comes
last: Mega put the date in product by product, Smart Flex's before 2024, Smart
Fixed's in May 2024, Online Fixed's in February 2025, Cosy Flex's in March,
Cosy Fixed's in June, Online Flex's in September, and Zen, Prepaid and
Off-peak Fixed's in March 2026, whose March cards have both names. A suffix
without a date today (`Prepaid`, `Offpeak-Bi-Var`) is the month's only name.

Why day by day: Mega reissues some cards mid-month, on days that do not carry
over to other months, and the listing links the newest one of the running
month only. Checked for every product in Wallonia from January 2024 to
December 2026: every month with a card has one of the 1st or one without a
date, and the later ones print the same price, fee and formula but in two
months of 2026, when the fixed cards changed price:

| c€/kWh | to 5 March | from 6 March | to 21 April | from 22 April |
|---|---|---|---|---|
| Smart Fixed | 5,02 | 5,73 | 7,60 | 6,59 |
| Cosy Fixed | 5,02 | 6,20 | 7,96 | 6,88 |
| Online Fixed | 4,81 | 5,99 | 7,74 | 6,67 |
| Zen Fixed | 5,02 | 5,73 | 7,60 | 7,60 |
| Prepaid Fixed | 4,17 | 5,36 | 7,11 | 6,03 |
| Off-peak Fixed | 4,49 | 5,67 | 7,43 | 6,35 |

A product Mega stops listing has no archive through the listing, hence
`last_card` on the withdrawn ones, Zen Fixed and Off-peak Impact. Older cards
parse, in every region: Cosy Fixed's from May 2023, Smart Fixed's from August 2023,
Prepaid Flex's from February 2024 and the others' from January 2024. The Flex
cards before are refused: they do not say EGSI where they define their index,
are laid out otherwise, or, Prepaid Flex's, are indexed on a mean weighted by
the RLP. A Flemish card from before 2025 names the Fluvius areas that merged
away, and a Walloon one of 2023 a tariff for each area of ORES: it gives the
energy leg a contract signed on it is priced on (Smart Fixed of November 2024:
6,63 c€/kWh, 111,30 €/year), and no DSO row (`signing_dsos`).

## Quirks and card errors

- The rounding of exact half cents goes down on Mega's cards: Fluvius Kempen
  T1 fixed term 16.16 (Fluvius 15,25 excl. VAT x 1,06 = 16,165; Engie prints
  16,17), Zenne-Dijle T3 fixed term 660.64 (623,25 x 1,06 = 660,645; Engie
  660,65), Fluvius West T2 proportional 1.05 (1,05500). Read as printed.
- Proportional terms are printed with two decimals (ORES 4.29 against the
  CWaPE 4,28944), transport as 0.165 (Fluxys 0,16536).
- RESA's rows kept the supplement for gas brought by road ("supplément
  pour gaz porté", about 0,61 c€/kWh on every tier) through January 2026:
  "RESA 4.86 2.93 2.67" on every card of 2025 and "5.25 3.14 2.86" in
  January 2026, then "4.64 2.53 2.24" from February. Engie printed it in
  January and February 2025 too (4,862) and dropped it from March 2025
  (4,247; 4,64 in January 2026). It is billed only for gas delivered by
  lorry, so from March 2025 to January 2026 a household on RESA's pipes
  was quoted too much. January 2027's cards print it again, "RESA 5.8 3.44
  3.13" for 5,18, 2,82 and 2,52. Read and billed as printed, as the other
  cards' network errors are.
- The cards of January 2027 print Fluxys's transport of 2026, 0.165 for 0,172.
- The Brussels cards of January 2027 print the public service levy of 2026,
  12.59 for a small meter above 5 000 kWh, where Bolt's and TotalEnergies'
  print 12,97 and every other caliber 3 to 4% higher too. The ordinance has the
  amounts follow the yearly mean of the consumer price index, which Statbel
  gives 3,6% higher for 2026 than for 2025: 970,41 for the largest meter in 2026
  becomes 1 005,5, and TotalEnergies prints 1 005,01.
- The Prepaid Fixed card prints `Prepaid-Fix` where the other cards print
  `Carte tarifaire`; nothing is anchored on either.
- The Smart Flex card links `...-Cosy0109.pdf` as the Cosy tariff while the
  listing links `Cosy0809`; both are September Cosy Flex cards.
- The last known price is the card's current formula at last month's index:
  the September Smart Flex card prices August at `+ 1,15` while the August
  card's formula was `+ 1`.
- First-year ristourne: most cards grant one, a c EUR/kWh reduction, a
  reduction of the fixed fee (alone on the Off-peak cards, 32 EUR in
  October 2026), or both. The October 2026 cards grant it "dès la première
  facture d'acompte" during the first contract year, with no cap or
  direct-debit condition; most prorate the fee reduction by days of
  supply, the Walloon and Brussels Zen Fixed cards do not. Up to
  September 2026 it was paid on the first regularisation after twelve
  uninterrupted months (fourteen on Zen Fixed), capped at 848 EUR, some
  cards only with direct debit or with a direct-debit supplement. Prepaid
  grants none. It is not part of the tariff and is not read.
- The fee is owed for every contract year begun, however long the supply
  lasted, on the fixed cards. The variable ones bill six months at least,
  counted from the contract since April 2025 and from the first day as a
  customer before. Since January 2027 every card bills it "au prorata du
  nombre de jours de fourniture effective", with no minimum. It is accrued by
  the day, and what a contract left early still owes is added (`minimum_fee`,
  [the pricing model](../pricing-model.md#the-fee-of-a-contract-left-early)).
- CO2 compensation is an option at 0,15 c€/kWh excluding VAT, not priced.

## Tests

- `test_smart_flex_is_priced_at_the_last_known_ztp`: WL Smart Flex energy leg,
  formula coefficients, month, VAT.
- `test_flex_formula_reproduces_the_printed_price`: the six Flex cards, price,
  fee, formula, index name, and the formula at the index page's August value.
- `test_a_formula_with_another_yearly_fee_is_refused`, on January 2027's card.
- `test_the_forecast_is_kept_when_the_last_known_price_is_missing`.
- `test_fixed_cards`: the six fixed cards, price and fee.
- `test_wallonia_table_collapses_the_ores_sub_areas`, `test_wallonia_levies`,
  `test_flanders_table_carries_the_data_management_fee`,
  `test_brussels_card_reads_the_per_meter_levy`: full rows per region,
  transport, metering, connection fee, excise, levy table.
- `test_a_draft_card_is_refused`: a price of 0.
- `test_a_levy_headed_per_month_is_read_as_a_years`: the Brussels Smart Flex
  cards of January 2024 (a month's amounts) and March 2024 (a year's), and
  `test_a_small_levy_headed_per_year_is_read_as_printed`.
- `test_july_card_prints_the_old_excise_and_the_energy_contribution`.
- `test_november_cosy_flex_is_indexed_to_the_monthly_ztp` (one excise column)
  and `test_april_cosy_flex_keeps_its_own_formula_and_fee` (two), the Flemish
  Cosy Flex cards of issue #19.
- `test_a_card_reads_alike_from_either_pypdf_layout`: both of those cards as
  pypdf 6.21.4 and 7.2.0 put them (`*.pypdf6.txt`, `*.pypdf72.txt`) read to
  the same snapshot as the installed pypdf's text of the PDF.
- Catalog: `test_the_listing_names_the_gas_products_sold`,
  `test_a_product_read_off_its_last_card_is_sold_while_unlisted`,
  `test_discover_reads_the_listing`.
- Refusals: another product, another region, unknown contract, and a card
  missing the formula, the index definition, the contribution statement,
  transport or the month. A Walloon card without the connection fee reads:
  `test_walloon_card_without_the_connection_fee_is_read`.
- Listing: `test_listing_links_the_gas_card`,
  `test_every_contract_is_on_the_listing_where_it_is_sold`,
  `test_a_product_still_sold_off_the_listing_is_built_off_its_last_card`,
  `test_a_product_no_region_lists_without_a_last_card_is_refused`,
  `test_off_peak_impact_is_read_while_unlisted`.
- A link with no card: `test_a_link_to_no_card_is_read_under_the_month_s_issue_date`,
  `test_a_link_to_no_card_fails_as_one_where_the_month_has_none`,
  `test_a_card_not_asked_for_is_no_card_missing`.
- Withdrawn: `test_the_products_dropped_on_30_october_are_withdrawn`,
  `test_a_withdrawn_product_is_not_fetched`,
  `test_a_withdrawn_products_past_month_is_built_off_its_last_card`.
- Archive: `test_the_names_a_months_cards_can_have`,
  `test_a_reissued_card_counts_from_the_day_in_its_name` (the month's last
  card and the one in force on a day),
  `test_a_card_without_a_day_in_its_name_is_read_where_none_has_one`,
  `test_a_month_mega_has_no_card_for` (the CDN's web page under every name),
  `test_the_running_month_is_on_the_last_card_issued_by_today`,
  `test_a_later_name_that_does_not_answer_is_not_taken_for_missing`,
  `test_a_404_is_a_card_missing` and the `fetch_for_month` tests (Brussels
  clock, month refusal, transient failures, future month).
- Index: `test_index_page_reads_both_series_by_delivery_month`,
  `test_index_page_headed_in_another_unit_is_refused`,
  `test_index_table_printed_again_in_another_unit_is_not_read`,
  `test_index_page_without_the_series_fails_loud`,
  `test_fetch_index_reads_mega_s_page`.
