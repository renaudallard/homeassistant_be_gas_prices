# The provider framework

How a supplier module plugs in, and the shared pieces it builds on. Read
[architecture.md](architecture.md) first; the reference implementation is
`providers/engie.py` with `tests/test_engie.py`.

## The protocol

A supplier module exposes `EXTRACTOR: SupplierExtractor` (`providers/base.py`):

| Field | What it is |
| --- | --- |
| `id`, `label` | The registry id and the name the setup flow shows. |
| `contracts` | `Contract(id, label, kind, regions, professional, withdrawn, withdrawn_regions, unranked, earlier_network_cards)` for each product sold, and each one withdrawn while households may still be on it. `regions` is where the product is actually published. `withdrawn` is the first day it was no longer sold: the setup offers it marked †, the comparisons and the daily card walk leave it out, the archive's backfill still mirrors its months, and an entry naming one fetches nothing and keeps pricing on the last card it holds, from its store, else the card of the last month it was sold, from the card archive or `fetch_for_month`, under a `contract_withdrawn` Repairs card. `unranked` names the regions where its cards are published but few households can sign on it: the ranking and the best saving leave it out there, nothing else changes. |
| `fetch(session, contract, region)` | The current card as a `SupplierSnapshot`. Raises `ExtractorError` on anything mandatory it cannot read; never defaults a missing figure to zero. |
| `probe(session, contract, region)` | Optional. A cheap freshness key; the same key means the card is unchanged. |
| `fetch_for_month(session, contract, region, month)` | Optional. The card published for a past month, None where the supplier serves none, `ExtractorError` only on a failure that may recover (`is_transient_fetch_error`). Refuses a card that names another month. A card in force until the next one (Bolt's variable cards, `valid_until` None) is labelled with the month asked. Uses Home Assistant's clock. `_validity.month_card` does all but the lookup. |
| `fetch_on_day(session, contract, region, day)` | Optional. The card in force on one day, for a supplier that reissues a card within its month: the signing card of a household that names the day it signed, or the day supply started. None where a month has one card, the default, and wherever `fetch_for_month` would give None but for a failure that may pass, which raises: a transient one, or a web page answered at the card's own PDF address, so the day is asked again at the next tick and named not read. `_validity.day_card` does all but the lookup. A supplier that answers a page for good where it has no card must not let that reach `day_card`: the day would be asked every hour. Bolt, Elegant, EnergyVision, Mega and OCTA+ give one. |
| `fetch_index(session)` | Optional. The supplier's own index publication as `{index name: {"YYYY-MM": EUR/MWh}}`. |
| `discover(session)` | Optional. The products the supplier lists as sold today, a registered contract by its id and anything else by an id naming it, which the live check holds against `contracts`. Frank, Eneco, Mega and OCTA+ give one, read off the page that links their cards. |
| `deprecated_until` | A supplier leaving the market: no longer offered or compared, and no longer checked by the live check after that day. |
| `sweep_cost_s` | Roughly what one card costs to fetch and parse, for the comparison's scheduling. |
| `images_only` | The supplier publishes its cards as page images, which only the card archive's reading prices: the flow requires the archive, and an entry without it stops at setup. |

Each module also has a pure `parse_snapshot(contract, region, text, ...)`
that the tests call on a fixture's text.

Every caller awaits `fetch`, `fetch_for_month` and `fetch_index` through
`_pdf.guarded`, which turns any other exception into an `ExtractorError`
naming its class, its message cut at 500 characters and logged as a warning,
its traceback at debug, so a parser bug fails like a card the parser refuses
and the held card keeps pricing.

## The snapshot

`SupplierSnapshot` holds:

- `energy`: `FixedRates(price, yearly_fixed_fee)`,
  `VariableRates(price, yearly_fixed_fee, formula)` or
  `IndexedRates(factor, base, index, price, yearly_fixed_fee, formula,
  settled, period)`. All EUR/kWh with the index in EUR/MWh.
- `dsos`: `{dso key: DsoOverlay(tiers, transport, metering_per_year)}`, the
  tiers keyed `t1`, `t2` and where printed `t3`, each
  `DsoTier(fixed_per_year, proportional)`.
- `taxes`: `TaxOverlay(excise_bands, energy_contribution, connection_fee,
  osp_by_caliber, vat_rate, card_vat_rate)`.
- `publication_label` ("YYYY-MM", the card's month), `valid_until` (the last
  day of it, or None for a card in force until the supplier replaces it, as
  Bolt's variable cards are) and `source_url`.
- `fee_waived_months`: the months from its start a contract signed on the
  card pays no supplier fee for, 0 for most cards; the energy leg's
  `yearly_fixed_fee` is the fee billed after them. Frank's November 2026 JN
  card waives twelve.
- `minimum_fee`: what a contract signed on the card owes of its yearly fee
  when it is left early (`MinimumFee`), None on a card billing it by the
  day. A parser passes the card's text to `_minimum_fee.minimum_fee`
  ([the pricing model](pricing-model.md#the-fee-of-a-contract-left-early)).

## Conventions

- Figures as the card prints them, converted to EUR. A residential card is VAT
  inclusive (`vat_rate` 0.0); a formula printed excluding VAT is grossed up by
  the card's own printed rate, or the residential 6 % where the card prints
  none (Energy Together, Bolt, energie.be, OCTA+), naming the fields it
  grossed in `IndexedRates.vat_grossed` for the month billed to move onto
  its own rate, and one already carrying "x 1,06" is not grossed again.
- `IndexedRates.price` is the card's figure at the last known index where it
  prints one, else its printed estimate. `index` names the supplier's own
  series, the key of its `fetch_index` table.
- Levies are read as printed, stale or not: the law's figures for the
  delivery month are applied later (`_resolve.resolve_for_delivery`). A
  single excise rate too high for gas (EnergyVision's Walloon fixed card
  prints the electricity one) is not read at all: the card holds no gas
  excise, and its months are priced on the law's alone.
- A card from the wrong product (Luminus serves another product's gas card
  for an electricity-only slug) is refused on the product name it prints.

## Shared readers

| Module | Helpers |
| --- | --- |
| `_pdf.py` | HTTP and PDF: `fetch_text`, `fetch_pdf_text` (pypdf), `fetch_pdf_text_layout` (pdfplumber), `fetch_pdf_rendered` for an extractor's own render, `render_pdf` for bytes obtained otherwise, `render_in_thread`, which runs a render in a worker thread with what pypdf logs about the card (an undecodable ToUnicode entry on energie.be's November 2026 cards, its fontTools advice on Engie's) sent to the debug log, and in that thread only, so another integration's pypdf reads log as before, `parse_json`, `MONTH_NAMES` and `NL_MONTHS`, the transient-error taxonomy, `checked_request`, which every request goes through, and the body readers `read_capped` and `read_text_capped` (see Fetching below), the per-walk text memo and the render hook the card archive listens on. |
| `_messages.py` | How a message quotes what a server chose: `shown_text`, cut and with half a surrogate pair shown as "?", `shown_url`, percent-encoded as well, and `error_text` for an exception. |
| `_pdf_render.py` | Turning a card's bytes into text: `extract_pdf_text` (pypdf), `extract_pdf_text_layout` (pdfplumber), `extract_pdf_text_rows` (pdfplumber's words in rows, for OCTA+'s older template), `pdfplumber_text` for an extractor's own render, `word_rows` and `word_centre` for one working from pdfplumber's words, and the text-layer check (`CardNotReadableError`). pypdf is held to `bounded_pypdf` from opening the file, pdfplumber to `bounded_pdfminer`, and each page is let go of once read. The card archive stamps every stored text with a digest of this module and the three bound modules (`scripts/card_texts.py`), so only a change to them renders the kept cards again. |
| `_pdf_bound.py` | What a card's streams may decode to, the file itself for each search and each copy pypdf makes of the whole of it, each rebuild of its cross-reference table and the entries a table declares included, how many pages it may have, what a reader may parse of it, the blanks pypdf passes over a byte at a time, the entries of a cross-reference stream, what it reads again of an object stream and what an array or a dictionary holds at each reference to it included, build of its fonts and make of its text, how many steps pdfminer may take, how long a token or line it may gather and what it may lay out and hold of it, and how many lines pypdf may read backwards, counted as each reader reads the card. Past any of them the card is refused as an `ExtractorError`: the readers run in a worker thread the fetch budget cannot stop, and before these a 1,3 kB card grew pdfplumber to 1,46 GB and 31,7 kB of operands held pypdf 188 s. The module and its two companions are the electricity integration's, and with both integrations installed the two read through one set of wrappers. The card archive's render stamp covers it, as a bound decides whether a card is read at all, so a change here renders every kept card again. |
| `_pdf_bound_pypdf.py` | The wrappers holding pypdf to that bound while a card is read (`bounded_pypdf`): what it decodes, or fails to at each draw, parses, passes over a byte at a time and reads again, the copies it makes of the whole file, its rebuilds of the file's table and the entries a table declares, the fonts it loads and builds and the text it makes. |
| `_pdf_bound_pdfminer.py` | The wrappers holding pdfminer to that bound while a card is read (`bounded_pdfminer`), what it may hold at once reading the file and laying a page out, every parser's stack shown as nothing where pdfminer formats it at each keyword, how many of its own CMaps it may load, and how many names and keywords it may make for a card, which it keeps for the read alone. |
| `_parse.py` | `to_float` (comma or dot decimals, thousands dots beside a comma; anything else `float()` reads, such as "inf", "nan", "1e3" or "1_000", and a figure too long to be finite are refused), `finite_number` (a JSON number as a finite float, or None), `split_row` and `table_row` (a table row by fuzzy label, cells read from the right so a label like "TECTEO - RESA" keeps its dash; `table_rows` and `matching_row` are its two halves, for a caller looking up several labels in one table, such as `read_dsos`, to split the text once, and a row is likened to a label in full only where the cheap upper bounds of the likeness let it beat the best row so far), `fold_accents`, `month_date` (the month a card names, an `ExtractorError` when the figures are no month, such as a year 0000), `require_contract`, `html_rows` and `html_cells` for an HTML table, `stated_unit` (the unit a card states for a figure, in a heading within a reach ahead of it or in the words behind it) and `formula_gives` (whether a formula gives back the price printed beside it at the index the card prints), with which a reader holds a figure to the unit its cards have always stated and refuses a card stating another, and the readers that keep remote text in time linear in its length: `strip_tags`; `sub_closed`, which substitutes a pattern running from an opening to its closing only up to the last closing; `elements`, each element from its opening to its closing; `in_tag`, an opening and the first target after it before its tag ends, or before another end it is given; `search_once_per_line`, a pattern tried after the first of its starts on each line only; and two pieces of pattern, `LINE_BREAK`, a line break with the blank lines around it taken whole, and `NUMBER_START`, which searches for a figure where a number starts. |
| `_network.py` | `read_dsos(text, labels, columns, ...)` with the column roles named in the card's header order, collapsing ORES's five sub-area rows (which must agree) and dropping a tier that is not degressive with those above it (a figure in the wrong cell), `require_region`, `signing_dsos` with `FLUVIUS_MERGED` for a card from before a supplier's current table layout (its energy leg alone, no DSO row), `excise_bands`, `osp_table` for the Brussels levy amounts in row order. Shared label maps for the Fluvius and ORES rows. |
| `_minimum_fee.py` | `minimum_fee(text)`: the clause on leaving early, one pattern per wording. |
| `_validity.py` | `end_of_month`; for `fetch_for_month`, `future_month` (Home Assistant's clock) and `month_card`, which wraps the month's load: a transient failure raises, any other failure or a card naming another month is None; for `fetch_on_day`, `day_card`, the same but a failure that may pass (`passing_failure`: transient, or a page at the card's PDF address) raises; `made_by`, an upload's day in Belgium. |
| `_resolve.py` | Per household and delivery month: `tier_for`, `effective_excise`, `resolve_for_delivery`, `brussels_levy`. |

## Fetching (providers/_pdf.py)

Every request goes through `checked_request`, the card archive's and
Atrias's included. It asks an address only over https and on a public host:
an IP literal in a private, loopback, link-local, shared, reserved or
multicast range, an IPv4 address written as IPv6, or a localhost name is
refused before any connection is made, and so is an address carrying a user
or a password, which aiohttp would send as an Authorization header, or a host
holding a control character, which the resolver reads only up to a NUL. It
follows redirects itself, five in a row at most (`MAX_REDIRECTS`: none of
the 200 addresses read on 6 November 2026 took more than one), and holds
each target to the same rules before asking it, the target going to the
debug log only. A target may be on another site: TotalEnergies and
energie.be serve their index publications from another host. The timeout
covers the whole exchange, redirects included.

A link read off a page is kept to the site it belongs to (`on_site`): Dots's
on www.dotsenergy.be, Brusol's card on www.brusol.be, EnergyVision's
parameter document on www.energyvision.be, energie.be's cards on its storage
account. A link to another host is passed over like a missing one.

`read_capped` and `read_text_capped` hold a body to a cap as it streams: 64 MiB
for a card or a workbook (`MAX_RESPONSE_BYTES`), 8 MiB for a page or a document
read as text (`MAX_TEXT_BYTES`), less where the caller sizes its own (`limit`):
the card archive's rows and tables, energie.be's endpoints and Atrias's
answers, each sized from what it is today. 1 MiB (`MAX_LISTING_BYTES`) is the
cap of the listings whose reader does most work for each link, heading or name:
Energy Together's products and their history, Brusol's page, EnergyVision's
index page, Trevion's listing and OCTA+'s archive list. 8 MiB of nothing but
those took them 3 to 8 s on a Raspberry Pi, and 1 MiB takes about 1 s; the
largest of them, Trevion's, was 247 kB in October 2026. The pages Engie, Frank
and Mega publish their indices on, up to 675 kB on 2 January 2027, are held to
2 MiB (`MAX_INDEX_PAGE_BYTES`): rows without a figure took their readers 4 s at
8 MiB, and 0,7 to 1,3 s at 2 MiB. Text is parsed on the event loop, and a
worker thread would not shorten the stall, since json.loads holds the GIL: the
cap is what bounds it. A body nested deeper than the decoder's stack, 100 kB of
opening brackets, makes it raise RecursionError, which is no ValueError:
`parse_json`, Elegant's tRPC reader, the card archive's row reader and Atrias's
folder list catch it with the decode errors, and none quotes the body.

`read_text_capped` decodes a text in the charset it declares only when that
is UTF-8, Latin-1, Windows-1252 or ASCII, and as UTF-8 otherwise: the decode
runs on the event loop, and a codec such as punycode takes seconds on a few
hundred kB. The charset is read off the header's first 256 characters here
and not through `resp.charset`, which raises on some headers and takes
seconds on others.

A web page without a single address in it (`_links_nowhere`: no `href`, `src`
or refresh `url` but fragments and inline data) is not taken for the page
asked for, since a firewall can send its bot check under a success status.
`fetch_text` raises it as a network error, so it is asked again and never
read as a listing that names no card. On 24 December 2026 the sites of
Sparki, Trevion and the CWaPE sent such a check to each of the 8 GitHub
machines at Amazon that asked and to none of the 22 at Microsoft, while the
44 web pages the integration reads held 35 addresses or more each. A page
that links anywhere, as one telling that the supplier moved does, or a bot
check that loads a script, is its reader's to refuse; one that links nowhere
counts as an outage for as long as it stands. The message tells a page that
only reloads itself (`location.reload(` or a meta refresh), as each bot check
seen did, from one that turned the reader away (`TURNED_AWAY`), which the live
check files. A web page at a card's own address stays a missing card: Mega and
TotalEnergies answer one for a card they do not have.

What a card's address served, a PDF, an object store's error document or a
web page, is told on the event loop as well, from the payload's first
kilobyte past a BOM and blank space (`_HEAD_BYTES`): a pattern that skipped
64 MiB of blanks took seconds to give up on them.

A fetch error names its address through `shown_url`, percent-encoded where
a URL may not hold the character and cut at 500 characters, and never quotes
what a server sent: a payload that is no card is called a web page or named
by its size, its first bytes going to the debug log. An aiohttp error is
named by its class (`error_text`): a `ClientResponseError`,
`TooManyRedirects` among them, with its status (`ClientResponseError 400`,
a status of 0 left out), since on an answer aiohttp could not parse it
quotes the offending status line, header or chunk, and a
`ServerDisconnectedError` alone, since a server that hangs up inside its
header block leaves the reason phrase and headers parsed so far in it, and
a `ClientPayloadError` alone, which aiohttp's parser without its C
extensions writes with the chunk of a body it could not parse. The text of
any other is cut at 500 characters. An error reaches last_error,
the Repairs cards and the
diagnostics, and last_error is cut at 500 characters where it is stored
(`shown_text`), whatever a parser's message quotes of the card. A reader's
message is the reader's to word, and can quote a row, a line or a cell as
long as the source makes it, so every warning that logs one cuts it the same
way: the index values and the calorific values not refreshed, an earlier
contract not priced, a probe that failed (its traceback at debug), and the
excise law, the excise tariff, Fluvius's sheets and the CWaPE's grids and
listing not read. A CWaPE grid's address, which is the listing's own text,
is logged through `shown_url`, and an error of the excise tariff quotes no
more than the first 500 characters of a cell.

## A card that moved (providers/_moved.py)

`EXTRACTORS` wraps the `fetch` of Elegant, Engie and Dots
(`with_moved_fallbacks`). When the usual address answers that it has no card
(`is_missing_card_error`: a 404 or 410, or a web page in its place), when its
listing names none (`CardNotListedError`, which Elegant raises when its
listing links other gas cards and none for the product), or with a card of a month
before the running one, the wrapper asks the supplier's own pages for the
product's card of the running month (`FALLBACKS`: Elegant's listing by the
archive key, Engie's prices pages by family, rate and region, Dots's product
page) and reads each address with the module's `_read`, the read step its
`fetch` uses. The first card whose `valid_until` is the running month's end is
kept and the address logged; with none the usual answer stands, the error or
the older card, and a search that fails is one that found none, whatever it
raised: a page that cannot be read, or one with a link `urljoin` refuses, goes
to the debug log. A parse error or a network failure at the usual address is
no sign of a move and is never searched for. An Engie sibling under the same
family code is offered by the candidates but marked, and the wrapper skips it.

A search runs on the event loop over a page of up to 8 MiB, so it does
little per link. Of Dots's page only the links that spell a card's address
are joined to the page's, and the names Elegant's listing gives are compared
with the product's, each link or name once and the first hundred of a page
at most (`_MAX_LISTED`: Dots's page linked its card twice and Elegant's
listing named six cards in November 2026). Entities are decoded in a link or
a name that is kept, not in the page: joining 600 000 links took over a
minute, and decoding 8 MiB of entities seconds.

Luminus, Belvus and EnergyVision are not wrapped. Luminus's `fetch` reads its
archive's card of the running month when the usual address has none,
Belvus's reads both pages that list its cards, and EnergyVision's asks every
folder its listing's script asks, newest upload first, where its card page
linked the first edition of a card a corrected upload had replaced in
November 2026.

The wrapper keeps the module's own `fetch` as `__wrapped__`, with its name
and module (`functools.wraps`): the live check asks
`inspect.unwrap(ex.fetch)`, so it keeps failing at the usual address until
the extractor reads the card there, and counts each supplier's figures once
by its module. `scripts/card_finder.py` reports from the same candidates
where the card went, the marked ones included. The card archive reads the
registry, so it files a moved card at the month it names. Its replay of a
stored row asks the supplier's own `fetch`, like the live check: a row filed
from a moved card is kept as it was and reported as not replayable.

## Tests

Real cards only, under `tests/fixtures/<supplier>/`. A provider's tests pin
the figures read off the card per region and product kind, one full DSO row
per region, the levies, and the formula check: the formula at the index value
the card names reproduces its printed price. Where a card or an index
publication states the unit of a figure read, a test restates it on the real
text, figure and unit together, and the reader has to refuse it.
`fetch_for_month` and
`fetch_index` are tested offline with the fetch helpers mocked and the clock
frozen.
