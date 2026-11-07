# Job Board Scraper

Scrapes AI-engineering job listings from five sources, then writes **one CSV per
site** plus a **combined Excel workbook** with precise, pinpoint timestamps.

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

US postings are dropped before the matrix is consulted: a role in a US city or
state, or marked `US` / `USA` / `United States`, is rejected even when it says
`Remote`. Non-US remote roles (`Remote, Global`, `Remote - Canada`) still pass.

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
vendor/google-scraper/  vendored Google scraper + Camoufox helper (see below)

data/              state the script reads and writes (safe to delete, it rebuilds)
  search_terms.csv    <- the search matrix you edit
  boards.csv          cached job board list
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
  google.csv
  google_jobs.csv    Google's jobs panel
  jobs.xlsx          Run Info + Summary + one sheet per site + All Jobs
  apply_list.csv     compact apply-first list (only rows with an apply link)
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
| `google` | Google Careers | `google.com/about/careers/applications/jobs/results/` |
| `google_jobs` | Google's jobs panel (`udm=8`), rendered locally in Camoufox | `google.com/search?q=...&udm=8&gl=in` |

All six are public, unauthenticated endpoints - no company ATS account needed.
`google_jobs` is the only one that runs a real browser; the rest use plain HTTP.

## How boards are discovered

1. **SerpAPI** (preferred) runs `site:` queries such as `site:boards.greenhouse.io`
   to enumerate company job boards, and `site:jobs.ashbyhq.com`,
   `site:jobs.lever.co`, `site:myworkdayjobs.com` for the others.
   A bare `site:` query enumerates boards far more reliably than `site:` plus
   extra terms - extra terms make Google relax the domain restriction.
2. **DuckDuckGo** is a best-effort fallback when no SerpAPI key is present.
   It frequently returns a bot challenge, in which case that query is skipped.
3. **Seed list + `data/boards.csv`** - the script ships with 90+ verified boards and
   caches every board it discovers in `data/boards.csv`. The cache is read on the
   next run, so the tool keeps working with **no search access at all** and
   gets wider with every run.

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
| `REQUEST_DELAY` | `1.0` | Seconds between HTTP requests (global across workers). |
| `HTTP_TIMEOUT` | `40` | Per-request timeout in seconds. |
| `SCRAPE_WORKERS` | `8` | Boards/requests fetched concurrently. |
| `PROXY_URL` | - | Optional HTTP/SOCKS proxy. |
| `USER_AGENT` | Chrome UA | Override the user agent. |
| `INCLUDE_GOOGLE` | `1` | Set to `0` to skip Google Careers. |
| `GOOGLE_CAREERS_QUERY` | `AI Engineer` | Extra query sent to Google Careers. |
| `GOOGLE_CAREERS_LOCATION` | `India` | Location filter sent to Google Careers. |
| `INCLUDE_GOOGLE_JOBS` | `1` | Set to `0` to skip Google's jobs panel. |
| `GOOGLE_JOBS_MODE` | `browser` | `browser` renders the panel in Camoufox (works without CapSolver). `service` uses the local google-scraper `/jobs` API. |
| `GOOGLE_JOBS_URL` | `http://127.0.0.1:8000` | Base URL for `GOOGLE_JOBS_MODE=service`. |
| `GOOGLE_JOBS_TIMEOUT` | `1200` | Seconds the browser helper may run before it is stopped; finished queries are kept. |
| `GOOGLE_JOBS_PYTHON` | - | Python with Camoufox. Empty = `vendor/google-scraper/.venv312`. |
| `GOOGLE_JOBS_LOCATION` | `India` | Location term appended to every jobs query. |
| `GOOGLE_JOBS_QUERIES` | matrix titles | Comma separated override for the jobs-panel queries. |
| `GOOGLE_JOBS_CACHE` | `1` | Replay rendered results instead of opening a browser again. |
| `GOOGLE_JOBS_CACHE_HOURS` | `12` | How long a rendered query result stays valid. |
| `REQUIRE_LOCATION_MATCH` | `1` | Set to `0` to keep jobs with no location match. |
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
| `MAX_YEARS` | `2` | Drop postings that ask for more than this many years. |
| `DESCRIPTION_LIMIT` | `800` | Characters of description kept per row. |
| `SITES` | all six | Restrict to `greenhouse,lever,ashby,workday,google,google_jobs`. |
| `MAX_BOARDS_PER_SITE` | `60` | Cap on boards scraped per site. |

## Run

```bash
python main.py                    # full run - this is the normal workflow
python main.py --quick            # fast smoke test (3 boards per site)
python main.py --no-discovery     # use only the cached board list
python main.py --no-raw-cache     # re-fetch every board instead of replaying the cache
python main.py --no-robots-check  # skip the advisory robots.txt check
python main.py --no-google        # skip Google Careers
python main.py --no-google-jobs   # skip Google's jobs panel
python main.py --sites greenhouse,lever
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
| Google Jobs apply links | a google_jobs row still points at a Google panel or `/goto` URL |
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
  google.csv
  google_jobs.csv    Google's jobs panel (resolved apply links)
  jobs.xlsx          Run Info + Summary + one sheet per site + All Jobs
  apply_list.csv     POSTED / ROLE / COMPANY / LEVEL / CITY / APPLY URL, newest first
  india_remote_all.csv  entry-level India / remote-India postings the title filter
                     rejected, same 21 columns as the site CSVs
  validation_report.txt  the checks listed above
```

`apply_list.csv` is the file to work from: one line per role, newest first, and
every row has a working apply link.

`india_remote_all.csv` is the overflow pile. The strict filters leave only a
handful of roles, so entry-level postings in India (or remote and naming India)
within each source's freshness window are kept here when the *title* did not match — e.g.
"Fullstack Engineer, Pune". Senior, lead, mid-level and roles asking for more
than `MAX_YEARS` are still excluded, as are sales/recruiter/freelance titles.
Anything whose title did match is already in `apply_list.csv`. `Hybrid` does not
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
| `APPLY URL` | Direct employer/aggregator application link. Blank when Google exposes no resolvable target - never a `google.com` panel or `/goto` URL. |
| `SOURCE PAGE` | The exact page the row was taken from. |
| `RETRIEVED AT (UTC)` | **Precise** timestamp of the fetch, ISO-8601 with seconds. |
| `RETRIEVED AT (LOCAL)` | Same instant in local time with UTC offset and zone name. |
| `MATCHED TITLE KEYWORD` | Which title keyword matched. |
| `MATCHED LOCATION KEYWORD` | Which location keyword matched. |
| `DESCRIPTION` | Plain-text description (truncated to `DESCRIPTION_LIMIT`). |

### Where the timestamps come from

| Site | `POSTED AT (UTC)` source |
|------|--------------------------|
| Greenhouse | `first_published` (ISO-8601 with offset) |
| Lever | `createdAt` (epoch milliseconds) |
| Ashby | `publishedAt` (ISO-8601 with offset) |
| Workday | `startDate`, falling back to parsing `Posted 13 Days Ago` |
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
| `UnicodeEncodeError` in the console | Windows cp1252 console. The script forces UTF-8; run it from a UTF-8 terminal or `set PYTHONIOENCODING=utf-8`. |
| Workday boards 404 | The site segment must match the URL exactly (`{tenant}.wd1.myworkdayjobs.com/Vantor`). A bad slug is now aborted after one request, so it costs 1s, not 34. |
| A Workday job URL ended up in `boards.csv` | Fixed: single-segment Workday URLs carrying a requisition id (`_JR10449781`, `_j000704043`) are rejected as boards. Delete the row if an old one is still there. |
| Too few rows | Edit `data/search_terms.csv` (wider matrix), set `REQUIRE_LOCATION_MATCH=0`, raise `MAX_BOARDS_PER_SITE`, or raise `MAX_AGE_DAYS` / `GOOGLE_JOBS_MAX_AGE_DAYS`. |
| `validation_report.txt` says FAIL | Read the failing line. A freshness FAIL means the filter and the checker disagree — shouldn't happen, so report it. |
| Requests feel slow | Raise `SCRAPE_WORKERS` (or `--workers`) to overlap more requests, or lower `REQUEST_DELAY` - the delay is the polite setting, not a bug. |
| First run is slow (~12 min) / `browser helper timed out` | Cold Google Jobs runs once per 12h; later runs replay the cache. Raise `GOOGLE_JOBS_TIMEOUT`, or run `--sites google_jobs` alone first so the cache is warm. |
| `google_jobs` reports 0 returned | Google showed a consent/captcha page. The helper waits 30s, restarts the browser and retries the query twice before skipping it; if walls persist, wait a while or use `--google-jobs-mode service` with a proxy. |
| `browser helper missing` | Create the 3.12 venv and run `camoufox fetch` (commands above), or point `GOOGLE_JOBS_PYTHON` at a Python that has Camoufox. |
| `service` mode returns 502 / `does not replay over curl` | The identity mint worked but Google refuses the replay. Use `GOOGLE_JOBS_MODE=browser`, or set `CAPSOLVER_API_KEY` / `GOOGLE_SEARCH_PROXY` for the service. |

## Notes

- Only public, unauthenticated endpoints are used.
- `REQUEST_DELAY` throttles every outbound call; keep it at or above `1.0`.
- Scraped pages remain the property of their respective employers - this tool
  collects links and metadata for you to review.
