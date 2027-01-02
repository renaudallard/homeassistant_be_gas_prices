# OCTA+

Module: `custom_components/be_gas_prices/providers/octaplus.py`. Tests:
`tests/test_octaplus.py`, fixtures in `tests/fixtures/octaplus/`.

## Where the cards are

- Card: `https://files.octaplus.be/tariffs/G_OCTA_<SLUG>_RE_<VL|WL>_FR.pdf`,
  the electricity pattern with `G_` for `E_`. One card per product and
  region, overwritten in place every month.
- The tariff page https://www.octaplus.be/fr/electricite-gaz-naturel/tarifs
  links every card. Its Brussels gas links are professional cards only
  (`_PR_BR_`); the residential `_RE_BR_` names answer 404. Residential gas is
  sold in Flanders and Wallonia. `discover` reads its residential gas links
  (`G_OCTA_<SLUG>_RE_<VL|WL>_FR.pdf`) for the live check's catalog rows, by
  the contract with that slug (`octaplus_<slug>` for one no contract has):
  the six products sold on 5 November 2026. On 31 December 2026 it still
  linked December's cards, the two Eco Boost products among them, while the
  archive already listed January's (below).
- The next month's card may go up on the last day of the month before (31
  August 2026 13:26 for every product, 30 September 2026 14:13 for Smart
  Variable, Brussels time). `fetch` returns the card as it stands online,
  which the card archive stores under its own month. Until that month
  begins, an installation is priced on the running month's card from the
  archive instead (`month_cards.current_card`, which does so for any
  supplier with an archive), and on the card online only when the archive
  has none.
- Probe: HEAD Last-Modified of the card (for example "Mon, 31 Aug 2026
  11:26:04 GMT" on the September cards), which moves when the card is
  replaced, and the running month, so the card put up early is read again
  once its month begins.
- Reader: pdfplumber layout (`fetch_pdf_text_layout`), which gives one table
  row per line. pypdf puts each DSO value on its own line.

## Products and regions

| Contract id | Label | Slug | Kind | October 2026 (WL) | January 2027 |
|---|---|---|---|---|---|
| `octaplus_basiconline` | OCTA+ Basic Online | BASICONLINE | indexed, monthly | 7,68 c€/kWh, 40,00 €/year | 6,63, 10,00 |
| `octaplus_boostflex` | OCTA+ Boost Flex | BOOSTFLEX | indexed, monthly | 7,82, 65,00 | 6,84, 65,00 |
| `octaplus_boostflexplus` | OCTA+ Boost Flex Plus | BOOSTFLEXPLUS | indexed, monthly | | 8,23, 150,00 |
| `octaplus_smartvariable` | OCTA+ Smart Variable | SMARTVARIABLE | indexed, monthly | 9,49, 160,00 | 8,39, 160,00 |
| `octaplus_boostfix` | OCTA+ Boost Fix | BOOSTFIX | fixed | 8,81, 110,00 | 8,40, 110,00 |
| `octaplus_boostfixplus` | OCTA+ Boost Fix Plus | BOOSTFIXPLUS | fixed | | 9,57, 150,00 |
| `octaplus_ecoboostflex` | OCTA+ Eco Boost Flex | ECOBOOSTFLEX | indexed, monthly | 9,20, 150,00 | withdrawn |
| `octaplus_ecoboostfix` | OCTA+ Eco Boost Fix | ECOBOOSTFIX | fixed | 10,02, 150,00 | withdrawn |

- The index is ZTP RLP M up to December 2026's cards and ZTP M from January
  2027's (below).
- Boost Flex Plus and Boost Fix Plus came with the January 2027 cards, at the
  fees of Eco Boost Flex and Eco Boost Fix and, for Boost Flex Plus, its
  factor and base. The archive listing of that month names neither Eco
  product and its sheet endpoint holds no card of them, so they are marked
  `withdrawn` from 1 January 2027 like the ones below. OCTA+ nowhere says that
  one became the other, so they are contracts of their own.
- OCTA+ withdrew Flux, Eco Flux, Fixed and Eco Fixed with the October 2026
  range; their card URLs went on serving the September cards. An entry on
  one of them fetches nothing and keeps pricing on the last card it holds
  (`contract_withdrawn`). Their definitions stay, marked `withdrawn`, so
  `fetch_for_month` still reads their past cards from the archive: a
  household signed on Fixed in July 2026 is billed on July's card (5,67
  c€/kWh), not September's (8,25), and one signed in February 2026 on
  February's older template card (4,49). June's Eco Flux card indexes on
  TTF RLP M ("TTF RLP M * 1,010 + 19,910") where July's names ZTP RLP M
  with the same figures; it is read on that index.

- Regions: flanders and wallonia for every product.
- The VL and WL cards print the same energy figures. Both print the DSO tables
  of both regions; only the WL card has the connection fee column.
- Smart Variable is a one-year contract ("Durée du contrat 1 an"); the others
  are open-ended.

## How each figure is read

- Product: the card's first line, "GAZ SMARTVARIABLE", "GAZ BOOST FLEX" or
  "GAZ ECO BOOST FIX" up to October 2026 and "SMARTVARIABLE - GAZ",
  "BOOST FLEX - GAZ" or "ECO BOOST FIX - GAZ" on the November and December
  cards, or its first two from January 2027, "BOOST FLEX" over "GAZ", must
  name the contract's slug once its spaces are dropped, or the parse fails.
- Card month: the banner "FICHE TARIFAIRE SEPTEMBRE 2026" gives
  `publication_label` and `valid_until` (last day of that month). The fixed
  cards print no "valables pour tout contrat signé du ... au ..." sentence,
  so up to December 2026 the banner is the only date every card has. The
  cards from January 2027 have no banner and all give the days, "du
  01/01/2027 au 31/01/2027": the month of the first one.
- Energy: "Redevance fixe (€/an) 65,00" and "Coût du gaz (c€/kWh) 6,89".
- Formula (variable cards only), read after "ZTP RLP M", "ZTP M" from January
  2027, or "TTF RLP M" on June 2026's Eco Flux card, whose name becomes the
  leg's index:
  - Boost Flex: "La formule de prix est la suivante, en EUR/MWh HTVA : ZTP RLP
    M * 1,020 + 3,200." Basic Online: "* 1,020 + 1,940", Eco Boost Flex:
    "* 1,010 + 16,910". The withdrawn Flux printed "* 1,010 + 2,160".
  - From November 2026 the sentence states c€/kWh: Boost Flex "La formule de
    prix est la suivante, en cEUR/kWh HTVA : ZTP RLP M * 1,020 + 0,3200.",
    Basic Online "+ 0,1940", Eco Boost Flex "+ 1,6910". The card adds that a
    parameter published in EUR/MWh, as the index is, is divided by 10 before
    the formula applies.
  - Smart Variable: "La formule tarifaire est : ZTP RLP M* 1,15+ 10 EUR/MWh."
    It does not say HTVA, and still states EUR/MWh in November. January
    2027's words it like the others', "en cEUR/kWh HTVA : ZTP M * 1,150 +
    1,0000", the same formula.
  - From January 2027 the formula stands in the left one of two columns and
    breaks after "ZTP", so the layout text puts the other column's words
    between its halves: "HTVA : ZTP", a line of the right column, then "M *
    1,020 + 0,3200. Définition ZTP M = ...", or on Basic Online's card only
    the rest of the first line. The halves are joined before the formula is
    read (`_BROKEN_FORMULA_RE`), but never after "ZTP RLP", which is the other
    index.
  - `factor` = 1,020 / 1000 x 1,06 and `base` = 3,200 / 1000 x 1,06, in
    EUR/kWh with the index in EUR/MWh. The unit is the one stated ahead of the
    formula, or after it on Smart Variable's. A base in c€/kWh is divided by
    100 instead, so the November formulas bill what October's did; read as
    EUR/MWh it came out ten times too small. A formula in any other unit
    fails the parse, and so does one with no unit found in either place:
    all 40 variable cards of this template in the card archive, June to
    November 2026, state it, and the card prints no price at a named index
    value that a formula read on the wrong unit would miss.
- VAT: the cards print "TVAC" and no rate, so `card_vat_rate` is None and the
  formulas are grossed up by the statutory 6% (`const.VAT_RATE_REDUCED`).
- Price: the only price on a variable card is "prix moyen estimé pour les 12
  prochains mois", computed on the forward "V-test" value OCTA+ publishes at
  octaplus.be/prixattendus (`paramètres_forward_fr.pdf`, column "ZTP
  Moyenne pondérée"). The card prints no figure at the last known index, so
  `IndexedRates.price` is that estimate. `settled` is False: ZTP RLP M is
  only known once the delivery month is over.
  - Check: V-test 09/2026 = 62,209 EUR/MWh gives Flux 6,889, Eco Flux 8,771
    and Smart Variable 8,643 c€/kWh with 6% on top, against 6,89, 8,77 and
    8,64 printed. Smart Variable only reproduces grossed up, so its formula is
    excluding VAT too. June (44,244: Flux 4,97, Smart Variable 6,45) and July
    (39,377: Flux 4,44) reproduce the same way, and so does November (89,194:
    Boost Flex 9,98, Eco Boost Flex 11,34 and Basic Online 9,85, their bases
    read in c€/kWh, and Smart Variable 11,93). January 2027's cards name a
    column the document did not have yet, "ZTP Consommation moyenne
    arithmétique"; the four printed prices are their formulas at one value,
    60,09 to 60,13.
- DSO table, "LES TARIFS DES RÉSEAUX (c€/kWh)": columns 0-5000 kWh terme fixe
  (€/an) and terme proportionnel (c€/kWh), 5001-150 000 kWh the same, Tarif
  Gestion données (€/an, "-" in Wallonia), Transport (c€/kWh). No T3.
  - Flanders: the rows between "Région flamande" and "Région wallonne",
    labelled as `FLUVIUS_LABELS` spells them, e.g. "Fluvius West 19,03 2,69
    101,02 1,05 18,92 0,165".
  - Wallonia: the rows between "Région wallonne" and "LES SURCHARGES": RESA
    and the five ORES sub-areas, which must agree, e.g. "RESA 34,59 4,64
    122,05 2,53 - 0,165".
  - Proportional terms are rounded to two decimals (2,69 where Fluvius
    publishes 2,69459).
- Levies, "LES SURCHARGES (c€/kWh)", columns Droits d'accise spéciaux,
  Cotisation sur l'énergie and, on the WL card, Redevance raccordement
  Wallonie, taken from each row in that order:
  - "Consommation entre 0 & 12.000 kWh 1,0929 0,1058 0,0075": excise first
    slice, energy contribution, connection fee.
  - "Consommation > 12.000 kWh 1,1830 0,00": excise second slice, energy
    contribution.
  - The connection fee is mandatory on a Walloon card: the first row needs a
    third figure and the card the "Redevance raccordement Wallonie" heading.
    A WL card without them, or a VL card read for Wallonia, fails the parse.
  - No Brussels levy: there is no residential Brussels card.

## The index and where its values come from

- "ZTP M" (cards from January 2027) is the "Moyenne arithmétique des cotations
  ZTP EGSI day ahead et le week-end par mois pour le mois de livraison". The
  document below gives it from January 2026 on since its upload of 31 December
  2026. It was 2,25 EUR/MWh from ZTP RLP M in October 2026 (85,64 against
  87,89) and at most 0,52 in the 23 other months from December 2024 to
  November 2026. Contracts signed on a card before keep ZTP RLP M.
- https://www.octaplus.be/prixgaz answers 308 to
  `https://files.octaplus.be/tariffs/param%C3%A8tres_gaz_fr.pdf`. The module
  asks the short link, which is what the cards name.
- The PDF is a table, one row per delivery month over a rolling window
  (01/2025 to 12/2026 on 31 December 2026). Its columns are TTF101 Mois,
  TTF103 Trimestre, TTF RLP Mois, ZTP RLP Mois, ZTP M and ZTP RLP Trimestre,
  e.g. "12/2026 87,577 75,241 72,508 71,964 72,202 80,804", under a heading
  on three lines with "Periode ZTP M" on the middle one. Up to the upload of
  30 November 2026 it had no ZTP M and one heading line, "Periode TTF101 Mois
  TTF103 Trimestre TTF RLP Mois ZTP RLP Mois ZTP RLP Trimestre", which is
  still read: it is the one the archive holds.
- A month not over prints "-" or leaves the cell blank ("12/2026 87,577
  75,241"); a short row lacks its last columns. A row with only one of the two
  monthly RLP columns is not read, since it does not say which one it prints.
  A row of five figures has ZTP M or the quarter's value last: the rows of
  2025 have no ZTP M, and a later one ending within 0,01 of a value another
  row prints for its quarter has none either.
- `parse_index` checks the heading and returns the three monthly columns the
  cards name as `{"ZTP M": {"2026-12": 72.202, ...}, "ZTP RLP M": {"2026-12":
  71.964, ...}, "TTF RLP M": {"2026-12": 72.508, ...}}` in EUR/MWh. The other
  columns are no gas card's index and are not read. Any other heading is
  refused, and the held table keeps pricing.
- The table carries no unit. The document states it once, in its opening
  sentence, "La formule de prix du Gaz Naturel d'OCTA+ est basée sur les
  indices (€/MWh HTVA) avec les définitions suivantes", and `parse_index`
  reads the values only when that is the one unit stated: a document
  stating another (c€/kWh, as the cards' formulas were restated in November
  2026, or TVAC), none, or a second one beside it is refused, and the held
  table keeps pricing.
- Definitions differ slightly: the PDF and the Smart Variable card say ZTP
  DAP quotes weighted by the Synergrid RLP; the Boost Flex, Eco Boost Flex
  and Basic Online cards, like Flux before them, say EGSI ZTP indices
  weighted by the RLP.
- Oddities in the PDF, in columns not read: TTF101 prints 52,974 for both
  03/2026 and 04/2026, and ZTP RLP Trimestre prints 45,625 for 06/2026 against
  45,624 for 04 and 05/2026.

## The archive

- Listing: `https://srv.octaplus.be/websiterest/getTarifArchive?Lang=FR&Region=<VL|WL>&AnneeMois=YYYYMM&Nrj=G&Canal=website&TypeContrat=RE`.
  JSON `{"Response": [{"NomPdf": "2026-10 G OCTA+BOOSTFLEX RE WL FR.pdf", ...}]}`.
  Region=BR is an empty list; a month not published yet (202610 on
  2026-09-29) too.
- Card: `https://srv.octaplus.be/websiterest/getTariffSheet?Canal=website&RequestedPDF=<name>`
  answers `{"Response": {"Ok": "True", "TariffSheet":
  "data:application/pdf;base64,..."}}`. A name it does not hold is answered
  200 with `{"Ok": "False", "Message": "E-ECP"}`, which reads as no card. A
  sheet that is not base64, ASCII or not, is an `ExtractorError`.
- The bytes go through `_pdf.render_pdf("layout", ...)`, so the card archiver
  sees them like any card fetched by a reader.
- Names: the March 2026 listing named the fixed cards FIXEDD and ECOFIXEDD,
  both revisions titled "Tarif : Fixed - valable à partir du 16/03/2026" and
  "Tarif : Eco Fixed - valable à partir du 16/03/2026"; a unique name that
  differs only by a doubled letter is accepted, and `parse_older` takes the
  title's "valable à partir du" off when its date is in the card's month
  (`_OLDER_FROM_RE`). Fixed is 6,39 c€/kWh on it and Eco Fixed 7,43. The sheet
  endpoint also still serves the first March cards under the plain names,
  5,50 and 6,46 c€/kWh with the same fees, but the listing does not name
  them, so the month is the revision. `fetch_on_day` gives a household that
  signed, or whose supply started, before the 16th the card under the plain name
  (`_read_on`, the revision's day off its title).
- Products listed since 2023-01 (WL and VL alike): CLEAR and ECOCLEAR
  (2023-01 to 2025-12), FIXED and ECOFIXED (from 2023-07), SMARTVARIABLE
  (throughout), FLOW and ECOFLOW (2025-02 to 2025-12), FLUX (from 2025-07),
  ECOFLUX (from 2026-01); from 2026-10 BOOSTFIX, BOOSTFLEX, ECOBOOSTFIX,
  ECOBOOSTFLEX and SMARTVARIABLE. Basic Online has never been listed, while
  the sheet endpoint serves its cards from 2026-10 on under the plain name
  ("2026-12 G OCTA+BASICONLINE RE VL FR.pdf"), so a product the listing does
  not name at all is asked for under that name (`_pick_archive_name`); a
  month with no such card answers "Ok": "False", which reads as no card.
- Template: cards from June 2026 on are read whole. The cards before, back
  to December 2023 at least, use an older template ("Tarif : Flux",
  "Clients résidentiels en Wallonie - 05/2026 - Tarifs 6% TVAC") set in
  spaced glyphs under drop capitals, which pdfplumber's layout text reads
  column by column. `parse_older` reads its energy leg from pdfplumber's
  word rows (`_pdf_render.extract_pdf_text_rows`, the "rows" render) with the
  spaces taken out: "Redevance fixe (€/an)" (the label without "(€/an)" on
  some Smart Variable cards), the first figure after "Coût du gaz", both
  without their first letter, which the drop capital also takes on the
  Walloon cards of July 2024 to June 2025, and the plain formula line "ZTP
  RLP * 1,01 + 2,16 €/MWh." It reads no DSO row, so it prices a contract
  signed on it and no month's network. Every Fixed, Eco Fixed, Flux, Eco
  Flux and Smart Variable card the archive serves from September 2025 to
  May 2026 reads (78 in both regions, checked on 2026-10-27). Up to December
  2025 a variable card prints "Prix mensuels", the formula at the month
  before's ZTP RLP M (Flux September 2025: 3,67 at August's 32,18 with
  6 %), beside "Prix estimés"; from January 2026 only the estimate. Seen on
  that template: the Walloon connection fee printed 0,075 c€/kWh (ten times
  the regulated 0,0075), a transport heading in c€/MWh over c€/kWh values,
  and a stated 6% rate.
- A card naming another month than the one asked for is refused.

## Known quirks and card errors

- Up to December 2026 the fixed cards bill the fee per contract year begun,
  the variable ones by the day with six months at least; from January 2027
  neither says so any more. It is accrued by the day, and what a
  contract left early still owes is added (`minimum_fee`, [the pricing
  model](../pricing-model.md#the-fee-of-a-contract-left-early)).
- Energy contribution: the cards since August 2026 print 0,1058
  c€/kWh on the first excise slice and 0,00 on the second; June and July
  printed 0,1058 on both. The law zeroed it from 1 August 2026. The card is
  read as printed (the first slice's figure) and `_resolve` applies the
  delivery month's law.
- The January 2027 cards print December's network table, data management fee
  (18,92 for 19,59) and transport again, against the regulators' 2027 sheets:
  at 17 000 kWh a year 53 EUR too low for
  RESA and 42 for ORES, and up to 24 EUR too high for Fluvius (West; about
  1 EUR or less for Limburg and Antwerpen). They are billed as printed. The
  excise is December's too (1,0929 where the law has 1,2073 from 1 January),
  which is not billed: `_resolve` applies the law's.
- July 2026: the Flux WL card already printed the August excise (1,0929 /
  1,1830) while the Fixed VL card still printed 0,8724 / 0,9623.

## Tests

`tests/test_octaplus.py`:

- Boost Flex WL: index, factor, base, formula text, estimate, fee, month,
  VAT basis. Eco Boost Flex and Basic Online VL: formula, estimate and fee.
  Smart Variable VL (September): its formula spelling, estimate and fee.
- The printed estimate equals the formula at the V-test value read from
  `paramètres_forward_fr.pdf` (Smart Variable, September).
- November's Eco Boost Flex VL: the formula in c€/kWh read with its base over
  100, its estimate at the November V-test value, and a formula in another
  unit refused.
- Boost Fix WL and Eco Boost Fix VL: price and fee. November's Boost Fix WL,
  whose heading puts the product first: price, fee, month, and another
  product refused.
- January 2027's cards: `test_the_january_2027_variable_cards` (the four
  variable products, their formulas at one value giving the printed prices),
  `test_a_january_2027_fixed_card`, one without its days refused, and a
  formula broken after "ZTP RLP" refused.
- Flanders table (Fluvius West in full, Kempen) and Wallonia table (RESA and
  ORES in full, five ORES rows collapsed).
- Levies on the WL and VL cards; a VL card read for Wallonia, Brussels,
  another product's card and a card without its formula all fail.
- `parse_index` on `paramètres_gaz_fr.pdf`, its heading check, and the unit
  its opening sentence states (another unit, none, or two refused); on
  `paramètres_gaz_fr_2026-11.pdf`, rows with blank cells, and a row with
  one monthly column blank left out.
- ZTP M on `paramètres_gaz_fr_2027-01.pdf`:
  `test_the_plain_mean_is_octaplus_s_own_from_january_2026`, and a row without
  its last columns: `test_a_row_without_its_last_columns_tells_them_apart`.
- Catalog: `test_the_january_2027_listing_names_the_plus_products`,
  `test_the_tariff_page_names_the_gas_products_sold`,
  `test_discover_reads_the_tariff_page`.
- `fetch` and `probe` URLs, the probe key moving with the month, and
  `current_card` on the last day of a month taking the running month's card
  from the archive.
- `fetch_for_month` with the real archive replies: URLs built, render hook,
  a sheet the archive does not hold, a doubled-letter name, Basic Online
  asked for under its plain name while the listing omits it, another month
  refused, the older template read for its energy leg, transient failure
  raised, Brussels not asked.
- Older template: `test_an_older_fixed_card_gives_its_price_and_fee`,
  `test_an_older_variable_card_is_priced_at_its_monthly_column`,
  `test_an_older_walloon_card_whose_drop_capitals_swallow_a_letter_is_read`.
