"""Guest profile from public reviews, stored only as derived, non-personal fields.

The review text is kept only in data/reviews_pending.jsonl until the Saturday
AI analysis classifies it; then it is deleted (see ai.py).

For each review we keep: listing, date, language, origin bucket (Bogotá, rest of
Colombia, abroad), country when abroad, and Airbnb's single highlight (length of
stay or type of trip). Never the reviewer's name, photo, city, profile or ID.
A one-way hash of the review ID avoids storing the same review twice.
"""
from __future__ import annotations

import csv
import hashlib
import json
import random
import re
import time
import unicodedata
from datetime import date, datetime, timedelta

from .config import DATA_DIR, REVIEWS_CSV, Listing
from .storage import append_rows, log

REVIEWS_URL = "https://www.airbnb.com.co/rooms/{listing_id}/reviews?currency=COP"
REVIEW_FIELDS = ["review_key", "label", "listing_id", "review_date", "language",
                 "origin", "country", "stay", "trip", "captured_on", "rating"]
PENDING_JSONL = DATA_DIR / "reviews_pending.jsonl"   # text waiting for the AI analysis; deleted once analysed
RATING_KEYS = ("rating", "reviewRating", "starRating", "overallRating")
WINDOW_DAYS = 182  # guest profile window: about 6 months
MAX_REVIEWS = 100  # per listing and run: the most recent ones (setting reviews_max)
PAGE_SIZE = 24     # reviews Airbnb sends per page

US_STATES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware",
    "florida", "georgia", "hawaii", "hawai", "idaho", "illinois", "indiana", "iowa", "kansas",
    "kentucky", "luisiana", "louisiana", "maine", "maryland", "massachusetts", "michigan",
    "minnesota", "misisipi", "mississippi", "misuri", "missouri", "montana", "nebraska", "nevada",
    "nuevo hampshire", "new hampshire", "nueva jersey", "new jersey", "nuevo mexico", "new mexico",
    "nueva york", "new york", "carolina del norte", "north carolina", "dakota del norte",
    "north dakota", "ohio", "oklahoma", "oregon", "pensilvania", "pennsylvania", "rhode island",
    "carolina del sur", "south carolina", "dakota del sur", "south dakota", "tennessee", "texas",
    "utah", "vermont", "virginia", "washington", "virginia occidental", "west virginia",
    "wisconsin", "wyoming", "distrito de columbia", "district of columbia", "puerto rico",
}
CA_PROVINCES = {
    "ontario", "quebec", "columbia britanica", "british columbia", "alberta", "manitoba",
    "saskatchewan", "nueva escocia", "nova scotia", "nuevo brunswick", "new brunswick",
}


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    return " ".join(text.lower().split())


def classify_location(text: str) -> tuple[str, str]:
    """('bogota' | 'colombia' | 'exterior' | 'sin_dato', country when abroad).

    "Miami, Florida" -> abroad, United States. "8 años en Airbnb" (tenure shown
    instead of a location) -> no data. The city itself is never kept.
    """
    parts = [p.strip() for p in (text or "").split(",") if p.strip()]
    if not parts or "airbnb" in _plain(text):
        return "sin_dato", ""
    last, first = _plain(parts[-1]), _plain(parts[0])
    if last == "colombia" or first.startswith("bogot"):
        return ("bogota" if first.startswith("bogot") else "colombia"), ""
    if last in US_STATES or last in {"estados unidos", "united states", "usa", "ee. uu.", "eeuu"}:
        return "exterior", "Estados Unidos"
    if last in CA_PROVINCES or last in {"canada"}:
        return "exterior", "Canadá"
    return "exterior", parts[-1]


def classify_highlight(kind: str, text: str) -> tuple[str, str]:
    """(stay, trip) from Airbnb's single highlight; only one of them is ever filled."""
    t = _plain(text)
    if kind == "LENGTH_OF_STAY" or "estadia" in t or "stay" in t:
        if "mas de una semana" in t or "over a week" in t:
            return "mas_semana", ""
        if "semana" in t or "week" in t:
            return "semana", ""
        if "varias" in t or "few" in t:
            return "varias", ""
        if "una noche" in t or "one night" in t:
            return "una", ""
        return "", ""
    if kind == "TYPE_OF_TRIP" or t:
        if "mascota" in t or "pet" in t:
            return "", "mascota"
        if "nin" in t or "kid" in t or "famil" in t:
            return "", "ninos"
        if "grupo" in t or "group" in t:
            return "", "grupo"
    return "", ""


def _review_objects(obj):
    if isinstance(obj, dict):
        if "createdAt" in obj and ({"comments", "localizedReview", "language", "reviewer"} & set(obj)):
            yield obj
            return
        for value in obj.values():
            yield from _review_objects(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _review_objects(value)


def review_key(listing_id: str, review: dict) -> str:
    """One-way hash of the review ID, used only to avoid storing a review twice."""
    raw_id = str(review.get("id") or review.get("reviewId") or (review.get("createdAt", "") + str(review.get("comments", ""))[:80]))
    return hashlib.sha1(f"{listing_id}:{raw_id}".encode()).hexdigest()[:16]


def _rating(review: dict) -> str:
    for k in RATING_KEYS:
        v = review.get(k)
        if isinstance(v, (int, float)) and 0 < v <= 5:
            return str(v)
    return ""


def _text(review: dict) -> str:
    for k in ("comments", "localizedReview", "reviewText"):
        v = review.get(k)
        if isinstance(v, dict):
            v = v.get("comments") or v.get("text") or ""
        if isinstance(v, str) and v.strip():
            return " ".join(v.split())[:1500]
    return ""


def ensure_schema() -> None:
    """Add columns introduced later (rating) to an existing reviews.csv."""
    if not REVIEWS_CSV.exists():
        return
    with REVIEWS_CSV.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames == REVIEW_FIELDS:
            return
        rows = list(reader)
    with REVIEWS_CSV.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=REVIEW_FIELDS)
        w.writeheader()
        w.writerows({k: r.get(k, "") for k in REVIEW_FIELDS} for r in rows)


def update_ratings(ratings: dict[str, str]) -> None:
    """Fill the rating of reviews already stored (used by the first re-read)."""
    if not ratings or not REVIEWS_CSV.exists():
        return
    ensure_schema()
    with REVIEWS_CSV.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    changed = False
    for r in rows:
        if not r.get("rating") and ratings.get(r["review_key"]):
            r["rating"] = ratings[r["review_key"]]; changed = True
    if changed:
        with REVIEWS_CSV.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=REVIEW_FIELDS)
            w.writeheader(); w.writerows(rows)


def add_pending(rows: list[dict]) -> None:
    """Queue review text for the AI analysis (only reviews not queued yet)."""
    rows = [r for r in rows if r.get("_text")]
    if not rows:
        return
    tagged = set()  # already analysed by the AI: never queue them again
    tags_csv = DATA_DIR / "review_tags.csv"
    if tags_csv.exists():
        with tags_csv.open(newline="", encoding="utf-8") as f:
            tagged = {r["review_key"] for r in csv.DictReader(f)}
    rows = [r for r in rows if r["review_key"] not in tagged]
    queued = set()
    if PENDING_JSONL.exists():
        queued = {json.loads(l)["review_key"] for l in PENDING_JSONL.read_text(encoding="utf-8").splitlines() if l.strip()}
    with PENDING_JSONL.open("a", encoding="utf-8") as f:
        for r in rows:
            if r["review_key"] in queued:
                continue
            f.write(json.dumps({"review_key": r["review_key"], "label": r["label"], "review_date": r["review_date"],
                                "language": r["language"], "rating": r.get("rating", ""), "text": r["_text"]},
                               ensure_ascii=False) + "\n")


def parse_reviews(payloads: list, label: str, listing_id: str, today: date) -> list[dict]:
    rows, seen = [], set()
    for review in (r for p in payloads for r in _review_objects(p)):
        key = review_key(listing_id, review)
        if key in seen:
            continue
        seen.add(key)
        origin, country = classify_location(review.get("localizedReviewerLocation") or "")
        stay, trip = classify_highlight(review.get("highlightType") or "", review.get("reviewHighlight") or "")
        lang = (review.get("language") or "").split("-")[0].lower()
        rows.append({"review_key": key, "label": label, "listing_id": listing_id,
                     "review_date": str(review.get("createdAt", ""))[:10], "language": lang,
                     "origin": origin, "country": country, "stay": stay, "trip": trip,
                     "captured_on": today.isoformat(), "rating": _rating(review), "_text": _text(review)})
    return rows


SORT_MENU = re.compile(r"m[aá]s relevantes|most relevant", re.I)
SORT_RECENT = re.compile(r"m[aá]s recientes|most recent", re.I)


def _oldest(payloads: list) -> str:
    dates = [str(r.get("createdAt", ""))[:10] for p in payloads for r in _review_objects(p) if r.get("createdAt")]
    return min(dates) if dates else ""


def _enough(payloads: list, listing_id: str, since: str, max_reviews: int, known: set[str] | None) -> bool:
    keys = {review_key(listing_id, r) for p in payloads for r in _review_objects(p)}
    if len(keys) >= max_reviews:
        return True
    if known and keys & known:
        return True
    oldest = _oldest(payloads)
    return bool(since and oldest and oldest < since)


def _sort_by_recent(page, payloads: list) -> bool:
    """Choose "Más recientes" in the reviews dialog, as a person would.

    Keeps only the responses that arrive after the change, so the sample is not
    ordered by relevance (which favours reviews in the viewer's language).
    """
    mark = len(payloads)
    try:
        select = page.locator("select").filter(has=page.locator("option", has_text=SORT_RECENT)).first
        if select.count():
            label = select.locator("option", has_text=SORT_RECENT).first.inner_text()
            select.select_option(label=label, timeout=5000)
        else:
            page.get_by_role("button", name=SORT_MENU).first.click(timeout=6000)
            page.wait_for_timeout(random.uniform(800, 1500))
            page.get_by_text(SORT_RECENT).first.click(timeout=6000)
        page.wait_for_timeout(random.uniform(3000, 5000))
    except Exception:
        return False
    if len(payloads) > mark:
        del payloads[:mark]
        return True
    return False


def fetch_reviews(context, listing_id: str, since: str = "", max_reviews: int = MAX_REVIEWS,
                  known: set[str] | None = None) -> tuple[list, bool]:
    """Open the listing's reviews sorted by most recent and scroll until one of these happens:
    the reviews reach `since` (6 months), `max_reviews` are loaded, a review already stored
    appears (weekly runs only need the new ones), or no more reviews arrive.

    Returns the API responses and whether the "most recent" order could be selected.
    """
    payloads: list = []
    recent = False
    page = context.new_page()

    def on_response(resp):
        if "/api/" in resp.url and "eview" in resp.url:
            try:
                payloads.append(resp.json())
            except Exception:
                pass

    page.on("response", on_response)
    try:
        page.goto(REVIEWS_URL.format(listing_id=listing_id), wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(random.uniform(5000, 8000))
        recent = _sort_by_recent(page, payloads)
        size = page.viewport_size or {"width": 1366, "height": 900}
        page.mouse.move(size["width"] / 2, size["height"] / 2)  # over the reviews dialog
        stale = 0
        for _ in range(15):
            before = len(payloads)
            page.mouse.wheel(0, random.randint(1300, 1800))
            page.wait_for_timeout(random.uniform(1500, 2600))
            stale = stale + 1 if len(payloads) == before else 0
            if stale >= 2 or (recent and _enough(payloads, listing_id, since, max_reviews, known)):
                break
    except Exception as exc:
        log(f"Reseñas de {listing_id}: {type(exc).__name__}: {exc}"[:200])
    finally:
        page.close()
    return payloads, recent


def known_keys() -> set[str]:
    if not REVIEWS_CSV.exists():
        return set()
    with REVIEWS_CSV.open(newline="", encoding="utf-8") as f:
        return {r["review_key"] for r in csv.DictReader(f)}


def capture_listing_reviews(context, listing: Listing, keys: set[str] | None = None,
                            max_reviews: int = MAX_REVIEWS, backfill: bool = False) -> dict:
    """Fetch, store the new reviews and return a short summary for the log.

    backfill=True re-reads the last 6 months even if the reviews are already stored, to queue
    their text for the first AI analysis and to fill their rating.
    """
    today = date.today()
    keys = known_keys() if keys is None else keys
    since = (today - timedelta(days=WINDOW_DAYS)).isoformat()
    payloads, recent = fetch_reviews(context, listing.listing_id, since, max_reviews, None if backfill else keys)
    rows = parse_reviews(payloads, listing.label, listing.listing_id, today)
    # Keep at most the `max_reviews` most recent ones.
    capped = len(rows) > max_reviews
    rows = sorted(rows, key=lambda r: r["review_date"], reverse=True)[:max_reviews]
    new = [r for r in rows if r["review_key"] not in keys]
    reached_known = len(new) < len(rows)  # stopped at reviews already stored: nothing older is missing
    if new:
        ensure_schema()
        append_rows(REVIEWS_CSV, REVIEW_FIELDS, [{k: r[k] for k in REVIEW_FIELDS} for r in new])
        keys.update(r["review_key"] for r in new)
    if backfill:
        update_ratings({r["review_key"]: r["rating"] for r in rows if r["rating"]})
        add_pending([r for r in rows if r["review_date"] >= since])
    else:
        add_pending(new)
    dates = [r["review_date"] for r in rows if r["review_date"]]
    newest_first = recent or dates == sorted(dates, reverse=True)
    summary = {"label": listing.label, "found": len(rows), "new": len(new),
               "oldest": min(dates) if dates else "", "newest": max(dates) if dates else "",
               "newest_first": newest_first, "recent": recent,
               "covers_window": bool(dates) and (min(dates) <= since or reached_known)}
    log(f"{listing.label}: {len(rows)} reseñas leídas, {len(new)} nuevas"
        + (f", del {summary['oldest']} al {summary['newest']}" if dates else "")
        + (", orden: más recientes" if recent else ", orden: relevancia (no se pudo cambiar)")
        + (f", tope de {max_reviews}" if capped or len(rows) >= max_reviews else "")
        + (", ya tenía las anteriores" if reached_known else "")
        + ("" if summary["covers_window"] or not dates or len(rows) >= max_reviews
           else ", son todas las que tiene" if len(rows) < PAGE_SIZE
           else ", no alcanza a cubrir 6 meses (solo cargó la primera página)"))
    return summary


def run_reviews(listings: list[Listing], visible: bool = False, max_reviews: int = MAX_REVIEWS,
                backfill: bool = False) -> list[dict]:
    from .scraper import browser_context
    keys, out = known_keys(), []
    with browser_context(visible=visible) as context:
        for i, listing in enumerate(listings):
            if i:
                time.sleep(random.uniform(45, 120))
            out.append(capture_listing_reviews(context, listing, keys, max_reviews, backfill))
    return out


def guest_profiles(rows: list[dict], today: date | None = None) -> dict[str, dict]:
    """Per listing, counts by bucket for reviews of the last ~6 months (what the viewer reads)."""
    today = today or date.today()
    since = (today - timedelta(days=WINDOW_DAYS)).isoformat()
    out: dict[str, dict] = {}
    for r in rows:
        if not r.get("review_date") or r["review_date"] < since:
            continue
        p = out.setdefault(r["label"], {"n": 0, "origin": {}, "country": {}, "stay": {}, "trip": {}, "lang": {}})
        p["n"] += 1
        for field, key in (("origin", r["origin"]), ("stay", r["stay"]), ("trip", r["trip"])):
            if key:
                p[field][key] = p[field].get(key, 0) + 1
        if r["origin"] == "exterior" and r["country"]:
            p["country"][r["country"]] = p["country"].get(r["country"], 0) + 1
        lang = r["language"] if r["language"] in ("es", "en") else ("otro" if r["language"] else "")
        if lang:
            p["lang"][lang] = p["lang"].get(lang, 0) + 1
    return out
