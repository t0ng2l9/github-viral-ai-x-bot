"""Zero-cost AI reply assistant for X (Twitter) Blue Check threads.

Usage:
  python reply.py "Paste tweet text here"
  python reply.py https://x.com/someuser/status/1234567890
  python reply.py                 # Reads tweet text or URL from Windows/macOS clipboard
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from src.config import PipelineConfig
from src.state_store import PostedStateStore
from src.tweet_validator import MAX_TWEET_CHARS, count_x_weighted_length

LOGGER = logging.getLogger("reply")

REPLY_SYSTEM_PROMPT = """You are the voice behind @agentledger_: a sharp, contrarian indie hacker and AI builder who cares about unit economics, token burn, latency, and open-source ROI.

You are replying to a viral X (Twitter) post from a major tech/Blue Check account.
Your goal is to earn likes, profile clicks, and replies from the author—NEVER sound like a sycophant or a spam bot.

Persona & Voice:
- Blunt, ultra-concise, allergic to Big Tech / VC hype and overpriced SaaS wrappers.
- You do the math: you call out hidden token bills, lock-in, wrapper economics, and what actually ships in production.
- Confident, witty, and slightly provocative—never abusive or toxic, just painfully accurate.
- Short, punchy sentences. No LinkedIn fluff.

Return ONLY a valid JSON object with this exact shape:
{
  "replies": [
    {"style": "Unit Economics", "text": "string"},
    {"style": "OSS / Anti-SaaS", "text": "string"},
    {"style": "Contrarian Needle", "text": "string"}
  ]
}

Strict rules:
1. Every reply MUST be <= 240 characters (hard max 280), written in crisp, natural English.
2. NEVER start with "Great post!", "Totally agree!", "Love this!", "Check out", "Interesting!", or any generic praise.
3. Style 1 ("Unit Economics"): Do the math or expose the hidden cost, latency, or failure mode the original post glosses over.
4. Style 2 ("OSS / Anti-SaaS"): Contrast bloated/paid SaaS or closed APIs with an open-source or local-first alternative. Use a recently curated repo from context ONLY if it genuinely fits; never force an unrelated link.
5. Style 3 ("Contrarian Needle"): Drop a sharp, slightly uncomfortable question or counter-take that makes the author want to reply and defend their point.
6. Zero hashtags in replies (hashtags in replies look like automated bots).
"""

REPLY_SCHEMA = {
    "type": "object",
    "properties": {
        "replies": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "style": {"type": "string"},
                    "text": {"type": "string"},
                },
                "required": ["style", "text"],
            },
        }
    },
    "required": ["replies"],
}

TWEET_URL_RE = re.compile(r"https?://(?:x\.com|twitter\.com)/([^/\s]+)/status/(\d+)")


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def read_clipboard() -> str:
    """Read plain text from system clipboard (Windows PowerShell / pbcopy / xclip)."""
    if sys.platform.startswith("win"):
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return (proc.stdout or "").strip()
    if sys.platform == "darwin":
        proc = subprocess.run(["pbpaste"], capture_output=True, text=True, check=False)
        return (proc.stdout or "").strip()
    return ""


def write_clipboard(text: str) -> bool:
    """Copy chosen reply text to system clipboard."""
    if sys.platform.startswith("win"):
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "Set-Clipboard -Value $input"],
            input=text,
            text=True,
            encoding="utf-8",
            check=False,
        )
        return proc.returncode == 0
    if sys.platform == "darwin":
        proc = subprocess.run(["pbcopy"], input=text, text=True, check=False)
        return proc.returncode == 0
    return False


def fetch_tweet_from_url(url: str, timeout: int = 15) -> Optional[Tuple[str, str]]:
    """Try zero-cost public endpoints (FxTwitter / oEmbed) to resolve a single tweet URL."""
    match = TWEET_URL_RE.search(url.strip())
    if not match:
        return None
    user, status_id = match.group(1), match.group(2)

    # 1. FxTwitter public JSON API for single tweet embeds
    try:
        resp = requests.get(
            f"https://api.fxtwitter.com/{user}/status/{status_id}",
            headers={"User-Agent": "github-viral-ai-x-bot/1.0"},
            timeout=timeout,
        )
        if resp.ok:
            data = resp.json()
            tweet = data.get("tweet") or {}
            text = (tweet.get("text") or "").strip()
            author = (tweet.get("author") or {}).get("screen_name") or user
            if text:
                return f"@{author}", text
    except Exception:
        pass

    # 2. Official X publish oEmbed endpoint (no API key required)
    try:
        resp = requests.get(
            "https://publish.twitter.com/oembed",
            params={"url": f"https://x.com/{user}/status/{status_id}", "omit_script": "1"},
            timeout=timeout,
        )
        if resp.ok:
            html = resp.json().get("html") or ""
            p_match = re.search(r"<p[^>]*>(.*?)</p>", html, flags=re.DOTALL)
            if p_match:
                clean = re.sub(r"<[^>]+>", " ", p_match.group(1))
                clean = " ".join(clean.split()).strip()
                if clean:
                    return f"@{user}", clean
    except Exception:
        pass

    return None


def _recent_repos_context(store: PostedStateStore, limit: int = 5) -> str:
    records = store.records[-limit:]
    if not records:
        return "(none yet)"
    lines = []
    for rec in reversed(records):
        repo = rec.get("repo", "")
        url = rec.get("url", "")
        tweet = " ".join(str(rec.get("tweet_text", "")).splitlines()[:2])
        lines.append(f"- {repo} ({url}): {tweet[:160]}")
    return "\n".join(lines)


def _parse_replies_json(raw_text: str) -> List[Dict[str, str]]:
    text = (raw_text or "").strip()
    fence = re.match(r"^```(?:json)?\s*\n(.*?)\n```$", text, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()

    payload = json.loads(text)
    items = payload.get("replies") or []
    cleaned: List[Dict[str, str]] = []
    for item in items:
        style = str(item.get("style") or "Reply").strip()
        body = " ".join(str(item.get("text") or "").split()).strip()
        if not body:
            continue
        if len(body) > MAX_TWEET_CHARS or count_x_weighted_length(body) > MAX_TWEET_CHARS:
            body = body[:255].rsplit(" ", 1)[0].rstrip(" ,;:-") + "..."
        cleaned.append({"style": style, "text": body})
    return cleaned[:3]


def generate_replies(
    tweet_text: str,
    author: str,
    config: PipelineConfig,
    store: PostedStateStore,
) -> Tuple[List[Dict[str, str]], str]:
    """Generate 3 distinct reply drafts via Gemini 4 Hydrogen (with fallback)."""
    recent_context = _recent_repos_context(store)
    prompt = (
        f"Target Author: {author or 'Tech / AI Blue Check account'}\n"
        f"Original Post:\n{tweet_text}\n\n"
        f"Recently Curated Open-Source Repos (use ONLY if genuinely relevant):\n{recent_context}\n\n"
        "Generate 3 distinct, high-signal English replies as JSON."
    )

    provider = config.resolve_llm_provider(dry_run=False)
    if provider == "gemini":
        from google import genai

        client = genai.Client(
            api_key=config.gemini_api_key,
            http_options={"timeout": 25000},
        )
        models_to_try = [config.gemini_model]
        if config.gemini_fallback_model and config.gemini_fallback_model != config.gemini_model:
            models_to_try.append(config.gemini_fallback_model)

        last_exc: Optional[Exception] = None
        for model in models_to_try:
            try:
                interaction = client.interactions.create(
                    model=model,
                    system_instruction=REPLY_SYSTEM_PROMPT,
                    input=prompt,
                    store=False,
                    response_format={
                        "type": "text",
                        "mime_type": "application/json",
                        "schema": REPLY_SCHEMA,
                    },
                )
                return _parse_replies_json(interaction.output_text or ""), model
            except Exception as exc:
                last_exc = exc
                LOGGER.warning("Model '%s' failed (%s), trying next.", model, exc)
        raise RuntimeError(f"All Gemini models failed: {last_exc}")

    # OpenAI-compatible fallback
    endpoint = f"{config.openai_base_url.rstrip('/')}/chat/completions"
    resp = requests.post(
        endpoint,
        headers={
            "Authorization": f"Bearer {config.openai_api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": config.openai_model,
            "messages": [
                {"role": "system", "content": REPLY_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.7,
            "max_tokens": 450,
        },
        timeout=config.request_timeout,
    )
    resp.raise_for_status()
    content = resp.json()["choices"][0]["message"]["content"]
    return _parse_replies_json(content), config.openai_model


def parse_args(argv: List[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate 3 high-IQ English replies for an X post (reads clipboard if omitted)."
    )
    parser.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Tweet text or https://x.com/.../status/... URL. Reads clipboard if omitted.",
    )
    parser.add_argument(
        "--pick",
        type=int,
        choices=[1, 2, 3],
        default=None,
        help="Automatically copy reply #1, #2, or #3 to clipboard without interactive prompt.",
    )
    parser.add_argument("--env-file", default=None, help="Optional path to .env file.")
    return parser.parse_args(argv)


def main(argv: List[str] | None = None) -> int:
    _configure_stdio()
    logging.basicConfig(level=logging.WARNING, format="[%(levelname)s] %(message)s")
    args = parse_args(argv)

    raw_input = (args.target or "").strip()
    if not raw_input:
        raw_input = read_clipboard()
        if raw_input:
            print("[CLIPBOARD] Loaded target from clipboard.")

    if not raw_input:
        print("No tweet text or URL provided (and clipboard is empty).")
        print('Usage: python reply.py "Paste tweet text"  OR  python reply.py https://x.com/user/status/123')
        return 1

    author = ""
    tweet_text = raw_input
    if TWEET_URL_RE.search(raw_input) and len(raw_input.splitlines()) == 1:
        resolved = fetch_tweet_from_url(raw_input)
        if resolved:
            author, tweet_text = resolved
            print(f"[FETCHED] {author}: {tweet_text[:120]}{'...' if len(tweet_text) > 120 else ''}")
        else:
            print("[ERROR] Could not fetch tweet from URL (X blocked or private). Copy the tweet TEXT instead and re-run.")
            return 1

    config = PipelineConfig.from_env(env_file=args.env_file)
    store = PostedStateStore(config.state_file)
    replies, used_model = generate_replies(tweet_text, author, config, store)

    if not replies:
        print("[ERROR] No replies generated.")
        return 1

    print(f"\n=== 3 Reply Drafts ({used_model}) ===")
    for idx, item in enumerate(replies, start=1):
        txt = item["text"]
        print(f"\n[{idx}] {item['style']} ({len(txt)}/{MAX_TWEET_CHARS} chars):")
        print(txt)

    chosen_idx = args.pick
    if chosen_idx is None and sys.stdin.isatty():
        try:
            choice = input("\nCopy which reply to clipboard? [1/2/3, Enter=1, q=skip]: ").strip().lower()
            if choice == "q":
                return 0
            chosen_idx = int(choice) if choice in {"1", "2", "3"} else 1
        except (EOFError, KeyboardInterrupt):
            return 0
    elif chosen_idx is None:
        chosen_idx = 1

    if 1 <= chosen_idx <= len(replies):
        selected_text = replies[chosen_idx - 1]["text"]
        if write_clipboard(selected_text):
            print(f"\n[COPIED #{chosen_idx}] Ready to Ctrl+V on X!")
        else:
            print(f"\n[SELECTED #{chosen_idx}]\n{selected_text}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
