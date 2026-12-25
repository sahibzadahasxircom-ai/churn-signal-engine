"""Score Shopify App Store reviews for churn intent using Gemini and save qualified leads."""

from __future__ import annotations

import csv
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from google import genai
from google.genai import types

DATA_DIR = Path("data")
RAW_REVIEWS_FILE = DATA_DIR / "raw_reviews.json"
QUALIFIED_LEADS_FILE = DATA_DIR / "qualified_leads.csv"

CSV_COLUMNS = [
    "date",
    "app_left",
    "rating",
    "store_name",
    "pain_point_tag",
    "churn_intent_score",
    "why_now_summary",
    "review_excerpt",
    "proof_url",
]

ALLOWED_TAGS = {
    "pricing",
    "support",
    "bug",
    "migration",
    "missing_feature",
    "other",
}

SCORE_THRESHOLD = 70
EXCERPT_MAX_CHARS = 240
MAX_RETRIES = 3
RETRY_BACKOFF_SECONDS = 2.0

SYSTEM_INSTRUCTION = (
    "You are a B2B SaaS churn-signal analyst reviewing negative Shopify App Store reviews. "
    "Evaluate how likely the merchant is to abandon or replace the app right now. "
    "Score 70-100 only when the review signals active dissatisfaction with urgent switching "
    "intent, operational pain, billing shock, broken workflows, unresponsive support, or "
    "migration plans. Score lower for vague, minor, or already-resolved complaints. "
    "Keep why_now_summary to one crisp sentence with no newlines."
)

RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "churn_intent_score": {
            "type": "INTEGER",
            "description": "Integer from 0 to 100 indicating urgency and likelihood of churning right now.",
        },
        "pain_point_tag": {
            "type": "STRING",
            "enum": sorted(ALLOWED_TAGS),
            "description": "Single category that best represents the core pain point.",
        },
        "why_now_summary": {
            "type": "STRING",
            "description": "One concise sentence explaining why the merchant is unhappy right now.",
        },
    },
    "required": ["churn_intent_score", "pain_point_tag", "why_now_summary"],
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | filter  | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


def collapse_whitespace(text: str) -> str:
    """Collapse internal whitespace and newlines into single spaces."""
    return re.sub(r"\s+", " ", text).strip()


def make_review_excerpt(review_text: str, max_chars: int = EXCERPT_MAX_CHARS) -> str:
    """Create a clean, single-line excerpt suitable for CSV and Slack summaries."""
    cleaned = collapse_whitespace(review_text)
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 3].rstrip() + "..."


def load_raw_reviews(path: Path = RAW_REVIEWS_FILE) -> list[dict[str, Any]]:
    """Load newly scraped reviews from data/raw_reviews.json."""
    if not path.exists():
        logger.info("%s does not exist; no reviews to filter.", path)
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, list):
            return payload
        logger.warning("Unexpected format in %s; expected a JSON list.", path)
        return []
    except (json.JSONDecodeError, OSError) as exc:
        logger.error("Failed to read %s: %s", path, exc)
        return []


def load_existing_lead_keys(path: Path = QUALIFIED_LEADS_FILE) -> set[tuple[str, str, str, str, str]]:
    """Load existing row keys so re-running filter.py does not duplicate CSV rows."""
    if not path.exists():
        return set()
    keys: set[tuple[str, str, str, str, str]] = set()
    try:
        with path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                keys.add(
                    (
                        row.get("date", ""),
                        row.get("app_left", ""),
                        row.get("store_name", ""),
                        row.get("review_excerpt", ""),
                        row.get("proof_url", ""),
                    )
                )
    except OSError as exc:
        logger.warning("Could not read existing leads from %s: %s", path, exc)
    return keys


def build_prompt(review: dict[str, Any]) -> str:
    """Format a single Shopify review for Gemini structured analysis."""
    return (
        f"App left: {review.get('app_slug', '')}\n"
        f"Store name: {review.get('store_name', '')}\n"
        f"Rating: {review.get('rating', '')}/5\n"
        f"Review date: {review.get('review_date', '')}\n"
        f"Review text:\n{review.get('review_text', '')}\n\n"
        "Return JSON with churn_intent_score (0-100), pain_point_tag, and why_now_summary."
    )


def parse_analysis_payload(raw_text: str) -> dict[str, Any]:
    """Parse and validate Gemini's structured JSON response."""
    data = json.loads(raw_text)
    if not isinstance(data, dict):
        raise ValueError("Expected JSON object from Gemini.")

    raw_score = data.get("churn_intent_score")
    if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
        raise ValueError(f"Invalid churn_intent_score: {raw_score!r}")
    score = max(0, min(100, int(round(raw_score))))

    tag = str(data.get("pain_point_tag", "other")).strip().lower()
    if tag not in ALLOWED_TAGS:
        logger.warning("Unexpected pain_point_tag %r; mapping to 'other'.", tag)
        tag = "other"

    summary = collapse_whitespace(str(data.get("why_now_summary", "")))
    if not summary:
        summary = "Merchant reported significant dissatisfaction in a recent low-star review."

    return {
        "churn_intent_score": score,
        "pain_point_tag": tag,
        "why_now_summary": summary,
    }


def analyze_review(
    client: genai.Client,
    model_name: str,
    review: dict[str, Any],
) -> dict[str, Any] | None:
    """Call Gemini with retries and structured JSON output for one review."""
    prompt = build_prompt(review)
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_INSTRUCTION,
        response_mime_type="application/json",
        response_schema=RESPONSE_SCHEMA,
        temperature=0.1,
    )

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=config,
            )
            if not response.text:
                raise ValueError("Empty response text returned from Gemini.")
            return parse_analysis_payload(response.text)
        except Exception as exc:  # noqa: BLE001
            wait = RETRY_BACKOFF_SECONDS * (2 ** (attempt - 1))
            logger.warning(
                "Gemini call failed for %s / %s (attempt %d/%d): %s",
                review.get("app_slug"),
                review.get("store_name"),
                attempt,
                MAX_RETRIES,
                exc,
            )
            if attempt < MAX_RETRIES:
                time.sleep(wait)

    return None


def append_qualified_leads(rows: list[dict[str, Any]], path: Path = QUALIFIED_LEADS_FILE) -> None:
    """Append newly qualified leads to data/qualified_leads.csv, writing header if new."""
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    file_exists = path.exists() and path.stat().st_size > 0
    with path.open("a", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
        if not file_exists:
            writer.writeheader()
        writer.writerows(rows)


def main() -> int:
    load_dotenv()

    reviews = load_raw_reviews()
    if not reviews:
        logger.info("No new reviews to analyze. Exiting cleanly.")
        return 0

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        logger.error("GEMINI_API_KEY is missing. Set it in .env or GitHub Secrets.")
        return 1

    model_name = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
    logger.info(
        "Analyzing %d new reviews with model=%s (threshold >= %d)",
        len(reviews),
        model_name,
        SCORE_THRESHOLD,
    )

    client = genai.Client(api_key=api_key)
    existing_keys = load_existing_lead_keys()
    qualified_rows: list[dict[str, Any]] = []
    dropped_count = 0
    failed_count = 0
    duplicate_count = 0

    for idx, review in enumerate(reviews, start=1):
        analysis = analyze_review(client, model_name, review)
        if analysis is None:
            failed_count += 1
            logger.error(
                "[%d/%d] Skipping %s / %s due to repeated Gemini errors.",
                idx,
                len(reviews),
                review.get("app_slug"),
                review.get("store_name"),
            )
            continue

        score = analysis["churn_intent_score"]
        tag = analysis["pain_point_tag"]
        store_name = str(review.get("store_name", "Unknown Store")).strip()
        app_left = str(review.get("app_slug", "")).strip()
        review_date = str(review.get("review_date", "")).strip()
        proof_url = str(review.get("proof_url", "")).strip()
        excerpt = make_review_excerpt(str(review.get("review_text", "")))

        if score < SCORE_THRESHOLD:
            dropped_count += 1
            logger.info(
                "[%d/%d] DROPPED   score=%3d tag=%-15s %s / %s",
                idx,
                len(reviews),
                score,
                tag,
                app_left,
                store_name,
            )
            continue

        lead_key = (review_date, app_left, store_name, excerpt, proof_url)
        if lead_key in existing_keys:
            duplicate_count += 1
            logger.info(
                "[%d/%d] DUPLICATE score=%3d tag=%-15s %s / %s",
                idx,
                len(reviews),
                score,
                tag,
                app_left,
                store_name,
            )
            continue

        existing_keys.add(lead_key)
        qualified_rows.append(
            {
                "date": review_date,
                "app_left": app_left,
                "rating": review.get("rating", ""),
                "store_name": store_name,
                "pain_point_tag": tag,
                "churn_intent_score": score,
                "why_now_summary": analysis["why_now_summary"],
                "review_excerpt": excerpt,
                "proof_url": proof_url,
            }
        )
        logger.info(
            "[%d/%d] QUALIFIED score=%3d tag=%-15s %s / %s",
            idx,
            len(reviews),
            score,
            tag,
            app_left,
            store_name,
        )

    append_qualified_leads(qualified_rows)
    logger.info(
        "Done. Appended %d qualified leads to %s (dropped=%d, duplicates=%d, failed=%d).",
        len(qualified_rows),
        QUALIFIED_LEADS_FILE,
        dropped_count,
        duplicate_count,
        failed_count,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
