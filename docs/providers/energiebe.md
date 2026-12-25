# energie.be

Module: `custom_components/be_gas_prices/providers/energiebe.py`. Tests:
`tests/test_energiebe.py`, fixtures in `tests/fixtures/energiebe/`.

## Where the cards are

- Current cards: https://www.energie.be/api/v1/data/contracts, the JSON the
  site itself reads. The gas card of a product is
  `contracts[tariffType].contractTypeNgRes.gasDocument`, tariffType
  `Variable` or `Fixed`. Until December 2026 it was the `tariffDocument` of
  `contractTypeNgRes`, `contractTypeElRes` holding the electricity card; on
  17 December 2026 both held `electricityDocument`, `gasDocument`,
  `elecAndInjectionCombinedDocument` and, for Variable, `injectionDocument`,
  with no `tariffDocument`. Where an answer has no `gasDocument`, as in
  those the card archive captured before, the `tariffDocument` is read.
  The URL is an opaque blob, e.g.
  `https://energie.blob.core.windows.net/cms/assets/gas_variable_residential_69c189a3eb_68f3c5efbd.pdf`.
  All 154 card links the two endpoints gave on 6 November 2026 were on that
  storage account, and a link anywhere else is passed over as no card.
- There is no gas document key. The Dynamic contract has no gas card: the
  site says a gas contract beside it "is standaard variabel".
- No probe: the contracts endpoint answers HEAD with a 405, and the blob's
  Last-Modified is only reachable after reading it. The September, October
  and November 2026 cards were served at the same two addresses, each
  replacing the last; the December 2026 ones came under new names.

## Products and regions

| Contract id | Label | tariffType | Kind | Regions |
|---|---|---|---|---|
| `energiebe_variable` | energie.be Gas particulier online | Variable | indexed, monthly | flanders |
| `energiebe_fixed` | energie.be Gas vast particulier online | Fixed | fixed | flanders |

- "Tariefkaart geldig voor de levering van aardgas aan particuliere klanten
  in Vlaanderen"; the DSO table is Fluvius only.
- Both run one year ("De Leveringsovereenkomst heeft een duurtijd van 1
  jaar").

## How each figure is read (pdfplumber layout text)

- Card month and product: the title line, "Gas particulier online –
  september 2026" or "Gas vast particulier online – september 2026" ("online"
  is missing on the December 2025 cards, "particulier" on the October 2026
  ones: "Gas online – oktober 2026", "Gas vast online – oktober 2026"). The
  word "vast" must match the contract asked for, and the variable card must
  print a formula and the fixed card "De energieprijs is een vaste prijs"
  and no formula.
- Price: the figure opening the line under "Energieprijs" ("6,88 formule
  ..." or "8,06 looptijd ..."), c EUR/kWh incl. VAT. Its unit is the line
  under it, "(c€/kWh)", and is part of what is read: a card stating
  another unit there, or none, is refused, since a price restated in €/kWh
  would read a hundredth of itself.
- Fee: "Vaste vergoeding" / "35" / "(€/jaar)", yearly. A new customer who
  leaves pays at least six months of it on the variable card and the first
  year on the fixed one (`minimum_fee`, [the pricing
  model](../pricing-model.md#the-fee-of-a-contract-left-early)).
- Formula (variable): "formule (excl. btw): (1,014x TTF_RLP+ 0,16) c€/kWh".
  TTF_RLP is in c EUR/kWh, so with the index in EUR/MWh factor = 1,014 / 1000
  x 1,06 and base = 0,16 / 100 x 1,06.
- Recompute: the formula's "c€/kWh" is its result's and says nothing of the
  index, so a card restating TTF_RLP in EUR/MWh with its factor a tenth, as
  EBEM and Ecofix print theirs, would still match and read a tenth of its
  price. The formula therefore has to give the printed price back at the
  estimate the card prints, "(VNR methodologie): 6,24 c€/kWh" ("4,30c€/kWh"
  in May and June 2026, the unit wrapped after its slash on the plain
  reading of the November 2026 cards), within 0,5%, and a card printing no
  estimate in c€/kWh, or missing its price, is refused. Price and estimate
  are both rounded to the hundredth, 0,0104 c EUR/kWh at the most, half a
  percent of a price of 2,09; the twelve cards of December 2025 to November
  2026 are within 0,0085, 0,24% of the lowest. A factor a tenth of itself
  misses by 85% or more, a base a tenth of itself by 1,6% of November's 9,76
  and more of a lower price.
- VAT: the card says "Alle prijzen zijn inclusief btw tenzij anders vermeld"
  and never states the rate, so `card_vat_rate` is None and the formula is
  grossed by `const.VAT_RATE_REDUCED`. The printed price at the printed VNR
  estimate confirms the 6%.
- DSO table, "Nettarieven" to "Taksen en heffingen": Klein verbruik Variabel
  (c EUR/kWh), Vast (EUR/year), Gemiddeld verbruik Variabel, Vast, Transport
  (c EUR/kWh, 0,1654 on every row), Databeheer (EUR/year). No T3. Labels
  "Fluvius (Antwerpen )" and so on, matched against the shared
  `FLUVIUS_LABELS` (the brackets and stray spaces score above 0,91, the next
  best row below 0,73).
- Excise: "Bijzondere accijns op Energie (c€/kWh) kleiner dan 12.000kWh
  1,0929" and "groter dan 12.000kWh 1,1830", read as printed.
- Energy contribution: "Bijdrage op de Energie (c€/kWh) 0". The cards
  before August 2026 print "0, 1058" with a stray space, which reads as
  0,1058, and one of them without the row is refused; from August 2026, the
  month the law zeroed the levy, a missing row reads as zero.

## The November 2026 template

On 3 November 2026 energie.be replaced both cards with a new template, the
variable one at 15:05 UTC and the fixed one at 17:18 UTC, as it had its
electricity cards that day.

- The month has a title line of its own, "Tariefkaart november 2026 -
  Particulier", and the product the line under it, "Gas vast online" or
  "Gas online" (`_TEMPLATE_RE`); that line is what names the product.
- The price and the standing charge share a row under "Energieprijs Vaste
  vergoeding", which the layout reading prints out of order on the fixed
  card: "35", "10,44", "€/jaar", "c€/kWh" on four lines. The
  Midden-Vlaanderen label wraps around its figures there and the West label
  sits under them.
- So such a card is read off pypdf's plain text, a second download when the
  layout reading shows the title (`_read`). There each figure keeps its
  label: "Energieprijs" over "10,44 c€/kWh", "Vaste vergoeding" over "35
  €/jaar" (`_PRICE_RE` and `_FEE_RE` take the unit beside the figure, and
  no other unit), the formula and the levies as before. Only the Midden-Vlaanderen label still wraps, over two
  lines above its figures, and is joined back (`_WRAPPED_LABEL_RE`), since
  the table reader looks one line up only.
- "Taksen en heffingen" now comes before "Nettarieven", so the DSO table
  runs to the end of the text.
- The fixed price went from 8,57 to 10,44 c EUR/kWh. The variable card kept
  its formula, (1,014 x TTF_RLP + 0,16), and its fee of 35, printing 9,76 at
  an estimate of 8,92.
- The project's card archive holds 22 energie.be rows, all of the older
  template; they replay identically through this code.

## Index

- The document is read by position (`fetch_pdf_text_layout`). energie.be
  adds a month's value to the file it already serves: the document of
  3 November 2026 is October's with "8,81" added for October, and the plain
  text prints that cell after the page's footer, past the table, so read
  that way the table still ended with September on 11 November. By position
  the cell sits in its row ("Oktober 4,03 3,20 8,81"), and the three
  documents held read the same both ways apart from it. The plain text is
  still read when the table by position does not parse, a figure pdfplumber
  split for instance.
- energie.be's document can run late, and its cards print only a VNR
  estimate. For the months after
  its newest value, `fetch_index` adds Trevion's TTF_RLP as a stand-in
  (`trevion.published_since`, the series `stand_in_name("TTF_RLP")`). The two
  agreed within 0,05 EUR/MWh in each of the 22 months from December 2024 to
  September 2026; the Energy Together brands' series differ by 0,1 in six of
  them. A month priced on the stand-in stays provisional and the price
  sensor's `index_stand_in` says so; energie.be's own value replaces it once
  published. Trevion out of reach leaves energie.be's own values, and the
  card archive keeps the stand-in out of `indices/energiebe.json`.

- TTF_RLP: "de RLP-gewogen TTF dagprijzen op de TTF Day Ahead Market",
  the delivery month's mean in c EUR/kWh. Known after the month, so
  `settled` is False, and the card prints the formula at a VNR estimate
  ("Weergegeven prijs op basis van de ingeschatte index (VNR methodologie):
  6,24 c€/kWh"). The printed price is the formula at that estimate, and
  it is the `price`; the estimate checks the formula.
- The factor changes from card to card: 1,025 from December 2025 to August
  2026, 1,014 in September 2026. March 2026 printed a base of 0,10 instead
  of 0,16.
- `fetch_index` reads https://www.energie.be/api/v1/data/document?key=Indexation,
  a 302 to `Indexation_Parameters_<hash>.pdf`. Its TTF_RLP table (years
  2024 2025 2026 across, months down) is read with pdfplumber, by position,
  and with pypdf when that reading does not parse: pypdf keeps every figure
  whole where pdfplumber splits some of the Belpex ones ("11,2 1"). Values
  are c EUR/kWh with two decimals, times 10 into EUR/MWh (August 2026: 6,17,
  so 61,7).
- Up to September 2026 the table was headed "TTF_RLP (c€/kWh)" and pypdf
  gave one cell per line. The October 2026 document heads it "TTF_RLP in
  c€/kWh (Per maand) - gas" and gives one row per line, the first with its
  values before its label and glued to it ("3,00 4,81 3,41Januari"): values
  read before any month name are the first one's. The table ends at the
  next "Belpex_SPP" or "De parameter". Both documents give the same values
  for the months they share.
- A month the latest year has not reached is a shorter row, so values fill
  the years from the left. A figure that does not look like "d,dd", or a row
  with more values than years, fails the parse rather than shift a column.

## Archive

- https://www.energie.be/api/v1/data/tariff-cards?isProfessional=false&tariffType=Variable
  (or `Fixed`): `tariffCards[]` with `date` "YYYY/MM" and `gasDocument`.
  34 months, November 2023 to August 2026, published in arrears; a month it
  does not list is None. On 17 December 2026 it ignored `tariffType` and
  answered 114 rows, November 2023 to December 2026, the running month
  included: Dynamic, Fixed and Variable for each month, in no fixed order,
  each naming its product in `tariffTypeEnumValue`, which the row is
  matched on. A row without it is taken as the product asked for, as
  before. The Dynamic rows have no `gasDocument`. A card of the other
  product is refused all the same, by its title.
- The cards of January to November 2025 are page images (9 characters of
  text), so `CardNotReadableError`, so None; so are the June and December
  2024 cards checked. The November 2023 card has text but prints a formula
  in EUR/MWh ("1,030 x TTF_RLP+ €5,5/MWh"), the ten pre-2025 Fluvius areas
  and an older title ("Gasparticulier –november2023"), and is refused. The
  readable archive is December 2025 to August 2026, both products.
- No clock is involved; a card naming another month than its row is refused.

## Known quirks and card errors

- The printed price and the printed VNR index are both rounded to two
  decimals. On the ten readable variable cards the formula at the printed
  index lands within the price's own rounding (0,005 c EUR/kWh) on seven,
  and 0,006 to 0,009 off on December 2025, January 2026 and March 2026,
  which the index's rounding (up to 0,0054 once through the formula)
  accounts for.
- Fluvius West T2 proportional prints 1,05 where EBEM and Frank print 1,06
  and Fluvius's 2026 tariff is 1,05500: a rounding difference.
- pypdf breaks the card's figures across lines ("6,\n88", "1,0\n14"), so the
  cards are read with pdfplumber's layout text. On the November 2026
  template it is the other way round (see above).

## Tests

- `test_variable_card_reads_the_formula_and_its_vnr_price`: formula, price,
  fee, VAT basis and the check at 62,4 EUR/MWh (September).
- `test_the_october_card_leaves_particulier_out_of_its_title`.
- `test_the_factor_is_read_per_card`: August's 1,025 and its 5,55 estimate.
- `test_a_formula_that_misses_its_printed_price_is_refused` (the index
  restated in EUR/MWh, a factor a tenth or ten times, a base a tenth, no
  estimate), `test_the_printed_price_is_held_within_half_a_percent` and
  `test_a_november_2026_card_on_an_index_in_eur_mwh_is_refused`.
- `test_fixed_card`, `test_a_fixed_price_in_another_unit_is_refused` (in
  €/kWh, in €/MWh, without a unit), `test_card_of_the_other_product_is_refused`.
- `test_dso_table`: the Antwerpen row in full, Kempen and West cells.
- `test_levies_as_printed`, `test_december_2025_card` (no "online", "0,
  1058"), `test_pre_2025_layout_is_refused`, `test_only_flanders`.
- `test_index_document` (the document up to September 2026),
  `test_the_october_2026_index_document` (the new heading, one row per line,
  January's values before its label, September 2026 at 7,53),
  `test_an_index_row_with_more_values_than_years_is_refused`,
  `test_the_realised_index_reprices_the_august_card` (6,87 at the realised
  6,17 against 6,20 printed on the estimate).
- `fetch`, `fetch_for_month` (row URL and query, month refusal, missing row,
  page-image card, transient raise) and `fetch_index` on the October 2026
  document, with the fetch helpers mocked; a card linked off energie.be's
  storage is never read (`test_a_card_link_off_energiebes_storage_is_not_read`).
- The November 2026 template: `test_the_november_2026_fixed_card_is_read`,
  `test_a_november_2026_price_in_another_unit_is_refused`,
  `test_the_november_2026_variable_card_is_read`,
  `test_the_november_2026_network_rows_are_read` (Midden-Vlaanderen and
  West on both cards), `test_a_november_2026_card_of_the_other_product_is_refused`,
  `test_a_november_2026_card_without_its_plain_text_is_refused` and
  `test_the_plain_text_is_fetched_for_the_november_2026_template_only`.
