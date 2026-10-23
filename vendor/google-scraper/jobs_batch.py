"""Render Google's jobs panel in Camoufox and dump the parsed jobs as JSON.

Why this exists: the service's normal /jobs path replays a minted identity
over curl.  On some networks Google answers every replay with /sorry, which
makes /jobs unusable even though a real browser renders the panel fine.  This
script skips the mint/replay dance and reads the rendered page directly.

Usage (must use the scraper venv, Python 3.12):
    python jobs_batch.py <payload.json> <out.json>

payload.json:
    {
      "queries": ["AI Engineer", ...],
      "country": "IN",
      "language": "en",
      "location": "India",
      "time_period": "week",      # optional, Google tbs= prefix
      "resolve": true,            # unwrap /goto apply links in the browser
      "chunk_size": 8,            # fresh browser every N queries
      "query_delay": 2.0,         # pause between queries (plus 0-1s jitter)
      "settle_seconds": 1.0,      # pause after each navigation
      "wall_cooldown": 30,        # seconds to wait before retrying a wall
      "wall_retries": 2,          # retries for one walled query, then skip it
      "max_walls": 4              # stop the whole batch after this many walls
    }

Progress goes to stdout ("progress <done>/<total> <count> <query>"); the
parsed jobs go to out.json.  The file is rewritten after every query, so a
timeout or a wall still leaves the jobs that already finished.
"""

import json
import random
import sys
import time
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from camoufox.sync_api import Camoufox  # noqa: E402
from google_search import serp_parsers as sp  # noqa: E402

HOME = "https://www.google.com/"
JOBS_URL = "https://www.google.com/search?"
SETTLE = 0.5
CARD_SELECTOR = 'a[href*="htidocid"]'
AGGREGATORS = (
    "linkedin.",
    "naukri.",
    "indeed.",
    "glassdoor.",
    "jooble.",
    "bebee.",
    "jobrapido.",
    "jobaaj.",
    "jobleads.",
    "simplyhired.",
    "shine.com",
    "kitjob.",
    "efinancialcareers.",
    "foundit.",
    "monster.",
    "timesjobs.",
    "instahyre.",
    "cutshort.",
    "wellfound.",
    "angel.co",
    "internshala.",
    "myinternships.",
    "hirect.",
    "apna.co",
    "workindia.",
)


def is_aggregator(link):
    lowered = (link or "").lower()
    return any(host in lowered for host in AGGREGATORS)


def jobs_url(query, country, language, location, time_period=None):
    params = {
        "q": f"{query} {location}".strip(),
        "udm": 8,
        "gl": country.lower(),
        "hl": language,
        "num": 10,
    }
    if time_period:
        params["tbs"] = f"qdr:{time_period[0]}"
    return JOBS_URL + urlencode(params)


def is_wall(page):
    url = (page.url or "").lower()
    if "/sorry" in url:
        return True
    try:
        body = (page.content() or "")[:20000].lower()
    except Exception:  # noqa: BLE001
        return False
    return "unusual traffic" in body or "our systems have detected" in body


def read_jobs(page):
    try:
        page.wait_for_selector(CARD_SELECTOR, timeout=15000)
    except Exception:  # noqa: BLE001 - no cards is not fatal
        pass
    return sp.parse_jobs(page.content()).get("jobs", [])


def resolve_link(ctx, link):
    """Follow a Google /goto token inside the browser context.

    The token is bound to the session cookies, so a plain HTTP client gets
    400.  max_redirects=0 returns the 302 with the real target.
    """
    if not link or "google.com/goto" not in link:
        return link
    try:
        response = ctx.request.get(link, max_redirects=0, timeout=30000)
    except Exception:  # noqa: BLE001
        return link
    location = response.headers.get("location")
    if location:
        return location
    if response.ok:
        return response.url
    return link


def resolve_links(ctx, jobs):
    """Resolve apply links until an employer URL is found.

    Most cards only expose an aggregator, so stop as soon as a non-aggregator
    target appears instead of paying for every link.
    """
    for job in jobs:
        entries = [e for e in job.get("apply_links") or [] if isinstance(e, dict)]
        for entry in entries[:3]:
            entry["link"] = resolve_link(ctx, entry.get("link"))
            if entry["link"] and not is_aggregator(entry["link"]):
                break
    return jobs


def scrape_chunk(queries, payload, done_before, total, on_query):
    country = payload.get("country", "IN")
    language = payload.get("language", "en")
    location = payload.get("location", "India")
    time_period = payload.get("time_period")
    resolve = payload.get("resolve", True)
    settle = max(0.0, float(payload.get("settle_seconds") or SETTLE))
    query_delay = max(0.0, float(payload.get("query_delay") or 0.0))
    found = []

    with Camoufox(headless=True, geoip=True, locale="en-IN", humanize=True) as browser:
        ctx = browser.new_context()
        page = ctx.new_page()
        page.goto(HOME, wait_until="domcontentloaded", timeout=90000)
        time.sleep(settle)
        for offset, query in enumerate(queries):
            try:
                page.goto(
                    jobs_url(query, country, language, location, time_period),
                    wait_until="domcontentloaded",
                    timeout=90000,
                )
            except Exception as exc:  # noqa: BLE001
                print(
                    f"log navigation failed for {query}: {type(exc).__name__}",
                    flush=True,
                )
                continue
            time.sleep(settle)
            if is_wall(page):
                print(f"log wall for {query} - restarting browser", flush=True)
                return found, True, offset
            jobs = read_jobs(page)
            if resolve:
                jobs = resolve_links(ctx, jobs)
            for job in jobs:
                job["query"] = query
            found.extend(jobs)
            done = done_before + offset + 1
            print(f"progress {done}/{total} {len(jobs)} {query}", flush=True)
            on_query(jobs)
            if query_delay:
                time.sleep(query_delay + random.uniform(0.0, 1.0))
    return found, False, len(queries)


def main():
    payload_path = Path(sys.argv[1])
    out_path = Path(sys.argv[2])
    payload = json.loads(payload_path.read_text(encoding="utf-8-sig"))
    queries = [q for q in payload.get("queries") or [] if str(q).strip()]
    chunk_size = max(1, int(payload.get("chunk_size") or 15))
    wall_cooldown = max(0.0, float(payload.get("wall_cooldown") or 45.0))
    wall_retries = max(0, int(payload.get("wall_retries") or 2))
    max_walls = max(1, int(payload.get("max_walls") or 4))
    total = len(queries)
    jobs = []
    done = 0
    error = None
    walls = 0

    def dump(error=error):
        out_path.write_text(
            json.dumps(
                {"jobs": jobs, "error": error, "queries": total}, ensure_ascii=False
            ),
            encoding="utf-8",
        )

    dump()

    def on_query(found):
        jobs.extend(found)
        dump()

    for start in range(0, total, chunk_size):
        chunk = queries[start : start + chunk_size]
        cursor = 0
        attempts = 0
        while cursor < len(chunk):
            try:
                found, walled, completed = scrape_chunk(
                    chunk[cursor:], payload, done, total, on_query
                )
            except Exception as exc:  # noqa: BLE001 - report, keep the chunks done so far
                error = f"{type(exc).__name__}: {exc}"
                print(f"log chunk failed: {error}", flush=True)
                dump(error=error)
                break
            done += completed
            cursor += completed
            if not walled:
                break
            walls += 1
            attempts += 1
            if walls > max_walls:
                error = "Google stopped serving the jobs panel (captcha/wall)"
                print(f"log {error}", flush=True)
                dump(error=error)
                break
            if attempts > wall_retries:
                print(
                    f"log skipping {chunk[cursor]} after {attempts - 1} wall(s)",
                    flush=True,
                )
                done += 1
                cursor += 1
                attempts = 0
                continue
            print(
                f"log cooling down {wall_cooldown:.0f}s before retrying "
                f"{chunk[cursor]}",
                flush=True,
            )
            time.sleep(wall_cooldown)
        if error:
            break

    dump(error=error)


if __name__ == "__main__":
    main()
