"""Scrape recent 1- and 2-star reviews from the Shopify App Store."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from bs4 import BeautifulSoup, Tag

APPS_FILE = Path("apps.txt")
DATA_DIR = Path("data")
SEEN_IDS_FILE = DATA_DIR / "seen_ids.json"
RAW_REVIEWS_FILE = DATA_DIR / "raw_reviews.json"

BASE_URL = "https://apps.shopify.com"
REQUEST_DELAY_SECONDS = 2.5
MAX_RETRIES = 3
RETRY_BACKOFF_SECONDS = 3.0
LOOKBACK_DAYS = 7

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}

RATING_PATTERN = re.compile(r"\b([1-5])(?:\.0)?\s*(?:out of|/)\s*5\s*stars?\b", re.I)
ISO_DATE_PATTERN = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
LONG_DATE_PATTERN = re.compile(
    r"(?:edited\s+)?("
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"\s+\d{1,2},\s+\d{4}"
    r")",
    re.I,
)
RELATIVE_DAYS_PATTERN = re.compile(r"\b(\d+)\s+days?\s+ago\b", re.I)
RELATIVE_HOURS_PATTERN = re.compile(r"\b(\d+)\s+hours?\s+ago\b", re.I)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | scraper | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


def load_app_slugs(path: Path = APPS_FILE) -> list[str]:
    """Read Shopify App Store slugs from apps.txt, ignoring blanks and comments."""
    if not path.exists():
        logger.error("Apps list not found at %s", path)
        return []

    slugs: list[str] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        slugs.append(line)
    return slugs


def load_seen_ids(path: Path = SEEN_IDS_FILE) -> set[str]:
    """Load previously scraped review IDs from disk."""
    if not path.exists():
        return set()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, list):
            return {str(item) for item in payload if item}
        logger.warning("Unexpected format in %s; starting with empty seen set.", path)
        return set()
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Failed to read %s (%s); starting with empty seen set.", path, exc)
        return set()


def save_json(path: Path, data: Any) -> None:
    """Write JSON atomically to disk, ensuring parent directories exist."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp_path.replace(path)


def make_review_id(app_slug: str, store_name: str, review_date: str, review_text: str) -> str:
    """Compute SHA-256 review_id from app_slug + store_name + date + first 60 chars."""
    raw = f"{app_slug}{store_name}{review_date}{review_text[:60]}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def collapse_whitespace(text: str) -> str:
    """Normalize whitespace in scraped text."""
    return re.sub(r"\s+", " ", text).strip()


def parse_review_date(raw_text: str, today: date) -> date | None:
    """Parse absolute or relative Shopify review dates into a date object."""
    cleaned = collapse_whitespace(raw_text)
    if not cleaned:
        return None

    iso_match = ISO_DATE_PATTERN.search(cleaned)
    if iso_match:
        try:
            return date.fromisoformat(iso_match.group(1))
        except ValueError:
            pass

    long_match = LONG_DATE_PATTERN.search(cleaned)
    if long_match:
        candidate = long_match.group(1)
        for fmt in ("%B %d, %Y", "%b %d, %Y"):
            try:
                return datetime.strptime(candidate, fmt).date()
            except ValueError:
                continue

    lower = cleaned.lower()
    if "today" in lower or "just now" in lower or RELATIVE_HOURS_PATTERN.search(lower):
        return today
    if "yesterday" in lower:
        return today - timedelta(days=1)

    rel_days = RELATIVE_DAYS_PATTERN.search(lower)
    if rel_days:
        return today - timedelta(days=int(rel_days.group(1)))

    return None


def extract_rating(card: Tag) -> int | None:
    """Extract 1-5 integer star rating from a review card."""
    for el in card.find_all(attrs={"aria-label": True}):
        aria = str(el.get("aria-label", ""))
        match = RATING_PATTERN.search(aria)
        if match:
            return int(match.group(1))

    # Fallback: look for explicit rating text inside the card
    card_text = card.get_text(" ", strip=True)
    match = RATING_PATTERN.search(card_text)
    if match:
        return int(match.group(1))

    return None


def extract_date(card: Tag, today: date) -> date | None:
    """Extract review publication date from a review card."""
    time_el = card.find("time")
    if time_el:
        for attr in ("datetime", "title"):
            val = time_el.get(attr)
            if val:
                parsed = parse_review_date(str(val), today)
                if parsed:
                    return parsed
        parsed = parse_review_date(time_el.get_text(" ", strip=True), today)
        if parsed:
            return parsed

    # Shopify commonly renders dates in tertiary body text divs
    for el in card.select(
        "div.tw-text-body-xs.tw-text-fg-tertiary, "
        "div.tw-text-body-xs, "
        "span.tw-text-fg-tertiary"
    ):
        parsed = parse_review_date(el.get_text(" ", strip=True), today)
        if parsed:
            return parsed

    # Final fallback across individual text strings
    for text in card.stripped_strings:
        parsed = parse_review_date(text, today)
        if parsed:
            return parsed

    return None


def extract_store_name(card: Tag) -> str:
    """Extract the merchant store name from a review card."""
    selectors = (
        "[data-merchant-review-store-name]",
        "div.tw-text-heading-xs",
        "div.tw-overflow-hidden.tw-text-ellipsis.tw-whitespace-nowrap",
        "h3",
        "h4",
    )
    for selector in selectors:
        el = card.select_one(selector)
        if el:
            name = collapse_whitespace(el.get_text(" ", strip=True))
            if name and len(name) <= 120:
                return name
    return "Unknown Store"


def extract_review_text(card: Tag) -> str:
    """Extract cleaned review body text from a review card."""
    selectors = (
        "[data-truncate-content-copy]",
        "[data-truncate-review]",
        "div.tw-break-words p",
        "p.tw-break-words",
        "div.tw-text-body-md",
    )
    for selector in selectors:
        nodes = card.select(selector)
        if not nodes:
            continue
        parts = [collapse_whitespace(node.get_text(" ", strip=True)) for node in nodes]
        combined = collapse_whitespace(" ".join(p for p in parts if p))
        combined = re.sub(r"\b(?:Show more|Show less)\s*$", "", combined, flags=re.I).strip()
        if combined:
            return combined

    # Fallback: pick longest paragraph that does not look like metadata
    paragraphs = [
        collapse_whitespace(p.get_text(" ", strip=True))
        for p in card.find_all("p")
    ]
    paragraphs = [p for p in paragraphs if len(p) > 20]
    if paragraphs:
        return max(paragraphs, key=len)

    return ""


def extract_proof_url(card: Tag, app_slug: str, page_url: str) -> str:
    """Build a direct URL pointing to the review when an ID or anchor exists."""
    review_dom_id = card.get("data-review-content-id") or card.get("id")
    if review_dom_id:
        dom_id_str = str(review_dom_id).strip()
        if dom_id_str.startswith("review-"):
            return f"{BASE_URL}/{app_slug}/reviews#{dom_id_str}"
        return f"{BASE_URL}/{app_slug}/reviews#review-{dom_id_str}"

    link = card.find("a", href=re.compile(r"#review-|/reviews/\d+"))
    if link and link.get("href"):
        href = str(link["href"])
        if href.startswith("http"):
            return href
        return f"{BASE_URL}{href}"

    return page_url


def find_review_cards(soup: BeautifulSoup) -> list[Tag]:
    """Locate review card elements across known Shopify App Store DOM layouts."""
    selectors = (
        "[data-review-content-id]",
        "div[id^='review-']",
        "article[data-review-id]",
        "div[data-merchant-review]",
        "div.tw-pb-md.md\\:tw-pb-lg",
    )
    for selector in selectors:
        cards = soup.select(selector)
        if cards:
            return cards
    return []


def fetch_page(client: httpx.Client, url: str) -> str | None:
    """Fetch HTML with retries and exponential backoff for transient errors."""
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = client.get(url, headers=HEADERS, follow_redirects=True, timeout=25.0)
            if response.status_code == 200:
                return response.text
            if response.status_code in (429, 500, 502, 503, 504):
                wait = RETRY_BACKOFF_SECONDS * (2 ** (attempt - 1))
                logger.warning(
                    "HTTP %s fetching %s (attempt %d/%d); retrying in %.1fs",
                    response.status_code,
                    url,
                    attempt,
                    MAX_RETRIES,
                    wait,
                )
                if attempt < MAX_RETRIES:
                    time.sleep(wait)
                continue
            logger.error("HTTP %s fetching %s; skipping.", response.status_code, url)
            return None
        except httpx.RequestError as exc:
            wait = RETRY_BACKOFF_SECONDS * (2 ** (attempt - 1))
            logger.warning(
                "Network error fetching %s (attempt %d/%d): %s",
                url,
                attempt,
                MAX_RETRIES,
                exc,
            )
            if attempt < MAX_RETRIES:
                time.sleep(wait)

    logger.error("Giving up on %s after %d attempts.", url, MAX_RETRIES)
    return None


def scrape_app_reviews(
    client: httpx.Client,
    app_slug: str,
    seen_ids: set[str],
    cutoff_date: date,
    today: date,
) -> tuple[list[dict[str, Any]], int]:
    """Fetch and extract qualifying new 1- and 2-star reviews for a single app."""
    page_url = f"{BASE_URL}/{app_slug}/reviews?sort_by=newest"
    logger.info("Fetching %s", page_url)

    html = fetch_page(client, page_url)
    if not html:
        return [], 0

    soup = BeautifulSoup(html, "html.parser")
    cards = find_review_cards(soup)
    if not cards:
        logger.warning("No review cards matched for %s (Shopify DOM may have changed).", app_slug)
        return [], 0

    new_reviews: list[dict[str, Any]] = []
    skipped_duplicates = 0

    for card in cards:
        rating = extract_rating(card)
        if rating not in (1, 2):
            continue

        review_date_obj = extract_date(card, today)
        if not review_date_obj:
            continue
        if review_date_obj < cutoff_date:
            continue

        review_text = extract_review_text(card)
        if not review_text:
            continue

        store_name = extract_store_name(card)
        review_date_str = review_date_obj.isoformat()
        review_id = make_review_id(app_slug, store_name, review_date_str, review_text)

        if review_id in seen_ids:
            skipped_duplicates += 1
            continue

        seen_ids.add(review_id)
        new_reviews.append(
            {
                "review_id": review_id,
                "app_slug": app_slug,
                "store_name": store_name,
                "rating": rating,
                "review_date": review_date_str,
                "review_text": review_text,
                "proof_url": extract_proof_url(card, app_slug, page_url),
            }
        )

    logger.info(
        "App %s: scanned %d cards | %d new 1-2 star reviews (last %d days) | %d duplicates skipped",
        app_slug,
        len(cards),
        len(new_reviews),
        LOOKBACK_DAYS,
        skipped_duplicates,
    )
    return new_reviews, len(cards)


def main() -> int:
    slugs = load_app_slugs()
    if not slugs:
        logger.error("No app slugs found in %s. Nothing to scrape.", APPS_FILE)
        return 1

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    seen_ids = load_seen_ids()
    initial_seen_count = len(seen_ids)

    today = datetime.now(timezone.utc).date()
    cutoff_date = today - timedelta(days=LOOKBACK_DAYS)
    logger.info(
        "Starting scrape for %d apps (cutoff date >= %s, %d previously seen IDs)",
        len(slugs),
        cutoff_date.isoformat(),
        initial_seen_count,
    )

    all_new_reviews: list[dict[str, Any]] = []
    with httpx.Client() as client:
        for idx, slug in enumerate(slugs):
            if idx > 0:
                logger.info("Sleeping %.1fs before next request...", REQUEST_DELAY_SECONDS)
                time.sleep(REQUEST_DELAY_SECONDS)

            try:
                app_reviews, _ = scrape_app_reviews(client, slug, seen_ids, cutoff_date, today)
                all_new_reviews.extend(app_reviews)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Unexpected error scraping %s: %s", slug, exc)

    save_json(RAW_REVIEWS_FILE, all_new_reviews)
    save_json(SEEN_IDS_FILE, sorted(seen_ids))

    logger.info(
        "Done. Saved %d new reviews to %s and %d total seen IDs to %s (+%d).",
        len(all_new_reviews),
        RAW_REVIEWS_FILE,
        len(seen_ids),
        SEEN_IDS_FILE,
        len(seen_ids) - initial_seen_count,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
