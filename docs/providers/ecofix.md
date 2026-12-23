# Ecofix

Module: `custom_components/be_gas_prices/providers/ecofix.py`.
Tests: `tests/test_ecofix.py`, fixtures in `tests/fixtures/ecofix/`.

## Where the cards are

- One card per product at a stable URL, overwritten in place every month:
  `https://portal.ecofixgp.be/docs/prices/current/GAS_Ecofix_<Product>_NL.pdf`,
  `<Product>` being `Flexy` or `Flexy_Online`.
- The probe is the card's Last-Modified (Azure blob storage also sends an
  ETag). The card of September 2026 was uploaded on 31 August at 11:30 GMT.
- No archive of past cards: the blob is replaced. Past months come from the
  project's card archive.

## Products and regions

| Contract id | Label | Kind | Regions |
|---|---|---|---|
| `ecofix_flexy` | Ecofix Flexy | indexed (TTF-RLP-M) | Flanders, Wallonia |
| `ecofix_flexy_online` | Ecofix Flexy Online | indexed (TTF-RLP-M) | Flanders, Wallonia |

The Dutch card prints the Flemish and the Walloon tables both, and is read
for either region; the French card carries the same figures and is not read.
There is no Brussels table and no dynamic gas product (the Motion files
answer 404 BlobNotFound).

## Page images, and the OCR engine

Since August 2026 the cards are page images. Their text layer holds the month,
the monthly and yearly prices and the fee, 60 characters over two pages,
which is under the reader's text-layer floor, so `fetch` raises
`CardNotReadableError`.

The card archive's daily walk reads such a card with
[ocr_price_cards](https://github.com/renaudallard/ocr_price_cards), an OCR
engine built for the fonts these cards are set in (Product Sans), and parses
its trusted text with this module: a line on which the engine refused a mark
is left out, so a figure is read whole or missing, and a missing mandatory
figure fails the parse. The row records the engine version it was read with.
An entry prices on the archive's row for the running month
(`month_cards.current_card`) and raises the `card_read_by_ocr` Repairs card.

The engine learnt the Bold glyphs of these cards from the Dutch cards of July
2025, January and February 2026 that the Wayback Machine kept, which still
carried a text layer. Read with it, the September 2026 cards refuse only the
title's `y`, whose descender the export clips, and an edge of a gradient,
neither on a line this module reads. The engine holds no Bold 4, 7, 8 or 9:
no card it learnt from sets one, so a formula printed with those digits is
refused until such a card is learnt.

Because the title line is refused, the product is the one the URL names.

## How each figure is read

The text is the engine's pdfplumber-shaped reading (the fixtures
`GAS_Ecofix_*_NL_2026-09.ocr.txt` are what it produced for September 2026).

- Card month: "Variabele prijzen aardgas voor contracten afgesloten in
  september 2026".
- VAT: "(Prijzen inclusief 6% BTW)" gives `card_vat_rate`.
- Fee and price: "60,00 + 7,23 Maandprijs", the fee in EUR a year and the
  monthly price in c EUR/kWh, VAT inclusive. Up to July 2026 the card printed
  only an expected yearly price ("60.00 3.49 Verwachte jaarprijs" in
  January), and such a card is refused.
- Units of the fee and the price: the two lines above the figures,
  "Vaste vergoeding Prijs per kWh (€ cent/kWh)" and "(€/jaar) Maandelijkse
  prijzen", are their only statement and are read with them. The engine
  read both whole on each of the six cards of September to November 2026. A
  card stating another unit on either is refused and the error names it,
  and a card whose heading line the engine left out has no price: restated
  in €/kWh the price would read a hundredth of itself.
- Formula: "Onze tariefformule voor aardgas (excl. btw): (0,1010*TTF-RLP-M)
  + 0,5200 c€/kWh" (0,2200 on Flexy Online), c EUR/kWh excluding VAT against
  the index in EUR/MWh, grossed up by the card's 6%. The "c€/kWh" of the
  result is part of the pattern. The card states no unit for TTF-RLP-M
  anywhere and prints no value of it, so the index's unit cannot be held
  to the card: a formula restated on an index in c€/kWh, its factor ten
  times larger, would still read.
- Flanders table, between "Vlaanderen Distributie" and "Wallonië
  Distributie": per tier the fixed term then the proportional one, then data
  management and transport: "Fluvius Kempen 16,17 2,275 85,83 0,882 580,25
  0,552 18,92 0,165".
- Wallonia table, after "Wallonië Distributie": the five ORES rows, which
  agree and collapse, and "TECTO - RESA", without data management.
- Levies: "Bijdrage op energie 0,10577", "Verbruik tussen 0 & 12.000 kWh
  0,87238", "Verbruik groter dan 12.000 kWh 0,96229", and in Wallonia
  "Aansluitingsvergoeding 0,00750". The law sets the connection fee and,
  from August 2026, a contribution of zero, so a card without their lines
  reads them as zero rather than failing; an earlier card without the
  contribution still fails.

## The index

TTF-RLP-M: "het rekenkundig gemiddelde van de dagelijkse Day Ahead- en Weekend
TTF-prijzen (EGSI) tijdens de maand van levering, zoals gepubliceerd op de
website van EEX". The name says RLP-weighted, the definition a plain mean.
Ecofix's tariff page links no index values. The "Maandprijs" its card prints
is no month's price: taken back through the formula it gives 62,38 EUR/MWh in
September 2026, 61,73 in October, 89,19 in November and 78,64 in December,
the regulators' twelve-month estimate in all but October, where the months
closed at 75,5, 85,8 and 89,0.

Mega publishes the mean the card describes as its TTF1, so `fetch_index`
returns Mega's values as the stand-in of TTF-RLP-M (`mega.lent_index`), and
every month is priced on the formula at them. Ecofix publishes nothing to
replace them with, so its months stay provisional for good. A month with no
value up to it is priced at the "Maandprijs". RLP-weighted publications
(OCTA+'s TTF RLP M, 88,06 for October) would differ by up to 2,2 EUR/MWh,
0,24 c€/kWh.

The two products are priced on one index value, which neither card names.
Taken back through each formula, the printed prices give 62,38 and 62,37
EUR/MWh in September 2026, within the rounding of two decimals; a test holds
them to it, which a misread digit of a base would break by several EUR/MWh.

## Known quirks and card errors, read as printed

- The pre-August federal levies (excise 0,87238 / 0,96229, contribution
  0,10577) on the September card. The law replaces them for the months it
  is known for.
- ORES terms 4,198 (T1) and 2,115 (T2) c€/kWh, as Bolt prints them, where
  every other card prints 4,289 and 2,206.
- ORES's T3 term 1,548 c€/kWh, the same 0,091 short, where the other cards
  print 1,639, 1,64 or 1,63 and the grid says 1,63882. Bolt prints no T3.
- RESA's mid-tier fixed term 140,93, which is ORES's; the other cards print
  122,05.
- RESA's mid-tier term 2,259 c€/kWh, as Bolt prints it, where the grid says
  2,52946 and every other card 2,529.
- "TECTO - RESA" for TECTEO - RESA.

## What the tests pin

- Both products: price, fee, factor, base and formula; the two formulas
  pricing their cards at one index value; month and VAT.
- The units above the fee and the price: a price headed in €/kWh or a fee
  headed a month refused, as is a card without the heading line.
- Flanders: the Kempen row in full, no connection fee. Wallonia: the ORES
  collapse and the RESA row with its card error, the levies as printed.
- A line the engine left out fails the parse; the January 2026 card (the
  layout before the monthly price) is refused; Brussels and an unknown
  contract are refused.
- The published September cards are page images to the reader here.
- `fetch` reads the Dutch card for Wallonia, the probe is the Last-Modified,
  the index is Mega's as a stand-in, and there is no archive of Ecofix's
  own.
