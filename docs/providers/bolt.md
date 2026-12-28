# Bolt

Module: `custom_components/be_gas_prices/providers/bolt.py`, the price, fee
and formula in `providers/_bolt_energy.py`. Tests: `tests/test_bolt.py`,
fixtures in `tests/fixtures/bolt/`.

The cards say gas is supplied only with Bolt's electricity contract
("uniquement si vous souscrivez aussi à l'électricité chez Bolt").

## Where the cards are

- Since 18 December 2026 the listing https://www.boltenergie.be/fr/listes-des-prix
  links each current card on Bolt's CDN, once per region:
  `https://cdn.prod.backend.boltenergie.be/pdf/bolt/pricelists/<YYYY>/<slug>_res_ng_fr_<vlg|bru|wal>_<YYYYMMDD>.pdf`,
  with the slugs below. It links Bolt's own products under Flanders only and
  Plenty's under all three; the CDN serves the same bytes under each
  region's name, and on 18 December each was byte for byte the card
  files.boltenergie.be served (December 2026 for the fixed cards, version 14
  for the variable ones). `fetch` and the probe take the newest date linked
  for the region by today in Belgium, else for another region: a card linked
  ahead of its date is not in force yet, and a product linked only so has
  no card listed (the card missing repair, as a card not published yet,
  rather than a layout changed). The CDN holds the current cards
  only: 20261101 and 20261115 answered 403, which reads as a passing
  failure, so no earlier date is ever asked for there.
- files.boltenergie.be, which the listing linked before, still serves every
  card up to December 2026 (`_FILES_LAST_MONTH`) and is read for those
  months and days; in December 2026, which the listing left on the 18th,
  after the CDN's card while it is in force. A later month is the card
  archive's, or that of the newest card linked dated by its last day (by the
  day asked, for a signing day) while it is in force: a fixed card dated in
  the month that names it, a variable card whose title names the month or,
  once the month is over in Belgium, an earlier one. While it runs its own
  card may still come, dated the 1st: January and October 2026's fixed cards
  were uploaded on the 2nd, and a signing day settled on the card before
  would have stayed on it. The day is asked again the next, and the month's
  current card prices it meanwhile. A card dated after the day asked
  replaced one the CDN no longer serves, and the day has no card of its own.
  A month that is over comes from the card archive, which
  files the current variable card under the month its title names and under
  the month it was seen in when that is later, unless a card titled for that
  month is held there: June 2026's card, in force untitled through July and
  August, would give those months their rows. A month in which a card that
  does not read was current too has no such row, whichever came first, so
  it is not billed on the card before it.
- Fixed cards: `https://files.boltenergie.be/pricelists/fix/<fix|plenty_fix>_res_ng_fr_<YYYYMM>.pdf`,
  the electricity pattern with `_ng_` for `_el_`.
- Variable cards: `https://files.boltenergie.be/pricelists/var/<bolt|online|plenty|plenty_online>_res_ng_fr_<n>.pdf`,
  `n` a version number. One card covers Flanders, Wallonia and Brussels.
- Up to 17 December 2026 the listing linked each current card there
  (`pricelists/fix/fix_res_ng_fr_202609.pdf`,
  `pricelists/var/online_res_ng_fr_14.pdf`), and the latest month or
  version linked for the product is taken from such a listing, as a replay
  of a card archive row of then reads it. A fixed card reissued within its month is
  filed under the month with a number after it (`fix_res_ng_fr_202603_2.pdf`
  from 14 March 2026): of the newest month linked, the highest such number
  is the current card, for `fetch` and for the probe. A version takes no
  such number. The listing also links the Dutch and professional cards,
  which the pattern `pricelists/<fix|var>/<slug>_res_ng_fr_<digits>.pdf`,
  with `_<digits>` before `.pdf` for a reissue, leaves out.
- Probe: the listing gives the card URL, then a HEAD on the card gives its
  Last-Modified. The card says "Le prix proposé peut évoluer dans le courant
  du mois", and the September 2026 card was last modified on 14 September
  ("Mon, 14 Sep 2026 12:07:39 GMT"), so the card's own header is the signal,
  not the listing's ETag.
- Reader: pdfplumber layout (`fetch_pdf_text_layout`, 60 s timeout for a
  1,7 MB card). About 40 to 45 s per card on a Raspberry Pi, most of it
  loading the vector art of each page; page 3, which nothing is read from,
  takes about half. pypdf is fast but scatters the table column by column
  and splits figures ("1 8 , 92").

## Products and regions

| Contract id | Label | Slug | Card title | Kind | September 2026 |
|---|---|---|---|---|---|
| `bolt_fix` | Bolt Fixe | fix | Bolt Fixe | fixed | 8,02 c€/kWh, 8,99 €/month |
| `bolt_plenty_fix` | Bolt Plenty Fixe | plenty_fix | Plenty Fixe | fixed | 8,02 c€/kWh, 3,99 €/month |

| Contract id | Label | Slug | Card title | Kind | October 2026 |
|---|---|---|---|---|---|
| `bolt_variable` | Bolt Variable | bolt | Bolt Variable | indexed (TTF) | 8,34 c€/kWh, 8,99 €/month |
| `bolt_variable_online` | Bolt Variable Online | online | Bolt Variable Online | indexed (TTF) | 8,34 c€/kWh, 5,99 €/month |
| `bolt_plenty_variable` | Bolt Plenty Variable | plenty | Plenty Variable | indexed (TTF) | 8,34 c€/kWh, 3,99 €/month |
| `bolt_plenty_variable_online` | Bolt Plenty Variable Online | plenty_online | Plenty Variable Online | indexed (TTF) | 8,34 c€/kWh, 0,99 €/month |

- Regions: flanders, wallonia and brussels for all six, the cards of 2026
  printing every region's rows ([January 2027's](#the-cards-of-one-region-from-january-2027)
  prints one region's). The listing shows Bolt Fixe, Bolt Variable, Bolt
  Variable Online and Plenty Variable Online in Flanders alone (17 and 22
  December 2026), so the ranking leaves those four out in Wallonia and
  Brussels (`Contract.unranked`); a household on one is priced there, on
  the last card read once its card is Flanders's alone.
- The two fixed cards print the same price and tables. Plenty Fixe charges
  the lower platform fee and "vous devez détenir au moins une part de la
  coopérative de 250 euros auprès de Plenty Coop SC".
- Fixed for a year from the start of the contract; the price applies to
  contracts concluded in the card's month.
- The four variable cards print the same formula, price and tables and
  differ by their fee. The Dutch editions of the October 2026 cards print the
  same price, fee and formula as the French ones.
- A variable contract has no end date ("De leveringsovereenkomst is van
  onbepaalde duur") and keeps the formula of the card it was signed on: the
  general terms of 14/02/2025 put the price in the contract's particular
  conditions (art. 8.1) and let Bolt change it only with two months'
  individual notice (art. 13.1 and 13.2).

## How each figure is read

- The text first goes through `_join_value_lines`: pdfplumber sets each table
  value on its own line after its label ("Fluvius Imewo\n 2,628\n 18,61 ..."),
  with blank lines between rows. Every line holding only figures and dashes
  is appended to the line above, and U+2028 is taken as a line break. On the
  current cards the only other line this joins is the phone number under the
  e-mail address.
- Title: "Carte Tarifaire / Bolt Fixe / Septembre 2026 /Résidentiel /Gaz". The
  product must be the contract's card title, or the parse fails. The month
  gives `publication_label`, and on a fixed card `valid_until`. A variable
  card is in force until the next version, so its `valid_until` is None. The
  August 2026 card spells it "Aôut", which folds to "aout".
- Energy: "Prix mensuel 8,02" (c€/kWh TTC) and "€ 8,99 / mois", times 12 for
  `yearly_fixed_fee`. A new customer pays the whole first year of a fixed
  card's fee (`minimum_fee`, [the pricing
  model](../pricing-model.md#the-fee-of-a-contract-left-early)). The column
  beside the sentence can break it up in the text, so only "année entière
  doivent être payés" is looked for.
- Units of the fixed price: read from the legend of the chart the price
  sits in, "Gaz provenant du marché de gros (c€/kWh)", looked for within 300
  characters either side of the figure. Every fixed card from April to
  November 2026 prints it once, starting 36 characters behind the price, or
  81 ahead of it on Bolt Plenty Fixe since August 2026. A card stating
  another unit there, or none, is refused: a fixed price has no formula to
  be worked out again from, and restated in €/kWh it would read a hundredth
  of itself. The older template prints its unit around the figure
  ("c€4,62/kWh"), which its pattern holds.
- VAT: "TTC" everywhere, no rate stated, so `card_vat_rate` is None. The only
  formula the fixed card prints is "Simple Fixe".
- Variable formula, under "Type de compteur TTF Q3 2026 Formule tarifaire
  (€/MWh, HTVA)": "Simple 65,38 €/MWh TTF *1,049 + 10,10", the TTF value the
  printed price is set at, then the formula. Factor and base are divided by
  1000 for EUR/kWh and grossed by the residential 6%, which reproduces the
  printed price: (65,38 x 1,049 + 10,10) / 10 x 1,06 = 8,34. The index is
  filed as "TTF". `price` is the printed "Prix mensuel".
- Units: the formula's is read from its column heading, "Formule tarifaire
  (€/MWh, HTVA)", looked for within 300 characters ahead of the factor (it
  starts 123 ahead, 124 in June 2026). Every variable card from June to
  November 2026 prints exactly that, and a card stating another unit, or
  none, is refused. Read as EUR/MWh, a formula restated in c€/kWh, as
  OCTA+'s were in November 2026, would bill a base a tenth of what it is.
  The "€/MWh" after the TTF value, the unit of the index, is part of the
  formula's pattern, so a card restating that value matches no formula.
- Recompute: a formula restated under the heading left as it was still
  matches, so at the TTF value printed before it the formula has to give
  back the "Prix mensuel" within 0,5%, or the card is refused. Every card
  from June to November 2026 does within 0,08%, apart from the second June
  cards of Bolt Variable and Bolt Variable Online: each prints 5,16, version
  11's price, where its own formula gives 5,60 (8,6% more), and reads as
  printed, the cards titled June 2026 alone being held to 10%. The bound
  stays close to the rounding because the share a slip moves the price by
  shrinks as the printed TTF rises: a base alone a tenth of itself misses
  by 11,5% at November 2026's 65,38 and by under 10% from 77 on, no base
  by 12,8% and under 10% from 87 on. A factor ten times off or a whole
  formula on another scale misses by 69% or more, and a base with its sign
  turned by 25% or more.
- DSO table, "Distribution et transport TTC", read between that heading and
  "Taxes et redevances": columns Petite consommation <= 5.000 kWh (Variable
  c€/kWh, Fixe €/an), Consommation moyenne > 5.000 et <= 150.000 kWh (the
  same), Transport (c€/kWh), Relevé de compteur (€/an). Proportional before
  fixed within each tier. No T3.
  - Flanders: "Fluvius Antwerpen 2,257 15,68 0,905 83,22 0,1654 18,92". West
    is labelled "Fluvius-West"; the shared labels match it.
  - Rows "Fluvius (Gaselwest)", "(Iveka)", "(Iverlek)" and "(Sibelgas)"
    print "- - - - 0,1654 -": leftovers from before the 2025 merger, ignored.
  - Wallonia: five ORES rows (collapsed, must agree) and "TECTEO RESA".
    Metering "-".
  - Brussels: "SIBELGA 1,990 15,90 1,447 43,07 0,165 24,95". Transport is
    0,165 here and 0,1654 on the other rows.
- Levies, "Taxes et redevances TTC", three columns Flandres, Wallonie,
  Bruxelles, some rows with a footnote digit after the label:
  - "Contribution sur l'énergie (c€/kWh) 2 - - -": a dash is no
    contribution. The row itself is required.
  - "Accise fédérale (c€/kWh) 1,09286 1,09286 1,09286": one rate, kept as a
    single open band.
  - "Redevance de raccordement (c€/kWh) 3 - 0,00750 -": mandatory for
    Wallonia.
  - Each value must be a figure with decimals or a dash. A row that lost a
    value does not match, so the footnote digit cannot slide into the
    Flanders column.
  - A card without the Fluvius rows (version 12 of the variable cards) has
    two columns, Wallonie and Bruxelles: "Accise fédérale (c€/kWh) 0,8724
    0,8724", "Redevance de raccordement (c€/kWh) 3 0,00750 -".
- Brussels levy, "Obligations de service publique (Bruxelles) €/an": "6 of 10
  m3/h 4 3,56", "6 of 10 m3/h 5 12,54", then 16, 25, 40, 65, 100 and 160
  m3/h. Eight amounts, passed to `osp_table` in row order.

### The cards of one region, from January 2027

Bolt Variable Online's January card, `online_res_ng_fr_vlg_20270101.pdf`,
was on the CDN on 28 December 2026 (uploaded on the 21st), before the
listing linked it. It is the only one read so far: the five other products,
and `wal` and `bru`, answered 403.

- Heading: "Carte tarifaire de consommation / Bolt Variable Online / Flandres
  Gaz Résidentiel / Caractéristiques / Mois de souscription : Janvier 2027".
  The card names its region (`_card_region`) and is refused for another one.
  The listing's card for another region (`_cdn_card`) still stands in where a
  region has no link of its own, so with the Flemish card alone linked
  Wallonia and Brussels have no card, which raises the card missing repair
  rather than a layout changed (`CardNotListedError`). "Wallonie" and
  "Bruxelles" are the earlier cards' words, not seen on such a heading yet.
- Energy (`region_card_rates`): "€ 5,99/ mois 10,04 c€/kWh", the fee then the
  price with its unit.
- Formula: "7,861 c€/kWh 1,054 × TTF + 1,190" under "TTF Formule tarifaire
  (HTVA)". The TTF value and the base are in c€/kWh, a tenth of their figures
  in €/MWh, where the earlier cards print both in €/MWh. The heading states
  the VAT basis and no unit, so the formula is held to the printed price like
  the earlier ones: (7,861 x 1,054 + 1,190) x 1,06 = 10,04.
- Network: the same columns, read by the same code, for the card's region
  alone. The eight Fluvius rows are Fluvius's 2027 tariffs plus 6%.
- Levies: one value a row. The card prints the excise, "Accise fédérale
  (c€/kWh) 1,09286", and leaves the energy contribution out, which is read as
  none. A Walloon card has to print the connection fee and a Brussels one the
  levy table, as before.
- "Durée : 1 an", renewed a year at a time, where the earlier variable cards
  had no end. No minimum on the fee of a contract left early. From
  1 January 2028 the card passes on the cost of emission allowances (ETS2).
- The fixed products are read the same way without a formula, which no real
  card has confirmed yet, nor that a clause on leaving early keeps the words
  `minimum_fee` looks for.

## The index

- The variable cards bill each day at that day's TTF day-ahead value ("Dans
  la facturation, la consommation journalière est multipliée par la valeur
  de la TTF pour cette journée"). A consumption the network operator reports
  without daily values is spread over the days by the Synergrid RLP, which
  makes the month's bill the RLP-weighted mean of the month.
- The listing carries that mean as `"priceHistory":{"electricity":[...],
  "gas":[{"date":"2026-08-31T22:00:00+00:00","price":0.0753495763449174},
  ...]}`: one row per month, dated the first of the month at midnight in
  Belgium, priced in EUR/kWh, under no name. `fetch_index` reads it with the
  JSON decoder from that key, converts to EUR/MWh and keeps the months before
  the current one in Belgium. The dates are read in Europe/Brussels whatever
  Home Assistant's zone: in UTC or Europe/London every value would otherwise
  be filed a month early, September taking October's forward value. The
  current month is Belgium's too: east of it Home Assistant's month turns
  first, and the running month's forward value would be kept as its mean
  until the next read. A date without its offset is refused, and so is a
  price that is no finite number (the JSON decoder reads `NaN` and
  `Infinity`), which the Store would write as null.
- The value of a month still moves after the month has closed: October 2026
  read 87,8697 on 1 November (12:47 UTC) and 88,0593 from the 2nd (14:05
  UTC) on, as the card archive's copies of those days show. On the 1st and
  2nd of a month in Belgium the value of the month before is therefore
  filed beside the series (`stand_in_name("TTF")`): the month is billed on
  it and stays provisional, the price sensor's `index_stand_in` is true,
  and the card archive leaves it out of `indices/bolt.json`. From the 3rd
  it is the series' own. That rests on that one month turn.
- It matches OCTA+'s "TTF RLP Mois" (EGSI TTF day-ahead weighted by the RLP,
  https://files.octaplus.be/tariffs/paramètres_gaz_fr.pdf) to 0,03 EUR/MWh
  every month from September 2025 to September 2026, and to 0,17 from May to
  August 2025.
- The running month and the months after it, to the end of the series, hold
  forward values (on 29 September 2026 four months after September, on 7
  October three after October, both ending in January 2027), and the
  running month's changes until the month is over: on 29 September 2026 it
  held 76,01 for September, which read 75,35 on 7 October.
- A household whose daily values reach Bolt is billed on its own daily
  profile, which the monthly mean only approximates.
- The card's own source for the daily values is
  https://www.powernext.com/spot-market-data, now EEX. Nothing here reads it.

## Card errors and differences, read as printed

- ORES proportional terms 4,198 (T1) and 2,115 (T2) c€/kWh where the 2026
  grid (CWaPE summary of 4 November 2025) and the other cards say 4,289 and
  2,206. The fixed terms 31,91 and 140,93 agree. The 2026 grid with the
  regulatory balance term of decision CD-24k29-CWaPE-1008 (0,0011072 EUR/kWh)
  in place of the one decision CD-25j16-CWaPE-1146 of 16 October 2025 set
  (0,0019706) gives 4,198 for T1 exactly and 2,114 for T2. Decision 1008's
  text rounds the T2 distribution term, so the last digit is not checkable.
- RESA T2 proportional 2,259 where the grid says 2,52946 and every other card
  but Ecofix's 2,529: most likely two digits swapped. RESA T1 4,640 and the fixed terms
  agree.
- A single excise rate: 1,09286 is the law's first slice (10,31 EUR/MWh plus
  6%); the second slice (1,18296) is not printed.
- The Brussels levy prints 12,54 for a small meter above 5 000 kWh where the
  Engie and Mega September cards print 12,59, and has no row above 160 m3/h
  (970,41 on those two cards).
- Version 12 of Bolt Variable and Variable Online (22 June 2026, in force
  until September, unchanged on 2026-10-08) has no Flanders rows and prints
  "Prix mensuel 5,16" at "Simple 38,50 €/MWh TTF * 1,09 + 10,90", which is
  5,60: 5,16 is version 11's formula (TTF * 1,0302 + 9,013) at the same TTF,
  in all four editions (FR, NL, Bolt, Online). The formula, the one thing
  version 12 changed, is read and billed at the month's index; the printed
  price only stands where no index value is published, which June to August
  all have.
- The April, June, July and August 2026 cards print the energy contribution
  0,1058 in every region and the excise 0,8724; the August card is therefore
  stale for August deliveries. `_resolve` applies the delivery month's law.

## The archive

- Past fixed cards stay served under their month. On 2026-09-29 `fix`
  answered for 202501, 202506, 202512, 202601, 202608 and 202609, and
  `plenty_fix` for the same months except 202501 (404). The next month
  (202610) is 404 for both.
- `fetch_for_month` builds the URL on files.boltenergie.be from the month
  asked for, up to December 2026 (in December 2026 after the CDN's card
  dated by the day, past it the CDN's alone); 404 is no card, a
  transient failure raises, and a card naming another month is refused. A
  card naming the days it is for is read on to the "_2" card when the
  month's last day is not among them: the month's card is the one in force
  as it ended, which is the one `fetch` read then.
- Template: the current three-page card starts with April 2026. The fixed
  cards of January 2025 to March 2026 are an older two-page layout, read
  whole by `_parse_older`: "Bolt Fixe - gaz" over "Janvier 2026 -
  résidentiel" (March's "01/03/2026-13/03/2026 - résidentiel", the first part
  of the month), "Coût de l'énergie Simple c€4,15/kWh", "Abonnement
  €10,99/mois", the levies before the network table headed "Gaz- distribution
  et transport (TTC)", a star on the excise and connection rows before the
  unit up to December 2025 and after it from January 2026, where the
  connection row ends on the "Simple Fixe" of the formula table beside it,
  and stars on the two smallest Brussels calibers. Each prints its own year's
  network table: the 2025 cards Antwerpen's 2025 rates (2,10 c€/kWh, 18,56
  €/an metering), January to March 2026 the ones the April card prints.
  Prices 4,62 (November), 4,41, 4,15, 4,49 and 4,57 (March); 10,99 €/month
  for Bolt Fixe and 5,99 for Plenty Fixe, whose cards start in May 2025.
  The cards of January to July 2025 set the formula table's heading,
  "(€/MWh - HTVA)", at the end of the energy contribution's line of values,
  and `_join_value_lines` joins that line to its label without it; Bolt
  Fixe's of June and July 2025 print the price without its slash
  ("c€5,32kWh"). Their excise row prints 0,0572 where the footnote under it
  gives 0,8724 and 0,9532, as do the cards of 2024; the law's rate is billed
  for those months where it is known (FPS Finance's tariff lists 2024 too). The Walloon and Brussels cards of 2024 checked (June
  and December) read the same way; the Flemish ones name the Fluvius areas
  before the merger and are refused. The variable cards of that layout
  (version 10, titled January 2025) are refused: their network table is
  2025's, which the months they stayed in force into 2026 would be billed
  on.
- March 2026 has two fixed cards each: `fix_res_ng_fr_202603.pdf` for
  "01/03/2026-13/03/2026" (4,57 c€/kWh) and `fix_res_ng_fr_202603_2.pdf` for
  "14/03/2026 - 31/03/2026" (6,42), and Plenty Fixe's the same. The month is
  the second, the card in force on its last day; `fetch_on_day` gives the card
  in force on the day a household signed, or its supply started, reading
  on to the "_2" card when the day is not among the first's (`_older_span`).
  No other month from November 2025 to November 2026 answers for "_2". A
  reissue that named no days would leave both readings on the month's first
  card, since nothing on it would tell the two apart, and one numbered past
  "_2" is found as the current card only.
- Seen on the current template: 10,99 €/month for Bolt Fixe on the April and
  June cards, 8,99 from July; prices 6,95 (April), 6,21 (June), 5,76 (July),
  7,31 (August), 8,02 (September).
- Variable cards are addressed by version, and the old versions stay served. On
  2026-10-07 the French ones were:

  | Version | Title | Formula (EUR/MWh) | Read here |
  |---|---|---|---|
  | 10 | Janvier 2025 | TTF * 1,0302 + 9,013 | no, the older two-page template |
  | 11 | Juin 2026 | TTF * 1,0302 + 9,013 | yes |
  | 12 | Juin 2026, Bolt Variable and Variable Online only | TTF * 1,09 + 10,90 | Wallonia and Brussels; the Flanders rows and levy column are missing from the card |
  | 13 | Septembre 2026 | TTF *1,049 + 10,10 | yes |
  | 14 | Octobre 2026 | TTF *1,049 + 10,10 | yes |

  Plenty and Plenty Online have no version 12 (404). No card is titled July
  or August 2026.
- `fetch_for_month` for a variable contract takes the newest version whose
  title names the month or an earlier one, which is the card in force at the
  end of that month. It walks down from the version the listing links on
  files.boltenergie.be, or from version 14 (`_FILES_LAST_VERSION`), the
  last one filed there, for a listing that links none there, 36
  versions at most (`_MAX_VERSIONS`, three years at one a month), reading
  titles with pypdf (about 9 s a card on a Raspberry Pi, against 40
  to 45 s for the layout reader), passes over a number that answers 404 or
  410, and stops at a title it does not read. Any other failure to download
  a version, a web page served in its place included, ends the walk rather
  than taking an older version for good: the month has no card for now and
  is asked again a day later, and a signing day served a page raises
  (`day_card`), so it is asked again at the next tick and named not read;
  a transient failure raises. A signing day whose version does not parse
  has no card of its own: version 12 prints no Flemish network, and the
  days from 22 June 2026 in Flanders are the month's. Only the chosen card
  is read
  with the layout reader; when it does not parse, the month has no card. The
  month cache keeps a closed month's card, so the walk runs once for a month
  that has one. A month with none is asked again the next day, and one fill
  of the month cache reads each version once for all its months.
- The card archive's backfill files such a card under the month its title
  names, so asking July 2026 for Plenty Variable gives a June row. A replay
  walks again on the texts the backfill recorded; a number that answered 404
  left none, so a Plenty row whose walk passed version 12 is kept as it was
  and reported as not replayable.
- Two versions can name one month: version 11 (uploaded 4 June 2026,
  "TTF * 1,0302 + 9,013") and version 12 (22 June, "TTF * 1,09 + 10,90")
  are both titled June 2026. The month's card is the newest, version 12;
  `fetch_on_day` gives the version uploaded by the day a household signed, or
  its supply started, in Belgium (its Last-Modified), the earliest where
  every one came later: version 11 from 1 to 21 June. In Flanders, where
  version 12 is not read, June to August fall back like any other month
  without a card, and the household can type its factor and base instead.
- Bolt retitles a version in place. `bolt_res_ng_fr_14.pdf` was titled
  "Octobre 2026" when the card archive read it in October and "Novembre
  2026" from November on, with the same formula, fee, tables and printed
  price: only the title changed. The walk reads the title served
  today, so asked for October 2026 now it passes over version 14 and gives
  version 13, where the archive's October row is version 14. Those two
  print the same formula and fee, so nothing is billed differently. A
  version that changed its terms in one month and was retitled the next
  would price a signing of the first month on the version before it, and
  nothing Bolt serves tells the two cases apart. The card archive's row of
  the month, which an entry reading the archive asks first, is the version
  that was in force. The card of a day a contract was signed, or its supply
  started, is asked of Bolt alone, so 20 November 2026 takes version 13.

## Tests

`tests/test_bolt.py` (180 s per-test timeout: the first test to read a card
pays pdfplumber's 45 s on a Raspberry Pi):

- Bolt Fixe price and fee, month, VAT basis; Plenty Fixe fee; the Bolt Fixe
  card refused for Plenty Fixe; either fixed card with its chart legend in
  €/kWh, in €/MWh or without a unit refused, and a legend past its reach.
- The older fixed template, November 2025 and March 2026 cards: price, fee,
  month, levies and tables in each region, each table of its own year, the
  card held to its product, and the older variable card refused. The May
  and June 2025 Bolt Fixe cards, the heading on the contribution's values
  and June's price without its slash, read in each region.
- Flanders table (Antwerpen in full, West not read off the Gaselwest row),
  Wallonia table as printed (ORES and RESA in full), Brussels row and levy
  table.
- Walloon levies; the August card ("Aôut", old excise and contribution); a
  levy row missing a value fails.
- The six contracts registered, in all regions, with an index.
- `fetch` and `probe` take the card the listing links, fixed and variable;
  `fetch_for_month` URL, another month refused, 404 as None, transient
  failure raised.
- The 18 December 2026 listing: the probe on each region's CDN card, Bolt's
  own products on the Flemish one; `fetch` on the CDN card; the newest link
  of the region taken, one dated after a given day left out and a name with
  no real day passed over; a month of files.boltenergie.be read there, the
  walk starting at version 14. Past `_FILES_LAST_MONTH`: a fixed card dated
  in the month is its card and that of a day from its date, not of a day
  before it nor of the month before, and the month's card is found linked
  beside the next one's; a variable card titled for the month is its card
  and that of its days from its date, not of the month before, and one
  dated in an earlier month stays in force. In the month the listing moved:
  the CDN's fixed card from its date and as the month's, the old host's
  before it; a variable month on the CDN card in force, else on the walk.
- A fixed card reissued within its month: `fetch` and `probe` on the highest
  reissue of the newest month, linked beside the first card or alone, a
  version with a number after it passed over, and March 2026 as a past
  month read on its second card, the one `fetch_on_day` gives for the 31st.
- Variable cards: the formula against the printed price, the four fees, the
  tables in each region, another product refused, no `valid_until`; a
  formula heading restated in c€/kWh or TVAC, or without its unit, refused.
- The version walk: September takes version 13; July takes the June card,
  version 12, passing over a missing number; a title not read stops the
  walk; a transient failure raises, and a version served as a web page
  gives a month no card and makes a signing day raise, rather than taking
  the version below it, while a Flemish day on version 12, which does not
  parse there, has none;
  a listing linking version 1000 costs 36
  downloads, not a thousand. A signing day in June takes version 11 up to
  the 21st and version 12 from the 22nd (the real version 11); a month of
  one version asks for no upload date.
- Version 12: refused in Flanders, read in Wallonia and Brussels off its
  two-column levy table.
- January 2027's card of one region: price, fee, formula, network and levies
  in Flanders, refused elsewhere and for another product; read as the current
  card, the month's and a signing day's; the formula, the price or the VAT
  basis restated refused; a Walloon card, a Brussels one, one printing the
  energy contribution and a fixed one made from it.
- The index: the October listing's months up to September, September's
  forward value left out on the 29 September listing, a listing without the
  series refused, `fetch_index` on Home Assistant's clock, the months read in
  Belgium with Home Assistant set to UTC, a date without its offset
  refused.
