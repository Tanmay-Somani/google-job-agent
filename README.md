# Job Board Scraper

Scrapes AI-engineering job listings from **India-only** public sources, then
writes **one CSV per site** plus a **combined Excel workbook** with precise,
pinpoint timestamps and a **new-this-run delta** against the previous run.

```
python main.py
```

---

## The only thing you normally edit

Everything you want to search lives in one CSV: **`data/search_terms.csv`**.

```
TITLE,India,Bangalore,Bengaluru,Hyderabad,Pune,Chennai,Indore
AI,1,1,1,1,1,1,1
ML,1,1,1,1,1,1,1
Machine Learning,1,1,1,1,1,1,1
Artificial Intelligence,1,1,1,1,1,1,1
Deep Learning,1,1,1,1,1,1,1
Generative AI,1,1,1,1,1,1,1
GenAI,1,1,1,1,1,1,1
LLM,1,1,1,1,1,1,1
NLP,1,1,1,1,1,1,1
Natural Language,1,1,1,1,1,1,1
Computer Vision,1,1,1,1,1,1,1
MLOps,1,1,1,1,1,1,1
LLMOps,1,1,1,1,1,1,1
Prompt Engineer,1,1,1,1,1,1,1
AI Product Manager,1,1,1,1,1,1,1
Applied Scientist,1,1,1,1,1,1,1
Research Scientist,1,1,1,1,1,1,1
Research Engineer,1,1,1,1,1,1,1
Researcher,1,1,1,1,1,1,1
Data Scientist,1,1,1,1,1,1,1
Data Science,1,1,1,1,1,1,1
Data Analyst,1,1,1,1,1,1,1
Data Analytics,1,1,1,1,1,1,1
Data Engineer,1,1,1,1,1,1,1
Analytics Engineer,1,1,1,1,1,1,1
Business Intelligence,1,1,1,1,1,1,1
Decision Scientist,1,1,1,1,1,1,1
Business Analyst,1,1,1,1,1,1,1
Market Research Analyst,1,1,1,1,1,1,1
Research Analyst,1,1,1,1,1,1,1
Venture Capital Analyst,1,1,1,1,1,1,1
VC Analyst,1,1,1,1,1,1,1
Forward Deployed Engineer,1,1,1,1,1,1,1
Solutions Architect,1,1,1,1,1,1,1
```

- **Rows** are title keywords, **columns** are location keywords.
- A cell of `1` (or `x` / `yes` / `true`) enables that combination, `0` disables it.
- Edit the CSV, run `python main.py`, done. **No arguments needed.**

A title row that is all zeros is skipped. A location column that is all zeros is
skipped. Adding a row or a column works immediately - no code change.

Title matching is relaxed: a keyword also matches when it runs into the next
word, so `AI Engineer` matches `AI Engineering Manager`. Location matching
stays strict on word boundaries, so `India` never matches `Indiana`.

The bare keywords `AI` and `ML` are treated as **weak**: they only count when
the title also names a technical role (`Engineer`, `Developer`, `Scientist`,
`Analyst`, `Data`, `Platform`, `Agent Development`, ...), so `AI Engineer` and
`AI/ML` still match while `AI Video Editor`, `AI Content Creator` and
`AI Trainer` do not. Non-technical titles (content, marketing, SEO, video,
business development, design, admin, trainer) are excluded outright.

**Output is India-only by default.** Before the matrix is consulted, a row must
*prove* it is in India: an `India` country/city, an Indian city name
(`Bengaluru`, `Pune`, ...), `India` in the location string, or an `IN` country
hint. US, Canada and global-remote rows (`Remote, Global`, `Remote - Canada`,
`New York, US Remote`) are dropped, even though they would otherwise match a
location keyword. Set `INDIA_ONLY=0` (or pass `--no-india-only`) to restore the
old behaviour. The counts appear as `US roles` and `Non-India` in the results
table.

**Opt-in: US visa-friendly roles.** Set `US_VISA_FRIENDLY=1` (or pass
`--us-visa-friendly`) while India-only mode is on to also keep US postings whose
text signals sponsorship support - `visa sponsorship`, `H-1B`, `OPT`, `CPT`,
`STEM OPT`, `F-1`, "willing to sponsor", and similar phrases. An explicit
refusal wins over any positive signal, so "no sponsorship", "US citizens only",
or a security-clearance requirement still drops the row. Hedged or reserved
wording also counts as a refusal - "unable to sponsor", "sponsorship is not
guaranteed", "we sponsor visas but not for every role" - and a positive signal
that only appears inside an equal-opportunity boilerplate paragraph is ignored.
These roles are tagged
`US (visa-friendly)` in the location column and the per-site stats show
`visa_friendly_us`. The check is a text heuristic, not a guarantee: always read
the posting's own sponsorship terms before applying.

The script creates this file with every cell enabled the first time it runs, and
prints the active matrix at the start of every run.

## Layout

```
main.py            the scraper
scoring.py         0-100 job fit score (skills, level, date penalty, India city, apply link)
README.md          this file
TODO.md            what is done and what is next
requirements.txt
.env               optional local overrides (git-ignored)
tests/
  test_parsers.py    offline tests for the parsing and filtering rules
  test_sources.py    offline tests for the ATS/feed/India-board adapters,
                     India-only filtering and the seen-jobs delta store
  test_phase1.py     offline tests for the board registry / HTTP cache
  test_board_health.py  offline tests for board outcome tracking / --check-boards
  test_growth.py     offline tests for the company registry, discovery and telemetry

data/              state the script reads and writes (safe to delete, it rebuilds)
  search_terms.csv    <- the search matrix you edit
  boards.csv          cached job board list (readable export of the board registry)
  companies.txt       optional company-name seeds for discovery (one per line)
  seeds/*.csv         seed board packs, merged with boards.csv on every run
  state.db            board registry, HTTP cache, company registry, board
                      candidates, source telemetry and seen-jobs history
  quarantine/         dead boards removed during an audit (not scraped, kept for restore)
  run_history.json    durations of previous runs (used for the ETA estimate)
  raw_cache/          raw board responses, replayed for 6h (see below)

out/results/       the results
  greenhouse.csv     one row per job
  lever.csv
  ashby.csv
  workday.csv
  smartrecruiters.csv
  workable.csv
  recruitee.csv
  teamtailor.csv
  breezy.csv
  jibe.csv           Jibe career sites (custom-domain boards)
  binary.csv         Binary (binary.so) career pages
  remotive.csv       remote-job feeds
  remoteok.csv
  arbeitnow.csv
  weworkremotely.csv
  himalayas.csv
  internshala.csv    Internshala keyword listings (India only)
  hirist.csv         Hirist keyword listings (India only)
  cutshort.csv       Cutshort category listings (India only)
  jobfound.csv
  jobs.xlsx          Run Info + Summary + one sheet per site + All Jobs + New This Run + Companies & Contacts
  new_jobs-<YYYYMMDD-HHMMSS>.csv        only the rows not seen in the previous run
  apply_list-<YYYYMMDD-HHMMSS>.csv     compact apply-first list (only rows with an apply link)
  top10_today.csv                       the 10 highest-scoring apply-ready jobs, refreshed each run
  board_health.csv                      only with --check-boards: SITE / BOARD / STATUS / ERROR
  source_yield.csv                      per run / site / board / query yield and cost
  company_contacts_template.csv         only with --contacts-template; evidence-aware columns
  company_contacts.csv                  imported/exported contacts; manual rows win over evidence
  validation_report.txt  pass / warn / fail checks on the rows that were written
```

## Freshness: 14 days for boards

After scraping, any posting dated more than `MAX_AGE_DAYS` days ago (default
**14**) is dropped. Postings with no date are kept, since they cannot be
judged. The dropped count appears as `Too old` in the results table. Set
`MAX_AGE_DAYS=0` to disable the age filter entirely.

## What it scrapes

| Site key  | Source | Endpoint |
|-----------|--------|----------|
| `greenhouse` | Greenhouse job boards | `boards-api.greenhouse.io/v1/boards/{board}/jobs` |
| `lever` | Lever job boards | `api.lever.co/v0/postings/{board}` |
| `ashby` | Ashby job boards | `api.ashbyhq.com/posting-api/job-board/{board}` |
| `workday` | Workday careers portals | `{tenant}.wd*.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs` |
| `smartrecruiters` | SmartRecruiters boards | `api.smartrecruiters.com/v1/companies/{board}/postings` |
| `workable` | Workable boards | `apply.workable.com/api/v1/widget/accounts/{board}` |
| `recruitee` | Recruitee boards | `{board}.recruitee.com/api/offers/` |
| `teamtailor` | Teamtailor boards | `{board}.teamtailor.com/jobs.json` |
| `breezy` | Breezy HR boards | `{board}.breezy.hr/json` |
| `jibe` | Jibe career sites (custom domains, e.g. `jobs.keysight.com`) | `{host}/api/jobs?limit=100&page=N` |
| `binary` | Binary (binary.so) career pages | `binary.so/{handle}` (Next.js RSC payload) |
| `remotive` | Remotive remote feed | `remotive.com/api/remote-jobs` |
| `remoteok` | Remote OK feed | `remoteok.com/api` |
| `arbeitnow` | Arbeitnow feed | `arbeitnow.com/api/job-board-api` |
| `weworkremotely` | We Work Remotely RSS | `weworkremotely.com/remote-jobs.rss` |
| `himalayas` | Himalayas RSS | `himalayas.app/jobs/rss` |
| `internshala` | Internshala keyword listings (HTML) | `internshala.com/jobs/keywords-{term}` |
| `hirist` | Hirist keyword listings (JSON) | `gladiator.hirist.tech/job/search?query={term}` |
| `cutshort` | Cutshort category listings (Next.js SSR) | `cutshort.io/jobs/{category}` |
| `jobfound` | jobfound.org's aggregated Atom feed | `jobfound.org/feeds/jobs` |

All are public, unauthenticated endpoints - no company ATS account needed.
The ATS adapters are fed from the same seed list / board cache as Greenhouse,
so a company that uses SmartRecruiters, Workable, Recruitee, Teamtailor or
Breezy is scraped the same way.

### Jibe career sites

Many enterprises put a **Jibe** front-end (now part of iCIMS) on a custom
career domain such as `jobs.keysight.com`. These are not Greenhouse/Lever
boards, but Jibe exposes the whole listing as public JSON at
`https://{host}/api/jobs?limit=100&page=N`, including the employer's own
`apply_url`. The board key is the host, so add a row to a seed pack:

```csv
site,board
jibe,jobs.keysight.com
```

Only the first `MAX_JIBE_JOBS` rows are read from one host. With `INDIA_ONLY=1`
(the default) the request asks Jibe for `country=India` first, so the cap cannot
cut Indian roles off a large global board; if a tenant ignores that filter the
adapter falls back to the plain listing. A Jibe site on a sub-path rather than a
dedicated host is not supported.

### Binary career pages

**Binary** (`binary.so`, backed by `apply.so`) is an ATS used by AI startups.
Each workspace has a public page at `https://binary.so/{handle}` and every open
role is a form at `https://binary.so/{id}`. The page is a Next.js app that
embeds its data in the React Server Components payload, so the adapter parses
that instead of calling an internal API:

```csv
site,board
binary,potpie-ai
```

The verified live handles ship in `data/seeds/binary.csv` (`binary`,
`potpie-ai`, `sundial`, `leap`, `lossfunk`). The listing already carries the
title, location and created date; the per-form page adds the published date and
the description, capped by `MAX_BINARY_DETAILS` (default **20**). Forms whose
status is `CLOSED`, `ARCHIVED` or `DRAFT` are skipped.

An unknown handle returns HTTP **200** with a generic page rather than a 404, so
the adapter treats a page without `initialData` as an error. That makes
`--check-boards` report the board as dead (and disable it) even though the
status code looked healthy.

### Remote-job feeds

`remotive`, `remoteok`, `arbeitnow`, `weworkremotely` and `himalayas` are
single-request JSON/RSS feeds with no board slug. They use the pseudo-board
`feed` and are capped by `MAX_FEED_JOBS`. The India-only gate runs on their
locations, so a feed entry that does not name India is dropped - the feeds are
mostly non-India and will usually contribute zero kept rows.

### Internshala

Internshala has no public JSON API, so the adapter reads its **server-rendered
keyword listing pages** (`/jobs/keywords-<term>`, one per title, capped by
`MAX_INTERNSHALA_QUERIES`). It never uses query strings: `robots.txt` disallows
`/*?*`, so pagination is deliberately not followed. The `/jobs/keywords-*` page
contains both jobs and internships, and each card is parsed for title, company,
city, stipend/salary, skills and its relative posted chip. Every row is tagged
`IN`, so the India-only gate accepts it. The adapter needs `beautifulsoup4`.

### India-specific boards (Tier 2)

`hirist` and `cutshort` are India-only platforms, so every row is
tagged `IN` and the strict India-only gate accepts it. They use the pseudo-board
`feed` and are fetched once per run.

- **Hirist** is queried per title keyword, 4 pages x 30 rows each, capped by
  `MAX_HIRIST_QUERIES`. The adapter keeps company, city, experience band, skills
  and salary in the description and uses `createdTimeMs` for the posted date.
- **Cutshort** has no query API, but each category page is server-rendered with
  its jobs embedded in the Next.js `__NEXT_DATA__` payload. The adapter maps the
  configured titles to verified category slugs (AI, ML, data science, data
  analytics, deep learning, Python, backend, ...) and fetches the first
  `MAX_CUTSHORT_PAGES` unique pages (50 jobs each). No browser is needed.

Naukri and Foundit are **not** included: Naukri's `jobapi` returns a reCAPTCHA
challenge without a browser session, and Foundit's JSON endpoint lives under
`/middleware/`, which its `robots.txt` disallows.

### jobfound.org

jobfound aggregates postings from company career pages and other job boards, then
links every entry straight to the **employer's own** apply URL. The script reads
its public Atom feed (`https://jobfound.org/feeds/jobs`, the 200 most recent
entries) with `xml.etree.ElementTree`, so there is one request, no HTML scraping
and no browser. Location, job type and experience come from the feed's
`<category>` tags; `LOCATION (RAW)` is built from the `location:*` tags, which is
why `Remote` / `Global Remote` entries match the `Remote` column of the search
matrix. Because the feed only tags the country, the city is taken from
jobfound's own URL slug (`...-bengaluru-india-8-november-2026`) as a hint, so
`CITY` is still filled in. The feed's referral tags (`source=jobfound.org`, and
the same value passed through ATS-specific names such as `gh_src`) are stripped
so the link de-dupes against the employer's own board. The feed is fetched
without the 24h raw cache - freshness is the whole point of the source - and the
board is never subject to the run cool-down.

### Google Form apply links

Some employers publish a role on a board but collect applications through a
Google Form linked in the description. `forms.gle` and `docs.google.com/forms`
links are detected while the posting is parsed (and again before the description
is truncated), stored in the `GOOGLE FORM` column, and used as `APPLY URL` when
the row has no other link.

## How boards are found

1. **Seed packs** - verified boards ship in `data/seeds/*.csv`. Add your own
   rows there to cover a new company. `india_ashby.csv` keeps the India-heavy
   Ashby boards (`Meraki-Labs`, `wisdom-ai`, `anuvaya`, `cerebras`,
   `mistral.ai`) in the list even when `boards.csv` is rebuilt. These manual
   rows are authoritative: they are registered with `manual = 1` and are never
   removed by an automatic discovery or health update.
2. **`data/boards.csv`** - the cached board list, read on every run. Boards
   harvested from employer apply links in scraped rows are added here too, so
   the list grows with every run.
3. **Self-discovery** - every run also mines the existing `state.db` (stored
   job rows and cached payloads) and the optional `data/companies.txt` for
   employer names and ATS URLs. New employers go into a **company registry**;
   new board URLs go into a **candidate queue** with a confidence score. A
   small, capped batch is probed politely each run, and only boards that return
   live job data are promoted into the scrape list. Failed candidates are
   marked `dead`, never deleted, so they are not repeatedly retried.

For every board found, the script pulls the **entire** board and filters
locally. Google Jobs and Instahyre are not re-added.

### Board health (dead boards are not retried)

Every fetch records its outcome in `data/state.db`:

- a `404` disables the board immediately;
- other failures (timeouts, `5xx`, blocked hosts) back off for 1h, 6h, 24h,
  72h, then 168h, and disable the board after 6 failures;
- a success clears the failure count.

Board selection reads this health first, so a dead slug is attempted **once**
instead of on every run. Seed packs and `boards.csv` are re-read with
`reenable=False`, so mentioning a disabled board again does not resurrect it.

Within a site, boards are ordered by what actually produced a kept posting in
the last 30 days, then by current health, then by raw `yield_7d`. That stops a
huge global board (thousands of rows, no India roles) from crowding an
India-heavy board out of the per-site cap.

The per-site cap is now split into a **budget**: by default ~70% proven boards,
20% exploration candidates, and 10% boards in cooldown that get one recovery
attempt. Unused slots roll back to the proven pool, so a quiet week never
wastes requests. Manual boards are prioritised. The ranking uses kept roles per
request, not just scraped volume. Use `--no-auto-discover` to freeze discovery,
`--discover-probes N` to cap probes for one run, and `EXPLORATION_RATIO` /
`RECOVERY_RATIO` to retune the split.

Every run also writes `out/results/source_yield.csv` and records the same rows
in `source_stats`: run id, site, board, query, scraped, kept, unique companies,
apply links, detail failures, requests, duration and error. The company
registry refreshes `opening_count` from open rows in `jobs` and `kept_count`
from this run's kept roles; a company marked disabled / blacklisted / manual by
hand is never overwritten by an automatic update.

`python main.py --check-boards` probes the whole cache in one pass (using the
same method each adapter uses, including Workday's `POST`), writes
`out/results/board_health.csv`, disables the dead boards, and exits without
scraping or writing jobs. Use it after editing the seed packs, or when you want
a fresh audit.

The 120 dead slugs found in the December 2026 audit were removed from the seed
packs and `boards.csv`; they are preserved in
`data/quarantine/dead_boards_<date>.csv` so they can be restored if a company
reopens its board.

## Install

```bash
python -m pip install -r requirements.txt
```

Python 3.10+ (developed on 3.14).

## Configure

Optionally create a `.env` file next to `main.py` for local overrides. No
API key is required.

| Variable | Default | Meaning |
|----------|---------|---------|
| `SEARCH_TERMS_FILE` | `data/search_terms.csv` | The search matrix CSV. |
| `TITLES` | see the matrix above | Title keywords. Used only when the matrix CSV is missing. |
| `LOCATIONS` | `India,Bangalore,Bengaluru,Hyderabad,Pune,Chennai,Indore,Remote` | Location keywords. Used only when the matrix CSV is missing. |
| `MAX_BOARDS_PER_SITE` | `200` | Cap on boards scraped per site. |
| `AUTO_DISCOVER` | `1` | Mine stored jobs/cache for companies and board candidates, then probe a capped batch. Set to `0` to freeze discovery. |
| `DISCOVERY_PROBE_LIMIT` | `20` | Max new board candidates probed per run. |
| `HARVEST_CACHE_URLS` | `500` | Max cached URLs mined for board candidates per run. |
| `HARVEST_STORE_ROWS` | `2000` | Max stored job rows mined for companies/boards per run. |
| `HARVEST_CONTACT_ROWS` | `2000` | Max stored job descriptions mined for contact evidence by `--harvest-contact-evidence`. |
| `HARVEST_CONTACT_PAYLOADS` | `500` | Max cached ATS payloads mined for contact evidence by `--harvest-contact-evidence`. |
| `EXPLORATION_RATIO` | `0.2` | Share of the per-site board budget reserved for new candidates. |
| `RECOVERY_RATIO` | `0.1` | Share reserved for boards in cooldown. Unused slots roll back to proven boards. |
| `DATA_DIR` | `data` | Folder for the script's state files. |
| `BOARDS_FILE` | `data/boards.csv` | Board cache location. |
| `OUT_DIR` | `out/results` | Output directory. |
| `RUN_HISTORY_FILE` | `data/run_history.json` | Previous run timings used by the ETA. |
| `REQUEST_DELAY` | `1.0` | Seconds between HTTP requests to the same host. Each host has its own clock, so workers on different boards never queue behind each other. |
| `HTTP_TIMEOUT` | `40` | Per-request timeout in seconds. |
| `SCRAPE_WORKERS` | `32` | Boards/requests fetched concurrently. |
| `PROXY_URL` | - | Optional HTTP/SOCKS proxy. |
| `USER_AGENT` | Chrome UA | Override the user agent. |
| `REQUIRE_LOCATION_MATCH` | `1` | Set to `0` to keep jobs with no location match. |
| `INDIA_ONLY` | `1` | Set to `0` to keep non-India remote rows (strict India-only output is the default). |
| `US_VISA_FRIENDLY` | `0` | Set to `1` to also keep US roles whose text signals visa sponsorship/OPT/CPT (only applies while `INDIA_ONLY=1`). |
| `STATE_DB_FILE` | `data/state.db` | SQLite store: board registry, HTTP cache and seen-jobs history. |
| `USE_STATE_DB` | `1` | Set to `0` to disable the seen-jobs delta (`NEW THIS RUN`, `new_jobs-*.csv`). |
| `SUPPRESS_REPOSTS` | `1` | Set to `0` to keep roles a company relists under a new job id. |
| `SEEDS_DIR` | `data/seeds` | Folder of seed board packs (`*.csv`) merged with `boards.csv`. |
| `BOARD_DELAY` | `0.2` | Base seconds between requests to non-sensitive board hosts. |
| `BOARD_JITTER` | `0.1` | Random extra seconds added per board request. |
| `DELAY_JITTER` | `0.25` | Random extra seconds added per sensitive-host request (LinkedIn, Naukri, Indeed). |
| `MAX_SMARTRECRUITERS_DETAILS` | `100` | SmartRecruiters detail fetches per board (descriptions live on the detail endpoint). |
| `MAX_FEED_JOBS` | `1000` | Cap on entries read from one remote-job feed. |
| `MAX_JIBE_JOBS` | `500` | Cap on rows read from one Jibe career site. |
| `MAX_BINARY_DETAILS` | `20` | Cap on Binary per-form detail pages fetched for description and posted date. |
| `MAX_INTERNSHALA_QUERIES` | `15` | Cap on Internshala keyword listing pages fetched per run. |
| `MAX_HIRIST_QUERIES` | `15` | Cap on Hirist keyword queries (4 pages x 30 rows each) per run. |
| `MAX_CUTSHORT_PAGES` | `8` | Cap on Cutshort category pages (50 jobs each) per run. |
| `PERSIST_BOARDS` | `1` | Set to `0` to stop writing `boards.csv`. |
| `MAX_WORKDAY_DETAILS` | `150` | Max Workday job detail fetches per board. |
| `WORKDAY_TERMS` | 9 short tokens (`AI`, `Machine Learning`, ...) | Workday search terms. Workday's search is fuzzy, so short tokens cover more than the full title list for a fraction of the requests. |
| `MAX_AGE_DAYS` | `14` | Drop board postings older than this many days. `0` disables it. |
| `USE_RAW_CACHE` | `1` | Replay cached board responses instead of re-fetching. |
| `RAW_CACHE_HOURS` | `6` | How long a cached board response stays valid. |
| `ROBOTS_CHECK` | `1` | Advisory `robots.txt` check; reports findings, never blocks. |
| `SKIP_SENIOR` | `1` | Drop Senior / Lead / Mid-Level rows. |
| `MAX_YEARS` | `2` | Drop postings that ask for more than this many years. Ranges count by their upper bound, so `2-5 years` is treated as 5. |
| `DESCRIPTION_LIMIT` | `800` | Characters of description kept per row. |
| `SITES` | all twenty | Restrict to `greenhouse,lever,ashby,workday,smartrecruiters,workable,recruitee,teamtailor,breezy,jibe,binary,remotive,remoteok,arbeitnow,weworkremotely,himalayas,internshala,hirist,cutshort,jobfound`. |

## Run

```bash
python main.py                    # full run - this is the normal workflow
python main.py --check-boards     # probe every board once, update health, exit
python main.py --quick            # fast smoke test (3 boards per site)
python main.py --no-raw-cache     # re-fetch every board instead of replaying the cache
python main.py --no-robots-check  # skip the advisory robots.txt check
python main.py --no-state-db      # no seen-jobs delta (no NEW flag / new_jobs CSV)
python main.py --no-auto-discover # do not harvest or probe new board candidates
python main.py --discover-probes 5 # cap candidate probes for this run
python main.py --keep-reposts     # keep roles a company relists under a new id
python main.py --no-india-only    # keep non-India remote rows
python main.py --us-visa-friendly # also keep US roles that look visa-friendly
python main.py --sites greenhouse,lever
python main.py --sites internshala,hirist,cutshort   # India-only sources
python main.py --titles "AI Engineer,ML Engineer" --locations "India,Pune"
python main.py --out out --delay 2
```

### Contact research (offline)

A normal `python main.py` run now writes a **Companies & Contacts** sheet into
`jobs.xlsx`. It contains one row for every company in the final results, with
recruiter / hiring manager / one-level-senior contact slots and the evidence or
search hint behind each slot. No separate harvest/template/export command is
needed for the daily run.

During that same run the script mines labelled names, reporting lines, public
LinkedIn URLs and emails from the kept job descriptions. It never logs into
LinkedIn, scrapes profiles, or guesses addresses. Evidence is advisory and
capped by `HARVEST_CONTACT_ROWS`.

Manual CSV/DB rows in `company_contacts` are authoritative: evidence cannot
overwrite them, and the sheet drops evidence duplicates of a stored contact.
For one-time manual seeding or backfill from older stored data, the advanced
commands remain available:

```bash
python main.py --harvest-contact-evidence   # mine older stored jobs/cache, then exit
python main.py --contacts-template          # write 3 evidence-aware research slots per company
python main.py --import-contacts out/results/company_contacts_template.csv
python main.py --export-contacts            # export selected contacts from state.db
```

### Raw response cache

Board listings rarely change within a day, so every board response is written to
`data/raw_cache/` and replayed for `RAW_CACHE_HOURS` (default 6). A second run
within that window skips the HTTP requests entirely — a full 200-board run drops
from about 8 minutes to about 1.5. A parsing fix can be replayed over the same
data without re-scraping. Use `--no-raw-cache` to force fresh fetches, or delete
`data/raw_cache/` at any time.

### Seen-jobs delta (Tier 3.1)

Every run records each posting's fingerprint (site + native job id, falling back
to the apply URL) in `data/state.db` and diffs it against the previous run:

- `NEW THIS RUN` is set to `1` on rows that were not in the store before.
- `new_jobs-<YYYYMMDD-HHMMSS>.csv` contains only those rows (same columns as the
  site CSVs), and the workbook gets a `New This Run` sheet.
- The console prints `State: N seen, N new, N changed, N closed, N reopened`.
- A posting that disappears from a board that was fetched successfully is marked
  closed. Boards that failed or were backed off are outside that run's scope, so
  their history is never closed by mistake.

`--no-state-db` (or `USE_STATE_DB=0`) disables all of this; the store is also
used as the HTTP response cache and the board-health registry.

### Validation gate

Before the CSVs are handed over, the rows are checked against
`out/results/validation_report.txt`:

| Check | Fails when |
|-------|-----------|
| Rows written | nothing survived although jobs were scraped |
| Apply links | not every row has an apply URL |
| Duplicate apply URLs | two rows share one apply link |
| Required fields | a row has no title or no company |
| Freshness | a row is older than `MAX_AGE_DAYS` |
| Seniority | a Senior / Lead row slipped through |
| robots.txt | a host disallows the path the scraper uses |

`PASS` writes normally. `FAIL` still writes the files, but prints the failing
checks loudly and records `Validation status = FAIL` in the Run Info sheet.

### Tests

```bash
python -m unittest discover -s tests -v
```

Fully offline — no network access.

### Progress and time estimate

The run shows a live progress bar with the elapsed time, the estimated total
run time and the time remaining.

The estimate is seeded from **previous runs**: every run records its duration
in `data/run_history.json`, and the next run averages those durations with
**outliers removed** (anything outside the 1.5 x IQR fence - a single stalled
or interrupted run cannot skew it). The estimate is then refined live from the
rate actually observed in the current run.

The first run has no history, so it reports itself as the baseline. From the
second run on, the console shows something like:

```
Timing estimate from 3 previous run(s): average 3m 42s (3 inlier(s), 0 outlier(s) removed) -> 3m 13s expected
```

The same numbers land in the `Run Info` sheet of the Excel workbook.

## Output

```
out/results/
  greenhouse.csv     one row per job
  lever.csv
  ashby.csv
  workday.csv
  smartrecruiters.csv
  workable.csv
  recruitee.csv
  teamtailor.csv
  breezy.csv
  jibe.csv           Jibe career sites (custom-domain boards)
  binary.csv         Binary (binary.so) career pages
  remotive.csv       remote-job feeds
  remoteok.csv
  arbeitnow.csv
  weworkremotely.csv
  himalayas.csv
  internshala.csv    Internshala keyword listings (India only)
  hirist.csv         Hirist keyword listings (India only)
  cutshort.csv       Cutshort category listings (India only)
  jobfound.csv       jobfound.org's aggregated feed
  board_health.csv   only with --check-boards: one row per board (SITE / BOARD / STATUS / ERROR)
  jobs.xlsx          Run Info + Summary + one sheet per site + All Jobs + New This Run + Companies & Contacts
  new_jobs-<YYYYMMDD-HHMMSS>.csv  only the rows not seen in the previous run
  apply_list-<YYYYMMDD-HHMMSS>.csv  POSTED / ROLE / COMPANY / SCORE / LEVEL / CITY / APPLY URL / GOOGLE FORM, highest score first (one file per run)
  top10_today.csv  the same apply-list columns, limited to the 10 best-scoring jobs (overwritten each run)
  india_remote_all.csv  entry-level India / remote-India postings the title filter
                     rejected, same 24 columns as the site CSVs
  validation_report.txt  the checks listed above
```

`apply_list-<YYYYMMDD-HHMMSS>.csv` is the file to work from: one line per role,
highest score first, and every row has a working apply link. A new timestamped
file is written each run, so earlier runs are never overwritten.
`top10_today.csv` is the same list cut to the 10 best-scoring rows and
overwritten on every run. When a company posts several roles, only its
highest-scoring row is kept, so the same foundation cannot fill the list.

**Repeat posters are hidden across runs.** Some boards - Internshala especially -
give a relisted role a fresh job id, which used to make every foundation repost
look like a brand-new job. The state store now remembers the first posting that
owned each normalised `company + title` pair. A later posting of that pair under
a different id is treated as a relist and dropped from the site CSVs, the
workbook, the apply lists, the new-jobs delta and the India/remote dump. Rows
with a blank company are never suppressed because there is nothing reliable to
match on. Set `SUPPRESS_REPOSTS=0` (or pass `--keep-reposts`) to restore the old
behaviour.

Scores come from `scoring.py`: 40 points for skill-term matches, 20 for
entry-level fit, 15 for an India / preferred-city location and 10 for having a
Google Form or direct apply link. Then **5 points are subtracted for every
calendar day older than today** (a posting from yesterday is 5 points lower
than the same posting today). Jobs without a date are treated as one day old.
Missing fields score zero for that component; the result is always 0-100. The
starting weights are hard-coded in `DEFAULT_WEIGHTS` for now. Postings older
than four calendar days are floored at `stale_score` (10) instead of collapsing
to a single flat value, so stale rows still rank against each other.

`india_remote_all.csv` is the overflow pile. The strict filters leave only a
handful of roles, so entry-level postings in India (or remote and naming India)
within each source's freshness window are kept here when the *title* did not match — e.g.
"Fullstack Engineer, Pune". Senior, lead, mid-level and roles asking for more
than `MAX_YEARS` are still excluded, as are sales/recruiter/freelance and
content/marketing/video/trainer titles.
Anything whose title did match is already in `apply_list-<YYYYMMDD-HHMMSS>.csv`. `Hybrid` does not
count as remote.

### Columns

| Column | Meaning |
|--------|---------|
| `SITE` | Which board the job came from. |
| `JOB POSITION` | Job title. |
| `LEVEL OF ENTRY` | `Intern`, `Graduate`, `Junior`, `Associate`, `Entry Level`, `Mid-Level`, `Senior`, `Lead`, `Unspecified`. |
| `COUNTRY` | Parsed country. |
| `CITY` | Parsed city. |
| `COMPANY` | Employer name. |
| `SCORE` | 0-100 fit score from `scoring.py`; site CSVs, the workbook and the apply lists are sorted by it. |
| `LOCATION (RAW)` | Location string exactly as the source returned it. |
| `EMPLOYMENT TYPE` | Full-time / Internship / etc. |
| `POSTED AT (UTC)` | Exact posting timestamp in ISO-8601 (`2026-10-12T14:31:52Z`). |
| `POSTED DATE` | Date only, for sorting. |
| `UPDATED AT (UTC)` | Last-modified timestamp when the source exposes one. |
| `SOURCE POSTED TEXT` | The source's own wording, e.g. `Posted 13 Days Ago`. |
| `JOB ID` | Native id on the board. |
| `JOB URL` | Canonical job page. |
| `APPLY URL` | Direct employer/aggregator application link, or a Google Form when that is the only application route. |
| `GOOGLE FORM` | Google Form (`forms.gle` / `docs.google.com/forms`) found in the posting, if any. |
| `SOURCE PAGE` | The exact page the row was taken from. |
| `RETRIEVED AT (UTC)` | **Precise** timestamp of the fetch, ISO-8601 with seconds. |
| `RETRIEVED AT (LOCAL)` | Same instant in local time with UTC offset and zone name. |
| `MATCHED TITLE KEYWORD` | Which title keyword matched. |
| `MATCHED LOCATION KEYWORD` | Which location keyword matched. |
| `NEW THIS RUN` | `1` when this fingerprint was not in the previous run's store (blank otherwise). |
| `DESCRIPTION` | Plain-text description (truncated to `DESCRIPTION_LIMIT`). |

### Where the timestamps come from

| Site | `POSTED AT (UTC)` source |
|------|--------------------------|
| Greenhouse | `first_published` (ISO-8601 with offset) |
| Lever | `createdAt` (epoch milliseconds) |
| Ashby | `publishedAt` (ISO-8601 with offset) |
| Workday | `startDate`, falling back to parsing `Posted 13 Days Ago` |
| SmartRecruiters | `releasedDate` (ISO-8601) |
| Workable | `published_on` (date only) |
| Recruitee | `published_at` (`YYYY-MM-DD HH:MM:SS UTC`) |
| Teamtailor | `date_published` (ISO-8601) |
| Breezy | `published_date` (ISO-8601) |
| Remotive / Remote OK | the feed's publication timestamp |
| Arbeitnow | `created_at` (epoch seconds) |
| We Work Remotely / Himalayas | the RSS `pubDate` |
| Internshala | the card's relative chip (`2 days ago`) |
| Hirist | `createdTimeMs` (epoch milliseconds) |
| Cutshort | `jobFactSummary.postedDate`, falling back to the ObjectId timestamp |
| jobfound | the feed's `<published>` (ISO-8601) |

`RETRIEVED AT (UTC)` and `RETRIEVED AT (LOCAL)` are always stamped at the
moment the API response was received, to the second.

## How `LEVEL OF ENTRY` is decided

The title is checked first against an ordered rule list, because job
descriptions mention "associate" and "senior" far too often to trust. If the
title carries no signal, a stricter rule set is applied to the description.
Anything unrecognised becomes `Unspecified`.

Every matching job is **kept** - the level is a label, not a filter. Filter on
the column in Excel to isolate entry-level roles.

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| `New this run: (state store disabled)` | The seen-jobs delta needs `data/state.db`; do not pass `--no-state-db` / `USE_STATE_DB=0`. |
| Every run shows `0 new` | Expected when nothing new was posted since the previous run; delete `data/state.db` to treat the next run as the first. |
| `No module named bs4` | `pip install -r requirements.txt` (Internshala parsing needs `beautifulsoup4`). |
| `UnicodeEncodeError` in the console | Windows cp1252 console. The script forces UTF-8; run it from a UTF-8 terminal or `set PYTHONIOENCODING=utf-8`. |
| Workday boards 404 | The site segment must match the URL exactly (`{tenant}.wd1.myworkdayjobs.com/Vantor`). A bad slug is now aborted after one request, so it costs 1s, not 34. |
| Workday boards 422 | `422` is Workday's "this tenant is not on this data centre" answer, not a malformed request: the `cxs` segment is required and correct. Either the tenant moved to another `wdN` host or it was retired (EY, Deloitte, KPMG and ServiceNow left Workday; CVS, Humana and UnitedHealth are on Phenom). The board is now reported once and skipped. Fix the seed with the tenant's current `{tenant}.wd{N}.myworkdayjobs.com/{site}` URL, or drop the row. |
| A Workday job URL ended up in `boards.csv` | Fixed: the site is now the first path segment, so `/APTIV_CAREERS/job/.../apply` maps to `APTIV_CAREERS` instead of `apply`, and `/en-US/{site}/job/...` and `/wday/cxs/{tenant}/{site}/jobs` map correctly. Delete any `.../apply` row left by an older run. |
| Too few rows | Output is India-only by default: a row must name India (country, Indian city or `IN` hint). If that is too strict for a source, set `INDIA_ONLY=0`. Otherwise edit `data/search_terms.csv` (wider matrix), set `REQUIRE_LOCATION_MATCH=0`, raise `MAX_BOARDS_PER_SITE`, or raise `MAX_AGE_DAYS`. |
| `validation_report.txt` says FAIL | Read the failing line. A freshness FAIL means the filter and the checker disagree — shouldn't happen, so report it. |
| Requests feel slow | The delay is applied per host, not globally, so `SCRAPE_WORKERS` (or `--workers`) overlaps more distinct boards instead of queueing them. Lower `REQUEST_DELAY` only if you accept more load on one host. |

## Notes

- Only public, unauthenticated endpoints are used.
- `REQUEST_DELAY` throttles outbound calls per host; keep it at or above `1.0`.
- Scraped pages remain the property of their respective employers - this tool
  collects links and metadata for you to review.
