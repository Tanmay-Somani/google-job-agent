# TODO

## Done

- [x] Greenhouse adapter (`boards-api.greenhouse.io`) with `content=true` descriptions
- [x] Lever adapter (`api.lever.co/v0/postings/{board}`)
- [x] Ashby adapter (`api.ashbyhq.com/posting-api/job-board/{board}`)
- [x] Workday adapter (`/wday/cxs/{tenant}/{site}/jobs` + per-job detail)
- [x] Google Careers adapter (parse the embedded `ds:1` payload)
- [x] SerpAPI discovery using bare `site:` queries to enumerate boards
- [x] DuckDuckGo fallback with bot-challenge detection
- [x] Seed board list + `data/boards.csv` cache that accumulates across runs
- [x] Title and location keyword matching
- [x] Level-of-entry labelling (title rules first, stricter description rules second)
- [x] Country and city parsing from raw location strings + board-provided hints
- [x] Precise timestamps: `POSTED AT (UTC)`, `UPDATED AT (UTC)`, `RETRIEVED AT (UTC)`, `RETRIEVED AT (LOCAL)`
- [x] One CSV per site + combined Excel workbook (`Run Info`, `Summary`, per-site sheets, `All Jobs`)
- [x] `.env` loader that accepts both `KEY=value` and a bare key on one line
- [x] CLI flags for titles, locations, sites, delay, output dir, quick mode
- [x] `rich` console: progress bar, elapsed time, live ETA column, results table
- [x] Run history in `data/run_history.json`; ETA = average of previous runs with
      outliers removed (1.5 x IQR fence), then refined by the live observed rate
- [x] Search term matrix in `data/search_terms.csv` (title rows x location columns,
      `1`/`0` cells) - the single file the user edits; no CLI arguments needed
- [x] Per-title location sets: a title only accepts the locations enabled for it
- [x] Google Careers runs one query per enabled title instead of a single query
- [x] Folder split: `out/results` for output, `data` for script state
- [x] Force UTF-8 on stdout/stderr so the progress bar renders on Windows
- [x] 34 short title keywords (AI, ML, Data Scientist, ...) instead of 27 long ones
- [x] Entry-level seniority filter: drop Senior / Lead / Mid-Level and > `MAX_YEARS` roles
- [x] Direct apply links per source (Greenhouse `#app`, Ashby `/application`,
      Workday `/apply`, Lever `applyUrl`)
- [x] `out/results/apply_list-<YYYYMMDD-HHMMSS>.csv` - apply-first list, newest first,
      one timestamped file per run (never overwritten)
- [x] **Google Form apply links** - `forms.gle` / `docs.google.com/forms` links are
      detected in every source's description (before truncation), stored in the
      `GOOGLE FORM` column, used as `APPLY URL` when nothing else exists, and
      ranked above reposting aggregators but below the employer's own site
- [x] **jobfound.org source (`jobfound`)** - reads the public Atom feed
      `https://jobfound.org/feeds/jobs` (200 newest entries) with
      `xml.etree.ElementTree`; maps the employer apply link, company, real
      published timestamp, location / job-type categories and posting HTML;
      strips jobfound referral tags; one request per run, no browser, no cache
- [x] **Zendesk Workday seed** - `zendesk.wd1.myworkdayjobs.com/zendesk` added to
      `SEED_BOARDS["workday"]` (verified: 143 postings for "AI")
- [x] `out/results/india_remote_all.csv` - entry-level India / remote-India postings the
      title filter rejected (senior, lead and mid-level still excluded)
- [x] Split freshness window: boards `MAX_AGE_DAYS=14`, Google Jobs
      `GOOGLE_JOBS_MAX_AGE_DAYS=5` + SerpAPI `tbs=qdr:w`
- [x] Raw response cache in `data/raw_cache/` (24h TTL) - repeat runs are ~5x faster
- [x] Validation gate + `out/results/validation_report.txt` before results are shipped
- [x] Advisory `robots.txt` check per host (reported, never enforced)
- [x] Offline unit tests (`tests/test_parsers.py`, `tests/test_sources.py`,
      `tests/test_phase1.py`, 139 tests, stdlib `unittest`)
- [x] Fix: a Workday *job* URL was cached as a board slug, costing 34 failed
      requests per bad board; now rejected and aborted after one request
- [x] Fix: Workday `422` is treated as a dead board (wrong `wdN` data centre or
      retired tenant) and reported once, not once per search term; the site is
      now the first path segment, so `/APTIV_CAREERS/job/.../apply`,
      `/en-US/{site}/job/...` and `/wday/cxs/{tenant}/{site}/jobs` all resolve.
      Seed pack refreshed: PwC, PayPal, Cigna and Qualcomm slugs/pods fixed;
      EY, Deloitte, KPMG, ServiceNow, CVS, Humana and UnitedHealth dropped
      (they left Workday, mostly for Phenom/SuccessFactors)
- [x] **Fix: the run could hang forever in the Google Jobs helper** - the parent
      iterated `proc.stdout`, which blocks when the browser stalls, so the
      timeout was never reached. A reader thread plus a queue now enforces the
      deadline and a no-output watchdog (`GOOGLE_JOBS_SILENCE_TIMEOUT`), kills
      the whole process tree (Playwright's node driver on Windows), and keeps
      the queries that already finished. One budget covers all batches.
- [x] Fix: Workday now searches 9 short terms instead of all 34 titles per board
- [x] **Speed pass (~1h -> minutes)** - the request delay is now per host instead
      of one global clock (that serialised the entire run), `SCRAPE_WORKERS`
      defaults to 16, Google Careers and the jobs panel are capped at 20 queries
      (`MAX_GOOGLE_CAREERS_QUERIES` / `MAX_GOOGLE_JOBS_QUERIES`), and the Google
      Jobs browser batch now runs concurrently with the board scrape instead of
      after it
- [x] Fix: `boards.csv` reader tolerates a UTF-8 BOM
- [x] Fix: freshness filter and validator now share one exact cutoff
- [x] Fix: freelance / AI-trainer / annotation gigs excluded from the title match
- [x] Excel hyperlinks on `JOB URL`, `APPLY URL`, `SOURCE PAGE`; `auto_filter` covers every row
- [x] **Google Jobs source (`google_jobs`)** - Google's jobs panel (`udm=8`) with
      `gl=in` + `location=India`, one query per matrix title, `tbs=qdr:w`, and
      the local `GOOGLE_JOBS_MAX_AGE_DAYS` cutoff; 5-day window respected
- [x] **Two Google Jobs backends** - `browser` (Camoufox renders the panel and
      parses the DOM; default) and `service` (local google-scraper `/jobs` API);
      `--google-jobs-mode` / `--google-jobs-url`
- [x] **Direct apply links from the panel** - `/goto?url=...` tokens are resolved
      inside the browser session (plain HTTP gets 400); employer links are
      preferred over LinkedIn / Naukri / Indeed / Jooble / BeBee reposts
- [x] **Google Jobs 12h cache** (`data/google_jobs_cache/`) - warm runs skip the
      browser; `--no-google-jobs-cache` forces a re-render
- [x] **Vendored google-scraper** at `vendor/google-scraper/` with a Python 3.12
      venv + Camoufox browser; `jobs_batch.py` batch helper (fresh browser every
      8 queries, inter-query pause, wall retry after cooldown, partial results
      cached)
- [x] Scrape-loop integration: `google_jobs` skipped in the board loop, counted
      in `total_units`, advanced per query, written to `google_jobs.csv`, and
      shown in Run Info (`mode`, `service`, `location`, `queries`)
- [x] Discovery guard: SerpAPI discovery is skipped when no board site is
      enabled, so `--sites google_jobs` spends zero credits
- [x] Aggregator board blocklist (`lever,jobgether`) applied when loading and
      discovering boards; the cached row was purged (yield 28 → 7 genuine roles)
- [x] **Tier 1 ATS sources** - SmartRecruiters, Workable, Recruitee, Teamtailor,
      Personio and Breezy HR adapters, all fed by the existing seed packs and
      discovery cache; discovery queries added for every new ATS
- [x] **Tier 1 remote feeds** - Remotive, Remote OK, Arbeitnow, We Work Remotely
      and Himalayas; single-request JSON/RSS, pseudo-board `feed`, capped by
      `MAX_FEED_JOBS`
- [x] **Internshala source** - server-rendered `/jobs/keywords-<term>` listing
      pages (no query strings, which robots.txt disallows), one page per title,
      capped by `MAX_INTERNSHALA_QUERIES`; parses title, company, city,
      stipend/salary, skills and relative posted chip; tagged `IN`
- [x] **Tier 2 India-specific boards** - Instahyre (`api/v1/job_search`,
      skill-filtered by AI / Machine Learning / Data Science, capped by
      `MAX_INSTAHYRE_JOBS`), Hirist (`gladiator.hirist.tech/job/search`, one
      query per title, capped by `MAX_HIRIST_QUERIES`) and Cutshort
      (server-rendered category pages parsed from `__NEXT_DATA__`, capped by
      `MAX_CUTSHORT_PAGES`). All rows are tagged `IN` and use the `feed`
      pseudo-board. Naukri (reCAPTCHA-gated API) and Foundit (`/middleware/`
      disallowed by robots.txt) are deliberately deferred
- [x] **Strict India-only output** - `INDIA_ONLY=1` (default) drops US, Canada
      and global-remote rows unless the posting proves India (country, Indian
      city, `India` in the raw location, or an `IN` hint); `--no-india-only`
      restores the old behaviour
- [x] **Tier 3.1 seen-jobs delta** - `data/state.db` stores a fingerprint per
      posting; `NEW THIS RUN` column, `new_jobs-<ts>.csv`, workbook
      `New This Run` sheet, and `seen/new/changed/closed/reopened` counters.
      Closure is scoped to boards fetched successfully this run
- [x] **Board health + HTTP cache moved to SQLite** (`cache_db.StateStore`) with
      `data/boards.csv` kept as a readable export; `data/seeds/*.csv` packs
- [x] **Host-aware jittered throttling** - sensitive hosts (Google, LinkedIn,
      Naukri, Indeed, SerpAPI) use `REQUEST_DELAY` + `DELAY_JITTER`; board hosts
      use the faster `BOARD_DELAY` + `BOARD_JITTER`
- [x] `parse_date_any` handles ISO, RFC-2822, epoch integers and Recruitee's
      `" UTC"` suffix

## Next - highest value

- [ ] **Parallel Google Jobs link resolution.** Cold runs spend ~12 minutes, and
      almost all of it is the sequential `/goto` redirect per job. Exporting the
      browser cookies and resolving 6 links over `requests` + a 6-thread pool
      took **2s** in a probe. Wire that into `jobs_batch.py` (fall back to the
      in-browser request context on failure).
- [ ] **Resolve each job id once.** The 34 titles overlap heavily (~300 cards →
      188 unique). Cache resolved apply links by `job id` inside the helper so a
      job found by "AI", "AI Engineer" and "GenAI" is resolved once.
- [ ] **Extend `APPLY_URL_AGGREGATORS`** with the reposts the panel exposes:
      `myinternships`, `jobrapido`, `jobaaj`, `jobleads`, `simplyhired`,
      `kitjob`, `efinancialcareers`. The helper already stops at the first
      non-aggregator, but the main picker still treats those hosts as employers.
- [ ] **Extract the real Workday site slug automatically.** A Workday board URL
      such as `https://erm.wd3.myworkdayjobs.com/ERM_Careers` works, but
      `.../Meijer` vs `.../MEIJER_External_Careers` does not. Today the slug is
      taken from the search result URL, so a mismatch 404s. Try candidate
      slugs from the board's own landing page before giving up.
- [ ] **Workday location facet.** The cxs API accepts
      `appliedFacets: {"locations": [...]}`, which would restrict each board to
      India *before* the local filter. Requires one extra request per board to
      read the facet ids.
- [ ] **Add LinkedIn / Naukri / Indeed** as sources. All three need either an
      official API or aggressive anti-bot handling - design a `Source` protocol
      so new boards plug in without touching the writers. Naukri's `jobapi/v3`
      returns `recaptcha required` without a browser session; Foundit's JSON
      endpoint is under `/middleware/`, which `robots.txt` disallows
- [ ] **Company-level Greenhouse/Lever/Ashby lists.** Some boards expose a
      second-level "all departments" endpoint; enumerating them avoids one
      request per board.
- [ ] **Order boards by freshness/yield.** `boards.csv` is scraped in
      alphabetical order, so a `MAX_BOARDS_PER_SITE` cap can cut off
      India-heavy boards. Rank by recent yield instead.

## Data quality

- [ ] **Level-of-entry ground truth.** Build a small hand-labelled set of ~50
      titles and measure precision/recall of the current rules, then tune.
      `Graduate` vs `Unspecified` is the weakest pair right now.
- [ ] **"Associate" in descriptions** is noisy (`associate with`, `associate
      team`). Currently only matched in titles - keep it that way, or add a
      `(?=.*(engineer|role|position))` lookahead.
- [ ] **City aliases.** `Bangalore` and `Bengaluru` are the same city but are
      reported as-is, which is correct but makes grouping harder. Add a
      `CANONICAL CITY` column, or map both to `Bengaluru`.
- [ ] **Multi-location postings** (`"San Francisco, CA | Seattle, WA"`) are
      currently treated as one string. Emit one row per location instead.
- [ ] **Remote jobs scoped to India** (`"Remote - India"`) are matched by
      country. Consider a `WORKPLACE TYPE` column (`Remote` / `Hybrid` /
      `On-site`) - the data is already present on Greenhouse, Ashby and Workday.
- [ ] **Seniority vs level of entry.** Two separate columns would be clearer:
      `LEVEL OF ENTRY` and `SENIORITY`. The current single column mixes them.
- [ ] **`Indore` has no boards near it** yet - the matrix includes it, but
      confirm the location keyword actually matches the strings ATS platforms
      use (`Indore, MP`, `Indore, Madhya Pradesh`).

## Output

- [ ] **Excel date typing.** `POSTED AT (UTC)` is currently a text cell. Write
      real Excel datetimes with a number format so sorting and filtering work.
- [x] **Excel hyperlinks** - make `JOB URL`, `APPLY URL` and `SOURCE PAGE`
      clickable.
- [ ] **A `Duplicates` sheet** for the same job posted on several boards.
- [x] **A `New This Run` sheet** comparing against the previous run's output
      (fingerprint set difference in `data/state.db`) so newly posted roles pop
      out; also written as `new_jobs-<ts>.csv` and the `NEW THIS RUN` column
- [ ] **A `Search Terms` sheet** mirroring the matrix CSV into the workbook so
      the result rows can be traced back to the term that found them.
- [ ] **CSV dialect note.** Files are written as UTF-8 with BOM so Excel opens
      them correctly; document that pandas should read with `encoding="utf-8-sig"`.

## Robustness

- [ ] **SerpAPI quota tracking** - count searches per run and stop cleanly at a
      configurable daily budget. (Implemented for a weekly budget of 100.)
- [x] **Checkpointing.** Board responses are checkpointed to `data/raw_cache/`,
      so an interrupted run resumes from whatever it already fetched.
- [ ] **Partial results after each board.** Write the CSVs incrementally so a
      crash at board 40 of 60 does not lose the in-memory work.
- [ ] **Per-board error log** written to `out/results/errors.log` instead of only
      printing to the console.
- [ ] **Retries with backoff for the board APIs** are already in place via
      `urllib3` `Retry`; add a circuit breaker for boards that consistently
      404 or rate-limit.
- [ ] **Schema drift detection.** Greenhouse, Ashby and Workday occasionally
      rename fields. Warn when a field that was present last run disappears.
- [ ] **Guard the matrix file.** If `data/search_terms.csv` is malformed (no
      location columns, no title rows), fall back to the defaults and say so
      instead of running with nothing.

## Scale

- [ ] **Async fetching** (`httpx` + `asyncio`) with a concurrency cap, keeping
      the same polite delay per host.
- [x] **Persistent job store** (SQLite) instead of re-scraping whole boards
      every run - `data/state.db` now keeps the seen-jobs history and the
      parsed-board/HTTP caches (only changed payloads are re-parsed).
- [ ] **Scheduling** - a daily run that diffs against the previous day and
      emails or notifies only new postings.
- [ ] **Deduplicate across boards** by title + company fingerprint, since
      Ashby/Greenhouse/Workday employers often mirror each other.

## Ops

- [ ] **Logging** with levels and a rotating file instead of `print`.
- [x] **Unit tests** for `parse_location`, `detect_level`, `matches_keyword`,
      `relative_posted_to_datetime`, `board_key_from_url`, `load_search_matrix`
      and `robust_average` -> `tests/test_parsers.py`
- [x] **Source + delta tests** -> `tests/test_sources.py` (ATS/feed/Internshala
      adapters, India-only filtering, seen-jobs delta); suite is now 123 tests,
      fully offline
- [ ] **Add `load_search_matrix` and `robust_average` to the test suite**
      (the current 123 cover the parsers, filters, writers, caches, sources,
      delta store, Google Jobs mapping and validation).
- [ ] **A `--dry-run`** mode that prints the plan (queries, boards, output
      files) without making any request.
- [ ] **Pre-commit hook** running the linter and the tests.
