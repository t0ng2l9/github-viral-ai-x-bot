# Daily GitHub Viral AI & Open-Source X (Twitter) Automation Pipeline

A zero-cost, fully automated content pipeline that discovers breakout AI, Python, and developer productivity repositories on GitHub, analyzes their `README.md` with a free LLM API, enforces X's 280-character limit with automatic rewrite/truncation safeguards, deduplicates via `posted.json`, and publishes daily to X via GitHub Actions at **22:00 Beijing Time (14:00 UTC)**.

## Zero-Cost Tech Stack

| Layer | Service / Library | Cost |
| :--- | :--- | :--- |
| Discovery | GitHub Trending HTML (`BeautifulSoup4`) + GitHub Search API (last 7 days) | Free |
| AI Rewriting | Google Gemini Free Tier (`google-genai`, `gemini-4-hydrogen`), any OpenAI-compatible free API, or built-in GitHub Models (`models: read` via `GITHUB_TOKEN`, zero external keys required) | Free |
| Publishing | X API v2 Free Tier (`tweepy` OAuth 1.0a User Context, `POST /2/tweets`) | Free |
| Scheduling & State | GitHub Actions (`cron: "0 14 * * *"`) + auto-committed `posted.json` | Free |

## Project Layout

```text
.
├── .env.example                     # Environment variable template
├── .github/workflows/daily_post.yml # Scheduled 22:00 UTC+8 GitHub Actions runner
├── main.py                          # CLI entrypoint (--dry-run, --source, --repo)
├── posted.json                      # Persistent deduplication history
├── requirements.txt                 # Minimal Python dependencies
├── src/
│   ├── ai_rewriter.py               # Gemini Free Tier + OpenAI-compatible + local fallback
│   ├── config.py                    # Env & provider resolution
│   ├── github_fetcher.py            # Trending scraper, 7-day Search API, README cleaner, scorer
│   ├── models.py                    # Typed pipeline records
│   ├── state_store.py               # Atomic posted.json persistence
│   ├── tweet_validator.py           # Raw + X t.co 280-char guard & deterministic safe truncation
│   └── x_publisher.py               # X API v2 OAuth 1.0a client
└── tests/
    └── test_pipeline.py             # Unit tests for validator, dedup, parser, and fallback
```

## Quick Start (Local Dry-Run)

1. Create a virtual environment and install dependencies:
   ```bash
   python -m venv .venv
   # Windows PowerShell:
   .venv\Scripts\Activate.ps1
   # macOS / Linux:
   # source .venv/bin/activate
   python -m pip install -r requirements.txt
   ```
   *(If you use `uv`, you can run `uv venv .venv && uv pip install --python .venv/Scripts/python.exe -r requirements.txt`.)*
2. Run a preview immediately (works even with zero API keys configured):
   ```bash
   python main.py --dry-run
   ```
3. Optional: copy `.env.example` to `.env` and add `GEMINI_API_KEY` (or `OPENAI_API_KEY`) to preview full AI-rewritten hooks locally without posting to X:
   ```bash
   python main.py --dry-run
   ```

### Useful CLI Flags

- `python main.py --dry-run` — Fetch, rank, inspect README, generate tweet, and print validation metrics without calling X API or touching `posted.json`.
- `python main.py --dry-run --source trending` — Only scrape GitHub Trending.
- `python main.py --dry-run --source search` — Only query 7-day breakout repositories from GitHub Search API.
- `python main.py --dry-run --repo owner/name` — Test tweet generation for a specific GitHub repository.
- `python main.py` — Live publish mode (requires LLM key + X API credentials) and updates `posted.json`.

## Free API Setup

### 1. Free LLM Key (Pick One)

- **Option A — Gemini Free Tier (Recommended):**
  1. Visit Google AI Studio (`https://aistudio.google.com/apikey`) and create a free API key.
  2. Set `GEMINI_API_KEY` and keep `GEMINI_MODEL=gemini-4-hydrogen` (or `gemini-3.5-flash-lite`).
- **Option B — OpenAI-Compatible Free Provider:**
  - Set `OPENAI_API_KEY`, `OPENAI_BASE_URL`, and `OPENAI_MODEL` (for example Groq at `https://api.groq.com/openai/v1`, OpenRouter `:free` models at `https://openrouter.ai/api/v1`, or GitHub Models at `https://models.inference.ai.azure.com`).

### 2. Free X (Twitter) API Credentials

1. Sign in to the X Developer Portal (`https://developer.x.com/en/portal/dashboard`) and enroll in the **Free** tier.
2. Open your Project App -> **User authentication settings** -> set **App permissions** to **Read and write** (and OAuth 1.0a enabled; callback URL can be `https://localhost`).
3. Go to **Keys and tokens** and generate/copy all four values:
   - `X_API_KEY` (API Key / Consumer Key)
   - `X_API_SECRET` (API Key Secret / Consumer Secret)
   - `X_ACCESS_TOKEN` (Access Token — regenerate AFTER enabling Read and write!)
   - `X_ACCESS_TOKEN_SECRET` (Access Token Secret)

### 3. Deploy Free Daily Automation on GitHub Actions

1. Push this directory to a GitHub repository (public or private).
2. In your repository, go to **Settings -> Secrets and variables -> Actions -> New repository secret** and add:
   - `GEMINI_API_KEY` (or `OPENAI_API_KEY`, plus optional `OPENAI_BASE_URL` / `OPENAI_MODEL`)
   - `X_API_KEY`
   - `X_API_SECRET`
   - `X_ACCESS_TOKEN`
   - `X_ACCESS_TOKEN_SECRET`
3. Go to **Settings -> Actions -> General -> Workflow permissions** and ensure **Read and write permissions** is enabled so the workflow can commit `posted.json` back to the repository.
4. Go to the **Actions** tab -> **Daily GitHub Viral AI Post to X** -> click **Run workflow** with `dry_run = true` first to verify logs, then switch to `dry_run = false` or wait for the automatic **22:00 UTC+8 (14:00 UTC)** daily schedule.

## Reliability & Anti-Failure Guarantees

- **Strict 280-Character Safety:** Validates both raw length (`<= 280`) and X weighted length (`<= 280`, counting URLs as 23 chars via `t.co` and emojis/wide chars as 2 chars). Violations trigger automatic AI rewrites first, followed by deterministic word-boundary truncation that always preserves the exact GitHub URL and 2–3 hashtags.
- **Duplicate Prevention:** `posted.json` stores every published `owner/repo` atomically (case-insensitive) and is committed back to GitHub automatically after each live post.
- **Zero-Rate-Limit Fallbacks:** README fetching falls back to `raw.githubusercontent.com` if GitHub API limits are encountered, and Trending HTML scraping works without authentication.

## Running Unit Tests

```bash
python -m unittest discover -s tests -v
```
