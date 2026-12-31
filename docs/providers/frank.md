# Frank Energie

Module: `custom_components/be_gas_prices/providers/frank.py`. Tests:
`tests/test_frank.py`, fixtures in `tests/fixtures/frank/`.

## Where the cards are

- The cards are file assets of the Sanity CMS behind the site, found as the
  electricity cards are:
  `https://8navd656.api.sanity.io/v2023-01-01/data/query/production-be` with
  `*[_type=="sanity.fileAsset" && originalFilename match "*Gas*"]`, projected
  to `{originalFilename,url,_createdAt}`.
- The terms page https://www.frankenergie.be/nl/voorwaarden links the current
  cards: "Actuele Tariefkaart Gas Variabel (ZTP)", "(ZTP) HV", "JN", "Plus"
  and "Slim" on 4 November 2026, VT's until October. Its JN link pointed to
  the "Gas ZTP JN Pro November 2026" file, which carries a card titled "JN
  Pro, oktober 2026". `fetch` does not read the page, and picks the tier's
  own uploads from Sanity: a "JN Pro" file is no JN card.
- `discover` reads those links for the live check's catalog rows: each
  link's tier word is the title word of a contract, so the page of 29
  September 2026 reads as Korting listed and no Plus, and November's as the
  five tiers sold. A tier word no contract has is `frank_variable_<word>`,
  any other gas card `frank_gas_<words>`.
- File names: `Frank Energie Tariefkaart Gas[ ZTP][ <tier>] <Maand> <jaar>.pdf`.
  The tiers' September 2026 files drop the ZTP ("Gas HV September 2026"),
  the other months carry it ("Gas ZTP HV Augustus 2026", sometimes with a
  double space, "Gas ZTP HV Oktober 2026 (1)"). The standard tier has no
  tier word ("Gas ZTP September 2026"). Runs of spaces are collapsed before
  matching; a name without a month ("Gas ZTP Wintervast 2025", a different,
  fixed product) is ignored. The first "Gas" is found, then the first month
  after it, and the tier words are what lies between, in time linear in the
  name.
- A card's link has to be a file of the dataset the query reads,
  `https://cdn.sanity.io/files/8navd656/production-be/...`, as all 221 gas
  uploads Sanity listed on 6 November 2026 were; a link anywhere else is
  passed over unread.
- `fetch` reads the 40 newest gas uploads, keeps the tier's, takes the newest
  month the names give that is not after the running one (the newest at all
  when there is none) and then the newest upload of it. Frank uploads a
  month's cards in the last days of the month before, which stays priced on
  its own card. Upload time alone would be wrong: the HV and Slim cards of
  March 2026 were uploaded on 1 April, after April's.
- Probe: the `_createdAt` of the newest gas upload and the running month,
  one short query. Any new card changes it, and so does a month beginning
  whose card was uploaded before it.

## Products and regions

| Contract id | Label | Title word | File words | Kind | Regions |
|---|---|---|---|---|---|
| `frank_variable` | Frank Energie Gas Variabel | none | none | indexed, monthly | flanders |
| `frank_variable_hv` | Frank Energie Gas Variabel HV | HV | HV | indexed, monthly | flanders |
| `frank_variable_jn` | Frank Energie Gas Variabel JN | JN, June | JN, June | indexed, monthly | flanders |
| `frank_variable_slim` | Frank Energie Gas Variabel Slim | Slim, SL | SL, Slim | indexed, monthly | flanders |
| `frank_variable_plus` | Frank Energie Gas Variabel Plus | Plus | Plus | indexed, monthly | flanders |
| `frank_variable_korting` | Frank Energie Gas Variabel Korting | Korting, VT | VT | indexed, monthly | flanders |

- All open-ended ("contracten van onbepaalde duur"); the DSO table is Fluvius
  only. Slim "kan alleen afgesloten worden in combinatie met een 'SL'
  elektriciteitscontract", so the ranking leaves it out
  (`Contract.unranked`); JN is "voor klanten met een digitale meter".
- "June" is JN's name up to May 2025: same wording, the same formula
  (0,1010 x ... + 0,24) and the same 35 EUR cashback as the JN cards after it.
  JN's base went from 0,24 to 0,44 in April 2026. HV printed 8,50 EUR a
  month and + 0,2 from January 2025 to September 2026; its October 2026 card
  prints the standard tier's 2,92 and + 0,46. The standard, Slim and Korting
  formulas have not moved since January 2025.
- HV, JN and Korting printed a cashback in September 2026 ("Korting 115 EUR
  (incl. btw)", 35 and 110); from October 2026 only JN does (35). A snapshot
  has no field for it, so it is not read.
- Plus, from November 2026, prints the standard tier's formula and 2,92 a
  month. Its card, HV's, JN's and, since September 2026, Korting's
  charge a new customer six months of subscription for a contract ended in
  its first six
  (`minimum_fee`, [the pricing
  model](../pricing-model.md#the-fee-of-a-contract-left-early)), up to
  December 2026: no January 2027 card has the clause.
- The November 2026 JN card prints its subscription as "0,00*": "Gedurende
  de eerste 12 maanden van het contract ontvang je een maandelijkse korting
  op de abonnementskosten, waardoor deze worden verlaagd naar € 0,00 per
  maand", after which "gelden de abonnementskosten
  volgens de tariefkaart Gas ZTP - JN - Oktober 2026". `_with_waived_fee`
  bills the fee that card prints, 2,17 a month, read once per process, and
  sets `fee_waived_months` to 12, so a contract signed on the card pays none
  of it over its first twelve months (`bill.fee_waiver`). A waiver naming
  another tier's card, the card's own month or a later one, or no month,
  fails the fetch. So does a footnote lowering the subscription to another
  amount than 0,00, or one under a printed subscription other than 0: only
  a subscription lowered to nothing is waived, and read as a waiver a
  subscription lowered to 1,00 would be billed as none for those months. So does a subscription of 0, or one bearing a footnote
  mark, on a card no waiver was read from: with the footnote worded another
  way, "0,00*" would be billed as no subscription to every JN household,
  those past their first year included. No other card in the archive
  prints a 0 or a mark there. Frank uploaded the month's JN card twice on 30 October;
  the earlier upload printed 2,17 and no waiver, and the later one is read.
- Korting is withdrawn from 1 November 2026 (`withdrawn`): Frank uploaded no
  November card for it while the other tiers had theirs on 30 October, and
  its conditions page lists the gas cards of the standard, HV, JN, Plus and
  Slim tiers alone on 4 November. Households on it keep their last card and
  get the `contract_withdrawn` Repairs card, the setup marks it †, `fetch`
  refuses it and the live check no longer asks it; its past months are
  still read.

## How each figure is read (pdfplumber layout text)

- Title, the first line, its parts set apart by dashes: "Tariefkaart gas
  variabel contract" ("Tariefkaart gas variabel" from 1 October 2026,
  "Frank Energie Variabel" on the card re-uploaded on 2 October) and the
  month (standard), or "Frank Energie Variabel", the tier and the month. The tier reads "HV ZTP", "JN", "Slim", "Plus
  ZTP" or "Korting ZTP" ("VT ZTP" from October 2026), and "SL" or "Slim
  ZTP" on older Slim cards. The tier word must be the
  contract's and nothing but "ZTP" may follow it, which keeps out the January
  2025 product whose title names both Korting and Slim. The card month comes from the title, not from the sentence
  below it: the Slim cards of January and February 2026 say "getekend in
  december 2026".
- Formula: "Formule Gasprijs: (0,1000 x M ZTP RLP0N EOD EEX + 0,46) x 1,06 in
  EURct/kWh". The index is in EUR/MWh, so factor = 0,1000 / 100 x 1,06 and
  base = 0,46 / 100 x 1,06, with the multiplier the formula prints (not
  grossed again). From January 2027 the cards name the index "M ZTP rek gem
  EOD EEX" (see below); any other name is refused.
- Price: "Verwacht volgens methode VNR voor september 2026 (EURct/kWh)
  7,0818" ("VREG", the regulator's old name, on the older cards). It is the
  formula at a VNR estimate the card does not print; EBEM prints the same
  estimate ("Geschatte ZTP (simulator)", 62,20917 for September 2026) and
  every Frank tier's price comes out of it to the fourth decimal, on every
  card from January 2025 but June 2025 (Frank's prices there imply 37,58,
  EBEM prints 37,74522).
- Fee: "Abonnementskost (EUR/maand) 2,92", times 12; a fee the card waives
  is billed at the one the card it names prints (see above).
- VAT: "De tarieven (incl. 6% btw, tenzij anders vermeld)" into
  `card_vat_rate`.
- DSO table, "N ettarieven" (the heading's first letter is set apart) to
  "Informatie over uw tariefformule" ("je" from January 2027): Databeheer
  (EUR/year), Transport
  (EURct/kWh), Kleinverbruik Variabel, Vast, Gemiddeld verbruik Variabel,
  Vast. The text has one figure per line under the area name ("Antwerpen" /
  "18,92" / "0,1654" / ...; Limburg and West share their line with the first
  figure); every line opening on a figure is joined to the one above before
  `read_dsos`. The labels are
  `FLUVIUS_LABELS` without "Fluvius ". No T3.
- Excise: "Bijzondere accijns op Energie (EURct/kWh) kleiner dan 12.000 kWh"
  with its figure on the next line, and "groter dan 12.000 kWh 1,18296".
- Energy contribution: "Bijdrage op Energie (EURct/kWh) 0,1057" up to July
  2026. The row is gone from August 2026, the month the law set the levy to
  zero, so it is required on a card dated before then and 0.0 from then on.

## Index

- M ZTP RLP0N EOD EEX: "de RLP-gewogen ZTP dagprijzen ... (publicatie door
  EEX)", the delivery month's value, known after the month: `settled` False.
- `fetch_index` reads the "Index waarden" table of
  https://www.frankenergie.be/nl/voorwaarden (server-rendered HTML): columns
  Periode, Belpex RLP_BE, M Belpex SPP_BE, M TTF RLP0N EOD EEX, M ZTP RLP0N
  EOD EEX, one row per month from August 2023 ("Augustus 2026 | ... |
  61.9"). The column is found by its heading; dot decimals, the odd comma
  elsewhere in the table; M TTF RLP0N EOD EEX has been empty since June
  2024.
- The cards of January 2027 name "M ZTP rek gem EOD EEX", "rek gem" being
  the arithmetic mean. What will be billed under that name is not proven:
  the cards still split the volume of a billing period over its days by
  Synergrid's RLP0N and charge each day's part at that day's ZTP price,
  which makes a month cost the RLP-weighted price, but their expected price
  stands on an estimate of 60,1009, no longer on the 60,0979 of the
  RLP-weighted ZTP that EBEM prints. The two means were 0,55% apart on
  average over 22 months, 3,2% at most (Mega's "ZTP mensuel" against
  Frank's column). On 31 December 2026 the page's table still had the
  RLP0N column and none under the new name. So the new name is an index of
  its own (`_RENAMED`), read off its column once there is one and until
  then priced on the RLP0N values, OCTA+'s after them, as a stand-in: a
  month priced so stays provisional (`add_renamed`).
- While the page has no value for the month just closed (October was still
  its newest on 22 December 2026), OCTA+'s ZTP RLP M stands in for the
  months after the newest, provisional (`add_stand_in`). Over the 25 months
  both gave to October 2026 the two are within 0,02 EUR/MWh but for April
  and May 2025 (35,0 and 35,2 at Frank, 35,27 and 33,75 at OCTA+). OCTA+ out
  of reach leaves Frank's own values.
- August 2026: Frank 61,9, EBEM's ZTP-RLP0 61,82, Engie's ZTPDAM
  61,537.

## Archive

- `fetch_for_month` asks Sanity for the gas files whose name has the month
  and the year, keeps the tier's, and reads the newest upload first. A file
  named for the tier that holds another tier's card is skipped for the next
  upload of the month: "Gas ZTP Januari 2026 v2.pdf" is the Korting card,
  uploaded after the standard tier's own January card. Any other failure is
  the card's own. No clock is involved; a card naming another month is
  refused.
- Every tier reads from January 2025 to September 2026 except March 2026.
  JN has no upload for January, March and April 2025, Slim none for February
  and May 2025. Uploads go back to July 2023, but the 2024 names carry no
  year ("Gas ZTP December.pdf") and the December 2024 card still lists
  Gaselwest, Intergem, Iveka, Iverlek and Sibelgas.
- Where two uploads of one tier's month differ, the later one is the one the
  months around it agree with: the first "June Februari 2025" prints the
  standard formula and a 2,08 fee, the first "JN April 2026" base 0,24 where
  May onward prints 0,44, and the first "SL Oktober 2025" HV's expected
  price (3,6771) beside the standard formula.

## Known quirks and card errors

- Every March 2026 card lost the last character of every text line ("maart
  202", "Abonnementskost (EUR/maand 2,9" for 2,92, "in EURct/kW"). The glyphs
  are not in the PDF. The title's short year refuses the card, and the
  formula's cut unit would too.
- The January and February 2026 Slim cards date their formula "getekend in
  december 2026"; the title and the VNR line give the right month.
- "Frank Energie Tariefkaart Elektriciteit Gas ZTP SL Januari 2026.pdf" is
  the gas Slim card of January 2026, despite its name.
- West T2 proportional prints 1,06 where energie.be prints 1,05 (Fluvius
  1,05500), a rounding difference.

## Tests

- `test_each_tier_reads_its_formula`: formula, expected price, fee and the
  check at EBEM's 62,20917, per tier.
- `test_a_tier_refuses_every_other_tiers_card`: all 25 pairs.
- `test_dso_table_rebuilt_from_one_figure_per_line`: Antwerpen in full,
  Kempen, West.
- `test_levies_as_printed`, `test_july_card_still_prints_the_contribution`,
  `test_a_card_before_august_without_the_contribution_is_refused`.
- `test_slim_title_as_sl_and_the_title_wins_over_the_sentence`,
  `test_the_clipped_march_2026_cards_are_refused`, `test_only_flanders`.
- `test_index_page`,
  `test_the_renamed_index_is_priced_on_the_one_before_until_frank_publishes_it`,
  `test_a_page_with_the_renamed_index_alone_is_read`.
- Withdrawn: `test_the_korting_tier_is_withdrawn_in_november_2026`,
  `test_a_withdrawn_tier_is_not_fetched_but_its_past_months_are`.
- JN's waiver: `test_the_november_jn_card_bills_the_subscription_it_waives`
  (the October card's fee, read once, and the waiver stored),
  `test_a_waiver_naming_no_earlier_card_of_its_tier_is_refused`,
  `test_a_subscription_lowered_to_another_amount_than_nothing_is_refused`,
  `test_a_subscription_under_a_footnote_not_read_is_refused`.
- `test_the_plus_card_reads_as_the_standard_tier_from_november_2026`.
- January 2027: `test_the_january_2027_card_reads_under_its_new_index_name`,
  `test_an_index_under_a_name_not_seen_is_refused`,
  `test_the_january_2027_jn_card_still_names_october_s_subscription`.
- The catalog: `test_the_terms_page_links_the_gas_tiers_sold` (the pages of
  September and November 2026), `test_a_gas_card_no_contract_reads_is_named`,
  `test_discover_reads_the_terms_page`.
- `fetch` (newest month of the tier), `fetch_for_month` (the misnamed
  January upload skipped, the query's month and year, month refusal, the
  clipped card, transient raise), `probe` and `fetch_index`, with the fetch
  helpers mocked.
