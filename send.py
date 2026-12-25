"""Deliver newly qualified churn-signal leads to Google Sheets, Slack, or the console."""

from __future__ import annotations

import csv
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any

import gspread
import httpx
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials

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

GOOGLE_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
EXCERPT_MAX_CHARS = 240
SLACK_MAX_LEAD_BLOCKS = 12

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | send    | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


def collapse_whitespace(text: str) -> str:
    """Normalize internal whitespace to single spaces."""
    return re.sub(r"\s+", " ", text).strip()


def make_review_excerpt(review_text: str, max_chars: int = EXCERPT_MAX_CHARS) -> str:
    """Match the excerpt format produced by filter.py for batch reconciliation."""
    cleaned = collapse_whitespace(review_text)
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 3].rstrip() + "..."


def escape_slack_mrkdwn(text: str) -> str:
    """Escape special Slack mrkdwn characters."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def load_csv_rows(path: Path = QUALIFIED_LEADS_FILE) -> list[dict[str, str]]:
    """Read all rows from data/qualified_leads.csv."""
    if not path.exists():
        logger.info("%s does not exist; no qualified leads to deliver.", path)
        return []
    try:
        with path.open("r", encoding="utf-8", newline="") as fh:
            return list(csv.DictReader(fh))
    except OSError as exc:
        logger.error("Failed to read %s: %s", path, exc)
        return []


def load_new_batch_keys(path: Path = RAW_REVIEWS_FILE) -> set[tuple[str, str, str, str, str]] | None:
    """Build keys for the current scraper batch so historical CSV rows are never re-sent."""
    if not path.exists():
        logger.warning(
            "%s not found; falling back to all rows in %s.",
            path,
            QUALIFIED_LEADS_FILE,
        )
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, list):
            logger.warning("Unexpected format in %s; sending no rows to stay safe.", path)
            return set()
        keys: set[tuple[str, str, str, str, str]] = set()
        for review in payload:
            keys.add(
                (
                    str(review.get("review_date", "")).strip(),
                    str(review.get("app_slug", "")).strip(),
                    str(review.get("store_name", "Unknown Store")).strip(),
                    make_review_excerpt(str(review.get("review_text", ""))),
                    str(review.get("proof_url", "")).strip(),
                )
            )
        return keys
    except (json.JSONDecodeError, OSError) as exc:
        logger.error("Failed to parse %s (%s); skipping delivery to avoid duplicates.", path, exc)
        return set()


def get_newly_qualified_rows() -> list[dict[str, str]]:
    """Return only leads from data/qualified_leads.csv that belong to the current run."""
    all_rows = load_csv_rows()
    if not all_rows:
        return []

    batch_keys = load_new_batch_keys()
    if batch_keys is None:
        return all_rows
    if not batch_keys:
        return []

    return [
        row
        for row in all_rows
        if (
            row.get("date", ""),
            row.get("app_left", ""),
            row.get("store_name", ""),
            row.get("review_excerpt", ""),
            row.get("proof_url", ""),
        )
        in batch_keys
    ]


def append_to_google_sheet(
    rows: list[dict[str, str]],
    sheet_id: str,
    service_account_json: str,
) -> None:
    """Append newly qualified rows to the first worksheet of a Google Sheet."""
    try:
        info: dict[str, Any] = json.loads(service_account_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"GOOGLE_SERVICE_ACCOUNT_JSON is not valid JSON: {exc}") from exc

    creds = Credentials.from_service_account_info(info, scopes=GOOGLE_SCOPES)
    client = gspread.authorize(creds)
    spreadsheet = client.open_by_key(sheet_id)
    worksheet = spreadsheet.sheet1

    header = worksheet.row_values(1)
    values_to_append: list[list[str]] = []
    if not header:
        values_to_append.append(CSV_COLUMNS)

    for row in rows:
        values_to_append.append([str(row.get(col, "")) for col in CSV_COLUMNS])

    # Use RAW so scraped merchant text cannot be interpreted as spreadsheet formulas
    worksheet.append_rows(values_to_append, value_input_option="RAW")
    logger.info("Appended %d lead(s) to Google Sheet %s.", len(rows), sheet_id)


def build_slack_payload(rows: list[dict[str, str]]) -> dict[str, Any]:
    """Build a clean Slack Block Kit summary message for newly qualified leads."""
    count = len(rows)
    header_text = f"Churn Signal Engine: {count} new qualified lead{'s' if count != 1 else ''}"
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": header_text, "emoji": False},
        }
    ]

    for row in rows[:SLACK_MAX_LEAD_BLOCKS]:
        store = escape_slack_mrkdwn(row.get("store_name", "Unknown Store"))
        app_left = escape_slack_mrkdwn(row.get("app_left", ""))
        tag = escape_slack_mrkdwn(row.get("pain_point_tag", "other"))
        score = escape_slack_mrkdwn(str(row.get("churn_intent_score", "")))
        rating = escape_slack_mrkdwn(str(row.get("rating", "")))
        review_date = escape_slack_mrkdwn(row.get("date", ""))
        summary = escape_slack_mrkdwn(row.get("why_now_summary", ""))
        proof_url = row.get("proof_url", "").strip()

        link_line = f"<{proof_url}|View review>" if proof_url.startswith("http") else ""
        text = (
            f"*{store}* left `{app_left}` ({rating}★ | score *{score}/100* | `{tag}` | {review_date})\n"
            f"{summary}"
        )
        if link_line:
            text += f"\n{link_line}"

        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": text}})

    if count > SLACK_MAX_LEAD_BLOCKS:
        remaining = count - SLACK_MAX_LEAD_BLOCKS
        blocks.append(
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": f"+ {remaining} more lead(s) saved to `data/qualified_leads.csv`.",
                    }
                ],
            }
        )

    return {"text": header_text, "blocks": blocks}


def send_to_slack(rows: list[dict[str, str]], webhook_url: str) -> None:
    """POST formatted lead summary to a Slack Incoming Webhook."""
    payload = build_slack_payload(rows)
    response = httpx.post(webhook_url, json=payload, timeout=15.0)
    response.raise_for_status()
    logger.info("Sent %d lead(s) to Slack webhook (HTTP %s).", len(rows), response.status_code)


def print_to_console(rows: list[dict[str, str]]) -> None:
    """Print qualified rows cleanly to stdout when no external destination is configured."""
    print(f"\n=== Churn Signal Engine: {len(rows)} New Qualified Lead(s) ===")
    for idx, row in enumerate(rows, start=1):
        print(
            f"\n[{idx}] {row.get('store_name')} | left {row.get('app_left')} | "
            f"{row.get('rating')}★ | score {row.get('churn_intent_score')}/100 | "
            f"tag: {row.get('pain_point_tag')} | date: {row.get('date')}"
        )
        print(f"    Why now: {row.get('why_now_summary')}")
        print(f"    Excerpt: {row.get('review_excerpt')}")
        print(f"    Proof:   {row.get('proof_url')}")
    print()


def main() -> int:
    load_dotenv()

    rows = get_newly_qualified_rows()
    if not rows:
        logger.info("No newly qualified leads to deliver. Exiting cleanly.")
        return 0

    sheet_id = os.getenv("GOOGLE_SHEET_ID", "").strip()
    service_account_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    slack_webhook_url = os.getenv("SLACK_WEBHOOK_URL", "").strip()

    sheets_configured = bool(sheet_id and service_account_json)
    slack_configured = bool(slack_webhook_url)

    if (sheet_id and not service_account_json) or (service_account_json and not sheet_id):
        logger.warning(
            "Both GOOGLE_SHEET_ID and GOOGLE_SERVICE_ACCOUNT_JSON are required for Sheets; skipping Sheets."
        )

    if not sheets_configured and not slack_configured:
        logger.info("No Google Sheets or Slack credentials configured; printing leads to console.")
        print_to_console(rows)
        return 0

    had_error = False

    if sheets_configured:
        try:
            append_to_google_sheet(rows, sheet_id, service_account_json)
        except Exception as exc:  # noqa: BLE001
            had_error = True
            logger.exception("Failed to append leads to Google Sheet: %s", exc)

    if slack_configured:
        try:
            send_to_slack(rows, slack_webhook_url)
        except Exception as exc:  # noqa: BLE001
            had_error = True
            logger.exception("Failed to send leads to Slack: %s", exc)

    return 1 if had_error else 0


if __name__ == "__main__":
    sys.exit(main())
