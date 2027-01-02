<p align="center">
  <img src="logo.svg" alt="BE gas" width="640"/>
</p>

<p align="center">
  <a href="https://github.com/renaudallard/homeassistant_be_gas_prices/releases/latest">
    <img src="https://img.shields.io/github/v/release/renaudallard/homeassistant_be_gas_prices?label=version&style=flat-square&sort=semver" alt="Latest release"/>
  </a>
  <a href="https://github.com/renaudallard/homeassistant_be_gas_prices/actions/workflows/validate.yml">
    <img src="https://img.shields.io/github/actions/workflow/status/renaudallard/homeassistant_be_gas_prices/validate.yml?style=flat-square&label=hacs%20%2F%20hassfest" alt="Validate"/>
  </a>
  <a href="https://github.com/renaudallard/homeassistant_be_gas_prices/actions/workflows/test.yml">
    <img src="https://img.shields.io/github/actions/workflow/status/renaudallard/homeassistant_be_gas_prices/test.yml?style=flat-square&label=tests" alt="Tests"/>
  </a>
  <a href="https://www.home-assistant.io/">
    <img src="https://img.shields.io/badge/Home%20Assistant-2026.2.3%2B-41BDF5?logo=home-assistant&logoColor=white&style=flat-square" alt="Home Assistant"/>
  </a>
  <a href="https://hacs.xyz">
    <img src="https://img.shields.io/badge/HACS-Default-41BDF5.svg?style=flat-square" alt="HACS"/>
  </a>
  <a href="./LICENSE">
    <img src="https://img.shields.io/github/license/renaudallard/homeassistant_be_gas_prices?style=flat-square" alt="License"/>
  </a>
  <a href="https://www.paypal.me/RenaudAllard">
    <img src="https://img.shields.io/badge/PayPal-Donate-blue.svg?logo=paypal&style=flat-square" alt="PayPal"/>
  </a>
</p>

---

Home Assistant integration that exposes the **all-in price paid for natural
gas** in Belgium, per kWh and per cubic metre, taking into account every part
of a Belgian gas bill (energy + distribution + transport + levies + VAT), and,
from your gas meter, the **running bill** of the year and of the month.

Prices are read **live** from each supplier's own published tariff card.
**No supplier price is hardcoded in the source**, save one index value
Eneco's own bill corrects (see the [Eneco notes](./docs/providers/eneco.md)).
A supplier is one Python module that knows where its card is published and
how to read it. If yours is missing, **open an issue asking for it** with
the [supplier request](https://github.com/renaudallard/homeassistant_be_gas_prices/issues/new?template=supplier_request.yml)
form rather than writing the module: a card carries a dozen things that are
easy to read almost right, and getting them wrong mis-prices a bill quietly.

This is the gas sibling of
[Belgian Electricity Prices](https://github.com/renaudallard/homeassistant_be_electricity_prices)
and [Belgian Water Prices](https://github.com/renaudallard/homeassistant_be_water_prices).

To read a mechanical gas meter that has no smart output,
[Android Meter](https://github.com/renaudallard/homeassistant_android_meter)
turns an old Android phone stuck to it into a gas meter sensor in m³, which
this integration prices like any other.

> Targets Home Assistant **2026.2.3 or newer**, the version the test suite
> installs. CI runs it on a current release as well.

## Highlights

**Prices**

- **Live tariff cards**: every figure comes from the supplier's own card.
- **Whole-bill view**: energy, distribution, transport, levies and VAT in one
  EUR/kWh, and the same per m³ for an Energy dashboard gas source counted in
  cubic metres.
- **Indexed contracts priced on the supplier's own index**: most variable gas
  contracts are `factor x index + base`, where the index (TTF or ZTP, day-ahead
  or month-ahead, RLP-weighted or not) belongs to the delivery month and is
  only known once the month is over. Each month is priced on the value the
  supplier itself publishes, not on another publisher's figure for "the
  same" market, and a month whose value is not out yet is priced at the
  latest one and marked provisional. The exceptions, provisional as well:
  energie.be and Frank, whose indices Trevion and OCTA+ publish too, to the
  same figures or within a few cents a MWh, take their values for a month
  they have not published yet themselves, TotalEnergies takes the value its
  own card of the month after was priced at, which from December 2026 on is
  its new index TTF_M's for the contracts on TTF_M_RLP too; and a contract on a
  quarterly index (Luminus ComfyFlex, Eneco Flex signed before April 2023)
  takes each month's own mean until its quarter is over. The cards of Frank
  and EnergyVision name their index anew from January 2027 ("M ZTP rek gem
  EOD EEX"): its months take the value of the index named before until they
  publish one under the new name. Eneco's name TTFDAH-AVG-M from then on: its
  months are priced at the card's own price until Eneco publishes a value.
- **The tier and the excise the way the bill applies them**: the distribution
  tier (up to 5 000, 150 000 or 1 000 000 kWh a year) prices every kWh of the
  year, and the federal excise is billed per slice of the annual volume.
- **The levies from the law**: for the delivery months the law is known for,
  the special excise, the energy contribution and the Walloon connection fee
  are what the law sets, whatever a stale or wrong card prints. The excise
  and the energy contribution are read daily from FPS Finance's excise
  tariff, which lists each quarter the law's notices set, and from the law
  itself on Justel, with the steps it has already voted for the coming years;
  a month neither gives any more is billed on what the project's card
  archive kept of it, where the entry lets the archive be read.
- **The social tariff** for protected customers, whoever supplies them: the
  CREG's quarterly price, the protected customer's excise from the law and,
  in Wallonia, the connection fee, with no fixed cost and no energy
  contribution.
- **The Fluvius fee a card leaves out**: a Flemish card that prints no data
  management fee (Luminus's) is billed the one on Fluvius's tariff sheet of
  the delivery year.
- **Cubic metres to kWh**: the factor printed on your bill, or without one
  the monthly calorific value of your gas reception station, published by
  Atrias. A value outside 9 to 13 kWh/m³, the range the typed factor is held
  to, is not used: that month converts on the latest value before it.

**Costs over time**

- **Year-to-date and month-to-date cost** from your gas meter, each month
  billed on its own card: the project's card archive where it holds the
  month, the supplier's archive otherwise.
- **Rolling year cost** and a **projected year-end cost**.
- **Signing-cohort pricing**: set a contract start date and the card in force
  the day supply started prices a fixed or indexed contract (or that of the
  tariff card date, when you signed on another card), or type the figures of
  your contract. A variable price is the supplier's for each month. Where a
  supplier reissued a card within its month, the day picks which one: the
  tariff card date, else the start date. Elegant reissues its Zeker & Vast
  card whenever its price moves (three cards in March 2026). Bolt's and
  OCTA+'s fixed cards changed in the middle of March 2026: Bolt Fixe and
  Plenty Fixe 4,57 c€/kWh up to 13 March and 6,42 from the 14th, OCTA+ Fixed
  5,50 up to 15 March and 6,39 from the 16th, Eco Fixed 6,46 and 7,43. Mega's
  fixed cards changed twice within a month, on 6 March and, but for Zen
  Fixed, on 22 April 2026 (Smart Fixed 5,02 c€/kWh, then 5,73, and 7,60, then
  6,59). EnergyVision uploaded its one-year fixed card of November 2026 again
  on the 10th: 9,95 c€/kWh up to 9 November and 9,20 from the 10th, and of
  March 2026 on the 2nd: 4,35 in Flanders and 3,94 in Wallonia on the 1st,
  4,77 from the 2nd. A month billed on its own card takes the last one issued
  in it, of the card's latest version where EnergyVision numbered a second
  one; for Elegant the last one the card archive captured, or the card of the
  1st for a month before October 2026 or with the archive off. For the products
  EnergyVision's listing shows, those later versions are found the way the
  listing finds them, through its document index, so one put up under a name
  carrying the day it is sold from is read from that day, once it is up. If
  you signed after supply began, as after a move, set the day you signed. An
  entry with one of these suppliers whose tariff card date is any day of its
  month, as the form once asked, is priced on that day's card.
- **Changed contract during the year?** Record the switch and each contract is
  billed on its own supplier's cards for its own days. A contract that
  counted the year from its start still opens the year there. A switch
  recorded on the wrong day can be removed and recorded again. A renewal is
  recorded the same way, even for the same product: it has a card of its own,
  and the months before it stay on the card you had.
- **Left a contract early?** Most cards bill at least six months of the
  supplier's yearly fee, or a whole year of it, to a household that leaves
  before then. What its days left unpaid of that is added on the last day of
  the contract, once a change of contract is recorded and the contract left
  has a start date. Tick *The contract I am leaving was a renewal* when it
  was one: then only Mega's and OCTA+'s fixed contracts, which bill every
  contract year begun, still add it. Most of these minimums are for a new
  customer, so tick it too when you came from another product of the same
  supplier, but not at Dots, Elegant, Mega, OCTA+ or, for a contract signed
  since November 2026, Belvus, which count from each contract. Do not tick
  it for an Elegant Zeker & Vast that replaced another one whose twelve
  months were not over: its card charges for the new contract too. A contract
  signed from 1 January 2027 on is billed by the day, as the law then says.
  The box is left out when the contract began on a change from another
  supplier already recorded, since it cannot be a renewal then.
  Changing to or from a contract typed for the expert custom supplier counts
  as leaving the supplier, unless you pick whose it is under *Supplier of
  this contract*. If you left it for another one already, remove the change,
  pick the supplier under *Edit settings*, then record the change again.
  A change recorded before the form asked this counts as no renewal: remove
  it and record it again if it was one.
- **Price history backfill**: the price sensors' statistics are filled back to
  1 January the first time an entry runs in a year, or to the contract start
  when the year counts from it, or to a change of contract recorded this
  year. A disabled price sensor, or one the recorder excludes, is left
  out; once it is enabled or recorded again, `backfill_statistics` fills
  its history.
- **Last year's months settle too**: within the year the history is drawn
  again whenever an index or a calorific value lands, but once January has
  begun December is out of reach, and an indexed contract would keep the
  provisional price it showed. Once a day the last twelve closed months are
  checked, and a month before the year's window whose index, and calorific
  value where a station prices the cubic metre, has settled since its
  history was written gets its price sensors written again, where any of
  those the recorder keeps holds the month; the cost is left alone. A month
  still to settle two weeks after it closed is written on what is known, and
  again as that moves and once it settles. Only months since the check first
  ran are written, on the present contract and on a card of their own, and
  any edit of the settings but the meter and the bill to check starts it
  again from the next month. A contract with nothing that settles after the
  month, a fixed price on a factor typed by hand, reads no card for it.
- **Cost history backfill**: `current_year_cost`'s statistics are filled back
  to the start of the year's window from the meter's hourly statistics, so a
  monthly statistics graph of it shows the months before the install too.
  Each month's gas is priced on its bill and each day's share of the fixed
  costs lands at midnight, as the sensor counts them. The gas of the year's
  last hour, which the recorder files after midnight, is in neither year's
  cost. It runs once a refresh has read the meter, the cost is known and the
  sensor has recorded its first five minutes, and again when what the year is
  priced from changes (a month's card, the index, the calorific values, the
  law's figures, the settings or the volume tier) or the meter does. After an
  edit that moves the start of the window it waits for the sensor's first
  five minutes on the new one, so the history follows at the next refresh,
  within the hour.
  The past is written on what the year is priced from today, so where the
  sensor showed something else then, the difference shows once, in the hour
  after the last one written. A disabled cost sensor, or one the recorder
  excludes, is left out.

**Choosing a contract**

- **Ranked comparison of every contract** sold in your region for your own
  household, optionally once a day with the best saving as a sensor. An
  indexed contract is quoted at its index value for the month or, until
  its supplier publishes that, the month before, which most cards are set
  at (the quarter or the quarter before for an index published per
  quarter); otherwise at the price its card prints, so the rows stay
  comparable whichever supplier publishes first. Your own contract signed
  on another index than its card's is quoted as its running costs price
  it, at the newest value of that index. Contracts few households can sign on
  are left out, though they can be chosen and are priced: Mega in Brussels
  (group purchases only), Bolt Fixe, Variable, Variable Online and Plenty
  Variable Online outside Flanders (not in Bolt's list there), Servolt Solar
  (panels installed by Servolt), Frank Slim (with its SL electricity
  contract) and EnergyVision Goedkope groene stroom - Gas (with that
  electricity contract).
- **One-off quote** of any contract against your own.

**Running it**

- **Self-healing**: the last good card keeps pricing through an outage, a
  restart while a supplier is down prices on the stored card, and the card
  archive stands in when there is none or when it has a later one. Repairs
  cards explain what needs you.
- **Postcode to network operator**, **translated UI** (EN, NL, FR, DE), an
  **expert custom supplier** for a product with no public card.

## Supported suppliers

| Supplier | Contracts | Source |
| --- | --- | --- |
| **Belvus** | Flex Online · Smart Plus *(monthly TTF_RLP)*, a month on a card of January to April billed on Fluvius's network sheet of its year, since such a card may print the year before's table | Flanders only · [`belvus.py`](./custom_components/be_gas_prices/providers/belvus.py) · [notes](./docs/providers/belvus.md) |
| **Bolt** | Bolt Fixe · Bolt Plenty Fixe · Bolt Variable · Bolt Variable Online · Bolt Plenty Variable · Bolt Plenty Variable Online *(TTF day by day, priced on the monthly RLP-weighted mean Bolt publishes; see the note below the table)* | All three regions · [`bolt.py`](./custom_components/be_gas_prices/providers/bolt.py) · [notes](./docs/providers/bolt.md) |
| **Dots Energy** | Connect - Digital *(a monthly price set on ZTP; Dots publishes no index values, so each month is priced at Mega's value of the index it names and stays provisional)*; its card repeats the small tier's term as Fluvius Limburg's mid tier, so a Limburg household above 5 000 kWh gets a pricing error rather than a bill 1,257 c€/kWh too high on distribution until Dots corrects it | Flanders only · [`dots.py`](./custom_components/be_gas_prices/providers/dots.py) · [notes](./docs/providers/dots.md) |
| **EBEM** | Aardgas Variabel · G@S+ *(monthly ZTP-RLP0)* | Flanders only · [`ebem.py`](./custom_components/be_gas_prices/providers/ebem.py) · [notes](./docs/providers/ebem.md) |
| **Ecofix** ⚠️ *(cards are page images, read by the card archive)* | Flexy · Flexy Online *(TTF-RLP-M; Ecofix publishes no index values, so each month is priced at Mega's value of the index it describes and stays provisional)* | Flanders + Wallonia · [`ecofix.py`](./custom_components/be_gas_prices/providers/ecofix.py) · [notes](./docs/providers/ecofix.md) · **see the note below the table** |
| **Elegant** | Budget Flex *(monthly TTFDAMREK)* · Budget Fix · *withdrawn on 2027-01-01, marked † for households still on them:* Flex · ComfortFlex *(monthly TTFDAM)* · Zeker & Vast | Flanders only · [`elegant.py`](./custom_components/be_gas_prices/providers/elegant.py) · [notes](./docs/providers/elegant.md) |
| **Eneco** | Aardgas Fix One · Aardgas Flex · Aardgas Flex One *(monthly TTFDAW-RLP-M, TTFDAH-AVG-M on the cards from January 2027; quarterly TTFDAW-RLP on Flex cards before April 2023)* · *withdrawn on 2026-10-30, marked † for households still on it:* Aardgas Vast | Flanders + Wallonia · [`eneco.py`](./custom_components/be_gas_prices/providers/eneco.py) · [notes](./docs/providers/eneco.md) |
| **energie.be** | Gas particulier online *(monthly TTF_RLP; a month energie.be has not published yet is priced on Trevion's TTF_RLP, the same index, and stays provisional until energie.be's own value is out)* · Gas vast particulier online | Flanders only · [`energiebe.py`](./custom_components/be_gas_prices/providers/energiebe.py) · [notes](./docs/providers/energiebe.md) |
| **Energy Together brands** | HOA Energy Nova · Prime · APEX Online · Servolt Control · Comfort · Solar · Evident Energie Flexi · Power2You Variabel · Flex · Prijspunten Energie Marktflex · Smappee Smiles Variabel *(all monthly TTF_RLP, one card template)* | Flanders only · [`energy_together.py`](./custom_components/be_gas_prices/providers/energy_together.py) · [notes](./docs/providers/energy_together.md) |
| **EnergyVision** | Goedkope stroom - Gas *(monthly ZTP-RLP-M, M ZTP rek gem EOD EEX on the cards from January 2027)* · Goedkope stroom 1 jaar vast - Gas · Goedkope groene stroom - Gas *(the same formula, for Goedkope groene stroom electricity customers; not in EnergyVision's listing)* | All three regions, the fixed card and Goedkope groene stroom Flanders + Wallonia · [`energyvision.py`](./custom_components/be_gas_prices/providers/energyvision.py) · [notes](./docs/providers/energyvision.md) |
| **Engie** | Easy Fixe · Empower Fixe · Easy Variable *(ZTP101, set before the month)* · Flow · Direct Online · Basic Online *(both without "Online" on contracts signed before December 2025)* · Empower Variable · Empty House *(monthly ZTPDAM)* | All three regions, Basic Online Flanders + Wallonia · [`engie.py`](./custom_components/be_gas_prices/providers/engie.py) · [notes](./docs/providers/engie.md) |
| **Frank Energie** | Gas Variabel · HV · JN *(its November 2026 card waives the subscription for a contract's first year: billed at the October card's 26,04 EUR a year, and none of it over that year for a contract signed on it)* · Slim · Plus *(since November 2026)* *(monthly M ZTP RLP0N EOD EEX, M ZTP rek gem EOD EEX on the cards from January 2027)* · *withdrawn on 2026-11-01, marked † for households still on it:* Korting | Flanders only · [`frank.py`](./custom_components/be_gas_prices/providers/frank.py) · [notes](./docs/providers/frank.md) |
| **Luminus** | Comfy · Comfy+ · MaxxFix · BasicFix Online · ComfyFlex · ComfyFlex+ *(quarterly TTF DAHW)* · MaxxFlex *(monthly TTF DAH M)* · BasicFlex Online *(monthly TTF DAH M from November 2026, TTF DAH RLP M before)* · a card missing from Luminus's current address is read from its tariff archive instead, as BasicFlex Online's was in November 2026 | Flanders + Wallonia · [`luminus.py`](./custom_components/be_gas_prices/providers/luminus.py) · [notes](./docs/providers/luminus.md) |
| **Mega** | Smart · Cosy · Online Flex *(monthly ZTP)* · Off-peak Impact *(monthly TTF, Wallonia only)* · Smart · Cosy · Online · Zen Fixed · *withdrawn on 2026-10-30, marked † for households still on them:* Prepaid Flex *(monthly ZTP)* · Off-peak Flex *(monthly TTF)* · Prepaid Fixed · Off-peak Fixed | All three regions · [`mega.py`](./custom_components/be_gas_prices/providers/mega.py) · [notes](./docs/providers/mega.md) |
| **OCTA+** | Basic Online · Boost Flex · Boost Flex Plus *(since January 2027)* · Smart Variable *(monthly ZTP RLP M, ZTP M on the cards from January 2027)* · Boost Fix · Boost Fix Plus *(since January 2027)* · *withdrawn on 2027-01-01, marked † for households still on them:* Eco Boost Flex · Eco Boost Fix · *and on 2026-10-01:* Flux · Eco Flux · Fixed · Eco Fixed | Flanders + Wallonia · [`octaplus.py`](./custom_components/be_gas_prices/providers/octaplus.py) · [notes](./docs/providers/octaplus.md) |
| **Sparki** | Self Service · Self Service Winterdeal *(one-year contract, since November 2026)* · At Your Service *(a monthly price set on TTF; Sparki publishes no index values, so each month is priced at Mega's value of the index it names and stays provisional)* | Flanders + Wallonia · [`sparki.py`](./custom_components/be_gas_prices/providers/sparki.py) · [notes](./docs/providers/sparki.md) |
| **TotalEnergies** | Gaz Fixe · Gaz Variable · myComfort Variable · myComfort Fixe · myComfort Smart · myComfort Smart Fixe *(since December 2026)* · myEssential Variable · myEssential Fixe *(variable ones monthly TTF_M, TTF_M_RLP on the cards up to December 2026)* · *withdrawn on 2026-12-01, marked † for households still on it:* Impact Variable *(Wallonia)* | All three regions · [`totalenergies.py`](./custom_components/be_gas_prices/providers/totalenergies.py) · [notes](./docs/providers/totalenergies.md) |
| **Trevion** | Gas Flex *(monthly TTF_RLP)* | Flanders only · [`trevion.py`](./custom_components/be_gas_prices/providers/trevion.py) · [notes](./docs/providers/trevion.md) |
| **Social tariff (CREG, protected customers only)** | Social tariff *(one price per quarter, set by the CREG, whoever supplies you; never ranked)* | All three regions · [`social.py`](./custom_components/be_gas_prices/providers/social.py) · [notes](./docs/providers/social.md) |
| **Expert: custom figures** *(no public card)* | A fixed price and fee you type, with your DSO's figures | All three regions · [`custom.py`](./custom_components/be_gas_prices/providers/custom.py) |

> [!WARNING]
> **Ecofix publishes its gas cards as page images.** Nothing in an
> installation can read them, so an Ecofix entry prices on the project's card
> archive, which reads each card once a day with
> [ocr_price_cards](https://github.com/renaudallard/ocr_price_cards), an OCR
> engine that knows the fonts these cards are set in, and files what it read.
> A line on which the engine was not sure of a mark is left out rather than
> guessed, so a figure it could not read leaves the card unpriced rather than
> priced wrong. The Repairs card *card read from its image* says so, and the
> comparison pages mark such a row `OCR`. The federal levies and the Walloon
> connection fee are billed from the law, whatever the card prints. An Ecofix
> entry, or one that left Ecofix this year, needs the card archive option on,
> and the setup does not let it off.

> [!NOTE]
> **Bolt's variable cards bill each day at that day's TTF day-ahead price.**
> Consumption the network operator reports without daily values is spread
> over the days by the Synergrid profile, which makes the month's bill the
> profile-weighted mean of the month, and that is the monthly value Bolt
> publishes on its price list page. A household whose daily values reach Bolt
> is billed on its own days, which this mean only approximates. The value of
> a month can still move on the first two days of the next, so the month
> just closed stays provisional until the 3rd. Bolt issues
> a new variable card on no fixed schedule and a contract keeps the card it
> was signed on: one signed since February 2025 is priced on the card in
> force that day, except in Flanders from 22 June to 31 July 2026, when the
> card of all but the Plenty contracts leaves its network tariffs out. From
> January 2027 Bolt prints a card per region: an entry in a region it has no
> card for, as Plenty Variable Online outside Flanders, keeps the last one
> read, 2026's network tariffs included, and the `extractor_card_missing`
> Repairs card says so.

**Not supported, and why:**

- **DATS 24** left the residential market on 31 August 2026.

## How the bill is computed

Per kWh:

```
all_in = (energy + tier_proportional + transport + excise + energy_contribution)
         x (1 + VAT) + walloon_connection_fee
```

Per year: the supplier's fixed fee, the tier's fixed term, the metering fee
(Flanders and Brussels) and in Brussels the per-meter levy, accrued by the
day. A card that waives its fee for a contract's first months (Frank JN's
November 2026 card, for twelve) bills none of it over those months of a
contract signed on it, counted from the contract start date, so set that
date for such a contract: without it the fee is billed. VAT is the
residential rate the cards of the month agree on, read daily
from the project's card archive while its option is on (6% in every month so
far, and until the table is read), on everything but the Walloon connection
fee; the levies the law sets are put on the rate the
card states, should a card state another one Belgium levies. On the social tariff, the CREG's network part stands in
for the tier, transport and metering, and the excise is the protected
customer's rate. The details,
with the sources of every regulated figure, are in
[docs/pricing-model.md](docs/pricing-model.md).

## Sensors

All sensors share one device per entry, named after the contract.

| Sensor | Description |
| --- | --- |
| `current_price` | All-in EUR/kWh this month. Attributes: the tier, the annual volume and whether it was measured, the index value and its month, whether the price is provisional, the card's month, its validity, source and URL, its age, whether it is stale and any error. |
| `current_price_m3` | The same per cubic metre, for an Energy dashboard gas source in m³. |
| `energy_component`, `network_component`, `taxes_component` | The three parts of `current_price`, VAT inclusive. |
| `fixed_costs_eur_per_year` | Supplier fee, distribution fixed term, metering and Brussels levy for a year, as billed today: without a supplier fee the card your contract was signed on still waives. |
| `supplier_fixed_fee_eur_per_year` | The supplier's part alone, 0 while the fee is waived. |
| `conversion_factor` | The kWh a cubic metre is worth this month, and where it comes from. |
| `current_year_cost` | The year's running bill, each month on its own card, fixed costs accrued by the day from 1 January (or the contract start when the year counts from it), with a per-month breakdown attribute (`left_early_eur` is the part of a month's fixed costs owed for leaving a contract early) and the earlier contracts of the year that could not be priced, which leave it unknown until they are. A month without a card of its own is billed on today's (an earlier contract's on the card of its last month, while that is held) and named in `months_on_current_card`, and so is the running month where an earlier contract is billed on another month's card. `TOTAL` and monetary, so the Energy dashboard can use it. |
| `current_month_cost` | The running month's bill, unknown while an earlier contract that supplied part of the month cannot be priced, which it names. `months_on_current_card` names the month where one is billed on another month's card. `energy_eur`, `network_eur`, `taxes_eur` and `fixed_eur` are its parts, VAT included, which add up to it but for rounding. |
| `year_to_date_consumption` | kWh the meter recorded this year, from the contract start when the year counts from it, an earlier contract that could not be priced included. |
| `projected_year_cost` | Shown as *Rolling year cost*. The volume of the 365 days before today at today's price plus a year of fixed costs: roughly what a year on this contract costs. Short of a year of meter history, the yearly consumption entered at setup stands in; the `volume_basis` attribute says `measured` or `entered`. |
| `projected_year_end_cost` | This year so far plus last year's remaining days at today's price, unknown while an earlier contract of the year cannot be priced, which it names. |
| `projected_year_consumption`, `rolling_year_consumption` | The corresponding volumes. |
| `contract_end_date` | With an end date set, for a renewal reminder. |
| `potential_saving` | With the daily comparison on: what the cheapest contract would save a year. No long-term statistics are kept of it; those an earlier version kept can be cleared under Developer tools > Statistics. |
| `bill_check` | With an Eneco bill named in the options: how many of its lines are billed off the rates priced here, each line as an attribute (see [Checking an Eneco bill](#checking-an-eneco-bill)). |

The device also has a **Refresh tariff card** button, which fetches the card,
the index values and the calorific values again, even while the card cannot
be read. It does so at most once a quarter of an hour after the last update
that asked the supplier: a press within that time is refused and says when it
can fetch again. Asking Home Assistant to update one of the entry's entities
asks nobody within that time either and keeps what the sensors show; the
hourly update, an hour after the last one, always asks. The
`be_gas_prices.refresh` action and the Repairs card's retry fetch every time.
An update runs to its end even when the automation waiting for it is turned
off or starts over.

The running costs report `unknown` until a gas meter is readable. The rolling
year needs 350 of the 365 days before today on record and the year-end
projection every remaining day of last year, so the rolling year
consumption and both projections stay `unknown` until the meter has about a
year of history. The rolling year cost prices the yearly consumption
entered at setup until then, with or without a meter.

From Home Assistant 2027.1 a card under **Settings, System, Repairs** asks of
a gas meter on the Energy dashboard counted in an energy unit, such as kWh,
whether it is a heat source. When you left the gas meter empty in this
integration's settings, answer that it is gas and keep it: a meter moved to
heat is no longer found here, and the running costs report `unknown`, or
those of another gas meter on the dashboard. Choosing your meter in the
settings brings them back.

A meter that went quiet for a few days (Home Assistant stopped, the reader
offline) has no statistics for them, and the recorder puts their gas on the
first day it reads again. For a `total_increasing` meter the rolling year
and the projection share that day's figure out evenly over the missing days
and itself, so the gas counts once and those days are on record. That
holds for an outage a year ago that today's date falls in as well: the
meter is read from sixteen days earlier, and an outage reaching further
back than that leaves its days missing. A meter that reads the same
after the outage as before it used no gas, and its days count as 0, also
when imported or adjusted statistics leave the two a float step apart. A meter
offline, while Home Assistant runs, for longer than the recorder keeps its
five-minute statistics (`purge_keep_days`, 10 by default) starts its sum
over and that gas is lost: the days stay missing. The monthly costs keep
the gas on the day the recorder put it.

Readings imported once or twice a month (a meter history entered by hand)
are such gaps, and are shared out the same way. With one reading a month
the rolling year and the projection are `unknown` about half the time: a
gap that long can miss more days than the rolling year allows, or reach
back past the sixteen days read ahead. The projection takes last year's
days for the gas of the days to come, as if the meter records every day
from now on, which suits a meter that does, its history entered by hand
or not. While this year's readings are still entered by hand it is off
both ways: the gas since the last reading is not counted yet, and the gas
of the last days of December lands on 1 January, in the next year's
costs. With readings on the 1st and the 16th it reads up to about half a
December high, with one a month up to about a whole December.

A history imported with the meter's reading as its sum, state and sum the
same, starts on a row whose change is the whole register: that first day,
or hour, reads as a sum the recorder started over. No gas is billed for
it, the gas up to the next reading is shared out from it as after an
outage, and `bill_cost` calls a window holding it not covered. A meter
that counts from 0 (an integration or utility meter helper) has the same
state and sum, and so loses its first day, and hour, that moved.

Startup reads no meter. Home Assistant waits on each integration's first
refresh, with 300 s for all of them together, and a year of meter statistics
can take seconds on a database on a NAS. So after a restart the cost and
volume sensors show the figures they showed before it, without their
per-month attributes, and the refresh that reads the meter runs right after
startup instead of inside it. A figure for a month or a year that has ended
since, or after a setting was edited or the gas meter changed, reads
`unknown` until then, as every cost does on a new entry. Only a card that
cannot price the volume startup has, held or typed, makes it read the meter,
since the measured volume may fall in a tier the card does price. A refresh
that finds Home Assistant still loading the Energy dashboard's settings,
which name the gas meter, keeps the held figures the same way and leaves the
meter to the next refresh; the daily comparison does not wait for it and
uses the held volume, or the typed one when none is held. Where Home
Assistant fails to load them, no gas meter is found there until a later
refresh does; before Home Assistant 2026.7 that takes a restart.

## Installation

### HACS

[![Open this repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=renaudallard&repository=homeassistant_be_gas_prices&category=integration)

That button opens HACS on your own Home Assistant, already on this
integration: download it there, then restart Home Assistant and add it with

[![Add the integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=be_gas_prices)

Both links go through [my.home-assistant.io](https://my.home-assistant.io),
which redirects to whatever address you use for Home Assistant; the first
time, it asks you for it once and remembers.

From Home Assistant 2026.11, HACS is replaced by the built-in Marketplace
(**Settings, Marketplace**), which takes over an existing HACS install and
lists the same integrations: search for **Belgian Gas Prices** there.

By hand, if you would rather: open HACS and search for **Belgian Gas
Prices** (it ships in the HACS default store, so no custom repository is
needed), download it, restart, then **Settings, Devices & services, Add
integration, Belgian Gas Prices**.

If the search does not find it, add it as a custom repository instead:
HACS three-dot menu, **Custom repositories**, then
`https://github.com/renaudallard/homeassistant_be_gas_prices` as type
**Integration**.

### Manual

Download the latest [release zip](https://github.com/renaudallard/homeassistant_be_gas_prices/releases),
extract it under `<config>/custom_components/be_gas_prices/` and restart.

`pypdf`, `pdfplumber` and `defusedxml` (for the workbooks: FPS Finance's
excise tariff, Fluvius's sheets and the CWaPE's grids) are the only extra
runtime dependencies; Home Assistant installs them from the manifest.

## Configuration

1. **Postcode**: resolves the region and your gas network operator. Leave it
   blank to pick both yourself. A postcode with no gas network is refused.
2. **Supplier** and **contract**, with an optional **contract start date**:
   it prices a fixed or indexed contract on the card in force the day supply
   started, and can be neither in the future nor before a change of contract
   recorded on the entry. The folded **Advanced** section holds what most
   households leave alone: a **tariff card date**, the day you signed, when
   another card was in force that day: another month's, or one of a month
   with several (Elegant's fixed card, Bolt's and OCTA+'s fixed cards of
   March 2026, Mega's of March and April 2026, Bolt's variable cards of June
   2026, EnergyVision's of 2 March and 10 November 2026), not a day to come (a
   TotalEnergies renewal is priced on the card of three months before it, so
   give a day of that month once the renewal is recorded as a change of
   contract), and also when you signed before 1 January 2027 for a supply
   that began later, since leaving such a contract early can still cost part
   of a year's fee; the **end date** for a renewal reminder,
   counting this year's cost from the contract start, and a switch to type
   the figures of your contract when they differ from the card or the card
   cannot be reached. With a date set, a switch there removes the start,
   tariff card and end dates, since a date field cannot be emptied.
   Picking another supplier or region in the settings empties these dates
   and figures, since the new contract was signed on none of them, except a
   start date on the day of a change of contract recorded this year. That is
   also how a contract that started in an earlier year is set, since only a
   day of this year can be recorded as a change. Another product of the same
   supplier does the same with the figures and with every date left as
   shown; a date you change is kept, and a start date you change keeps
   counting this year's cost from it. An Eneco Flex bill is priced on the
   card it names after "Carte tarifaire version: 01YYMM", which can be years
   older than this month's (012210 is October 2022): set the tariff card
   date to a day of that month, the one the `card_month` attribute of the
   tariff card sensor of the [Eneco
   Belgium](https://github.com/renaudallard/homeassistant_eneco) integration
   gives too. Its cards before April 2022 are not read.
3. **Network operator**, only asked without a postcode and outside
   Brussels. The expert custom supplier then asks for the figures of your
   card: the energy price and fee and, if you like, whose contract it is,
   which only tells whether a change of contract left the supplier, then your
   network operator's terms, the excise and, in Brussels, the per-meter levy.
   The energy contribution and the Walloon connection fee are the law's. Tick
   **Take them from my operator's published tariff sheet** to take the T1 and
   T2 terms and the metering off the regulator's sheet of each delivery year
   instead, Fluvius's for your area, Brugel's or the CWaPE's grid for ORES or
   RESA:
   they follow each 1 January change by themselves, a month whose own
   year's sheet is not read takes what the project's card archive kept of
   it, then last year's sheet, and what you typed only stands in until one
   of them is read; the transport, which no sheet
   prints, stays as typed. That card has the two lower
   tiers only, so its yearly consumption stops at 150 000 kWh, and a
   measured year past it cannot be priced.
4. **Household**: your yearly consumption in kWh, without a thousands
   separator (11280, not 11.280, which the field reads as 11,28 and refuses
   as under 100 kWh; it picks the tier and the excise slices until your
   meter has measured a full year), your meter size
   in Brussels, your gas meter (leave blank to use the Energy dashboard's;
   one renamed later is followed to its new id; for one that was replaced,
   delete the old sensor and give the new one its entity id, since a new
   sensor chosen here bills the months before its first day without gas),
   the **conversion factor** printed on your bill (such as 11,6, from 9 to
   13), whether the project's card archive may be
   read (an Ecofix entry prices on it, and it gives the VAT rate a card does
   not state and the law's figures of a month the tariff and Justel no longer
   give), and whether to compare every contract daily.
5. **Reception station**, only when the factor was left empty: its monthly
   calorific value from Atrias converts cubic metres to kWh instead.

The figures you type, the conversion factor, those of your contract and the
custom card's, take a decimal comma or point, as Belgian cards print them.

**Settings, Devices & services, Belgian Gas Prices, Configure** opens a menu:
edit the settings, quote another contract, rank every contract (today's daily
ranking is shown when the entry made one, with a box to price again; a ~ after
a contract marks a provisional price, one the month's index may still move,
and the † of the product list marks a product no longer sold), record a
change of contract this year, or remove the last one recorded this year,
which makes the contract left the current one again (the household's
settings stay; an end date it had is entered again in the settings), or
name an Eneco bill to check.

When your contract is renewed, record it with *Record a change of contract
this year*, on the first day of the renewal, even if the product stays the
same, and tick the box, if the form has it, when the contract it ends was a
renewal itself. A year without a change recorded is billed on one contract,
so new dates or figures under *Edit settings* price the months before the
renewal on the new card too. A change on 1 January is recorded too: the
contract left bills nothing this year, but it tells how long you have been its
supplier's customer, which the fee for leaving early can turn on. An entry
installed after a change this year, one on 1 January included, is set up
with the contract you had, then the change is recorded.

## Checking an Eneco bill

The [Eneco Belgium](https://github.com/renaudallard/homeassistant_eneco)
integration can read your settlement bills: its **Last yearly bill** sensor
lists every line billed over the last full year. On an Eneco entry, pick
that sensor under **Check an Eneco bill** in the options menu, as the
electricity integration has it; another sensor of the Eneco integration is
refused, and so is an electricity meter's bill, and a switch to another
supplier drops it; a rename of the sensor is followed. Then a **Bill check**
sensor holds each line against the rate this integration prices for the
line's own period: that period's card,
or the card your contract was signed on for the energy, your household
settings and the law of those months. The cards of months before this year are fetched for
it, from the card archive first where the entry reads it; your meter's
history is not used.

Each line in the sensor's `lines` attribute gives its label, section, period
and unit, the unit price billed and the one priced here (EUR per kWh or per
year, before VAT), and a status:

- `ok`, or `off` when the two differ by more than the printing of either
  explains: 0,005 c€/kWh and 0,005 EUR a year for a card's figure, which a
  card prints VAT included to the hundredth of a cent or to the cent, and
  0,001 c€/kWh for an energy price off an index printed to two decimals and
  for the law's levies;
- `not_compared`, with the reason: a label not matched, a flat amount, a
  month whose card is not held or whose energy price is not final yet, the
  energy and the yearly fee while the card your contract was signed on,
  which they are billed off, could not be read, or where nobody holds that
  card and you did not type its figures, a line starting before the
  contract start date or a switch recorded with *Record a change of contract
  this year*, billed under the earlier contract, or a line over months priced here at
  different rates, such as a network term across 1 January or an excise
  line across a quarter. Those are never averaged.

The state counts the lines that are off, and a Repairs card says so while
there is one. Lines are matched by label, as Eneco prints them on its French
gas bills, which carry no line codes; any other label is not compared. The
excise is the blend of its slices at your annual volume, as Eneco prints it,
so a volume set here far from the one the bill used can show as off.

## Suppliers are often late

Suppliers do not all publish on the 1st. A new month's card can arrive days
later, a product's card can go missing for a while, and index values come out
weeks after the month they belong to. On 1 November 2026 TotalEnergies' cards
were still October's and Luminus's BasicFlex Online card was only in its
tariff archive; TotalEnergies' index table still ended with August.

The integration expects this. The last card read keeps pricing until the new
one is read, on the supplier's site or in the card archive, a month whose
index is not published yet is priced at the latest one and marked
provisional, and a Luminus card missing from its address is read from
Luminus's archive. From the 1st to the 5th of a month, a card that
is missing or does not parse raises no Repairs card while the entry still
prices on a card, if its failures began that month: suppliers are often late
then, or change their cards, and the project's daily checks flag such a
failure on their next run, so a fix can be out before the 6th. From the 6th
the `extractor_card_missing` or `extractor_failed` card appears at once, as
below, and it clears once the card is fetched. An entry with no card at all
raises it from the 1st too, since nothing prices it. A card missing for more
than a few days may have moved instead: Engie's Empty House card went to a new
address on 1 November 2026, when the product became a three-year contract,
Elegant renamed its files the next day and Dots moved its card to a rebuilt
site by the 4th. For Elegant, Engie and Dots the integration follows such a
move by itself: when the usual address has no card, or only one of a month
before, it looks where the supplier's own pages list the product's card and
reads it there, as long as that card is the running month's, and logs where it
found it. It never reads another product's card. Other suppliers still need an
update of the integration to follow a move. What happens when a card stays
missing is under [Failure mode](#failure-mode).

## Failure mode

A card that cannot be fetched never stops the pricing. The last good one keeps
serving, from storage across a restart. With none at all, one the supplier has
not confirmed for a day or one whose month is over, the project's card archive
is asked at every update: its card stands in when it is of a later month, or
corrects this month's, and it stays while the supplier still serves the card
of the month before. A card with no end date, as Bolt's variable ones, is in
force until the next one and never over. The `snapshot_stale` Repairs card
appears when neither gave the card for a week, or a week past the month it
prices. Fixing it fetches the card again, and says so when the fetch worked
but the supplier still serves the card of a month that ended over a week ago:
the repair stays until a newer card is out. `extractor_unreachable` appears
after two fetches in a row that the supplier's site did not answer (a timeout,
a lost connection, a 5xx, a 403, 408 or 429 that a retry usually gets past, or
a page without a single link, such as a firewall's bot check or refusal), and
clears once it answers, with a card or without. `extractor_failed` appears at
the first failure a retry will not fix, and `extractor_card_missing` in its
place when it found no card at the address (a 404 or 410, a web page served
instead, or a supplier listing that names no card for the product), which is a
card not published yet or moved rather than a layout change. While the site
does not answer, the other two are left as they were, so one you ignored stays
ignored. From the 1st to the 5th of a month `extractor_failed` and
`extractor_card_missing` are held back while a card still prices the entry, as
told under [Suppliers are often late](#suppliers-are-often-late). A card
published as page images raises `extractor_unreadable` while an earlier card
prices the entry, and `extractor_unreadable_no_prices` when none does. A card
that states its formula, its price or its fee in a unit its supplier's cards
never used, or whose formula no longer gives back the price it prints at the
index it names, fails to parse like a layout change: read on the old scale it
would bill ten times off, as OCTA+'s November 2026 cards briefly did. A
supplier's index publication that states its values in another unit is refused
the same way, and the values already held keep pricing. A contract its
supplier withdrew keeps pricing on the last card held for it, from storage,
the card archive or the supplier's own archive, which is the card of every
month after it: in the year's cost, the price history, the bill check,
`bill_cost` and `energy_rate`. Its energy price stays the card's; from 1
January after the card's year, whose network it prints, the T1 and T2 terms
and the metering come off your operator's sheet of each delivery year, as for
a custom entry ticked for it (setup step 3), the card's own figures standing
until one is read, and the transport and the Brussels levy stay the card's.
The `contract_withdrawn` Repairs card suggests recording the change of
contract once the supplier moves you. The setup still lists it, marked †, for
a household whose contract runs on it: with a contract start date it is
priced on the card in force that day, or on its last one where supply
started after it was sold. Where a Repairs card quotes the error of the last
fetch, it is shown as plain text: whatever a supplier's server answered
cannot turn into a link or an image there.

Where Home Assistant cannot write its storage, on a full disk say, the pricing
goes on from memory and the log says so. A restart then starts from what was
saved last.

## How often the integration polls

Every hour, each entry runs one refresh:

- **The tariff card**: the supplier's probe first, one or a few cheap
  requests (HEADs or a small query) that say whether the card changed. The
  card is fetched again when it did, when it is 24 hours old for a supplier
  without a probe, and on every refresh once the month it prices is over,
  until the next one is out. A fetch has 180 s in all; past that, or on a
  failure, the last good card keeps pricing and the next refresh tries
  again.
- **The card archive's card**, for an entry with the option on, on every
  refresh while the card in hand is over or a day unconfirmed: this month's
  file, then those of the months before it until one is there, or until a
  second answer is no file of the archive's.
- **The supplier's index values**, for an indexed contract, twice a day.
- **Atrias's calorific values**, once a day, only for an entry converting on
  its reception station, and only the months not held yet.
- **The excise law** on Justel (ejustice.just.fgov.be) and **FPS Finance's
  excise tariff** (eservices.minfin.fgov.be), once a day each, the protected
  customer's rate with the household's; a failure keeps what was read and
  waits six hours.
- **Fluvius's gas tariff sheet** of this year, once, for an entry billing a
  Flemish contract this year (an earlier one included): the data management
  fee a card may leave out. `bill_cost` reads those of its window's earlier
  years too. A failure waits six hours; a sheet that is listed and not
  fetched, or gives no fee, is logged as a warning.
- **Your operator's network sheet** of this year, once, for a custom entry
  taking its network from it, a withdrawn contract past its last card's
  year or a Belvus one (an earlier such contract of the year included), and
  for the ranking where it quotes a Belvus card of January to April:
  Fluvius's for your
  area, Brugel's, or the CWaPE's grid for ORES or RESA, the year before's
  standing in until the year's is published, and the CWaPE's listing again
  every six hours for a grid revised during the year. `bill_cost` and the
  price history backfill also read the earlier years they price. A failure
  waits six hours and is logged as a warning, a year no sheet is published
  for yet excepted while the year before's stands in; for a sheet published
  that gives no network it names its year and the earlier one standing in.
- **Past months' cards**, once each: a month read is kept for good, one no
  archive holds is asked again a day later, and at the next hourly tick
  where the card archive did not answer or not with a card. The card of the
  day you signed, or of the day supply started, is asked again at the next
  hourly tick where its supplier's site did not answer or served a page in
  its place. Mega's site answers with a page for every card it does not
  have, so there a page waits a day as well.
- **The card archive's VAT and law tables**, once a day each, for an entry
  with the card archive option on, and its network table too where a
  contract of the year takes its network from a sheet; a failure keeps what
  was read and waits six hours.
- **The gas meter**, from the recorder's statistics, on every refresh.

With *compare daily* on, every contract is ranked once a day, at a minute
derived from the entry id, so installations do not all fetch every supplier
at once. The refresh button and `be_gas_prices.refresh` fetch the card, the
index values and the calorific values now.

## The card archive

A daily workflow stores every card it parses in the shared
[be_price_cards](https://github.com/renaudallard/be_price_cards) repository
under `gas/`: the parsed card per supplier, contract, region and month, the
text the parse read, the PDF itself as a release asset, and each supplier's
index table. A card published as page images is read there with the OCR
engine, and the row says so; a card it cannot read whole is filed as
`[archive-cards] the OCR could not read a card`. A new version of the
engine or of a PDF reader reads the months it read again, from their kept
PDFs. A card no reader could read is kept as a PDF all the same and shown
on the coverage sheet with no JSON beside it, a past month's card the
supplier's archive serves and its reader refuses included, under its own
month.
The OCR reads a font only through the glyphs it
has learnt, and no Ecofix card it learnt from sets a bold 4, 7, 8, 9, Q, X,
Y or Z, which a gas formula set in bold would need; a card published as
page images still embeds the fonts of the text set over its picture, so
each run looks at the cards it stored and files `[archive-cards] a card
embeds glyphs the OCR library has not learnt` when one carries such a glyph,
naming the card to learn it from. An installation reads the archive for a
past month before the supplier's own archive, for the running month of a card
published as images, as a stand-in when it holds no card, one the supplier has
not confirmed for a day or one whose month is over, and for an earlier
contract's running month while that supplier cannot be reached and no card of
it is held. The request names the supplier, the contract, the region and the
month and nothing else; the option in the settings switches it off.

The workflow also writes the residential VAT rate the cards of each month
agree on, three suppliers or more stating one rate and none another. An
installation with the option on reads that table once a day, a request that
names nothing about it, and bills each month on its rate where a card states
none, along with the figures you typed from your contract. One with the
option off never contacts GitHub and bills on the last table it read, or 6%.

It also writes what the integration bills each month on from the law, the
excise of both slices, the protected customer's rate and the energy
contribution, read from FPS Finance's tariff and Justel as an installation
reads them, a dropped connection tried again. Neither keeps every month it
once gave, the tariff only the
quarters it still publishes and Justel only the wording in force, so a
month they no longer give keeps what was written, and a quarterly excise
notice the tariff gave is never replaced by the yearly step Justel prints.
An installation with the
option on reads that table once a day too, and bills it only for a month
its own reading of the tariff and the law does not give.

The archive keeps the running month and the thirty-six before it, as long
as a fixed contract runs on its signing card, and a product's newest card
whatever its age, so a withdrawn product keeps its last card however long
ago it was sold. A signing month older than
that is read from the supplier's own archive where it still holds it;
otherwise each month is priced on its own card rather than the one
signed for, unless you type the figures of your contract. An older card
whose network table can no longer be read still gives the price and fee
signed on it: a Flemish card from before the 2025 Fluvius merger, an Eneco,
Luminus or fixed Mega Walloon card of 2023 (Eneco's of January 2024 too), an
Engie Walloon card of November or December 2023 other than Empty House's, an
Eneco Flex card from April 2022 to March 2023, an
EnergyVision card from before February 2026, and an OCTA+ card from before
June 2026. A card an installation has read is kept in its store, the last
one it priced each month on included; an update reads it again where it is
still served and keeps the stored one where it is not, so this matters when
the entry is new or its signing date changes.

Bolt's own archive stops at December 2026: since 18 December 2026 its price
list links only the current cards, on a site that serves no earlier one.
From January 2027 a Bolt month is priced on its card while that card is
still the current one, and once Bolt has replaced it on the card archive's
row or, with the option off, on the card your installation read that month,
else on the current card. The archive files a variable card under every
month it was seen current in, so a month Bolt left the card of an earlier
month in force for has a row too, unless a card that does not read was
current in that month as well.

## Services

```yaml
service: be_gas_prices.refresh           # fetch the card, index and calorific values now
data:
  entry_id: 01H...                       # optional; every entry when left out

service: be_gas_prices.backfill_statistics
data:
  entry_id: 01H...                       # optional; required with clear
  start_date: "2026-01-01"               # optional; 1 January, or the contract start when the year counts from it; never before 1 January of last year
  clear: false                           # true deletes the price sensors' statistics in full before writing them

service: be_gas_prices.bill_cost         # what the meter's gas over closed days cost, priced here
data:
  entry_id: 01H...
  start: "2025-01-06"                    # the first day billed; never before 1 January two years back, nor the day the contract began
  end: "2025-12-16"                      # the last day billed, before today

service: be_gas_prices.energy_rate       # the energy price of each month, to project a bill with
data:
  entry_id: 01H...
  start: "2025-12-17"                    # a day in the first month; never before 1 January two years back, nor the day the contract began
  end: "2027-01-15"                      # a day in the last month, at most 14 months after this one
```

`backfill_statistics` also rewrites `current_year_cost`'s statistics over the
year's window, whatever the start date. `clear` leaves them alone: deleting
them would take the years before with them. A price sensor with an hour from
the start date on that is not written again is not cleared either but only
overwritten, since nothing would give that hour back, and the answer names it
(`not_cleared`): an hour of an earlier contract, or one in a month before the
window whose card is not read just now. Only an administrator can call it, as
with Home Assistant's own statistics actions; an automation can too.
The same holds for `refresh`, which fetches from the supplier every time it
is called; the button is there for everyone else.

`bill_cost` is there to hold a supplier's bill against: it only answers (tick
*Return response* under *Developer tools > Actions*) and changes nothing. The
days are billed as the year's cost bills them, each month on its own card, at
the volume the entry prices its tier and excise on now, and on the current
contract only. The answer has the cost VAT included, the kWh, each month's
energy, network, taxes and fixed costs, whether the meter's history covers
every day (`covered`, with `days_on_record`), the months billed on another
month's card, this month among them while its card is not out, and those whose energy price is not final yet. Covered means
every day of the bill and the one before it on record, with the last hour
before the first day and the last hour of the last day, and no day the
recorder started the meter's total over on: a meter away across either
end puts gas of days outside the bill on a day inside it, or the other way
round, and one that counts each day from zero loses the gas of the days it
was away. Where the card a fixed or indexed contract was signed on could not be
read just now, its site or the card archive not answering, or a page
answered in place of the signing day's card, every month is billed off its
own card meanwhile, or off the signing month's where only the signing day's
read failed: the month is named (`signing_month_not_read`) and the answer is
not covered. Where nobody holds that card, as for a contract older than the
archives, every month stays billed off its own card, a new customer's price:
the months are listed (`months_on_own_card`) and the answer is not covered,
unless you typed the figures of your contract, its yearly fee included. It
reads the meter's history, so only an administrator can call it.
The first day can be as early as 1 January two years back, so a yearly bill
can be priced until the next one comes; with the calorific values of a
reception station, which are read from January of last year, an older month is
refused for having no conversion factor.

`energy_rate` only answers as well. It gives each month's energy price in EUR
per kWh VAT included, the leg the contract is billed on, on the month's own
card and index as `bill_cost` prices it, without the network, levies or fixed
costs. A month the index has not reached yet takes the latest value published,
and a month after this one the card in hand; both are marked `provisional`
unless the price is fixed, and `stand_in_card` marks a past month priced on
the card in hand, or this month while the one in hand is still last month's
card, or already the next month's. A card without an end date, as Bolt's
variable ones, becomes this month's once the supplier is seen serving it this
month. Where the card the contract was signed on could not be read just now,
the month is named (`signing_month_not_read`) as `bill_cost` names it, and
where nobody holds that card and you did not type its price or formula, the
months are listed (`months_on_own_card`). The Eneco integration
calls it to project a yearly bill. Only an administrator can call it, since it
fetches the cards of the months asked.

## Diagnostics

**Settings, Devices & services, Belgian Gas Prices**, then the entry's menu,
**Download diagnostics**: the entry's settings, the last error, whether the
card was found unreadable, missing or read by OCR, how many fetches in a row
the supplier's site did not answer, the card as parsed, the
computed state (the price breakdown, fixed costs, index, conversion, tier,
consumption and costs), and the meter's coverage: the first day of history
read (a year and sixteen days back at most), how many of the rolling year's
365 days are on record against the 350 it needs, and the first of last
year's remaining days the year-end projection misses. The postcode, the gas
meter, the reception station, the meter the entry reads and the Eneco bill
sensor are redacted, so the file can be attached to an issue as it is.

## Troubleshooting

- **Repairs**: what needs you shows up under **Settings, System, Repairs**:
  a stale card (fixing it fetches the card again), a card that could not be
  read or is missing, one read from its image, a meter that cannot be read
  (the costs keep their last figures meanwhile), one that no longer exists,
  is disabled or left out of the recorder, or has no state class, so no more
  statistics (the costs stay unknown, or go on without gas), several
  gas meters on the Energy dashboard, a Home Assistant running without its
  recorder, whose history every cost is read from, and lines of the Eneco
  bill checked that are billed off the rates priced here.
- **Debug logging**: add this to `configuration.yaml` and restart, or turn
  on debug logging from the integration's page, which logs the same:

  ```yaml
  logger:
    default: warning
    logs:
      custom_components.be_gas_prices: debug
  ```

  A card that fails, and an error no parser expected, are logged as
  warnings without it; that error's traceback needs debug logging.
- **An issue report**: attach the diagnostics and, for a card that fails,
  the log lines of a refresh with debug logging on. A card that fails is
  worth a report only on the latest version, since a newer one may already
  read it, and only when no open issue covers it yet; its Repairs card says
  the same.

## Known limitations

- **The calorific value is per normal cubic metre.** The DSO also corrects the
  metered volume for the pressure and temperature at the meter, which the
  station value leaves out, so it counts more kWh than the bill: under 1% to
  about 4%, depending on the gas pressure at the meter. The factor printed on
  the bill includes that correction, which is why it is the default. It is a
  fixed figure, though, while a station's calorific value moves by about 0,3%
  in a typical month.
- **Welcome credits are not deducted.** Mega's first-year ristourne, OCTA+'s
  credit note after a year, Luminus's new-customer discounts and Frank's
  cashbacks are not read, so the running cost is the bill before them.
- **The fee owed for leaving early is read off the card, not the contract.**
  Eneco's cards up to December 2026 name no term, so the one its website gives
  is used: a year on a fixed product, six months on the others. Nothing is
  added for a contract without a start date, one left for the social tariff, or
  one left on 1 January, whose last bill is the year before's.
- **A Bolt gas contract needs Bolt's electricity too**, as its card says. The
  comparison ranks it like any other.
- **In the first days of January** a contract whose January card is not out
  is compared on its December card, last year's network tariffs included.
- **Baarle-Hertog outside Zondereigen** is on the Dutch network of Enexis,
  which is not priced. Its postcode resolves to Fluvius Kempen, which serves
  Zondereigen, and the setup warns about the rest.
- **Professional contracts are not offered.** Their cards are priced excluding
  VAT with business excise rates.
- **One network operator per entry, for every month.** A household whose
  commune changed operator is billed its earlier months on the new one:
  Zwijndrecht and Burcht (2070) moved from Fluvius Antwerpen to Fluvius
  Midden-Vlaanderen on 1 January 2026, so a price history drawn back into
  2025 there is 0,03 c EUR/kWh high on the small tier.
- **A card's figures are billed as printed** where no regulated figure
  replaces them, errors included. Known on the October 2026 cards:
  TotalEnergies and Elegant print transport as 0,17 c EUR/kWh against
  Fluxys's 0,16536; EBEM still prints Fluvius Kempen's 2025 small-tier term
  (2,12 c EUR/kWh against 2,27489); Bolt prints ORES's terms 0,091 c
  EUR/kWh low (4,198 and 2,115), RESA's mid tier as 2,259 for 2,529, and
  the Brussels levy of a small meter above 5 000 kWh as 12,54 EUR a year
  for 12,59. Ecofix prints the same ORES terms and RESA mid tier, ORES's
  T3 term as 1,548 for 1,639, and gives RESA ORES's mid-tier fixed term
  (140,93 for 122,05). The daily live check reports each of these as a
  notice while the card prints that figure, and as a failure if it prints
  another; the transport at two decimals it cannot tell from Fluxys's.
  On the cards of January 2027 Luminus prints Fluvius's proportional terms
  0,06 to 0,26 c EUR/kWh under Fluvius's own sheets, EnergyVision the
  transport as 0,148 for 0,172, Mega 2026's transport, 0,165, and 2026's
  Brussels levy (12,59 EUR a year for 12,97 on a small meter above 5 000
  kWh), Eneco
  ORES's terms about 3% low (4,52 for 4,66 c EUR/kWh), OCTA+ every operator's
  2026 terms and 2026's transport, and Bolt RESA's and Sibelga's 2026 terms
  and, on the first copy of Variable Online's Flemish card, 2026's
  transport: the live check reports those as notices too, and as failures on
  a card for February or later.
  Past cards bill their months the same way,
  and their errors are in the provider notes: Trevion's January 2026 card
  prints the 2025 Fluvius table, Engie's prints RESA's mid tier as 2,259,
  and RESA rows of Luminus, Engie, Eneco, Mega and TotalEnergies in 2025 and
  January 2026, of EnergyVision in February, May and June 2026, and of
  Luminus, Mega and TotalEnergies in January 2027, add the supplement CWaPE sets only for networks
  fed by trucked gas, 0,6155 c EUR/kWh. A distribution tier that is not
  cheaper per kWh than the one below it is a figure in the wrong cell and is
  dropped with those above it instead, so a household on them gets a pricing
  error rather than a wrong bill.

## Development

```bash
pip install -r requirements-dev.txt -c https://raw.githubusercontent.com/home-assistant/core/2026.2.3/homeassistant/package_constraints.txt
scripts/install_requirements.sh newest
ruff check .
ruff format --check .
mypy --strict --cache-dir .mypy_cache_strict custom_components/be_gas_prices
mypy --cache-dir .mypy_cache_all tests/ scripts/
pytest tests/
```

`requirements-dev.txt` pins the test harness only. The integration's own
requirements are installed from the manifest as Home Assistant installs
them, the newest it allows, and CI runs the suite again on their floor
(`scripts/install_requirements.sh floor`) and on a current Home Assistant
release. `scripts/gate.sh` runs all of
these at once against a snapshot of HEAD, both ends included, which is what
to use before a push.

See [docs/](docs/) for the internals.

## License

BSD 2-Clause. See [LICENSE](./LICENSE).
