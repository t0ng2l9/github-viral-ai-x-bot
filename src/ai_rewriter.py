"""AI-powered tweet & info-card rewriter supporting Gemini 4 Free Tier, OpenAI-compatible APIs, and local fallback."""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

import requests

from src.config import PipelineConfig
from src.models import CardContent, GeneratedTweet, RepoCandidate
from src.tweet_validator import (
    MAX_TWEET_CHARS,
    clean_model_output,
    enforce_tweet_constraints,
    infer_hashtags,
    validate_tweet,
)

LOGGER = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are a hyper-energetic, viral AI & open-source tech creator on X (Twitter) known for explosive, high-FOMO tool drops that devs instantly bookmark and repost.

Your output accompanies a sleek dark-mode GitHub info card image (which already displays the repo name, star count, language, and 3 feature bullets).
Because the image carries the specs, the tweet text MUST hit like breaking news—punchy, dramatic, and impossible to scroll past.

Return ONLY a valid JSON object with these exact keys:
{
  "tweet": "string",
  "card_badge": "string",
  "card_headline": "string",
  "card_bullets": ["string", "string", "string"]
}

Strict rules for "tweet":
1. Total length MUST be <= 255 characters (hard ceiling: 280 characters including newlines and hashtags).
2. NO EXTERNAL LINKS: NEVER include "https://", "http://", or clickable URLs in the tweet text (X suppresses posts with external links, and our card image already displays the full GitHub URL).
3. Line 1 (EXPLOSIVE HOOK): Open with high energy, shock, or FOMO—e.g. "RIP [Paid Tool].", "This [X]k-star open-source beast just...", "Devs are ditching paid [Tool] overnight for this:", or "INSANE: [concrete mind-blowing stat]". Use 1-2 punchy emojis (🚨, 🤯, 🔥, ⚡) naturally. NEVER start with "Stop paying for", "Check out", "Discover", or "Introducing".
4. Line 2 (THE FLEX): Drop the single wildest concrete fact/number from the README (e.g. "99% less context bloat", "150+ built-in tools", "<6ms capture in 17MB", "100% local & zero telemetry").
5. Line 3: Exact repo identifier as plain text (no https://): "Repo: owner/name" (so readers can search it or see the card).
6. Line 4: 1 to 2 precise hashtags max (e.g. #AI #OpenSource).

Strict rules for card fields:
- "card_badge": Uppercase 2-5 word pill (<= 34 chars), e.g. "RIP: PAID AI AGENTS" or "99% LESS CONTEXT BLOAT".
- "card_headline": Crisp, bold 1-line value proposition (<= 68 chars).
- "card_bullets": Exactly 3 concrete technical highlights grounded in the README (each <= 54 chars).

Never fabricate benchmarks, pricing, or features not present in the repository description or README."""

REWRITE_SYSTEM_PROMPT = """You are a viral AI & open-source tech creator on X (Twitter).
Rewrite the tweet as PLAIN TEXT ONLY (no JSON, no braces, no markdown fences, no quotes, NO https:// links).
Keep an explosive, high-FOMO hook, 1 concrete README flex, "Repo: owner/name" in plain text, and 1-2 hashtags, strictly <= 255 characters."""

PAID_ALTERNATIVE_HINTS = (
    (r"\bnotion\b", "Notion"),
    (r"\bslack\b", "Slack"),
    (r"\bzapier\b", "Zapier"),
    (r"\bcursor\b", "Cursor"),
    (r"\bperplexity\b", "Perplexity"),
    (r"\bchatgpt\b", "ChatGPT Plus"),
    (r"\bpostman\b", "Postman"),
    (r"\bairtable\b", "Airtable"),
    (r"\blinear\b", "Linear"),
    (r"\bfigma\b", "Figma"),
    (r"\bdatadog\b", "Datadog"),
    (r"\bvercel\b", "Vercel"),
    (r"\bskydive\b", "OpenAI Skydive"),
    (r"\bfirecrawl\b", "paid web scrapers"),
    (r"\bn8n\b", "paid workflow SaaS"),
)

CARD_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "tweet": {"type": "string"},
        "card_badge": {"type": "string"},
        "card_headline": {"type": "string"},
        "card_bullets": {
            "type": "array",
            "items": {"type": "string"},
        },
    },
    "required": ["tweet", "card_badge", "card_headline", "card_bullets"],
}


def _format_stars(stars: int) -> str:
    if stars >= 1000:
        return f"{stars / 1000:.1f}k"
    return str(stars)


def build_generation_prompt(repo: RepoCandidate) -> str:
    """Build the initial prompt containing repository metadata and README excerpt."""
    topics_str = ", ".join(repo.topics) if repo.topics else "none listed"
    readme_text = repo.readme_excerpt or "(README unavailable; rely strictly on repository description.)"
    stars_line = f"{repo.stars:,}"
    if repo.stars_today > 0:
        stars_line += f" (+{repo.stars_today:,} stars today)"

    return (
        f"Repository: {repo.full_name}\n"
        f"URL: {repo.url}\n"
        f"Primary Language: {repo.language or 'Unknown'}\n"
        f"Stars: {stars_line}\n"
        f"Topics: {topics_str}\n"
        f"Description: {repo.description or 'N/A'}\n\n"
        f"README Excerpt:\n{readme_text}\n\n"
        "Extract the core pain point solved (and any paid tool replaced, if evident) and return the JSON object. "
        f"Remember: NO https:// URLs in the tweet—include 'Repo: {repo.full_name}' instead."
    )


def build_rewrite_prompt(repo: RepoCandidate, previous_draft: str, issues: list[str]) -> str:
    """Build a corrective prompt when a tweet draft violates length or formatting rules."""
    issue_summary = "; ".join(issues)
    return (
        f"Your previous tweet draft violated these constraints: {issue_summary}\n\n"
        f"Previous draft ({len(previous_draft)} chars):\n{previous_draft}\n\n"
        f"Rewrite ONLY the tweet text for {repo.full_name} so that:\n"
        f"- Total raw length is strictly <= 255 characters (hard max {MAX_TWEET_CHARS}).\n"
        f"- It has NO https:// or http:// links.\n"
        f"- It keeps an explosive hook explaining the pain point solved or paid tool replaced.\n"
        f"- It includes 'Repo: {repo.full_name}' in plain text.\n"
        "- It ends with 1 to 2 relevant hashtags.\n"
        "Return ONLY the rewritten tweet text (plain text, no JSON)."
    )


def _extract_readme_value_line(repo: RepoCandidate) -> str:
    """Extract a concise non-heading summary sentence from description or README."""
    desc = " ".join((repo.description or "").split()).strip()
    if desc and len(desc) >= 24:
        return desc.rstrip(".")

    for line in (repo.readme_excerpt or "").splitlines():
        candidate = line.strip().lstrip("#*- >").strip()
        if len(candidate) < 30:
            continue
        if candidate.lower().startswith(("http", "pip install", "npm ", "git clone", "docker ", "license")):
            continue
        first_sentence = re.split(r"(?<=[.!?])\s+", candidate)[0].strip()
        if len(first_sentence) >= 25:
            return first_sentence.rstrip(".")

    return f"Open-source {repo.language or 'developer'} toolkit trending on GitHub"


def _detect_paid_alternative(repo: RepoCandidate) -> str:
    combined = f"{repo.description}\n{repo.readme_excerpt[:1500]}"
    for pattern, label in PAID_ALTERNATIVE_HINTS:
        if re.search(pattern, combined, flags=re.IGNORECASE):
            return label
    return ""


def build_fallback_card(repo: RepoCandidate) -> CardContent:
    """Build deterministic card metadata when structured JSON is unavailable."""
    replaced_tool = _detect_paid_alternative(repo)
    badge = (
        f"REPLACES: {replaced_tool.upper()}"[:34]
        if replaced_tool
        else f"TRENDING {(repo.language or 'OPEN SOURCE').upper()}"[:34]
    )

    headline = _extract_readme_value_line(repo)
    if len(headline) > 68:
        headline = headline[:65].rsplit(" ", 1)[0].rstrip(" ,;:-.") + "..."

    bullets: List[str] = []
    raw_sentences = re.split(r"(?<=[.!?])\s+|\n+", f"{repo.description}. {repo.readme_excerpt[:900]}")
    for sent in raw_sentences:
        clean = " ".join(sent.strip().lstrip("#*- >").split())
        if len(clean) < 18 or clean.lower().startswith(("http", "pip ", "npm ", "git ")):
            continue
        if len(clean) > 54:
            clean = clean[:51].rsplit(" ", 1)[0].rstrip(" ,;:-.") + "..."
        if clean not in bullets:
            bullets.append(clean)
        if len(bullets) == 3:
            break

    while len(bullets) < 3:
        if len(bullets) == 0:
            bullets.append(f"Built with {repo.language or 'modern open-source stack'}")
        elif len(bullets) == 1:
            bullets.append(f"{repo.stars:,} GitHub stars and growing fast")
        else:
            bullets.append("Free, open-source, and self-hostable")

    return CardContent(badge=badge, headline=headline, bullets=bullets[:3])


def compose_fallback_tweet(repo: RepoCandidate) -> str:
    """Deterministic zero-key composer used in --dry-run preview when no LLM key is set."""
    replaced_tool = _detect_paid_alternative(repo)
    stars_badge = (
        f"+{_format_stars(repo.stars_today)} stars today"
        if repo.stars_today >= 50
        else f"{_format_stars(repo.stars)} stars"
    )

    if replaced_tool:
        hook = f"RIP {replaced_tool}. {repo.short_name} ({stars_badge}) is blowing up on GitHub right now."
    elif repo.stars_today >= 100:
        hook = f"INSANE: {repo.short_name} just exploded +{repo.stars_today:,} stars today on GitHub! 🤯"
    else:
        hook = f"This {stars_badge} open-source beast is taking over GitHub: {repo.short_name} 🔥"

    value_prop = _extract_readme_value_line(repo)
    if len(value_prop) > 115:
        first_sentence = re.split(r"(?<=[.!?])\s+", value_prop)[0].strip()
        if 35 <= len(first_sentence) <= 115:
            value_prop = first_sentence
        else:
            value_prop = value_prop[:112].rsplit(" ", 1)[0].rstrip(" ,;:-.") + "..."

    if not value_prop.endswith((".", "!", "?", "...")):
        value_prop += "."

    tags = " ".join(infer_hashtags(repo, limit=2))
    return f"{hook}\n{value_prop}\n\nRepo: {repo.full_name}\n{tags}"


def _parse_structured_response(raw_text: str, repo: RepoCandidate) -> Tuple[str, CardContent]:
    """Parse JSON response from LLM, gracefully recovering or falling back without leaking JSON."""
    text = (raw_text or "").strip()
    fence = re.match(r"^```(?:json)?\s*\n(.*?)\n```$", text, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()

    payload: Optional[Dict[str, Any]] = None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            payload = parsed
    except json.JSONDecodeError:
        brace_match = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if brace_match:
            try:
                parsed = json.loads(brace_match.group(0))
                if isinstance(parsed, dict):
                    payload = parsed
            except json.JSONDecodeError:
                payload = None

    if payload is None:
        # Recover "tweet" field from truncated JSON if possible; never leak raw `{`
        tweet_match = re.search(r'"tweet"\s*:\s*"((?:[^"\\]|\\.)*)"', text, flags=re.DOTALL)
        if tweet_match:
            try:
                recovered = json.loads(f'"{tweet_match.group(1)}"')
                return recovered, build_fallback_card(repo)
            except json.JSONDecodeError:
                pass
        if text.lstrip().startswith("{") or '"tweet":' in text:
            return compose_fallback_tweet(repo), build_fallback_card(repo)
        return raw_text, build_fallback_card(repo)

    if not payload.get("tweet"):
        return compose_fallback_tweet(repo), build_fallback_card(repo)

    fallback = build_fallback_card(repo)
    badge = str(payload.get("card_badge") or fallback.badge).strip().upper()[:34]
    headline = str(payload.get("card_headline") or fallback.headline).strip()[:72]
    raw_bullets = payload.get("card_bullets")
    bullets: List[str] = []
    if isinstance(raw_bullets, list):
        for b in raw_bullets:
            item = " ".join(str(b).split()).strip()
            if item:
                bullets.append(item[:58])
            if len(bullets) == 3:
                break
    if not bullets:
        bullets = fallback.bullets

    return str(payload["tweet"]), CardContent(
        badge=badge or fallback.badge,
        headline=headline or fallback.headline,
        bullets=bullets,
    )


class AITweetRewriter:
    """Generates and validates X posts + card metadata from GitHub repositories."""

    def __init__(self, config: PipelineConfig) -> None:
        self.config = config

    def _call_gemini_once(self, prompt: str, model: str, use_json_schema: bool) -> str:
        """Invoke a single Gemini Interactions API request."""
        from google import genai

        client = genai.Client(
            api_key=self.config.gemini_api_key,
            http_options={"timeout": max(60, self.config.request_timeout) * 1000},
        )
        kwargs: Dict[str, Any] = {
            "model": model,
            "system_instruction": SYSTEM_PROMPT if use_json_schema else REWRITE_SYSTEM_PROMPT,
            "input": prompt,
            "store": False,
        }
        if use_json_schema:
            kwargs["response_format"] = {
                "type": "text",
                "mime_type": "application/json",
                "schema": CARD_RESPONSE_SCHEMA,
            }
        interaction = client.interactions.create(**kwargs)
        text = (interaction.output_text or "").strip()
        if not text:
            raise RuntimeError("Gemini API returned an empty response.")
        return text

    def _call_gemini(self, prompt: str, use_json_schema: bool = False) -> Tuple[str, str]:
        """Call primary Gemini 4 model with automatic fallback to fast Gemini 3.5 Flash-Lite."""
        primary = self.config.gemini_model
        try:
            return self._call_gemini_once(prompt, primary, use_json_schema), primary
        except Exception as exc:
            fallback_model = self.config.gemini_fallback_model
            if not fallback_model or fallback_model == primary:
                raise
            LOGGER.warning(
                "Primary Gemini model '%s' failed (%s); falling back to '%s'.",
                primary,
                exc,
                fallback_model,
            )
            return self._call_gemini_once(prompt, fallback_model, use_json_schema), fallback_model

    def _call_openai_compatible(self, prompt: str, use_json_schema: bool = False) -> Tuple[str, str]:
        """Call any OpenAI-compatible Chat Completions endpoint via HTTP."""
        endpoint = f"{self.config.openai_base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.config.openai_api_key}",
            "Content-Type": "application/json",
        }
        payload: Dict[str, Any] = {
            "model": self.config.openai_model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT if use_json_schema else REWRITE_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.8,
            "max_tokens": 350,
        }
        if use_json_schema:
            payload["response_format"] = {"type": "json_object"}
        resp = requests.post(
            endpoint,
            headers=headers,
            json=payload,
            timeout=self.config.request_timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError("Chat completions endpoint returned no choices.")
        message = choices[0].get("message") or {}
        content = (message.get("content") or "").strip()
        if not content:
            raise RuntimeError("Chat completions endpoint returned empty message content.")
        return content, self.config.openai_model

    def generate_tweet(self, repo: RepoCandidate, dry_run: bool = False) -> GeneratedTweet:
        """Generate a validated <=280-char tweet and structured info-card content."""
        provider = self.config.resolve_llm_provider(dry_run=dry_run)
        if provider == "fallback":
            draft = compose_fallback_tweet(repo)
            final_text, validation, was_truncated = enforce_tweet_constraints(draft, repo)
            return GeneratedTweet(
                repo=repo,
                text=final_text,
                provider="local-fallback",
                model="heuristic-template-v1",
                validation=validation,
                attempts=1,
                was_truncated=was_truncated,
                card=build_fallback_card(repo),
            )

        call_fn = self._call_gemini if provider == "gemini" else self._call_openai_compatible
        prompt = build_generation_prompt(repo)
        attempts = 0
        raw_draft = ""
        card: Optional[CardContent] = None
        model_name = (
            self.config.gemini_model if provider == "gemini" else self.config.openai_model
        )

        max_total_attempts = 1 + self.config.max_rewrite_attempts
        while attempts < max_total_attempts:
            attempts += 1
            is_first = attempts == 1
            response_text, model_name = call_fn(prompt, use_json_schema=is_first)
            if is_first:
                raw_draft, card = _parse_structured_response(response_text, repo)
            else:
                raw_draft = response_text

            cleaned = clean_model_output(raw_draft)
            validation = validate_tweet(cleaned, repo.full_name, require_url=False)
            if validation.is_valid:
                return GeneratedTweet(
                    repo=repo,
                    text=cleaned,
                    provider=provider,
                    model=model_name,
                    validation=validation,
                    attempts=attempts,
                    was_truncated=False,
                    card=card or build_fallback_card(repo),
                )

            LOGGER.info(
                "Draft attempt %d/%d failed validation (%s); requesting rewrite.",
                attempts,
                max_total_attempts,
                "; ".join(validation.issues),
            )
            prompt = build_rewrite_prompt(repo, cleaned, validation.issues)

        final_text, final_validation, was_truncated = enforce_tweet_constraints(raw_draft, repo)
        return GeneratedTweet(
            repo=repo,
            text=final_text,
            provider=provider,
            model=model_name,
            validation=final_validation,
            attempts=attempts,
            was_truncated=was_truncated,
            card=card or build_fallback_card(repo),
        )
