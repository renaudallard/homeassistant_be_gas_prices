# Sparki

Module: `custom_components/be_gas_prices/providers/sparki.py`. Tests:
`tests/test_sparki.py`, fixtures in `tests/fixtures/sparki/`.

## Where the cards are

- Listing: https://sparki.be/elektriciteit-gas/tariefkaarten/, newest month
  first, linking every card as a WordPress upload:
  `https://sparki.be/wp-content/uploads/<YYYY>/<MM>/Sparki_Tariefkaart_<month>_Particulier_<product>_Gas_<NL|FR>.pdf`,
  the product as the File column below spells it. The pattern ends the
  product at `_Gas_`, so SelfService never takes a SelfServiceWinterdeal
  card, nor the reverse.
- `<month>` is the Dutch month name on both languages, with no year. The
  upload folder is not the price month (April to June 2026 were uploaded in
  2026/07), so the card is found on the listing (`listed_cards`) and dated by
  its own text.
- `fetch` takes the first link for the product and language.
- No probe: the current card's URL is only known from the listing.

## Products and regions

| Contract id | Label | File | Fee €/year |
|---|---|---|---|
| `sparki_self_service` | Sparki Self Service | SelfService | 21,20 (September 2026) |
| `sparki_self_service_winterdeal` | Sparki Self Service Winterdeal | SelfServiceWinterdeal | 10,00 (November and December 2026) |
| `sparki_at_your_service` | Sparki At Your Service | AtYourService | 89,04 (September 2026) |

- The NL card is for Flanders ("particulieren in Vlaanderen"), the FR card
  for Wallonia ("particuliers en Wallonie"). No Brussels card.
- At Your Service XL is on the site but has no gas card on the listing.
- Self Service Winterdeal has cards from November 2026, "een contract van
  bepaalde duur van één jaar", on its own formula, "((0,101* TTF EGSI EEX
  DA)+0,45)*1,06" with the VNR value at 78,6830 EUR/MWh giving December's
  8,90. Like the others, each month is priced on that month's card.
- The card's validity sentence names its product ("geldig voor het product
  “Self Service”", "valable pour le produit “Self Service”", "Self service"
  from October 2026, compared without case; "Self service Winterdeal" on
  the Dutch Winterdeal card and "Self service Offre d’hiver" on the French
  one) and region; a card naming another is refused. The region is looked
  for with the card's line breaks read as spaces: the French Winterdeal
  card breaks the line between "particuliers en" and "Wallonie".

## The index

The formula "((0,105*TTF)+0,8)*1,06" (c€/kWh, VAT inclusive, the index in
EUR/MWh) named no TTF until September 2026 and names "TTF EGSI EEX DA", EEX's
day-ahead index, since October. Sparki publishes no values of it and does not
say how it is averaged. Checked on 29 September 2026:

- the card defines nothing beyond the formula;
- the B2C general conditions
  (`2026-03-18_Sparki_AlgemeneVoorwaarden_B2C_NL.pdf`, article 4) defer to
  "Bijzondere Voorwaarden en de toepasselijke tariefkaart";
- the help pages say "De energieprijs wordt bepaald volgens de formule op je
  tariefkaart";
- the WordPress media library has nothing for "index", "indexatie",
  "parameter" or "TTF", and no page or post mentions TTF.

The printed "Geschatte maandprijs" is not a settled month either. The NL card
says "Weergegeven prijs gebaseerd op de VNR methodologie 6,24 c€/kWh":
(0,105 x 62,4 + 0,8) x 1,06 = 7,79, the printed price, and 62,4 EUR/MWh is
the value the Energy Together cards' "*" twelve-month VNR estimate implies
for September (HOA Nova: 7,74 = (62,4 + 15) / 10). TTF only reproduces the
price in EUR/MWh. The estimate is far from the month: October 2026's cards
print 8,54 at 69,1 EUR/MWh, where October closed at 85,8.

So the formula is priced at the closest index published, the mean of the
delivery month's EGSI TTF prices, which Mega gives as its TTF1:
`fetch_index` returns Mega's values as a stand-in (`mega.lent_index`), for
the cards that say "TTF" too. Sparki publishes nothing to replace them with,
so every month stays provisional and its comparison rows carry the ~ mark. A
month with no value up to it is priced at the card's estimate.

## How each figure is read (pdfplumber layout text)

pypdf lists the DSO labels apart from their rows; pdfplumber keeps each row
on one line, so the card is read with `fetch_pdf_text_layout` (1,7 s to
extract on a Raspberry Pi, 2 to 3,4 s live with the listing).

- Month: "Tariefkaart september 2026" / "Carte tarifaire septembre 2026",
  from October 2026 "Tariefkaart gas oktober 2026" / "Carte tarifaire gaz
  octobre 2026".
- Energy: "21,20 7,79 Geschatte maandprijs" / "21,20 7,79 Prix mensuel
  estimé": the yearly fee, then the price in c€/kWh.
- Units: the line above those figures, "€/jaar c€/kWh" on the Dutch card
  and "€/an c€/kWh" on the French one, is their only statement and is read
  with them. All 32 archived rows of April to November 2026 print it. A
  card with anything else on that line is refused and the error quotes it:
  a price restated in €/MWh would read ten times itself, a fee restated a
  month a twelfth.
- Formula: "berekend volgens de formule ((0,105*TTF)+0,8)*1,06.", from
  October 2026 "((0,105* TTF EGSI EEX DA)+0,8)*1,06.". Its two figures, up to
  the VAT factor, which has to be the rate the card states; any other wording
  is refused.
- VAT: "inclusief 6% BTW" / "TVA 6% comprise" into `card_vat_rate`.
- Taxes, c€/kWh: "Bijdrage op de Energie (c€/kWh) 0,10577" / "Cotisation sur
  l’énergie (c€/kWh) 0,10577", "Verbruik tussen 0 & 12.000 kWh 0,87338" /
  "Consommation entre 0 & 12.000 kWh", "Verbruik > 12.000 kWh 0.9864" (a
  decimal point). Read as printed; from August 2026, the month the law
  zeroed the levy, a card without the contribution row reads it as zero.
- Walloon connection fee: "Redevance raccordement 0,00750"; a Walloon card
  without it reads as zero, since the law's fee is billed whatever a card
  prints.
- DSO table: per tier "Vaste vergoeding €/jaar" then "Afname c€/kWh" for
  <= 5 000, 5 001 - 150 000 and >= 150 001 kWh, then "Tarief databeheer" and
  "Transport c€/kWh" (NL); the FR card has no databeheer column. Labels
  `FLUVIUS_LABELS`; ORES's five sub-areas (must agree) and "TECTEO - RESA".
  Example: "Fluvius Antwerpen 15,68 2,257 83,22 0,905 562,63 0,586 18,92
  0,165".

## Archive

- The listing keeps every month since April 2026. `fetch_for_month` reads
  each link named after the month, newest first, and returns the first card
  dated that month, reading past one it cannot read (another year's card of
  the same name); a month ahead of today (Home Assistant's clock) is not
  asked for, a transient failure raises.

## Known quirks and card errors

- Stale taxes: 0,87338 / 0.9864 and contribution 0,10577. 0.9864 is the
  law's April to June 2026 rate above 12 000 kWh (0,98645 VAT inclusive) to
  four decimals; 0,87338 is not the law's 0,87238. The law override corrects
  August 2026 onwards.
- The NL card says "Onbalanskosten en transportkosten voor gas zijn in de
  prijs inbegrepen" and still prints the Fluxys transport rate in its
  network table. The table is read as printed; whether transport is billed
  twice is not verified.
- pdfplumber garbles the rotated table header.

## Tests

`tests/test_sparki.py`: the price kept as printed, a Dutch or French card
headed in €/MWh, a month or without units refused, the VNR arithmetic from
the card's own figures, At Your Service's fee, the Flanders table and levies
(Antwerpen and Zenne-Dijle rows), the Walloon card (ORES, RESA, connection
fee), the December 2026 Winterdeal cards in both languages, Winterdeal and
Self Service refusing each other's cards and kept apart on the December
listing, product and region refusals, a Walloon card without its connection fee
or contribution row, the listing order, `fetch`, and `fetch_for_month`
(August by name, past another year's unreadable card, another month,
before the listing, transient, future).
