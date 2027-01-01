# Elegant

Module: `custom_components/be_gas_prices/providers/elegant.py`.
Tests: `tests/test_elegant.py`, fixtures in `tests/fixtures/elegant/`.
There is no electricity counterpart for Elegant.

## Where the cards are

- Listing: https://www.elegant.be/tariefkaarten, server-rendered Next.js.
  Since 1 October 2026 it links the current residential cards at a stable
  address, overwritten in place:
  `https://cdn.elegant.be/Pricing/TariffCharts/Current/<file>_Residential.pdf`.
  Since 2 November 2026 the file names the product with spaces (the card
  file below), percent-encoded when fetched, and the page's JSON writes the
  `&` as `\u0026` and, since 1 January 2027, the spaces as `%20`; the archive
  names its offers with the name run together.
- Probe: the listing's ETag and the current card's Last-Modified.

## Products and regions

Flanders only ("Sinds 2012 voor iedereen in Vlaanderen").

| Contract id | Label | Kind | Archive key | Card file |
|---|---|---|---|---|
| `elegant_budget_flex` | Elegant Budget Flex | indexed (monthly TTFDAMREK), one year | `BudgetFlexGas` | `Budget Flex Gas` |
| `elegant_budget_fix` | Elegant Budget Fix | fixed, one year | `BudgetFixGas` | `Budget Fix Gas` |
| `elegant_flex` | Elegant Flex | indexed (monthly TTFDAM), withdrawn 2027-01-01 | `FlexGas` | `Flex Gas` |
| `elegant_comfortflex` | Elegant ComfortFlex | indexed (monthly TTFDAM), withdrawn 2027-01-01 | `ComfortFlexGas` | `ComfortFlex Gas` |
| `elegant_zeker_vast` | Elegant Zeker & Vast | fixed, one year, withdrawn 2027-01-01 | `ZekerVastGas` | `Zeker & Vast Gas` |

Budget Flex and Budget Fix took the place of the other three on 1 January
2027, on the listing and in the archive alike. The old files still answer at
their stable addresses with December 2026's cards, so `fetch` refuses the
three: an entry on one keeps pricing on its last card, and its past months are
read off the card archive or `fetch_for_month`.

## How each figure is read

Reader: pdfplumber layout (`fetch_pdf_text_layout`); pypdf separates the
DSO labels from their figures.

- Heading: "Tariefkaart Aardgas", the product name on its own line
  ("Flex", or "Flex 09.26" on an archived card), then "... Versie
  `<maand> <jaar>` Particulier ...". The name and "Particulier" must match
  the contract: Flex and ComfortFlex print the same figures, so nothing
  else tells the two cards apart.
- Fee: "Vaste vergoeding (€/jaar)(1) 75,00". Its footnote has a customer
  leaving within six months pay six months of it, and on Zeker Vast a year
  within twelve, another Elegant contract included; the Budget cards bill it
  pro rata, with no minimum
  (`minimum_fee`, [the pricing
  model](../pricing-model.md#the-fee-of-a-contract-left-early)).
- Price: "(c€/kWh) 7,20 Maandelijkse prijzen". The "Geschatte jaarprijs"
  line below it (the VREG estimate) is not read.
- Formula: "(1,0250 x TTFDAM + 0,470) x 1,06" in c€/kWh against the index
  in c€/kWh, VAT inside. `factor = 1,0250 x 1,06 / 1000` per EUR/MWh,
  `base = 0,470 x 1,06 / 100`. Budget Flex prints
  "(1,0300 x TTFDAMREK + 0,470) x 1,06", and the index is the one the formula
  names. The card states both units: the heading on
  the line above, "Formule(2) (c€/kWh)", and the TTFDAM value its footnote
  names, "Deze bedroeg 8,838 c€/kWh". Every card from December 2025 to
  November 2026 prints c€/kWh in both places, and only that is accepted: a
  card stating another unit in either, or none, is refused rather than read
  ten times off. Heading and sentence are each printed once a card, so
  both are looked for well past where they stand today: the heading within
  300 characters ahead of the formula (it starts 20 ahead), so a label
  printed beside it does not push it out of reach, and the sentence within
  3000 behind it (728 to 734 on Flex and ComfortFlex, 1545 on Budget Flex,
  which prints its footnotes below the tables), so a longer footnote above it
  is still read.
- Recompute: a formula restated under a heading left as it was still
  matches, so at the TTFDAM value the footnote names the formula has to
  give back the monthly price within 0,5%, or the card is refused. Every
  card from December 2025 to November 2026 does within 0,145%, the rounding
  of January 2026's 3,47. A formula on another scale, or its factor ten
  times off, misses by 78% or more, its base alone by 4,4% or more.
- VAT: "Prijzen inclusief 6% btw".
- DSO table, after "Nettarieven": per tier "vast (€/jaar)" then
  "var (c€/kWh)", T1 and T2 only: `Fluvius Antwerpen 15,68 2,26 83,22 0,91`.
  "Fluvius Midden-Vl." is too far from the full name for the fuzzy match,
  so it has its own label.
- Printed once below the table: "Tarief databeheer 18,92 €/jaar" and
  "Transportkosten 0,17 c€/kWh".
- Taxes: "Energiebijdrage 0,00000 c€/kWh" (required on a card from before
  August 2026, when the law zeroed it, and 0 when a later card drops it, as
  the Budget cards do),
  "Federale Accijns Verbruik 0 - 12000 kWh 1,093 c€/kWh" and "Verbruik >
  12000 kWh 1,183 c€/kWh".

## The index

The card's footnote names the last known value ("de waarde van augustus
2026. Deze bedroeg 6,166 c€/kWh") and refers to elegant.be/indexatie. That
page is a client-side form over two tRPC calls, sent in the batch form the
site itself uses:

- `GET /api/trpc/energyExchanges.listIndexes?batch=1&input={"0":{"energyType":"Gas"}}`
  lists the gas indices by name and id; TTFDAM is id 2 today and TTFDAMREK
  id 14. The id is looked up by name on every fetch.
- `GET /api/trpc/energyExchanges.getRates?batch=1&input={"0":{"exchangeId":2}}`
  returns one row per delivery month from August 2022, `startDate` 06:00
  on the 1st to the 1st of the next month, `price` in EUR/MWh (61.6623 for
  August 2026, the card's 6,166 c€/kWh).

Only rows spanning exactly one calendar month are kept. The answer filtered
on `"year":2026` ends with a one-day row for 1 January 2026 carrying
December's 27,65, which would otherwise replace January's 34,26. A row whose
`price` is no finite JSON number (a string, a boolean, `NaN`, `Infinity`) is
left out too, and its month has no value.

Index names in the snapshot and the table: `TTFDAM` and `TTFDAMREK`. The second
is the plain mean of the month's TTF End Of Day values ("M TTF rek gem EOD
EEX"), published from December 2025: 73,50 EUR/MWh for December 2026 where
TTFDAM, weighted by the RLP, gives 66,02. An index the site no longer gives is
left out with a warning, and the other is still read; a failure that may pass
fails the fetch, so that both are asked again.

## Archive

The tarief-archief page's tRPC call:

- `GET /api/trpc/tariefArchief.search?batch=1&input={"0":{"date":"YYYY-MM-DD","energyType":"Gas","customerType":"Residential"}}`
  returns `productOffers[]` with `productOfferKey` (`FlexGas_20260301`),
  `name` and `tariffChartUrl`.
- `GET /api/tarief-archief/tariff-chart?tariffChartPath=<tariffChartUrl, URL-encoded>`
  returns the PDF.

`fetch_for_month` asks for the first of the month, and `fetch_on_day` for
any day: Zeker & Vast is reissued when its price moves. March 2026 has
offers dated the 1st, the 6th and the 21st, at 5,11, 5,61 and 7,54 c€/kWh,
so a one-year contract signed on the 21st costs about 410 EUR a year more at
17 MWh than the 1st's card says. Elegant's archive gives a month's card as
the one in force on the 1st, while `fetch` reads whatever the listing links
today; the project's card archive, asked first, keeps one card a month, the
last it captured. The signing card of an entry is the one in force on the day
it names (`contract_periods.signing_day`: the tariff card date, else the
contract start date), asked of Elegant's archive once the day is past and kept
in the month card cache under the day (`contract_periods.signing_keys`). Where
Elegant has no offer that day, the month's card stands: in a month with
reissues, the card archive's last capture. The current product keys start on
8 November 2025 (`FlexGas_20251108`, `ComfortFlexGas_20251108`,
`ZekerVastGas_20251108`), so December 2025 is the first month read. Since
1 January 2027 they are `BudgetFlexGas_20270101` and `BudgetFixGas_20270101`.
Before November 2025 the offers are other products (`BEGreenFlexGas`, `BEComfortFlexGas`,
`BESmartGas`), still the ones in force on 1 November 2025; the one checked,
BEGreenFlexGas for June 2025, is a combined electricity and gas card headed
"Periode november 2024". November 2025 and earlier return None. A future
month returns no offers.

## Known quirks

- Figures are rounded: transport 0,17 (Fluxys 0,16536), excise 1,093 and
  1,183 (1,09286 and 1,18296), DSO terms to two decimals. Read as printed.
- The archived cards print the name with a month suffix ("Zeker & Vast
  08.26") that the live cards do not, and a card reissued within its month
  a date ("Zeker & Vast 06/03/2026", "Zeker & Vast 21.03.26").
- TTFDAM is Elegant's own assessment: 61,66 for August 2026 where OCTA+'s
  TTF RLP is 61,729 and Trevion's 61,72.

## What the tests pin

- Flex and ComfortFlex: price, fee, factor, base, the formula check at
  61,66, month, VAT. A card restating the heading's unit or the
  footnote's, or dropping either, refused; a longer first footnote, or a
  label beside the heading, still read. A formula restated under its
  heading, or its factor or base alone, refused; the recompute's 0,5% at
  its edge (7,23 read, 7,24 refused).
- Zeker & Vast as fixed.
- Budget Flex on TTFDAMREK, its monthly price given back at December 2026's
  value, Budget Fix as fixed, and the figures the two share, with no minimum
  fee.
- DSO table: all eight areas, Antwerpen in full, Midden-Vl., transport and
  metering from their lines.
- Levies, and the March 2026 archived card with its old levies and its own
  formula check at 33,18.
- The Flex card refused as ComfortFlex; another region refused.
- Listing links, with spaces or percent-encoded; `fetch`, and the withdrawn
  three refused by it while their past months are still read.
- `fetch_for_month`: the query and the chart URL, another product's card
  behind the offer, another month, the legacy products, a transient
  failure. `fetch_on_day`: the day asked for and the card of that day.
- The three Zeker & Vast cards of March 2026, their dated titles read.
- The index: id by name, rates by month, the one-day row ignored; both series
  read, one missing leaving the other, a passing failure raised.
