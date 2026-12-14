"""Job fit scoring.

Pure, file-free scoring so it can be used by the scraper and re-run over
saved CSVs.  ``score_job`` accepts either a ``main.Job`` dataclass or a
CSV-style mapping (for example a row from ``out/results/*.csv``).

Scoring subtracts 5 points for every calendar day older than today; a job
without a date is treated as one day old.  A job older than ``stale_days``
calendar days is floored at ``stale_score`` so stale rows still keep their
relative order.  The feedback loop later loads
``data/weights.json`` over ``DEFAULT_WEIGHTS`` and passes it in; this module
never reads or writes files itself.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone


DEFAULT_WEIGHTS = {
    "components": {
        "skills": 40,
        "level": 20,
        "india_city": 15,
        "apply": 10,
    },
    "skill_terms": {
        "python": 1.0,
        "sql": 1.0,
        "pytorch": 1.0,
        "tensorflow": 1.0,
        "scikit-learn": 1.0,
        "pandas": 1.0,
        "numpy": 1.0,
        "machine learning": 1.0,
        "deep learning": 1.0,
        "generative ai": 1.0,
        "llm": 1.0,
        "nlp": 1.0,
        "computer vision": 1.0,
        "mlops": 1.0,
        "data pipeline": 1.0,
        "statistics": 0.8,
        "excel": 0.5,
    },
    "level_scores": {
        "intern": 0.7,
        "graduate": 0.9,
        "junior": 1.0,
        "entry level": 1.0,
        "associate": 0.9,
        "unspecified": 0.5,
        "mid-level": 0.2,
        "senior": 0.0,
        "lead": 0.0,
    },
    "preferred_cities": [
        "bengaluru",
        "bangalore",
        "hyderabad",
        "pune",
        "chennai",
        "indore",
    ],
    "india_cities": [
        "bengaluru", "bangalore", "hyderabad", "pune", "chennai", "indore",
        "gurugram", "gurgaon", "noida", "greater noida", "delhi", "new delhi",
        "mumbai", "navi mumbai", "kolkata", "ahmedabad", "jaipur", "kochi",
        "cochin", "coimbatore", "thiruvananthapuram", "trivandrum",
        "chandigarh", "mohali", "lucknow", "nagpur", "mysore", "mysuru",
        "visakhapatnam", "vizag", "vijayawada", "bhubaneswar", "gandhinagar",
        "surat", "nashik", "madurai", "tiruchirappalli", "warangal", "patna",
        "ranchi", "guwahati", "goa", "panaji",
    ],
    "unknown_city_score": 0.3,
    # Jobs without a date are treated as this many days old.
    "unknown_date_days": 1,
    # Direct score penalty per calendar day older than today.
    "daily_penalty": 5.0,
    # Jobs older than this many calendar days get a flat score.
    "stale_days": 4,
    "stale_score": 10.0,
    "skills_saturation": 3.0,
}


def score_job(job, weights=DEFAULT_WEIGHTS) -> float:
    """Return a 0-100 fit score for one job.

    ``job`` may be a ``main.Job`` dataclass or a mapping using either the
    dataclass field names or the CSV headers.  Missing fields simply score
    zero for their component instead of raising.
    """

    def value(*names):
        """First non-empty value across dataclass fields / CSV headers."""
        for name in names:
            if hasattr(job, "get"):
                found = job.get(name)
            else:
                found = getattr(job, name, None)
            if found not in (None, ""):
                return found
        return ""

    title = str(value("title", "JOB POSITION", "ROLE", "TITLE"))
    matched_title = str(value("matched_title", "MATCHED TITLE KEYWORD"))
    description = str(value("description", "DESCRIPTION"))
    level = str(value("level", "LEVEL OF ENTRY", "LEVEL"))
    posted = str(
        value(
            "posted_at_utc",
            "POSTED AT (UTC)",
            "posted_date",
            "POSTED DATE",
            "POSTED",
        )
    )
    city = str(value("city", "CITY"))
    country = str(value("country", "COUNTRY"))
    location = str(value("location_raw", "LOCATION (RAW)", "LOCATION"))
    form_url = str(value("form_url", "GOOGLE FORM"))
    apply_url = str(value("apply_url", "APPLY URL"))
    job_url = str(value("job_url", "JOB URL"))

    # --- Skills -----------------------------------------------------------------
    haystack = f"{title} {matched_title} {description}".lower()
    matched_weight = 0.0
    for term, term_weight in (weights.get("skill_terms") or {}).items():
        pattern = r"(?<![a-z0-9])" + re.escape(str(term).lower()) + r"(?![a-z0-9])"
        if re.search(pattern, haystack):
            matched_weight += float(term_weight)
    saturation = float(weights.get("skills_saturation", 3.0)) or 1.0
    skills_score = min(1.0, matched_weight / saturation)

    # --- Level ------------------------------------------------------------------
    level_key = re.sub(r"\s+", " ", level.strip().lower())
    level_scores = weights.get("level_scores") or {}
    level_score = float(level_scores.get(level_key, 0.5))

    # --- Age --------------------------------------------------------------------
    posted_dt = None
    if posted:
        try:
            posted_dt = datetime.fromisoformat(posted.replace("Z", "+00:00"))
        except ValueError:
            try:
                posted_dt = datetime.strptime(posted[:10], "%Y-%m-%d")
            except ValueError:
                posted_dt = None
    now = datetime.now(timezone.utc)
    if posted_dt is None:
        calendar_days_old = max(0, int(weights.get("unknown_date_days", 1)))
    else:
        if posted_dt.tzinfo is None:
            posted_dt = posted_dt.replace(tzinfo=timezone.utc)
        calendar_days_old = max(0, (now.date() - posted_dt.date()).days)

    # --- India / preferred city -------------------------------------------------
    preferred = [str(name).lower() for name in (weights.get("preferred_cities") or [])]
    india_cities = [str(name).lower() for name in (weights.get("india_cities") or [])]
    city_key = city.strip().lower()
    location_key = location.strip().lower()
    country_key = country.strip().lower()
    india_markers = ("india", "indian", "bharat")
    is_india = (
        any(marker in country_key for marker in india_markers)
        or any(marker in location_key for marker in india_markers)
        or any(name in city_key for name in india_cities)
    )
    city_or_location = city_key or location_key
    is_remote = not city_key or any(
        marker in city_key
        for marker in ("remote", "anywhere", "wfh", "work from home")
    )
    if any(name in city_or_location for name in preferred):
        city_score = 1.0
    elif is_india and not is_remote:
        city_score = 0.6
    elif is_india:
        city_score = 0.4
    elif not country_key and not location_key and (not city_key or is_remote):
        # The apply-list export carries no country/location column. Its geography
        # is unknown here, so give neutral credit instead of treating it as foreign.
        city_score = float(weights.get("unknown_city_score", 0.3))
    else:
        city_score = 0.0

    # --- Form / apply link ------------------------------------------------------
    form_key = form_url.strip().lower()
    apply_key = apply_url.strip().lower()
    is_google_form = (
        bool(form_key)
        or "forms.gle" in apply_key
        or "docs.google.com/forms" in apply_key
    )
    if is_google_form:
        apply_score = 1.0
    elif apply_key:
        apply_score = 0.75
    elif job_url.strip():
        apply_score = 0.25
    else:
        apply_score = 0.0

    # --- Weighted total ---------------------------------------------------------
    components = weights.get("components") or {}
    scores = {
        "skills": skills_score,
        "level": level_score,
        "india_city": city_score,
        "apply": apply_score,
    }
    total_weight = sum(float(components.get(key, 0.0)) for key in scores)
    if total_weight <= 0:
        return 0.0
    total = sum(scores[key] * float(components.get(key, 0.0)) for key in scores)

    stale_days = int(weights.get("stale_days", 4))
    stale_score = float(weights.get("stale_score", 10.0))
    daily_penalty = float(weights.get("daily_penalty", 5.0)) * calendar_days_old
    raw = 100.0 * total / total_weight - daily_penalty
    # A posting older than stale_days is floored at stale_score rather than
    # collapsed to one identical flat value: that keeps stale rows ranked
    # against each other (a 5-day-old role still beats a 20-day-old one)
    # instead of producing dozens of tied 10.0s.
    floor = stale_score if calendar_days_old > stale_days else 0.0
    return round(min(100.0, max(floor, raw)), 1)
