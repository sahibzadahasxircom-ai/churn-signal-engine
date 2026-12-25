# churn-signal-engine

A minimal daily Python pipeline that monitors Shopify App Store reviews for recent 1- and 2-star churn signals, scores switching intent with Gemini, and delivers qualified leads (`churn_intent_score >= 70`) to Google Sheets, Slack, or stdout via GitHub Actions.

## Pipeline

1. **`scraper.py`** — Reads slugs from `apps.txt`, fetches the newest Shopify App Store reviews with a 2.5s delay, extracts 1–2 star reviews from the last 7 days, deduplicates against `data/seen_ids.json`, and writes new reviews to `data/raw_reviews.json`.
2. **`filter.py`** — Scores each review in `data/raw_reviews.json` with the `google-genai` SDK using structured JSON output, drops scores below `70`, and appends qualified leads to `data/qualified_leads.csv`.
3. **`send.py`** — Delivers newly qualified rows from the current run to Google Sheets and/or Slack. If neither integration is configured, prints the leads to the console.

## 1. Get a Gemini API Key

1. Open [Google AI Studio](https://aistudio.google.com/app/apikey).
2. Create an API key and copy it for `GEMINI_API_KEY`.

## 2. Run Locally

```bash
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env
# Edit .env and set GEMINI_API_KEY (Sheets & Slack are optional)

python scraper.py && python filter.py && python send.py
```

By default, `GEMINI_MODEL` is `gemini-2.5-flash`. Customize which apps are tracked by editing `apps.txt` (one Shopify App Store slug per line).

## 3. Automate with GitHub Actions

1. Push this repository to GitHub.
2. Go to **Settings → Secrets and variables → Actions → New repository secret** and add:
   - `GEMINI_API_KEY` *(required)*
   - `GOOGLE_SHEET_ID` *(optional — ID from the spreadsheet URL; share the sheet with the service account email as Editor)*
   - `GOOGLE_SERVICE_ACCOUNT_JSON` *(optional — full JSON key string for your Google Cloud service account)*
   - `SLACK_WEBHOOK_URL` *(optional — Slack Incoming Webhook URL)*
3. Optionally add a repository **Variable** named `GEMINI_MODEL` to override `gemini-2.5-flash`.
4. Confirm workflow permissions under **Settings → Actions → General → Workflow permissions** allow **Read and write permissions** so the bot can commit updated `data/seen_ids.json` and `data/qualified_leads.csv`.
5. The workflow (`.github/workflows/daily_scrape.yml`) runs automatically every day at **06:00 UTC**, and you can trigger it manually anytime via **Actions → Daily Churn Signal Engine → Run workflow**.

> **Note:** `data/raw_reviews.json` is overwritten on every run and does not need to be committed. Keep `.env` out of version control.
