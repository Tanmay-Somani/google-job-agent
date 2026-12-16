# TODO

## Done

- [x] **Title relevance** - weak `AI`/`ML` guard plus negative title filters drop
      `AI Video Editor`, `AI Content Creator`, SEO/BD/trainer rows without losing
      `AI Engineer`, `AI/ML` or `AI Agent Development`
- [x] **Query-title priority** - keyword sources (Internshala, Hirist, Cutshort)
      search software/data-engineering titles first via `QUERY_TITLES` instead of
      spending the whole budget on the AI/DS head of the matrix
- [x] **Kept-yield board ordering** - boards that produced a kept posting in the
      last 30 days outrank raw-volume boards; currently-failing boards sink
- [x] **Experience-band levels** - descriptions stating `0-2 years` / `1-3 yrs`
      now resolve to Entry Level / Junior
- [x] **Stale score keeps order** - floored decay instead of a flat 10.0 tie
- [x] **Visa heuristic hardening** - hedged refusals (`unable to sponsor`,
      `not guaranteed`, `not for every role`) and EEO boilerplate are rejected
- [x] Greenhouse adapter (`boards-api.greenhouse.io`) with `content=true` descriptions
- [x] Lever adapter (`api.lever.co/v0/postings/{board}`)
- [x] Ashby adapter (`api.ashbyhq.com/posting-api/job-board/{board}`)
- [x] Workday adapter (`/wday/cxs/{tenant}/{site}/jobs` + per-job detail)
- [x] Seed board list + `data/boards.csv` cache that accumulates across runs
- [x] Title and location keyword matching
- [x] Level-of-entry labelling (title rules first, stricter description rules second)
- [x] Country and city parsing from raw location strings + board-provided hints
- [x] Precise timestamps: `POSTED AT (UTC)`, `UPDATED AT (UTC)`, `RETRIEVED AT (UTC)`, `RETRIEVED AT (LOCAL)`
- [x] One CSV per site + combined Excel workbook (`Run Info`, `Summary`, per-site sheets, `All Jobs`)
- [x] `.env` loader for local `KEY=value` overrides
- [x] CLI flags for titles, locations, sites, delay, output dir, quick mode
- [x] `rich` console: progress bar, elapsed time, live ETA column, results table
- [x] Run history in `data/run_history.json`; ETA = average of previous runs with
      outliers removed (1.5 x IQR fence), then refined by the live observed rate
- [x] Search term matrix in `data/search_terms.csv` (title rows x location columns,
      `1`/`0` cells) - the single file the user edits; no CLI arguments needed
- [x] Per-title location sets: a title only accepts the locations enabled for it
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
      `GOOGLE FORM` column, and used as `APPLY URL` when nothing else exists
- [x] **jobfound.org source (`jobfound`)** - reads the public Atom feed
      `https://jobfound.org/feeds/jobs` (200 newest entries) with
      `xml.etree.ElementTree`; maps the employer apply link, company, real
      published timestamp, location / job-type categories and posting HTML;
      strips jobfound referral tags; one request per run, no browser, no cache
- [x] **Zendesk Workday seed** - `zendesk.wd1.myworkdayjobs.com/zendesk` added to
      `SEED_BOARDS["workday"]` (verified: 143 postings for "AI")
- [x] `out/results/india_remote_all.csv` - entry-level India / remote-India postings the
      title filter rejected (senior, lead and mid-level still excluded)
- [x] Freshness filter: drop board postings older than `MAX_AGE_DAYS=14`
- [x] Raw response cache in `data/raw_cache/` (6h TTL) - repeat runs are ~5x faster
- [x] Validation gate + `out/results/validation_report.txt` before results are shipped
- [x] Advisory `robots.txt` check per host (reported, never enforced)
- [x] Offline unit tests (`tests/test_parsers.py`, `tests/test_sources.py`,
      `tests/test_phase1.py`, `tests/test_board_health.py`, `tests/test_growth.py`,
      177 tests + 9 subtests, stdlib `unittest`)
- [x] Fix: a Workday *job* URL was cached as a board slug, costing 34 failed
      requests per bad board; now rejected and aborted after one request
- [x] Fix: Workday `422` is treated as a dead board (wrong `wdN` data centre or
      retired tenant) and reported once, not once per search term; the site is
      now the first path segment, so `/APTIV_CAREERS/job/.../apply`,
      `/en-US/{site}/job/...` and `/wday/cxs/{tenant}/{site}/jobs` all resolve.
      Seed pack refreshed: PwC, PayPal, Cigna and Qualcomm slugs/pods fixed;
      EY, Deloitte, KPMG, ServiceNow, CVS, Humana and UnitedHealth dropped
      (they left Workday, mostly for Phenom/SuccessFactors)
- [x] Fix: Workday now searches 9 short terms instead of all 34 titles per board
- [x] **Speed pass (~1h -> minutes)** - the request delay is now per host instead
      of one global clock (that serialised the entire run) and `SCRAPE_WORKERS`
      defaults to 16
- [x] Fix: `boards.csv` reader tolerates a UTF-8 BOM
- [x] Fix: freshness filter and validator now share one exact cutoff
- [x] Fix: freelance / AI-trainer / annotation gigs excluded from the title match
- [x] Excel hyperlinks on `JOB URL`, `APPLY URL`, `SOURCE PAGE`; `auto_filter` covers every row
- [x] Aggregator board blocklist (`lever,jobgether`) applied when loading and
      harvesting boards; the cached row was purged (yield 28 → 7 genuine roles)
- [x] **Tier 1 ATS sources** - SmartRecruiters, Workable, Recruitee, Teamtailor,
      Personio and Breezy HR adapters, all fed by the existing seed packs and
      board cache
- [x] **Tier 1 remote feeds** - Remotive, Remote OK, Arbeitnow, We Work Remotely
      and Himalayas; single-request JSON/RSS, pseudo-board `feed`, capped by
      `MAX_FEED_JOBS`
- [x] **Internshala source** - server-rendered `/jobs/keywords-<term>` listing
      pages (no query strings, which robots.txt disallows), one page per title,
      capped by `MAX_INTERNSHALA_QUERIES`; parses title, company, city,
      stipend/salary, skills and relative posted chip; tagged `IN`
- [x] **Tier 2 India-specific boards** - Hirist (`gladiator.hirist.tech/job/search`, one
      query per title, capped by `MAX_HIRIST_QUERIES`) and Cutshort
      (server-rendered category pages parsed from `__NEXT_DATA__`, capped by
      `MAX_CUTSHORT_PAGES`). All rows are tagged `IN` and use the `feed`
      pseudo-board. Naukri (reCAPTCHA-gated API) and Foundit (`/middleware/`
      disallowed by robots.txt) are deliberately deferred
- [x] **Strict India-only output** - `INDIA_ONLY=1` (default) drops US, Canada
      and global-remote rows unless the posting proves India (country, Indian
      city, `India` in the raw location, or an `IN` hint); `--no-india-only`
      restores the old behaviour
- [x] **Opt-in US visa-friendly output** - `US_VISA_FRIENDLY=1` (or
      `--us-visa-friendly`) keeps US roles whose text signals sponsorship /
      H-1B / OPT / CPT, while explicit "no sponsorship" or citizenship-only
      language still drops them; tagged `US (visa-friendly)`
- [x] **Tier 3.1 seen-jobs delta** - `data/state.db` stores a fingerprint per
      posting; `NEW THIS RUN` column, `new_jobs-<ts>.csv`, workbook
      `New This Run` sheet, and `seen/new/changed/closed/reopened` counters.
      Closure is scoped to boards fetched successfully this run
- [x] **Board health + HTTP cache moved to SQLite** (`cache_db.StateStore`) with
      `data/boards.csv` kept as a readable export; `data/seeds/*.csv` packs
- [x] **Host-aware jittered throttling** - sensitive hosts (LinkedIn, Naukri,
      Indeed) use `REQUEST_DELAY` + `DELAY_JITTER`; board hosts use the faster
      `BOARD_DELAY` + `BOARD_JITTER`
- [x] **Self-evolving growth backbone** - per-run/source telemetry, a persistent
      company registry, a candidate-board queue mined from stored jobs / raw
      cache / `data/companies.txt`, capped polite probes that promote only live
      boards, and a proven / exploration / recovery board budget. Dead candidates
      are marked `dead`, never deleted; manual CSV/DB overrides stay authoritative
- [x] **Source telemetry export** - `out/results/source_yield.csv` plus the
      `source_stats` table record scraped / kept / unique companies / apply links /
      detail failures / requests / duration / error per run, site, board and query
- [x] **Non-destructive schema growth** - old `state.db` files gain board health
      and growth columns in place; no DB deletion or rebuild
- [x] Offline tests for the growth layer -> `tests/test_growth.py`
- [x] `parse_date_any` handles ISO, RFC-2822, epoch integers and Recruitee's
      `" UTC"` suffix

## Next - highest value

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
- [x] **Order boards by freshness/yield.** Boards are ranked by kept roles per
      request with an exploration / recovery budget, so a `MAX_BOARDS_PER_SITE`
      cap no longer cuts off India-heavy boards.
- [ ] **More roles per company.** When one employer exposes several ATS boards
      or departments, fetch all relevant ones instead of stopping at the first
      live board.
- [ ] **Value-ranked detail fetching.** Spend the per-board detail budget on
      postings most likely to be kept, rather than the first N related titles.
- [ ] **Query self-tuning.** Use `source_stats` / `source_yield.csv` to demote
      queries that never contribute kept roles and promote productive ones.
- [ ] **Feedback scoring.** Feed `NEW`, kept and apply outcomes back into the
      company/board confidence scores.
- [ ] **Dedicated `--evolve` mode.** Run harvesting/probing/telemetry reporting
      without a full scrape.
- [x] **Contact workflow (Option A, manual).** Generate a per-company contact
      research template (recruiter / hiring manager / one-level-senior), import a
      filled CSV into `state.db`, and export the top 3 contacts per company.
- [x] **Offline contact evidence.** `contacts.py` mines stored job descriptions
      and cached payloads for labelled names, reporting lines, emails and public
      LinkedIn URLs. Advisory clues land in `contact_evidence`; every normal run
      also adds a **Companies & Contacts** sheet to `jobs.xlsx`, one row per
      final-result company, with manual rows authoritative. No network calls,
      LinkedIn login, or guessed emails.
- [ ] **Contact discovery providers (opt-in).** Add API/search providers for
      automatic contact finding (needs explicit keys/source policy).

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
- [x] **Deduplicate across boards** by title + company fingerprint - the
      `job_content` table remembers the first posting per company+title, so
      relists under a new job id (common on Internshala foundations) and
      mirrored board rows are hidden after their first appearance.

## Ops

- [ ] **Logging** with levels and a rotating file instead of `print`.
- [x] **Unit tests** for `parse_location`, `detect_level`, `matches_keyword`,
      `relative_posted_to_datetime`, `board_key_from_url`, `load_search_matrix`
      and `robust_average` -> `tests/test_parsers.py`
- [x] **Source + delta tests** -> `tests/test_sources.py` (ATS/feed/Internshala
      adapters, India-only filtering, seen-jobs delta); full suite is now
      177 tests + 9 subtests, fully offline
- [ ] **Add `load_search_matrix` and `robust_average` to the test suite**
      (the current 128 cover the parsers, filters, writers, caches, sources,
      delta store and validation).
- [ ] **A `--dry-run`** mode that prints the plan (queries, boards, output
      files) without making any request.
- [ ] **Pre-commit hook** running the linter and the tests.
