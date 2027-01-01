# Eneco

Module: `custom_components/be_gas_prices/providers/eneco.py`. Tests:
`tests/test_eneco.py`, fixtures in `tests/fixtures/eneco/`.

## Where the cards are

- Listing: https://eneco.be/nl/elektriciteit-gas/tariefkaarten/ (the path
  without the trailing slash answers a 308 to it). It links every current
  card, gas and electricity, as a full URL.
- Card: `https://cdn.eneco.be/downloads/nl/general/tk/BC_032_<ISSUE>_NL_ENECO_GAS_<TOKEN>.pdf`.
  `ISSUE` is `01` and the card's `YYMM` (`012609` for September 2026); the
  card repeats it as "Tariefkaart versie 012609". From January 2027 each
  region has a card of its own, `11` and the `YYMM` in Flanders, `21` in
  Wallonia ("Tariefkaart versie 212701 voor Wallonië"), and the one of both is
  no longer issued (`012701` answers 404).
- `fetch` reads the listing and takes the first link matching the product's
  token, closed by `.pdf` so `FLEX` never matches `FLEX_ONE` nor `FIX`
  `FIX_ONE` (`card_url`), of the region's own cards or those of both. A card
  of the other region is never taken, and has no row for this one.
- One Dutch card served Flanders and Wallonia up to December 2026. A French
  card exists under `/downloads/fr/` and is not read.
- No probe: the listing sends `Cache-Control: no-store` and a new ETag on
  every request, and the card URL is only known from the listing.
- `discover` reads the same listing for the live check's catalog rows: each
  `GAS_<TOKEN>` link names a product, by the contract with that token
  (`eneco_aardgas_<token>` for one no contract has), a token being at most
  32 capitals and underscores (`FLEX_ONE`, the longest used, is 8). The
  listing of 30 September 2026 linked Vast and not yet Fix One, that of 5
  November the three products sold.

## Products and regions

| Contract id | Label (card title) | Token | Kind | Regions |
|---|---|---|---|---|
| `eneco_aardgas_vast` | Eneco Aardgas Vast | FIX | fixed | flanders, wallonia |
| `eneco_aardgas_fix_one` | Eneco Aardgas Fix One | FIX_ONE | fixed | flanders, wallonia |
| `eneco_aardgas_flex` | Eneco Aardgas Flex | FLEX | indexed, monthly (quarterly before April 2023) | flanders, wallonia |
| `eneco_aardgas_flex_one` | Eneco Aardgas Flex One | FLEX_ONE | indexed, monthly | flanders, wallonia |

- No Brussels: Brugel's supplier list notes "Eneco ne propose actuellement
  plus de contrat aux nouveaux clients résidentiels bruxellois", and the cards
  said "voor Vlaanderen en Wallonië" while one served both.
- Vast is "vast tijdens het eerste jaar" and "geldig binnen de grenzen van de
  beschikbare volumes": Eneco may stop selling it before the month ends. It
  left the listing on 30 October 2026, Fix One being the fixed product sold
  since, and is withdrawn from that day: the setup still offers it, marked
  †, to a household whose contract runs on it, an entry on it keeps pricing
  on its last card, October's, `fetch` refuses it, and the comparisons and
  the live check leave it out. Its past issues are still built off the CDN's
  names.
- Fix One (from October 2026) is "een contract van bepaalde duur met een
  looptijd van 1 jaar", sold "binnen de grenzen van de beschikbare volumes"
  like Vast, at its own price and fee (9,07 and 65,00 in October 2026,
  against Vast's 9,26).
- Flex is open-ended, Flex One "een contract van 1 jaar". Same layout and
  factor; the base differs, and in October and November 2026 the fee too
  (65,00 on Flex, 50,00 on Flex One, which went back to 65,00 in December).
- The parser refuses a card whose first line is not the contract's label,
  since Flex and Flex One are otherwise indistinguishable.

## How each figure is read (pypdf text)

- Card month: "Tariefkaart september 2026 van Eneco". `publication_label`
  and `valid_until` (end of that month) come from it.
- Energy, under "VERBRUIK (€cent/kWh)":
  - Vast and Fix One: "65,00 9,13" on one line, yearly fee then price.
  - Flex and Flex One: the fee alone ("65,00"), then "7,76 Geschatte
    jaarprijs", then "7,67 Maandprijs". `price` is the Maandprijs. Cards
    before 2025 put a ">" before each label; both forms are read.
  - The fee is "forfaitair en integraal verschuldigd vanaf levering tenzij
    de wetgeving beperkingen oplegt", with no term. `_minimum_fee` reads it
    as [Eneco's page on its
    prices](https://eneco.be/nl/contact/alles-over-je-energietarief/) puts
    it: a new customer pays six months of a variable product's fee, and
    twelve of a fixed one's, when leaving before then ([the pricing
    model](../pricing-model.md#the-fee-of-a-contract-left-early)). The cards
    of January 2027 say "pro rata het aantal leveringsdagen", which sets no
    minimum.
  - Formula: "(0,1 X TTFDAW-RLP-M + 1,074) X 1,06". The multiplier is the
    VAT and is applied once: factor = 0,1 x 1,06 / 100, base = 1,074 x 1,06 /
    100 (EUR/kWh, index in EUR/MWh). From January 2027 the same formulas
    name TTFDAH-AVG-M. Any other index name fails the parse. It is the
    last row under the heading, which every Flex
    card since November 2023 and every Flex One card prints as
    "(€cent/kWh)", and only that is accepted: a formula under a VERBRUIK
    heading in another unit, or away from the table, is refused rather than
    read on the €cent scale. A card restating the heading itself loses its
    Maandprijs and is refused already.
  - The formula is also held to the Maandprijs: at the index value the
    footnote names in €/MWh ("(10/2026: €88,2882/MWh)") it has to give it
    back within 0,5%. Every archived card does so within 0,124%, the
    rounding of a price printed to the hundredth, while a factor ten times
    off misses it by 65% or more and a base by 2,2% or more. The footnote is
    the only place the card states the index's unit, so this is what
    catches a card restating the index alone in c€/kWh, its factor ten
    times larger: it misses its Maandprijs, or names no value in €/MWh.
    Either way it is refused rather than billed about nine times too high.
  - Flex before April 2023 indexed per quarter: the fee, then "21,84 >
    Kwartaalprijs" with the estimate above or below it or none, then
    "(0,1 X TTFDAW-RLP + 1,07) X 1,06" (October 2022), held to the
    Kwartaalprijs at the footnoted quarter, "(3de kwartaal 2022:
    €195,2918/MWh)". The twelve cards of April 2022 to March 2023 give it
    back within 0,04%. The leg is on TTFDAW-RLP, `period` "quarter". The
    cards of January to March 2022 carry "X 1,21", the 21% VAT of the day,
    and are refused, as are those before 2022, on TTFDAW-S41.
- VAT: "Alle prijzen en tarieven zijn inclusief 6% btw" into `card_vat_rate`.
- DSO table, after "Netbeheerder": columns T1 vaste term (€/jaar), T1
  proportionele term (€cent/kWh), T2 vaste term, T2 proportionele term,
  Meteropname (€/jaar). Meteropname is the Flemish data management fee
  (18,92) and a dash on the Walloon rows. No T3: the card only applies up to
  100 MWh a year.
  - Flemish labels as printed: FLUVIUS ANTWERPEN, HALLE VILVOORDE, IMEWO,
    KEMPEN (IVEKA), LIMBURG, MIDDEN VLAANDEREN (INTERGEM), WEST, ZENNE DIJLE.
    The bracketed old names are labels only; the figures are the new areas'
    (they match Fluvius's 2026 tariffs and Engie's card).
  - Walloon labels: the five ORES sub-areas (must agree, collapse to `ores`)
    and TECTEO RESA (TECTEO - RESA on the older cards).
- Transport: not a column but a note, "Voor het jaar 2026 raamt Fluxys deze
  kosten op 0,165 €cent/kWh (incl. btw)", passed as `transport=`.
- Excise, "Federale Accijns (€cent/kWh)" with columns "Bijzondere accijns" and
  "Energiebijdrage": "Verbruik tussen 0 en 12.000 kWh 1,0929 0,0000" and
  "Verbruik > 12.000 kWh 1,1830 0,0000". Read as printed; the two
  contribution cells must agree.
- Walloon connection fee: "Aansluitingsvergoeding < 1 GWh 0,0075 €cent/kWh";
  a Walloon card without it reads as zero, since the law's fee is billed
  whatever a card prints. The row above it ("0 - 100 kWh/jaar 0,0075 €") is
  the same rate on the first 100 kWh and is not read.

## Index

- TTFDAH-AVG-M: the index of the cards from January 2027, footnoted
  "(12/2026: €72,75/MWh)" on them. On 1 January 2027 neither indexation PDF
  had a column for it and eneco.be/indexatie did not describe it, so a month
  on it is priced at the card's Maandprijs, provisional, until the PDF gives
  its values. A table of its own in the PDF, under a heading that names it
  alone, would be read. The live check reports the missing column as a notice
  until 11 February 2027.
- TTFDAW-RLP-M: the RLP-weighted mean of the ICIS Heren TTF day-ahead and
  weekend mid prices over the delivery month (eneco.be/indexatie), known only
  at month end, so `settled` is False. The card's Maandprijs is the formula at
  the last closed month, footnoted "(08/2026: €61,6374/MWh)".
- TTFDAW-RLP: the same mean over the delivery quarter, printed on each
  month of the quarter once it is over. The quarterly Flex cards before
  April 2023 index on it, and a contract signed on one is billed on it. The
  months of a quarter not out yet take TTFDAW-RLP-M's, provisional
  (`add_stand_in`): over 14 quarters the mean of the months came within 2,6
  EUR/MWh of the quarter's value, the quarter before up to 19,3 off.
- `fetch_index` reads
  https://cdn.eneco.be/downloads/nl/b2c/acq/indexatieparameters-aardgas.pdf
  and the months it has dropped from
  https://cdn.eneco.be/downloads/nl/b2c/acq/indexatieparameters-aardgas-oud.pdf,
  the current one winning a month both print. The older one failing leaves
  its months out (they are before any month priced today), never the
  current one's, and the live check fails its row "eneco: index TTFDAW-RLP
  since 2023-01" then. In November 2026 the current one has columns
  TTFDAW-RLP and TTFDAW-RLP-M from January 2024, the older one TTF-DAHW,
  TTFDAW-RLP, TTFDAW-RLP-M, ZTP-S41, ZTP-S31, TTF103 and TTF303 from
  January 2023 to September 2026 (the September 2026 fixture of the
  current one still had those columns from January 2023). Every column is
  returned, the quarterly ones month by month as printed.
- The PDF leaves cells empty (TTFDAW-RLP-M before March 2023, quarterly
  columns until the quarter closes), and its text layer cannot say which
  column a figure is in. `index_table_text` places each figure under the
  heading it sits beneath (pdfplumber word positions) and writes a dash in
  the empty cells; `parse_index_text` reads that text.
- The PDF prints two decimals where the footnote prints four. Over the 22
  Flex and Flex One cards checked, April 2023 to September 2026, the
  footnoted value gives the printed Maandprijs to the hundredth on all but
  December 2024 (5,8452, printed 5,84), and the PDF's value on all but
  January 2026 (4,0153, printed 4,01). The gap is under 0,0001 EUR/kWh
  either way.

## Archive

- `fetch_for_month` builds the `01YYMM` URL, from January 2027 the region's
  own (`11YYMM`, `21YYMM`). Flex issues are on the CDN back
  to at least January 2020, Vast from January 2020 with a gap from January
  2022 to April 2023, Flex One only from September 2026 and Fix One from
  October 2026 (earlier months 404, which is a month with no card).
- No `02YYMM` reissue was found for gas or electricity Flex or Vast from 2019
  to 2026, so only the first issue is asked for.
- Cards before 2025 list Gaselwest, Iveka, Iverlek, Intergem and Sibelgas, so
  for Flanders they give the energy leg and no DSO row (`signing_dsos`): a
  contract signed on one is priced on it, and its month on another card.
  Their Walloon rows read from February 2024; the April, May and December
  2023 and January 2024 cards checked print five different ORES rows and
  give the energy leg alone the same way.
- The quarterly Flex cards before April 2023 give their energy leg alone in
  both regions, with no DSO row and no levy: their tables (sub-areas merged
  since, the 2022 excise bands) are of a layout no later card uses.
  Eneco bills a contract signed on one on that card's formula, so only the
  energy leg is needed.
- A month ahead of today (Home Assistant's clock) is not asked for; a card
  naming another month is refused.

## Known quirks and card errors

- pdfplumber sets the tax block on the DSO rows' lines and reads the wrapped
  Midden-Vlaanderen label as "F (I L N U T V E I R U G S E M M I ) DDEN
  VLAANDEREN", so the card is read with pypdf.
- pypdf wraps that label before "(INTERGEM)" and leaves the cells on the
  second line; the module joins the two lines before reading the table.
- The excise labels are set with no-break spaces.
- The September 2026 Flex One card's footer names
  "BC_032_012608_NL_ENECO_GAS_FLEX_ONE" although its version line and file
  are 012609. The month comes from the title sentence, not the footer.
- DSO proportional terms are rounded to two decimals (Fluvius publishes five:
  Antwerpen 2,25641 printed 2,26), the excise to four (1,09286 printed
  1,0929), transport to three (0,16536 printed 0,165).
- Indexation PDF: TTF-DAHW prints its own value for October 2025 (30,04),
  but for November and December 2025, and TTFDAW-RLP for all of Q4 2025,
  the cells repeat the column's newest closed quarter as of the edition
  read: Q2 2026 (45,95) in the September 2026 fixture, Q3 2026 (65,26) in
  both PDFs of November 2026 and in the values the card archive read from 7
  October. The edition of 27 February 2026 on the Wayback Machine printed
  29,41 for Q4 2025, and 30,04 for TTF-DAHW in each month of it. A Flex
  contract signed on a quarterly card is billed on TTFDAW-RLP, and Eneco's
  yearly bill of December 2025 for one on October 2022's card prices that
  quarter at 4,05168 c€/kWh excluding VAT, printing the index as 29,82. So
  Q4 2025 TTFDAW-RLP is taken as 29,82 whatever an edition prints
  (`_BILLED_INDEX` in the extractor).
- The Walloon cards of January 2025 add the trucked-gas supplement CWaPE
  sets for RESA ("supplément pour gaz porté", 0,0058066 EUR/kWh excluding
  VAT, 0,6155 c€/kWh with it) to RESA's T1 and T2: 4,86 / 2,93, as every
  RESA row of that month in the archive does, where February's print 4,25 /
  2,31. CWaPE's decision 1009 applies it only on an isolated network fed by
  trucked gas. Billed as printed.
- The Walloon cards of January 2027 print ORES as 33,25 / 4,52 / 148,20 / 2,31
  where CWaPE's grid plus 6% gives 33,97 / 4,66 / 152,71 / 2,38. RESA's row is
  right. Billed as printed.

## Tests

- Flex energy leg, formula and footnote check, both regions:
  `test_flex_is_priced_at_the_last_known_index`.
- Flex One base: `test_flex_one_has_its_own_base`. Vast:
  `test_vast_is_fixed`. Fix One: `test_fix_one_is_fixed`.
- Product title check: `test_card_of_another_product_is_refused`.
- January 2027's cards: `test_january_2027_s_flemish_flex_is_on_the_average_index`,
  `test_january_2027_s_walloon_flex_one`, refused for the other region:
  `test_a_card_of_the_other_region_is_refused`, the listing's link for each:
  `test_the_january_2027_listing_links_a_card_per_region`, and the month's:
  `test_fetch_for_month_asks_for_the_region_s_card_from_january_2027`.
- Flemish DSO rows incl. the wrapped label, transport note:
  `test_flanders_rows_include_the_wrapped_label`.
- Walloon DSO rows and levies: `test_wallonia_table_collapses_the_ores_sub_areas`,
  `test_wallonia_levies`; stale levies as printed:
  `test_pre_august_levies_are_read_as_printed`.
- A formula under another unit's heading or out of the price table:
  `test_a_formula_away_from_its_heading_is_refused`; one more row in the
  table still reads: `test_a_price_table_with_one_more_row_still_reads`.
- A factor, base, whole formula or index restated:
  `test_a_formula_or_index_restated_misses_its_maandprijs`; the tolerance:
  `test_the_maandprijs_is_held_within_half_a_percent`.
- Fail loud: transport note, formula, Brussels, unknown contract. A
  Walloon card without its connection fee reads:
  `test_card_without_the_walloon_connection_fee_is_read`.
- Pre-2025 layout: `test_pre_2025_card_reads_for_wallonia_only`.
- Quarterly Flex cards before April 2023:
  `test_a_flex_card_before_april_2023_reads_its_quarterly_leg`, refused off
  their index or price: `test_a_quarterly_card_off_its_index_is_refused`,
  at 21% VAT: `test_a_flex_card_at_21_percent_vat_is_refused`.
- Discovery: `test_listing_links_each_product_once`,
  `test_fix_never_takes_the_fix_one_card`,
  `test_fetch_reads_the_card_the_listing_links`.
- Catalog: `test_the_listing_names_the_gas_products_sold`,
  `test_discover_reads_the_listing`.
- Withdrawn: `test_aardgas_vast_is_withdrawn`,
  `test_a_withdrawn_product_is_not_fetched_but_its_past_months_are`.
- Archive: the `test_fetch_for_month_*` tests (URL, a card before April
  2023, Brussels midnight, wrong month, transient failure, 404 before a
  product existed, future month and Brussels region).
- Index: `test_index_pdf_places_each_figure_under_its_heading`,
  `test_published_index_reproduces_the_cards`,
  `test_index_text_without_the_monthly_column_fails_loud`,
  `test_fetch_index_reads_the_indexation_pdf`, the older PDF's months:
  `test_fetch_index_reads_the_months_the_current_pdf_dropped`,
  `test_the_older_pdf_failing_leaves_the_current_one_s_months`.
- A contract signed on October 2022's card, against Eneco's bills of 2024
  and 2025: `test_a_contract_on_the_october_2022_card_is_billed_its_quarter`,
  `test_the_october_2022_card_s_fee_is_billed`; still priced on it in 2025
  and 2026, through the coordinator:
  `test_a_contract_on_the_october_2022_card_is_priced_on_it_years_on` in
  `tests/test_ha_setup.py`.
