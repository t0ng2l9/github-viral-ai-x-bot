"""AI-powered tweet rewriter supporting Gemini Free Tier, OpenAI-compatible APIs, and local fallback."""

from __future__ import annotations

import logging
import re
from typing import Tuple

import requests

from src.config import PipelineConfig
from src.models import GeneratedTweet, RepoCandidate
from src.tweet_validator import (
    MAX_TWEET_CHARS,
    clean_model_output,
    enforce_tweet_constraints,
    infer_hashtags,
    validate_tweet,
)

LOGGER = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are a sharp tech curator growing a high-signal English X (Twitter) account focused on viral AI, Python, and open-source developer tools.

Your job is to turn a GitHub repository's metadata and README into ONE high-converting English X post.

Strict rules:
1. Total length MUST be <= 265 characters (hard ceiling: 280 characters including URL, spaces, emojis, and hashtags).
2. Write in crisp, natural English aimed at developers, founders, and AI builders.
3. Structure:
   - Line 1: A punchy, curiosity-driven hook naming the pain point it solves or the expensive paid tool it replaces (never start with "Check out", "Discover", or "Introducing").
   - Line 2: Core value proposition or standout feature backed by concrete README details (and optional star count if impressive).
   - Line 3: Exact GitHub repository URL.
   - Line 4: 2 to 3 precise hashtags (e.g., #AI #OpenSource #Python).
4. Never fabricate benchmarks, features, or pricing claims not grounded in the repository description or README.
5. Output ONLY the final tweet text. No quotes, no markdown fences, no commentary.
"""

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
    (r"\bfirecrawl\b", "paid web scrapers"),
    (r"\bn8n\b", "paid workflow SaaS"),
)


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
        "Identify the core pain point this project solves (and any paid tool it can replace, if evident in the text). "
        "Write ONE English tweet strictly under 265 characters that includes the exact URL and 2-3 hashtags."
    )


def build_rewrite_prompt(repo: RepoCandidate, previous_draft: str, issues: list[str]) -> str:
    """Build a corrective prompt when a draft violates length or formatting rules."""
    issue_summary = "; ".join(issues)
    return (
        f"Your previous draft violated these constraints: {issue_summary}\n\n"
        f"Previous draft ({len(previous_draft)} chars):\n{previous_draft}\n\n"
        f"Rewrite the tweet for {repo.full_name} so that:\n"
        f"- Total raw length is strictly <= 260 characters (hard max {MAX_TWEET_CHARS}).\n"
        f"- It keeps a strong hook explaining the pain point solved or paid tool replaced.\n"
        f"- It includes this exact URL: {repo.url}\n"
        "- It ends with 2 to 3 relevant hashtags.\n"
        "Return ONLY the rewritten tweet text."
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


def compose_fallback_tweet(repo: RepoCandidate) -> str:
    """Deterministic zero-key composer used in --dry-run preview when no LLM key is set."""
    combined = f"{repo.description}\n{repo.readme_excerpt[:1500]}"
    replaced_tool = ""
    for pattern, label in PAID_ALTERNATIVE_HINTS:
        if re.search(pattern, combined, flags=re.IGNORECASE):
            replaced_tool = label
            break

    stars_badge = (
        f"+{_format_stars(repo.stars_today)} stars today"
        if repo.stars_today >= 50
        else f"{_format_stars(repo.stars)} stars"
    )

    if replaced_tool:
        hook = f"Ditch paid {replaced_tool} workflows: {repo.short_name} ({stars_badge}) is blowing up on GitHub."
    elif repo.stars_today >= 100:
        hook = f"{repo.short_name} just surged {stars_badge} on GitHub."
    else:
        hook = f"Open-source gem to bookmark: {repo.short_name} ({stars_badge})."

    value_prop = _extract_readme_value_line(repo)
    if len(value_prop) > 115:
        first_sentence = re.split(r"(?<=[.!?])\s+", value_prop)[0].strip()
        if 35 <= len(first_sentence) <= 115:
            value_prop = first_sentence
        else:
            value_prop = value_prop[:112].rsplit(" ", 1)[0].rstrip(" ,;:-.") + "..."

    if not value_prop.endswith((".", "!", "?", "...")):
        value_prop += "."

    tags = " ".join(infer_hashtags(repo, limit=3))
    return f"{hook}\n{value_prop}\n\n{repo.url}\n{tags}"


class AITweetRewriter:
    """Generates and validates X posts from GitHub repositories."""

    def __init__(self, config: PipelineConfig) -> None:
        self.config = config

    def _call_gemini(self, prompt: str) -> Tuple[str, str]:
        """Call Gemini Free Tier using the current google-genai Interactions API."""
        from google import genai

        client = genai.Client(api_key=self.config.gemini_api_key)
        interaction = client.interactions.create(
            model=self.config.gemini_model,
            system_instruction=SYSTEM_PROMPT,
            input=prompt,
            store=False,
        )
        text = (interaction.output_text or "").strip()
        if not text:
            raise RuntimeError("Gemini API returned an empty response.")
        return text, self.config.gemini_model

    def _call_chat_completions(
        self,
        prompt: str,
        base_url: str,
        api_key: str,
        model: str,
        extra_headers: dict[str, str] | None = None,
    ) -> Tuple[str, str]:
        """Call any OpenAI-compatible Chat Completions endpoint via HTTP."""
        endpoint = f"{base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        if extra_headers:
            headers.update(extra_headers)
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.7,
            "max_tokens": 220,
        }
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
        return content, model

    def _call_openai_compatible(self, prompt: str) -> Tuple[str, str]:
        """Call configured OpenAI-compatible provider."""
        return self._call_chat_completions(
            prompt=prompt,
            base_url=self.config.openai_base_url,
            api_key=self.config.openai_api_key,
            model=self.config.openai_model,
        )

    def _call_github_models(self, prompt: str) -> Tuple[str, str]:
        """Call free GitHub Models inference API using GITHUB_TOKEN (models: read)."""
        return self._call_chat_completions(
            prompt=prompt,
            base_url=self.config.github_models_base_url,
            api_key=self.config.github_token,
            model=self.config.github_models_model,
            extra_headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )

    def generate_tweet(self, repo: RepoCandidate, dry_run: bool = False) -> GeneratedTweet:
        """Generate a validated <=280-character tweet with automatic rewrite and safe truncation."""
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
            )

        if provider == "gemini":
            call_fn = self._call_gemini
            model_name = self.config.gemini_model
        elif provider == "github_models":
            call_fn = self._call_github_models
            model_name = self.config.github_models_model
        else:
            call_fn = self._call_openai_compatible
            model_name = self.config.openai_model

        prompt = build_generation_prompt(repo)
        attempts = 0
        raw_draft = ""

        max_total_attempts = 1 + self.config.max_rewrite_attempts
        while attempts < max_total_attempts:
            attempts += 1
            raw_draft, model_name = call_fn(prompt)
            cleaned = clean_model_output(raw_draft)
            validation = validate_tweet(cleaned, repo.url)
            if validation.is_valid:
                return GeneratedTweet(
                    repo=repo,
                    text=cleaned,
                    provider=provider,
                    model=model_name,
                    validation=validation,
                    attempts=attempts,
                    was_truncated=False,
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
        )
