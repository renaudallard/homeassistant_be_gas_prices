# Dots Energy

Module: `custom_components/be_gas_prices/providers/dots.py`. Tests:
`tests/test_dots.py`, fixtures in `tests/fixtures/dots/`.

## Where the card is

- Since Dots rebuilt its site in November 2026 (seen on the 4th), the current
  card is served at one address,
  https://www.dotsenergy.be/api/tariefkaarten/dots-connect-gas-digital
  (`_CARD_URL`), inline or as an attachment with `?download=1`, the same
  bytes either way ("Tariefkaart NG Dots Connect - Digital 11_2026.pdf").
  By 3 December 2026 it answers a 302 to a month-named file,
  `/documents/tariefkaarten/tariefkaart-dots-gas-connect-digital-12-2026.pdf`,
  which the fetch follows; the 11-2026 and 10-2026 names answer 404.
  The product page, now /nl/tariefkaarten/dots-connect-gas-digital (the old
  /dots-connect-gas-digital answers a 301 to it), embeds that address, and
  `fetch` reads the card there.
- Until then the product page linked the current card as an Odoo
  attachment, `/web/content/<id>?unique=<checksum>&download=true`, with a new
  id each month (98918 for September 2026, 110896 for October 2026). Those
  links now answer a 307 to /nl.
- When the card is missing from its address, the moved-card fallback
  (`providers/_moved.py`) reads the addresses the product page links, and
  only those on https://www.dotsenergy.be: a link to another host is no
  card of Dots's.
- No archive of past cards was found, so there is no `fetch_for_month`. The
  next month's card goes up before its month begins (November's by 31
  October 2026, December's by 30 November), so until midnight the running
  month's card is taken from the card archive, or kept where it is in hand.
- No probe: the card's address answers without an ETag or a Last-Modified,
  so a HEAD cannot tell a new card from the last.

## Products and regions

| Contract id | Label | Kind | Regions |
|---|---|---|---|
| `dots_connect_digital` | Dots Connect - Digital | indexed | flanders |

- "Variabele prijzen gas voor residentiële klanten in het Vlaamse Gewest",
  open-ended ("Duurtijd contract = onbepaald").
- Not registered: "Dots Internal" (`/internal-gas`) "is exclusief
  voorbehouden voor werknemers van Dots energy BV" and needs Dots's approval;
  "Smart-E-Grid: Gas Legacy" (`/seg-legacy-gas`, still the April 2026 card) is
  reserved for Smart-E-Grid BV customers. The parser refuses a card that is
  not "Dots: Gas Connect - Digital".

## The index

The formula line is "Gas 1,05 * M ZTP rek. gem. EGSI EEX + 0,9 7,873" under
the column "M-1 *", in c€/kWh, the index included. The formula excludes VAT
and the price beside it includes it: at the regulators' twelve-month ZTP
estimate, which EBEM's documents give, the grossed formula comes to 7,878,
8,654, 10,881 and 9,702 for September to December 2026, where the cards print
7,873, 8,651, 10,881 and 9,71. The price is therefore a forecast, not a
month's: October closed at 85,6 EUR/MWh, not 69,2.

The card defines its index in contradictory ways:

- the "*" footnote: "Prijs M-1 vertegenwoordigt het maandelijks rekenkundig
  gemiddelde “settlement price” van de notering "EEX Gas Futures Month Base
  ZTP" ... voor de maand voorafgaand aan de maand van levering", a
  month-ahead futures average, and "Deze indicatieve energieprijzen zijn
  exclusief volumeweging";
- the next paragraph: "de indexatieparameter ZTP rekendig gemiddelde
  gedefinieerd is als het opgemeten verbruik gebaseerde gewogen gemiddelde
  van de day-ahead baseload ZTP-uurprijzen", a consumption-weighted
  day-ahead mean;
- while the formula's own name reads as the arithmetic mean of EEX's ZTP
  spot index (EGSI).

Dots publishes no index values (nothing on its pages or sitemap). The formula
is priced at the index it names itself, the monthly mean of EGSI ZTP, which
Mega publishes as "ZTP mensuel": `fetch_index` returns Mega's values as a
stand-in (`mega.lent_index`). Dots publishes nothing to replace them with and
the card calls its prices "indicatieve", so every month stays provisional and
its comparison rows carry the ~ mark. For November 2026 the readings are
close: 89,59 for that mean, 89,21 weighted (OCTA+), 86,55 or 87,75 as a
month-ahead price (Engie's ZTP101 for November and December).

## How each figure is read (pypdf text)

- Month: "Tariefkaart september 2026".
- Energy: the "Gas ... ZTP ... + 0,9 7,873" line (formula up to its adder,
  then the price, on the same line: a price wrapped off it refuses the card
  rather than reading the adder); a formula naming another index is refused; fee "€5,3/maand/EAN" x 12,
  six months of it at least for a contract left early
  (`minimum_fee`, [the pricing
  model](../pricing-model.md#the-fee-of-a-contract-left-early)).
- Unit of the price: the heading of its block, "Energiekost (in c€/kWh)",
  two lines above the formula's and looked for within 300 characters ahead
  of the price (it starts 121 ahead on the cards of September to November
  2026). It is the only statement of it, and a card stating
  another unit there, or none, is refused: a price restated in €/kWh would
  read a hundredth of itself. The fee's unit is part of its own pattern.
- VAT: "inclusief 6% BTW" into `card_vat_rate`.
- Taxes: "Energiebijdrage 0,10577", "Verbruik tussen 0 & 12.000 kWh 1,093",
  "Verbruik > 12.000 kWh 1,183". pypdf breaks some of these around the comma
  ("0, 10577", "1 ,093"); the regexes allow it. From August 2026, the month
  the law zeroed the levy, a card without the contribution row reads it as
  zero.
- DSO table: per tier "Vaste vergoeding €/jaar" then "Afname c€/kWh" for
  0 - 5000, 5001 - 150000 and 150001 - 1000000 kWh/jaar, then "Tarief
  databeheer Jaarlijks €/jaar" and "Transport c€/kWh". Labels are
  alphabetical and correct ("Fluvius Antwerpen 15,68 2,256 83,22 0,906
  562,63 0,586 18,92 0,165").

## Known quirks and card errors

- Wrong cells, each repeating the tier before it, so `dso_overlay` drops
  the tier with those above it (Engie's and Sparki's September cards agree
  with each other on every one of them):

  | Row | Cell | Dots | Engie, Sparki |
  |---|---|---|---|
  | Fluvius Limburg | T2 c€/kWh | 2,240 (its T1 value) | 0,983 (regulator 0,98293) |
  | Fluvius Halle-Vilvoorde | T3 c€/kWh | 0,980 (its T2 value) | 0,621 |
  | Fluvius Kempen | T3 c€/kWh | 0,882 (its T2 value) | 0,552 |
  | Fluvius Midden-Vlaanderen | T3 c€/kWh | 0,910 (its T2 value) | 0,577 |

  The Limburg one matters: read as printed it would price a Limburg
  household between 5 000 and 150 000 kWh 1,257 c€/kWh too high on
  distribution, so that household gets a pricing error until Dots corrects
  its card. The three T3 cells do the same to a household above 150 000
  kWh a year on those networks.
- The energy contribution is still printed (0,10577) beside the new excise
  (1,093 / 1,183, the law's 1,09286 / 1,18296 rounded). The law override sets
  the contribution to zero from August 2026.
- pdfplumber jumbles the header cells and reverses a rotated label
  ("nerednaalV"); pypdf reads the card cleanly.

## Tests

`tests/test_dots.py`: the price kept as printed, the levies, the Antwerpen
row, the wrong cells dropping their tier, the Internal card refused, region and
contract refusals, a lost price line, a price wrapped off the formula line,
a price headed in €/kWh, in €/MWh or in no unit,
the November 2026 card, `fetch` at the card's address, and the extractor
having its own index but no archive.
