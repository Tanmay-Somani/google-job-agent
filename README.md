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

**Output is India-only by default.** Before the matrix is consulted, a row must
*prove* it is in India: an `India` country/city, an Indian city name
(`Bengaluru`, `Pune`, ...), `India` in the location string, or an `IN` country
hint. US, Canada and global-remote rows (`Remote, Global`, `Remote - Canada`,
`New York, US Remote`) are dropped, even though they would otherwise match a
location keyword. Set `INDIA_ONLY=0` (or pass `--no-india-only`) to restore the
old behaviour. The counts appear as `US roles` and `Non-India` in the results
table.

The script creates this file with every cell enabled the first time it runs, and
prints the active matrix at the start of every run.

## Layout

```
main.py            the scraper
README.md          this file
TODO.md            what is done and what is next
requirements.txt
.env               your SerpAPI key
tests/
  test_parsers.py    offline tests for the parsing and filtering rules
  test_sources.py    offline tests for the ATS/feed/India-board adapters,
                     India-only filtering and the seen-jobs delta store
  test_phase1.py     offline tests for the board registry / HTTP cache
vendor/google-scraper/  vendored Google scraper + Camoufox helper (see below)

data/              state the script reads and writes (safe to delete, it rebuilds)
  search_terms.csv    <- the search matrix you edit
  boards.csv          cached job board list (readable export of the board registry)
  seeds/*.csv         seed board packs, merged with boards.csv on every run
  state.db            board registry, HTTP cache and seen-jobs history (see Delta below)
  discovery_cache.json  cached search results (7 days)
  serpapi_usage.json  weekly SerpAPI search counter
  run_history.json    durations of previous runs (used for the ETA estimate)
  raw_cache/          raw board responses, replayed for 24h (see below)
  google_jobs_cache/  rendered jobs-panel results, replayed for 12h (see below)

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
  remotive.csv       remote-job feeds
  remoteok.csv
  arbeitnow.csv
  weworkremotely.csv
  himalayas.csv
  internshala.csv    Internshala keyword listings (India only)
  instahyre.csv      Instahyre skill-filtered listings (India only)
  hirist.csv         Hirist keyword listings (India only)
  cutshort.csv       Cutshort category listings (India only)
  jobfound.csv
  google.csv
  google_jobs.csv    Google's jobs panel
  jobs.xlsx          Run Info + Summary + one sheet per site + All Jobs + New This Run
  new_jobs-<YYYYMMDD-HHMMSS>.csv        only the rows not seen in the previous run
  apply_list-<YYYYMMDD-HHMMSS>.csv     compact apply-first list (only rows with an apply link)
  validation_report.txt  pass / warn / fail checks on the rows that were written
```

## Freshness: 14 days for boards, 3 for Google Jobs

Three separate filters keep the results recent:

1. **Discovery** — SerpAPI searches are sent with `tbs=qdr:w`, Google's "past
   week" filter, so a board only enters the run if it still has fresh postings.
2. **Boards** — after scraping, any posting dated more than `MAX_AGE_DAYS` days
   ago (default **14**) is dropped. Postings with no date are kept, since they
   cannot be judged. Dropped count appears as `Too old` in the results table.
3. **Google Jobs** — the panel is requested with `tbs=qdr:w` as well, then
   narrowed locally to `GOOGLE_JOBS_MAX_AGE_DAYS` days (default **3**). The
   panel is relevance-sorted, so older cards still slip into the week window and
   are dropped by the local filter. Google only supports day / week / month /
   year server side, so 3 days is fetched as "week" and trimmed locally. A card
   with no date is dropped too, unless its chip says "Just posted"/"Today" -
   otherwise it cannot be proven to fall inside the strict window.

Set `MAX_AGE_DAYS=0` or `GOOGLE_JOBS_MAX_AGE_DAYS=0` to disable that age filter
entirely.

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
| `remotive` | Remotive remote feed | `remotive.com/api/remote-jobs` |
| `remoteok` | Remote OK feed | `remoteok.com/api` |
| `arbeitnow` | Arbeitnow feed | `arbeitnow.com/api/job-board-api` |
| `weworkremotely` | We Work Remotely RSS | `weworkremotely.com/remote-jobs.rss` |
| `himalayas` | Himalayas RSS | `himalayas.app/jobs/rss` |
| `internshala` | Internshala keyword listings (HTML) | `internshala.com/jobs/keywords-{term}` |
| `instahyre` | Instahyre skill-filtered listings (JSON) | `instahyre.com/api/v1/job_search/?skills={skill}` |
| `hirist` | Hirist keyword listings (JSON) | `gladiator.hirist.tech/job/search?query={term}` |
| `cutshort` | Cutshort category listings (Next.js SSR) | `cutshort.io/jobs/{category}` |
| `jobfound` | jobfound.org's aggregated Atom feed | `jobfound.org/feeds/jobs` |
| `google` | Google Careers | `google.com/about/careers/applications/jobs/results/` |
| `google_jobs` | Google's jobs panel (`udm=8`), rendered locally in Camoufox | `google.com/search?q=...&udm=8&gl=in` |

All are public, unauthenticated endpoints - no company ATS account needed.
`google_jobs` is the only one that runs a real browser; the rest use plain HTTP.
The ATS adapters are fed from the same seed list / discovery cache as
Greenhouse, so a company that uses SmartRecruiters, Workable, Recruitee,
Teamtailor or Breezy is scraped the same way.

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

`instahyre`, `hirist` and `cutshort` are India-only platforms, so every row is
tagged `IN` and the strict India-only gate accepts it. They use the pseudo-board
`feed` and are fetched once per run.

- **Instahyre** has no title filter, so the adapter queries its public JSON API
  by skill (`AI`, `Machine Learning`, `Data Science`), one page per skill, capped
  by `MAX_INSTAHYRE_JOBS` (default 105). The listing exposes skills but no
  description or posted date.
- **Hirist** is queried per title keyword, 30 rows each, capped by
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
the row has no other link. Because a Google Form is a real application form, it
outranks a reposting aggregator (LinkedIn, Naukri, Indeed, ...) but ranks below
the employer's own careers page.

## How boards are discovered

1. **SerpAPI** (preferred) runs `site:` queries such as `site:boards.greenhouse.io`
   to enumerate company job boards, plus `site:jobs.lever.co`,
   `site:jobs.ashbyhq.com`, `site:myworkdayjobs.com`,
   `site:jobs.smartrecruiters.com`, `site:apply.workable.com`,
   `site:recruitee.com`, `site:teamtailor.com` and
   `site:breezy.hr` for the others.
   A bare `site:` query enumerates boards far more reliably than `site:` plus
   extra terms - extra terms make Google relax the domain restriction.
2. **DuckDuckGo** is a best-effort fallback when no SerpAPI key is present.
   It frequently returns a bot challenge, in which case that query is skipped.
3. **Seed list + `data/boards.csv`** - the script ships with verified boards in
   `data/seeds/*.csv` and caches every board it discovers in `data/boards.csv`.
   The cache is read on the next run, so the tool keeps working with **no search
   access at all** and gets wider with every run.

For every board found, the script pulls the **entire** board and filters
locally. That is much more effective than trying to land a precise search
result on a single job page.

## Install

```bash
python -m pip install -r requirements.txt
```

Python 3.10+ (developed on 3.14).

## Configure

Create a `.env` file next to `main.py`:

```
SERPAPI_KEY=your_key_here
```

A `.env` containing just the key on a single line (no `SERPAPI_KEY=`) also works.

| Variable | Default | Meaning |
|----------|---------|---------|
| `SERPAPI_KEY` | - | SerpAPI key. Without it, DuckDuckGo is used for discovery. |
| `SEARCH_TERMS_FILE` | `data/search_terms.csv` | The search matrix CSV. |
| `TITLES` | see the matrix above | Title keywords. Used only when the matrix CSV is missing. |
| `LOCATIONS` | `India,Bangalore,Bengaluru,Hyderabad,Pune,Chennai,Indore,Remote` | Location keywords. Used only when the matrix CSV is missing. |
| `SEARCH_PROVIDER` | `auto` | `auto` / `serpapi` / `ddg` / `none`. |
| `SEARCH_QUERIES` | 4 bare `site:` queries | Override the discovery queries. |
| `SEARCH_PAGES` | `3` | SerpAPI result pages per query (10 results each). |
| `MAX_BOARDS_PER_SITE` | `25` | Cap on boards scraped per site. |
| `DATA_DIR` | `data` | Folder for the script's state files. |
| `BOARDS_FILE` | `data/boards.csv` | Board cache location. |
| `OUT_DIR` | `out/results` | Output directory. |
| `RUN_HISTORY_FILE` | `data/run_history.json` | Previous run timings used by the ETA. |
| `REQUEST_DELAY` | `1.0` | Seconds between HTTP requests to the same host. Each host has its own clock, so workers on different boards never queue behind each other. |
| `HTTP_TIMEOUT` | `40` | Per-request timeout in seconds. |
| `SCRAPE_WORKERS` | `16` | Boards/requests fetched concurrently. |
| `PROXY_URL` | - | Optional HTTP/SOCKS proxy. |
| `USER_AGENT` | Chrome UA | Override the user agent. |
| `INCLUDE_GOOGLE` | `1` | Set to `0` to skip Google Careers. |
| `GOOGLE_CAREERS_QUERY` | `AI Engineer` | Extra query sent to Google Careers. |
| `GOOGLE_CAREERS_LOCATION` | `India` | Location filter sent to Google Careers. |
| `INCLUDE_GOOGLE_JOBS` | `1` | Set to `0` to skip Google's jobs panel. |
| `GOOGLE_JOBS_MODE` | `browser` | `browser` renders the panel in Camoufox (works without CapSolver). `service` uses the local google-scraper `/jobs` API. |
| `GOOGLE_JOBS_URL` | `http://127.0.0.1:8000` | Base URL for `GOOGLE_JOBS_MODE=service`. |
| `GOOGLE_JOBS_TIMEOUT` | `1200` | Seconds the browser helper may run before it is stopped; finished queries are kept. |
| `GOOGLE_JOBS_SILENCE_TIMEOUT` | `240` | Seconds of no helper output before it is treated as a hung browser and killed. |
| `GOOGLE_JOBS_PYTHON` | - | Python with Camoufox. Empty = `vendor/google-scraper/.venv312`. |
| `GOOGLE_JOBS_LOCATION` | `India` | Location term appended to every jobs query. |
| `GOOGLE_JOBS_QUERIES` | matrix titles | Comma separated override for the jobs-panel queries. |
| `MAX_GOOGLE_JOBS_QUERIES` | `10` | Cap on jobs-panel queries per run (the matrix is ordered broadest first). `0` disables the cap. |
| `MAX_GOOGLE_CAREERS_QUERIES` | `20` | Cap on Google Careers queries per run. `0` disables the cap. |
| `GOOGLE_JOBS_CACHE` | `1` | Replay rendered results instead of opening a browser again. |
| `GOOGLE_JOBS_CACHE_HOURS` | `12` | How long a rendered query result stays valid. |
| `REQUIRE_LOCATION_MATCH` | `1` | Set to `0` to keep jobs with no location match. |
| `INDIA_ONLY` | `1` | Set to `0` to keep non-India remote rows (strict India-only output is the default). |
| `STATE_DB_FILE` | `data/state.db` | SQLite store: board registry, HTTP cache and seen-jobs history. |
| `USE_STATE_DB` | `1` | Set to `0` to disable the seen-jobs delta (`NEW THIS RUN`, `new_jobs-*.csv`). |
| `SEEDS_DIR` | `data/seeds` | Folder of seed board packs (`*.csv`) merged with `boards.csv`. |
| `BOARD_DELAY` | `0.35` | Base seconds between requests to non-sensitive board hosts. |
| `BOARD_JITTER` | `0.15` | Random extra seconds added per board request. |
| `DELAY_JITTER` | `0.25` | Random extra seconds added per sensitive-host request (Google, LinkedIn, ...). |
| `MAX_SMARTRECRUITERS_DETAILS` | `40` | SmartRecruiters detail fetches per board (descriptions live on the detail endpoint). |
| `MAX_FEED_JOBS` | `300` | Cap on entries read from one remote-job feed. |
| `MAX_JIBE_JOBS` | `500` | Cap on rows read from one Jibe career site. |
| `MAX_INTERNSHALA_QUERIES` | `6` | Cap on Internshala keyword listing pages fetched per run. |
| `MAX_INSTAHYRE_JOBS` | `105` | Cap on Instahyre rows (three skill pages of 35). |
| `MAX_HIRIST_QUERIES` | `6` | Cap on Hirist keyword queries (30 rows each) per run. |
| `MAX_CUTSHORT_PAGES` | `3` | Cap on Cutshort category pages (50 jobs each) per run. |
| `PERSIST_BOARDS` | `1` | Set to `0` to stop writing `boards.csv`. |
| `MAX_WORKDAY_DETAILS` | `60` | Max Workday job detail fetches per board. |
| `WORKDAY_TERMS` | 9 short tokens (`AI`, `Machine Learning`, ...) | Workday search terms. Workday's search is fuzzy, so short tokens cover more than the full title list for a fraction of the requests. |
| `MAX_AGE_DAYS` | `14` | Drop board postings older than this many days. `0` disables it. |
| `GOOGLE_JOBS_MAX_AGE_DAYS` | `3` | Drop Google Jobs panel postings older than this many days. `0` disables it. |
| `SEARCH_TIME_FILTER` | `qdr:w` | Google date filter for discovery (`qdr:d` day, `qdr:w` week, `qdr:m` month). Empty disables it. |
| `USE_RAW_CACHE` | `1` | Replay cached board responses instead of re-fetching. |
| `RAW_CACHE_HOURS` | `24` | How long a cached board response stays valid. |
| `ROBOTS_CHECK` | `1` | Advisory `robots.txt` check; reports findings, never blocks. |
| `SKIP_SENIOR` | `1` | Drop Senior / Lead / Mid-Level rows. |
| `MAX_YEARS` | `2` | Drop postings that ask for more than this many years. Ranges count by their upper bound, so `2-5 years` is treated as 5. |
| `DESCRIPTION_LIMIT` | `800` | Characters of description kept per row. |
| `SITES` | all twenty-two | Restrict to `greenhouse,lever,ashby,workday,smartrecruiters,workable,recruitee,teamtailor,breezy,jibe,remotive,remoteok,arbeitnow,weworkremotely,himalayas,internshala,instahyre,hirist,cutshort,jobfound,google,google_jobs`. |
| `MAX_BOARDS_PER_SITE` | `60` | Cap on boards scraped per site. |

## Run

```bash
python main.py                    # full run - this is the normal workflow
python main.py --quick            # fast smoke test (3 boards per site)
python main.py --no-discovery     # use only the cached board list
python main.py --no-raw-cache     # re-fetch every board instead of replaying the cache
python main.py --no-robots-check  # skip the advisory robots.txt check
python main.py --no-state-db      # no seen-jobs delta (no NEW flag / new_jobs CSV)
python main.py --no-india-only    # keep non-India remote rows
python main.py --no-google        # skip Google Careers
python main.py --no-google-jobs   # skip Google's jobs panel
python main.py --sites greenhouse,lever
python main.py --sites internshala,instahyre,hirist,cutshort,google_jobs --no-discovery   # India-only sources
python main.py --sites google_jobs --no-discovery   # jobs panel only, ~12 min cold / ~2s warm
python main.py --google-jobs-mode service           # use the local /jobs API instead of Camoufox
python main.py --no-google-jobs-cache               # re-render every jobs query
python main.py --titles "AI Engineer,ML Engineer" --locations "India,Pune"
python main.py --out out --delay 2
```

### Raw response cache

Board listings rarely change within a day, so every board response is written to
`data/raw_cache/` and replayed for `RAW_CACHE_HOURS` (default 24). A second run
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

### Google Jobs (local scraper)

Google's jobs panel is the one source that accepts a **location**, so it returns
actual Indian postings instead of foreign boards. It is free (no SerpAPI credits,
no account) and is queried once per title from `data/search_terms.csv` with
`gl=in`, `location=India` and `tbs=qdr:w`, then narrowed locally to exactly
`GOOGLE_JOBS_MAX_AGE_DAYS` (3 days by default). Google only understands day /
week / month / year server-side, so three days is fetched as "week" and trimmed
locally; undated cards are dropped unless their chip says "Just posted"/"Today".

`GOOGLE_JOBS_MODE=browser` (default) renders the panel in **Camoufox** and parses
the DOM. This is deliberate: the vendored service's normal `/jobs` path replays a
minted identity over `curl_cffi`, and on some networks Google answers every replay
with `/sorry` while a real browser renders the panel fine. Browser mode resolves
Google's opaque `/goto?url=...` tokens: most are followed in parallel with
`requests` using the live browser cookies, the remainder fall back to the same
session in the browser. Successful targets are cached in
`data/google_jobs_cache/apply_links.json` for 14 days. `APPLY URL` is therefore a
real employer/aggregator URL; when no target can be resolved the cell is left
blank, and a `google.com` panel or `/goto` link is never written.

Setup once (needs Python 3.12+; main.py itself still runs on 3.10+):

```bash
py -3.12 -m venv vendor/google-scraper/.venv312
vendor/google-scraper/.venv312/Scripts/python.exe -m pip install -r vendor/google-scraper/requirements.txt
vendor/google-scraper/.venv312/Scripts/python.exe -m camoufox fetch
```

The scraper needs the repo at `vendor/google-scraper/` plus `jobs_batch.py`
(included). If Camoufox >= 0.5 is installed, `google_search/identity.py` must
import `Screen` from `camoufox.fingerprints` - that one-line compatibility patch
is already applied in the vendored copy.

- **Cold run**: about 12 minutes for 34 titles (one browser per 15 queries).
- **Warm run**: about 2 seconds - every query is cached in
  `data/google_jobs_cache/` for `GOOGLE_JOBS_CACHE_HOURS` (12).
- Cold runs use 8 queries per browser and pause between queries. If Google walls
  the panel, the helper waits 30s, restarts the browser and retries that query;
  after two failed retries it skips the query and continues. It stops only after
  four walls. Queries that finished are always cached, even when a later query
  hits a wall.
- Apply links prefer the employer's own site; LinkedIn / Naukri / Indeed /
  Jooble / BeBee / Jobaaj / Jobrapido and similar reposts are only used when
  Google exposes nothing else.
- `GOOGLE_JOBS_MODE=service` uses `GET /jobs` on the local google-scraper
  service instead. That path needs a working replay - set `CAPSOLVER_API_KEY`
  and/or `GOOGLE_SEARCH_PROXY` (sticky residential, `{session}` is substituted)
  in the **service's** environment, not in this project's `.env`.

### Validation gate

Before the CSVs are handed over, the rows are checked against
`out/results/validation_report.txt`:

| Check | Fails when |
|-------|-----------|
| Rows written | nothing survived although jobs were scraped |
| Apply links | not every row has an apply URL |
| Google Jobs apply links | a google_jobs row still points at a Google panel or `/goto` URL (a Google Form is allowed) |
| Duplicate apply URLs | two rows share one apply link |
| Required fields | a row has no title or no company |
| Freshness | a row is older than its source window (`MAX_AGE_DAYS` / `GOOGLE_JOBS_MAX_AGE_DAYS`) |
| Seniority | a Senior / Lead row slipped through |
| robots.txt | a host disallows the path the scraper uses |

`PASS` writes normally. `FAIL` still writes the files, but prints the failing
checks loudly and records `Validation status = FAIL` in the Run Info sheet.

### Tests

```bash
python -m unittest discover -s tests -v
```

Fully offline — no network, no SerpAPI credits.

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
  remotive.csv       remote-job feeds
  remoteok.csv
  arbeitnow.csv
  weworkremotely.csv
  himalayas.csv
  internshala.csv    Internshala keyword listings (India only)
  instahyre.csv      Instahyre skill-filtered listings (India only)
  hirist.csv         Hirist keyword listings (India only)
  cutshort.csv       Cutshort category listings (India only)
  google.csv
  google_jobs.csv    Google's jobs panel (resolved apply links)
  jobfound.csv       jobfound.org's aggregated feed
  jobs.xlsx          Run Info + Summary + one sheet per site + All Jobs + New This Run
  new_jobs-<YYYYMMDD-HHMMSS>.csv  only the rows not seen in the previous run
  apply_list-<YYYYMMDD-HHMMSS>.csv  POSTED / ROLE / COMPANY / LEVEL / CITY / APPLY URL / GOOGLE FORM, newest first (one file per run)
  india_remote_all.csv  entry-level India / remote-India postings the title filter
                     rejected, same 23 columns as the site CSVs
  validation_report.txt  the checks listed above
```

`apply_list-<YYYYMMDD-HHMMSS>.csv` is the file to work from: one line per role,
newest first, and every row has a working apply link. A new timestamped file is
written each run, so earlier runs are never overwritten.

`india_remote_all.csv` is the overflow pile. The strict filters leave only a
handful of roles, so entry-level postings in India (or remote and naming India)
within each source's freshness window are kept here when the *title* did not match — e.g.
"Fullstack Engineer, Pune". Senior, lead, mid-level and roles asking for more
than `MAX_YEARS` are still excluded, as are sales/recruiter/freelance titles.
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
| `LOCATION (RAW)` | Location string exactly as the source returned it. |
| `EMPLOYMENT TYPE` | Full-time / Internship / etc. |
| `POSTED AT (UTC)` | Exact posting timestamp in ISO-8601 (`2026-10-12T14:31:52Z`). |
| `POSTED DATE` | Date only, for sorting. |
| `UPDATED AT (UTC)` | Last-modified timestamp when the source exposes one. |
| `SOURCE POSTED TEXT` | The source's own wording, e.g. `Posted 13 Days Ago`. |
| `JOB ID` | Native id on the board. |
| `JOB URL` | Canonical job page. |
| `APPLY URL` | Direct employer/aggregator application link, or a Google Form when that is the only application route. Blank when Google exposes no resolvable target - never a `google.com` panel or `/goto` URL. |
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
| Instahyre | not exposed by the listing (blank) |
| Hirist | `createdTimeMs` (epoch milliseconds) |
| Cutshort | `jobFactSummary.postedDate`, falling back to the ObjectId timestamp |
| jobfound | the feed's `<published>` (ISO-8601) |
| Google | epoch seconds embedded in the page payload |
| Google Jobs | the card's relative chip (`3 days ago`); `Just posted` stays undated |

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
| `SerpAPI error: ...` | Check `SERPAPI_KEY`. The free tier caps daily searches. |
| `hit a bot challenge` | DuckDuckGo is rate-limiting. Use SerpAPI, or `--no-discovery`. |
| `0 boards discovered` | Normal when `site:` queries return no in-domain results. The seed list still runs. |
| `New this run: (state store disabled)` | The seen-jobs delta needs `data/state.db`; do not pass `--no-state-db` / `USE_STATE_DB=0`. |
| Every run shows `0 new` | Expected when nothing new was posted since the previous run; delete `data/state.db` to treat the next run as the first. |
| `No module named bs4` | `pip install -r requirements.txt` (Internshala parsing needs `beautifulsoup4`). |
| `UnicodeEncodeError` in the console | Windows cp1252 console. The script forces UTF-8; run it from a UTF-8 terminal or `set PYTHONIOENCODING=utf-8`. |
| Workday boards 404 | The site segment must match the URL exactly (`{tenant}.wd1.myworkdayjobs.com/Vantor`). A bad slug is now aborted after one request, so it costs 1s, not 34. |
| Workday boards 422 | `422` is Workday's "this tenant is not on this data centre" answer, not a malformed request: the `cxs` segment is required and correct. Either the tenant moved to another `wdN` host or it was retired (EY, Deloitte, KPMG and ServiceNow left Workday; CVS, Humana and UnitedHealth are on Phenom). The board is now reported once and skipped. Fix the seed with the tenant's current `{tenant}.wd{N}.myworkdayjobs.com/{site}` URL, or drop the row. |
| A Workday job URL ended up in `boards.csv` | Fixed: the site is now the first path segment, so `/APTIV_CAREERS/job/.../apply` maps to `APTIV_CAREERS` instead of `apply`, and `/en-US/{site}/job/...` and `/wday/cxs/{tenant}/{site}/jobs` map correctly. Delete any `.../apply` row left by an older run. |
| Too few rows | Output is India-only by default: a row must name India (country, Indian city or `IN` hint). If that is too strict for a source, set `INDIA_ONLY=0`. Otherwise edit `data/search_terms.csv` (wider matrix), set `REQUIRE_LOCATION_MATCH=0`, raise `MAX_BOARDS_PER_SITE`, or raise `MAX_AGE_DAYS` / `GOOGLE_JOBS_MAX_AGE_DAYS`. |
| `validation_report.txt` says FAIL | Read the failing line. A freshness FAIL means the filter and the checker disagree — shouldn't happen, so report it. |
| Requests feel slow | The delay is applied per host, not globally, so `SCRAPE_WORKERS` (or `--workers`) overlaps more distinct boards instead of queueing them. Lower `REQUEST_DELAY` only if you accept more load on one host. |
| The run takes close to an hour | Three causes, all addressed: the old global throttle serialised every request, the full 100-title matrix was sent to Google Careers and the jobs panel, and Google Jobs ran after the boards. Now the delay is per host, both Google sources are capped at `MAX_GOOGLE_JOBS_QUERIES` (10) / `MAX_GOOGLE_CAREERS_QUERIES` (20), and the jobs panel runs while the boards scrape. Raise the caps only if you need the long tail. |
| The run appears to hang at the end of the board list | Fixed: the Google Jobs helper is now watched. A silent helper (wedged browser) is killed after `GOOGLE_JOBS_SILENCE_TIMEOUT` (240s), and the whole phase is capped at `GOOGLE_JOBS_TIMEOUT` instead of once per batch. Finished queries are kept, so the next run resumes from the cache. |
| First run is slow (~12 min) / `browser helper timed out` | Cold Google Jobs runs once per 12h; later runs replay the cache. Raise `GOOGLE_JOBS_TIMEOUT`, or run `--sites google_jobs` alone first so the cache is warm. |
| `google_jobs` reports 0 returned | Google showed a consent/captcha page. The helper waits 30s, restarts the browser and retries the query twice before skipping it; if walls persist, wait a while or use `--google-jobs-mode service` with a proxy. |
| `browser helper missing` | Create the 3.12 venv and run `camoufox fetch` (commands above), or point `GOOGLE_JOBS_PYTHON` at a Python that has Camoufox. |
| `service` mode returns 502 / `does not replay over curl` | The identity mint worked but Google refuses the replay. Use `GOOGLE_JOBS_MODE=browser`, or set `CAPSOLVER_API_KEY` / `GOOGLE_SEARCH_PROXY` for the service. |

## Notes

- Only public, unauthenticated endpoints are used.
- `REQUEST_DELAY` throttles outbound calls per host; keep it at or above `1.0`.
- Scraped pages remain the property of their respective employers - this tool
  collects links and metadata for you to review.
