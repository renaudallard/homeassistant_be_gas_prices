# EnergyVision and Brusol

Module: `custom_components/be_gas_prices/providers/energyvision.py`, its
network tables and levies in `_energyvision_network.py` beside it.
Tests: `tests/test_energyvision.py`, fixtures in
`tests/fixtures/energyvision/` (Brusol under `brusol/`).

## Where the cards are

- EnergyVision (Flanders, Wallonia): the cards are filed as
  `/sites/default/files/inline-files/EV-<MMYY>-<CODE>-<nl|WAL-fr>[_N].pdf`,
  `[_N]` being Drupal's re-upload suffix (`_0`, then `_1` and so on, the
  earlier files kept). Since 30 October 2026
  https://www.energyvision.be/nl-be/tariefkaart links none: its script,
  `/sites/default/files/ftp/tariefkaarten.min.js`, builds the names and
  shows the newest upload that answers. The fetch asks for the same names
  with HEAD requests, in the same order: this month's plain name, `_0` and
  `_1`, the newest of them that answers, and from `_1` on each next one
  while it answers, up to `_9`, the script's limit. With none, last month's
  card, which the listing shows until the new one is up; with neither, the
  fetch fails. The month is Home Assistant's, where the script takes
  Brussels'. A HEAD failing for another reason than a 404 or a 410 fails
  the fetch as transient. Probe: the current card's URL and Last-Modified,
  which a new month and a card uploaded again both move. Since the
  script's version of 2 November 2026 it asks Drupal's upload folders
  first, the delivery month's and then the month before's, and
  `inline-files` last, taking the first folder that holds an upload: on 3
  November the inline copy of the Flemish 1.800 kWh electricity card was
  gone and its corrected card sat in `2026-11` alone. The fetch and the
  archive ask the same folders in the same order from November 2026
  (`_UPLOAD_FOLDERS_FROM`); the November GSG cards sit in `2026-10` and in
  `inline-files`, byte for byte the same. Since its version of 16 November
  2026 the script also asks for later versions of the month's card,
  `EV-<MMYY>-<CODE>-<token>-<N>.pdf` with N from 2 up to the first that is
  not there (at most 9), in the upload folders alone and only where the
  plain name of the version answers, and shows the newest upload of the
  highest: the one-year fixed cards of November 2026 went up as `-2` on
  the 10th at 9,20 c€/kWh, and the first version at 9,95 once more under
  the plain name (`_2`) on the 16th. Its script of 25 November 2026
  (`tariefkaarten-new.min.js`, v2.29) finds the versions through a document
  index instead (`/nl-be/document/<id>`), and a version's name can carry
  the day it is sold from: November's second Flemish card is shown as
  `EV-1126-GS1JVG-nl-2_1011_1.pdf` (put up on the 25th, the same 9,20 as
  `-2_1`). The later versions are read off that index
  (`providers/_energyvision_index.py`), held for the process and walked
  again at most once an hour from the last document found (two batches,
  sixteen HEAD requests, when nothing is new). The script is read again
  once a day and the documents after its snapshot walked again from it, as
  a document's file can change: on 19 December 2026 document 8472 sent to
  `EV-1126-GS1JVG-nl-2_1011_1_0.pdf` where the snapshot, which the listing
  takes as it is, gives `EV-1126-GS1JVG-WAL-fr_2.pdf`. The walk stops
  three thousand ids past the snapshot, all walks together. A 404 or a 410
  is a missing document. A document that fails otherwise is counted as
  missing, as the script counts it, asked once more at the walk's end, and
  where it fails again passed over and asked again at each walk after,
  eight at a time, so a document that keeps failing stops neither the
  index nor a closed month or a signing day; a batch failing whole, or
  answered with pages in place of files, fails
  the walk only where the snapshot's last document fails too, the site not
  answering. Where the script cannot be read again, or
  the walk from its new snapshot fails, the held snapshot stands and the
  documents after it are walked on hourly. A snapshot whose files read as
  no card at all fails the read, a files path on the site's own address
  read as its path. The index is served only once a walk has run to
  its end and while one has within a day, so otherwise the later versions
  of today's card are asked by name as before (`MAX_VERSION`), and for a
  closed month or a signing day a failure that may pass raises instead,
  the day or month asked again rather than kept on a card a dated name
  hid. A closed month or a signing day is read off a walk that began after
  the day ended, the documents walked again where the last began before
  it, so a version put up in the day's last hour is seen. A month before
  November 2026, which has no later version, does not wait on the index.
  A document redirecting off the site is no card. The snapshot holds the
  cards of the products the script lists alone (its `products`: on 19
  December 2026 none of GGSG's, which the listing does not show), so the
  index is read for those alone: once a script is held GGSG's versions
  are asked by name and its reads wait on no failure of the index, which
  is still read again where due, and the live check passes GGSG as found
  by name; before the first script read of a process GGSG waits on the
  index as a listed product does;
  a script that lists no product fails the read. Today's "sold from" day
  is Belgium's, as the script takes it.
  Versions count up from the second to the first missing or not in force.
  Today's card, for the fetch and the probe, is the version the listing
  shows, the newest document, one with a day from that day, the highest
  whose file answers, and only over a first version found by its name or
  held by the index: where neither is, the listing shows the month before
  (its `findMonth`), and so does the fetch. A first version the index
  alone holds is shown as the index gives it, with the later ones over it.
  The archive's replay of a row read off a later version, which holds that
  card alone, takes its first version as up. For a closed month
  (`fetch_for_month`, its last day) and a signing day (`fetch_on_day`),
  over the first version by its name or, where it is not found by name,
  the index's, as today's, every upload of a version
  counts, dated by its Last-Modified in Belgium: of those up by the end of
  the day the script's first choice, and none where it carries a day still
  to come, which the listing stops at. The Flemish second version of
  November 2026 went up without a day on the 10th and with one on the
  25th, so the 10th to the 24th read `-2_0` and from the 25th
  `-2_1011_1`, and an upload made after the month is no card of the
  month's. Each is read over the first version, which is still asked by
  name, and a later version that does not read as the month's card falls
  to the first. The live check reads the same index and fails
  where the card it shows differs from the one read
  (`scripts/energyvision_listing.py`). The card archive's replay of a
  stored row gives the index the row's own cards alone.
- From January 2027 the French cards of the "Goedkope stroom" products are
  named by their language alone, `EV-0127-GSG-fr.pdf` (put up on 31 December
  2026), and GGSG's still `EV-0127-GGSG-WAL-fr.pdf`. From that month a
  Walloon card is asked under both names, `WAL-fr` first, the month before
  only where neither is up (`cards_for`). On 31 December the listing's
  script still built the old name alone.
- Limits of the index: a closed month or a signing day is read off the
  index as it stands, so an upload whose document EnergyVision deleted or
  pointed at another file is no longer seen, and a day read after that
  could take a lower version (the archive keeps each closed month as it
  was read). The live check takes its later versions off the same index
  the integration reads, so it holds the card read and its figures to the
  listing, not the reading of the index itself; the first version is
  still held against the one found by name. A document failing twice in
  one walk is passed over until the walk an hour later, so a closed month
  or a signing day read in that hour misses a version only it holds. A
  walk cut short by its caller's own limit (180 s for the coordinator's
  fetch) keeps nothing and starts again at the next read; the first walk
  took 2.6 s on 19 December 2026. An index that fails for good, as a
  script EnergyVision changed so that its snapshot does not read, sends a
  closed month or a signing day to the names as before the index, and a
  version filed under a name with a day alone is then missed and the
  first kept; the live check fails on the index the same day. A card name
  is read off the file name alone, of a path of at most 512 characters.
  GGSG, read by name, misses a later version filed under a name with a
  day alone, as November's GS1JVG `-2_1011_1` was, though the walk after
  the snapshot would see it: its cards have had no later version so far.
  The live check passing GGSG as found by name does not flag that case.
- Brusol leaves: EnergyVision withdraws from Brussels from 31 December 2026
  and drops the Brusol brand, still supplying its customers there (its news
  item, and Bruzz on 1 December 2026). GSG is to be withdrawn in Brussels
  alone from that day, by its `withdrawn_regions`: nothing in the code waits
  for the day. From the afternoon of 16 December 2026 the site redirected to
  EnergyVision's Brussels solar page and every card on it answered 404; it
  came back on the evening of the 17th with the December cards.
- Brusol (Brussels): https://www.brusol.be/nl/elektriciteit-en-gas/schrijf-je-in-voor-goedkope-stroom-van-brusol
  links `https://www.brusol.be/sites/default/files/<upload YYYY-MM>/EV-<MMYY>-GSG-BXL-nl.pdf`,
  from October 2026 with a space before the closing quote. The page sends no ETag or Last-Modified, so Brussels has no probe key.
  The page can lag the upload: on 3 November 2026 it still linked October's
  card while November's had sat in the 2026-10 folder since 30 October. A
  linked card for a month before Home Assistant's sends the fetch to the
  folders this month's card would be filed in (`fetch_for_month`), and back
  to the linked card when neither holds it or the lookup fails. On 2
  December 2026 the Dutch page linked December's card in English alone
  (`EV-1226-GSG-BXL-en.pdf`), the Dutch one filed in `2026-11`: a page
  linking no Dutch card sends the fetch to the folders of this month's card,
  then of the month before's, and fails where neither holds one. Only a link
  on https://www.brusol.be is taken, as only one on
  https://www.energyvision.be is for the parameter document; a link to
  another host is passed over.

Gas is sold only with an electricity contract ("Fossiel gas mogelijk: in
combinatie"). Brusol's Goedkope Stroom is "exclusief voorbehouden aan
eigenaars van Brusol-zonnepanelen".

## Products and regions

| Contract id | Label | Code | Kind | Regions |
|---|---|---|---|---|
| `energyvision_gas` | EnergyVision Goedkope stroom - Gas | GSG | indexed (monthly ZTP-RLP-M) | Flanders, Wallonia, Brussels |
| `energyvision_gas_1_jaar_vast` | EnergyVision Goedkope stroom 1 jaar vast - Gas | GS1JVG | fixed, one year | Flanders, Wallonia |
| `energyvision_gas_goedkope_groene_stroom` | EnergyVision Goedkope groene stroom - Gas | GGSG | indexed (monthly ZTP-RLP-M) | Flanders, Wallonia |

Brusol has no GS1JVG card: its page links none and
`EV-0926-GS1JVG-BXL-nl.pdf` is 404 in both upload folders.

GGSG is GSG's card under the title "Goedkope groene stroom - Gas", sold
only with the electricity product of that name (condition 4) and prints no
welcome credit amount. Its cards start in November 2025, Flemish
(`EV-1125-GGSG-nl.pdf`) and Walloon (`EV-1125-GGSG-WAL-fr.pdf`), and the
listing's script does not name it; the card is found by its name like the
others. Every card checked sits in an upload folder alone, `inline-files`
answering 404 for it, October 2026's in 2026-09. No Walloon card answers
for December 2025 or January 2026, under `WAL-fr` or `WAL-nl`, so those
months have none.

## How each figure is read

Reader: pdfplumber layout (`fetch_pdf_text_layout`). One regex set covers
the Dutch and the French cards.

- Card month: "Tariefkaart `<maand> <jaar>`" or "Carte tarifaire
  `<mois> <année>`".
- The name the card prints, "(EV-0926-GSG-nl)", holds it to its contract:
  the product's code must begin it ("GS1JVGK" on the January 2026 fixed
  card) and its region token match ("BXL", "WAL", none for Flanders, "WAL-f"
  once). A card printing another product or region is refused; one printing
  no name is read.
- VAT: "inclusief 6% BTW" or "TVA à 6 %". Mandatory: the formula is grossed
  by it.
- Energy: "Fossiel gas – variabel 7,20€cent/kWh", "Fossiel gas – vast",
  "Gaz fossile – variable", "Gaz fossile – fixe" (Brusol prints a hyphen;
  the Walloon fixed card of December 2026 lays its price out "8 ,50").
  The word must match the contract's kind, which refuses the other
  product's card.
- Fee: "Vaste vergoeding 50 €/jaar" or "Frais fixes 50 €/an".
- Formula: "1,02 x ZTP-RLP-M + 4,5 EUR/MWh", excluding VAT. The card only
  says its prices include 6%; the parameter document says "Op de
  tariefkaart staan de formules steeds weergegeven exclusief btw", and the
  arithmetic agrees. `factor = 1,02 x 1,06 / 1000`, `base = 4,5 x 1,06 / 1000`.
- The printed price is not the formula at the last known value but at the
  VNR yearly estimate (card note "berekend volgens methodologie Vlaamse
  Nutsregulator"): 7,20 for September 2026 is the formula at 62,209, the
  estimate beside August's realised 61,822 in the parameter document.
  At 61,822 the formula gives 7,16.
- DSO tables, each in its own column order:
  - Flanders, after "Vlaams Gewest": per tier "Vaste vergoeding €/jaar"
    then "Afname €cent/kWh", then databeheer and transport:
    `FLUVIUS ANTWERPEN 15,68 2,25641 83,22 0,90569 562,63 0,58608 18,92 0,165`.
  - Wallonia, after "la Région Wallonne": per tier "Consommation" then
    "Terme fixe", then transport, no metering:
    `TECTEO RESA 4,63 34,59 2,52 122,05 2,24 962,74 0,165`. Labels
    BRABANT WALLON, HAINAUT GAZ, ORES LUXEMBOURG, MOUSCRON and NAMUR are
    all ORES and must agree.
  - Brussels, after "Transport- en distributiekosten": per tier "Afname"
    then "Vaste vergoeding", then transport and the metering fee last:
    `SIBELGA 1,99 15,90 1,45 43,07 0,81 1.001,55 0,165 24,96`.
- Excise: "Verbruik tussen 0 & 12.000 kWh" / "Consommation entre 0 &
  12.000 kWh" and the next line ("Verbruik boven 12.000 kWh", "Verbruik
  tussen 12.000 & 150.000 kWh", "Consommation au-dessus de 12 000 kWh" and
  other wordings over the months). Failing that, "Accise spéciale x,xxx
  €cent/kWh" as a single open band, or as no gas excise at all above
  2 c€/kWh.
- Energy contribution: "Energiebijdrage" or "Contribution énergétique",
  optional (dropped since August 2026).
- Walloon connection fee: "Redevance de raccordement"; a Walloon card
  without it reads as zero, since the law's fee is billed whatever a card
  prints.
- Brussels levy: the rows after "openbaredienstverplichtingen" that start
  with "<=", "Tussen" or ">" and name m3/h; the amount is the last figure,
  since the two smallest rows carry their footnote digit inline
  ("<= 10 m3/h 2 3,56").

### From January 2027

The cards of January 2027 (GSG `nl` and `fr`, GGSG `nl` and `WAL-fr`) print
the network tables and the levies of the three regions, and name the index
"M ZTP rek gem EOD EEX". What changes in the reading:

- Region: only the card's own is read, since the yearly fee is the region's
  (50 € on the Dutch cards, 70 € on the French ones, as in December). GGSG's
  cards still print their name. GSG's print none: their title, "Tariefkaart –
  januari 2027 - particulier" or "Barème tarifaire – janvier 2027 -
  particuliers", gives the region by its language, and the product by its
  wording. A one-year fixed card in that layout was not out on 31 December;
  one is taken by "1 jaar vast" or "1 an fixe", as that month's fixed
  electricity cards word it ("3 jaar vast"), with a "vast" price row.
  Neither is read for Brussels.
- GSG's price and fee stand side by side, "E nergieprijs - variabel V aste
  vergoeding", then "6,98 50,00", then "c€/kWh (incl. btw) €/jaar", and its
  formula is broken up by the column beside it. It states no VAT rate: the
  formula is grossed at a household's 6% (`vat_grossed`), as Bolt's is.
- Tables, after "Vlaams Gewest - Nettarieven fossiel gas" or "Région
  flamande – Tarifs de réseau gaz fossile" and "Waals Gewest" or "Région
  wallonne" likewise: the fixed term first in every tier, in Wallonia too:
  `TECTEO RESA 35,21 5,18 124,25 2,82 980,08 2,52 0,148`. "Fluvius Midden
  -Vl." is Midden-Vlaanderen.
- Levies: one row with a column a region, "Federale accijns, verbruik 0 -
  12.000 kWh (€cent/kWh) 1,09286 1,09286 1,09286", "Aansluitingsvergoeding
  (€cent/kWh) - 0,07500 -". The excise printed is still 2026's, where the
  law's for January 2027 is 1,20734 and 1,29744 with VAT, which is what is
  billed; the connection fee is still ten times the law's.
- The index: the cards still weigh the volume by an RLP and speak of
  ZTP-RLP-M in the same paragraph, but "rek gem" is the arithmetic mean and
  6,98 is the formula at the estimate Frank's cards of the month stand on,
  60,1009, not at EBEM's RLP-weighted 60,0979, which gives 6,97. What will be
  billed under the new name is not proven, so it is an index of its own
  (`_RENAMED`), priced on the ZTP-RLP-M values as a stand-in, provisional,
  until EnergyVision publishes some under that name (`add_renamed`). The
  parameter document of January was not out on 31 December; one under
  another heading than ZTP-RLP-M fails the read.

## The index

https://www.energyvision.be/nl-be/indexatieparameters links
`inline-files/EV-<MMYY>-Indexatieparameters-nl.pdf`. Page 5, "Fossiel gas /
ZTP-RLP-M (EUR/MWh) / Vlaamse Nutsregulator jaarschatting* (EUR/MWh)", has
one row per month: `Augustus 2026 61,822 62,209`. The read starts at
"ZTP-RLP-M (EUR/MWh)" and stops at the page footer ("EnergyVision NV"),
because the electricity tables before it have rows of the same shape. Rows
need both figures; "/ /" (before September 2024) and empty future rows are
skipped. "Maart 2026 50.358" prints dots. pypdf scrambles the 2026 rows, so
the layout reader is used here too. Index name: `ZTP-RLP-M`.

## Archive

- EnergyVision: the plain name `inline-files/EV-<MMYY>-<CODE>-<token>.pdf`
  and its uploads, for every month from November 2025. For the months
  before October 2026 the listing's script names the file it shows; where
  that is under another name, its uploads are read as well (`_LISTED`):
  `EV-GSG-1025` for GSG's October 2025, `EV-0126-GSG-nl PDF` for its
  January 2026, neither under the plain name, and `EV-0326-GS1JVG-nl (1)`
  for the Flemish one-year fixed card of March 2026, put up on the 2nd at
  4,77 c€/kWh while the plain name holds the one of the 1st at 4,35. Its
  other entries name the plain name's uploads, a GS1JVG card for GSG's
  December 2025, and WAL-nl copies of the Walloon GSG cards that are gone
  or do not read, so they are left out. From November 2026 the delivery
  month's upload folder and the month before's are tried first, as the
  listing tries them; the upload folders also hold drafts of the earlier
  months, which were sold off `inline-files`, so there they are tried only
  where `inline-files` holds no upload (GGSG's cards are in the folders
  alone).
- A card uploaded again within its month can carry another price. The
  Walloon GS1JVG card of March 2026 went up on the 1st at 3,94 c€/kWh and
  again on the 2nd (`_1` to `_3`) at 4,77, and the Flemish and Walloon
  GS1JVG cards of November 2026 on the 4th (plain name and `_0`, the same
  file, 9,95) and again on the 10th (`_1`, titled "Tariefkaart november
  2026 V10/11/2026", 9,20), and as the second version (`-2`), which the
  listing shows over the first version put up again on the 16th.
  The uploads of every place of the first group holding one are listed with
  HEAD requests as the current card's are, and dated by their Last-Modified
  read in Belgium (`made_by`), the highest version with an upload made by
  the day first. Every folder, not the first that holds any: Drupal files an
  upload under the month it is made in, so a card put up before its month
  began sits in the month before's folder (the November GSG cards, in
  `2026-10`) and one uploaded again within the month lands under the plain
  name in the delivery month's, which then holds nothing made by a day
  before it.
  - `fetch_for_month` reads the newest upload made by the month's last
    day, which is what the listing showed, and `fetch` read, while the
    month ran; an upload made after the month is none of its cards.
  - `fetch_on_day` reads the newest upload made by the day signed (the
    tariff card date, else the contract start date), and the earliest upload
    of all where every one came later (a card published after its month
    began).
  - An upload that names another month, or answers 404 or 410 since it
    was listed, leaves the one before it. One that does not read or parse,
    a web page served in its place included, is not taken for an older
    upload: the month has no card for now, which the month cache asks again
    a day later. A signing day served a page raises (`day_card`), asked
    again at the next tick and named not read, and one whose upload does not
    parse has no card of its own; a transient failure raises too.
    Where an upload bears no Last-Modified, or one that is no
    date in Belgium (the last hour of year 9999), nothing tells which was
    in force: every upload is tried, each folder in the listing's order,
    its newest name first.
- Brusol: the delivery-month folder is tried first, then the month before.
  August 2026 is in both, and the later upload (2026-08) carries the new
  excise; every other month from January 2026 is in exactly one, January
  in the 2025-12 folder. September to December 2025 are in neither.
- The history pages (`/nl-be/historiek-tariefkaarten-gas`,
  `/nl-be/historiek-tariefkaarten-GS1JVG`) are not used. They link a
  GS1JVG card as "GSG 12/2025", a 404 for "EBM gas 03/2026", and for
  August 2026 in Wallonia the `_0` re-upload that has no connection fee.

A card that names another month, or a name nothing is filed under, moves
on to the next candidate; any other failure raises. Readable months: January 2026 on
in Brussels, February 2026 on in Flanders and Wallonia, less the cards
refused below; the months before are read for their energy leg only.

## Card errors, read as printed

- Transport on the cards of January 2027: 0,1484 €cent/kWh in Flanders and
  0,148 in Wallonia, where Luminus and Frank print 0,1717 and EBEM 0,172 for
  the same year. December's printed 0,165 like the others'. Billed as
  printed, about 4 EUR a year low at 17 000 kWh.
- Walloon connection fee from the September 2026 cards on, both products,
  still printed in December: **0,07500 €cent/kWh, ten times the regulated
  0,0075** (CWaPE). Engie's card prints 0,00750, the supplier survey found
  0,0075 on Bolt, Mega, OCTA+, Luminus, Eneco and Ecofix too, and
  EnergyVision's own Walloon cards printed 0,00750 from November 2025 to
  August 2026. The Walloon order of 19 June 2003 (art. 2) sets the gas fee
  at 0,000075 EUR/kWh below 1 GWh a year and the low-voltage electricity one
  at 0,00075: the card prints the electricity rate. It is read as printed
  and billed at the law's 0,000075 EUR/kWh for the months `const.py` knows
  the law for (`_resolve.resolve_connection_fee`).
- Walloon GS1JVG from August 2026, still printed in December: **"Accise
  spéciale 4,876 €cent/kWh"**, the residential electricity excise since 1
  August 2026, in place of the gas bands. It is not read: the card holds no
  gas excise, the law override in `_resolve.py` bills the gas rate, and a
  month the law has not been read for cannot be priced. The August card
  also has no connection fee row, which reads as zero, so it still prices
  an August signing (7,00 c€/kWh, 75 € a year).
- The August 2026 Walloon GSG re-upload (`_0`, the one the listing shows)
  has no connection fee row, which the law's fee stands in for; the plain
  name prints 0,00750 with the old excise and contribution. The re-upload
  is the newest made in the month, and the one read.
- Walloon DSO terms are cut to two decimals: ORES 4,28 / 2,20 / 1,63 against
  the CWaPE 4,28944 / 2,20574 / 1,63882, RESA 4,63 / 2,52 against 4,63912 /
  2,52946.
- TECTEO RESA prints 5,25 / 3,14 / 2,86 on the February, May and June 2026
  Walloon cards against 4,63 / 2,52 / 2,24 on the others: the terms plus
  the trucked-gas supplement CWaPE sets for RESA ("supplément pour gaz
  porté", 0,0058066 EUR/kWh excluding VAT, 0,6155 c€/kWh with it), which
  its decision 1009 applies only on an isolated network fed by trucked gas.
- Sibelga metering 24,96 where the regulator and Engie give 24,95.
- The high excise band on the April to July 2026 cards is 0,96229, the
  first-quarter rate (all but the April GS1JVG Flemish card below). The
  law override bills each quarter's rate.
- The Flemish GS1JVG card of April 2026 prints the August excise (1,09286 /
  1,18296) and no energy contribution.
- The Walloon cards of November 2025 to January 2026 print the high excise
  band as 0,87717 where the Flemish ones print 0,94757; not checked which
  is right. Those cards bill no network anyway (no transport column).
- EnergyVision's cards before February 2026 print no transport term, so
  their DSO table is not read: they give the energy leg a contract signed
  on them is priced on, and no DSO row. Brusol's January 2026 card prints
  it (0,165) and is read whole.
- The Walloon GSG card of December 2025 and of February 2026 also exists
  in Dutch (`WAL-nl`). Only the French February card is read; the French
  December card has no transport column either.
- The parameter document calls the formula "uitgedrukt in €cent/kWh"; the
  cards print it in EUR/MWh, which is what reproduces their prices.

Not modelled: the one-off welcome credit the Flemish cards print
("Eenmalige welkomstkorting 50 €" on GSG, 100 € on GS1JVG in September
2026); the Walloon and Brussels cards print no amount.

## What the tests pin

- GSG Flanders: price, fee, factor, base, the formula check at the VNR
  estimate 62,209 and at the realised 61,822, month, VAT.
- GS1JVG Flanders and Wallonia as fixed, the Walloon card of December 2026
  with its "8 ,50".
- A card read as another product or region: refused on the name it prints.
- GGSG Flanders (`EV-1126-GGSG-nl.pdf`, the real one) read as GSG's card of
  the same month: price, formula, fee, levies and network. GGSG Wallonia
  (`EV-1226-GGSG-WAL-fr.pdf`, the real one): price, formula, fee, levies,
  ORES and RESA; read as GSG, or in Flanders, refused.
- Flanders: Antwerpen row in full, excise, no levy or fee.
- Wallonia: the reversed column order, ORES and RESA rows, the 0,00075
  connection fee as printed and billed at the law's 0,000075, the 4,876
  electricity excise on GS1JVG not read, priced on the law or refused.
- January 2027: the four real cards, price, formula, fee, VAT, levies and
  network, each refused for another product or region, and the French ones
  found under either name; a made-up one-year fixed card in that layout.
- Brussels: the Sibelga row with metering last, the nine levy amounts.
- August 2026: Brusol's first upload with the old levies, the Walloon plain
  name with the regulated fee, the `_0` re-upload and the GS1JVG card read
  without a fee row.
- The other product's card and another region refused.
- `fetch` in Brussels off Brusol's page, its October href ending in a space,
  read past when it lags: November's card out of the 2026-10 folder (the
  real one), the linked card when nothing is uploaded yet or the lookup
  fails, a newer card linked on another host passed over.
- `fetch` elsewhere by name, for the four product and region pairs: the
  names asked in order, the newest upload, a missing `_0` passed over, a
  missing `_1` ending the walk, the `_9` limit, last month's card on the 1st
  in Home Assistant's zone, no card, a site that does not answer.
- `probe`: the key moving with a card uploaded again, None when the site
  does not answer, Brusol's page headed for Brussels.
- From November 2026 the upload folders before `inline-files`, and the
  November GSG card (`EV-1126-GSG-nl.pdf`, the real one) read from its
  upload folder alone, current and archived; before, `inline-files` first,
  and GGSG's October card (`EV-1026-GGSG-nl.pdf`, the real one) read from
  2026-09.
- `fetch_for_month`: the plain name, both Brusol folders in order, another
  month, a transient failure, no Brussels GS1JVG. A month before November
  2026 off its uploads in `inline-files`, one made after the month left
  out; March 2026's one-year fixed cards by the day signed, the Flemish one
  under the name the listing lists; November 2026's second version over
  the first put up again, for a day, the month and the current card.
- The document index (`test_energyvision_index.py`): the newest document
  per version with one carrying a day first, the walk after the snapshot
  eight at a time to twelve misses, held an hour and walked on from its
  last document, a failed walk serving what was held, a first walk failing
  after the script read giving no index, a failure never read raised as it
  was, a new script walked again from its snapshot, two callers at once
  reading it once, the three thousand limit over all walks, a 404 or 410 a
  miss and a 403, 408, 429 or 5xx raising, a failing document among
  answering ones passed over and asked again and a batch failing whole
  failing the walk, a script link that does not read, a redirect off the
  site no card, the listing's pages read past a caller's text memo, and
  the row's own cards given for a replay. Versions in force: today as the
  listing shows them, the highest whose file answers, for a day gone by
  the script's first choice of the uploads made by it in Belgium and none
  where that one's day is still to come, an upload after the month left
  out, an upload gone, a site down, an index that does not answer raising
  for a day gone by, a document failing once in a walk read when it
  answers again at its end and one failing twice passed over without
  holding a day gone by, a batch failing whole raising the
  failure that may pass, the script failing again with the walk going on,
  an index a day without a walk not served, versions counted to the first
  missing or not in force, a run of failing documents passed over while
  the site answers, a new script's failing walk leaving the hourly walk
  going on, a day gone by read off a walk after it ended and a day not
  ended not waiting, a snapshot read off the site's own address and one
  holding no card read refused. Today's card only over a first version,
  by name or in the index, the index's own first version shown, else the
  month before, a replay of a later version read live, and a month before
  November 2026 not asking the index. November 2026's real
  Flemish uploads read for today, a signing day and the closed month with
  no later version asked by name, a later version of another month
  falling to the first, and the Walloon `-2_0` dated by its upload.
- A card uploaded again within its month (the real November GS1JVG pair):
  `fetch_on_day` by the day signed, the upload's day read in Belgium,
  `fetch_for_month` on the newest upload of the month, an upload that does
  not read. The same pair in two month folders: the month before's card
  for a day before the second upload, `fetch` on a day and `fetch_on_day`
  for it afterwards reading the same card, the earliest upload of all
  folders for a day before every one, uploads without a date in the order
  asked.
- The index document table and `fetch_index` following the page link, the
  first on EnergyVision's own site, none when every link is elsewhere.
- A product withdrawn in Brussels alone, as GSG is to be from 31 December
  2026: the last month sold, the comparison, the contract picker and the
  dagger of the comparison table in Brussels only, its last card taking
  Sibelga's next-year sheet, and the live check fetching it in Flanders and
  Wallonia alone. A day the product is withdrawn everywhere leaves an
  earlier regional one as it was.
- Brusol's page and the index page with an href of 128 kB of card or
  document names read in under a second: each href is read to its closing
  quote and the name looked for in it.
