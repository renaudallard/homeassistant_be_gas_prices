# TotalEnergies

Module: `custom_components/be_gas_prices/providers/totalenergies.py`. Tests:
`tests/test_totalenergies.py`, fixtures in `tests/fixtures/totalenergies/`.

## Where the cards are

The listing, https://totalenergies.be/fr/particuliers/electricite-et-gaz/cartes-tarifaires,
links one PDF per product and region at a URL that is overwritten every
month:

    https://totalenergies.be/static/marketing-documents/b2c/tariff-card/latest/<SLUG>_GAS_<VL|WAL|BXL>_FR.pdf

It is the electricity pattern with `_ELECTRICITY_` replaced by `_GAS_`. The
URLs are fixed, so `fetch` builds them and does not read the listing. Until
December 2026 the listing also linked `IMPACT_GAS_VL_FR.pdf` and
`IMPACT_GAS_BXL_FR.pdf`, but both answer 200 with an HTML page (a soft 404),
as does any card that does not exist. `fetch_pdf_text_layout` refuses them by their magic bytes.
`TARIFF_SOCIAL_GAS_ALL_FR.pdf` is the CREG social tariff and is not
registered. myDrive and myDynamic have no gas card.

`probe` sends a HEAD to the current card and returns its `Last-Modified`. The
September 2026 cards all carry 1 September 2026 06:10 to 06:31 GMT.

## Products and regions

| Contract id | Label | Kind | Slug | Regions |
|---|---|---|---|---|
| totalenergies_gaz_fixed | TotalEnergies Gaz Fixe | fixed | GAZ-FIXE | V W B |
| totalenergies_gaz_variable | TotalEnergies Gaz Variable | indexed (TTF_M) | GAZ-VARIABLE | V W B |
| totalenergies_impact_variable | TotalEnergies Impact Variable | indexed (TTF_M_RLP), withdrawn 2026-12-01 | IMPACT | W |
| totalenergies_mycomfort_variable | TotalEnergies myComfort Variable | indexed (TTF_M) | MYCOMFORT | V W B |
| totalenergies_mycomfort_fixed | TotalEnergies myComfort Fixe | fixed | MYCOMFORT-FIXED | V W B |
| totalenergies_mycomfort_smart | TotalEnergies myComfort Smart | indexed (TTF_M) | MYCOMFORT-SMART | V W B |
| totalenergies_mycomfort_smart_fixed | TotalEnergies myComfort Smart Fixe | fixed | MYCOMFORT-SMART-FIXED | V W B |
| totalenergies_myessential_variable | TotalEnergies myEssential Variable | indexed (TTF_M) | MYESSENTIAL | V W B |
| totalenergies_myessential_fixed | TotalEnergies myEssential Fixe | fixed | MYESSENTIAL-FIXED | V W B |

The variable cards name TTF_M from January 2027 on and TTF_M_RLP up to
December 2026 (see [Index values](#index-values)). On 2 January 2027 myComfort
Smart and Smart Fixe still had December's card alone, on TTF_M_RLP.

Impact Variable was last published for November 2026: no December card came,
and the listing stopped linking it between 13 and 15 December 2026, while its
November card stayed up at the live address and as the copy kept. It is
`withdrawn` from 2026-12-01: `fetch` refuses it, so nothing reads the live
address as current, and the coordinator prices it on its November card, read
off the card archive or `fetch_for_month`.

myComfort Smart and myComfort Smart Fixe were first uploaded on 14 December
2026, for December, and print the myComfort layout: one price, no bands (the
electricity cards of the same names price three bands of hours, which is why
the electricity integration does not register them). In December 2026 Smart
costs 0.1007 * TTF_M_RLP + 0.684 in Flanders, 0.784 in Wallonia and 1.5 in
Brussels, and Smart Fixe 8,89 / 8,99 / 9,75 c€/kWh, both with a 90 EUR fee.

The label is the product name as the card heading prints it, after
"TotalEnergies". The energy price differs by region: the formula's base
(0.704 in Wallonia, 0.604 in Flanders and 1.42 in Brussels on myComfort
Variable in September 2026) and the fixed price (8,45 / 8,35 / 9,21 on
myComfort Fixe). The region's own card is therefore read.

Each card of a one-year product (Gaz Fixe, Gaz Variable, Impact, myComfort,
myComfort Fixe, myComfort Smart and Smart Fixe) applies to the contracts signed in its month and to
those renewed three months later: "Ces conditions sont applicables aux
nouveaux contrats pour une durée d'un an établis en octobre 2026 et aux
contrats renouvelés en janvier 2027". The myEssential contracts are open
ended and never renew. A renewal, recorded as a change of contract, is
therefore priced on its card only when the entry sets a tariff card date in
that earlier month; the form and the README say so. Nothing in the entry tells a renewal from a new contract: a
July 2026 renewal of myComfort Fixe in Flanders left on its start month
bills July's 5,93 c€/kWh instead of April's 8,00.

## How each figure is read

The cards are read with pdfplumber (`fetch_pdf_text_layout`), which keeps
each DSO row on one line. pypdf prints all the DSO labels first and their
figures after, and it misses the last row of the index history. pdfplumber
takes about 10 s per card on a Raspberry Pi 4 (`sweep_cost_s`).

- Energy: a card stating `• Électricité en Région ...` is an electricity
  card and is refused (see Archive).
- Heading: both pages print `TotalEnergies <product>` on one line and the
  card month on the next (`septembre 2026`). Every heading must name the same
  product and month. The product must be the contract's own, so a card
  served for another product is refused. `publication_label` and
  `valid_until` come from this month.
- Side stamp: every page carries a rotated stamp with a production date and
  the file name. It extracts reversed (`erbmetpes`, `5202`,
  `RF_ZAG_elbairaV`, `trofmoCym_LAWR-C2B`), and its date has nothing to do
  with the card: `18 septembre 2025` on myComfort, `février 2026` on Gaz Fixe
  and Gaz Variable. No pattern here matches it.
- VAT: the heading reads `TVA 6 % incluse`, but the 6 is a separate text
  field. The layout reader prints `TVA % incluse` and puts the `6` on a line
  of its own after `Conditions particulières relatives à la formule ...`.
  `_VAT_RE` requires both. The rate goes to `card_vat_rate` and is used to
  gross up the formula. It is mandatory.
- Fixed energy: `90,00 8,45 Tarif annuel`. The yearly fee (€/an) comes
  first, then the price (c€/kWh). The column positions were checked on the
  page: 90,00 sits under "Redevance fixe (€/an)" and 8,45 under
  "Consommation (c€/kWh)".
- A new customer who leaves pays at least six months of the yearly fee on a
  variable card and the first year on a fixed one
  (`minimum_fee`, [the pricing
  model](../pricing-model.md#the-fee-of-a-contract-left-early)).
- Variable energy:
  - `7,41 Tarif mensuel` is the estimate made with the Vlaamse Nutsregulator
    method (`8.03`, with a dot, on the October 2026 myEssential card). It is not stored while the indicative price below is printed.
    The line under it (`90,00`, from October 2026 `100`) is the yearly fee.
  - `0.1007 * TTF_M_RLP + 0.704 Formule tarifaire` is the formula in c€/kWh
    excluding VAT, with the index in €/MWh. The March 2026 cards print it as
    `0.1007*TTFM_RLP+0,67`, and February 2026 uses comma decimals. The
    January 2027 cards print `0.1008 * TTF_M + 0.814`, the same column over
    the plain mean. The regex accepts all four, and the index is the one the
    formula names.
  - Factor and base are divided by 100 and grossed up by the VAT rate.
  - The formula's unit is read from the heading of the consumption column,
    `(c€/kWh)` on a line of its own, looked for within 120 characters ahead
    of the factor (38 to 43 on every variable card from October 2025 to
    November 2026). Only a heading per kWh or per MWh is taken: the fee
    column's `(€/an)` is set between the two and is not the formula's.
    `c€/kWh` is the only spelling accepted, and a card stating another unit,
    or none, is refused. A formula restated per MWh would otherwise be read
    with its factor and base ten times too large. The card states no unit
    for its index.
  - The price (the fixed price, or a variable card's estimate) and the fee
    sit right under their columns' headings, `(c€/kWh)` then `(€/an)`, on
    every card in the archive; each is held to its heading, looked for
    within 60 characters ahead, and refused under another (a price per
    MWh, a fee per month) or none.
  - `Compteur Simple : 7,33 € cent/kWh`, printed under "A titre indicatif, ...
    la dernière valeur connue du TTF_M (du mois précédent)" (TTF_M_RLP up to
    December 2026), is
    `IndexedRates.price`. `settled` is False, because the index is only known
    once the delivery month is over. The first issue of the October 2026 Gaz
    Variable cards, on 1 October, left it blank (`Compteur Simple : € cent/
    kWh`), and the estimate was then the price. The reissue later that day
    prints it again (8,78 against an estimate of 8,12 in Wallonia), and the
    estimate still stands in for a card leaving it blank. The figure is read
    with a comma or a dot, as the estimate is: a dotted one read as blank
    would bill the estimate instead.
- DSO table: it runs from `Coûts de distribution - Terme variable` to
  `Accise fédérale`. The columns are all proportional terms first (0-5000,
  5001-150.000 and 150.001-400.000 kWh, c€/kWh), then the three fixed terms
  (€/an), `Transport` (c€/kWh), `Coût activité de mesure et comptage` (€/an),
  then the levies. Wallonia has 10 columns, Flanders and Brussels 9.
  - Wallonia: `RESA SA` and five ORES rows (`ORES (Namur - Namen)`, `(Hainaut
    - Henegouwen)`, `(Luxembourg - Luxemburg)`, `(Waals-Brabant Wallon)`,
    `(Mouscron - Moeskroen)`). The ORES rows must agree. Metering prints
    0,00.
  - Flanders: the eight `Fluvius <area>` rows, in alphabetical order, with
    labels matching their figures. Halle-Vilvoorde carries 17,59 / 2,50, the
    regulator's figures for that area. Metering is 18,92.
  - Brussels: `SIBELGA`, metering 24,96.
- Energy contribution: the last column of the table (`Cotisation sur
  l'énergie`, 0,11 c€/kWh). It is read from every row, and the rows must
  agree. A dash would be read as zero.
- Walloon connection fee: the column before the contribution (`Redevance de
  raccordement`, 0,01 c€/kWh), read the same way. It is mandatory, so a
  dash raises.
- Excise: `Consommation entre 0 et 12.000 kWh 1,09` and `> 12.000 kWh
  1,18` under `Accise fédérale`. Both are read as printed.
- Brussels levy: after `Droit pour le financement des Obligations de Service
  Public €/an`, one row per caliber, from `<= 10 m³/h 5 3,56` to `> 160 m³/h
  970,41`. The amount is the row's last figure. The `5` and `6` after the
  smallest caliber are footnote marks the card never defines. The nine
  amounts go to `osp_table`.

## Index values

`fetch_index` reads the PDF linked from
https://totalenergies.be/fr/particuliers/produits-et-services/my-home/electricite-et-gaz/offre-electricite-gaz/valeur-des-indices-historique:

    https://totalenergies.be/fr/files/Historique-valeurs-paramètres-gaz-produits-actuels-FR.pdf

The URL redirects to a CDN copy under a dated folder
(`s3fs-public/2026-09/...`), so the link on the page is the one kept. Its title
reads "Paramètres gaz myComfort, myEssential, Impact, Gaz". It gives one row
per delivery month from 06/2024, newest first, in €/MWh excluding VAT:
`08/2026 61,662 61,824` for the columns `TTF_M_RLP* ZTP_M_RLP* ZTP_Q_RLP**`.

The table itself carries no unit. The document states it once, under its
title, "Les prix sont indiqués en €/MWh HTVA.", and the values are read only
when that is the one unit stated: a document stating another (c€/kWh, TVAC),
none, or a second one beside it is refused, and the held table keeps
pricing.

The header is checked, because the columns are read by position. The
quarterly ZTP_Q_RLP is printed on every month of its quarter and stays empty
until the quarter is over. A two-figure row is therefore missing the last
column. On 2026-09-29 the last row was 08/2026.
It was still the upload of 17 September 2026 on 8 December, last row
08/2026.

The same page links the group purchase product's history
("Groepsaankooptarief variabel"):

    https://totalenergies.be/fr/files/Historique_valeurs_parametres_gaz_GAK_FR.pdf

redirected to the CDN the same way (`s3fs-public/2026-11/...`, Last-Modified
30 November 2026). It gives TTF_M_RLP alone, with the same definition and
unit statement, from 06/2024 to 10/2026: one column headed `TTF_M_RLP*` on
a line of its own under `PÉRIODE`, one figure a row (`10/2026 84,011`,
`09/2026 75,310`). On the 27 months both give, the values are the same.
`fetch_index` reads it after the main history (`parse_gak_history`) and adds
its TTF_M_RLP for the months after the main history's newest
(`with_later_months`), only when the two give a month in common and agree on
every one of them. A group purchase history that fails, does not read (its
header, its unit) or differs on a month is left out with a debug log, and
the main history's values stand alone. ZTP_M_RLP and ZTP_Q_RLP come from
the main history only.

A month neither gives is on the card of the month after: its
indicative price is the formula at the month before. `fetch_index` reads
the first variable product's Walloon card, works the index back from that
price (`card_index`, good to 0,05 EUR/MWh) and files it as a stand-in of the
index the card's formula names, so the
month is billed on it, provisional, until a history has it. On 22 December
2026 both ended at October (84,011) while the December cards gave 88,51 to
88,58 for November; Elegant published 88,555. From October 2025 to November
2026 the Walloon cards gave the published value of the month before back every
time. In January 2026 the Flemish and Brussels cards were priced at January's
own value, which is why the Walloon one is read. A card that left its price
blank gives nothing, and a month none of the three gives is billed at the
latest value, provisional.

The live card is overwritten every month, so the older values are read off the
copies kept in the archive (`_card_indices`): this month's card first, then
the month before's, back to a month a history gives and four cards at most,
since a card takes some 5 s to read on a Raspberry Pi 4. On 2 January 2027
November's value was on the copy of December's card alone. A copy is read once
a run of Home Assistant. One that is missing, does not read or is another
month's card is passed over, and a site that does not answer ends the reading
with what it gave, read again with the next update of the index. The current
contract keeps each value it has read, across a restart too. A new entry has
the four cards' alone, and so has an earlier contract after a restart, its
values being held in memory only (`PeriodBilling`). Their older months are
provisional on TTF_M_RLP's latest earlier value, and on TTF_M, with none, on
the card's own price.

The January 2027 cards moved to another index, TTF_M, "aussi appelé « M TTF
rek gem EOD EEX »", the plain mean of the month's day-ahead quotes where
TTF_M_RLP weights them by the load profile. Their indicative prices give 72,47
to 72,52 EUR/MWh for December 2026 in the three regions. The contracts signed
on an earlier card keep TTF_M_RLP, so a January card settles no month of
theirs. Its value stands in for December's, provisional, until a history has
it: over the 27 months from June 2024 to August 2026 TotalEnergies' own TTF_M
was 0,14 EUR/MWh from its TTF_M_RLP on average and 0,53 at most, and in October
2026 the plain mean Luminus publishes was 2,09 away. The month before's
TTF_M_RLP was 3,85 away on average over those 27 months and 17,65 at most.

Neither history read gives TTF_M, which is billed on the cards' values alone.
The history of the older products (below) does, for the Online contracts
started from 1 April 2022, by delivery month: 61,464 for August 2026, its last
on 2 January 2027, where Elegant publishes 61,4637. It settles no month billed
on TTF_M, the first of which is January 2027, until it goes on past that.

Those values may not be the mean the cards name. For December 2026 OCTA+
published 72,508 for the weighted TTF, inside what the cards give, where
Elegant's plain mean is 73,504 and Eneco's 72,75.

ZTP_M_RLP and ZTP_Q_RLP are
published in the same table and returned too. The history of older products
is in a separate PDF linked from the same page
(`Historique-valeurs-paramètres-gaz-anciens-produits-FR.pdf`), which is not
read.

The card's indicative price is its own formula at the previous month's
TTF_M_RLP from this table, to its two decimals. For example, (0,1007 x 61,662
+ 0,704) x 1,06 = 7,33. This holds on the ten September 2026 variable cards
and on eleven of the twelve archived variable cards checked, from October
2025 to August 2026. The exception is described below.

## Archive

The archive pattern is

    https://totalenergies.be/static/marketing-documents/b2c/tariff-card/<YYYY>_<M>_<SLUG>_GAS_<REG>_FR.pdf

with the month not zero-padded. `2026_08_...` is a soft 404, and so is any
month outside the archive. The current month is there too: `2026_9_...` is
byte for byte the `latest/` card. `fetch_for_month` does not ask for a month
after the current one in Home Assistant's zone. It returns None on a soft
404, raises on a transient failure, and refuses a card whose heading names
another month.

Where the archive starts (checked on the Walloon cards on 2026-09-29):

- the my* products from `2025_10` (`2025_9` is a soft 404);
- Gaz Fixe and Gaz Variable from `2026_3`;
- Impact from `2026_4`;
- myComfort Smart and Smart Fixe from `2026_12`.

The history page for Wallonia,
https://totalenergies.be/fr/particuliers/produits-et-services/my-home/electricite-et-gaz/offre-electricite-gaz/historique-des-cartes-tarifaires-wallonie,
links only the Walloon my* cards and older products (Pixel, Pixie, iChoosr).
The other products and regions are served all the same.

Archived copies can be uploaded again later. The January 2026 myComfort
cards carry `Last-Modified` 6 and 9 March 2026. On the Flemish one, the
indicative 4,26 is the formula at January's own TTF_M_RLP (34,263), not at
December's (27,652, which gives 3,56). For an indexed contract the engine
prices a past month on the published index, so only the printed fallback is
affected.

The January and February 2026 myComfort Fixe cards of Wallonia
(`2026_1_MYCOMFORT-FIXED_GAS_WAL_FR.pdf`, `2026_2_...`, uploaded again on
9 March 2026) are the electricity cards, byte for byte: same ETag as
`..._ELECTRICITY_WAL_FR.pdf`, the gas card's heading, but
`• Électricité en Région wallonne` where a gas card prints
`• Gaz en Région ...`. `parse_snapshot` refuses a card stating electricity
("an electricity card served under the gas card's name"), checked before
anything else is read, so `fetch_for_month` gives no card for those months.
The right cards are on the Wayback Machine (`latest/` captures of 4 January
and 25 February 2026: 4,43 and 4,95 c€/kWh, fee 90).

## Card quirks and errors

These were seen on the September 2026 cards and compared with the
regulated figures in force and the other suppliers' cards.

- Every regulated figure is rounded to two decimals:
  - excise 1,09 / 1,18 (law: 1,09286 / 1,18296);
  - transport 0,17 (Fluxys: 0,16536);
  - the Walloon connection fee 0,01 (regulated: 0,0075 c€/kWh, printed as
    such by Engie, Luminus, Mega and others);
  - the distribution terms (ORES 4,29 for 4,28944).

  The excise is replaced by the rates in force for the delivery month
  (`_resolve.resolve_federal_levies`: FPS Finance's quarters, `const.py`'s
  from January 2025 to July 2026, and article 419 on Justel from August
  2026), and so is the Walloon connection fee, billed at the law's 0,0075
  c€/kWh with no end where the card prints 0,01
  (`_resolve.resolve_connection_fee`). Transport and the distribution terms
  are billed as printed.
- The energy contribution was printed at 0,11 c€/kWh up to the October 2026
  cards, and is 0,00 since November's. It has been 0
  since 2026-08-01, and was 0,105767 before that. The law override bills
  0,105767 up to July 2026 and zero for delivery months from August 2026.
- Fluvius Kempen's T1 fixed term is 16,16 €/year. The Fluvius tariff sheet
  and Engie's card have 16,17.
- Sibelga's metering fee is 24,96 €/year. The regulated figure in
  FINDINGS.md and Engie's card have 24,95.
- The third tier is headed `150.001-400.000 KWh`, while the regulated T3
  runs to 1.000.000 kWh. The terms printed are the regulated T3 ones (ORES
  889,48 / 1,64).
- The footnote on `Accise fédérale 4` describes the federal contribution
  ("Le produit de cette cotisation fédérale ..."), not the excise.
- The formula text says "le prix de l'électricité sera déterminé", a wording
  left over from the electricity card.
- The Walloon heading reads "Gaz en Région de Région wallonne".
- Every card carries an ETS2 clause from 1 January 2028, or 2027 on the cards
  up to September 2026 and some of October and November (a cost per MWh at
  an emission factor and quota price not yet set). It is not priced.
- The French Flemish cards of January 2027 of myComfort Fixe and myEssential
  Variable (`2027_1_MYCOMFORT-FIXED_GAS_VL_FR.pdf`,
  `2027_1_MYESSENTIAL_GAS_VL_FR.pdf`) were uploaded on 2 January as the
  electricity cards, and are refused as such. Their Dutch files held the gas
  cards.
- The Walloon cards of October to December 2025, and again of January 2027, add the trucked-gas
  supplement CWaPE sets for RESA ("supplément pour gaz porté", 0,0058066
  EUR/kWh excluding VAT, 0,6155 c€/kWh with it) to RESA's proportional
  terms: 4,86 / 2,93 / 2,67 where the other cards print 4,25 / 2,31 for T1
  and T2, and 5,80 / 3,44 / 3,13 where CWaPE's 2027 grid gives 5,18 / 2,82. CWaPE's decision 1009 applies it only on an isolated network fed
  by trucked gas. Billed as printed.

## Tests

`tests/test_totalenergies.py` reads the real cards with the layout reader.
The fixtures are the September 2026 cards (all seven Walloon products,
myComfort Variable and myComfort Fixe in Flanders and Brussels), the archived
`2026_8_MYCOMFORT_GAS_WAL_FR.pdf` and `2026_3_GAZ-VARIABLE_GAS_WAL_FR.pdf`,
the October 2026 `2026_10_GAZ-VARIABLE_GAS_WAL_FR.pdf` and
`2026_10_MYESSENTIAL_GAS_WAL_FR.pdf`, the electricity card served as
`2026_2_MYCOMFORT-FIXED_GAS_WAL_FR.pdf`, the December 2026 myComfort Smart and
Smart Fixe cards of all three regions (`2026_12_MYCOMFORT-SMART*`), three
January 2027 variable cards (`2027_1_*`, one per region), the index
history PDF and the group purchase history PDF of 30 November 2026. The tests
pin:

- the variable leg on myComfort Wallonia: index, factor, base, formula
  string, indicative price, fee, month and VAT;
- the first issue of the October 2026 Gaz Variable card, whose indicative
  price is blank, priced at its estimate;
- the October 2026 myEssential card, whose estimate has a dot;
- the base per region and the fee and formula of each variable product;
- the January 2027 cards: TTF_M, each solving to one December value, filed
  under that index alone, and the year's network and levies as printed;
- the values read off the cards: November's off the copy of December's,
  December's TTF_M standing in for TTF_M_RLP until a history has it, each
  copy read once, four cards at most, and a card that is missing, another
  month's or out of reach;
- the price and fee of every fixed card fixture, in all three regions;
- the formula check: on eight variable cards, the formula at the previous
  month's TTF_M_RLP from the history reproduces the printed price to
  0,005 c€/kWh;
- the March 2026 formula spelling and its stale excise 0,87 / 0,96;
- the DSO tables: RESA and ORES in full, the Fluvius Kempen row in full
  (16,16 included) with its 18,92 metering, and the Sibelga row with its
  24,96 metering;
- the levies as printed: excise bands, contribution (0,11 on a September card), connection fee
  0,01, and the nine Brussels OSP amounts;
- refusals: another product's card, another region's card, Impact outside
  Wallonia, an unknown contract, the February 2026 electricity card served
  under the myComfort Fixe gas name (no card for `fetch_for_month`), and a
  card missing the VAT, the formula,
  the estimate, an excise row or a DSO row;
- the formula's unit: a consumption heading restated in €/MWh, or dropped
  with the fee column's `(€/an)` left nearest, is refused, and so is a
  fixed or variable card's price or fee under a heading per MWh or per
  month;
- the index history: values of all three indices, the quarter filling, an
  empty current quarter, the depth from 06/2024, and refusal of a reordered
  header, of a document stating another unit or none, and of one stating
  two;
- the group purchase history: its one column to 10/2026, each document
  refused under the other's header, another unit refused; `fetch_index`
  adding September and October 2026 to the main history, and keeping the
  main history alone when the group purchase one differs on a month, fails,
  is a web page or has another header, or shares no month with it;
- `fetch`, `probe` and `fetch_for_month`: the URLs built (unpadded month),
  refusal of another month's card, the transient raise, the soft 404 as no
  card, the Brussels clock at a month boundary, and no request for a future
  month or an unsold region;
- myComfort Smart and Smart Fixe: price, fee, formula and month in each
  region, the indicative price at November's TTF_M_RLP, and neither card
  read as the other or as myComfort Fixe;
- Impact withdrawn from 2026-12-01: `fetch` refuses it without a download,
  and a past month is still read off its kept copy.
