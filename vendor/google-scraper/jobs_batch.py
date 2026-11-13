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
      "resolve": true,            # unwrap /goto apply links
      "link_cache": "links.json", # persistent /goto -> target cache (optional)
      "link_cache_days": 14,      # drop cached resolutions older than this
      "resolve_workers": 8,       # parallel HTTP resolutions per chunk
      "resolve_timeout": 15,      # seconds per HTTP resolution
      "browser_resolve_limit": 80,# in-browser fallbacks per chunk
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
import os
import random
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlparse

import requests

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


def resolve_link(ctx, link, timeout_ms=12000):
    """Follow a Google /goto token inside the browser context.

    The token is bound to the session cookies, so a plain HTTP client gets
    400.  max_redirects=0 returns the 302 with the real target.
    """
    if not link or "google.com/goto" not in link:
        return link
    try:
        response = ctx.request.get(link, max_redirects=0, timeout=timeout_ms)
    except Exception:  # noqa: BLE001
        return link
    location = response.headers.get("location")
    if location:
        return location
    if response.ok:
        return response.url
    return link


GOOGLE_HOST_SUFFIXES = (
    "google.com",
    "googleadservices.com",
    "googleusercontent.com",
    "gstatic.com",
)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
RESOLVE_DEBUG = os.environ.get("JOBS_RESOLVE_DEBUG") == "1"


def is_google_host(host):
    """True for google.com and its country domains (google.co.in, google.de)."""
    host = (host or "").lower().split(":")[0]
    if not host:
        return False
    if any(host == suffix or host.endswith("." + suffix) for suffix in GOOGLE_HOST_SUFFIXES):
        return True
    return bool(re.fullmatch(r"(?:www\.)?google\.[a-z]{2,3}(?:\.[a-z]{2})?", host))


def is_google_form_url(link):
    """True for a Google Form - Google-hosted, but still a real apply form."""
    if not link:
        return False
    try:
        parsed = urlparse(link)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = parsed.netloc.lower().split(":")[0]
    if host in ("forms.gle", "www.forms.gle", "forms.google.com", "www.forms.google.com"):
        return True
    return is_google_host(host) and (parsed.path or "").lower().startswith("/forms")


def is_usable_apply_link(link):
    """A real employer/aggregator URL - never a Google panel or redirect."""
    if not link:
        return False
    try:
        parsed = urlparse(link)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = parsed.netloc.lower().split(":")[0]
    if not host:
        return False
    return not is_google_host(host) or is_google_form_url(link)


def browser_cookie_dict(ctx):
    """Cookies from the live context, as a plain dict for requests."""
    try:
        cookies = ctx.cookies()
    except Exception:  # noqa: BLE001
        return {}
    jar = {}
    for cookie in cookies or []:
        name = cookie.get("name")
        value = cookie.get("value")
        domain = (cookie.get("domain") or "").lower()
        if not name or value is None:
            continue
        # google.com and its country domains share the same session.
        if "google" in domain or not domain:
            jar[name] = value
    return jar


def http_resolve_link(link, cookies=None, timeout=15.0):
    """Resolve a /goto token with requests by reading redirect headers.

    Redirects are *not* followed: the target host is often slow or blocks
    automated requests, and all we need is the URL.  The request is
    deliberately cookie-free - Google throttles a session after a few /goto
    calls and starts returning a delayed interstitial, while anonymous
    requests keep getting plain 302s.  Google-to-Google hops (including that
    interstitial) are followed manually until an employer URL appears.
    """
    headers = {
        "User-Agent": USER_AGENT,
        "Accept-Language": "en-IN,en;q=0.9",
    }
    current = link
    for _ in range(6):
        try:
            response = requests.get(
                current,
                headers=headers,
                timeout=timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            if RESOLVE_DEBUG:
                print(f"log http error {type(exc).__name__}: {exc}", flush=True)
            return ""
        location = response.headers.get("location") or ""
        if RESOLVE_DEBUG:
            print(
                f"log http {response.status_code} "
                f"loc={(location or response.url or '')[:100]}",
                flush=True,
            )
            if response.status_code == 200 and not location:
                preview = (response.text or "")[:240].replace("\n", " ")
                print(f"log http body {preview}", flush=True)
        if location:
            target = urljoin(current, location)
            if is_usable_apply_link(target):
                return target
            if is_google_host(urlparse(target).netloc):
                current = target
                continue
            return ""
        if response.status_code in (301, 302, 303, 307, 308):
            return ""
        if is_usable_apply_link(response.url):
            return response.url
        if not response.ok:
            return ""
        body = (response.text or "")[:20000]
        refresh = re.search(
            r'content=["\']\d+;\s*url=([^"\']+)', body, re.IGNORECASE
        )
        if refresh:
            next_url = urljoin(current, refresh.group(1).replace("&amp;", "&"))
            # A meta refresh can land on a Google Form, which is a real apply
            # target even though it is Google-hosted.
            if is_usable_apply_link(next_url):
                return next_url
            if is_google_host(urlparse(next_url).netloc):
                current = next_url
                continue
        meta = re.search(
            r'<meta[^>]+http-equiv=["\']?refresh["\']?[^>]+content=["\'][^"\']*url=([^"\'>\s]+)',
            body,
            re.IGNORECASE,
        )
        if meta and is_usable_apply_link(meta.group(1)):
            return meta.group(1)
        for candidate in re.findall(r'https?://[^\s"\'<>]+', body):
            candidate = candidate.replace("&amp;", "&")
            if is_usable_apply_link(candidate):
                return candidate
        return ""
    return ""


def cached_target(cache, link):
    entry = cache.get(link)
    if isinstance(entry, dict):
        target = entry.get("url") or ""
    else:
        target = entry or ""
    return target if is_usable_apply_link(target) else ""


def load_link_cache(path, max_age_days=14):
    """Load the persistent /goto -> target map, dropping stale entries."""
    if not path:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    raw = data.get("resolved") if isinstance(data, dict) else {}
    if not isinstance(raw, dict):
        return {}
    cutoff = time.time() - max(0.0, max_age_days) * 86400
    cache = {}
    for link, entry in raw.items():
        if isinstance(entry, dict):
            target = entry.get("url") or ""
            stamp = entry.get("at") or 0
        else:
            target = entry or ""
            stamp = time.time()
        if not is_usable_apply_link(target):
            continue
        try:
            stamp = float(stamp)
        except (TypeError, ValueError):
            stamp = 0.0
        if max_age_days and stamp and stamp < cutoff:
            continue
        cache[link] = {"url": target, "at": stamp or time.time()}
    return cache


def save_link_cache(path, cache):
    if not path:
        return
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(
            json.dumps({"version": 1, "resolved": cache}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass


def resolve_links(ctx, jobs, link_cache=None, payload=None):
    """Resolve every apply link that still points at Google.

    Google's /goto tokens are opaque and session-bound.  A requests call with
    the browser's cookies resolves most of them in parallel; the remaining
    handful fall back to the live browser context.  Only usable targets are
    written back, and every success is cached for later runs.
    """
    payload = payload or {}
    link_cache = link_cache if link_cache is not None else {}
    workers = max(1, int(payload.get("resolve_workers") or 8))
    timeout = max(1.0, float(payload.get("resolve_timeout") or 15))
    browser_limit = int(payload.get("browser_resolve_limit", 80))

    pending = []
    for job in jobs:
        for entry in job.get("apply_links") or []:
            if not isinstance(entry, dict):
                continue
            link = (entry.get("link") or "").strip()
            if (
                link.startswith(("http://", "https://"))
                and not is_usable_apply_link(link)
            ):
                pending.append(link)
    pending = list(dict.fromkeys(pending))
    if not pending:
        return jobs

    resolved = {}
    for link in pending:
        target = cached_target(link_cache, link)
        if target:
            resolved[link] = target

    todo = [link for link in pending if link not in resolved]
    if todo:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(http_resolve_link, link, None, timeout): link
                for link in todo
            }
            for checked, future in enumerate(as_completed(futures), 1):
                link = futures[future]
                try:
                    target = future.result()
                except Exception:  # noqa: BLE001 - one bad link must not stop the rest
                    target = ""
                if is_usable_apply_link(target):
                    resolved[link] = target
                if checked % 10 == 0:
                    print(
                        f"log resolving apply links {checked}/{len(todo)}",
                        flush=True,
                    )
    if RESOLVE_DEBUG:
        cached_count = len(pending) - len(todo)
        print(
            f"log resolver pending={len(pending)} cached={cached_count} "
            f"http={len(resolved) - cached_count}/{len(todo)}",
            flush=True,
        )

    remaining = [link for link in todo if link not in resolved]
    if browser_limit > 0:
        remaining = remaining[:browser_limit]
    # Bounded, chatty loop: the parent kills a helper that goes quiet, and one
    # slow /goto must not turn a query into minutes of silence.
    budget = max(5.0, float(payload.get("browser_resolve_seconds") or 45))
    started = time.monotonic()
    total_remaining = len(remaining)
    for index, link in enumerate(remaining, 1):
        if time.monotonic() - started > budget:
            print(
                f"log apply link budget used up after {index - 1}/{total_remaining}",
                flush=True,
            )
            break
        target = resolve_link(ctx, link)
        if RESOLVE_DEBUG:
            print(f"log browser {(target or '')[:100]}", flush=True)
        if is_usable_apply_link(target):
            resolved[link] = target
        if index % 5 == 0 or index == total_remaining:
            print(
                f"log resolving apply links {index}/{total_remaining}",
                flush=True,
            )

    stamp = time.time()
    for job in jobs:
        for entry in job.get("apply_links") or []:
            if not isinstance(entry, dict):
                continue
            link = (entry.get("link") or "").strip()
            target = resolved.get(link)
            if target:
                entry["link"] = target
    for link, target in resolved.items():
        link_cache[link] = {"url": target, "at": stamp}

    print(
        f"log apply links resolved {len(resolved)}/{len(pending)}",
        flush=True,
    )
    return jobs


def scrape_chunk(queries, payload, done_before, total, on_query, link_cache=None):
    country = payload.get("country", "IN")
    language = payload.get("language", "en")
    location = payload.get("location", "India")
    time_period = payload.get("time_period")
    resolve = payload.get("resolve", True)
    link_cache_path = payload.get("link_cache")
    settle = max(0.0, float(payload.get("settle_seconds") or SETTLE))
    query_delay = max(0.0, float(payload.get("query_delay") or 0.0))
    if link_cache is None:
        link_cache = {}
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
                jobs = resolve_links(ctx, jobs, link_cache, payload)
                save_link_cache(link_cache_path, link_cache)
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
    link_cache_path = payload.get("link_cache")
    link_cache = load_link_cache(
        link_cache_path, float(payload.get("link_cache_days") or 14)
    )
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
                    chunk[cursor:], payload, done, total, on_query, link_cache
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
    save_link_cache(link_cache_path, link_cache)


if __name__ == "__main__":
    main()
